"""A run's RESULTS: streams folded into test cells, and the record ``run-<sha>-<part>-<req>.json.gz``.

A run's ``cells`` map each id it COVERED to its plain test cell (:class:`lab_commons.hpc.testcells.TestCell`);
an id it hands to another part is in ``handed`` and nowhere else. A run's state (``state.json``) is read in
its CURRENT shape only (:func:`current_state`): one in a retired shape, or lacking a key every writer now
writes, is refused by name (:class:`RetiredState`) with its one-shot migration, :func:`migrated_state`
(FORMATS-MIGRATE-ONCE). A run RECORD is regenerable: one in the retired shape is refused by name
(:func:`read_record`) and the forge re-produces its sha.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import math
import re
import zlib
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import asdict
from pathlib import Path, PurePosixPath
from typing import Any, Final

from lab_commons.compute.durable import durable_write
from lab_commons.compute.learned import Run
from lab_commons.compute.measured import TIMEOUT_GROWTH, Measured
from lab_commons.hpc.builds import ItemWall
from lab_commons.hpc.cluster import Runner, Unreachable
from lab_commons.hpc.grants import Machine
from lab_commons.hpc.layout import ENVS, RUNS, run_tree
from lab_commons.hpc.pytest_item import MANY_FILE_HEADER, badness, read_stream, split_streams, tagged
from lab_commons.hpc.testcells import TestCell, counts, upgraded
from lab_commons.outcomes import Cell, Reason, Status

__all__ = [
    'STATE_KEYS',
    'RecordRefused',
    'RetiredRecord',
    'RetiredState',
    'cells_of',
    'current_state',
    'files_made',
    'fold',
    'held_cells',
    'job_measured',
    'kept_text',
    'migrated_state',
    'read_record',
    'read_streams',
    'record_name',
    'record_of',
    'round_losses',
    'run_shas',
    'split_streams',
    'stream_sources',
    'summary',
    'write_record',
]

#: State keys the record carries as they are.
_STATE_KEYS: Final = (
    'sha',
    'repo',
    'scope',
    'platform',
    'system',
    'env',
    'resolved',
    'cluster',
    'python',
    'prep',
    'rounds',
    'cells',
    'handed',
    'awaiting',
    'carried',
)

#: The key the retired record and state shapes held their per-id words under.
_RETIRED_KEY: Final = 'outcomes'


class RetiredRecord(ValueError):
    """A run record in the retired word shape: regenerable, so refused -- the forge re-produces its sha."""


class RetiredState(ValueError):
    """A run state in a retired shape, or lacking a key every writer writes: migrate it once, never read it."""


#: Keys every run state's writer (:func:`lab_commons.hpc.run.submit_run`) writes; a state lacking one is retired.
STATE_KEYS: Final = frozenset({'cells', 'rounds', 'measured', 'priced', 'item_wall', 'grown', 'held'})


class RecordRefused(ValueError):
    """A record breaks its declared read budgets, its digest, or the strict UTF-8 JSON protocol."""


_SHA256: Final = re.compile('[0-9a-f]{64}')


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            msg = 'record has duplicate JSON object keys'
            raise RecordRefused(msg)
        result[key] = value
    return result


def _finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        msg = 'record contains a nonfinite number'
        raise RecordRefused(msg)
    return value


def _reject_constant(token: str) -> None:
    msg = f'record contains a nonstandard JSON number: {token}'
    raise RecordRefused(msg)


def _read_limits(compressed: int | None, decompressed: int | None, digest: str | None) -> None:
    if (compressed is None) != (decompressed is None) or any(
        value is not None and (type(value) is not int or value < 1) for value in (compressed, decompressed)
    ):
        msg = 'record read budgets must be declared together as positive integers'
        raise RecordRefused(msg)
    if digest is not None and (type(digest) is not str or _SHA256.fullmatch(digest) is None):
        msg = 'record expected SHA256 must be a lowercase 64-digit digest'
        raise RecordRefused(msg)


def _plain(line: dict[str, Any]) -> dict[str, Any]:
    """A stream's plain test cell, a retired ``{"outcome", "why"}`` line upgraded (a round in flight)."""
    one = TestCell.from_plain(line) if 'status' in line else upgraded(str(line['outcome']), str(line.get('why', '')))
    if one is None:
        msg = f'a stream line reads as no cell: {line!r}'
        raise ValueError(msg)
    return one.to_plain()


#: How far under its limit a TIMEOUT shard's sacct wall may read: Slurm's kill is not to the second.
_KILL_SLACK_S: Final = 60.0


def _cell(status: Status, kind: str, text: str) -> dict[str, Any]:
    return TestCell(Cell(status, reason=Reason(kind, text))).to_plain()


