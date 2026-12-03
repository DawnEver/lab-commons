"""The machine file's resource facts, read in their one home: ``[reserve]`` margins and ``[capabilities]`` seats."""

from __future__ import annotations

import json
import math
import sys
import tomllib
from pathlib import Path

import pytest

from lab_commons.box import GB, Capacity, Holding
from lab_commons.box.machine import (
    DEFAULT_CPU_MARGIN,
    DEFAULT_CPU_MARGIN_SHARE,
    DEFAULT_MEM_MARGIN,
    RULED_SEATS,
    UNLIMITED,
    DeclaredProgram,
    declared,
    own_reserve,
    programs,
    provided,
    reserve_table,
    seat_count,
)
from lab_commons.box.providers import seat_sizes
from lab_commons.box.supply import Reading, room


def test_the_own_reserve_is_the_declared_margin_capped_at_the_box() -> None:
    """What the user USES is measured (lab_commons.box.supply); the reserve is only the margin above it."""
    table = reserve_table({})
    assert table.mem_margin == DEFAULT_MEM_MARGIN == 0.10
    total = {'cpu': 16.0, 'mem_gb': 64.0}
    assert own_reserve(total, table) == {'cpu': DEFAULT_CPU_MARGIN, 'mem_gb': 6.4}
    assert own_reserve({'cpu': 0.5, 'mem_gb': 64.0}, reserve_table({'cpu_margin_share': 1}))['cpu'] == 0.5, (
        'never more than the box'
    )


def test_a_small_host_keeps_a_share_of_its_cores_not_a_whole_core() -> None:
    """An idle 2-core box must admit 1 core: a fixed 1-core margin left it 0.96 (forge-amd2, 2026-11-04)."""
    table = reserve_table({})
    assert DEFAULT_CPU_MARGIN_SHARE == 0.25
    assert own_reserve({'cpu': 2.0, 'mem_gb': 1.0}, table)['cpu'] == 0.5, 'a quarter of a 2-core box'
    assert own_reserve({'cpu': 4.0, 'mem_gb': 1.0}, table)['cpu'] == DEFAULT_CPU_MARGIN, 'the margin from 4 cores up'
    assert own_reserve({'cpu': 2.0, 'mem_gb': 1.0}, reserve_table({'cpu_margin_share': 1}))['cpu'] == 1.0, 'opt out'


def test_an_idle_two_core_box_lends_one_core() -> None:
    """The planted control: the measured room an idle 2-core box offers a 1-core claim."""
    from lab_commons.box.supply import Reading, room  # noqa: PLC0415

    kept = own_reserve({'cpu': 2.0, 'mem_gb': 1.0}, reserve_table({}))['cpu']
    capacity = Capacity(cpu=2.0 - kept, mem_bytes=1 << 30, seats={}, kept_cpu=kept)
    idle = Reading(cores=2.0, idle_cores=1.96, total_bytes=1 << 31, available_bytes=1 << 31)
    assert room(capacity, [], idle)['cpu'] >= 1.0
    busy = Reading(cores=2.0, idle_cores=1.2, total_bytes=1 << 31, available_bytes=1 << 31)
    assert room(capacity, [], busy)['cpu'] < 1.0, 'a box already busy with one core still refuses'


def test_the_reserve_table_declares_margins_and_refuses_the_rest() -> None:
    table = reserve_table({'cpu_margin': 2, 'mem_margin': 0.5})
    assert (table.cpu_margin, table.mem_margin) == (2.0, 0.5)
    assert reserve_table({'cpu_margin_share': 0.5}).cpu_margin_share == 0.5
    for bad in ({'delegates': ['bob']}, {'mem_margin': 1.5}, {'cpu_margin': -1}, {'cpu_margin_share': 1.5}):
        with pytest.raises(ValueError, match=r'\[reserve\]'):
            reserve_table(bad)


def test_the_machine_file_declares_what_this_host_provides() -> None:
    assert provided({'jmag': {'seats': 4}, 'workstation': {}}) == {'jmag': {'seats': 4}, 'workstation': {}}
    assert provided({}) == {}


@pytest.mark.parametrize('table', [{'jmag': 4}, {'jmag': {'seats': 0}}, {'jmag': {'seats': 'four'}}, {'Linux': {}}])
def test_a_malformed_capability_is_refused_by_name(table: dict[str, object]) -> None:
    with pytest.raises(ValueError, match=r'\[capabilities'):
        provided(table)


@pytest.mark.parametrize(
    ('name', 'remedy'), [('dev_checkout', 'workstation'), ('node', 'workstation'), ('ai_lab', 'reviewruntime')]
)
def test_a_retired_capability_is_refused_by_name_with_its_remedy(name: str, remedy: str) -> None:
    """No alias: a host still declaring a retired name is told what replaced it, never read as a resource."""
    with pytest.raises(ValueError, match=rf'\[capabilities\.{name}\] is retired: .*{remedy}'):
        provided({'workstation': {}, name: {}})


