"""The ONE ledger of running claims on this machine, and the bounded wait to hold one.

THE DECISION IS THE ENGINE'S RULE ON WHAT THE BOX'S PROVIDERS MEASURED. A claim is written when
:func:`lab_commons.resources.admits` admits its demand on :func:`lab_commons.box.providers.measured` -- the box
less what is used outside the ledger -- less every claim held (D2, D3 2026-10-16; one resource path P1,
2026-10-26). There is no second fit rule here, and nothing is held back by configuration for anyone.

A CLAIM EXISTS ONLY FOR A RUNNING PROCESS. It is written when the launcher is admitted, deleted
when it leaves, and equals the run's declared :class:`~lab_commons.compute.model.Demand` -- which
phase 2 makes the kernel limit of that process. A claim therefore cannot be idle-but-held: what
it reserves is exactly what its process is allowed to use, and it ends no later than its
deadline. A row whose launcher is gone (pid absent, or its creation stamp differs: a recycled
pid) or whose deadline passed by more than :data:`GRACE_S` is reaped by the next admission, so
no crash leaves memory booked.

A SLOT WHOSE HOLDER'S TREE LOST ITS ROOT IS RECLAIMED (dev-lab #1222: ``timeout`` killed only a shell, and the
eight runs it forked waited here ~3.5 h for no one, refusing every other run of that session). Judged by creation
time, never by pid: a waiter records its LINEAGE (:func:`lab_commons.liveness.lineage`) as it queues and leaves
the queue, saying so (:class:`~lab_commons.box.demand.Orphaned`), the moment a process that started it is gone or
its number names another process. A holder past its bound (a claim's deadline plus :data:`GRACE_S`, a ticket's
give-up) whose own parent is gone or recycled (:func:`lab_commons.liveness.orphaned`) is not only dropped from the
ledger but STOPPED with its tree (:func:`lab_commons.proc.kill_process_tree`), and reported; one whose parent
lives is dropped and left to its own wall. A kept or external claim outlives its launcher by design and is never
judged so.

A WAITER HOLDS NOTHING. It takes a ticket, carrying its demand, that orders it in the queue and counts for
nothing in the room. A ticket that fits now is admitted past an earlier one that does not, unless holding it
would delay that earlier ticket's earliest start (:mod:`lab_commons.box.order`, the one ordering rule: backfill
by reservation, never starving); a claim holder is ordered behind no waiter. EVERY WAIT ENDS: a ticket waits
at most until the claims held when it arrived end (each by its deadline), and every waiter gives up at its own
``queue_s`` -- a required argument -- and its ticket is reaped with it.

A CLAIM MAY OUTLIVE ITS LAUNCHER IN TWO NAMED WAYS, and only those. :func:`hand_over` makes a vendor
process (a Designer, a solver started outside this tree) the claim's holder: the claim then lives and is
reaped with THAT process. :func:`persist` makes it EXTERNAL -- a job queued in a vendor scheduler, with no
process of ours to watch: it outlives its client until :func:`release` is called on terminal evidence, its
deadline passes, or its LIVENESS PROBE (an argv run by the reaper once its client is gone; exit 0 alive,
anything else dead) says the job is gone. Without the probe a dead job's claim held the box until its
deadline (the open defect "an external claim outlives its dead job").

A CLAIM MAY BE TAKEN BY ONE PROCESS AND RUN BY ANOTHER: :func:`take` admits it at once (no wait) and keeps
it with the taker -- a scheduler deciding to start a run -- and the run it spawns :func:`adopted` it: the row
moves to the run's pid with no second admission, so a run its scheduler admitted is never refused by the same
box a moment later, and it is released when the run ends (or reaped with whichever process holds it).

AN EXTERNAL JOB ON THIS BOX IS A CLAIM OF ITS REAL LOAD: :func:`external` admits a vendor scheduler's job that runs
HERE (a JMAG Job System job on this node) at the cores, memory, seat and lent slot it takes, and persists it with
its liveness probe -- so every later admission sees that load as held, not as a surprise in the OS reading.

A PERSON'S USE IS A DECLARED CLAIM (ruling 2026-10-25), never a reservation in configuration: :func:`declare`
writes a row for work no process of ours runs -- a person at Designer, a session -- with an EMPTY probe, so it
lives until its wall deadline or :func:`release`, whoever declared it exits. It is recorded, not admitted: the
person's work runs regardless, and every admission after it (a forge hold) gets only the room outside it.

AN EXTERNAL CLAIM'S KEY IS EXCLUSIVE: while a persisted claim under *key* lives, a new :func:`hold` under
the same key is refused at once with :class:`~lab_commons.box.demand.DuplicateKey` -- a study whose earlier
job is unresolved is not submitted twice. Each :class:`~lab_commons.box.demand.Holding` carries its ``id``,
``key`` and ``probe``, so ANY process can rebuild the claim (``holding.claim``) and :func:`release` it.

A TREE ALREADY INSIDE A CLAIM DOES NOT CLAIM AGAIN (:data:`INSIDE_ENV`, set on every boxed child): its
cores and memory are its enclosing claim's. Seats are still booked -- a license is not a share of a tree --
and a claim for a process OUTSIDE the tree (``outside=True``, a vendor) always books.

The file is SQLite in WAL mode, every decision inside ``BEGIN IMMEDIATE``: one writer at a time
across every process on the box, so two racing admissions cannot both see the same free room.
Location (:func:`box_path`): ``$LAB_COMMONS_BOX`` if set, else the machine home's ``state/box.sqlite``
(:func:`lab_commons.home.part`) on every platform -- one state root. One ledger per user's machine home
is one manager per MACHINE for the sessions of that user (agents, services, terminals); a machine-wide
directory would need root on POSIX, and on a single-user box the two coincide.

AN UNTRUSTED ROW PINS NOTHING (a consumer SR-20261016-031: a planted claim with a future time pinned every
seat). Every row this code writes starts now and ends within :data:`~lab_commons.box.demand.WALL_CEILING_S`;
a row starting in the future or ending past that is reaped on sight, live pid or not. And a ledger file
another user could write is refused at open (:func:`untrusted`): its rows carry liveness probes the reaper
RUNS, so a writable ledger would be code execution, not only a pinned seat.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import lab_commons.launch as _door
from lab_commons import hostenv
from lab_commons.box._store import BOX_ENV, box_path, untrusted
from lab_commons.box._store import connect as _connect
from lab_commons.box._store import immediate as _immediate
from lab_commons.box._store import read as _read
from lab_commons.box._store import scope as _scope
from lab_commons.box.demand import (
    GB,
    NOT_ADMITTED,
    WALL_CEILING_S,
    Capacity,
    Claim,
    DuplicateKey,
    Holding,
    NotAdmitted,
    Orphaned,
    Refused,
    checked,
    cores,
    mem_bytes,
    seats,
)
from lab_commons.box.devices import KINDS, NAMES, assign, oversized
from lab_commons.box.disk import TREE
from lab_commons.box.disk import verdict as disk_verdict
from lab_commons.box.machine import withheld
from lab_commons.box.order import RESERVE_S, blocks, reserves, unreachable
from lab_commons.box.outside import memory_account
from lab_commons.box.providers import Read, measured, size
from lab_commons.box.supply import Reading
from lab_commons.compute.model import Demand, Resources
from lab_commons.liveness import Lineage, creation_stamp, gone_from, lineage, orphaned, still_the_same_process
from lab_commons.log import emit
from lab_commons.proc import kill_process_tree
from lab_commons.resources.engine import admits
from lab_commons.storage import free_floor

__all__ = [
    'BOX_ENV', 'CPU_ENV', 'GRACE_S', 'INSIDE_ENV', 'POLL_S', 'PROBE_S', 'Read', 'adopted', 'box_path', 'claim_left_s',
    'declare', 'external', 'hand_over', 'hold', 'holdings', 'inside_a_claim', 'persist', 'reap', 'release', 'take',
    'untrusted',
]  # fmt: skip

#: Set on every boxed child to its run's key: a tree already inside a claim is not claimed twice.
INSIDE_ENV: Final = 'LAB_COMMONS_BOXED'

#: Set on every boxed child to the cores its claim declared: a worker pool inside sizes to them (declared == used).
CPU_ENV: Final = 'LAB_COMMONS_BOX_CPU'

#: Seconds a liveness probe of an external claim may take before it counts as "cannot say" (kept).
PROBE_S: Final = 10.0

#: Seconds past its deadline a claim is still honored: the enforcer's kill (phase 2) needs a
#: moment to land before the room is lent again.
GRACE_S: Final = 60.0

#: Seconds between a waiter's looks at the ledger.
POLL_S: Final = 0.5


def inside_a_claim() -> bool:
    """Whether this tree runs inside a claim LIVE on this box: :data:`INSIDE_ENV` names one held claim's key.

    The variable alone is not evidence: it is inherited and can be exported by hand, and a run excused on its word
    would run unbounded and unbooked.
    """
    key = os.environ.get(INSIDE_ENV)
    return bool(key) and any(one.key == key for one in holdings())


def claim_left_s(*, clock: Callable[[], float] = time.time) -> float | None:
    """The seconds this tree's claim has left before its deadline, else ``None`` outside any claim.

    The claim is the enclosing one :data:`INSIDE_ENV` names when it is live (a boxed child), else the soonest-ending
    claim this process holds itself; a passed deadline leaves 0. A run bounds its own work by it, so it stops and
    reports before the claim's wall ends it.
    """
    key, pid = os.environ.get(INSIDE_ENV), os.getpid()
    mine = [one.deadline for one in holdings() if (key and one.key == key) or one.pid == pid]
    return max(0.0, min(mine) - clock()) if mine else None


def holdings() -> list[Holding]:
    """Every LIVE claim in the ledger now, oldest first: the rows admission would count.

    The read reaps first (:func:`_reap`, no probe run: an external claim is left to the probing :func:`reap`),
    so a kept claim whose holder died -- gone, or its pid reborn as another process -- is never read as held
    (2026-11-16: a run killed by its shell timeout left a Designer claim reading the box full for ~23 h).
    """
    with closing(_connect()) as con:
        with _immediate(con):
            _reap(con, time.time())
        return _read(con)


#: Per table: the query listing ``(id, pid, created, end)`` and the delete of one row. Fixed text, no
#: interpolation: a claim ends at its deadline plus the grace, a ticket when its waiter gives up.
_REAPABLE: Final = (
    ('SELECT id, pid, created, deadline + ? FROM claims', 'DELETE FROM claims WHERE id = ?', GRACE_S),
    ('SELECT id, pid, created, gives_up + ? FROM tickets', 'DELETE FROM tickets WHERE id = ?', 0.0),
)


#: Fixed text: the rows no admission could have written -- a start in the future, an end past the wall ceiling.
_IMPOSSIBLE: Final = (
    'DELETE FROM claims WHERE started > ? + ? OR deadline > ? + ? + ?',
    'DELETE FROM tickets WHERE gives_up > ? + ? + ?',
)


def _dead_externals(con: sqlite3.Connection, now: float) -> frozenset[int]:
    """OUTSIDE the write lock: the external claims whose client is gone and whose liveness probe says the job is gone.

    A probe may take :data:`PROBE_S`; run under ``BEGIN IMMEDIATE`` it held the lock N x PROBE_S, past every other
    process's busy timeout (2026-10-24: 7 of 8 downstream loss maps stopped on ``database is locked``).
    """
    rows = con.execute('SELECT id, pid, created, deadline + ?, probe FROM claims WHERE probe IS NOT NULL', (GRACE_S,))
    return frozenset(
        row_id
        for row_id, pid, created, end, probe in rows.fetchall()
        if end >= now and not still_the_same_process(pid, created) and not _alive(json.loads(probe))
    )


def reap(now: float | None = None) -> None:
    """Reap the ledger as of *now* (default: now): every row whose holder is gone, probe failed or deadline passed."""
    now = time.time() if now is None else now
    with closing(_connect()) as con:
        dead = _dead_externals(con, now)
        with _immediate(con):
            _reap(con, now, dead)


def _reap(con: sqlite3.Connection, now: float, dead: frozenset[int] = frozenset()) -> None:
    """Delete every claim and ticket whose process is gone or time is up; an external claim its probe found *dead*.

    No probe runs here: this runs under the write lock, and *dead* was asked before it (:func:`_dead_externals`).
    """
    claims, tickets = _IMPOSSIBLE
    con.execute(claims, (now, GRACE_S, now, WALL_CEILING_S, GRACE_S))
    con.execute(tickets, (now, WALL_CEILING_S, GRACE_S))
    probes = dict(con.execute('SELECT id, probe FROM claims WHERE probe IS NOT NULL').fetchall())
    kept = {row[0] for row in con.execute('SELECT id FROM claims WHERE kept = 1')}
    for table, (listing, delete, grace) in zip(('claims', 'tickets'), _REAPABLE, strict=True):
        for row_id, pid, created, end in con.execute(listing, (grace,)).fetchall():
            alive = still_the_same_process(pid, created)
            if end >= now and alive:
                continue
            external = table == 'claims' and row_id in probes
            if end < now or not external or row_id in dead:
                if table == 'claims' and end >= now:
                    _say_reclaimed(con, row_id, pid, end - grace)
                con.execute(delete, (row_id,))
                if alive and not external and not (table == 'claims' and row_id in kept):
                    _stop_orphan(table, pid)


def _say_reclaimed(con: sqlite3.Connection, row_id: int, pid: int, deadline: float) -> None:
    """Name a claim reaped while its lease still stood: its holder is gone, so its room is back NOW, not then.

    A lease ends with its process. The deadline a holder declared is only its ceiling, and a row read before the
    reap showed it standing hours ahead (2026-12-01: four bootstraps read as queued behind bootstraps that had ended).
    """
    (what,) = con.execute('SELECT what FROM claims WHERE id = ?', (row_id,)).fetchone()
    emit(f'box: reclaimed -- {what} (pid {pid}) is gone; its claim stood until {_when(deadline)}', err=True)


def _stop_orphan(table: str, pid: int) -> None:
    """Stop *pid*'s tree when it held a slot past its bound and its parent is gone or recycled; report it."""
    why = orphaned(pid)
    me = os.getpid()
    if why is None or pid == me or any(pid == above for above, _ in lineage(me)):
        return  # never the caller nor a tree holding it (forge-a1 2026-12-10: supervise, parent 1, SIGKILLed itself)
    stopped = kill_process_tree(pid)
    emit(f'box: reclaimed a {table[:-1]} of pid {pid} past its bound -- {why}; stopped {len(stopped)} processes',
         err=True)  # fmt: skip