#: The share of its memory limit under which a signaled item's peak says the signal was NOT memory: a cgroup
#: OOM kill lands at the limit, so a peak at 0.8 of it or below is the test's own crash (a native fault, a kill
#: it sent itself). Measured 2026-11-23: two crash-probe tests died by their own signal at ~375 MB, were labeled
#: out_of_memory and bisected over four retry rounds.
_OOM_PEAK_SHARE: Final = 0.8


def _low_peak_kill(folded: dict[str, Any], limit_mb: float | None) -> tuple[int, float] | None:
    """``(signal, peak MB)`` of an item a signal closed well under its limit, else None (memory may have done it)."""
    done = folded['done']
    if done is None or int(done.get('done', 0)) >= 0 or limit_mb is None or done.get('peak_mb') is None:
        return None
    peak = float(done['peak_mb'])
    return (-int(done['done']), peak) if peak < _OOM_PEAK_SHARE * limit_mb else None


def _cut_at_wall(
    folded: dict[str, Any], cells: dict[str, dict[str, Any]], measured: Measured, ceiling_s: float
) -> list[list[str]]:
    """Price each id the item runner cut at its own wall by that wall; those cut below *ceiling_s* lose their cell.

    Returned alone each, to run again (:func:`fold`).
    """
    again: list[list[str]] = []
    for node, line in folded['cells'].items():
        if bound := float(line.get('bound_s') or 0.0):
            measured.floors[node] = max(measured.floors.get(node, 0.0), bound * TIMEOUT_GROWTH)
            if bound < ceiling_s:
                del cells[node]
                again.append([node])
    return again


def _child_killed(folded: dict[str, Any]) -> dict[str, Any]:
    """*folded* of an item that closed although Slurm killed its shard for memory: its reds are owed a run.

    Read as an item the OOM killer's signal closed while its first red ran; one without a red is unchanged.
    """
    reds = [node for node, line in folded['cells'].items() if badness(_plain(line)) == 0]
    if not reds:
        return folded
    return {
        'cells': {node: line for node, line in folded['cells'].items() if node not in reds},
        'seconds': {node: wall for node, wall in folded['seconds'].items() if node not in reds},
        'done': {**folded['done'], 'done': -9},
        'started': reds[0],
    }


def _folded(
    items: list[dict[str, Any]], streams: dict[int, str], shards: Sequence[Sequence[int]], oomed: Collection[int]
) -> list[dict[str, Any]]:
    """Each item's folded stream; a red of an *oomed* shard whose every item closed is :func:`_child_killed`.

    A KILLED CHILD IS NO RED. Slurm killed such a shard for memory, yet no item of it died, so the kill took a CHILD
    of one, and the item reported the child's death as its own failure. Ada 2026-12-24: the OOM killer took one rustc,
    cargo exited 101, and three cargo items of a trunk were posted red that nothing had judged.
    """
    folds = [read_stream(streams.get(index, ''), item['ids']) for index, item in enumerate(items)]
    for start, stop in shards:
        if any(index in oomed for index in range(start, stop)) and all(
            one['done'] is not None and int(one['done'].get('done', 0)) >= 0 for one in folds[start:stop]
        ):
            folds[start:stop] = [_child_killed(one) for one in folds[start:stop]]
    return folds


def _killed_why(signal: int, peak: float, limit_mb: float) -> str:
    return f'signal {signal} at peak {peak:.0f} MB, under {_OOM_PEAK_SHARE:.0%} of its {limit_mb:.0f} MB limit'


