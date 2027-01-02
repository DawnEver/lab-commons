"""A remote run: one commit's test suite, sharded over a cluster, gathered into a record bound to the commit.

EVERYTHING LIVES IN THE ACCOUNT'S DECLARED LAYOUT (:mod:`lab_commons.hpc.layout`), AND NOTHING ELSE IS TOUCHED. A
checkout under ``<root>/repos`` and its venv are the account's working state; a run must neither reinstall nor read
them::

    <root>/cache/git/<repo>.git        one bare cache PER REPOSITORY (shell.cache_dir); origin = its URL, heads pruned
    <root>/cache/packs/<sha>.pack      only when the commit is not on the remote (sent over stdin, indexed here)
    <root>/runs/<sha>/<part>/state.json  the run of one part: its rounds, cells so far and the job in flight
    <root>/runs/<sha>/tree/            a worktree of the cache; its env is <root>/envs/<key>
    <root>/serve/bin/lab_ci_pytest_item.py   the item runner, shipped from this checkout (pytest_item.py)

THE FLOW. Probe every grant and pick the cluster (:func:`lab_commons.hpc.plan.allocate`); ship the item runner,
the collector and (for an unpushed commit) a pack as text, and ``sbatch`` the PREP JOB (:mod:`lab_commons.hpc.prep`):
on a compute node it fetches the commit, adds the tree, builds its env and native build and collects node ids --
NOTHING IS BUILT OR COLLECTED ON THE LOGIN NODE (user ruling 2026-11-27). The first gather after the prep left
Slurm (:func:`plan_first_round`) groups the ids by file and PACKS files into items of up to
:func:`item_seconds` measured seconds (a longer file is split), so start-up is paid per item, not per file;
re-allocates the real item count among the grants on that cluster and submits the array;
:func:`submit_run` itself returns in seconds. Then each
:func:`lab_commons.hpc.gather.gather_run` is ONE short call: still active is pending; a finished round is folded,
its unfinished ids re-submitted as the next round, or the record
returned. NOTHING RESIDENT RUNS ON THE CALLER'S BOX, and the caller's repository is only READ.

NOT COVERED IS NOT PASSED. A run produces ONE part, its spec's need-set (:mod:`lab_commons.hpc.needsets`):
every collected id belonging to another part -- by the resource markers it carries against the commit's
``[tool.lab_commons.tests] resources`` -- is no cell of this run: it is listed only in the record's
``handed`` with the part it belongs to. Admission composes it with the other parts; no part reads it to
choose its ids. Only a DECIDED cell is an answer (:mod:`lab_commons.hpc.testcells`).

A KILLED SHARD COSTS ONLY WHAT IT DID NOT FINISH. Every item streams its test cells as they happen
(:mod:`lab_commons.hpc.pytest_item`); the run reads the streams, not the shards' end-of-run files.
An item whose stream never closed is unfinished: its unreported ids are re-submitted, split in halves,
for up to :data:`RETRIES` more rounds -- the id a kill interrupted is priced at no less than the
time it was given; when its shard hit the wall the killed item's unfinished ids together price at no less
than twice the time it was given, held to the longest partition wall
(:meth:`lab_commons.compute.measured.Measured.killed`),
and every other item keeps its own learned duration: a ``TIMEOUT`` never raises the wall of the run -- and
only what is still unfinished after that is ``INFRA``. An item that closed without reporting an id
recorded it ``PENDING``: never reported.

AN ``OUT_OF_MEMORY`` BISECTS, IT NEVER OUTGROWS EVERY GRANT. ISOLATE BEFORE GROWING: a killed item of several
ids re-runs at the SAME ask, the id it cut alone and the rest halved (:func:`lab_commons.hpc.records.fold`,
:func:`lab_commons.hpc.gather.held_after`); the round after asks twice
the memory only for a LONE id killed alone (:func:`lab_commons.hpc.gather.grown_after`; an id that then finishes
is back at its peak), HELD TO the most any grant gives (:func:`lab_commons.hpc.plan.grantable_gb`), and an id
descended from an OOM-killed item is retried past :data:`RETRIES`, ceiling or none
(:func:`lab_commons.hpc.gather.retried`): each round either grows its ask or halves its item, so it ends. A lone
test still killed at the ceiling is ``failed`` by id
(:func:`lab_commons.hpc.records.fold`); so is a lone test killed for memory in :data:`OOM_ROUNDS` rounds
below it (:func:`lab_commons.hpc.gather.oom_bounded`; motronics ca127cc9f5: 7 ids killed at ~435 MB in rounds
3-11 and the run never closed). A round that NO GRANT CAN TAKE settles at once: its ids are
``error`` with the refusal as their reason, and the record is written -- never a run that waits forever.

THE PLAN IS MEASURED. The record keeps ``durations`` (seconds per id), ``overheads`` (per file: wall time
minus its tests', i.e. interpreter and imports) and ``peaks_mb`` (per file); the next run reads them
back (``history``), so an item's time is its file's overhead plus its ids' durations, an item's memory
is its own files' peaks ACCUMULATED in one process (:meth:`~lab_commons.compute.measured.Measured.item_gb`) times
``policy.safety`` -- items grouped by memory class, one array
per class (:func:`submit_round`) -- and ``cost`` is the fallback only for a file never measured -- named
in the plan as ``unmeasured``. EVERY FOLDED ROUND is learned (:mod:`lab_commons.compute.learned`), not only
the record: measured 2026-10-13 on Ada, nine downstream runs were each superseded before their record, so
none was learned and every round 0 planned blind.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Final

from lab_commons.compute.measured import HEAVY_SHARE, Measured, memory_band
from lab_commons.home import part
from lab_commons.hpc.budget import ask_of, charge
from lab_commons.hpc.builds import ItemWall
from lab_commons.hpc.cluster import Runner, SubmitLimit, Unreachable, probe, scancel, submit_bands
from lab_commons.hpc.config import Config, Cost, JobSpec, Policy
from lab_commons.hpc.grants import Grant, Machine
from lab_commons.hpc.homedoor import QuotaRefused, guard
from lab_commons.hpc.layout import RUNS, run_tree
from lab_commons.hpc.needsets import need_sets
from lab_commons.hpc.plan import SUBMIT_ROOM_SPENT, Plan, allocate, grantable_gb, spend
from lab_commons.hpc.prep import prep_cost, prep_dir, read_prep, refuse_unsatisfiable, submit_prep
from lab_commons.hpc.records import (
    current_state,
    record_of,
)
from lab_commons.hpc.shards import balance
from lab_commons.hpc.shell import (
    BUILD_FAILED,
    ENTRY_MODULE,
    ENV,
    ITEM_MODULE,
    TASK_CARGO_DEBUG,
    TASK_CARGO_TARGET,
    RunSpec,
    facts,
    group_items,
    nothing_collected,
    parse_collection_errors,
    parse_entry_items,
    parse_ids,
    parse_times,
)
from lab_commons.hpc.slurm import Snapshot
from lab_commons.hpc.sshgate import locked
from lab_commons.hpc.testcells import TestCell
from lab_commons.hpc.tree import NotSubmitted
from lab_commons.outcomes import Cell, Reason, Status

__all__ = [
    'ACTIVE',
    'OOM_ROUNDS',
    'RETRIES',
    'NoRoom',
    'admission',
    'admission_lock',
    'bounds_of',
    'cancel_run',
    'drop_state',
    'item_seconds',
    'load_state',
    'plan_first_round',
    'prep_active',
    'save_state',
    'selected',
    'set_aside',
    'shares_home',
    'submit_round',
    'submit_run',
    'withdraw_pending',
]


class NoRoom(NotSubmitted):
    """The HOST had no room for the part (no headroom at first submit, or held on an account/QOS limit).

    A fact about the host, never a result about the sha: it is released RETRYABLE, so the part
    stays open to every host. Waiting is contention, never a learned ask: the part retries at the same size.
    """


def admission_lock() -> Path:
    """The machine-wide lock every probe-to-``sbatch`` window of this machine holds (:func:`admission`)."""
    return part('state') / 'hpc-admission.lock'


@contextmanager
def admission(
    runners: Mapping[tuple[str, ...], Runner], grants: Iterable[Grant]
) -> Iterator[list[tuple[Grant, Snapshot]]]:
    """*grants* probed, held under :func:`admission_lock` until the block -- the plan and its ``sbatch`` -- ends.

    ezztz 2026-12-01: a tick detached twenty submits (:mod:`dev_lab.dev.forgesubmit`); each probed the same 96 CPU
    free before any sbatched, and the forge held 168 of 96. Under the lock the next submit's probe reads this
    one's jobs in ``squeue``, so each submit debits the headroom before the next plans on it.
    """
    with locked(admission_lock()):
        yield [(g, probe(runners[g.account], g.slurm_account, exclude=g.exclude_nodes)) for g in grants]


def item_seconds(policy: Policy) -> float:
    """An item's budget: the shortest shard, unpadded, a padded item alone never passes ``[policy] shortest_shard``."""
    return policy.shard_minutes_min * 60 / policy.safety