def _alive(probe: Sequence[str]) -> bool:
    """Whether an external job's liveness *probe* says it still runs: exit 0. A probe that cannot say keeps it.

    An EMPTY probe is a declared claim's (:func:`declare`): it lives until its deadline.
    """
    if not probe:
        return True
    try:
        return _door.run(list(probe), capture_output=True, timeout=PROBE_S, check=False).returncode == 0
    except subprocess.TimeoutExpired:
        return True
    except OSError:
        return False


def _update(claim: Claim, sql: str, *values: object) -> None:
    with closing(_connect()) as con, _immediate(con):
        con.execute(sql, (*values, claim.id))


def hand_over(claim: Claim, pid: int) -> None:
    """Make process *pid* (a vendor started outside this tree) the holder of *claim*: it lives and is reaped with it."""
    _update(claim, 'UPDATE claims SET pid = ?, created = ?, kept = 1 WHERE id = ?', pid, creation_stamp(pid))


def persist(claim: Claim, probe: Sequence[str]) -> None:
    """Keep *claim* past its client: an EXTERNAL job, gone at :func:`release`, its deadline, or when *probe* fails."""
    _update(claim, 'UPDATE claims SET kept = 1, probe = ? WHERE id = ?', json.dumps(list(probe)))


def declare(demand: Mapping[str, float], wall_s: int, why: str, *, owner: str) -> Claim:
    """Record *owner*'s declared use of *demand* for *wall_s* seconds, run by no process of ours; see the module.

    Raises:
        ValueError: *demand* or *wall_s* is malformed (:func:`~lab_commons.box.demand.checked`).

    """
    demand = checked(demand, wall_s)
    now = time.time()
    pid = os.getpid()
    with closing(_connect()) as con, _immediate(con):
        cursor = con.execute(
            'INSERT INTO claims (pid, created, cpu, mem_bytes, seats, deadline, started, what, key, kept, probe) '
            'VALUES (?,?,?,?,?,?,?,?,?,1,?)',
            (
                pid,
                creation_stamp(pid),
                cores(demand),
                mem_bytes(demand),
                _seats(demand),
                now + wall_s,
                now,
                f'{owner}: {why}',
                f'declared:{owner}',
                '[]',
            ),
        )
    return Claim(int(cursor.lastrowid or 0), now + wall_s)