def fold(
    items: list[dict[str, Any]],
    streams: dict[int, str],
    cells: dict[str, dict[str, Any]],
    measured: Measured,
    *,
    shards: Sequence[Sequence[int]],
    walls: Sequence[float],
    oom_mb: Mapping[int, float] | None = None,
    alone: Mapping[int, int] | None = None,
    timed_out: Collection[int] = (),
    tops: Mapping[int, float] | None = None,
    limit_mb: Mapping[int, float] | None = None,
    wall_ceiling_s: float = 0.0,
) -> tuple[list[list[str]], bool, float]:
    """Record one round's streams; return the unfinished ids, halved, whether an item was KILLED, and busy seconds.

    *busy* is the sum of every closed item's own wall -- what the processes used of the cores charged.

    An item that EXITED (``done`` >= 0) before reporting every id names the id it was running: its last
    START line, when that id has no cell. It is ``ERROR`` with the exit as its reason, and only the ids
    after it are re-queued; with no unreported START to name it (a file that never imported, an id no longer
    collected), the unreported ids are ``PENDING``: never reported.

    An item closed by a signal (``done`` < 0: the cgroup's OOM killer, a timeout) did not finish its ids;
    they are retried, halved, like an item that never closed -- never stamped ``PENDING``.

    THE ID A KILL CUT RUNS ALONE NEXT. Its unreported START names it, so it is split off at once and only the
    ids after it are halved. Measured 2026-12-22: one test of a 1412-id item died in every round of its run and
    halving needed about ten rounds to reach it, so its memory was never learned and the next commit began again.

    AN OUT_OF_MEMORY ITEM IS BISECTED, AND A LONE HOG IS ITS OWN CELL. *oom_mb* maps each item killed
    OUT_OF_MEMORY to the peak its limit allowed (the limit over the safety), in MB -- what its ids learn
    their floor from (:meth:`Measured.learn`) -- and *alone* maps those killed at the most memory any grant
    gives (:func:`lab_commons.hpc.plan.grantable_gb`) to that limit in MB. Once one unfinished id is
    left, no grant can give it more, so it is ``OUT_OF_MEMORY`` by id with its peak and the limit as its
    reason -- never ``REJECTED``: the machine, not the test, said no -- and every other id of the item got
    a real result on the way down.

    WHAT A KILL COST IS MEASURED TOO. A shard (*shards*: item ranges) runs its items back to back for
    the seconds Slurm says it ran (*walls*, one per shard), so the first item of a shard that never closed
    was killed after that minus what the items before it took; a signaled item says its own wall.
    Measured 2026-10-11: a shard killed after 7 s was charged its whole 216-min PLANNED wall, so one id
    carried a 12960 s floor it never ran. That time goes to
    :meth:`Measured.killed`, so the id the kill interrupted is never re-priced below it.

    A TIMEOUT PRICES THE ID IT CUT, NEVER THE RUN. In a shard of *timed_out* (Slurm said TIMEOUT) the cut
    id asks twice what it ran, so its retry outlives the wall that cut it; every other item keeps its own
    learned duration. Ada 2026-10-25: a run-wide floor of twice the last wall compounded round after round
    (1.4 h -> 45 h), landed every band on defq and blocked backfill.

    A TIMEOUT AT THE LONGEST WALL IS FINAL. *tops* maps a shard to the longest wall any open partition
    granted when it was planned (seconds). A kill at a wall says only "needs more than the wall"; a shard
    that ran that long cannot be given more, so its cut id is ``TIMEOUT`` by id with the wall as its reason
    and is never re-queued -- and a cut below it learns its floor held to that wall, never 2x past it.
    Ada 2026-10-26: two ids cut after ~1 day each learned 48 h floors, to hold defq 48 h and then retry.

    A TEST CUT AT ITS OWN WALL IS PRICED BY IT AND RUNS AGAIN. The item runner's wall is a multiple of what the id was
    measured to take, so a case made dearer is cut by the price of its older settings. The bound it passed, grown as
    for a TIMEOUT, becomes its floor; below *wall_ceiling_s* it is no verdict yet and re-runs alone under the wall
    that floor gives. At the ceiling it is ``TIMEOUT``. Measured 2026-12-28: nine cells of one case, of four times as
    many steps, were cut at 441 to 825 s on two heads, learned nothing and stood unanswered.

    A LOW-PEAK SIGNAL IS THE TEST'S OWN CRASH. *limit_mb* maps an item to its memory limit (MB); an item a
    signal closed outside a TIMEOUT shard, that Slurm did not call OUT_OF_MEMORY, at a peak under
    ``_OOM_PEAK_SHARE`` of that limit is a decided ``REJECTED`` cell of kind ``killed`` (signal and peak) for
    the id it cut; the ids after it re-run as one item, never bisected, and the item is not counted KILLED.
    A red of an item whose CHILD the OOM killer took is no red, and re-runs with more memory (:func:`_folded`).
    """
    pending: list[list[str]] = []
    limits, hogs = oom_mb or {}, alone or {}
    killed = False
    folds = _folded(items, streams, shards, limits)
    spent = _killed_after(folds, shards, walls)
    shard_of = {i: n for n, (a, b) in enumerate(shards) for i in range(a, b)}
    cut = set(timed_out)
    for index, (item, folded) in enumerate(zip(items, folds, strict=True)):
        group = item['ids']
        cells.update({node: _plain(line) for node, line in folded['cells'].items()})
        measured.learn(group, folded, allowed_mb=limits.get(index))
        pending += _cut_at_wall(folded, cells, measured, wall_ceiling_s)
        rest = [n for n in group if n not in folded['cells']]
        signaled = folded['done'] is not None and int(folded['done'].get('done', 0)) < 0
        if folded['done'] is not None and not signaled:
            hit = folded['started']
            if hit not in rest:
                exited = f'the item exited {folded["done"]["done"]} without reporting it'
                cells.update(dict.fromkeys(rest, _cell(Status.PENDING, 'unreported', exited)))
                continue
            why = f'the item exited {folded["done"]["done"]} while this test ran; the ids after it re-run'
            cells[hit] = _cell(Status.ERROR, 'exit', why)
            after = [n for n in rest if n != hit]
            pending += [after] if after else []
            continue
        shard = shard_of.get(index)
        low = None if shard in cut or index in limits else _low_peak_kill(folded, (limit_mb or {}).get(index))
        if low is not None:
            hit = folded['started'] if folded['started'] in rest else rest[0]
            cells[hit] = _cell(Status.REJECTED, 'killed', _killed_why(*low, (limit_mb or {})[index]))
            after = [n for n in rest if n != hit]
            pending += [after] if after else []
            continue
        killed = killed or signaled
        top = (tops or {}).get(shard) if shard is not None else None
        measured.killed(group, folded, spent.get(index, 0.0), timed_out=shard in cut, top=top)
        if shard in cut and top is not None and walls[shard] >= top - _KILL_SLACK_S:
            cells[rest[0]] = _cell(
                Status.TIMEOUT, 'timeout', f'cut at {top / 60:.0f} min, the longest wall any partition grants'
            )
            rest = rest[1:]
            pending += [rest] if rest else []
            continue
        if len(rest) == 1 and index in hogs:
            peak = (folded['done'] or {}).get('peak_mb')
            cells[rest[0]] = _cell(
                Status.OUT_OF_MEMORY,
                'out_of_memory',
                f'alone at {hogs[index]} MB, the most any grant gives'
                f' (peak {"unread" if peak is None else f"{float(peak):.0f} MB"})',
            )
            continue
        alone_next = [n for n in rest if n == folded['started']]
        others = [n for n in rest if n not in alone_next]
        half = (len(others) + 1) // 2
        pending += [part for part in (alone_next, others[:half], others[half:]) if part]
    busy = sum(float(f['done']['wall']) for f in folds if f['done'] is not None)
    return pending, killed, busy