#: Slurm states during which a shard may still write its results.
ACTIVE: Final = frozenset({'PENDING', 'RUNNING', 'REQUEUED', 'CONFIGURING', 'COMPLETING', 'RESIZING', 'SUSPENDED'})

#: Rounds after the first that re-run what a killed shard left unfinished.
RETRIES: Final = 2

#: Rounds a LONE id may be killed for memory below the ceiling before it is ``OUT_OF_MEMORY`` by id.
OOM_ROUNDS: Final = 3


def shares_home(grant: Grant, builder: Grant) -> bool:
    """Whether *grant* may run a round of the tree *builder* built: same cluster AND same login user.

    The tree, its venv and the item runner live in the BUILDER'S root. Measured 2026-10-09: two
    grants on one cluster under different users -- the build ran in one home and the
    rounds went to the other, whose run tree held no env, so 276 shards died on
    ``.venv/bin/activate``. Same cluster is not same home.
    """
    return grant.same_cluster(builder) and grant.user == builder.user


def _state_dir(sha: str, part: str) -> str:
    """One run is one PART of one sha: two parts of a sha are two runs, never one state (Ada, 2026-10-17)."""
    return f'{RUNS}/{sha}/{part}'


def save_state(run: Runner, state: dict[str, Any]) -> None:
    """Write *state* to its run's ``state.json`` on the cluster *run* reaches, whole or not at all.

    It is written beside its name and renamed: a full disk cut two states at 8 MiB, and no tick could read either
    again (2026-12-31). A write that fails leaves the last whole state.
    """
    where = _state_dir(state['sha'], state['platform'])
    new = f'{where}/state.json.new'
    run(f'mkdir -p {where} && cat > {new} && mv -f {new} {where}/state.json', json.dumps(state))