def release(claim: Claim) -> None:
    """Drop *claim* now, on terminal evidence of the job it holds for."""
    _update(claim, 'DELETE FROM claims WHERE id = ?')


def _when(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec='seconds')


def _since(held: Holding) -> str:
    return f' since {_when(held.started)}' if held.started else ''


def _decide(
    capacity: Capacity,
    held: Sequence[Holding],
    reading: Reading,
    demand: Demand,
    what: str,
    *,
    account: Callable[[Capacity, Sequence[Holding], Reading], str] = memory_account,
) -> str | None:
    """``None`` when THE RULE admits *demand* on the box's measure less every claim, else why not, naming holders.

    Lacking memory, the refusal also carries the *account* (:func:`~lab_commons.box.outside.memory_account`): the
    room is measured, so memory used outside the ledger starves it, and naming only the holders blames them.
    """
    counted = _counted(demand)
    supply = measured(capacity, held, reading, seats=seats(counted), asker=os.getpid())
    verdict = admits(
        supply.resources, counted, present=supply.present, running=[_vector_of(h) for h in held], what=what
    )
    if verdict:
        return None
    holders = [
        f'{h.what} (pid {h.pid}) holds {amount:g}{_since(h)} until {_when(h.deadline)}'
        for name in verdict.lacking
        for h in held
        if (amount := _vector_of(h)[name])
    ]
    blind = _unmeasured(capacity, verdict.lacking, reading.unread)
    outside = 'held by nobody on the ledger -- the rest is in use outside it'
    said = f'{verdict.why}; ' + ', '.join([*holders, *blind] or [outside])
    return f'{said}; {account(capacity, held, reading)}' if 'mem_gb' in verdict.lacking else said