#: How much of a failure's own reason a round's loss keeps: enough to say why, never a traceback.
_LOSS_WHY_CHARS: Final = 200


def _loss(node: str, kind: str, peak: float | None, wall: float | None, why: str) -> dict[str, Any]:
    return {
        'id': node,
        'kind': kind,
        'peak_mb': None if peak is None else round(float(peak), 1),
        'wall_s': None if wall is None else round(float(wall), 1),
        'why': why[:_LOSS_WHY_CHARS],
    }


def round_losses(
    items: list[dict[str, Any]],
    streams: dict[int, str],
    *,
    shards: Sequence[Sequence[int]],
    walls: Sequence[float],
    states: Mapping[int, str],
    limit_mb: Mapping[int, float] | None = None,
) -> list[dict[str, Any]]:
    """WHAT ONE ROUND LOST, by test id: each failed, killed, out-of-memory or timed-out id with its peak and wall.

    The run PUBLISHES this, so nobody needs a shell on the cluster to learn why a round re-ran what it did (user
    ruling 2026-10-31: the cluster being unreachable is normal). A decided miss (:func:`badness` 0) is a loss of
    its status' kind with its reason; an item a signal or the wall closed names the id it cut (its last unreported
    START, else its first unreported id) as ``out_of_memory`` (Slurm said so, or a signal outside a TIMEOUT
    shard), ``killed`` (such a signal at a peak under ``_OOM_PEAK_SHARE`` of its *limit_mb*, as :func:`fold`
    decides it), ``timeout`` (a TIMEOUT shard) or ``killed`` (any other end, its Slurm state named), and an item that
    EXITED mid-test names that test ``exit``. *states* maps a shard to its Slurm state; a clean round loses nothing.
    """
    losses: list[dict[str, Any]] = []
    shard_of = {i: n for n, (a, b) in enumerate(shards) for i in range(a, b)}
    folds = _folded(items, streams, shards, {i for i, n in shard_of.items() if states.get(n) == 'OUT_OF_MEMORY'})
    spent = _killed_after(folds, shards, walls)
    for index, (item, folded) in enumerate(zip(items, folds, strict=True)):
        done = folded['done'] or {}
        peak = done.get('peak_mb')
        for node, line in folded['cells'].items():
            plain = _plain(line)
            if badness(plain) == 0:
                why = str((plain.get('reason') or {}).get('text', ''))
                losses.append(_loss(node, str(plain['status']), peak, folded['seconds'].get(node), why))
        rest = [n for n in item['ids'] if n not in folded['cells']]
        if not rest:
            continue
        cut = folded['started'] if folded['started'] in rest else rest[0]
        code = int(done['done']) if folded['done'] is not None else None
        if code is not None and code >= 0:
            losses.append(_loss(cut, 'exit', peak, done.get('wall'), f'the item exited {code} while it ran'))
            continue
        state = states.get(shard_of.get(index, -1), '')
        wall = done.get('wall') if code is not None else spent.get(index)
        low = None if state in {'OUT_OF_MEMORY', 'TIMEOUT'} else _low_peak_kill(folded, (limit_mb or {}).get(index))
        if low is not None:
            kind, why = 'killed', _killed_why(*low, (limit_mb or {})[index])
        elif state == 'OUT_OF_MEMORY' or (code is not None and state != 'TIMEOUT'):
            kind, why = 'out_of_memory', f'killed out of memory ({state or f"exit {code}"})'
        elif state == 'TIMEOUT':
            kind, why = 'timeout', 'cut by the shard wall (TIMEOUT)'
        else:
            kind, why = 'killed', f'the item never closed ({state or "no Slurm state"})'
        losses.append(_loss(cut, kind, peak, wall, f'{why}; {len(rest) - 1} id(s) after it re-queued'))
    return losses


