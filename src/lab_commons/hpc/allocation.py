"""How much of the pool a SESSION may hold -- derived from Slurm, or overridden by one forge record.

AN ALLOCATION BETWEEN SESSIONS IS TEMPORARY AND NEVER LIVES IN A MACHINE FILE (user ruling 2026-10-17).

THE DEFAULT IS DERIVED. The pool is MEASURED: the sum of every account's ``GrpTRES`` ceiling
(``sacctmgr``; Ada: ``cpu=96, mem=360G`` per account). The sessions sharing it are the ACTIVE ones -- each
tag holding pending or running tasks in ``squeue -r`` on any account (:func:`active`); no registry, no
heartbeat, Slurm is the source of truth. Jobs without a tag are one more stream, :data:`UNTAGGED` (the forge
alarms on them). The pool is divided by MAX-MIN FAIRNESS, work-conserving (:func:`fair`): every other stream
is held to what it holds now, the asking session's demand is unbounded, so an idle session takes nothing
and its share lends out, and two busy sessions meet at equal halves. Past its share a session's new
submissions WAIT (:func:`session_room` gives them no room); nothing is ever cancelled.

THE OVERRIDE IS ONE RECORD, :data:`RECORD`, on the forge's records home; only its WRITER, the verb deciding
shares, is the forge's (``python -m dev_lab.dev.hpcaccount allocate``). Its shape:
``{"expires"?: <UTC iso>, "sessions": {name: {cpus, mem_gb, tasks?, task_cpus?, task_mem_gb?}}}``.
An expiry is optional (user ruling 2026-12-20: "allocating a task should not set an upper time limit"): a record
without one holds until it is cleared or rewritten. While it is in force it FIXES the named sessions' shares; the
remainder -- the pool less what each named session uses of its share, floored at 0 -- is divided by the same max-min
among the unnamed active streams, untagged included, so a named session's slack lends out exactly as a derived share's
does. Expired or absent, the derived default stands.

THE SAME RECORD CARRIES THE ONLY CROSS-BORROW (user ruling 2026-10-30). By default research and verify accounts
never borrow from each other, in either direction: a research submit never lands on a verify account
(:func:`lab_commons.hpc.affinity.place`) and a research seat never claims a forge verify part. The user opts in
by naming a direction in the record's ``borrow`` list (:data:`BORROWS`); it holds until the record expires
(:func:`borrowing`), and a record without it borrows nothing.

THE SAME RECORD ASSIGNS RESEARCH ACCOUNTS TO TASKS (user ruling 2026-12-03, #705). Its ``accounts`` map,
``{"<research account>": ["<task>", ...]}``, is the integrator's allocation of each research seat to the tasks whose
pinned requests it runs (``allocate --assign <account>=<task>``). It is MANY-TO-MANY (user ruling 2026-12-20): one
account may serve several tasks, and several accounts may list one task. It holds while the record is in force
(:func:`assignment`), and an account it does not name is unassigned.

THE SAME RECORD NARROWS WHAT A VERIFY ACCOUNT CLAIMS FOR A WHILE (user ruling 2026-12-23). Its ``claims`` table,
``{"until": <UTC iso>, "refs": {<key>: ["<branch>", ...]}}``, holds an account to the tests of those branches
(:func:`claiming`); runs under way finish. A key is ``ACCOUNT/REPO``, ``ACCOUNT``, ``*/REPO`` (every account, that
repository) or ``*``; the first of these the table holds decides alone. ``["none"]`` claims no branch at all: the word,
never an empty list, which every reader refuses. IT CARRIES ITS OWN EXPIRY, always: it lapses alone, and the record's
shares and assignments beside it stay. It never lived in the account file: who uses what is an allocation.

Every submitter -- any agent, any tool, a human's ``python -m lab_commons.hpc plan|submit|retry|run submit``
and the forge alike -- reads the same record under its own ``$LC_HPC_SESSION``
(:func:`resolve`, user ruling 2026-10-23: it is a runtime fact about the account).

THE READER IS A PORT. The record lives where the forge keeps records, and hpc never reaches the forge, so the
forge installs the one reader as an entry point in :data:`READER` (:func:`recorded`); none installed, or a
forge that cannot be read, leaves the share derived -- the default, never a guessed override.
"""

from __future__ import annotations

import json
import math
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from importlib.metadata import entry_points
from typing import Final, NamedTuple

