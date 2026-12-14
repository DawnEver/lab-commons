"""User 2026-12-10 (toolchain): an account's CI core ceiling is MEASURED (``GrpTRES cpu``), never declared."""

from __future__ import annotations

import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lab_commons.hpc.accountcores import MeasuredCores, measured_ceiling, of_snapshot, record, recorded
from lab_commons.hpc.grants import load_grants
from lab_commons.hpc.slurm import parse_snapshot

FIXTURE = (Path(__file__).parent / '_hpc_fixtures' / 'cluster-2026-10-08.txt').read_text(encoding='utf-8')
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
DECLARED = """
[clusters.c]
hosts = ["h"]
partitions = ["defq"]
slurm_accounts = { s = { billed = false } }

[[grant]]
user = "me"
cluster = "c"
slurm_account = "s"
role = "verification"
"""


def _grant(declared: str = DECLARED, extra: str = '') -> object:
    return load_grants(tomllib.loads('reach = ["verification"]\n' + declared + extra)).grants[0]


def test_the_probe_reads_the_associations_grptres_cpu_uncapped_by_the_qos() -> None:
    snapshot = parse_snapshot(FIXTURE, 'acct-free')
    assert of_snapshot(snapshot, NOW) == MeasuredCores('acct-free', 96, NOW)


def test_a_recorded_measurement_beats_the_declared_account_cores_and_says_so() -> None:
    measured = {'s': MeasuredCores('s', 96, NOW - timedelta(hours=1))}
    grant = measured_ceiling(_grant(), measured)
    assert grant.concurrent_cores == 96
    assert grant.concurrent_cores_source == 's GrpTRES cpu = 96, measured 2026-12-10T11:00Z'
    declared = _grant(DECLARED.replace('billed = false', 'billed = false, cores = 90'))
    told = measured_ceiling(declared, measured)
    assert told.concurrent_cores == 96
    assert 'declared slurm_accounts.s cores = 90 disagrees' in told.concurrent_cores_source
    agrees = _grant(DECLARED.replace('billed = false', 'billed = false, cores = 96'))
    assert 'disagrees' not in measured_ceiling(agrees, measured).concurrent_cores_source


def test_the_grants_own_concurrent_cores_overrides_the_measurement() -> None:
    measured = {'s': MeasuredCores('s', 96, NOW)}
    own = measured_ceiling(_grant(extra='concurrent_cores = 32\n'), measured)
    assert (own.concurrent_cores, own.concurrent_cores_source) == (32, '[[hpc.grant]] concurrent_cores = 32')


def test_a_record_never_expires_and_only_a_never_measured_account_falls_back() -> None:
    """User 2026-12-10: "it does not change; the single source of truth" -- a year-old record still binds."""
    declared = _grant(DECLARED.replace('billed = false', 'billed = false, cores = 90'))
    missing = measured_ceiling(declared, {})
    assert missing.concurrent_cores == 90
    assert missing.concurrent_cores_source == 's cores = 90 (declared; s GrpTRES cpu not yet measured)'
    old = {'s': MeasuredCores('s', 96, NOW - timedelta(days=365))}
    assert measured_ceiling(declared, old).concurrent_cores == 96, 'a record never goes stale'
    default = measured_ceiling(_grant(), {})
    assert default.concurrent_cores == 16, 'PLANTED CONTROL: never measured, never declared: the role default'
    assert default.concurrent_cores_source == 'verification default 16 (s GrpTRES cpu not yet measured)'


def test_a_changed_value_replaces_the_record_and_is_said_once(capsys: pytest.CaptureFixture[str]) -> None:
    later = NOW + timedelta(hours=1)
    assert record([MeasuredCores('s', 90, NOW)]) == [], 'a first measurement is no change'
    assert record([MeasuredCores('s', 90, later)]) == []
    assert recorded()['s'].at == NOW, 'an unchanged value keeps its first measurement time'
    assert record([MeasuredCores('s', 96, later)]) == ['s GrpTRES cpu 90 -> 96, measured 2026-12-10T13:00Z']
    assert recorded()['s'] == MeasuredCores('s', 96, later)
    assert record([MeasuredCores('s', 96, later + timedelta(hours=1))]) == [], 'said once'
    assert capsys.readouterr().err.count('90 -> 96') == 1


def test_the_measurement_persists_with_its_time_and_load_grants_reads_it() -> None:
    record([MeasuredCores('s', 96, NOW)])
    assert recorded() == {'s': MeasuredCores('s', 96, NOW)}
    record([MeasuredCores('t', None, NOW)])
    assert set(recorded()) == {'s', 't'}, 'one account recorded never drops another'
    assert _grant().concurrent_cores == 96, 'every reader of the grants reads the measured ceiling'