def _unmeasured(capacity: Capacity, lacking: Collection[str], unread: Mapping[str, str] | None = None) -> list[str]:
    """Each *lacking* name that lends none because it is not measured, and why: blind, unread or withheld."""
    why = {**(unread or {}), **capacity.blind}
    for name in lacking:
        if name not in why and (reason := withheld(name, declared=name in capacity.seats)) is not None:
            why[name] = reason
    return [f'{name} is not measured: {why[name]}' for name in lacking if name in why]


def _vector_of(held: Holding) -> Resources:
    return Resources({'cpu': held.cpu, 'mem_gb': held.mem_bytes / GB, **_without_devices(held.seats)})


def _without_devices(amounts: Mapping[str, float]) -> dict[str, float]:
    return {name: amount for name, amount in amounts.items() if name not in NAMES}


def _counted(demand: Demand) -> Demand:
    """*demand* as the engine decides it: every name but the devices, which :func:`assign` decides by device."""
    return Demand(_without_devices(demand))


def _try(
    con: sqlite3.Connection,
    ticket: int,
    capacity: Capacity,
    demand: Demand,
    *,
    wall_s: int,
    what: str,
    reading: Reading,
    tag: tuple[str, str | None],
    dead: frozenset[int] = frozenset(),
) -> Claim | str:
    """Under the write lock: the claim if the room admits it and no earlier ticket orders it behind, else why not.

    *reading* was taken BEFORE the lock (a sample takes a moment, the lock is held for milliseconds); a claim
    that arrived since is in the ledger read here with no usage in it, so it counts in full: a stale reading
    only ever lends less.
    """
    now = time.time()
    _reap(con, now, dead)
    earlier = con.execute('SELECT what FROM claims WHERE key = ? AND probe IS NOT NULL', (tag[0],)).fetchone()
    if earlier is not None:
        msg = (
            f'{what}: key {tag[0]!r} is held by the external claim {earlier[0]!r}, still unresolved -- release it first'
        )
        raise DuplicateKey(msg)
    held = _read(con)
    refusal = _decide(capacity, held, reading, demand, what)
    if refusal is not None:
        return refusal
    pid = os.getpid()
    if all(h.pid != pid for h in held):  # a holder is never ordered behind a waiter (the 2026-10-19 deadlock)
        jumper = Holding(what, pid, cores(demand), mem_bytes(demand), seats(demand), now + wall_s)
        ahead = con.execute(
            'SELECT what, gives_up, cpu, mem_bytes, seats FROM tickets WHERE id < ? ORDER BY id', (ticket,)
        )
        for earlier, ends, *asked in ahead.fetchall():
            room = {'capacity': capacity, 'held': held, 'reading': reading, 'now': now}
            if reserves((asked[0], asked[1], asked[2]), jumper, gives_up=ends, **room):
                return (
                    f'queued behind {earlier!r}, which came first and reserves its room within '
                    f'{RESERVE_S:.0f} s of giving up'
                )
            if blocks((asked[0], asked[1], asked[2]), jumper, capacity=capacity, held=held, reading=reading, now=now):
                return f'queued behind {earlier!r}, which came first: holding this would delay its earliest start'
    devices = assign(demand, reading.devices, held)
    if isinstance(devices, str):
        return devices
    deadline = now + wall_s
    cursor = con.execute(
        'INSERT INTO claims (pid, created, cpu, mem_bytes, seats, deadline, started, what, key, fingerprint, devices) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
        (
            pid,
            creation_stamp(pid),
            cores(demand),
            mem_bytes(demand),
            _seats(demand),
            deadline,
            now,
            what,
            *tag,
            json.dumps(devices) if devices else None,
        ),
    )
    con.execute('DELETE FROM tickets WHERE id = ?', (ticket,))
    return Claim(int(cursor.lastrowid or 0), deadline, devices)


