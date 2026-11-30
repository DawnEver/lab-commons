"""THE ONE MEASURED DEMAND TABLE: what a repository's finished runs measured, carried to its next admission.

ONE FILE PER REPOSITORY, ``<machine home>/state/compute-learned/<key>.json`` (:func:`directory`), keyed by
the remote URL and machine-local, so it serves every host and grant the machine holds. It holds two
kinds of fact, both written by finished runs -- a box run (:mod:`dev_lab.dev.forgeproduce`) and a
Slurm run (:mod:`lab_commons.hpc.run`) alike -- and never by hand:

* PER TEST (:class:`Measured`) -- what prices a shard and a worker: seconds per node id, floors, per-file
  overheads and per-file peak RSS. :meth:`Measured.pack` cuts a Slurm array from it, grouping files by memory class;
  :meth:`Measured.item_gb` is one item's memory;
  :meth:`Measured.worker_gb` is the memory one worker needs -- a Slurm task's request and a box
  selection's claim (:func:`dev_lab.dev.verifybox.selection_mem_gb`).
* PER JOB (:class:`Run`), keyed by ``(producer, need-set)`` -- the job's peak memory, cpu-seconds and wall
  seconds, read back as a :class:`~lab_commons.compute.model.Demand` by :func:`demand`, with a declared
  prior for a job never measured.

WHY IT IS NOT A FLAG. Measured 2026-10-11: the submit flag naming a previous record was optional and no
caller passed it, so every downstream run planned round 0 blind -- 4441 of 4441 files priced at ``[cost]``
and 1 GB, 26 of 93 shards OUT_OF_MEMORY, two retry rounds that took 3.0 of the run's 4.2 hours.

See :mod:`lab_commons.compute.measured` for how the per-test facts are kept and read.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, Final, Protocol

from lab_commons import home
from lab_commons.compute.durable import durable_text, read_table
from lab_commons.compute.measured import (
    _MB_PER_GB,
    HEAVY_SHARE,
    OOM_GROWTH,
    Measured,
    file_of,
    killed_need_mb,
    task_gb,
)
from lab_commons.compute.model import Demand
from lab_commons.hpc.config import Cost, Policy
from lab_commons.hpc.needsets import needs_of

__all__ = [
    'ASKED',
    'ASK_CEILING_SHARE',
    'BOX_HEADROOM',
    'BOX_WALL_S',
    'CLUSTER_PRIOR',
    'EXITED',
    'LOCAL',
    'MEMORY_KILLED',
    'PART_FILES',
    'PART_WIDTH',
    'PRICED_ENDINGS',
    'SLURM',
    'ClusterAsk',
    'Run',
    'box_demand',
    'cluster_demand',
    'demand',
    'directory',
    'fit_width',
    'folded',
    'forget',
    'learn_peaks',
    'learn_record',
    'learn_round',
    'learned',
    'main',
    'part_files',
    'record_ask',
    'record_kills',
    'record_run',
    'request_demand',
    'run_of',
    'selection_gb',
    'worker_gb',
]

#: A run that ENDED BY ITSELF (``ProcessEnd.reason`` ``exit``): the one ending whose peak is a price.
EXITED: Final = 'exit'

#: The box ended the tree AT its declared memory (``ProcessEnd.reason`` ``memory``): the declaration was too small.
MEMORY_KILLED: Final = 'memory'

#: A floor raised by an ask a job proved it needed (:func:`record_ask`), not by a run's own peak. ITS
#: ``peak_mem_gb`` IS THE ASK ITSELF, one task's ``--mem``: it already carries its margin (OOM growth), so it is
#: demanded as stored and never times the safety again (:func:`cluster_demand`). A measured exit replaces it.
ASKED: Final = 'ask'

#: The most of a grant's memory ceiling a recorded ask may reach: strictly below it, so a learned ask still fits
#: beside the account's other jobs (Ada 2026-11-08: 240 GB x1.5 = the whole 360 GB ceiling starved every base).
ASK_CEILING_SHARE: Final = 0.9

#: THE ENDINGS A ROW MAY PRICE FROM. A run stopped any other way -- the box's wall, ``timeout``'s SIGTERM (exit 124),
#: a Ctrl-C, a crash -- was stopped MID-CLIMB: its peak is a LOWER bound of its need and says nothing of how much
#: more it would have taken, so it is not a price and is never written (it may not even raise one: a raised floor
#: is a refusal of the next run for memory it was never shown to need -- 2026-10-26, 23-26 GB learned from
#: timed-out runs refused every later run of their shape). A MEMORY kill is the exception because the BOX chose
#: the limit: the need is proven past it, so it grows a floor by :data:`OOM_GROWTH`. A row WITHOUT an ending
#: (written before rows carried one) cannot be told from a timeout's and is read as unmeasured.
PRICED_ENDINGS: Final = frozenset({EXITED, MEMORY_KILLED, ASKED})

# --- per job: (producer, need-set) -> Run --------------------------------------------------------------


@dataclass(frozen=True)
class Run:
    """What one finished job measured: peak memory of its whole process tree, cpu-seconds, wall seconds."""

    peak_mem_gb: float
    cpu_s: float
    wall_s: float
    tree_files: float = 0.0  # what a cluster run left in the home of its own (its tree and run); 0 is unmeasured
    env_files: float = 0.0  # its env's, shared by every run of the env's key (lab_commons.hpc.builds); 0 unmeasured

    def __post_init__(self) -> None:
        """Refuse a measurement no run could have produced."""
        if self.peak_mem_gb < 0 or self.cpu_s < 0 or self.wall_s <= 0 or min(self.tree_files, self.env_files) < 0:
            msg = f'a run measures a non-negative peak and cpu and a positive wall, got {self}'
            raise ValueError(msg)

    @property
    def cpu_hours(self) -> float:
        """Cpu-seconds in hours -- the cost :func:`lab_commons.compute.model.rank` divides value by."""
        return self.cpu_s / 3600

    def demand(self, needs: Iterable[str] = ()) -> Demand:
        """The vector admission compares: the cores it kept busy, its peak memory, one of each named need."""
        cores = max(1, math.ceil(self.cpu_s / self.wall_s - 1e-9))
        return Demand({'cpu': cores, 'mem_gb': self.peak_mem_gb, **dict.fromkeys(needs, 1.0)})


def _key(producer: str, needs: Iterable[str]) -> str:
    return f'{producer}|{",".join(sorted(needs))}'


def directory() -> Path:
    """``compute-learned/`` in the machine home's state (:func:`lab_commons.home.part`)."""
    return home.part('state') / 'compute-learned'