def drop_state(run: Runner, state: Mapping[str, Any]) -> None:
    """Remove *state*'s ``state.json``: a run that submitted no round is none, and a caller retrying it submits anew."""
    run(f'rm -f {_state_dir(state["sha"], state["platform"])}/state.json', None)


@contextmanager
def _no_room() -> Iterator[None]:
    """A refusal for want of QOS submits -- planned (:data:`SUBMIT_ROOM_SPENT`) or Slurm's -- as :class:`NoRoom`.

    Ada 2026-10-21: an ``sbatch`` refused on :data:`~lab_commons.hpc.cluster.SUBMIT_LIMIT` stuck its run on
    ``bash exited 1`` every tick, holding the claim while other grants had headroom. The probe's room can be
    stale (another session submits between the probe and the ``sbatch``), so the refusal itself is the signal.
    """
    try:
        yield
    except SubmitLimit as refused:
        msg = f'the QOS refused the round, so a host with room takes it: {refused}'
        raise NoRoom(msg) from refused
    except ValueError as refused:
        if SUBMIT_ROOM_SPENT not in str(refused):
            raise
        msg = f'nothing was submitted: {refused}'
        raise NoRoom(msg) from refused


def planned(state: Mapping[str, Any]) -> Measured:
    """What a PLAN prices with: the run's learned facts raised to its commit's declared floors (``priced``)."""
    return Measured.of(state['measured']).floored(state['priced'])


def _round_wall(spec: RunSpec) -> ItemWall:
    """The per-test wall of a run of *spec*: its declared one, its ceiling no higher than ``RunSpec.longest_s``.

    Measured 2027-01-02: each kill doubles what a test is priced at, so six tests had climbed from 2700 s to the
    ceiling of two hours, and every round held its other tests for them.
    """
    wall = spec.builds.item_wall
    if spec.longest_s is None:
        return wall
    ceiling = min(wall.ceiling_s, spec.longest_s)
    return replace(wall, ceiling_s=ceiling, floor_s=min(wall.floor_s, ceiling))


def item_walls(ids: Sequence[str], state: Mapping[str, Any]) -> dict[str, int]:
    """Each id's wall in seconds: the run's declared :class:`ItemWall` over what the id was MEASURED to take.

    The measurement is the larger of its recorded duration and its floor (a kill's lower bound); an id with
    neither is unmeasured. One a marker may set aside (``state['bounded']``) is cut at the bound past which it is
    :func:`set_aside`. *state* is current (:func:`lab_commons.hpc.records.current_state`).
    """
    wall = ItemWall(**state['item_wall'])
    measured = planned(state)
    seen = {**measured.floors, **{n: max(s, measured.floors.get(n, 0.0)) for n, s in measured.durations.items()}}
    bounded = state.get('bounded', {})
    walls = {node: wall.bound(seen.get(node)) for node in ids}
    return {node: min(s, math.ceil(bounded[node])) if node in bounded else s for node, s in walls.items()}