@contextmanager
def hold(
    demand: Mapping[str, float],
    wall_s: int,
    what: str,
    queue_s: float,
    *,
    capacity: Capacity | None = None,
    read: Read = Reading.now,
    poll_s: float = POLL_S,
    key: str,
    fingerprint: str | None = None,
    outside: bool = False,
    writes: Mapping[str, Path] | None = None,
    frees: bool = False,
) -> Iterator[Claim]:
    """Hold *demand* on this box for the ``with`` body, ending by *wall_s*; wait for room at most *queue_s* seconds.

    The run keeps the free-space floor on every volume it WRITES: the working directory's, and each path of
    *writes* (what it is -> where: a package cache it fills); the ledger's volume keeps the state's own need
    (:mod:`lab_commons.box.disk`). A run that *frees* only space (:func:`lab_commons.box.disk.frees`) is never
    refused by the floor: the cleanup a floor refusal names is admitted under it.

    *capacity* is the box's size (default: :meth:`Capacity.read`), *read* the OS reader the room is measured
    with (default: :meth:`Reading.now`). *key* (the caller's opaque identity of WHAT runs) and *fingerprint*
    (its hash of the code the run depends on) are stored on the row unparsed, for the caller's learning.

    Raises:
        ValueError: *demand* or *wall_s* is malformed (:func:`~lab_commons.box.demand.checked`).
        Refused: at once when *demand* exceeds the box's size (it can never fit), else when
            *queue_s* ran out -- naming what is lacking, its holders and their deadlines.

    """
    if not 0 <= queue_s <= WALL_CEILING_S:
        msg = f'{what}: queue_s must lie in [0, WALL_CEILING_S={WALL_CEILING_S}], got {queue_s}'
        raise ValueError(msg)
    demand = checked(demand, wall_s)
    if inside_a_claim() and not outside and not seats(demand):
        yield Claim(0, float('inf'))  # this tree's enclosing claim already holds it
        return
    capacity = Capacity.read() if capacity is None else capacity
    counted = _counted(demand)
    whole = size(capacity, seats(counted))
    never = admits(whole.resources, counted, present=whole.present, what=what)
    if (device_never := oversized(demand, capacity.seats, capacity.blind)) is not None:
        msg = f'{what}: larger than this box, refused at once -- {device_never}{_scope()}'
        raise Refused(msg)
    if not never:
        blind = _unmeasured(capacity, never.lacking)
        msg = f'{what}: larger than this box, refused at once -- {"; ".join([never.why, *blind])}{_scope()}'
        raise Refused(msg)
    low, near = disk_verdict({TREE: Path.cwd(), **(writes or {})}, free_floor(), state=box_path())
    if low is not None and frees:
        emit(f'box: {what} admitted under the free-space floor, it only frees space -- {low}{_scope()}', err=True)
    elif low is not None:
        msg = f'{what}: refused at once, a volume it writes is below the free-space floor -- {low}{_scope()}'
        raise Refused(msg)
    if near is not None:
        emit(f'box: warning -- {what}: {near}{_scope()}', err=True)
    if hostenv.context().machine_home and not os.environ.get(BOX_ENV):
        emit(f'box: {what} is decided on a relocated ledger{_scope()}', err=True)
    roots = lineage(os.getpid())
    with closing(_connect()) as con:
        gives_up = time.time() + queue_s
        pid = os.getpid()
        with _immediate(con):
            ticket = int(
                con.execute(
                    'INSERT INTO tickets (pid, created, gives_up, what, cpu, mem_bytes, seats) VALUES (?,?,?,?,?,?,?)',
                    (pid, creation_stamp(pid), gives_up, what, cores(demand), mem_bytes(demand), _seats(demand)),
                ).lastrowid
                or 0
            )
        try:
            claim = _wait(
                con,
                ticket,
                capacity=capacity,
                demand=demand,
                wall_s=wall_s,
                what=what,
                read=read,
                tag=(key, fingerprint),
                gives_up=gives_up,
                poll_s=poll_s,
                roots=roots,
            )
        finally:
            with _immediate(con):
                con.execute('DELETE FROM tickets WHERE id = ?', (ticket,))
        try:
            yield claim
        finally:
            with _immediate(con):
                con.execute('DELETE FROM claims WHERE id = ? AND kept = 0', (claim.id,))