from lab_commons.hpc.config import Cost
from lab_commons.hpc.grants import Machine, Session
from lab_commons.hpc.slurm import Held, Snapshot

__all__ = [
    'BORROWS',
    'EVERY_ACCOUNT',
    'NO_BRANCH',
    'READER',
    'RECORD',
    'RESEARCH_BORROWS_VERIFY',
    'UNTAGGED',
    'VERIFY_BORROWS_RESEARCH',
    'Allocation',
    'Claims',
    'active',
    'assignment',
    'borrowing',
    'claiming',
    'derived',
    'fair',
    'parse',
    'parse_assigns',
    'parse_claims',
    'parse_shares',
    'pool',
    'recorded',
    'render',
    'resolve',
    'session_for',
    'session_room',
]

#: The one override record's name on the forge records home.
RECORD: Final = 'hpc-allocation.json'

#: The entry-point group of the one record reader: a callable returning the record's bytes, ``None`` if absent;
#: a forge it cannot read raises :class:`OSError`.
READER: Final = 'lab_commons.hpc.allocation'

#: The stream every job without a session tag counts as.
UNTAGGED: Final = 'untagged'

#: A research submission may land on a verify account.
RESEARCH_BORROWS_VERIFY: Final = 'research->verify'
#: A research seat may claim a forge verify part.
VERIFY_BORROWS_RESEARCH: Final = 'verify->research'
#: Every direction the record's ``borrow`` list may name; anything else is refused by name.
BORROWS: Final = frozenset({RESEARCH_BORROWS_VERIFY, VERIFY_BORROWS_RESEARCH})

#: The account of a ``claims`` key that stands for every verify account the table does not name itself.
EVERY_ACCOUNT: Final = '*'
#: The word a ``claims`` key lists alone to claim no branch.
NO_BRANCH: Final = 'none'


class Claims(NamedTuple):
    """What holds an account back: the record's *key*, the only *branches* it claims (empty: none), and its end."""

    key: str
    branches: frozenset[str]
    until: datetime


@dataclass(frozen=True)
class Allocation:
    """The override: session caps, cross-borrow directions and research account tasks, until *expires*.

    *expires* is UTC; ``None`` holds until the record is cleared.
    """

    expires: datetime | None
    sessions: Mapping[str, Session]
    borrow: frozenset[str] = frozenset()
    accounts: Mapping[str, frozenset[str]] = field(default_factory=dict[str, frozenset[str]])
    #: ``ACCOUNT[/REPO]`` (:data:`EVERY_ACCOUNT` for any) -> the only branches whose tests it claims until
    #: *claims_until*, or :data:`NO_BRANCH` alone.
    claims: Mapping[str, frozenset[str]] = field(default_factory=dict[str, frozenset[str]])
    claims_until: datetime | None = None
    #: Why the record's ``accounts`` were not read (empty: they were); see :func:`parse`.
    fault: str = ''

    def in_force(self, now: datetime) -> bool:
        """Whether the record decides at *now*: it names no expiry, or *now* is before it."""
        return self.expires is None or now < self.expires


def _none_alone(claims: Mapping[str, frozenset[str]]) -> None:
    """Refuse, naming its key, a list holding :data:`NO_BRANCH` beside a branch."""
    for key, refs in claims.items():
        if NO_BRANCH in refs and len(refs) > 1:
            beside = ', '.join(sorted(refs - {NO_BRANCH}))
            msg = f'claims {key!r}: {NO_BRANCH} claims no branch, so it stands alone, not beside {beside}; keep one'
            raise ValueError(msg)


def _claims(raw: object) -> tuple[dict[str, frozenset[str]], datetime | None]:
    """The record's ``claims`` table and its expiry; a table without a zoned ``until`` is refused by name."""
    if raw is None:
        return {}, None
    refs = raw.get('refs') if isinstance(raw, dict) else None
    until = raw.get('until') if isinstance(raw, dict) else None
    ends = datetime.fromisoformat(until) if isinstance(until, str) else None
    whole = isinstance(refs, dict) and all(isinstance(v, list) and v for v in refs.values())
    if not isinstance(refs, dict) or not whole or ends is None or ends.tzinfo is None:
        msg = f'{RECORD}: claims {raw!r} is not {{"until": <UTC iso>, "refs": {{account[/repo]: [branch, ...]}}}}'
        raise ValueError(msg)
    claims = {str(key): frozenset(map(str, names)) for key, names in refs.items()}
    _none_alone(claims)
    return claims, ends