@_no_room()
def submit_round(
    state: dict[str, Any],
    pending: list[list[str]],
    *,
    runners: dict[str, Runner],
    snapshots: list[tuple[Grant, Snapshot]],
    machine: Machine,
    cost: Cost,
    policy: Policy,
    depth: int | None = None,
) -> None:
    """Plan and submit round ``len(state['rounds'])`` of *pending* among the grants of *snapshots*.

    *depth* is how many rounds its ids ran before it (their retries are counted by it); ``None``: every round so far.

    EACH ITEM ASKS ITS OWN MEMORY (:meth:`Measured.item_gb`: its files' learned peaks accumulated, times the safety,
    times this run's growth of a file whose item was OOM-killed), held to the most any grant gives. A Slurm array
    asks one memory for all its tasks, so items are grouped by memory class (:func:`memory_band`) and
    each class is its own array of one manifest (:func:`submit_bands`). The heaviest class picks the grant;
    the others plan on it, since the tree lives in its home. A class without room now waits in the queue; the round is
    refused only when no class has any.
    """
    tag = f'{state["stamp"]}-r{len(state["rounds"])}'
    measured = planned(state)
    grown = state.get('grown', {})
    grantable = grantable_gb(snapshots)
    held_mb = state.get('held', {})
    asks = [
        max(measured.item_gb(ids, cost, policy, grown), max((held_mb.get(n, 0.0) for n in ids), default=0.0) / 1024)
        for ids in pending
    ]
    held = [ask if grantable is None else min(ask, grantable) for ask in asks]
    classes: dict[int, list[int]] = {}
    for index, gb in enumerate(held):
        classes.setdefault(memory_band(gb), []).append(index)
    chosen: Grant | None = None
    order: list[int] = []
    plans: list[Plan] = []
    bands: list[dict[str, Any]] = []
    unmeasured: set[str] = set()
    for key in sorted(classes, reverse=True):
        members = classes[key]
        group = [pending[i] for i in members]
        seconds, guessed = measured.estimate(group, cost)
        mem_gb = max(held[i] for i in members)
        options = snapshots if chosen is None else [(g, s) for g, s in snapshots if g == chosen]
        chosen, plan = allocate(
            len(group),
            replace(cost, mem_gb=mem_gb),
            options,
            session=machine.session,
            policy=policy,
            seconds=seconds,
            paging=machine.paging,
            rerun_safe=True,  # a forge test part reruns to the same verdict
        )
        local, shards = balance(seconds, plan.shards)
        snapshots = spend(snapshots, chosen, plan, len(shards))  # the next band plans on the room this one left
        plan = _rewalled(plan, shards, [seconds[i] for i in local], policy)
        base, first = len(order), sum(len(p.shards) for p in plans)
        order += [members[i] for i in local]
        plans.append(replace(plan, shards=tuple((a + base, b + base) for a, b in plan.shards)))
        at_ceiling = None if grantable is None else max(asks[i] for i in members) >= grantable
        bands.append(
            {
                'shards': [first, first + len(plan.shards)],
                'mem_mb': plan.mem_mb,
                'cpus': plan.cpus,
                'minutes': plan.minutes,
                'throttle': plan.throttle,
                'at_ceiling': at_ceiling,
                'top_minutes': plan.top_minutes,
            }
        )
        unmeasured |= set(guessed)
    if chosen is None:
        msg = 'a round was planned over no pending items'
        raise ValueError(msg)
    if not state['rounds']:
        _require_room(chosen, plans)
    pending = [pending[i] for i in order]
    ceiling = {'timeout_s': state['timeout_s']} if state.get('timeout_s') else {}
    entry = state['prep_job'].get('entry', '')
    items = [
        {'ids': group, 'stream': f'.lab-ci/{tag}.jsonl', 'item': i, 'walls': item_walls(group, state), **ceiling}
        | ({'entry': entry, 'payloads': {node: state['payloads'][node] for node in group}} if entry else {})
        for i, group in enumerate(pending)
    ]
    sha = state['sha']
    job = JobSpec(
        name=job_name(sha, state['platform']),
        workdir=run_tree(sha),
        setup=(ENV, TASK_CARGO_TARGET, TASK_CARGO_DEBUG) if entry else (ENV,),
        entry=f'{ENTRY_MODULE if entry else ITEM_MODULE}:run',
    )
    config = Config(job=job, cost=cost, policy=policy)
    charge(runners[chosen.account], chosen, sum(ask_of(plan) for plan in plans))
    run_dir, job_ids = submit_bands(runners[chosen.account], plans, config, items, stamp=tag)
    for band, job_id in zip(bands, job_ids, strict=True):
        band['job_id'] = job_id
    whole = replace(
        plans[0],
        shards=tuple(s for p in plans for s in p.shards),
        minutes=max(p.minutes for p in plans),
        mem_mb=max(p.mem_mb for p in plans),
        throttle=sum(p.throttle for p in plans),
        makespan_minutes=max(p.makespan_minutes for p in plans),
    )
    record = {**_plan_record(whole, chosen, job_ids, run_dir), 'bands': bands, 'unmeasured': sorted(unmeasured)}
    record['depth'] = len(state['rounds']) if depth is None else depth
    state['rounds'].append(record)
    state['current'] = {
        'account': chosen.account,
        'round': len(state['rounds']) - 1,
        'tag': tag,
        'items': items,
        'job_ids': job_ids,
        'shards': len(whole.shards),
        'bands': bands,
    }


