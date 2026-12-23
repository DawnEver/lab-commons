"""L1: the local tier keeps a free-space FLOOR on its volume, evicting the least recently hit result first (D54)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from test_compute_store import Shared

from lab_commons.compute import floor
from lab_commons.compute.store import Record, Result, ResultStore, Tombstone, TooLarge
from lab_commons.headroom import Floor

PAYLOAD = 1000  # bytes per result's one file; the record adds a little


def unit(n: int) -> str:
    return f'{n:02x}' + 'e' * 62


def record_for(n: int, *, local_only: bool = False, program: str | None = None) -> Record:
    return Record(unit(n), 'ours.solve', 'v', 'env', 'h1', 't0', 't1', '', local_only, program)


def put(store: ResultStore, n: int, *, local_only: bool = False, program: str | None = None) -> Result:
    record = record_for(n, local_only=local_only, program=program)
    return store.put_files({'out.bin': bytes([n]) * PAYLOAD}, record)


def live(store: ResultStore) -> set[int]:
    return {n for n in range(8) if (store.path(unit(n)) / 'record.json').is_file()}


class Volume:
    """A faked volume of ``capacity`` bytes: its free space is the capacity minus what the store holds."""

    def __init__(self, root: Path) -> None:
        """A volume holding the store at *root*, sized by :meth:`sized`."""
        self.root, self.capacity = root, 0

    def free(self, _where: Path) -> int:
        held = sum(one.stat().st_size for one in self.root.rglob('*') if one.is_file()) if self.root.exists() else 0
        return self.capacity - held

    def sized(self, capacity: int) -> Path:
        self.capacity = capacity
        return self.root


@pytest.fixture
def volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Volume:
    faked = Volume(tmp_path / 'store')
    monkeypatch.setattr(floor, 'free_bytes', faked.free)
    return faked


def test_without_a_floor_nothing_is_evicted(tmp_path: Path) -> None:
    store = ResultStore(tmp_path / 'store')
    for n in range(4):
        put(store, n)
    assert live(store) == {0, 1, 2, 3}


def test_free_above_the_floor_evicts_nothing(volume: Volume) -> None:
    """PLANTED: the floor is met with room to spare, so every result stays."""
    store = ResultStore(volume.sized(100 * PAYLOAD), free_floor=Floor(10 * PAYLOAD))
    for n in range(4):
        put(store, n)
    assert live(store) == {0, 1, 2, 3}


def test_below_the_floor_the_least_recently_hit_result_goes_first(volume: Volume) -> None:
    store = ResultStore(volume.sized(int(PAYLOAD * 5.5)), free_floor=Floor(int(PAYLOAD * 2.5)))
    for n in range(3):
        put(store, n)
    assert live(store) == {1, 2}


def test_a_hit_refreshes_recency(volume: Volume) -> None:
    """PLANTED: without the refresh, 0 (the oldest put) would be the one evicted."""
    store = ResultStore(volume.sized(int(PAYLOAD * 5.5)), free_floor=Floor(int(PAYLOAD * 2.5)))
    put(store, 0)
    put(store, 1)
    assert isinstance(store.get(unit(0)), Result)
    put(store, 2)
    assert live(store) == {0, 2}


def test_a_write_that_cannot_keep_the_floor_is_refused_by_name(volume: Volume) -> None:
    store = ResultStore(volume.sized(100 * PAYLOAD), free_floor=Floor(3 * PAYLOAD))
    put(store, 0)
    volume.sized(int(PAYLOAD * 3.5))  # the disk fills from elsewhere: one result alone now breaks the floor
    with pytest.raises(floor.BelowFloor, match=r'floor 3000 bytes.*free -?\d+ bytes'):
        put(store, 1)
    assert live(store) == set()  # the refused write is not kept; the older result went making room
    assert not any((volume.root / '.staging').iterdir())


def test_an_evicted_result_is_a_miss_never_a_tombstone_and_graves_are_kept(volume: Volume) -> None:
    store = ResultStore(volume.sized(10 * PAYLOAD), free_floor=Floor(PAYLOAD * 8))
    put(store, 0)
    grave = store.invalidate(unit(0), 'wrong deck', host='h1')
    put(store, 0)
    put(store, 1)
    assert store.get(unit(0)) == grave  # evicted live result: the latest tombstone answers, as before it was put
    assert len(store.history(unit(0))) == 1
    assert store.get(unit(1)) is not None
    assert not any((volume.root / '.staging').iterdir())  # eviction leaves nothing behind


def test_an_evicted_shareable_result_comes_back_from_the_shared_tier(tmp_path: Path, volume: Volume) -> None:
    shared = Shared(tmp_path / 'shared')
    store = ResultStore(volume.sized(int(PAYLOAD * 5.5)), shared, free_floor=Floor(int(PAYLOAD * 3.5)))
    put(store, 0)
    put(store, 1)
    assert live(store) == {1}
    back = store.get(unit(0))
    assert isinstance(back, Result)
    assert not isinstance(back, Tombstone)
    assert back.files['out.bin'].read_bytes() == bytes([0]) * PAYLOAD
    assert live(store) == {0}  # the arrival is the newest hit; 1 made room


def test_the_retired_cap_is_refused_by_name(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match=r'cap_bytes is retired.*free_floor'):
        ResultStore(tmp_path / 'store', cap_bytes=10)


def test_the_door_evicts_oldest_first_through_the_callers_evict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one door a cache that is not a ResultStore (a deck cache) uses: its entries and its own evict."""
    entries = {tmp_path / name: size for name, size in (('a', 40), ('b', 30), ('c', 20))}
    monkeypatch.setattr(floor, 'free_bytes', lambda _v: 100 - sum(entries.values()))
    gone: list[str] = []

    def evict(path: Path) -> None:
        gone.append(path.name)
        del entries[path]

    held = [(1, tmp_path / 'a', 40), (3, tmp_path / 'c', 20), (2, tmp_path / 'b', 30)]
    floor.keep(tmp_path, held, Floor(50), evict=evict, keep=tmp_path / 'c')
    assert gone == ['a']  # 10 free -> a (oldest) goes -> 50 free: the floor holds and b stays


