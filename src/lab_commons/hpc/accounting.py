"""``python -m lab_commons.hpc sacct --at <user@host> --job <id>... [--fields <Slurm columns>]``.

THE ONE NARROW DOOR for reading what Slurm accounted for a finished or running job -- its peak memory (MaxRSS),
its ask (ReqMem), its time and state -- since a bare ``ssh`` to a login host is refused (HPC-THROUGH-THE-DOOR) and
``status`` reads only the jobs of a job file's submission record.

- READ-ONLY: ONE ``sacct -u <user> -j <ids> -P -n`` is run; nothing is submitted, changed or cancelled.
- OWN JOBS ONLY: a job row whose owner is not the user is dropped, with its steps (a step row names no user and
  belongs to the job row before it).
- ``--fields`` names Slurm's own columns (letters only, comma-separated); ``JobID`` and ``User`` are always read.
- Each row prints as ``<JobID> <fields...>``, an empty value as ``-``.

Exit 2: usage or refusal (nothing read). Exit 1: a named job has no own row (the others still print), naming why.
"""

from __future__ import annotations

import argparse
import re
import shlex
from collections.abc import Callable
from typing import Final

from lab_commons.hpc.cancel import JOB_ID, TIMEOUT_S
from lab_commons.hpc.cluster import Runner, ssh_runner
from lab_commons.hpc.grants import AccessRefused, check_target
from lab_commons.log import emit, log

__all__ = ['DEFAULT_FIELDS', 'main', 'own_rows']

#: What the door reads when no ``--fields`` is given: the job's state, time, ask and peak resident memory.
DEFAULT_FIELDS: Final = ('State', 'Elapsed', 'ReqMem', 'MaxRSS')

#: A Slurm accounting column name.
_FIELD: Final = re.compile(r'^[A-Za-z]+$')

_ABSENT_DOOR: Final = (
    'sacct keeps a job only for the cluster`s accounting window, and only under the user who ran it -- '
    'check the id, and --at the user who submitted it'
)


class _Refused(Exception):
    """Nothing is read; the message names why (exit 2)."""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='python -m lab_commons.hpc sacct', description=__doc__.splitlines()[0])
    parser.add_argument('--at', help='ssh target user@host: the user whose jobs are read')
    parser.add_argument('--job', action='append', default=[], help='a job id to read (repeatable)')
    parser.add_argument('--fields', default=','.join(DEFAULT_FIELDS), help='Slurm accounting columns, comma-separated')
    parser.add_argument('--timeout', type=float, default=TIMEOUT_S, help=f'seconds for the remote read ({TIMEOUT_S:g})')
    return parser


def _validated(args: argparse.Namespace) -> tuple[str, list[str]]:
    """The acting user and the fields asked, else refused by name."""
    if not args.at:
        msg = 'name whose jobs to read: --at <user@host>'
        raise _Refused(msg)
    user, sep, _host = args.at.partition('@')
    if not sep or not user:
        msg = f'--at must be user@host, got {args.at!r}'
        raise _Refused(msg)
    if not args.job:
        msg = 'name what to read: --job <id>...'
        raise _Refused(msg)
    if bad := [j for j in args.job if not JOB_ID.fullmatch(j)]:
        msg = f'not a job id: {", ".join(map(repr, bad))} -- name it as --job <id>'
        raise _Refused(msg)
    fields = [f.strip() for f in args.fields.split(',') if f.strip()]
    if bad := [f for f in fields if not _FIELD.fullmatch(f)]:
        msg = f'not a sacct field: {", ".join(map(repr, bad))} -- name Slurm columns, e.g. {",".join(DEFAULT_FIELDS)}'
        raise _Refused(msg)
    check_target(args.at)
    return user, [f for f in fields if f not in {'JobID', 'User'}]


def own_rows(text: str, user: str) -> list[list[str]]:
    """Each row of *text* (``sacct -P -n -o JobID,User,...``) of *user*'s jobs and their steps, without User."""
    rows: list[list[str]] = []
    keeping = False
    for line in text.splitlines():
        cells = line.split('|')
        if len(cells) < 2:  # noqa: PLR2004 -- JobID and User lead every row
            continue
        job_id, owner = cells[0], cells[1]
        if owner:
            keeping = owner == user
        elif '.' not in job_id:
            keeping = False
        if keeping:
            rows.append([job_id, *cells[2:]])
    return rows


def main(argv: list[str], *, at: Callable[[str, float], Runner] = ssh_runner) -> int:
    """Print the accounting of the named own jobs; see the module docstring for exits."""
    try:
        args = _parser().parse_args(argv)
    except SystemExit as usage:
        return 2 if usage.code else 0
    try:
        user, fields = _validated(args)
    except (_Refused, AccessRefused) as refused:
        emit(f'sacct refused: {refused}', err=True)
        return 2
    columns = ','.join(['JobID', 'User', *fields])
    command = f'sacct -u {shlex.quote(user)} -j {",".join(args.job)} -P -n -o {shlex.quote(columns)}'
    rows = own_rows(at(args.at, args.timeout)(command, None), user)
    log(f'hpc sacct by {user} at {args.at}: {" ".join(args.job)}')
    emit(' '.join(['JobID', *fields]))
    for row in rows:
        emit(' '.join(cell or '-' for cell in row))
    found = {row[0].partition('.')[0].partition('_')[0] for row in rows}
    missing = [j for j in args.job if j.partition('_')[0] not in found]
    for job_id in missing:
        emit(f'no own job {job_id} in the accounting of {user} on {args.at} -- {_ABSENT_DOOR}', err=True)
    return 1 if missing else 0