def _path(repo: str) -> Path:
    return directory() / f'{hashlib.sha256(repo.encode("utf-8")).hexdigest()[:16]}.json'


READ_RETRY_S: Final = 0.5
"""How long a reader waits out a table it cannot parse before reading it as nothing learned (seconds)."""


SETTLED_S: Final = 2.0
"""A file older than this (seconds) is settled: no rewrite can still share its clock tick, so its stat names it."""

_PARSED: dict[Path, tuple[bytes, tuple[int, int, int, int], dict[str, Any]]] = {}


def _identity(stat: os.stat_result) -> tuple[int, int, int, int]:
    """The file's identity: every writer here replaces the WHOLE file by rename, which gives it a new id."""
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


def _parsed(path: Path) -> dict[str, Any]:
    """*path*'s table, read once per file version and parsed once per CONTENT (its digest); none is ``{}``.

    One forge read asked for the same 24 MB table ~119 times; reading and hashing it each time cost ~10 s.
    A SETTLED file (older than :data:`SETTLED_S`) whose identity -- device, id, size, mtime -- is unchanged is
    the held version and is not read again. A younger file may still be rewritten within one clock tick
    keeping size and mtime, so it is read and its digest compared: a changed table is never served stale.
    The table returned is SHARED: callers copy before they change it, as every writer here does.
    """
    try:
        stat = path.stat()
    except FileNotFoundError:
        return {}
    identity = _identity(stat)
    held = _PARSED.get(path)
    if held is not None and held[1] == identity and time.time() - stat.st_mtime > SETTLED_S:
        return held[2]
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    digest = hashlib.blake2b(raw, digest_size=16).digest()
    if held is not None and held[0] == digest:
        _PARSED[path] = (digest, identity, held[2])
        return held[2]
    table = json.loads(raw.decode('utf-8'))
    _PARSED[path] = (digest, identity, table)
    return table