def test_the_door_never_evicts_the_kept_entry_and_refuses_when_out_of_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PLANTED: the newest (kept) entry is never a candidate, so an unreachable floor refuses instead."""
    monkeypatch.setattr(floor, 'free_bytes', lambda _v: 5)
    gone: list[Path] = []
    with pytest.raises(floor.BelowFloor, match='floor 50 bytes'):
        floor.keep(tmp_path, [(1, tmp_path / 'only', 10)], Floor(50), evict=gone.append, keep=tmp_path / 'only')
    assert gone == []


def test_a_local_only_reference_is_never_evicted(tmp_path: Path, volume: Volume) -> None:
    """PLANTED: 0 is the least recently hit, but it is a pinned reference held only here, so 1 goes instead."""
    shared = Shared(tmp_path / 'shared')
    store = ResultStore(
        volume.sized(int(PAYLOAD * 5.5)), shared, free_floor=Floor(int(PAYLOAD * 2.5)), references={unit(0)}
    )
    put(store, 0, local_only=True)
    put(store, 1)
    put(store, 2)
    assert live(store) == {0, 2}


def test_a_local_only_result_that_is_no_reference_stays_evictable(volume: Volume) -> None:
    """A reproducible run result is a cache entry: held only here, it still goes first."""
    store = ResultStore(volume.sized(int(PAYLOAD * 5.5)), free_floor=Floor(int(PAYLOAD * 2.5)), references={unit(1)})
    put(store, 0, local_only=True)
    put(store, 1)
    put(store, 2)
    assert live(store) == {1, 2}


def test_a_reference_held_by_the_shared_tier_stays_evictable(tmp_path: Path, volume: Volume) -> None:
    store = ResultStore(
        volume.sized(int(PAYLOAD * 5.5)),
        Shared(tmp_path / 'shared'),
        free_floor=Floor(int(PAYLOAD * 2.5)),
        references={unit(0)},
    )
    for n in range(3):
        put(store, n)
    assert live(store) == {1, 2}


def test_a_floor_that_needs_a_reference_evicted_refuses_naming_it(volume: Volume) -> None:
    store = ResultStore(volume.sized(int(PAYLOAD * 3.5)), free_floor=Floor(int(PAYLOAD * 1.5)), references={unit(0)})
    put(store, 0)
    with pytest.raises(floor.BelowFloor, match=r'(?s)only copy.*' + unit(0)[:16] + r'.*publish'):
        put(store, 1)
    assert live(store) == {0}  # the reference stays; the refused install is undone


def test_a_reference_over_the_shared_limit_is_the_only_copy(tmp_path: Path, volume: Volume) -> None:
    """A TooLarge result was never posted, so no other tier holds it."""
    shared = Shared(tmp_path / 'shared', max_bytes=10)
    store = ResultStore(
        volume.sized(int(PAYLOAD * 3.5)), shared, free_floor=Floor(int(PAYLOAD * 1.5)), references={unit(0)}
    )
    with pytest.raises(TooLarge):
        put(store, 0)
    with pytest.raises(floor.BelowFloor, match=unit(0)[:16]):
        put(store, 1)
    assert live(store) == {0}


def test_the_door_never_evicts_a_spared_entry_and_names_it_when_refusing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = {tmp_path / name: size for name, size in (('a', 40), ('b', 30), ('c', 20))}
    monkeypatch.setattr(floor, 'free_bytes', lambda _v: 100 - sum(entries.values()))
    gone: list[str] = []

    def evict(path: Path) -> None:
        gone.append(path.name)
        del entries[path]

    held = [(1, tmp_path / 'a', 40), (2, tmp_path / 'b', 30), (3, tmp_path / 'c', 20)]
    with pytest.raises(floor.BelowFloor) as refused:
        floor.keep(tmp_path, held, Floor(60), evict=evict, keep=tmp_path / 'c', spare={tmp_path / 'a'})
    assert gone == ['b']
    assert refused.value.protected == (tmp_path / 'a',)
    assert 'publish' in str(refused.value)


def _listings(monkeypatch: pytest.MonkeyPatch) -> list[None]:
    """Count every walk of the store (one entry per :meth:`ResultStore.records` call)."""
    walks: list[None] = []
    listed = ResultStore.records

    def counted(self: ResultStore) -> Iterator[Result]:
        walks.append(None)
        yield from listed(self)

    monkeypatch.setattr(ResultStore, 'records', counted)
    return walks


def test_a_put_above_the_floor_walks_no_result(volume: Volume, monkeypatch: pytest.MonkeyPatch) -> None:
    """The floor is measured first: while it holds, no put walks the store (a walk per put is quadratic in a run)."""
    store = ResultStore(volume.sized(100 * PAYLOAD), free_floor=Floor(10 * PAYLOAD))
    walks = _listings(monkeypatch)
    for n in range(4):
        put(store, n)
    assert walks == []
    assert live(store) == {0, 1, 2, 3}


def test_a_put_below_the_floor_walks_once_and_evicts_the_least_recently_hit(
    volume: Volume, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ResultStore(volume.sized(int(PAYLOAD * 5.5)), free_floor=Floor(int(PAYLOAD * 2.5)))
    walks = _listings(monkeypatch)
    put(store, 0)
    put(store, 1)
    assert walks == []  # the floor still holds after two
    put(store, 2)
    assert len(walks) == 1
    assert live(store) == {1, 2}


def test_an_only_copy_reference_is_spared_through_the_lazy_walk(
    tmp_path: Path, volume: Volume, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PLANTED: 0 is the least recently hit and first in line, but its only copy is here, so 1 goes instead."""
    store = ResultStore(
        volume.sized(int(PAYLOAD * 5.5)),
        Shared(tmp_path / 'shared'),
        free_floor=Floor(int(PAYLOAD * 2.5)),
        references={unit(0)},
    )
    walks = _listings(monkeypatch)
    put(store, 0, local_only=True)
    put(store, 1)
    put(store, 2)
    assert len(walks) == 1
    assert live(store) == {0, 2}