def _require_room(chosen: Grant, plans: Sequence[Plan]) -> None:
    """Refuse a first round none of whose memory classes has room now: contention, not need, so nothing is learned.

    Raises:
        NoRoom: naming the lightest class.

    """
    if any(plan.room != 0 for plan in plans):
        return
    lightest = min(plans, key=lambda plan: plan.mem_mb)
    msg = (
        f'{chosen.name} has no headroom now for one task of {lightest.cpus} CPU and {lightest.mem_mb / 1024:.1f} GB, '
        "the lightest of the part, beside what the account's own jobs hold; nothing was submitted, so a host with room "
        'takes it'
    )
    raise NoRoom(msg)


def _rewalled(plan: Plan, shards: tuple[tuple[int, int], ...], seconds: list[float], policy: Policy) -> Plan:
    """*plan* over the balanced *shards*: its wall the slowest padded shard.

    Never longer than the plan's own wall, which the partition ceiling already held.
    """
    slowest = max(sum(seconds[a:b]) for a, b in shards) * policy.safety
    minutes = min(plan.minutes, max(1, math.ceil(slowest / 60)))
    waves = plan.makespan_minutes // plan.minutes
    return replace(plan, shards=shards, minutes=minutes, makespan_minutes=waves * minutes)


def submit_run(
    spec: RunSpec,
    machine: Machine,
    connect: Callable[[Grant], Runner],
    *,
    policy: Policy,
    stamp: str | None = None,
    history: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pick the grant, ``sbatch`` the run's PREP JOB and leave the run's state ON THE CLUSTER. Returns that state.

    The login node only receives text and an ``sbatch`` (:func:`lab_commons.hpc.prep.submit_prep`): the fetch,
    the env and native builds, the needs probe and the collection run in the prep job on a compute node. Round 0
    is planned by the first :func:`lab_commons.hpc.gather.gather_run` after that job left Slurm
    (:func:`plan_first_round`). The state is ``<root>/runs/<sha>/<part>/state.json``; *history* is a previous
    record, read for its measurements only. Nothing here waits for a job.
    """
    runners = {g.account: connect(g) for g in machine.grants}
    ask = spec.builds.prep  # the prep job's declared ask, never one test's *cost*
    with admission(runners, machine.grants) as snapshots:
        refuse_unsatisfiable(ask, snapshots)
        grant, plan = allocate(
            1,
            prep_cost(ask),
            snapshots,
            session=machine.session,
            policy=policy,
            seconds=[ask.seconds],
            paging=machine.paging,
            rerun_safe=True,
        )
        run = runners[grant.account]
        try:
            guard(run, f'run submit {spec.sha[:12]} on {grant.name}', now=time.time())
        except QuotaRefused as full:
            raise NoRoom(str(full)) from full  # the ACCOUNT is full: retryable, never a verdict on the sha
        shipping = time.monotonic()
        prep_job = submit_prep(spec, run, plan, name=job_name(spec.sha, spec.part))
    state: dict[str, Any] = {
        'sha': spec.sha,
        'repo': spec.repo_url,
        'stamp': stamp or time.strftime('%Y%m%d-%H%M%S'),
        'scope': spec.scope,
        'timeout_s': spec.timeout_s,
        'item_wall': asdict(_round_wall(spec)),
        'platform': spec.part,
        'system': '',
        'env': '',
        'resolved': [],
        'builds': {'env': spec.builds.env_key, 'native': spec.builds.native_key},  # <root>/envs, <root>/native keys
        'cluster': grant.hosts[0],
        'python': '',
        'prep': {'ship': round(time.monotonic() - shipping)},
        'prep_job': {
            'job_id': prep_job,
            'account': list(grant.account),
            'collect': spec.collect,
            'only': None if spec.only is None else sorted(spec.only),
            'resources': list(spec.vocabulary.resources),
            'entry': spec.entry,
            'awaiting': [list(one) for one in spec.awaiting],
        },
        'handed': {},
        'awaiting': {},
        'cells': {},
        'measured': Measured.of(history or {}).record(),
        'priced': spec.builds.priced_floors,  # the commit's declared floors; only a plan reads them (planned)
        'rounds': [],
        'grown': {},  # node id -> this run's memory growth after an OOM kill cut it
        'held': {},  # node id -> the ask (MB) the OOM-killed multi-id item it was in ran at: its halves' least
        'carried': {},
    }
    save_state(run, state)
    return state


def prep_active(run: Runner, state: Mapping[str, Any]) -> bool:
    """Whether the run's prep job is still in Slurm (pending or running); a job Slurm forgot is done."""
    job = state['prep_job']['job_id']
    said = run(f'squeue -h -j {job} -o %T 2>/dev/null || true', None).split()
    return any(word in ACTIVE for word in said)


#: The lines of a failed fetch step's output its refusal quotes (git's own error, above the verdict).
_FETCH_TAIL: Final = 3


def _prep_refusal(state: Mapping[str, Any], said: Mapping[str, str], where: str) -> str:
    """Why the prep stopped before collecting, from the first step that says so; :class:`NotSubmitted`'s text."""
    sha, job = state['sha'], state['prep_job']['job_id']
    needs = said.get('needs', '').splitlines()
    lacking = [line.removeprefix('@@@ missing ') for line in needs if line.startswith('@@@ missing ')]
    if lacking:
        return f'{where} lacks {", ".join(lacking)} on its compute node (prep job {job}); nothing was fetched or built'
    fetched = said.get('fetch', '').strip().splitlines()
    if 'fetch' in said and fetched[-1:] != ['have']:
        git = ' / '.join(line.strip() for line in fetched[-_FETCH_TAIL - 1 : -1] if line.strip())
        return f'commit {sha} is not on {state["repo"]} and no pack of it was shipped (prep job {job})' + (
            f'; git said: {git}' if git else ''
        )
    if BUILD_FAILED in said.get('built', ''):
        tail = said['built'].split(BUILD_FAILED, 1)[1].strip()
        return f'the build for {sha[:12]} failed on {where} (prep job {job}), nothing was submitted; {tail}'
    return (
        f'the prep job {job} of {sha[:12]} ended before its collection finished, nothing was submitted; '
        f'its log is {prep_dir(sha, state["platform"])}/prep.log'
    )


def selected(ids: list[str], errored: list[str], only: Iterable[str] | None) -> tuple[list[str], list[str]]:
    """The collected *ids* and collection *errored* paths a narrowed run keeps; all of them when *only* is ``None``.

    *only* names node ids (``run submit --only``) or test FILES (a forge's incremental reach), and the run state
    holds it as a plain list: an id is kept when it or its file is named, an errored path when it is a named file or
    an id's file. Measured 2026-12-01: ``node in <list of files>`` kept no id, so every incremental run was released
    "no test was collected" although its collector listed tests. An entry part's items are no files: *only* never
    reaches them (:func:`plan_first_round`).
    """
    if only is None:
        return ids, errored
    named = set(only)
    files = {one.split('::', 1)[0] for one in named}
    return [n for n in ids if n in named or n.split('::', 1)[0] in named], [p for p in errored if p in files]


def bounds_of(state: Mapping[str, Any], said: Mapping[str, str]) -> dict[str, float]:
    """``{id: seconds}`` of the ids a marker of ``RunSpec.awaiting`` may set aside, each at the least of its bounds.

    *said* is the prep's output (``awaiting-<i>``: the ids carrying the marker of pair *i*). An id the run names itself
    (``RunSpec.only``) has no bound. The marker is the tested repo's and is read at every collection, so an id whose
    reference arrived is back by itself.
    """
    named = set(state['prep_job']['only'] or ())
    found: dict[str, float] = {}
    for index, (_marker, seconds) in enumerate(state['prep_job'].get('awaiting', ())):
        for node in parse_ids(said.get(f'awaiting-{index}', '')):
            if node not in named:
                found[node] = min(seconds, found.get(node, seconds))
    return found


def set_aside(learned: Mapping[str, float], bounded: Mapping[str, float]) -> dict[str, float]:
    """``{id: its learned seconds}`` of the *bounded* ids this run does not run: each took over its bound by *learned*.

    What a repo marks so is worth its time only when somebody asks for it. One without a learned time runs up to its
    bound, and so learns it: cut there it is set aside by the gather, never red and never tried again (integrator
    ruling 2026-12-30: a map of 486 points ran 4 h in five rounds, judged by nothing). The times are the run's own
    (``state['measured']``, read once at its submission), never the account's live table: on 2027-01-01 a batch left
    out two cells of 145 s and 426 s that its plan had priced right, and no record said so.
    """
    return {node: learned[node] for node, over in sorted(bounded.items()) if learned.get(node, 0.0) > over}


def _known(measured: dict[str, dict[str, float]], bounded: Mapping[str, float]) -> dict[str, float]:
    """Each id's learned seconds; a *bounded* id that once finished drops its floor from *measured*.

    A kill floors every id of its item, so what a finished run took is the better word, and a floor the gather finds
    on such an id is then this run's own.
    """
    for node in bounded.keys() & measured['durations'].keys():
        measured['floors'].pop(node, None)
    return {**measured['floors'], **measured['durations']}


def plan_first_round(
    state: dict[str, Any],
    runners: dict[tuple[str, ...], Runner],
    machine: Machine,
    *,
    cost: Cost,
    policy: Policy,
    carry: Callable[[str], Mapping[str, tuple[str, str, str]]] | None = None,
) -> None:
    """Read the finished prep job's outputs, plan round 0 and submit it; or write the record when nothing is left.

    Raises :class:`NotSubmitted` (no test ran) for a missing need, an unfetchable commit, a failed build, an env
    that names no hash, or an empty collection. *carry*, given the env key the build reported, names the cells
    earlier runs of THAT env hold for ids whose cell cannot have changed (``{node: (plain cell, origin sha, run
    sha)}``, :func:`dev_lab.dev.forgecarry.carry_from`). Those of the ids collected here are recorded with their
    origin in ``carried`` and never submitted; nor is an id :func:`set_aside`, named in ``awaiting``. The caller
    saves the state.
    """
    prep = state['prep_job']
    account = tuple(prep['account'])
    grant = next(g for g in machine.grants if g.account == account)
    run = runners[account]
    where = f'{grant.name} ({state["cluster"]})'
    said = read_prep(run, state['sha'], state['platform'])
    if 'collected' not in said:
        raise NotSubmitted(_prep_refusal(state, said, where))
    told = facts(said['built'])
    if not told.get('env'):
        msg = (  # the cause and its door lead: a forge status keeps only the first ~139 characters of this
            'no env hash: lab_commons.envkey is not importable in the venv, so no part could be carried -- relock '
            f'the repo onto a lab-commons that ships it; built for {state["sha"][:12]} on {where}, nothing submitted'
        )
        raise NotSubmitted(msg)
    collected = said['collected']
    entry = prep.get('entry', '')
    if entry:  # its own items: each a node with a payload, no pytest errors and no resource markers
        try:
            state['payloads'] = parse_entry_items(collected)
        except ValueError as malformed:  # the commit's own items callable: a verdict on it, never a stall
            raise NotSubmitted(str(malformed)) from malformed
        ids, errored = list(state['payloads']), []
    else:
        ids, errored = selected(parse_ids(collected), parse_collection_errors(collected), prep['only'])
    if not ids:
        raise NotSubmitted(nothing_collected(run_tree(state['sha']), prep['collect'], collected))
    carrying = {name: set(parse_ids(said.get(f'also-{i}', ''))) for i, name in enumerate(prep['resources'])}
    owners = {} if entry else need_sets(ids, carrying)
    handed = {node: owner for node, owner in sorted(owners.items()) if owner != state['platform']}
    broken = TestCell(Cell(Status.REJECTED, reason=Reason('collection', 'the file did not collect'))).to_plain()
    cells: dict[str, dict[str, Any]] = dict.fromkeys(errored, broken)
    present = set(ids)
    offered = carry(told['env']) if carry else {}
    taken = {
        node: held for node, held in offered.items() if node in present and node not in cells and node not in handed
    }
    cells.update({node: held[0] for node, held in taken.items()})
    bounded = {n: s for n, s in bounds_of(state, said).items() if n in present and n not in cells and n not in handed}
    awaiting = set_aside(_known(state['measured'], bounded), bounded)
    state.update(
        {
            'system': told.get('platform', ''),
            'env': told['env'],
            'resolved': json.loads(told.get('resolved') or '[]'),  # every name==version it ran against (envkey)
            'python': told.get('python', ''),
            'prep': {**state['prep'], **parse_times(said['built']), **parse_times(collected)},
            'handed': handed,
            'awaiting': awaiting,
            'bounded': {node: over for node, over in sorted(bounded.items()) if node not in awaiting},
            'cells': cells,
            'carried': {node: held[1] for node, held in taken.items()},
        }
    )
    files = group_items([node for node in ids if not (node in handed or node in taken or node in awaiting)])
    measured = planned(state)

    def band(ids: list[str]) -> int:
        return memory_band(measured.item_gb(ids, cost, policy))

    with admission(runners, [g for g in machine.grants if shares_home(g, grant)]) as same_cluster:
        ceiling_gb = grantable_gb(same_cluster)
        heavy = measured.heavy(files, cost, policy, ceiling_gb=ceiling_gb)
        state['heavy'] = sorted(heavy)  # packed alone, and left out of the peak that prices the part (job_measured)
        # the bar, so a file that crosses it DURING the run is left out of that peak too (job_measured)
        state['heavy_bar_gb'] = None if ceiling_gb is None else ceiling_gb * HEAVY_SHARE
        pending = measured.pack(files, cost, item_seconds(policy), band, alone=heavy)
        if not pending:  # every id was carried, handed or set aside: the record needs no job
            state['record'] = record_of(state, grant.slurm_account)
            return
        submit_round(state, pending, runners=runners, snapshots=same_cluster, machine=machine, cost=cost, policy=policy)


def cancel_run(
    sha: str,
    part: str,
    machine: Machine,
    connect: Callable[[Grant], Runner],
    *,
    also: Sequence[str] = (),
    aliases: Sequence[str] = (),
) -> list[str]:
    """``scancel`` every recorded round of *sha*'s run of *part*, *also*, and any job of its name Slurm holds.

    THE DELIBERATE STOP (a user's or integrator's): started tasks die too. Supersession never calls it
    (:func:`withdraw_pending`).
    """
    shell, _names, ids = _run_jobs(sha, part, machine, connect, also=also, aliases=aliases)
    if ids:
        scancel(shell, ids)
    return ids


def withdraw_pending(
    sha: str,
    part: str,
    machine: Machine,
    connect: Callable[[Grant], Runner],
    *,
    also: Sequence[str] = (),
    aliases: Sequence[str] = (),
) -> list[str]:
    """Withdraw every NOT-YET-STARTED task of *sha*'s run of *part*; the job ids still started after it.

    NEWEST-HEAD-ONLY (user ruling 2026-10-22): a superseded run loses its pending tasks and keeps its started
    ones -- ``scancel --state=PENDING`` drops only an array's pending elements, never a running one. ``[]``
    means nothing of the run is left running.
    """
    shell, names, ids = _run_jobs(sha, part, machine, connect, also=also, aliases=aliases)
    if not ids:
        return []
    scancel(shell, ids, '--state=PENDING')
    return sorted(set(shell(f'squeue -h --me -n {names} -t {_STARTED} -o %F', None).split()))


#: The squeue states of a task that has STARTED: supersession never cancels one.
_STARTED: Final = 'RUNNING,COMPLETING,CONFIGURING,SUSPENDED'


def _run_jobs(
    sha: str,
    part: str,
    machine: Machine,
    connect: Callable[[Grant], Runner],
    *,
    also: Sequence[str],
    aliases: Sequence[str],
) -> tuple[Runner, str, list[str]]:
    """The shell, the job names, and every job id of the run: each recorded round, *also*, and squeue's by name.

    Names are its :func:`job_name` and *aliases*; squeue's ``%F`` is the array's own id (``%i`` spells a
    pending array ``7683032_[12-68%1]``, which ``scancel`` refuses: Ada 2026-10-14).
    """
    try:
        state, _ = load_state(sha, part, machine, {grant.account: connect(grant) for grant in machine.grants})
        recorded = [job for one in state['rounds'] for job in one['job_ids']]
        recorded += [state['prep_job']['job_id']] if 'prep_job' in state else []
    except Unreachable:
        raise
    except RuntimeError:  # no state.json: only what Slurm holds by name
        recorded = []
    shell = connect(machine.grants[0])
    names = ','.join((job_name(sha, part), *aliases))
    held = shell(f'squeue -h --me -n {names} -o %F', None).split()
    return shell, names, sorted({*recorded, *also, *held})


def job_name(sha: str, part: str) -> str:
    """The Slurm job name of the run of *part* on *sha*: another part of the sha never takes it for its own."""
    return f'run-{sha[:12]}-{part}'


def load_state(sha: str, part: str, machine: Machine, runners: dict[str, Runner]) -> tuple[dict[str, Any], Runner]:
    """The state of *sha*'s run of *part* from whichever grant holds it; :class:`Unreachable` when none answered."""
    answered = False
    for grant in machine.grants:
        try:
            text = runners[grant.account](f'cat {_state_dir(sha, part)}/state.json 2>/dev/null || true', None)
        except Unreachable:
            continue
        answered = True
        if text.strip():  # a retired shape is refused by name with its migration
            return current_state(json.loads(text)), runners[grant.account]
    if not answered:
        msg = f'no login host of any grant answered; the jobs of {sha[:12]} keep running -- gather again later'
        raise Unreachable(msg)
    msg = f'no run of {sha} ({part}) was submitted on any grant (no {_state_dir(sha, part)}/state.json)'
    raise RuntimeError(msg)


def _plan_record(plan: Plan, grant: Grant, job_ids: list[str], run_dir: str) -> dict[str, Any]:
    return {**asdict(plan), 'grant': grant.name, 'job_ids': job_ids, 'run_dir': run_dir}