def learned(repo: str) -> dict[str, Any]:
    """Everything learned for *repo* (the per-test keys of :class:`Measured`, and ``runs``); none yet is ``{}``.

    The table is ADVISORY: an unparsable one (a writer from before whole-file writes, a torn disk) is
    retried for :data:`READ_RETRY_S`, then quarantined and read as ``{}`` -- the caller's prior -- never raised
    through a run (:func:`~lab_commons.compute.durable.read_table`).
    """
    path = _path(repo)
    deadline = time.monotonic() + READ_RETRY_S
    while True:
        try:
            return _parsed(path)
        except (ValueError, OSError):
            if time.monotonic() >= deadline:
                return read_table(path)
            time.sleep(0.05)


def _write(repo: str, table: dict[str, Any]) -> Path:
    """Write *repo*'s table WHOLE (temp, fsync, rename): a concurrent reader sees the old file or the new one."""
    return durable_text(_path(repo), json.dumps({**table, 'repo': repo}))


def folded(repo: str) -> frozenset[str]:
    """The run records (by attachment name) already folded into *repo*'s table: the cache's index."""
    return frozenset(learned(repo).get('folded', ()))


def learn_record(repo: str, name: str, record: Mapping[str, Any]) -> Path:
    """Fold one forge run record *name* into *repo*'s table: each per-test fact it carries replaces the older one.

    THE TABLE IS A CACHE OF THE FORGE (D4, 2026-10-16): every host folds the same attached records, so every
    host prices from the same numbers; *name* is remembered so a record is downloaded and folded once.
    """
    table = learned(repo)
    merged = {key: {**table.get(key, {}), **facts} for key, facts in Measured.of(dict(record)).record().items()}
    parts = dict(table.get(PART_FILES, {}))
    files = sorted({file_of(n) for n in (record.get('durations') or {})} | set(record.get('peaks_mb') or {}))
    if files and record.get('platform'):
        parts[_key(LOCAL, needs_of(str(record['platform'])))] = files
    folded_now = sorted({*table.get('folded', ()), name})
    return _write(repo, {**table, **merged, PART_FILES: parts, 'folded': folded_now})


def learn_round(repo: str, before: Mapping[str, Any], after: Mapping[str, Any]) -> Path:
    """Fold what ONE round changed -- its measurements *after* against the *before* it planned from -- into *repo*.

    A ROUND WRITES ITS DELTA, never its whole view: each run is seeded from the table at submit, and runs of
    several shas fold concurrently. Ada 2026-11-03: five ran at once and each fold wrote its WHOLE view, so a run
    seeded before another's OOM kill erased that kill's floor, and the next plan asked below the limit already
    died at. A fact the round set or changed is written; one it dropped (an id that finished drops its floor) is
    removed; every other fact stays as the table holds it.
    """
    table = learned(repo)
    old, new = Measured.of(dict(before)).record(), Measured.of(dict(after)).record()
    merged: dict[str, dict[str, float]] = {}
    for key, facts in new.items():
        kept = {name: value for name, value in table.get(key, {}).items() if name in facts or name not in old[key]}
        merged[key] = {**kept, **{name: value for name, value in facts.items() if old[key].get(name) != value}}
    return _write(repo, {**table, **merged})


def learn_peaks(repo: str, peaks_mb: Mapping[str, float], ended: str) -> Path:
    """Fold per-FILE peaks a box run measured into *repo*'s table; a newer peak replaces an older one.

    *ended* is how the run that measured them ended (:attr:`lab_commons.box.ProcessEnd.reason`'s vocabulary) and
    must be in :data:`PRICED_ENDINGS`: a worker that died mid-file (wall, crash -- while pytest exits 1) measured a
    LOWER bound, and folding it in as completed under-prices the next run (lab-commons #167). Such an ending is
    refused, never silently dropped: the caller decides not to learn it.
    """
    if ended not in PRICED_ENDINGS:
        msg = (
            f'learn_peaks refused ended={ended!r}: the peaks of a run that did not end by itself are a lower bound, '
            f'not a price. Learn only an ending in PRICED_ENDINGS {sorted(PRICED_ENDINGS)}; skip the call otherwise.'
        )
        raise ValueError(msg)
    table = learned(repo)
    return _write(repo, {**table, 'peaks_mb': {**table.get('peaks_mb', {}), **peaks_mb}})