def _killed_after(
    folds: list[dict[str, Any]], shards: Sequence[Sequence[int]], walls: Sequence[float]
) -> dict[int, float]:
    """Seconds each killed item ran: its own ``done`` wall when signaled, else what its shard's wall had left."""
    spent: dict[int, float] = {}
    for (start, stop), wall in zip(shards, walls, strict=True):
        left = wall
        for index in range(start, stop):
            done = folds[index]['done']
            if done is None:
                spent[index] = max(0.0, left)
                break
            if int(done.get('done', 0)) < 0:
                spent[index] = float(done['wall'])
            left -= float(done['wall'])
    return spent


def stream_sources(sha: str, tag: str) -> tuple[str, str]:
    """The ONE stream file of *sha*'s round *tag* in its tree, and the ONE file retention keeps per run.

    A superseded run's finished shards are carried (:func:`held_cells`) long after its tree is garbage, so
    retention keeps the round's stream beside the run state (:func:`kept_text`) before the tree goes
    (:mod:`dev_lab.dev.retentionplan`): a file is an HPC resource.
    """
    return f'{run_tree(sha)}/.lab-ci/{tag}.jsonl', f'{RUNS}/{sha}/streams.jsonl'


def _retired(live: str, kept: str, tag: str) -> tuple[str, str]:
    """Where the many-file shape put a round's streams: a directory per round, and a kept directory per run."""
    return live.removesuffix('.jsonl'), f'{kept.removesuffix(".jsonl")}/{tag}.txt'


def kept_text(live: Path) -> str:
    """What retention keeps of the round streaming to *live*: a ``round`` header and its tagged lines.

    The round's retired directory beside *live* (a round in flight across the change) is upgraded into it;
    a retired kept file ``<tag>.txt`` passed as *live* is upgraded alone. Empty when nothing was streamed.
    """
    tag = live.stem
    texts = [live.read_text(encoding='utf-8')] if live.is_file() else []
    if (old := live.with_suffix('')).is_dir():
        texts[:0] = [
            f'{MANY_FILE_HEADER}{p.name}\n{p.read_text(encoding="utf-8")}\n' for p in sorted(old.glob('*.jsonl'))
        ]
    lines = [json.dumps(line) for text in texts for line in tagged(text) if 'round' not in line]
    return '\n'.join([json.dumps({'round': tag}), *lines]) + '\n' if lines else ''


def read_streams(run: Runner, live: str, kept: str) -> dict[int, str]:
    """Every item stream of a round in one command: its tree's file while the tree exists, else the kept file.

    OLD-SHAPE-READER: a round in flight across the change also has its retired directory read, and a
    run kept before it its retired ``streams/<tag>.txt``; both are upgraded by :func:`tagged`.
    """
    tag = PurePosixPath(live).stem
    old_live, old_kept = _retired(live, kept, tag)
    listing = (
        f'for f in {old_live}/*.jsonl; do [ -e "$f" ] && echo "{MANY_FILE_HEADER}${{f##*/}}" && cat "$f" && echo; done'
    )
    out = run(
        f'if [ -e {live} ] || [ -d {old_live} ]; then {listing}; cat {live} 2>/dev/null; '
        f'elif [ -e {kept} ]; then cat {kept}; else cat {old_kept} 2>/dev/null; fi; true',
        None,
    )
    return split_streams(out, tag)


def cells_of(record: dict[str, Any]) -> dict[str, TestCell]:
    """``{id: its test cell}`` over the ids *record* covered."""
    return {node: TestCell.from_plain(plain) for node, plain in record['cells'].items()}


def summary(record: dict[str, Any]) -> str:
    """``ok=…, rejected=…`` counts of a record's cells, by status (an xfail as ``rejected/expected-rejected``)."""
    return ', '.join(f'{k}={v}' for k, v in sorted(counts(cells_of(record).values()).items()))


def record_name(record: dict[str, Any]) -> str:
    """``run-<sha>-<part>-<req>.json.gz`` -- one run of one sha on one platform, one request."""
    return f'run-{record["sha"]}-{record["platform"]}-{record["req"]}.json.gz'