def test_a_refused_put_walks_once_and_is_not_kept(volume: Volume, monkeypatch: pytest.MonkeyPatch) -> None:
    store = ResultStore(volume.sized(100 * PAYLOAD), free_floor=Floor(3 * PAYLOAD))
    put(store, 0)
    walks = _listings(monkeypatch)
    volume.sized(int(PAYLOAD * 3.5))  # the disk fills from elsewhere
    with pytest.raises(floor.BelowFloor):
        put(store, 1)
    assert len(walks) == 1
    assert live(store) == set()


def test_a_program_s_result_goes_after_every_other_though_hit_longest_ago(volume: Volume) -> None:
    """PLANTED: 0 needs its program (a license) to compute again; 1 and 2 are newer, yet they go first."""
    store = ResultStore(volume.sized(int(PAYLOAD * 6.5)), free_floor=Floor(int(PAYLOAD * 3.5)))
    put(store, 0, program='femm')
    put(store, 1)
    put(store, 2)
    assert live(store) == {0, 2}
    put(store, 3)
    assert live(store) == {0, 3}


def test_among_programs_results_the_least_recently_hit_goes_first_and_the_floor_still_holds(volume: Volume) -> None:
    """No exemption: with only programs' results left, the floor evicts them too, oldest hit first."""
    store = ResultStore(volume.sized(int(PAYLOAD * 6.5)), free_floor=Floor(int(PAYLOAD * 3.5)))
    put(store, 0, program='femm')
    put(store, 1, program='jmag')
    store.get(unit(0))
    put(store, 2, program='femm')
    assert live(store) == {0, 2}


