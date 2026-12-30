"""Every cache lookup is logged, and a miss says WHY (v1 ruling D125 F3, D41).

A hit rate with no miss reason cannot tell a broken cache from a changed input. :meth:`ResultStore.lookup` asks
for a UNIT (not a bare hash), so the store knows the unit's facts; it appends one JSONL line per lookup to
``<root>/lookups.jsonl`` with OpenTelemetry-style names, and a miss names the facts that differ from the nearest
unit of the same engine and entry it has seen -- ``version``, ``files.<name>``, ``params.<name>`` -- or says the unit
is new, was invalidated (with the tombstone's reason) or was evicted.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from test_compute_store import Shared

from lab_commons.compute import store as store_module
from lab_commons.compute.model import Demand
from lab_commons.compute.store import LOOKUPS, Record, Result, ResultStore
from lab_commons.compute.unit import Engine, Unit


def _unit(version: str = '1', rpm: float = 3000.0, mesh: Path | None = None) -> Unit:
    inputs: dict[str, object] = {'rpm': rpm} if mesh is None else {'rpm': rpm, 'mesh': mesh}
    return Unit(Engine('vendor.solve', version), 'pkg.mod:fn', inputs, ('out.txt',), Demand(cpu=1, mem_gb=0.1), 60)


def _put(store: ResultStore, unit: Unit, files: dict[str, Path]) -> Result:
    record = Record(
        unit.unit_hash(files), unit.engine.name, unit.version, 'env', 'h1', 't0', 't1', '', local_only=False
    )
    return store.put_files({'out.txt': b'x'}, record)


def _lines(store: ResultStore) -> list[dict[str, object]]:
    return [json.loads(line) for line in (store.root / LOOKUPS).read_text(encoding='utf-8').splitlines()]


def test_a_hit_and_a_first_miss_are_logged(tmp_path: Path) -> None:
    store = ResultStore(tmp_path / 'store')
    unit = _unit()
    assert store.lookup(unit, {}) is None
    _put(store, unit, {})
    assert isinstance(store.lookup(unit, {}), Result)
    miss, hit = _lines(store)
    assert miss['cache.result'] == 'miss'
    assert miss['cache.miss.reason'] == 'new'
    assert miss['cache.key'] == unit.unit_hash({})
    assert hit['cache.result'] == 'hit'
    assert hit['cache.tier'] == 'local'
    assert hit['code.function'] == 'pkg.mod:fn'
    assert hit['event.name'] == 'cache.lookup'


def test_a_miss_names_the_engine_version_that_changed(tmp_path: Path) -> None:
    store = ResultStore(tmp_path / 'store')
    _put(store, _unit('1'), {})
    store.lookup(_unit('1'), {})
    assert store.lookup(_unit('2'), {}) is None
    miss = _lines(store)[-1]
    assert miss['cache.miss.reason'] == 'changed'
    assert miss['cache.miss.changed'] == ['version']


def test_a_miss_names_the_input_file_and_parameter_that_changed(tmp_path: Path) -> None:
    store = ResultStore(tmp_path / 'store')
    mesh = tmp_path / 'a.msh'
    mesh.write_text('one', encoding='utf-8')
    store.lookup(_unit(mesh=mesh), {'mesh': mesh})
    mesh.write_text('two', encoding='utf-8')
    store.lookup(_unit(mesh=mesh), {'mesh': mesh})
    assert _lines(store)[-1]['cache.miss.changed'] == ['files.mesh']
    store.lookup(_unit(rpm=4000.0, mesh=mesh), {'mesh': mesh})
    assert _lines(store)[-1]['cache.miss.changed'] == ['params.rpm']


def test_a_miss_after_invalidation_carries_the_tombstones_reason(tmp_path: Path) -> None:
    store = ResultStore(tmp_path / 'store')
    unit = _unit()
    _put(store, unit, {})
    store.lookup(unit, {})
    store.invalidate(unit.unit_hash({}), 'wrong material card', host='h1')
    store.lookup(unit, {})
    miss = _lines(store)[-1]
    assert miss['cache.miss.reason'] == 'invalidated'
    assert miss['cache.miss.detail'] == 'wrong material card'


def test_a_seen_unit_with_no_result_is_named_not_new(tmp_path: Path) -> None:
    """PLANTED CONTROL: a unit looked up before but never stored (or evicted) is not reported as new."""
    store = ResultStore(tmp_path / 'store')
    unit = _unit()
    store.lookup(unit, {})
    store.lookup(unit, {})
    assert [line['cache.miss.reason'] for line in _lines(store)] == ['new', 'absent']


def test_lookups_reads_the_log_back_in_order(tmp_path: Path) -> None:
    """The public reader yields each logged line, oldest first, and nothing before the first lookup."""
    store = ResultStore(tmp_path / 'store')
    assert list(store.lookups()) == []
    unit = _unit()
    store.lookup(unit, {})
    _put(store, unit, {})
    store.lookup(unit, {})
    assert list(store.lookups()) == _lines(store)
    assert [line['cache.result'] for line in store.lookups()] == ['miss', 'hit']


def test_a_run_of_misses_reads_each_seen_unit_once_and_never_fsyncs_its_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # B88: a 72-pose run spent 38.5 s reopening every seen unit's facts on each miss and fsynced each new one.
    store = ResultStore(tmp_path / 'store')
    reads: list[Path] = []
    fsyncs: list[int] = []
    real_read, real_fsync = Path.read_bytes, os.fsync
    monkeypatch.setattr(Path, 'read_bytes', lambda self, *a, **k: reads.append(self) or real_read(self, *a, **k))
    monkeypatch.setattr(os, 'fsync', lambda fd: fsyncs.append(fd) or real_fsync(fd))
    misses = 20
    for rpm in range(misses):
        assert store.lookup(_unit(rpm=float(rpm)), {}) is None
    assert not [p for p in reads if '.facts' in p.parts]
    assert not fsyncs
    assert _lines(store)[-1]['cache.miss.changed'] == ['params.rpm']


def test_facts_written_by_another_process_are_read_when_the_lineage_moves(tmp_path: Path) -> None:
    store = ResultStore(tmp_path / 'store')
    store.lookup(_unit(rpm=1.0), {})
    # Plain file IO, as another process writes it: this process's view of the lineage never hears of the unit.
    (lineage,) = (store.root / '.facts').iterdir()
    other = _unit('2', rpm=1.0).identity({})
    (lineage / f'{other.key}.json').write_text(other.canonical, encoding='utf-8')
    stamp = lineage.stat().st_mtime_ns + 10**9  # the directory moves visibly however coarse its clock
    os.utime(lineage, ns=(stamp, stamp))
    assert store.lookup(_unit('2', rpm=5.0), {}) is None
    assert _lines(store)[-1]['cache.miss.changed'] == ['params.rpm']


def test_a_miss_reads_the_shared_tiers_graves_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shared = Shared(tmp_path / 'forge')
    asked: list[str] = []
    real = shared.graves
    monkeypatch.setattr(shared, 'graves', lambda unit_hash: asked.append(unit_hash) or real(unit_hash))
    assert ResultStore(tmp_path / 'store', shared=shared).lookup(_unit(), {}) is None
    assert asked == [_unit().unit_hash({})]


def test_a_concurrent_lookup_whose_facts_file_is_held_open_keeps_the_installed_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows refuses replacing a file a reader holds open; two lookups of one unit write the same facts (B108)."""
    store = ResultStore(tmp_path / 'store')
    unit = _unit()
    store.lookup(unit, {})
    real = store_module.atomic_write

    def held_open(target: Path, data: bytes) -> Path:
        if target.is_file():
            raise PermissionError(13, 'held open', str(target))
        return real(target, data)

    monkeypatch.setattr(store_module, 'atomic_write', held_open)
    monkeypatch.setattr(store_module, '_SEEN', {})
    assert store.lookup(unit, {}) is None