def parse(text: str) -> Allocation:
    """:data:`RECORD`'s JSON; a malformed record is refused by name."""
    raw = json.loads(text)
    expires = None if raw.get('expires') is None else datetime.fromisoformat(raw['expires'])
    if expires is not None and expires.tzinfo is None:
        msg = f'{RECORD}: expires {raw["expires"]!r} names no timezone; write it in UTC'
        raise ValueError(msg)
    borrow = frozenset(raw.get('borrow', ()))
    if borrow - BORROWS:
        msg = f'{RECORD}: borrow {sorted(borrow - BORROWS)} names no direction; one of {sorted(BORROWS)}'
        raise ValueError(msg)
    sessions = {name: Session(name, **caps) for name, caps in raw.get('sessions', {}).items()}
    claims, claims_until = _claims(raw.get('claims'))
    accounts = raw.get('accounts', {})
    if not isinstance(accounts, dict) or not all(
        isinstance(v, list) and v and all(isinstance(t, str) and t for t in v) for v in accounts.values()
    ):
        # THE ACCOUNTS ONLY GRANT RESEARCH BORROWING: an unreadable map borrows nothing, and never stops the
        # sessions and borrow directions beside it (a stale record once stalled every cluster run).
        fault = (
            f'{RECORD}: accounts {accounts!r} is not a map of research account -> list of task names; no research '
            'account borrows until it is rewritten with `dev_lab.dev.hpcaccount allocate --until <utc> '
            '--assign <account>=<task>` (or `allocate --clear`)'
        )
        return Allocation(expires, sessions, borrow, {}, claims, claims_until, fault)
    tasks = {str(k): frozenset(map(str, v)) for k, v in accounts.items()}
    return Allocation(expires, sessions, borrow, tasks, claims, claims_until)


def render(allocation: Allocation) -> str:
    """The record's JSON; an unset optional cap is left out."""
    sessions = {
        name: {k: v for k, v in asdict(session).items() if k not in {'name', 'fixed'} and v is not None}
        for name, session in sorted(allocation.sessions.items())
    }
    expires = allocation.expires
    record: dict[str, object] = {} if expires is None else {'expires': expires.astimezone(UTC).isoformat()}
    record |= {'sessions': sessions}
    record |= {'borrow': sorted(allocation.borrow)} if allocation.borrow else {}
    for account, tasks in allocation.accounts.items():
        if not isinstance(tasks, frozenset) or not all(isinstance(t, str) and t for t in tasks):
            msg = f'{RECORD}: account {account!r} -> {tasks!r} is not a set of task names; write each with --assign'
            raise TypeError(msg)
    accounts = {account: sorted(tasks) for account, tasks in sorted(allocation.accounts.items()) if tasks}
    record |= {'accounts': accounts} if accounts else {}
    if allocation.claims:
        if allocation.claims_until is None:
            msg = f'{RECORD}: claims name no end; a narrowing always lapses by itself'
            raise ValueError(msg)
        refs = {key: sorted(names) for key, names in sorted(allocation.claims.items())}
        record |= {'claims': {'until': allocation.claims_until.astimezone(UTC).isoformat(), 'refs': refs}}
    return json.dumps(record, indent=2)


def borrowing(record: str | None, *, now: datetime) -> frozenset[str]:
    """The cross-borrow directions *record* allows at *now*: none without one, or once it has expired."""
    if record is None:
        return frozenset()
    allocation = parse(record)
    return allocation.borrow if allocation.in_force(now) else frozenset()


def claiming(record: str | None, account: str, repo: str, *, now: datetime) -> Claims | None:
    """What *record* holds verify *account* to in repository *repo* (its bare name) at *now*; ``None``: it claims any.

    The most specific key decides alone: ``ACCOUNT/REPO``, ``ACCOUNT``, ``*/REPO``, ``*``.
    """
    if record is None:
        return None
    held = parse(record)
    until = held.claims_until
    if until is None or now >= until:
        return None
    keys = (f'{account}/{repo}', account, f'{EVERY_ACCOUNT}/{repo}', EVERY_ACCOUNT)
    key = next((one for one in keys if one in held.claims), None)
    return None if key is None else Claims(key, held.claims[key] - {NO_BRANCH}, until)