def test_a_program_s_result_the_shared_tier_holds_goes_by_its_last_hit_alone(volume: Volume, tmp_path: Path) -> None:
    """It comes back from the shared tier without its program, so it is not held for one."""
    store = ResultStore(
        volume.sized(int(PAYLOAD * 6.5)), shared=Shared(tmp_path / 'shared'), free_floor=Floor(int(PAYLOAD * 3.5))
    )
    put(store, 0, program='femm')
    put(store, 1)
    put(store, 2)
    assert live(store) == {1, 2}


def test_the_door_reads_no_listing_while_the_floor_holds_and_reads_it_once_when_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[None] = []

    def listing() -> Iterator[tuple[int, Path, int]]:
        reads.append(None)
        yield 1, tmp_path / 'a', 10

    monkeypatch.setattr(floor, 'free_bytes', lambda _v: 100)
    assert floor.keep(tmp_path, listing(), Floor(50), evict=lambda _p: None) == []
    assert reads == []
    free = {'bytes': 45}
    monkeypatch.setattr(floor, 'free_bytes', lambda _v: free['bytes'])

    def evict(_path: Path) -> None:
        free['bytes'] += 10

    assert floor.keep(tmp_path, listing(), Floor(50), evict=evict) == [tmp_path / 'a']
    assert reads == [None]


def test_the_door_spares_the_oldest_entry_its_lazy_walk_names_the_only_copy_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PLANTED: 'a' is first in line (oldest stamp) but the walk marks it spared only as its last step."""
    entries = {tmp_path / name: size for name, size in (('a', 40), ('b', 30), ('c', 20))}
    monkeypatch.setattr(floor, 'free_bytes', lambda _v: 100 - sum(entries.values()))
    gone: list[str] = []
    only: set[Path] = set()

    def evict(path: Path) -> None:
        gone.append(path.name)
        del entries[path]

    def walk() -> Iterator[tuple[int, Path, int]]:
        yield 2, tmp_path / 'b', 30
        yield 3, tmp_path / 'c', 20
        only.add(tmp_path / 'a')
        yield 1, tmp_path / 'a', 40

    floor.keep(tmp_path, walk(), Floor(40), evict=evict, keep=tmp_path / 'c', spare=only)
    assert gone == ['b']  # 10 free -> a is spared though oldest -> b goes -> 40 free: the floor holds
