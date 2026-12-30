"""THE PER-TEST FACTS of the measured demand table (:mod:`lab_commons.compute.learned`): one item, priced.

PER TEST, EACH FACT KEYED BY WHAT IT DESCRIBES. ``durations`` -- seconds per node id, the sum of its
phases as pytest timed them; ``floors`` -- seconds an id that NEVER FINISHED is known to take at least,
because it was still running when its item was killed; ``overheads`` -- seconds per test FILE that are
not any test's (the interpreter, the imports, module fixtures: an item's wall time minus its tests',
shared among the item's files so the shares sum back to what was measured); ``peaks_mb`` -- the peak RSS
of a file's pytest process; ``id_peaks_mb`` -- MB an id that never finished is known to need at least, the
memory twin of ``floors``: one heavy id of a light parametrized file is priced by its own floor, never the
file's (run 4fb97faa904f: sdm cases needing 2.1-6.4 GB in a file whose peak read 1351 MB); ``part_peaks_mb`` -- the
peak RSS the id itself reached, where its node could say (:mod:`lab_commons.hpc.pytest_item`), else that of the
process it ran in, when that process held ids of its one file only: a file cut into several items is priced part by
part. Measured 2026-12-30 (Ada): with the process's peak alone, one solve of 12.6 GB taught 12.6 GB to every small case
that had shared its process, and tasks that asked 25.7 GB held 1 to 13 GB.
Measured 2026-12-25 (Ada): one file of 5654 ids peaked at 15.3 GB in one of its parts, so all
of its 14 shards asked 23.5 GB, 330 GB of an account's 360, while the next file needed 4.4 GB; ``crowds`` -- the
most files a file may share a process with since a process of several was killed with it.
A newer measurement replaces an older one; nothing is averaged, because the code under test changed between
the two. A finished id drops its floors: its duration and peak are now known.

A RED TEACHES NO SHORTER TEST. A test that failed ended where it failed, so its seconds are a lower bound of what it
takes: they raise its duration and never lower it, and leave a floor above them standing. Measured 2026-12-29 (Ada): a
round in which every case refused at its first step taught 47 s to a test that takes 857 s, and the next round's wall,
ten times that, killed it at 473 s. ITS MEMORY LIKEWISE: the same round taught that test the 1 GB of a refusal in place
of the 5 GB and more its solve takes, and the next one climbed back through out-of-memory kills at 1, 2.3 and 5.2 GB,
one round each. A red raises the peak of its part and never lowers it, and drops a kill's floor only when it ran in
memory that kill had not granted.

A KILLED WALL IS NO OVERHEAD. Measured 2026-10-30 (run 4fb97faa904f): an item OOM-killed 498 s into one id booked
the 498 s as its file's overhead, which :meth:`Measured.killed` then subtracted as explained, so the id learned a
38.3 s floor; its retry was sized at minutes and 7 of the round's 8 failures were TIMEOUTs. Only an item that
closed by itself measures overhead; a killed one floors its cut id at the time it ran, grown as for a TIMEOUT.

An item's estimate is its files' overheads plus its ids' durations, each id at least its floor; an id
not yet timed in a file that has others is priced at that file's mean. A file with NOTHING measured is
priced at ``Cost.seconds`` and named, so a plan says how much of it is a guess.

AN ID THAT DIES IS PRICED FROM ITS DEATH, NOT FROM ITS SURVIVORS. Measured 2026-10-10 (a downstream
run): a file whose expensive ids kept being killed was priced at the mean of the cheap ids that finished,
so every retry was sized shorter than the wall the last one died at, and 325 ids were lost after three
rounds.

A PEAK READ AT A KILL IS THE LIMIT, NOT THE NEED, AND IT IS NO FILE'S PEAK. Measured 2026-10-13 (Ada):
children OOM-killed at 1 GB read ~1120 MB. A signaled LONE id's need is more than that read: it is FLOORED at
:func:`killed_need_mb` on the id (``id_peaks_mb``) alone, never lowering a floor already known -- the read
(or the limit, if larger) times :data:`MEASURED_GROWTH`, or the limit times :data:`OOM_GROWTH` when nothing was read.
ISOLATE BEFORE GROWING: a kill several ids shared is no id's measurement -- which held the memory is unknown --
so it floors nothing and its retry is bisected at the same ask (:mod:`lab_commons.hpc.run`) until one id says.
THE NEXT PLAN STARTS WHERE THAT RETRY WAS: the files of a killed process are packed at most half as many together
(``crowds``). Measured 2026-12-26 (Ada): the halves finished at the same 1 GB, but nothing kept that, so two heads in
a row packed the same light files as before and lost over 1,000 ids each to the same kills.
Measured 2026-10-30 (run 4fb97faa904f): an ungrown read was asked again at the read times the safety, ~1.5x a
run, and killed again run after run.
The growth is applied ONCE: the kill's taught floor is the growth, so the round's own growth
(:func:`lab_commons.hpc.gather.grown_after`) skips what a kill taught. Measured 2026-10-16 (Ada): a read grown
twice re-asked a 20 GB kill at 120 GB, and taught 240 GB to each of 56 files of ONE multi-file item.
A KILL IS FLOORED AT ITS LIMIT TOO. The read is the pytest child's; memory a grandchild holds is charged to
the cgroup but read by nobody. Measured 2026-11-05 (Ada, motronics PR #5570): seven 24S spiral ids read
~435 MB at each OUT_OF_MEMORY kill, so each retry was floored at ~870 MB -- what it was killed at -- never
reached the grant ceiling, and the run re-queued them for 6 h. The floor grows from the larger of the read and
the peak the killing limit allowed (the limit over the safety), so the retry asks the limit times OOM_GROWTH.
The declared ``cost.mem_gb`` is a floor too: the peak is the pytest child's, and the
task's cgroup also holds the item runner (Ada 2026-10-12: a 150 MB peak priced 225M and 429M, OOM both).
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from lab_commons.hpc.config import Cost, Policy

__all__ = [
    'ACCUMULATED_CLASSES',
    'HEAVY_SHARE',
    'MEASURED_GROWTH',
    'OOM_GROWTH',
    'TIMEOUT_GROWTH',
    'Measured',
    'file_of',
    'killed_need_mb',
    'memory_band',
    'task_gb',
]

#: MB per GB, as the plan's memory is written.
_MB_PER_GB = 1024

#: How much more memory an OOM-KILLED item's need is than the limit it died at: a killed peak's floor, and the
#: next round's ask of the id the kill cut.
OOM_GROWTH: Final = 2

#: How much more memory a killed lone id needs than the peak its kill MEASURED (never under the limit it died at):
#: the need was read, so it grows by less than :data:`OOM_GROWTH`, the blind step. Bounded: above 1, since an ask
#: at the kill dies again, and below :data:`OOM_GROWTH`.
MEASURED_GROWTH: Final = 1.5

#: HEAVY ISOLATION: the share of the grantable ceiling past which one file's item ask is HEAVY -- packed alone,
#: never into the shared pack, and left out of the run's peak that prices the part's demand (Ada 2026-11-08: one
#: heavy file sized every base of its part, which then waited for room only it needed).
HEAVY_SHARE: Final = 0.25

#: How much more wall a TIMED-OUT item's next plan asks than the wall it died at, held to the partition max.
TIMEOUT_GROWTH: Final = 2

#: How many memory classes accumulation may lift a packed item above its files' own class: one, so packing never
#: more than doubles a class's ask, against the start-up a one-file item pays (measured 2026-10-10: 9.5 h of it).
ACCUMULATED_CLASSES: Final = 1


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def file_of(node: str) -> str:
    """The test file of node id *node*."""
    return node.split('::', maxsplit=1)[0]


@dataclass
class Measured:
    """The seven measurements; :meth:`of` reads them from a record, :meth:`record` writes them back."""

    durations: dict[str, float] = field(default_factory=dict)
    floors: dict[str, float] = field(default_factory=dict)
    overheads: dict[str, float] = field(default_factory=dict)
    peaks_mb: dict[str, float] = field(default_factory=dict)
    id_peaks_mb: dict[str, float] = field(default_factory=dict)
    part_peaks_mb: dict[str, float] = field(default_factory=dict)
    crowds: dict[str, float] = field(default_factory=dict)
    #: The files this instance -- ONE round's fold -- already learned a peak for: within a round a file's peak is
    #: the worst of its items, so a finished sibling never lowers what a killed one read (Ada 2026-10-24).
    _round: set[str] = field(default_factory=set, repr=False, compare=False)
    #: The lone killed ids this round's kills taught a grown peak floor.
    taught: set[str] = field(default_factory=set, repr=False, compare=False)

    @classmethod
    def of(cls, record: dict[str, Any]) -> Measured:
        """The measurements a previous run record carries; an older record without them gives none.

        A file's peak equal to the kill floor of one of its ids is that floor, written by an older kit: no process of
        the file measured it, so it is dropped (:meth:`_killed_peak`).
        """
        floors = {(file_of(node), mb) for node, mb in record.get('id_peaks_mb', {}).items()}
        return cls(
            durations=dict(record.get('durations', {})),
            floors=dict(record.get('floors', {})),
            overheads=dict(record.get('overheads', {})),
            peaks_mb={name: mb for name, mb in record.get('peaks_mb', {}).items() if (name, mb) not in floors},
            id_peaks_mb=dict(record.get('id_peaks_mb', {})),
            part_peaks_mb=dict(record.get('part_peaks_mb', {})),
            crowds=dict(record.get('crowds', {})),
        )

    def record(self) -> dict[str, dict[str, float]]:
        """The record's keys for these measurements."""
        return {
            'durations': self.durations,
            'floors': self.floors,
            'overheads': self.overheads,
            'peaks_mb': self.peaks_mb,
            'id_peaks_mb': self.id_peaks_mb,
            'part_peaks_mb': self.part_peaks_mb,
            'crowds': self.crowds,
        }

    def floored(self, priced: Mapping[str, Mapping[str, float]]) -> Measured:
        """A copy raised to a repo's DECLARED floors (``[tool.lab_commons.hpc] priced``); a higher learned value wins.

        A declared value is a RAW MEASUREMENT, read like a learned one: the plan's one safety factor applies to
        it once, so a declaration never carries a margin of its own (user ruling 2026-10-31).

        A node id's ``mem_gb`` floors its :attr:`id_peaks_mb` and its ``wall_s`` its :attr:`floors`; a file's
        ``mem_gb`` floors its :attr:`peaks_mb` and its ``wall_s`` its :attr:`overheads` -- the file costs at
        least that beside its tests. Only a PLAN reads the copy: the learned facts, and the record a run writes
        back, never carry a declaration (run 4fb97faa904f: heavy ids OOM-killed in round 0 on every host until
        each had learned them).
        """
        floored = Measured.of(self.record())
        for key, price in priced.items():
            mem_mb, wall_s = price.get('mem_gb', 0.0) * _MB_PER_GB, price.get('wall_s', 0.0)
            peaks, walls = (
                (floored.id_peaks_mb, floored.floors) if '::' in key else (floored.peaks_mb, floored.overheads)
            )
            if mem_mb:
                peaks[key] = max(peaks.get(key, 0.0), mem_mb)
            if wall_s:
                walls[key] = max(walls.get(key, 0.0), wall_s)
        for node, mb in floored.part_peaks_mb.items():  # a declared file floors each of its parts
            declared = priced.get(file_of(node), {}).get('mem_gb', 0.0) * _MB_PER_GB
            floored.part_peaks_mb[node] = max(mb, declared)
        return floored

    def learn(self, ids: Sequence[str], folded: dict[str, Any], *, allowed_mb: float | None = None) -> None:
        """Take one item's folded stream (:func:`lab_commons.hpc.pytest_item.read_stream`).

        An item may span several files and pays ONE wall; its overhead is SHARED equally among its files,
        so :meth:`estimate`, which sums the shares, gives the same item back what it measured. Its peak is
        recorded for every file, an upper bound for the file alone; a SIGNALED item's peak grown by
        :data:`OOM_GROWTH` is a floor of its id when it holds ONE id, and of nothing when it holds
        several: its retry splits it (the module docstring). *allowed_mb* is the peak a SIGNALED item's limit
        allowed (the limit over the safety) when Slurm said OUT_OF_MEMORY: its need exceeds it, so the floor grows
        from the larger of the read and that peak.
        """
        done = folded['done']
        read = float((done or {}).get('peak_mb') or 0.0)
        red = {node for node, line in folded.get('cells', {}).items() if line.get('status', 'ok') != 'ok'}
        own: dict[str, float] = folded.get('peaks', {})
        self._own_parts(own, red)
        for node, took in folded['seconds'].items():
            self._ended(node, took, own.get(node, read), passed=node not in red)
        if done is None or not ids:
            return
        tests = sum(folded['seconds'].values())
        files = list(dict.fromkeys(file_of(n) for n in ids))
        peak = done.get('peak_mb')
        signaled = int(done.get('done', 0)) < 0
        if not signaled:  # a killed wall holds the cut id's run, not the files' overhead (the module docstring)
            overhead = round(max(0.0, float(done['wall']) - tests) / len(files), 3)
            for name in files:
                self.overheads[name] = overhead
        if signaled:
            need = killed_need_mb(float(peak or 0.0), float(allowed_mb or 0.0))
            if need > 0.0 and len(ids) == 1:  # a kill several ids shared is split, never learned
                self._killed_peak(ids[0], need)
            return
        if peak is None:
            return
        for name in files:
            floor = self.peaks_mb.get(name, 0.0) if name in self._round else 0.0
            self.peaks_mb[name] = max(floor, float(peak))
            self._round.add(name)
        # a process of several files measures no part: it only replaces what an older one said
        parts = ids if len(files) == 1 else [node for node in ids if node in self.part_peaks_mb]
        self._own_parts({node: float(peak) for node in parts if node not in own}, red)

    def _own_parts(self, reached: Mapping[str, float], red: Collection[str]) -> None:
        """What each id *reached* in MB: what it needs when it passed, else (*red*) at least that."""
        for node, mb in reached.items():
            self.part_peaks_mb[node] = max(mb, self.part_peaks_mb.get(node, 0.0) if node in red else 0.0)

    def _ended(self, node: str, took: float, peak: float, *, passed: bool) -> None:
        """*node* ended after *took* seconds, at *peak* MB: what it takes when it *passed*, else at least that.

        A failure clears a kill's floor only past the kill: it ran as long, or in as much memory, as that one had.
        """
        self.durations[node] = took if passed else max(took, self.durations.get(node, 0.0))
        if passed or self.floors.get(node, 0.0) <= took:
            self.floors.pop(node, None)
        if passed or self.id_peaks_mb.get(node, 0.0) <= peak * OOM_GROWTH:
            self.id_peaks_mb.pop(node, None)

    def _killed_peak(self, node: str, need: float) -> None:
        """Floor a LONE killed id's *need* (MB) on itself alone; never lower a floor.

        AN OOM IS A LOWER BOUND, and the id carries it until that id itself finishes (:meth:`learn`). It is no peak of
        the file: measured 2026-12-25 (Ada), one id killed run after run had taught its file 236 GB, so each of the
        file's 4417 ids asked 346 GB of a 360 GB account, and its part could not start beside any other job.
        """
        self.id_peaks_mb[node] = max(self.id_peaks_mb.get(node, 0.0), need)
        self.taught.add(node)

    def killed(
        self,
        ids: Sequence[str],
        folded: dict[str, Any],
        spent: float,
        *,
        timed_out: bool = False,
        top: float | None = None,
    ) -> None:
        """An item killed after *spent* seconds: its first unfinished id ran for what the rest does not explain.

        Pytest runs an item's ids in the order given, so the first id without a cell is the one the
        kill interrupted. It took at least *spent* minus the finished ids' durations and the files' known
        overheads; that is its FLOOR -- times :data:`TIMEOUT_GROWTH` when the wall cut it (*timed_out*) or a signal
        closed it (its ``done`` line below 0, the cgroup's OOM killer): it would not have finished within it --
        held to *top*, the longest wall any partition grants (seconds): past it is a guess no
        partition can host. After an OOM the ids after it never started and keep their estimate; after a
        TIMEOUT the item as a whole is re-priced at no less than *spent* times :data:`TIMEOUT_GROWTH`, held to
        *top* (:meth:`_outgrow`) -- dev-lab #493: only the cut id grew, and a 57 min kill was re-asked short and
        killed again at 110 min. A kill of several files that no wall made halves their crowd (:attr:`crowds`).
        """
        rest = [n for n in ids if n not in folded['cells']]
        if not rest or spent <= 0:
            return
        files = dict.fromkeys(file_of(n) for n in ids)
        if len(files) > 1 and not timed_out:
            for name in files:
                self.crowds[name] = min(self.crowds.get(name, math.inf), len(files) // 2)
        explained = sum(folded['seconds'].values()) + sum(self.overheads.get(f, 0.0) for f in files)
        signaled = folded['done'] is not None and int(folded['done'].get('done', 0)) < 0
        floor = round((spent - explained) * (TIMEOUT_GROWTH if timed_out or signaled else 1), 3)
        floor = floor if top is None else min(floor, top)
        if floor > 0:
            self.floors[rest[0]] = max(self.floors.get(rest[0], 0.0), floor)
        if timed_out:
            self._outgrow(rest, spent * TIMEOUT_GROWTH if top is None else min(spent * TIMEOUT_GROWTH, top))

    def _outgrow(self, rest: Sequence[str], target: float) -> None:
        """Raise the floors of *rest* -- a timed-out item's unfinished ids -- until they price at least *target*.

        The ids after the cut never started, so their own estimates say nothing about the wall the item died
        at; the shortfall is spread evenly over them as FLOORS, the fact the record carries and every host's
        table folds (``learned.learn_record``), so the next plan of these ids asks no less than the wall grown.
        """
        by = self._byfile_of()
        prices = {n: max(self.durations.get(n, _mean(by.get(file_of(n), []))), self.floors.get(n, 0.0)) for n in rest}
        short = target - sum(prices.values())
        if short > 0:
            for node, price in prices.items():
                self.floors[node] = round(price + short / len(rest), 3)

    def _byfile_of(self) -> dict[str, list[float]]:
        by: dict[str, list[float]] = {}
        for node, seconds in self.durations.items():
            by.setdefault(file_of(node), []).append(seconds)
        return by

    def _seconds(self, ids: Sequence[str], cost: Cost, by: dict[str, list[float]]) -> tuple[float, list[str]]:
        """One item: its files' overheads plus its tests, each at least its floor; unmeasured is ``cost.seconds``."""
        files: dict[str, list[str]] = {}
        for node in ids:
            files.setdefault(file_of(node), []).append(node)
        tests, overhead, unmeasured = 0.0, 0.0, []
        for name, nodes in files.items():
            mates = by.get(name, [])
            floors = sum(self.floors.get(n, 0.0) for n in nodes)
            if not mates and name not in self.overheads:
                tests += max(cost.seconds, floors)
                unmeasured.append(name)
                continue
            mean = sum(mates) / len(mates) if mates else 0.0
            tests += sum(max(self.durations.get(n, mean), self.floors.get(n, 0.0)) for n in nodes)
            overhead += self.overheads.get(name, 0.0)
        return overhead + tests, unmeasured

    def estimate(self, items: Sequence[Sequence[str]], cost: Cost) -> tuple[list[float], list[str]]:
        """Seconds per item, and the files priced at ``cost.seconds`` because nothing of them was measured."""
        by = self._byfile_of()
        seconds, unmeasured = [], []
        for ids in items:
            spent, guessed = self._seconds(ids, cost, by)
            seconds.append(spent)
            unmeasured += guessed
        return seconds, sorted(set(unmeasured))

    def pack(
        self,
        files: Sequence[Sequence[str]],
        cost: Cost,
        budget: float,
        band: Callable[[Sequence[str]], int] | None = None,
        *,
        alone: Collection[str] = frozenset(),
    ) -> list[list[str]]:
        """Files, joined into items of up to *budget* estimated seconds -- one process each.

        Files within *budget* are joined and never split. Measured 2026-10-10: 4316 one-file items paid 9.5 h of
        start-up for 6.0 h of tests. A MEASURED file over it is several items of its own, consecutive runs of its
        ids (:meth:`_runs`), as a retry already splits one. Measured 2026-12-24 (Ada): one file of 4417 ids and 6.1 h
        ran as one process on one core for hours while every other item of its part had ended.

        With *band* (a file's memory class, :func:`memory_band`), files are grouped by it -- collection order
        kept within a band -- and only files of ONE band share an item, so one heavy file never sizes the light
        files beside it. Measured 2026-10-19 (Ada): every task of a part asked 12-47 GB on one core because the
        array's memory was its heaviest file's. And since an item's memory ACCUMULATES (:meth:`item_gb`), a file
        joins only while the item's own class stays within :data:`ACCUMULATED_CLASSES` of its files' -- dev-lab #493:
        121 files of one 0.5-0.8 GB class shared one process that was killed at 1-2 GB. A file in *alone*
        (:meth:`heavy`) is an item by itself, never joined and never joined to. No item holds more files than the
        smallest crowd one of them was left at (:attr:`crowds`).
        """
        by = self._byfile_of()
        ordered = sorted(files, key=band) if band is not None else list(files)
        items: list[list[str]] = []
        last = None
        for ids in ordered:
            runs = self._runs(ids, cost, budget, by)
            if len(runs) > 1 or any(file_of(n) in alone for n in ids):
                items += runs
                last = object()  # nothing joins a heavy file's item, nor a split one's
                continue
            key = band(ids) if band is not None else None
            joined = [*items[-1], *ids] if items else []
            fits = band is None or key is None or band(joined) <= key + ACCUMULATED_CLASSES
            fits = fits and self._uncrowded(joined)
            if items and key == last and fits and self._seconds(joined, cost, by)[0] <= budget:
                items[-1] = [*items[-1], *ids]
            else:
                items.append(list(ids))
            last = key
        return items

    def _uncrowded(self, ids: Sequence[str]) -> bool:
        """Whether the files of *ids* are no more than each of them may share a process with (:attr:`crowds`)."""
        files = {file_of(node) for node in ids}
        return all(len(files) <= self.crowds.get(name, math.inf) for name in files)

    def _runs(self, ids: Sequence[str], cost: Cost, budget: float, by: dict[str, list[float]]) -> list[list[str]]:
        """The *ids* of one file as runs of up to *budget* seconds each, the file's overhead included.

        Every run pays that overhead again, so a run's tests may always take as long as it: start-up is never more
        than half of a split file. A file nothing was measured of stays whole -- its price is a guess, not a length.

        An id a kill floored (:attr:`id_peaks_mb`) is a run of its own, so its need prices no other id. A run holds ids
        of one memory class (:meth:`_classes`), in collection order, so a heavy test's ask is no light one's.
        """
        if len(ids) > 1 and (alone := [node for node in ids if node in self.id_peaks_mb]):
            rest = [node for node in ids if node not in self.id_peaks_mb]
            return [*(self._runs(rest, cost, budget, by) if rest else []), *([node] for node in alone)]
        spent, unmeasured = self._seconds(ids, cost, by)
        if unmeasured or spent <= budget:
            return [list(ids)]
        overhead = sum(self.overheads.get(name, 0.0) for name in {file_of(n) for n in ids})
        room = max(budget - overhead, overhead)
        mean = _mean([seconds for name in {file_of(n) for n in ids} for seconds in by.get(name, [])])
        price = {node: max(self.durations.get(node, mean), self.floors.get(node, 0.0)) for node in ids}
        runs: list[list[str]] = []
        for group in self._classes(ids, price, overhead):
            runs.append([])
            filled = 0.0
            for node in group:
                if runs[-1] and filled + price[node] > room:
                    runs.append([])
                    filled = 0.0
                runs[-1].append(node)
                filled += price[node]
        return runs

    def _classes(self, ids: Sequence[str], price: Mapping[str, float], overhead: float) -> list[list[str]]:
        """*ids* by memory class (:func:`memory_band`), lightest first, each class in the order given.

        An unmeasured id is of its file's class, which is what it asks. A class whose tests take less than
        *overhead* joins the next heavier one: a process of its own would cost more than it saves.
        """
        found: dict[int, list[str]] = {}
        for node in ids:
            mb = self.part_peaks_mb.get(node, self.peaks_mb.get(file_of(node), 0.0))
            found.setdefault(memory_band(mb / _MB_PER_GB), []).append(node)
        groups: list[list[str]] = []
        light: set[str] = set()
        for key in sorted(found):
            light.update(found[key])
            if sum(price[node] for node in light) >= overhead or key == max(found):
                groups.append([node for node in ids if node in light])
                light = set()
        return groups

    def heavy(
        self, files: Iterable[Sequence[str]], cost: Cost, policy: Policy, *, ceiling_gb: float | None
    ) -> set[str]:
        """The files of *files* (each its ids) whose own item asks more than :data:`HEAVY_SHARE` of *ceiling_gb*.

        ``None`` (no ceiling known) names none: the share is of a grant, and there is none to share.
        """
        if ceiling_gb is None:
            return set()
        bar = ceiling_gb * HEAVY_SHARE
        return {file_of(ids[0]) for ids in files if ids and self.item_gb(ids, cost, policy) > bar}

    def item_gb(
        self, ids: Iterable[str], cost: Cost, policy: Policy, grown: Mapping[str, float] | None = None
    ) -> float:
        """ONE ITEM's memory: ONE pytest process over all its files, so the files ACCUMULATE.

        THE MODEL: each file's peak (learned, else :meth:`prior_mb`, raised to its ids' peak floors; times *grown*,
        the run's OOM growth of the id a kill cut, applied to that id's peak already held to the ``cost.mem_gb``
        floor, so a lone id asks ``max(peak x safety, floor) x growth``) is a process of the shared base --
        interpreter, pytest, common imports -- plus what the file adds.
        The base is the item's lightest peak; the item holds the worst peak plus every other
        distinct peak's growth over the base, times the safety, never under ``cost.mem_gb``. Equal peaks count
        ONCE: a finished multi-file item teaches its one read to every file (:meth:`learn`), one measurement.
        Upper-bounded, not averaged -- modules imported by two files are paid once and counted twice -- because
        dev-lab #493 (one account, 7 days) measured the worst-file ask too SMALL: ~10 tasks a run killed at 1-2 GB
        running 8-121 files with learned peaks of 0.5-0.8 GB. :meth:`pack` bounds the sum it makes.
        """
        floor_mb = cost.mem_gb * _MB_PER_GB / policy.safety
        files = self._file_peaks_mb(ids, floor_mb=floor_mb, grown=grown or {})
        peaks = sorted(set(files.values()), reverse=True)
        held = peaks[0] + sum(p - peaks[-1] for p in peaks[1:]) if peaks else 0.0
        return task_gb(held / _MB_PER_GB, prior_gb=cost.mem_gb, safety=policy.safety)

    def _file_peaks_mb(
        self, ids: Iterable[str], *, floor_mb: float = 0.0, grown: Mapping[str, float] | None = None
    ) -> dict[str, float]:
        """Each file of *ids* at its worst id.

        An id needs the peak of the part of its file it ran in (:attr:`part_peaks_mb`), else its file's peak (learned,
        else :meth:`prior_mb`), or its own peak floor, never under *floor_mb*, times its *grown*.
        """
        growth = grown or {}
        prior: dict[str, float] = {}
        peaks: dict[str, float] = {}
        for node in ids:
            name = file_of(node)
            if name not in prior:
                prior[name] = self.peaks_mb[name] if name in self.peaks_mb else (self.prior_mb(name) or 0.0)
            need = max(
                self.part_peaks_mb.get(node, prior[name]), self.id_peaks_mb.get(node, 0.0), floor_mb
            ) * growth.get(node, 1.0)
            peaks[name] = max(peaks.get(name, 0.0), need)
        return peaks

    def prior_mb(self, name: str) -> float | None:
        """The PRIOR peak of an unmeasured file *name* (D5): its measured siblings' median, else the table's.

        Siblings are the measured files of its own directory; a directory with none falls back to the median
        of the whole table (the need-set the table describes). Never the table's maximum: one heavy file must
        not price every new file as heavy. ``None`` when nothing is measured at all.
        """
        folder = name.rpartition('/')[0]
        siblings = [mb for f, mb in self.peaks_mb.items() if f.rpartition('/')[0] == folder]
        pool = siblings or list(self.peaks_mb.values())
        return statistics.median(pool) if pool else None

    def peak_gb(self, nodes: Iterable[str], *, without: Collection[str] = frozenset()) -> float:
        """The worst MEASURED peak of these nodes' files but those *without* (heavy, alone), in GB.

        An unmeasured file adds nothing.
        """
        named = {file_of(n) for n in nodes} - set(without)
        return max((self.peaks_mb.get(f, 0.0) for f in named), default=0.0) / _MB_PER_GB

    def past_gb(self, bar_gb: float | None) -> frozenset[str]:
        """The files whose MEASURED peak is past *bar_gb* -- heavy by what they did; none without a bar."""
        if bar_gb is None:
            return frozenset()
        return frozenset(f for f, mb in self.peaks_mb.items() if mb / _MB_PER_GB > bar_gb)

    def worker_gb(self, nodes: Iterable[str], *, prior_gb: float, safety: float) -> float:
        """The worst peak of these nodes' files times *safety*, never under *prior_gb*.

        ONE RULE FOR A SLURM TASK AND A BOX WORKER: each is one pytest process over some files. A measured
        file is its peak; an unmeasured one its :meth:`prior_mb` (siblings' median), raised to its ids' peak
        floors; with nothing measured at all, *prior_gb* alone stands.
        """
        peaks = self._file_peaks_mb(nodes).values()
        return task_gb(max(peaks, default=0.0) / _MB_PER_GB, prior_gb=prior_gb, safety=safety)


def killed_need_mb(read_mb: float, limit_mb: float) -> float:
    """THE ONE GROWTH RULE of an OOM kill: what a killed lone task needs, from its *read_mb* peak and *limit_mb* ask.

    GROW FROM MEASUREMENT: a kill that read its peak (``> 0``; the item's own read, or ``sacct``'s ``MaxRSS``)
    needs that, never under the limit it died at, times :data:`MEASURED_GROWTH`. Only a kill with no read --
    its need unknown past the limit -- grows the limit by :data:`OOM_GROWTH`. ``0`` when neither is known.
    The ceiling is the caller's: the plan holds an ask to the grantable most, ``learned.record_ask`` to
    ``ASK_CEILING_SHARE`` of it.
    """
    if read_mb > 0.0:
        return max(read_mb, limit_mb) * MEASURED_GROWTH
    return limit_mb * OOM_GROWTH


def memory_band(gb: float) -> int:
    """The memory class of an ask of *gb*: its power of two (1, 2, 4 ... GB), what :meth:`Measured.pack` groups by."""
    return math.ceil(math.log2(gb)) if gb > 1 else 0


def task_gb(peak_gb: float, *, prior_gb: float, safety: float) -> float:
    """What ONE Slurm task asks for a worker that peaked at *peak_gb*: the peak times *safety*, never under *prior_gb*.

    The one formula the plan's ``--mem`` and the claim's ``mem_gb`` demand both read, so a host never admits a
    part at one size and submits it at another (Ada 2026-10-16: admitted at a 13 GB run peak, submitted at
    352 GB a task against a 360 GB account ceiling with 232 GB of it held -- pending for an hour).
    """
    return max(peak_gb * safety, prior_gb)