def test_a_facts_file_that_cannot_be_read_now_is_read_by_the_next_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows refuses reading a file another thread is installing; the miss reason waits, the lookup does not fail."""
    store = ResultStore(tmp_path / 'store')
    near = _unit(rpm=1.0)
    store.lookup(near, {})
    refused = {f'{near.identity({}).key}.json'}
    real = Path.read_bytes

    def installing(self: Path) -> bytes:
        if self.name in refused:
            raise PermissionError(13, 'being installed', str(self))
        return real(self)

    monkeypatch.setattr(Path, 'read_bytes', installing)
    monkeypatch.setattr(store_module, '_SEEN', {})
    assert store.lookup(_unit('2', rpm=1.0), {}) is None
    assert _lines(store)[-1]['cache.miss.reason'] == 'new'
    refused.clear()
    # The partial reading must not stand as the lineage's.
    assert store.lookup(near, {}) is None
    assert _lines(store)[-1]['cache.miss.reason'] == 'absent'


def test_a_looked_up_units_facts_are_read_back_as_the_bytes_its_key_hashes(tmp_path: Path) -> None:
    store = ResultStore(tmp_path / 'store')
    unit = _unit()
    assert store.facts(unit.unit_hash({})) is None  # never looked up: nothing held
    store.lookup(unit, {})
    identity = unit.identity({})
    held = store.facts(identity.key)
    assert held is not None
    assert hashlib.sha256(held).hexdigest() == identity.key
    assert store.facts('0' * 64) is None


def test_a_facts_file_being_installed_is_read_once_the_installer_lets_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows refuses reading a file another thread is installing: facts() retries, never answers None for it."""
    store = ResultStore(tmp_path / 'store')
    unit = _unit()
    store.lookup(unit, {})
    key = unit.identity({}).key
    refusals = [PermissionError(13, 'being installed', key)] * 2
    real = Path.read_bytes

    def installing(self: Path) -> bytes:
        if self.name == f'{key}.json' and refusals:
            raise refusals.pop()
        return real(self)

    monkeypatch.setattr(Path, 'read_bytes', installing)
    monkeypatch.setattr(store_module, '_FACTS_READ_WAIT', 0.0)
    held = store.facts(key)
    assert held is not None
    assert hashlib.sha256(held).hexdigest() == key
    assert not refusals


def test_a_facts_file_cut_by_a_power_loss_is_rewritten_by_the_next_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ResultStore(tmp_path / 'store')
    unit = _unit()
    store.lookup(unit, {})
    key = unit.identity({}).key
    (held,) = (store.root / '.facts').glob(f'*/{key}.json')
    held.write_bytes(held.read_bytes()[:-3])  # cut: no longer the bytes its name hashes
    assert store.facts(key) is None
    monkeypatch.setattr(store_module, '_SEEN', {})
    store.lookup(unit, {})
    restored = store.facts(key)
    assert restored is not None
    assert hashlib.sha256(restored).hexdigest() == key
