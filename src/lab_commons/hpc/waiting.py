"""Why a queued shard waits: its Slurm reason, the limits that apply, and what the account runs and queues.

``status`` asks these on the SAME ``ssh`` call as its ``sacct`` (:func:`lab_commons.hpc.sacct.states_with`), so
the door costs no extra login. Without it a pending batch was a wall: ``PENDING=20`` and no cause, while raw ``ssh``
is refused by the family's hook. Ada, 2026-12-11: 27 of the caller's 16-CPU shards pended on ``Priority`` -- the
costed account's other users queue thousands of CPUs ahead -- beside ``GrpTRES cpu=600`` on the caller's
association, which Slurm charges with RUNNING jobs only (80 CPU). Nothing here writes.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final

from lab_commons.hpc.sacct import expand_tasks

__all__ = ['Waiting', 'parse_waiting', 'pending_reasons', 'waiting_command', 'waiting_lines']

#: ``123_4`` or the unsplit ``123_[5-9%4]`` of an array task, as ``squeue -r`` prints it.
_TASK: Final = re.compile(r'^(\d+)_(\d+|\[[^\]]*\])$')


def waiting_command(job_ids: Sequence[str], slurm_account: str) -> str:
    """Each pending shard's reason, the caller's association and QOS limits, and the account's running/pending CPUs.

    The account rows cover EVERY user of *slurm_account* (``%u``): a shared account's other users are named apart
    from the caller's own jobs. Without an account only the caller's own jobs (``--me``) are read.
    """
    ids = ','.join(shlex.quote(job_id) for job_id in job_ids)
    account = shlex.quote(slurm_account)
    who = f'-A {account}' if slurm_account else '--me'
    assoc = f' account={account}' if slurm_account else ''
    return (
        f'echo "@@@ reasons"; squeue -h -r -t PENDING -j {ids} -o "%i|%r"; '
        f'echo "@@@ assoc"; sacctmgr -nP show assoc user=$USER{assoc} '
        'format=account,qos,grptres,maxtres,maxjobs,maxsubmit; '
        'echo "@@@ qos"; sacctmgr -nP show qos format=name,grptres,maxtrespu,maxjobspu,maxsubmitpu; '
        f'echo "@@@ jobs"; squeue -h -r {who} -t PENDING,RUNNING -o "%u|%T|%C|%q"; '
        'echo "@@@ me"; echo "$USER"'
    )


@dataclass(frozen=True)
class Waiting:
    """One grant's answer to :func:`waiting_command`."""

    #: Each job id's pending shards and the Slurm reason each waits on (``Priority``, ``AssocGrpCpuLimit``, ...).
    reasons: dict[str, dict[int, str]] = field(default_factory=dict)
    #: The limits that apply, rendered: the caller's association rows and the QOS they use, empty fields dropped.
    limits: tuple[str, ...] = ()
    #: CPUs by ``(whose, state)``: whose is ``'you'`` or ``'others'``, state ``RUNNING``/``PENDING``.
    cpus: dict[tuple[str, str], float] = field(default_factory=dict)
    #: How many other users hold jobs on the account.
    others: int = 0


def _sections(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in text.splitlines():
        if line.startswith('@@@ '):
            current = sections.setdefault(line[4:].strip(), [])
        elif current is not None and line.strip():
            current.append(line.strip())
    return sections


def _named(names: Sequence[str], values: Sequence[str]) -> str:
    return ' '.join(f'{n}={v}' for n, v in zip(names, values, strict=False) if v)


def parse_waiting(text: str) -> Waiting:
    """:func:`waiting_command`'s output as a :class:`Waiting`."""
    sections = _sections(text)
    reasons: dict[str, dict[int, str]] = {}
    for line in sections.get('reasons', []):
        task, _, reason = line.partition('|')
        match = _TASK.match(task)
        if match:
            shards = expand_tasks(match.group(2)) if match.group(2).startswith('[') else [int(match.group(2))]
            reasons.setdefault(match.group(1), {}).update(dict.fromkeys(shards, reason))
    used_qos: set[str] = set()
    limits = []
    for row in sections.get('assoc', []):
        account, qos, *rest = (row.split('|') + [''] * 6)[:6]
        used_qos.update(q for q in qos.split(',') if q)
        said = _named(('GrpTRES', 'MaxTRES', 'MaxJobs', 'MaxSubmit'), rest)
        limits.append(f'assoc {account}: {said or "no limit"}')
    me = next(iter(sections.get('me', [])), '')
    cpus: dict[tuple[str, str], float] = {}
    others: set[str] = set()
    for row in sections.get('jobs', []):
        user, state, count, qos = (row.split('|') + [''] * 4)[:4]
        whose = 'you' if user == me else 'others'
        if whose == 'others':
            others.add(user)
        cpus[whose, state] = cpus.get((whose, state), 0.0) + float(count or 0)
        if whose == 'you' and qos:
            used_qos.add(qos)
    for row in sections.get('qos', []):
        name, *rest = row.split('|')
        if name in used_qos:
            said = _named(('GrpTRES', 'MaxTRESPU', 'MaxJobsPU', 'MaxSubmitPU'), rest)
            limits.append(f'qos {name}: {said or "no limit"}')
    return Waiting(reasons=reasons, limits=tuple(limits), cpus=cpus, others=len(others))


def waiting_lines(grant: str, waiting: Waiting) -> list[str]:
    """*grant*'s limits and what its account runs and queues, yours apart from other users'."""

    def cpu(whose: str, state: str) -> str:
        return f'{waiting.cpus.get((whose, state), 0.0):g}'

    load = f'you run {cpu("you", "RUNNING")} CPU, pend {cpu("you", "PENDING")} CPU'
    if waiting.others:
        load += f'; {waiting.others} other users run {cpu("others", "RUNNING")} CPU, '
        load += f'pend {cpu("others", "PENDING")} CPU'
    return [f'{grant}: limits: {"; ".join(waiting.limits) or "none read"}', f'{grant}: account now: {load}']


def pending_reasons(job_ids: Sequence[str], waiting: Waiting) -> dict[str, int]:
    """How many of *job_ids*' pending shards wait on each reason; a later submission supersedes, shard by shard."""
    merged: dict[int, str] = {}
    for job_id in job_ids:
        merged.update(waiting.reasons.get(job_id, {}))
    counts: dict[str, int] = {}
    for reason in merged.values():
        counts[reason] = counts.get(reason, 0) + 1
    return counts
