"""Gathering a remote run (:mod:`lab_commons.hpc.run`): ONE short call per tick folds a finished round.

Still active is pending -- and each live band's throttle follows the headroom (:func:`rethrottled`); a
finished round is folded, the memory of its KILLED items' files grows (:func:`grown_after`), and what it left
unfinished is re-submitted as the next round (:func:`lab_commons.hpc.run.submit_round`), or the record is
written. Nothing resident waits: the retries are driven by gather calls.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import replace
from typing import Any

from lab_commons.compute import learned
from lab_commons.compute.measured import OOM_GROWTH, Measured, file_of
from lab_commons.hpc.cluster import Runner, probe, throttle
from lab_commons.hpc.config import Cost, Policy
from lab_commons.hpc.grants import Grant, Machine
from lab_commons.hpc.needsets import needs_of
from lab_commons.hpc.phases import round_clock
from lab_commons.hpc.plan import live_throttle
from lab_commons.hpc.records import (
    files_made,
    fold,
    job_measured,
    read_streams,
    record_of,
    round_losses,
    stream_sources,
)
from lab_commons.hpc.run import (
    ACTIVE,
    OOM_ROUNDS,
    RETRIES,
    NoRoom,
    admission,
    drop_state,
    load_state,
    plan_first_round,
    prep_active,
    save_state,
    shares_home,
    submit_round,
)
from lab_commons.hpc.sacct import shard_clock
from lab_commons.hpc.slurm import Snapshot
from lab_commons.hpc.testcells import TestCell
from lab_commons.hpc.tree import NotSubmitted
from lab_commons.outcomes import Cell, Reason, Status

__all__ = ['gather_run', 'grown_after', 'held_after', 'oom_bounded', 'rethrottled', 'retried']


def gather_run(
    sha: str,
    part: str,
    machine: Machine,
    connect: Callable[[Grant], Runner],
    *,
    cost: Cost,
    policy: Policy,
    now: Callable[[], float] = time.time,
    carry: Callable[[str], Mapping[str, tuple[str, str, str]]] | None = None,
) -> dict[str, Any] | None:
    """ONE short call: the record when the run is done, else ``None`` (pending).

    A run whose PREP JOB (:mod:`lab_commons.hpc.prep`) is still in Slurm is pending; the first call after it left
    plans and submits round 0 from its collection (:func:`~lab_commons.hpc.run.plan_first_round`, which takes
    *carry*), or raises :class:`~lab_commons.hpc.tree.NotSubmitted` naming the step that stopped it.

    A finished round is folded; what a killed shard left unfinished is re-submitted (up to
    :data:`~lab_commons.hpc.run.RETRIES` more rounds, past them for an id of an OOM-killed item: :func:`retried`)
    and the call returns pending -- THE RETRIES ARE DRIVEN
    BY GATHER CALLS, nothing resident waits. An outage raises :class:`~lab_commons.hpc.cluster.Unreachable`
    and loses nothing: the jobs keep running and the state stays on the cluster, so the next gather
    picks up where this one could not.

    A retry round the QOS has no submit room for (:class:`~lab_commons.hpc.run.NoRoom`) is CAPACITY, never a
    settled run: the folded round's cells stay, the unfinished items wait in ``state['waiting']``, and each
    later gather tries the submit again. Ada 2026-10-21 (a downstream run): 42 items finished over ~6 h, the
    retry round hit ``QOSMaxSubmitJobPerUserLimit``, and the run was released "ended without a record". A wait
    past ``policy.stall_minutes`` settles with what DID run, the waiting ids named unrun.
    """
    runners = {g.account: connect(g) for g in machine.grants}
    state, home = load_state(sha, part, machine, runners)
    if 'record' in state or 'current' not in state:  # settled, or no round yet: the prep job's turn
        return state.get('record') or _after_prep(state, home, runners, machine, cost=cost, policy=policy, carry=carry)
    if 'waiting' in state:
        return _resubmit(state, home, runners, machine, cost=cost, policy=policy, now=now)
    current = state['current']
    account = tuple(current['account'])
    run = runners[account]
    clocks = shard_clock(run, current['job_ids'])
    states = {shard: clock.state for shard, clock in clocks.items()}
    if any(s in ACTIVE for s in states.values()) or _awaits_accounting(state, states, home, policy, now):
        grant = next(g for g in machine.grants if g.account == account)
        snapshot, qos = probe(run, grant.slurm_account, exclude=grant.exclude_nodes), state['rounds'][-1]['qos']
        if rethrottled(current, states, run, snapshot, cost=cost, qos=qos, ceiling=grant.concurrent_cores):
            save_state(home, state)
        return None
    measured = Measured.of(state['measured'])
    streams = read_streams(run, *stream_sources(sha, current['tag']))
    planned = state['rounds'][-1]
    band_of = {n: band for band in current['bands'] for n in range(*band['shards'])}
    walls = [
        clocks[n].elapsed if n in clocks and clocks[n].elapsed > 0 else band_of[n]['minutes'] * 60
        for n in range(len(planned['shards']))
    ]
    shard_of = {i: n for n, (a, b) in enumerate(planned['shards']) for i in range(a, b)}
    limits = {i: band_of[n]['mem_mb'] for i, n in shard_of.items()}
    oomed = [i for i, n in shard_of.items() if states.get(n) == 'OUT_OF_MEMORY']
    pending, killed, busy = fold(
        current['items'],
        streams,
        state['cells'],
        measured,
        shards=planned['shards'],
        walls=walls,
        oom_mb={i: band_of[shard_of[i]]['mem_mb'] / policy.safety for i in oomed},
        alone={i: band_of[shard_of[i]]['mem_mb'] for i in oomed if band_of[shard_of[i]]['at_ceiling']},
        timed_out={n for n, s in states.items() if s == 'TIMEOUT'},
        tops={n: band['top_minutes'] * 60 for n, band in band_of.items() if band.get('top_minutes')},
        limit_mb=limits,
    )
    planned['clock'] = round_clock(clocks, busy)
    planned['lost'] = round_losses(
        current['items'], streams, shards=planned['shards'], walls=walls, states=states, limit_mb=limits
    )
    planned['walls_s'] = walls
    before, state['measured'] = state['measured'], measured.record()
    learned.learn_round(state['repo'], before, state['measured'])
    oom = 'OUT_OF_MEMORY' in states.values() or (killed and 'TIMEOUT' not in states.values())
    state['held'] = held_after(
        current['items'], state['cells'], shard_of, states, band_of=band_of, held=state.get('held', {})
    )
    state['grown'] = grown_after(
        current['items'], state['cells'], shard_of, states, state.get('grown', {}), oom=oom, taught=measured.taught
    )
    pending, dropped = retried(pending, current['items'], state, shard_of=shard_of, states=states, oom=oom)
    _lose(dropped, state, policy, items=current['items'], shard_of=shard_of, states=states)
    if pending:
        grant = next(g for g in machine.grants if g.account == account)
        try:
            with admission(runners, [g for g in machine.grants if shares_home(g, grant)]) as snapshots:
                submit_round(
                    state, pending, runners=runners, snapshots=snapshots, machine=machine, cost=cost, policy=policy
                )
        except NoRoom as why:  # capacity, not a result: wait for the room, keep what ran
            state['waiting'] = {'pending': pending, 'since': now(), 'why': str(why)}
            save_state(home, state)
            return None
        except ValueError as refused:  # no grant can take it, now or ever: a definite red, never a hang
            unplaced = Cell(Status.UNAVAILABLE, reason=Reason('placement', f'could not be placed: {refused}'))
            state['cells'].update({node: TestCell(unplaced).to_plain() for group in pending for node in group})
            pending = []
        else:
            save_state(home, state)
            return None
    _lose(pending, state, policy, items=current['items'], shard_of=shard_of, states=states)
    return _recorded(state, home, account, machine, measured, cost=cost)


def retried(
    pending: list[list[str]],
    items: list[dict[str, Any]],
    state: dict[str, Any],
    *,
    shard_of: Mapping[int, int],
    states: Mapping[int, str],
    oom: bool,
) -> tuple[list[list[str]], list[list[str]]]:
    """``(retry, lost)``: what the next round re-runs, and what is lost now.

    After an *oom* round a lone id :func:`oom_bounded` ends is neither: its cell is ``OUT_OF_MEMORY``.

    Every pending id is retried for :data:`~lab_commons.hpc.run.RETRIES` rounds. An id DESCENDED FROM AN OOM-KILLED
    item (``state['oom_line']``, grown here from this round's ``OUT_OF_MEMORY`` shards) keeps being retried past
    them, ceiling or none -- halved while its item holds several ids, grown while alone -- until
    :func:`oom_bounded` ends it as ``OUT_OF_MEMORY``. Bisection takes ``ceil(log2(n))`` rounds for the largest item
    of *n* ids the line ever held, and a lone id :data:`~lab_commons.hpc.run.OOM_ROUNDS` more, so the line is cut
    after ``RETRIES + OOM_ROUNDS + ceil(log2(n))`` rounds: it always ends.
    """
    pending = oom_bounded(pending, items, state, shard_of=shard_of, states=states) if oom else pending
    line = set(state.get('oom_line', ())) - set(state['cells'])
    for index, item in enumerate(items):
        if states.get(shard_of[index]) == 'OUT_OF_MEMORY':
            line |= {node for node in item['ids'] if node not in state['cells']}
            state['oom_largest'] = max(state.get('oom_largest', 1), len(item['ids']))
    state['oom_line'] = sorted(line)
    rounds = len(state['rounds'])
    if rounds <= RETRIES:
        return pending, []
    bound = RETRIES + OOM_ROUNDS + math.ceil(math.log2(state.get('oom_largest', 1)))
    if rounds > bound:
        return [], pending
    retry = [group for group in pending if all(node in line for node in group)]
    return retry, [group for group in pending if group not in retry]


def _lose(
    groups: list[list[str]],
    state: dict[str, Any],
    policy: Policy,
    *,
    items: list[dict[str, Any]],
    shard_of: Mapping[int, int],
    states: Mapping[int, str],
) -> None:
    """Fold each id of *groups*, all of this round's *items*, as INFRA ``lost`` naming its shard (:func:`_lost_why`)."""
    shard = {node: shard_of[index] for index, item in enumerate(items) for node in item['ids']}
    forgotten = set(state['rounds'][-1].get('forgotten', ()))
    for node in (node for group in groups for node in group):
        n = shard[node]
        slurm = 'forgotten' if n in forgotten or n not in states else states[n]
        lost = Cell(Status.INFRA, reason=Reason('lost', _lost_why(state, policy, n, slurm)))
        state['cells'][node] = TestCell(lost).to_plain()


def _lost_why(state: Mapping[str, Any], policy: Policy, shard: int, slurm: str) -> str:
    """Why an id is unfinished: the rounds run, the *shard* it last ran in and that shard's *slurm* state.

    A shard Slurm forgot (:func:`_awaits_accounting`) is ``forgotten``, named with the stall bound that ended its wait.
    """
    why = f'still unfinished after {len(state["rounds"])} round(s); last ran in shard {shard}'
    why += f' of round {len(state["rounds"]) - 1}: {slurm}'
    if slurm == 'forgotten':
        why += f' (no terminal Slurm state within stall_minutes = {policy.stall_minutes:g})'
    return why


def _awaits_accounting(
    state: dict[str, Any], states: Mapping[int, str], home: Runner, policy: Policy, now: Callable[[], float]
) -> bool:
    """Whether a round with no shard ACTIVE still waits for a shard's terminal state (no sacct row, or ``UNKNOWN``).

    Slurm job 8606032 had no accounting row for its first seconds; an empty State column reads ``UNKNOWN``. Either
    waits -- but only ``policy.stall_minutes`` from its first sight: a shard Slurm forgot then folds as unfinished,
    named in the round (``forgotten``) and in its lost cells, never a wait without end.
    """
    current = state['current']
    unknown = [n for n in range(current['shards']) if states.get(n, 'UNKNOWN') == 'UNKNOWN']
    if not unknown:
        return False
    if 'unknown_since' not in current:
        current['unknown_since'] = now()
        save_state(home, state)  # the first sight starts the clock, on the cluster like the rest of the run
    if (now() - current['unknown_since']) / 60 < policy.stall_minutes:
        return True
    state['rounds'][-1]['forgotten'] = unknown
    return False


def _after_prep(
    state: dict[str, Any],
    home: Runner,
    runners: dict[tuple[str, ...], Runner],
    machine: Machine,
    *,
    cost: Cost,
    policy: Policy,
    carry: Callable[[str], Mapping[str, tuple[str, str, str]]] | None,
) -> dict[str, Any] | None:
    """Pending while the prep job is in Slurm; then round 0 submitted (pending) or the record (all carried).

    No room for round 0 raises :class:`~lab_commons.hpc.run.NoRoom` (capacity: released RETRYABLE, so a host with
    room takes the part), as a refused submit always did, and keeps the finished prep. Any other refusal is the prep's
    own failure: its state is dropped (:func:`~lab_commons.hpc.run.drop_state`), else a retry would adopt the dead job
    and read the same failure for ever (measured 2026-12-22); its step outputs stay in the prep directory.
    """
    if prep_active(home, state):
        return None
    try:
        plan_first_round(state, runners, machine, cost=cost, policy=policy, carry=carry)
    except NoRoom:
        raise
    except NotSubmitted:
        drop_state(home, state)
        raise
    save_state(home, state)
    return state.get('record')


def oom_bounded(
    pending: list[list[str]],
    items: list[dict[str, Any]],
    state: dict[str, Any],
    *,
    shard_of: Mapping[int, int],
    states: Mapping[int, str],
) -> list[list[str]]:
    """*pending* less each lone id killed for memory in :data:`~lab_commons.hpc.run.OOM_ROUNDS` rounds.

    A lone id re-queued after an OOM round, from an item that ran it alone in a shard killed for memory
    (``OUT_OF_MEMORY``; item index -> shard in *shard_of*, shard -> state in *states*), counts one round in
    ``state['oom_lost']``; at the bound its cell is
    ``OUT_OF_MEMORY`` -- the machine said no, never ``REJECTED`` -- and the run can close. Bisection is
    untouched: a group of several ids is halved as before, and only a lone id ever counts.
    """
    oomed = {index for index, shard in shard_of.items() if states.get(shard) == 'OUT_OF_MEMORY'}
    ran_alone = {item['ids'][0] for index, item in enumerate(items) if len(item['ids']) == 1 and index in oomed}
    lost: dict[str, int] = state.setdefault('oom_lost', {})
    kept = []
    for group in pending:
        if len(group) == 1 and group[0] in ran_alone:
            node = group[0]
            lost[node] = lost.get(node, 0) + 1
            if lost[node] >= OOM_ROUNDS:
                why = Reason('out_of_memory', f'killed for memory alone in {lost[node]} rounds')
                state['cells'][node] = TestCell(Cell(Status.OUT_OF_MEMORY, reason=why)).to_plain()
                continue
        kept.append(group)
    return kept


def _resubmit(
    state: dict[str, Any],
    home: Runner,
    runners: Mapping[tuple[str, ...], Runner],
    machine: Machine,
    *,
    cost: Cost,
    policy: Policy,
    now: Callable[[], float],
) -> dict[str, Any] | None:
    """Submit the waiting retry round again: pending once out or within the stall bound, else the record of what ran."""
    waiting = state['waiting']
    account = tuple(state['current']['account'])
    grant = next(g for g in machine.grants if g.account == account)
    try:
        with admission(runners, [g for g in machine.grants if shares_home(g, grant)]) as snapshots:
            submit_round(
                state,
                waiting['pending'],
                runners=runners,
                snapshots=snapshots,
                machine=machine,
                cost=cost,
                policy=policy,
            )
    except NoRoom as why:
        waited = (now() - waiting['since']) / 60
        if waited < policy.stall_minutes:
            waiting['why'] = str(why)
            save_state(home, state)
            return None
        why_unrun = f'never ran: no submit room for its retry in {waited:.0f} min: {why}'
        unrun = Cell(Status.INFRA, reason=Reason('unrun', why_unrun))
        state['cells'].update({node: TestCell(unrun).to_plain() for group in waiting['pending'] for node in group})
        del state['waiting']
        return _recorded(state, home, account, machine, Measured.of(state['measured']), cost=cost)
    except ValueError as refused:  # no grant can take it, now or ever: a definite red, never a hang
        unplaced = Cell(Status.UNAVAILABLE, reason=Reason('placement', f'could not be placed: {refused}'))
        state['cells'].update({node: TestCell(unplaced).to_plain() for group in waiting['pending'] for node in group})
        del state['waiting']
        return _recorded(state, home, account, machine, Measured.of(state['measured']), cost=cost)
    del state['waiting']
    save_state(home, state)
    return None


def _recorded(
    state: dict[str, Any],
    home: Runner,
    account: tuple[str, ...],
    machine: Machine,
    measured: Measured,
    *,
    cost: Cost,
) -> dict[str, Any]:
    """Write the run's record into its state, teach its repo the run's measurements, and return the record."""
    record = record_of(state, next(g.slurm_account for g in machine.grants if g.account == account))
    state['record'] = record
    save_state(home, state)
    learned.record_run(
        state['repo'],
        learned.SLURM,
        needs_of(state['platform']),
        job_measured(
            state['rounds'],
            state['cells'],
            measured,
            cpus=cost.cpus,
            files=files_made(home, state),
            heavy=state.get('heavy', ()),
            heavy_bar_gb=state.get('heavy_bar_gb'),
        ),
        ended=learned.EXITED,  # the array is gathered: a shard Slurm killed is priced per test (Measured.killed)
    )
    return record


def rethrottled(
    current: dict[str, Any],
    states: Mapping[int, str],
    run: Runner,
    snapshot: Snapshot,
    *,
    cost: Cost,
    qos: str,
    ceiling: int | None = None,
) -> bool:
    """Re-set each live band's array throttle to the headroom now (:func:`live_throttle`); whether any moved.

    Bands are taken heaviest first, each one's added tasks charged to the account before the next is sized,
    so two bands never both spend the same free memory.
    """
    moved = False
    for band in current['bands']:
        shards = range(*band['shards'])
        unfinished = sum(1 for n in shards if states.get(n, 'PENDING') in ACTIVE)
        if not unfinished:
            continue
        running = sum(1 for n in shards if states.get(n) == 'RUNNING')
        task = replace(cost, mem_gb=band['mem_mb'] / 1024)
        limit = snapshot.quota.qos_max_jobs.get(qos)
        tasks = live_throttle(snapshot, task, running=running, unfinished=unfinished, max_jobs=limit, ceiling=ceiling)
        extra = max(0, tasks - running)
        used = dict(snapshot.quota.used)
        used['cpu'] = used.get('cpu', 0.0) + extra * cost.cpus
        used['mem'] = used.get('mem', 0.0) + extra * band['mem_mb']
        snapshot = replace(snapshot, quota=replace(snapshot.quota, used=used))
        if tasks != band['throttle']:
            throttle(run, band['job_id'], tasks)
            band['throttle'] = tasks
            moved = True
    return moved


def held_after(
    items: list[dict[str, Any]],
    cells: Mapping[str, Any],
    shard_of: Mapping[int, int],
    states: Mapping[int, str],
    *,
    band_of: Mapping[int, Mapping[str, Any]],
    held: Mapping[str, float],
) -> dict[str, float]:
    """``{id: MB}`` -- the ask each unfinished id of an OOM-killed MULTI-ID item ran at, its retry's least ask.

    ISOLATE BEFORE GROWING: the halves of a killed item re-run at the SAME ask, never grown and never below it --
    a half's modeled ask is smaller (fewer files accumulate), but the item died at this one. An id that got a
    cell drops out.
    """
    after = {node: mb for node, mb in held.items() if node not in cells}
    for index, item in enumerate(items):
        shard = shard_of[index]
        if states.get(shard) != 'OUT_OF_MEMORY' or len(item['ids']) < 2:  # noqa: PLR2004 -- one id grows instead
            continue
        for node in item['ids']:
            if node not in cells:
                after[node] = max(after.get(node, 0.0), float(band_of[shard]['mem_mb']))
    return after


def grown_after(
    items: list[dict[str, Any]],
    cells: Mapping[str, Any],
    shard_of: Mapping[int, int],
    states: Mapping[int, str],
    grown: Mapping[str, float],
    *,
    oom: bool,
    taught: Collection[str] = frozenset(),
) -> dict[str, float]:
    """The run's memory growth per node ID after a round: the id a kill CUT grows, an id that finished resets.

    In a round that ran out of memory, a ONE-ID item left unfinished in a shard that did not time out was killed,
    and its id asks :data:`~lab_commons.compute.measured.OOM_GROWTH` times more next round. ISOLATE BEFORE
    GROWING: an item of several ids is split at its ask (:func:`held_after`), never grown. Nothing else
    grows: neither every later item (Ada 2026-10-19: one heavy file's kill doubled every task of the part) nor
    the item's other ids, which finished or never started (run 4fb97faa904f: 13 light items of one killed task
    were doubled). An id that got a cell outside an
    OUT_OF_MEMORY shard, and was cut by no kill, is back at its measured peak: its growth is dropped. A cut id
    whose kill already floored its need at the read times ``OOM_GROWTH`` -- the id, or its one file, in
    *taught* (:meth:`Measured.learn`) -- drops its growth too, since the read held every earlier growth: the
    growth is applied once.
    """
    after = dict(grown)
    cut: set[str] = set()  # an id grows ONCE a round
    finished: set[str] = set()
    for index, item in enumerate(items):
        shard = states.get(shard_of[index], '')
        rest = [node for node in item['ids'] if node not in cells]
        if shard != 'OUT_OF_MEMORY':
            finished |= {node for node in item['ids'] if node in cells}
        if rest and oom and shard != 'TIMEOUT' and len(item['ids']) == 1:  # several ids are split, not grown
            cut.add(rest[0])
    known = {node for node in cut if node in taught or file_of(node) in taught}
    for node in (finished - cut) | known:
        after.pop(node, None)
    for node in cut - known:
        after[node] = after.get(node, 1.0) * OOM_GROWTH
    return after
