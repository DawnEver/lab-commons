"""The box refuses a run whose volume is below the machine's free-space floor, and warns under the watermark.

The refusal is driven over a PLANTED TWO-VOLUME machine (measured 2026-12-01 on a consumer's host): the ledger, the
uv cache and the machine home on a small volume that is short, the checkout and its environments on a roomy one.
It must name the short volume, its shortfall to the byte, who declares the floor, and holders that live THERE.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

import lab_commons.compute.floor as floor_module
from lab_commons.box import disk, ledger, reclaimable
from lab_commons.box.demand import Refused
from lab_commons.config import CONFIG_ENV
from lab_commons.headroom import Floor

_GIB = 1024**3
_MIB = 1024**2
_FLOOR = Floor(bytes=50 * _GIB)


def _free(monkeypatch: pytest.MonkeyPatch, gib: float) -> None:
    monkeypatch.setattr(floor_module, 'free_bytes', lambda _volume: int(gib * _GIB))


@pytest.fixture(autouse=True)
def _quick_walks(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refusal measures this box's real holders (its uv cache, its temp): bounded here, as it is in production."""
    monkeypatch.setattr(reclaimable, 'BUDGET_S', 0.05)


class _Machine:
    """Two planted volumes under one directory: ``small`` (ledger, uv cache, machine home) and ``roomy`` (the tree)."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.small, self.roomy = root / 'small', root / 'roomy'
        self.ledger = self.small / 'home' / 'state' / 'box.sqlite'
        self.tree = self.roomy / 'repo'
        self.uv = self.small / 'uv-cache'
        self.kits = self.small / 'home' / 'kits'
        self.venvs = self.tree / '.venvs'
        for folder, mib in ((self.uv, 5), (self.kits, 2), (self.venvs, 9), (self.ledger.parent, 0)):
            folder.mkdir(parents=True)
            (folder / 'blob').write_bytes(b'\0' * (mib * _MIB))
        self.free = {self.small: 50 * _GIB - 1000, self.roomy: 664 * _GIB}
        monkeypatch.setenv('UV_CACHE_DIR', str(self.uv))
        monkeypatch.setattr(tempfile, 'tempdir', str(self.roomy / 'temp'))
        monkeypatch.setattr(floor_module, 'free_bytes', lambda volume: self.free[self._volume(volume)])

    def _volume(self, path: Path) -> Path:
        return self.small if self.small in (path, *path.parents) else self.roomy

    def device(self, path: Path) -> int | None:
        return 1 if self._volume(path) == self.small else 2

    def verdict(self, *, fills_uv: bool = False) -> tuple[str | None, str | None]:
        """A run in the tree; *fills_uv* says it also fills the uv cache (a dependency build)."""
        writes = {disk.TREE: self.tree, **({'the uv cache': self.uv} if fills_uv else {})}
        return disk.verdict(writes, _FLOOR, state=self.ledger, device=self.device, size=lambda _v: 1024 * _GIB)


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Machine:
    return _Machine(tmp_path, monkeypatch)


def test_a_roomy_volume_is_neither_refused_nor_warned(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """PLANTED CONTROL: well above twice the floor, the verdict is clear."""
    _free(monkeypatch, 500)
    assert disk.verdict({disk.TREE: tmp_path}, _FLOOR) == (None, None)


def test_the_reported_host_is_admitted_the_floor_is_measured_where_the_run_writes(machine: _Machine) -> None:
    """THE MEASURED CASE: the state volume at 50.0 GiB, the volume the run writes with 664 GiB free. Admitted.

    The state volume is judged for what a database needs, and it has fifty times that; the run fills the other one.
    """
    assert machine.free[machine.small] < _FLOOR.bytes, 'the floor: the state volume IS under the cache floor'
    assert machine.verdict() == (None, None)


def test_a_written_volume_under_its_floor_is_refused_naming_that_volume(machine: _Machine) -> None:
    """PLANTED CONTROL: the tree's volume is short -- its own holders are named, the uv cache on the other is not."""
    machine.free = {machine.small: 664 * _GIB, machine.roomy: 3 * _GIB}
    refusal, warning = machine.verdict()
    assert warning is None
    assert refusal is not None
    assert f'the working directory {machine.tree}' in refusal
    assert 'the box ledger' not in refusal
    assert f"the checkout's venvs {machine.venvs} holds 9.0 MiB" in refusal
    assert 'uv cache' not in refusal
    assert '[storage] free_floor of the machine file' in refusal
    assert 'Freeing space on another volume changes nothing here' in refusal