_MAX_RECORD_DEPTH = 64  # containers deep; a run record is a handful -- the bound is ours, never the C stack's


def _within_depth(value: object) -> bool:
    """Whether *value* nests at most :data:`_MAX_RECORD_DEPTH` lists/dicts deep, walked without recursion."""
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, (list, tuple, dict)):
            if depth >= _MAX_RECORD_DEPTH:
                return False
            stack.extend((child, depth + 1) for child in (item.values() if isinstance(item, dict) else item))
    return True


def write_record(record: dict[str, Any], directory: Path) -> Path:
    """The record gzipped under *directory* (created) at :func:`record_name`; returns its path."""
    if not _within_depth(record):  # checked, not left to RecursionError: the C encoder's reach is per-platform
        msg = f'record nests deeper than {_MAX_RECORD_DEPTH} containers'
        raise RecordRefused(msg)
    try:  # encoded BEFORE any directory or file changes: a refused record leaves the tree as it was
        payload = json.dumps(record, sort_keys=True, allow_nan=False).encode('utf-8')
    except (ValueError, TypeError, UnicodeError, RecursionError) as error:
        msg = 'record cannot be encoded as finite UTF-8 JSON'
        raise RecordRefused(msg) from error
    data = gzip.compress(payload, mtime=0)
    return durable_write(directory / record_name(record), data)  # a crash never leaves half a record


def read_record(
    path: Path,
    *,
    max_compressed_bytes: int | None = None,
    max_decompressed_bytes: int | None = None,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """The record :func:`write_record` wrote, read as STRICT UTF-8 JSON; malformed data is :class:`RecordRefused`.

    Strict: one object root, no duplicate key, no NaN/Infinity or overflowing number. The two byte budgets
    are declared together or not at all (``None`` declares none); they bound the compressed and expanded
    bytes, not the RSS of the decoded value. *expected_sha256* binds the SAME compressed buffer that is
    decompressed; its provenance is the caller's. A filesystem :class:`OSError` stays an ``OSError``; a
    record in the retired word shape raises :class:`RetiredRecord`.
    """
    _read_limits(max_compressed_bytes, max_decompressed_bytes, expected_sha256)
    with path.open('rb') as source:
        compressed = source.read(-1 if max_compressed_bytes is None else max_compressed_bytes + 1)
    if max_compressed_bytes is not None and len(compressed) > max_compressed_bytes:
        msg = 'record exceeds its compressed byte budget'
        raise RecordRefused(msg)
    if expected_sha256 is not None and hashlib.sha256(compressed).hexdigest() != expected_sha256:
        msg = 'record compressed SHA256 differs'
        raise RecordRefused(msg)
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(compressed), mode='rb') as stream:
            payload = stream.read(-1 if max_decompressed_bytes is None else max_decompressed_bytes + 1)
    except (gzip.BadGzipFile, EOFError, zlib.error) as error:
        msg = f'record data refused: {error}'
        raise RecordRefused(msg) from error
    if max_decompressed_bytes is not None and len(payload) > max_decompressed_bytes:
        msg = 'record exceeds its decompressed byte budget'
        raise RecordRefused(msg)
    try:
        record = json.loads(
            payload.decode('utf-8', errors='strict'),
            object_pairs_hook=_unique_object,
            parse_float=_finite_float,
            parse_constant=_reject_constant,
        )
    except RecordRefused:
        raise
    except (ValueError, UnicodeError, RecursionError) as error:
        msg = f'record data refused: {error}'
        raise RecordRefused(msg) from error
    if not isinstance(record, dict):
        msg = 'record JSON root must be an object'
        raise RecordRefused(msg)
    if 'cells' not in record:
        msg = (
            f'{path.name} is a run record of the retired word shape ({_RETIRED_KEY}: passed/failed/...); a record '
            'is regenerable, so it is refused, never upgraded -- the forge re-produces its sha'
        )
        raise RetiredRecord(msg)
    return record


def job_measured(
    rounds: Sequence[dict[str, Any]],
    nodes: Iterable[str],
    measured: Measured,
    *,
    cpus: int,
    files: tuple[float, float] = (0.0, 0.0),
    heavy: Iterable[str] = (),
    heavy_bar_gb: float | None = None,
) -> Run:
    """What a whole Slurm run measured, as one :class:`~lab_commons.compute.learned.Run`.

    Its peak is one TASK's (the worst file it ran, as :meth:`Measured.worker_gb` prices it, unpadded), but a
    *heavy* file's (:meth:`Measured.heavy`, packed alone): the part's demand is priced without it. The planned
    list is read BEFORE the run, so a file whose measured peak crossed *heavy_bar_gb* (the plan's bar,
    :data:`HEAVY_SHARE` of the grant) DURING it is heavy too -- one such file priced every later base at the
    grant's ceiling, where no account could admit it;
    its cpu-seconds are every shard's elapsed times the *cpus* each held; its wall is the rounds' makespans;
    its *files* what :func:`files_made` counted, ``(own, env)``.
    """
    walls = [r.get('walls_s') or [0.0] for r in rounds]
    return Run(
        peak_mem_gb=measured.peak_gb(nodes, without=frozenset(heavy) | measured.past_gb(heavy_bar_gb)),
        cpu_s=sum(sum(w) for w in walls) * cpus,
        wall_s=max(1.0, sum(max(w) for w in walls)),
        tree_files=files[0],
        env_files=files[1],
    )


