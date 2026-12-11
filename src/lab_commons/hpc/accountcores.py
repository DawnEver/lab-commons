"""A SLURM ACCOUNT'S CORE CEILING IS MEASURED, NOT DECLARED.

User ruling 2026-12-10 (toolchain, translated): "uon-free's CPU ceiling is 96; the ceiling should be measured".

THE MEASUREMENT is the association's own ``GrpTRES`` cpu (``sacctmgr show assoc ... format=...,grptres``), read by
the one probe every standing already makes (:data:`lab_commons.hpc.slurm.PROBE_COMMAND`;
:attr:`lab_commons.hpc.slurm.Quota.grp_cpus`, uncapped by the QOS) and taken by :func:`of_snapshot`. The forge's
cluster standing (``dev_lab.dev.forgeslurm``) :func:`record` s it each tick, with its time, in
``slurm-account-cores.json`` under the machine home's ``state`` part; :func:`recorded` reads it back, and
:func:`lab_commons.hpc.grants.load_grants` applies it to every grant it returns, so admission, plan and gather all
read the same ceiling.

A RECORDED MEASUREMENT IS THE ONE SOURCE (user ruling 2026-12-10, translated: "once read, the cpu figure is kept
for good -- it does not change; the single source of truth"). It never expires; a probe reading a different value
replaces it and says so once (old -> new, time).

THE PRECEDENCE (:func:`measured_ceiling`): the grant's own ``concurrent_cores`` (an override), else the account's
recorded ``GrpTRES`` cpu (with its measurement time), else -- only while the account was never measured -- its
declared ``slurm_accounts.<a>.cores``, else the role default; each fallback says "not yet measured".
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final

from lab_commons.compute.durable import durable_text, read_table
from lab_commons.home import part
from lab_commons.log import emit

if TYPE_CHECKING:
    from lab_commons.hpc.grants import Grant
    from lab_commons.hpc.slurm import Snapshot

__all__ = [
    'STORE',
    'MeasuredCores',
    'measured_ceiling',
    'measured_grants',
    'of_snapshot',
    'record',
    'recorded',
]

#: The file under the machine home's ``state`` part holding each account's last measurement.
STORE: Final = 'slurm-account-cores.json'


@dataclass(frozen=True)
class MeasuredCores:
    """One account's ``GrpTRES`` cpu as measured at *at*; ``cpus`` ``None``: the association sets no cpu limit."""

    account: str
    cpus: int | None
    at: datetime


def of_snapshot(snapshot: Snapshot, at: datetime) -> MeasuredCores:
    """The account ceiling *snapshot* (one probe of one account) measured at *at*."""
    grp = snapshot.quota.grp_cpus
    return MeasuredCores(snapshot.quota.account, None if grp is None else int(grp), at)


def _store(path: Path | None) -> Path:
    return path or part('state') / STORE


def record(measured: Iterable[MeasuredCores], path: Path | None = None) -> list[str]:
    """Keep each measurement as its account's one record; a changed value replaces it and is said once.

    An account not measured now keeps its own record; an unchanged value keeps its first measurement time.
    Returns the changes said (``"uon-free GrpTRES cpu 90 -> 96, measured <time>"``).
    """
    store = _store(path)
    table = read_table(store)
    changes = []
    for one in measured:
        held = table.get(one.account)
        if isinstance(held, dict) and held.get('cpus') == one.cpus:
            continue
        if isinstance(held, dict):
            changes.append(f'{one.account} GrpTRES cpu {held.get("cpus")} -> {one.cpus}, measured {_stamp(one.at)}')
        table[one.account] = {'cpus': one.cpus, 'at': one.at.isoformat()}
    for change in changes:
        emit(change, err=True)
    durable_text(store, json.dumps(table, indent=1, sort_keys=True))
    return changes


def recorded(path: Path | None = None) -> dict[str, MeasuredCores]:
    """Every account's last measurement; ``{}`` when none was ever taken on this machine."""
    return {
        account: MeasuredCores(account, row.get('cpus'), datetime.fromisoformat(row['at']))
        for account, row in read_table(_store(path)).items()
        if isinstance(row, dict) and 'at' in row
    }


def _stamp(at: datetime) -> str:
    return at.strftime('%Y-%m-%dT%H:%MZ')


def measured_ceiling(grant: Grant, measured: Mapping[str, MeasuredCores]) -> Grant:
    """*grant* with its concurrent-core ceiling and source under the precedence above (the module docstring).

    Derived from the grant's declared tiers alone, so applying it twice (a grant from :func:`load_grants` re-held
    by the standing) gives the same grant.
    """
    if grant.cores_override is not None:
        return grant
    account = grant.slurm_account
    one = measured.get(account)
    if one is not None and one.cpus is not None:
        said = f'{account} GrpTRES cpu = {one.cpus}, measured {_stamp(one.at)}'
        if grant.account_cores is not None and grant.account_cores != one.cpus:
            said += f'; the declared slurm_accounts.{account} cores = {grant.account_cores} disagrees and yields'
        return replace(grant, concurrent_cores=one.cpus, concurrent_cores_source=said)
    if one is None:
        why = f'{account} GrpTRES cpu not yet measured'
        if grant.account_cores is not None:
            return replace(grant, concurrent_cores_source=f'{account} cores = {grant.account_cores} (declared; {why})')
    else:
        why = f'{account} GrpTRES sets no cpu, measured {_stamp(one.at)}'
    from lab_commons.hpc.grants import DEFAULT_VERIFICATION_CONCURRENT_CORES, VERIFICATION_ROLE  # noqa: PLC0415 -- grants loads this module

    if grant.role != VERIFICATION_ROLE:
        return replace(grant, concurrent_cores=None, concurrent_cores_source='')
    cores = DEFAULT_VERIFICATION_CONCURRENT_CORES
    return replace(grant, concurrent_cores=cores, concurrent_cores_source=f'verification default {cores} ({why})')


def measured_grants(probed: Sequence[tuple[Grant, Snapshot]]) -> list[tuple[Grant, Snapshot]]:
    """Each probed grant held to its account's ceiling measured by that very probe, the measurement recorded.

    The forge's cluster standing calls it each tick, so later grant readers (:func:`recorded`) hold to it too.
    """
    now = datetime.now(UTC)
    record(of_snapshot(snapshot, now) for _, snapshot in probed)
    held = recorded()  # the one record: an unchanged value keeps its first measurement time
    return [(measured_ceiling(grant, held), snapshot) for grant, snapshot in probed]