def take(
    demand: Mapping[str, float],
    wall_s: int,
    what: str,
    *,
    key: str,
    capacity: Capacity | None = None,
    read: Read = Reading.now,
) -> Claim:
    """Admit *demand* NOW (one look, no wait) and keep the claim past this call, for a run that :func:`adopted` it.

    The claim lives with this process until the run adopts it, :func:`release` drops it, or this process dies.

    Raises:
        NotAdmitted: the measured room does not admit it now -- nothing is held.

    """
    with hold(demand, wall_s, what, 0.0, key=key, capacity=capacity, read=read) as claim:
        _update(claim, 'UPDATE claims SET kept = 1 WHERE id = ?')
    return claim


def external(
    demand: Mapping[str, float],
    wall_s: int,
    what: str,
    *,
    key: str,
    probe: Sequence[str],
    lent: Mapping[str, int] | None = None,
    queue_s: float = 0.0,
    capacity: Capacity | None = None,
    read: Read = Reading.now,
) -> Claim:
    """Hold an EXTERNAL job that runs on THIS box at its real load, kept past this call until the job ends.

    A vendor scheduler's job on this node -- a JMAG Job System job, say -- takes cores, memory, a tool seat and one
    of the scheduler's slots, and no process of ours runs it. Its *demand* says so (``{'cpu': cores_per_job,
    'mem_gb': ..., 'jmag': 1, 'jobslot:<node>': 1}``); a slot is LENT by *lent* (``{'jobslot:<node>': slots}``, its
    consumer's one count, :meth:`~lab_commons.box.Capacity.lent`) beside the box's own size. It is admitted like any
    hold -- the engine's rule on the box's providers, waiting at most *queue_s* -- then persisted with its liveness
    *probe* (an argv; exit 0 while the job lives): it is held until :func:`release` on terminal evidence, its
    deadline, or -- once this process is gone -- the probe saying the job is gone. *key* names the job: a second
    claim under a live key is refused (:class:`~lab_commons.box.demand.DuplicateKey`).

    Until the job's own process is known its cores count IN FULL as held (the reading attributes no use to this
    claim), so the box lends less while the job runs, never more; :func:`hand_over` to the solver's pid, once
    known, attributes its measured use to the claim, which then also lives while that process does.

    Raises:
        ValueError: *demand*, *wall_s* or *lent* is malformed, or *probe* is empty.
        Refused: the box can never admit it (:class:`~lab_commons.box.demand.NotAdmitted`: no room in *queue_s*).

    """
    if not probe:
        msg = f'{what}: an external job needs a liveness probe -- a claim without one is a declared claim (declare)'
        raise ValueError(msg)
    whole = Capacity.read() if capacity is None else capacity
    if lent:
        whole = replace(whole, seats={**whole.seats, **Capacity.lent(lent).seats})
    with hold(demand, wall_s, what, queue_s, key=key, capacity=whole, read=read, outside=True) as claim:
        persist(claim, probe)
    return claim