def files_made(home: Runner, state: dict[str, Any]) -> tuple[float, float]:
    """``(own, env)``: the files of a run's directory (its tree within) and of its env, each ``find | wc -l``.

    The account's FILE quota is a supply admission compares (user ruling 2026-10-14), so a run's file cost
    is learned like its memory. The env is counted APART: every run of its key shares it (v1 #1 61252), so a part
    asks it only while it is missing (:func:`lab_commons.compute.learned.cluster_demand`). 0 is "not measured":
    the demand then falls back to the prior, never to free.
    """

    def count(path: str) -> float:
        text = home(f'find {path} -xdev 2>/dev/null | wc -l', None).strip()
        return float(text) if text.isdigit() else 0.0

    env = (state.get('builds') or {}).get('env')
    return count(f'{RUNS}/{state["sha"]}'), count(f'{ENVS}/{env}') if env else 0.0


def run_shas(machine: Machine, runners: dict[str, Runner], part: str) -> list[str]:
    """Every sha some grant holds a run of *part* of (``runs/<sha>/<part>/state.json``); unreachable holds none."""
    found: set[str] = set()
    for grant in machine.grants:
        try:
            listing = runners[grant.account](f'ls {RUNS}/*/{part}/state.json 2>/dev/null || true', None)
        except Unreachable:
            continue
        found |= {line.split('/')[-3] for line in listing.split() if line.endswith(f'/{part}/state.json')}
    return sorted(found)


def held_cells(state: dict[str, Any], run: Runner) -> dict[str, tuple[dict[str, Any], str]]:
    """``{node: (plain test cell, origin sha)}`` of every DECIDED cell a run's *state* holds, superseded shards too.

    Its record when it has one, else its folded rounds plus every id the streams of its rounds in flight
    already reported -- the finished shards of a SUPERSEDED run. A RETRYABLE cell (never reported, lost, killed)
    is no answer and is never carried. *state* is read in its current shape only (:func:`current_state`).

    A cell carried into it keeps its origin; one it ran names its own sha.
    """
    state = current_state(state)
    record = state.get('record')
    cells = dict((record or state)['cells'])
    current = state.get('current')
    for flight in (*state.get('lagging', ()), current) if record is None and current else ():
        streams = read_streams(run, *stream_sources(state['sha'], flight['tag']))
        for index, item in enumerate(flight['items']):
            found = read_stream(streams.get(index, ''), item['ids'])['cells']
            cells.update({node: _plain(line) for node, line in found.items()})
    origin = (record or state).get('carried', {})
    return {
        node: (plain, origin.get(node, state['sha']))
        for node, plain in cells.items()
        if '::' in node and TestCell.from_plain(plain).status.decided
    }


def _upgraded_words(holder: dict[str, Any]) -> dict[str, Any]:
    """*holder* with its retired ``outcomes`` words (and ``reasons``) read as ``cells``; a handed id is dropped."""
    if _RETIRED_KEY not in holder:
        return holder
    reasons = holder.get('reasons', {})
    rest = {k: v for k, v in holder.items() if k not in (_RETIRED_KEY, 'reasons')}
    read = {node: upgraded(word, reasons.get(node, '')) for node, word in holder[_RETIRED_KEY].items()}
    cells = {node: one.to_plain() for node, one in read.items() if one is not None}
    return {**rest, 'cells': cells}