def _priced(row: Mapping[str, Any] | None) -> Run | None:
    """The :class:`Run` a stored row prices, or ``None`` for a row whose ending is not in :data:`PRICED_ENDINGS`."""
    if row is None or row.get('ended') not in PRICED_ENDINGS:
        return None
    known = {field.name for field in fields(Run)}  # a row's summed ``files`` (tree and env as one) cannot be split
    return Run(**{name: value for name, value in row.items() if name in known})


def _row(run: Run, ended: str) -> dict[str, Any]:
    return {**asdict(run), 'ended': ended}


def record_run(
    repo: str, producer: str, needs: Iterable[str], run: Run, *, ended: str | None = None, killed: bool | None = None
) -> Path:
    """Keep what one job of *repo* measured under ``(producer, needs)``, if how it *ended* makes it a price.

    *ended* is :attr:`lab_commons.box.ProcessEnd.reason`'s vocabulary and must be said: a caller that does not
    know how its run ended has a run that did not exit by itself. :data:`EXITED` replaces the row;
    :data:`MEMORY_KILLED` grows the peak it died at by :data:`OOM_GROWTH`, never lowering a known one; any other
    ending writes nothing (:data:`PRICED_ENDINGS`). AN EXIT SUPERSEDES AN :data:`ASKED` FLOOR, even below it: the
    ask was a floor until a run measured the need. A kill below an ask keeps the ask (a kill only raises).

    *killed* is dev-lab's spelling until it passes *ended* (``forgeproduce.learn_box_run``,
    ``verifybox.learn_ended``): ``True`` reads as :data:`MEMORY_KILLED`, ``False`` as :data:`EXITED`.
    """
    if (ended is None) == (killed is None):
        msg = f'record_run says how {producer!r} ended exactly once: ended=, got ended={ended!r} killed={killed!r}'
        raise TypeError(msg)
    if ended is None:
        ended = MEMORY_KILLED if killed else EXITED
    path = _path(repo)
    if ended not in (EXITED, MEMORY_KILLED):
        return path
    table = learned(repo)
    runs = dict(table.get('runs', {}))
    key = _key(producer, needs)
    if ended == MEMORY_KILLED:
        known = _priced(runs.get(key))
        if known is not None and runs[key]['ended'] == ASKED and known.peak_mem_gb >= run.peak_mem_gb * OOM_GROWTH:
            return path
        floor = 0.0 if known is None or runs[key]['ended'] == ASKED else known.peak_mem_gb
        run = Run(max(floor, run.peak_mem_gb * OOM_GROWTH), run.cpu_s, run.wall_s, run.tree_files, run.env_files)
    runs[key] = _row(run, ended)
    return _write(repo, {**table, 'runs': runs})


def record_ask(
    repo: str, producer: str, needs: Iterable[str], ask_gb: float, *, safety: float, ceiling_gb: float | None
) -> Path:
    """Raise ``(producer, needs)``'s known ask so its next demand asks at least *ask_gb* a task, stored AS the ask.

    A job that proved its need past its ask (an OOM kill) KNOWS the ask the measured run peak understated; kept,
    this host stops admitting the part at the old size. Never lowers a known peak. CONTENTION is never an ask:
    waiting for room the account's own jobs hold proves no need. The ask is held to :data:`ASK_CEILING_SHARE` of
    the grant's memory *ceiling_gb* (``None``: no ceiling), since an ask at the ceiling fits only an idle account.

    THE ASK IS PRICED ONCE: the row stores *ask_gb* itself (:data:`ASKED`), never ``ask_gb / safety``. *safety*
    prices a known MEASURED peak as an ask (peak times *safety*) to compare against; a known ask compares as is.
    """
    if ceiling_gb is not None:
        ask_gb = min(ask_gb, ceiling_gb * ASK_CEILING_SHARE)
    table = learned(repo)
    runs = dict(table.get('runs', {}))
    key = _key(producer, needs)
    known = _priced(runs.get(key)) or CLUSTER_PRIOR
    asked = known.peak_mem_gb if runs.get(key, {}).get('ended') == ASKED else known.peak_mem_gb * safety
    runs[key] = _row(Run(max(asked, ask_gb), known.cpu_s, known.wall_s, known.tree_files, known.env_files), ASKED)
    return _write(repo, {**table, 'runs': runs})