def _capabilities(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    config = tmp_path / 'config.toml'
    monkeypatch.setenv('LAB_COMMONS_CONFIG', str(config))
    config.write_text(body, encoding='utf-8')


def _argv(code: str) -> str:
    return json.dumps([sys.executable, '-c', code])


def test_a_seat_count_is_measured_by_its_supply_probe_over_the_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _capabilities(
        tmp_path,
        monkeypatch,
        f'[capabilities.jmag]\nseats = 5\nsupply = {_argv("print(2)")}\n[capabilities.femm]\nseats = 1\n',
    )
    assert seat_sizes() == ({'jmag': 2, 'femm': 1}, {}), 'measured beats declared; no probe is the declaration'
    assert Capacity.read().seats == {'jmag': 2, 'femm': 1}


def test_a_supply_probe_that_cannot_say_lends_nothing_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed probe is NOT the declaration: the seat keeps its size but is blind, and room lends none of it."""
    _capabilities(
        tmp_path, monkeypatch, f'[capabilities.jmag]\nseats = 5\nsupply = {_argv("import sys; sys.exit(3)")}\n'
    )
    sizes, blind = seat_sizes()
    assert sizes == {'jmag': 5}
    assert 'supply probe' in blind['jmag']
    assert Capacity.read().blind == blind
    _capabilities(tmp_path, monkeypatch, f'[capabilities.jmag]\nseats = 5\nsupply = {_argv("print(chr(120))")}\n')
    assert 'jmag' in seat_sizes()[1], 'PLANTED CONTROL: output that is no count is no measurement'


def test_the_declared_capabilities_are_named_without_running_a_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A table names its capability; its supply probe is never run (a probe that ran would leave the marker)."""
    marker = tmp_path / 'probed'
    probe = _argv(f'open({str(marker)!r}, "w").close(); print(2)')
    _capabilities(tmp_path, monkeypatch, f'[capabilities.jmag]\nseats = 5\nsupply = {probe}\n[capabilities.femm]\n')
    assert declared() == frozenset({'jmag', 'femm'})
    assert not marker.exists(), 'declared() runs no supply probe'
    _capabilities(tmp_path, monkeypatch, '[capabilities]\n')
    assert declared() == frozenset(), 'PLANTED CONTROL: an empty [capabilities] names nothing'


@pytest.mark.parametrize('body', ['[capabilities]\njmag = 4\n', '[capabilities.jmag]\nseats = 0\n'])
def test_a_malformed_declared_capability_is_refused_as_provided_refuses_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    _capabilities(tmp_path, monkeypatch, body)
    with pytest.raises(ValueError, match=r'\[capabilities') as by_provided:
        provided(tomllib.loads(body)['capabilities'])
    with pytest.raises(ValueError, match=r'\[capabilities') as by_declared:
        declared()
    assert str(by_declared.value) == str(by_provided.value)


def test_a_malformed_supply_is_refused_by_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _capabilities(tmp_path, monkeypatch, '[capabilities.jmag]\nseats = 1\nsupply = "lmstat"\n')
    with pytest.raises(ValueError, match=r'capabilities\.jmag.*supply'):
        seat_sizes()


def test_an_unlimited_seat_count_is_no_cap_and_a_count_still_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``seats = "unlimited"`` (FEMM 5, user ruling 2026-11-27) sizes as no cap: no claim is refused for its seat.

    PLANTED CONTROL: an integer count beside it still caps -- the same holdings leave it none.
    """
    _capabilities(
        tmp_path, monkeypatch, f'[capabilities.femm]\nseats = "{UNLIMITED}"\n[capabilities.jmag]\nseats = 2\n'
    )
    sizes, blind = seat_sizes()
    assert sizes == {'femm': math.inf, 'jmag': 2}
    assert blind == {}
    held = [
        Holding(what=f'run {pid}', pid=pid, cpu=0, mem_bytes=0, seats={'femm': 50, 'jmag': 1}, deadline=0.0)
        for pid in (1, 2)
    ]
    idle = Reading(cores=8.0, idle_cores=8.0, total_bytes=16 * GB, available_bytes=16 * GB, usage={})
    free = room(Capacity(cpu=8.0, mem_bytes=16 * GB, seats=sizes), held, idle)
    assert free['femm'] == math.inf
    assert free['jmag'] == 0


@pytest.mark.parametrize('typo', ['infinite', 'Unlimited', 'inf', ''])
def test_a_seat_string_other_than_unlimited_is_refused_by_name(typo: str) -> None:
    with pytest.raises(
        ValueError, match=rf'\[capabilities\.femm\] seats = {typo!r}: declare a positive int or "unlimited"'
    ):
        provided({'femm': {'seats': typo}})
    assert seat_count('femm', UNLIMITED) == math.inf
    assert seat_count('femm', 3) == 3


def test_maxwell_is_ruled_one_seat() -> None:
    """Maxwell is ONE seat on every machine (user ruling 2026-11-28): any other count is refused by name.

    PLANTED CONTROL: 1 passes, and an unruled tool still takes "unlimited".
    """
    assert seat_count('maxwell', 1) == 1
    assert RULED_SEATS == {'maxwell': 1}
    for other in (UNLIMITED, 2, 3):
        with pytest.raises(ValueError, match=r'\[capabilities\.maxwell\] seats = .*maxwell is ruled 1 seat'):
            seat_count('maxwell', other)
    assert seat_count('femm', UNLIMITED) == math.inf


def test_the_declared_programs_are_the_vendor_rows_with_seats_home_and_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dev host's rendered seats, an HPC account's bare rows (withheld), optional home/version; no marker."""
    _capabilities(
        tmp_path,
        monkeypatch,
        '[capabilities.jmag]\nseats = 4\nhome = "C:/JMAG"\nversion = "24.1"\n'
        '[capabilities.mapdl]\n[capabilities.openfoam]\nseats = "unlimited"\n[capabilities.workstation]\n',
    )
    assert programs() == (
        DeclaredProgram('jmag', 4, home='C:/JMAG', version='24.1'),
        DeclaredProgram('mapdl', None),
        DeclaredProgram('openfoam', math.inf),
    )
    _capabilities(tmp_path, monkeypatch, '[capabilities.workstation]\n')
    assert programs() == (), 'PLANTED CONTROL: a marker row declares no program'