@contextmanager
def adopted(claim_id: int) -> Iterator[Claim]:
    """Hold the claim another process :func:`take`-s for the ``with`` body: no second admission, released after.

    Yields the claim as the ledger records it, with the devices it holds.

    Raises:
        Refused: no claim *claim_id* is on this box's ledger (released, or reaped with its taker).

    """
    row = next((one for one in holdings() if one.id == claim_id), None)
    if row is None:
        msg = f'claim {claim_id} is not on this box ledger -- nothing to adopt'
        raise Refused(msg)
    hand_over(Claim(claim_id, 0.0), os.getpid())
    try:
        yield row.claim
    finally:
        release(Claim(claim_id, 0.0))


#: The reading a SEATS-ONLY demand is decided on: it takes no share of the machine, so the OS is not sampled.
_NO_SHARE: Final = Reading(cores=0.0, idle_cores=0.0, total_bytes=0, available_bytes=0)


def stuck_at_head(outcome: str, held: Sequence[Holding], gives_up: float) -> bool:
    """Whether a ticket refused for ROOM (not behind another ticket) cannot fit before it gives up.

    Every holder's deadline falls after *gives_up*, so no claim is due to free its room in time: it waits out its
    whole limit, and every later ticket that would delay it waits too (issue #5: ~7.7 h, silent).
    """
    return not outcome.startswith('queued behind') and bool(held) and all(h.deadline > gives_up for h in held)