def assignment(record: str | None, account: str, *, now: datetime) -> tuple[frozenset[str], str]:
    """``(tasks, why)``: the tasks *record* assigns research *account* to at *now*, else none and why.

    *why* is ``unassigned`` (no record, or the record names no such account) or ``expired``.
    """
    if record is None:
        return frozenset(), 'unassigned'
    allocation = parse(record)
    tasks = allocation.accounts.get(account, frozenset())
    if not tasks:
        return frozenset(), allocation.fault or 'unassigned'
    return (tasks, '') if allocation.in_force(now) else (frozenset(), 'expired')


def parse_assigns(words: Sequence[str]) -> dict[str, frozenset[str]]:
    """``account=task`` words into an ``accounts`` map, each account's tasks gathered; a half-word is refused."""
    accounts: dict[str, frozenset[str]] = {}
    for word in words:
        account, _, task = word.partition('=')
        if not account or not task:
            msg = f'{word!r}: write each assignment as <research account>=<task>'
            raise ValueError(msg)
        accounts[account] = accounts.get(account, frozenset()) | {task}
    return accounts


def parse_claims(words: Sequence[str]) -> dict[str, frozenset[str]]:
    """``[ACCOUNT][/REPO]=BRANCH|none`` or bare ``BRANCH|none`` words into a ``claims`` map; a half-word is refused.

    Only the part before ``=`` is a selector: a branch name holds slashes of its own.
    """
    claims: dict[str, frozenset[str]] = {}
    for word in words:
        head, named, tail = word.partition('=')
        selector, ref = (head, tail) if named else (EVERY_ACCOUNT, head)
        account, slash, repo = selector.partition('/')
        if not selector or not ref or bool(slash) != bool(repo) or '/' in repo:
            msg = (
                f'{word!r}: write each claim as <branch>, <verify account>=<branch>, <verify account>/<repo>=<branch> '
                f'or /<repo>=<branch>, <repo> a bare name and <branch> or the word {NO_BRANCH}; Git Bash rewrites a '
                "leading / into a path: write '*/<repo>=<branch>' there"
            )
            raise ValueError(msg)
        key = f'{account or EVERY_ACCOUNT}{slash}{repo}'
        claims[key] = claims.get(key, frozenset()) | {ref}
    _none_alone(claims)
    return claims


def parse_shares(words: Sequence[str]) -> dict[str, Session]:
    """``name=cpus/mem_gb`` words into sessions."""
    shares = {}
    for word in words:
        name, _, caps = word.partition('=')
        cpus, _, mem_gb = caps.partition('/')
        try:
            shares[name] = Session(name, cpus=float(cpus), mem_gb=float(mem_gb))
        except ValueError as bad:
            msg = f'{word!r}: write each share as name=cpus/mem_gb ({bad})'
            raise ValueError(msg) from bad
    return shares


def session_for(name: str | None, record: str | None, *, now: datetime) -> Session | None:
    """*name*'s session: the record's caps while it is unexpired (unnamed: derived from the remainder), else derived."""
    if name is None:
        return None
    if record is None:
        return Session(name)
    allocation = parse(record)
    if not allocation.in_force(now):
        return Session(name)
    if name in allocation.sessions:
        return allocation.sessions[name]
    fixed = tuple((n, x.cpus or 0.0, x.mem_gb or 0.0) for n, x in sorted(allocation.sessions.items()))
    return Session(name, fixed=fixed)


def recorded() -> bytes | None:
    """:data:`RECORD` through the installed :data:`READER`; none installed or none recorded is ``None``."""
    for point in entry_points(group=READER):
        return point.load()()
    return None


#: Faults :func:`resolve` has reported: each is said once per process.
_REPORTED: set[str] = set()


def resolve(machine: Machine, read: Callable[[], bytes | None] | None = None) -> Machine:
    """*machine* with its session's share from the record *read* returns (default :func:`recorded`).

    A session already capped stays; a forge that cannot be read leaves the share derived.
    """
    session = machine.session
    if session is None or session.cpus is not None or session.mem_gb is not None:
        return machine
    try:
        held = (read or recorded)()
    except OSError, ValueError:
        held = None
    text = None if held is None else held.decode('utf-8')
    if text is not None and (fault := parse(text).fault) and fault not in _REPORTED:
        _REPORTED.add(fault)
        sys.stderr.write(f'[allocation] {fault}\n')
    return replace(machine, session=session_for(session.name, text, now=datetime.now(UTC)))