def test_a_state_volume_under_the_states_own_need_is_refused_naming_it(machine: _Machine) -> None:
    """The ledger's volume keeps STATE_NEED, declared once; its holders are the ones that live there."""
    machine.free = {machine.small: disk.STATE_NEED - 1000, machine.roomy: 664 * _GIB}
    refusal, _ = machine.verdict()
    assert refusal is not None
    assert f'the box ledger {machine.ledger}' in refusal
    assert 'the working directory' not in refusal
    assert '(1000 bytes) short of' in refusal
    assert 'lab_commons.box.disk.STATE_NEED' in refusal
    assert '[storage] free_floor' not in refusal, 'the cache floor is not what this volume is held to'
    assert f'the uv cache {machine.uv} holds 5.0 MiB' in refusal
    assert '`uv cache prune`' in refusal
    assert 'a door is missing' in refusal
    assert f'home/kits {machine.kits} holds 2.0 MiB' in refusal
    assert refusal.index('the uv cache') < refusal.index('home/kits'), 'largest first'
    assert str(machine.venvs) not in refusal
    assert 'venvs' not in refusal
    assert 'worktree' not in refusal
    assert _FLOOR.bytes > disk.STATE_NEED


def test_a_run_that_fills_the_uv_cache_keeps_the_cache_floor_on_its_volume(machine: _Machine) -> None:
    """The same host, a step that fills the uv cache: THAT volume is one the run writes, so it keeps the floor."""
    refusal, _ = machine.verdict(fills_uv=True)
    assert refusal is not None
    assert f'the uv cache {machine.uv}' in refusal
    assert '[storage] free_floor of the machine file' in refusal


def test_two_sizes_that_round_alike_are_told_apart_to_the_byte(machine: _Machine) -> None:
    """Measured: ``50.0 GiB free, below the floor 50.0 GiB``. The free space, the floor and the shortfall differ."""
    refusal, _ = machine.verdict(fills_uv=True)
    assert refusal is not None
    assert f'({50 * _GIB - 1000} bytes) free' in refusal
    assert f'the floor 50.000 GiB ({50 * _GIB} bytes)' in refusal
    assert '(1000 bytes) short of' in refusal