def _upgraded_arrays(state: dict[str, Any]) -> dict[str, Any]:
    """A state of ONE array per round (``job_id``, a run-wide ``oom``) read as one array per memory class.

    Before 2026-10-19 a round was one array at one memory and an OOM doubled every later item's
    (:mod:`lab_commons.hpc.run`); a run in flight across the change keeps its round as one band.
    """
    rounds = [
        {**{k: v for k, v in r.items() if k != 'job_id'}, 'job_ids': [r['job_id']]} if 'job_id' in r else r
        for r in state.get('rounds', [])
    ]
    current = state.get('current')
    nodes = [n for item in (current or {}).get('items', ()) for n in item['ids']]
    if 'oom' in state:  # the run-wide growth lands on the ids of the round in flight, the ones it would size
        state = {**state, 'grown': {node: float(state['oom']) for node in nodes if state['oom'] > 1}}
    state = {**{k: v for k, v in state.items() if k != 'oom'}, 'rounds': rounds}
    state['grown'] = _grown_by_id(state.get('grown', {}), nodes)
    if current and 'job_id' in current:
        last = rounds[-1]
        band = {
            'shards': [0, current['shards']],
            'mem_mb': last['mem_mb'],
            'minutes': last['minutes'],
            'throttle': last['throttle'],
            'at_ceiling': current.get('at_ceiling'),
            'job_id': current['job_id'],
        }
        rest = {k: v for k, v in current.items() if k not in ('job_id', 'at_ceiling')}
        state['current'] = {
            **rest,
            'job_ids': [current['job_id']],
            'bands': [band],
            'ceiling': current.get('at_ceiling') is not None,
        }
    return state


def _is_file_key(key: str) -> bool:
    """Whether *key* names a test FILE, the growth key retired on 2026-10-30.

    An id without ``::`` is no sign of one: an entry part's item (``cargo test rust/Cargo.toml``) holds none either.
    """
    return '::' not in key and key.endswith('.py')


def _grown_by_id(grown: Mapping[str, float], nodes: Sequence[str]) -> dict[str, float]:
    """A run's growth keyed by node id; a FILE key (before 2026-10-30) lands on that file's ids in flight."""
    by_id = {key: growth for key, growth in grown.items() if not _is_file_key(key)}
    for node in nodes:
        name = node.split('::', maxsplit=1)[0]
        if name in grown and node not in by_id:
            by_id[node] = grown[name]
    return by_id


def _retired_shape(state: Mapping[str, Any]) -> list[str]:
    """What makes *state* a retired shape: each retired key it holds and each current key it lacks."""
    found = [f'missing {key!r}' for key in sorted(STATE_KEYS - state.keys())]
    found += [f'retired {key!r}' for key in (_RETIRED_KEY, 'oom') if key in state]
    record = state.get('record')
    if isinstance(record, dict) and _RETIRED_KEY in record:
        found.append(f'retired record {_RETIRED_KEY!r}')
    if any('job_id' in r for r in state.get('rounds', [])) or 'job_id' in (state.get('current') or {}):
        found.append("retired 'job_id' (one array per round)")
    if any(_is_file_key(key) for key in state.get('grown', {})):
        found.append("retired file-keyed 'grown'")
    return found


def current_state(state: dict[str, Any]) -> dict[str, Any]:
    """*state* when it is in the current shape; else :class:`RetiredState`, naming what and the migration.

    Every key of :data:`STATE_KEYS` is written by every writer, so a missing one is an OLD FORMAT, never "not
    yet": the reader fills nothing. ``record`` and ``current`` are the exceptions that legitimately come and
    go -- a run without ``record`` has not settled, one without ``current`` has no round in flight.
    """
    found = _retired_shape(state)
    if found:
        msg = (
            f'run state of {str(state.get("sha", "?"))[:12]} is a retired shape ({", ".join(found)}); '
            'migrate it once with lab_commons.hpc.records.migrated_state and write it back, or re-run the sha'
        )
        raise RetiredState(msg)
    return state


def migrated_state(state: dict[str, Any]) -> dict[str, Any]:
    """The ONE-SHOT migration of a run state to the current shape (FORMATS-MIGRATE-ONCE); no reader calls it.

    The retired ``outcomes`` words (here and in its record) become ``cells``; one array per round (``job_id``,
    a run-wide ``oom``) becomes one per memory class; a file-keyed ``grown`` lands on its ids in flight; a
    state written before ``priced``, ``item_wall``, ``held`` or ``measured`` existed gets what its writer then
    meant: no declared floors, the declared :class:`ItemWall` defaults, no held asks, nothing learned.
    """
    state = _upgraded_arrays(_upgraded_words(state))
    if isinstance(state.get('record'), dict):
        state = {**state, 'record': _upgraded_words(state['record'])}
    absent = {
        'cells': {},
        'measured': Measured.of({}).record(),
        'priced': {},
        'item_wall': asdict(ItemWall()),
        'held': {},
    }
    return {**{key: value for key, value in absent.items() if key not in state}, **state}


def record_of(state: dict[str, Any], account: str) -> dict[str, Any]:
    """The run record of a finished *state*; ``carried`` names each cell another run's sha ran."""
    return {
        **{key: state.get(key, {}) for key in _STATE_KEYS},
        'req': state['stamp'],
        'account': account,
        'job_ids': [job for r in state['rounds'] for job in r['job_ids']],
        'plan': state['rounds'][0] if state['rounds'] else {},
        **state['measured'],
    }