def record_kills(
    repo: str,
    needs: Iterable[str],
    kills: Iterable[tuple[float, float, Collection[str]]],
    *,
    heavy: Collection[str],
    safety: float,
    ceiling_gb: float | None,
) -> float | None:
    """Raise the ``(slurm, needs)`` part's ask by its LIGHT OOM kills only; the ask recorded, or ``None``.

    *kills* is each OOM-killed task's ``(asked MB, read MB, files it ran)`` -- the read is ``sacct``'s ``MaxRSS``,
    ``0`` unread; a kill's need is :func:`killed_need_mb` of its read and ask. A HEAVY kill never sizes the part
    (Ada 2026-11-09: one sdm file's kill raised ``slurm|`` to 324-412 GB, asked by every task of ~7200 light
    files): a task that ran a *heavy* file (the run's :meth:`Measured.heavy`), or whose need is past
    :data:`HEAVY_SHARE` of *ceiling_gb* -- the next plan finds it heavy from its file's floor (dev-lab
    ``forgeoom``) and packs it alone at that floor. The rest raise the row (:func:`record_ask`).
    """
    bar_mb = math.inf if ceiling_gb is None else ceiling_gb * HEAVY_SHARE * _MB_PER_GB
    light = [
        need
        for asked_mb, read_mb, files in kills
        if not set(files) & set(heavy) and (need := killed_need_mb(read_mb, asked_mb)) <= bar_mb
    ]
    if not light:
        return None
    ask_gb = max(light) / _MB_PER_GB
    record_ask(repo, SLURM, needs, ask_gb, safety=safety, ceiling_gb=ceiling_gb)
    return ask_gb


def run_of(repo: str, producer: str, needs: Iterable[str]) -> Run | None:
    """The last run of ``(producer, needs)`` measured for *repo* with a priced ending, or ``None``."""
    return _priced(learned(repo).get('runs', {}).get(_key(producer, needs)))


def demand(repo: str, producer: str, needs: Iterable[str], *, prior: Run) -> Demand:
    """The :class:`~lab_commons.compute.model.Demand` of ``(producer, needs)``: measured, else *prior*."""
    named = frozenset(needs)
    return (run_of(repo, producer, named) or prior).demand(named)


def worker_gb(repo: str, files: Iterable[str], *, prior_gb: float, safety: float) -> float:
    """GB one worker running *files* needs, from *repo*'s per-file peaks (:meth:`Measured.worker_gb`)."""
    return Measured.of(learned(repo)).worker_gb(files, prior_gb=prior_gb, safety=safety)


#: What an unmeasured cluster run is taken to hold: one core (the run sizes its array to what is free), and
#: the files it leaves in the home -- CONSERVATIVE: Ada 2026-10-14 held ~0.3 M files of forge trees, ~0.16 M
#: of 48 envs and ~0.18 M of collect, so one run's tree, run and env are priced high until measured. Split as v1
#: measured 2026-11-29 (v1 #1 61252: 44,263 files a base, ~1.4 k of them its tree): the env holds nearly all.
CLUSTER_PRIOR: Final = Run(peak_mem_gb=0.0, cpu_s=1.0, wall_s=1.0, tree_files=2_000.0, env_files=48_000.0)

#: The producer a box part runs: the repository's declared ``produce`` in a tree at the sha.
LOCAL: Final = 'local'

#: The producer a cluster part runs: a Slurm array (:mod:`lab_commons.hpc.run`).
SLURM: Final = 'slurm'

#: How far a box part's declared memory sits above the peak it measured: the box kills the tree AT the declaration.
BOX_HEADROOM: Final = 1.5

#: The table key of each need-set's test FILES, as its latest forge record ran them (:func:`learn_record`).
PART_FILES: Final = 'part_files'

#: The workers an UNMEASURED box part runs at most: its declared cores, and the pytest ``-n`` it then runs.
PART_WIDTH: Final = 4

#: The wall a box part declares, in seconds: past it the box kills the tree (one day, as a hung run).
BOX_WALL_S: Final = 24 * 3600


class ClusterAsk(Protocol):
    """What a cluster part asks for its need-set; *env_ready*: the env of its key already stands on the account."""

    def __call__(self, needs: frozenset[str], /, *, env_ready: bool = False) -> Demand:
        """The part's demand."""
        ...