def test_the_refusal_names_who_declares_the_floor(machine: _Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    """Undeclared, it says so and names the default; declared, it quotes the value. Both name the machine file."""
    monkeypatch.setenv(CONFIG_ENV, str(machine.small / 'no-machine-file.toml'))
    undeclared, _ = machine.verdict(fills_uv=True)
    assert undeclared is not None
    assert 'undeclared there, so the default "50 GiB"' in undeclared
    file = machine.small / 'config.toml'
    file.write_text('[storage]' + chr(10) + 'free_floor = "50 GiB"' + chr(10), encoding='utf-8')
    monkeypatch.setenv(CONFIG_ENV, str(file))
    declared, _ = machine.verdict(fills_uv=True)
    assert declared is not None
    assert str(file) in declared
    assert "declared '50 GiB'" in declared


def test_a_volume_with_no_family_holder_says_so(machine: _Machine) -> None:
    machine.free = {machine.small: disk.STATE_NEED - 1000, machine.roomy: 664 * _GIB}
    for folder in (machine.uv, machine.kits):
        (folder / 'blob').unlink()
    refusal, _ = machine.verdict()
    assert refusal is not None
    assert 'No regenerable holder of the family lives on that volume' in refusal


def test_a_walk_cut_at_its_bound_reports_at_least(tmp_path: Path) -> None:
    """A refusal takes seconds, never minutes: a holder too large to walk in its bound is sized as a lower bound."""
    for name in ('a', 'b', 'c'):
        (tmp_path / name).mkdir()
        (tmp_path / name / 'blob').write_bytes(b'\0' * _MIB)
    ticks = iter(range(100))
    count, whole = reclaimable.size(tmp_path, budget_s=1.5, clock=lambda: float(next(ticks)))
    assert not whole
    assert count < 3 * _MIB
    assert reclaimable.size(tmp_path) == (3 * _MIB, True), 'PLANTED CONTROL: within its bound the walk is whole'


def test_under_the_watermark_warns_but_admits_and_measures_no_holder(machine: _Machine) -> None:
    """The warning is said at every admission, so it walks nothing: the volume, the watermark and the declarer."""
    machine.free = {machine.small: 664 * _GIB, machine.roomy: 70 * _GIB}
    refusal, warning = machine.verdict()
    assert refusal is None
    assert warning is not None
    assert 'under the watermark 100.000 GiB' in warning
    assert str(machine.tree) in warning
    assert '[storage] free_floor of the machine file' in warning
    assert 'holds' not in warning


def test_the_watermark_never_exceeds_what_the_volume_can_hold(machine: _Machine) -> None:
    """forge-a1 2026-12-10: a 96 GiB volume, 74 GiB free, warned under a 100 GiB watermark at every admission."""
    machine.free = {machine.small: 664 * _GIB, machine.roomy: 74 * _GIB}
    writes = {disk.TREE: machine.tree}
    small = disk.verdict(writes, _FLOOR, state=machine.ledger, device=machine.device, size=lambda _v: 96 * _GIB)
    assert small == (None, None), 'halfway from the 50 GiB floor to 96 GiB is 73 GiB: 74 GiB free is clear'
    machine.free[machine.roomy] = 72 * _GIB
    _, warning = disk.verdict(writes, _FLOOR, state=machine.ledger, device=machine.device, size=lambda _v: 96 * _GIB)
    assert warning is not None
    assert 'under the watermark 73.000 GiB' in warning
    assert disk.watermark(50 * _GIB, 1024 * _GIB) == 100 * _GIB, 'a roomy volume keeps twice the floor'


def test_one_volume_is_measured_once(tmp_path: Path) -> None:
    """Two paths on one device are one volume; a path not yet created is measured at its nearest parent."""
    found = disk.volumes({disk.LEDGER: tmp_path, disk.TREE: tmp_path / 'not' / 'yet'})
    assert [path for path, _roles in found] == [tmp_path]
    assert 'the box ledger' in found[0][1]
    assert 'the working directory' in found[0][1]


def test_hold_refuses_at_once_on_a_full_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ledger, 'free_floor', lambda: _FLOOR)
    _free(monkeypatch, 0.5)
    with (
        pytest.raises(Refused, match='below the free-space floor') as caught,
        ledger.hold({'cpu': 1, 'mem_gb': 0.1}, 60, 'disk-test', queue_s=0, key='k'),
    ):
        pass
    assert 'the working directory' in str(caught.value)


def test_hold_admits_when_the_volume_is_roomy(monkeypatch: pytest.MonkeyPatch) -> None:
    """PLANTED CONTROL: the same hold on a roomy volume is admitted."""
    monkeypatch.setattr(ledger, 'free_floor', lambda: _FLOOR)
    _free(monkeypatch, 500)
    with ledger.hold({'cpu': 1, 'mem_gb': 0.1}, 60, 'disk-test', queue_s=0, key='k') as claim:
        assert claim.id


@pytest.mark.parametrize(
    ('argv', 'freeing'),
    [
        (['cargo', 'clean'], True),
        (['C:/rust/bin/cargo.exe', '+nightly', 'clean', '--target-dir', 'x'], True),
        (['uv', 'cache', 'prune'], True),
        (['python', '-m', 'dev_lab.dev.venvprune', '--apply'], True),
        (['python3.14', '-m', 'dev_lab.dev.tmpsweep', '--apply'], True),
        (['cargo', 'build', '--release'], False),
        (['cargo', 'test', '-p', 'clean'], False),
        (['uv', 'sync'], False),
        (['python', 'dev_lab.dev.venvprune'], False),
        ([], False),
    ],
)
def test_a_command_is_classified_by_whether_it_only_frees_space(argv: list[str], *, freeing: bool) -> None:
    assert disk.frees(argv) is freeing


def test_at_the_floor_a_cleanup_is_admitted_and_a_build_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """2026-12-16 deadlock: 49 GiB free of a 50 GiB floor refused the boxed ``cargo clean`` the refusal named."""
    monkeypatch.setattr(ledger, 'free_floor', lambda: _FLOOR)
    _free(monkeypatch, 49)
    with ledger.hold({'cpu': 1, 'mem_gb': 0.1}, 60, 'cargo clean', queue_s=0, key='k', frees=True) as claim:
        assert claim.id
    assert 'admitted under the free-space floor, it only frees space' in capsys.readouterr().err
    with (
        pytest.raises(Refused, match='below the free-space floor'),
        ledger.hold({'cpu': 1, 'mem_gb': 0.1}, 60, 'cargo build', queue_s=0, key='k'),
    ):
        pass