def _wait(
    con: sqlite3.Connection,
    ticket: int,
    *,
    capacity: Capacity,
    demand: Demand,
    wall_s: int,
    what: str,
    read: Read,
    tag: tuple[str, str | None],
    gives_up: float,
    poll_s: float,
    roots: Lineage = (),
) -> Claim:
    warned = False
    while True:
        if (lost := gone_from(roots)) is not None:
            msg = (
                f'{what}: orphaned -- process {lost}, which started this wait, is gone (or its pid names another '
                'process now), so nobody awaits this run: it left the queue. Run it again from a live session; a '
                'bounded shell line that forks runs through python -m lab_commons.launch -- <command>'
            )
            emit(f'box: {msg}', err=True)
            raise Orphaned(msg)
        shares = cores(demand) or mem_bytes(demand) or any(demand[kind] for kind in KINDS)
        reading = read([h.pid for h in _read(con)]) if shares else _NO_SHARE
        dead = _dead_externals(con, time.time())
        with _immediate(con):
            outcome = _try(con, ticket, capacity, demand, wall_s=wall_s, what=what, reading=reading, tag=tag, dead=dead)
        if isinstance(outcome, Claim):
            return outcome
        if (why := unreachable(capacity, _read(con), reading, demand)) is not None:
            # dev-lab #1381: waiting out the queue limit hid this refusal until a kill read as "crashed"
            msg = f'{what}: {NOT_ADMITTED} -- OUT OF REACH -- {why}'
            raise NotAdmitted(msg)
        if not warned and stuck_at_head(outcome, _read(con), gives_up):
            warned = True
            emit(
                f'box: STUCK AT THE HEAD -- {what} cannot fit before it gives up at {_when(gives_up)} (every '
                f'holder runs past it), and every later ticket that would delay it waits behind it: {outcome}',
                err=True,
            )
        left = gives_up - time.time()
        if left <= 0:
            msg = f'{what}: {NOT_ADMITTED} -- no room within the queue limit -- {outcome}{_scope()}'
            raise NotAdmitted(msg)
        time.sleep(min(poll_s, left))


def _seats(demand: Demand) -> str:
    return json.dumps(seats(demand))