def cluster_demand(
    repo_url: str, *, cost: Cost | None = None, policy: Policy | None = None, ceiling_gb: float | None = None
) -> ClusterAsk:
    """``needs -> Demand`` a cluster part asks: what the last ``(slurm, need-set)`` run measured, else the prior.

    Its ``mem_gb`` is ONE TASK's ask -- :func:`task_gb` of the run's peak under *cost* and *policy* (the forge's
    defaults when omitted), the size the plan submits -- so an account whose headroom cannot hold one task of the
    part never claims it. Held to *ceiling_gb*, the most any grant gives (:func:`lab_commons.hpc.plan.grantable_gb`;
    ``None``: no ceiling) as the plan holds its asks, never below the peak itself: an ask above every grant's ceiling
    is never admitted (Ada 2026-11-09: a 216 GB peak x1.5 asked 324 GB of a 240 GB ceiling). An :data:`ASKED` row
    is already an ask: it demands its stored ask as is (held to *ceiling_gb*), never times the safety again.

    A part IS its need-set (:mod:`lab_commons.hpc.needsets`), so the need-set is the key. It also asks the
    ``files`` it leaves in the home (measured, else :data:`CLUSTER_PRIOR`'s), against the account's file headroom,
    and the one ``submits`` its run takes of the account's QOS. Its files are its tree's and run's, plus its env's
    only when *env_ready* is false: an env is built once per key and shared by every run of it (v1 #1 61252).
    """
    item, cut = cost or Cost(), policy or Policy()

    def ask(needs: frozenset[str], *, env_ready: bool = False) -> Demand:
        run = run_of(repo_url, SLURM, needs) or CLUSTER_PRIOR
        if learned(repo_url).get('runs', {}).get(_key(SLURM, needs), {}).get('ended') == ASKED:
            memory = run.peak_mem_gb if ceiling_gb is None else min(run.peak_mem_gb, ceiling_gb)
        else:
            memory = task_gb(run.peak_mem_gb, prior_gb=item.mem_gb, safety=cut.safety)
            if ceiling_gb is not None:
                memory = max(min(memory, ceiling_gb), run.peak_mem_gb)
        files = run.tree_files or CLUSTER_PRIOR.tree_files
        if not env_ready:
            files += run.env_files or CLUSTER_PRIOR.env_files
        return Demand({**run.demand(needs), 'mem_gb': memory, 'files': files, 'submits': 1})

    return ask


def part_files(repo_url: str, needs: Iterable[str]) -> tuple[str, ...]:
    """The test files the need-set's part ran in its latest forge record (:func:`learn_record`); ``()`` if none."""
    return tuple(learned(repo_url).get(PART_FILES, {}).get(_key(LOCAL, needs), ()))


def selection_gb(repo: str, files: Iterable[str], workers: int, *, whole_gb: float = 0.0) -> float:
    """THE ONE SELECTION ARITHMETIC: the memory a tree of *workers* pytest workers over *files* declares.

    Each worker at :func:`worker_gb` -- the worst file's learned peak times :data:`BOX_HEADROOM`, an unmeasured
    file at its siblings' median, never under :class:`~lab_commons.hpc.config.Cost`'s per-task floor (the
    runner a worker carries) -- and never under a measured *whole_gb* tree peak times the headroom. A verify
    selection (:func:`dev_lab.dev.verifybox.selection_mem_gb`) and an unmeasured box part
    (:func:`box_demand`) both read it, so a part of ONE cheap test asks one floor, not a repo-wide constant.
    """
    per = worker_gb(repo, files, prior_gb=Cost().mem_gb, safety=BOX_HEADROOM)
    return round(max(max(1, workers) * per, whole_gb * BOX_HEADROOM), 3)


def fit_width(cap: int, *, cpu: float, mem_gb: float, per_gb: float) -> int:
    """THE ONE WIDTH RULE: *cap* workers, narrowed to the FREE *cpu* and *mem_gb* at *per_gb* each, never under one.

    One worker that does not fit is still one: its claim waits for the room, never priced under a worker. A
    box part (:func:`box_demand`) and a verify selection (:func:`dev_lab.dev.verifybox.selection_workers`)
    both read it, and the pytest ``-n`` each runs IS this number (declared == used).
    """
    held = math.floor(mem_gb / per_gb) if per_gb > 0 else cap
    return max(1, min(cap, math.floor(cpu), held))