def active(snapshots: Sequence[Snapshot]) -> dict[str, Held]:
    """What each stream holds, pending and running, across every account; untagged jobs are :data:`UNTAGGED`."""
    held: dict[str, Held] = {}
    for snapshot in snapshots:
        for tag, usage in snapshot.usage.items():
            name = tag or UNTAGGED
            held[name] = held.get(name, Held()) + usage
    return held


def pool(snapshots: Sequence[Snapshot]) -> tuple[float, float]:
    """The pool's CPUs and memory (MB): every account's measured ceiling summed; an unbounded one is ``inf``."""
    cpus = [s.quota.cpus for s in snapshots]
    mem = [s.quota.mem_mb for s in snapshots]
    return (
        math.inf if None in cpus else sum(c for c in cpus if c is not None),
        math.inf if None in mem else sum(m for m in mem if m is not None),
    )


def fair(capacity: float, demands: Mapping[str, float]) -> dict[str, float]:
    """Max-min fair shares of *capacity*: the smallest demands are met in full, the rest split what is left."""
    if math.isinf(capacity):
        return dict(demands)
    shares: dict[str, float] = {}
    left = capacity
    waiting = sorted(demands, key=lambda name: demands[name])
    while waiting:
        each = left / len(waiting)
        name = waiting[0]
        if demands[name] > each:
            shares.update(dict.fromkeys(waiting, each))
            break
        shares[name] = demands[name]
        left -= demands[name]
        waiting.pop(0)
    return shares


def derived(
    name: str, snapshots: Sequence[Snapshot], fixed: Sequence[tuple[str, float, float]] = ()
) -> tuple[float, float]:
    """*name*'s derived caps -- CPUs and memory (GB) -- its max-min share among the active streams.

    The share is of the pool less what each *fixed* (named) session USES of its fixed share, floored at 0.
    """
    held = active(snapshots)
    named = {n: (cpus, mem_gb) for n, cpus, mem_gb in fixed}
    cpus, mem_mb = pool(snapshots)
    for n, (cap_cpus, cap_gb) in named.items():
        used = held.get(n, Held())
        cpus = max(0.0, cpus - min(cap_cpus, used.cpus))
        mem_mb = max(0.0, mem_mb - min(cap_gb * 1024, used.mem_mb))
    others = {tag: h for tag, h in held.items() if tag != name and tag not in named}
    by_cpu = fair(cpus, {name: math.inf, **{tag: h.cpus for tag, h in others.items()}})
    by_mem = fair(mem_mb, {name: math.inf, **{tag: h.mem_mb for tag, h in others.items()}})
    return by_cpu[name], by_mem[name] / 1024


def session_room(session: Session | None, snapshots: Sequence[Snapshot], cost: Cost) -> int | None:
    """Tasks of *cost* *session* may still start: its share less what its tag holds on EVERY account; ``None`` uncapped.

    The accounts are one pool (user ruling 2026-10-17), so the session is counted across all of them, pending
    tasks included. Its share is the override record's caps, else derived from Slurm now
    (:func:`derived`). A task past a per-task ceiling is refused; one that fits is
    never refused, only held to 0.
    """
    if session is None:
        return None
    over = [
        f'{name} {asked:g} > {ceiling:g}'
        for name, asked, ceiling in (
            ('cpus', cost.cpus, session.task_cpus),
            ('mem_gb', cost.mem_gb, session.task_mem_gb),
        )
        if ceiling is not None and asked > ceiling
    ]
    if over:
        msg = f'session {session.name!r}: one task asks past its per-task ceiling ({", ".join(over)})'
        raise ValueError(msg)
    cpus, mem_gb = (session.cpus, session.mem_gb)
    if cpus is None or mem_gb is None:
        cpus, mem_gb = derived(session.name, snapshots, session.fixed)
    held = sum((s.usage.get(session.name, Held()) for s in snapshots), Held())
    left = [
        math.inf if session.tasks is None else session.tasks - held.tasks,
        (cpus - held.cpus) // cost.cpus if cost.cpus else math.inf,
        (mem_gb * 1024 - held.mem_mb) // (cost.mem_gb * 1024) if cost.mem_gb else math.inf,
    ]
    least = min(left)
    return None if math.isinf(least) else max(0, int(least))