def box_demand(repo_url: str, needs: frozenset[str], *, cpu: float, mem_gb: float, ids: int | None = None) -> Demand:
    """What a box part DECLARES to the box -- admitted at it, and killed past it (:func:`lab_commons.box.run`).

    *cpu* and *mem_gb* are the box's FREE room now. One worker's price: measured, its last ``(local, need-set)``
    run's whole-tree peak times :data:`BOX_HEADROOM` over the cores it kept busy; unmeasured, its SELECTION's
    (:func:`selection_gb` of the files its need-set's latest forge record ran, :func:`part_files`). Its width is
    :func:`fit_width` of the cores it kept busy, else one per id it is handed (*ids*, as the commit's posted
    parts count them; ``None`` unknown) up to :data:`PART_WIDTH`. The cores ARE the workers its producer runs
    (:func:`dev_lab.dev.verifybox.claimed_width`) and the memory is that width at the worker's price, so a
    part on a memory-starved box runs narrower instead of never being admitted. One seat of each need.
    """
    run = run_of(repo_url, LOCAL, needs)
    if run is None:
        cap = PART_WIDTH if ids is None else max(1, min(PART_WIDTH, ids))
        per = selection_gb(repo_url, part_files(repo_url, needs), 1)
    else:
        cap = max(1, int(run.demand(needs)['cpu']))
        per = run.peak_mem_gb * BOX_HEADROOM / cap
    cores = fit_width(cap, cpu=cpu, mem_gb=mem_gb, per_gb=per)
    return Demand({**dict.fromkeys(needs, 1.0), 'cpu': cores, 'mem_gb': max(round(cores * per, 3), 1.0)})


def request_demand(repo_url: str, producer: str, needs: frozenset[str], *, cpu: float, mem_gb: float) -> Demand:
    """What a REQUEST declares to the box: its last run of ``(producer, needs)``, else the *cpu*/*mem_gb* its row sizes.

    Keyed by the producer's NAME, so a request never shares a test part's record of the same need-set; measured,
    the cores it kept busy and its peak times :data:`BOX_HEADROOM`. One seat of each need.
    """
    run = run_of(repo_url, producer, needs)
    if run is not None:
        cpu, mem_gb = max(1, int(run.demand(needs)['cpu'])), max(1.0, run.peak_mem_gb * BOX_HEADROOM)
    return Demand({**dict.fromkeys(needs, 1.0), 'cpu': cpu, 'mem_gb': mem_gb})


def forget(repo: str, row: str) -> tuple[dict[str, Any], Path]:
    """Remove the ``runs`` *row* (``<producer>|<needs>``) from *repo*'s table: the row removed, and the backup.

    The door for a row no run can supersede (Ada 2026-11-09: an asked ``slurm|`` of 324-412 GB, above what a busy
    account admits, so no exit ever replaced it). The old file is kept beside itself as ``<name>.bak-<utc>``.
    An unknown row is refused by name, and nothing is written.
    """
    table = learned(repo)
    runs = dict(table.get('runs', {}))
    if row not in runs:
        msg = f'{row!r} is no row of {repo}: its rows are {sorted(runs)}'
        raise KeyError(msg)
    path = _path(repo)
    backup = path.with_name(f'{path.name}.bak-{time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())}')
    durable_text(backup, path.read_text(encoding='utf-8'))
    removed = runs.pop(row)
    _write(repo, {**table, 'runs': runs})
    return removed, backup


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m lab_commons.compute.learned forget --repo <url> --row <key>``: the learned table's one verb."""
    parser = argparse.ArgumentParser(prog='python -m lab_commons.compute.learned')
    verbs = parser.add_subparsers(dest='verb', required=True)
    drop = verbs.add_parser('forget', help='remove one runs row, backing the table up beside itself')
    drop.add_argument('--repo', required=True, help='the repository remote URL the table is keyed by')
    drop.add_argument('--row', required=True, help='the runs key, <producer>|<needs> (e.g. "slurm|")')
    args = parser.parse_args(argv)
    try:
        removed, backup = forget(args.repo, args.row)
    except KeyError as why:
        raise SystemExit(why.args[0]) from why
    sys.stdout.write(f'removed {args.row} {json.dumps(removed)} (backup {backup})' + chr(10))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
