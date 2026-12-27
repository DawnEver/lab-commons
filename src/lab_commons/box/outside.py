"""THE MEMORY ACCOUNT of a refusal: where the box's memory is, on the ledger and OUTSIDE it.

The room is measured (:mod:`lab_commons.box.supply`): OS-available memory already counts every process, queued or
not, so an editor, an agent CLI or a kernel pool that nobody declared takes room exactly as a claim does. What the
refusal used to SAY named only the ledger's holders, so a box starved by unqueued use (2026-11-30: one 1 GB claim,
~28 GB used outside the ledger) sent its reader to stop the one holder that was not the cause.

:func:`memory_account` states the measured split, read once at the refusal:

* total, available now, and the ``[reserve]`` margin kept;
* what the ledger claims hold resident (their process trees);
* what is used OUTSIDE the ledger -- total less available less the claims -- naming the largest unqueued
  processes by image (working set, the same reading a claim is measured by) and the rest held by no process
  (kernel pools, drivers, the OS itself), which no process table shows.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from typing import Final

from lab_commons.box.demand import GB, Capacity, Holding
from lab_commons.box.supply import Reading
from lab_commons.proc import _process_rows, working_set_bytes

__all__ = ['SHOWN', 'memory_account']

#: How many unqueued images the account names, largest first.
SHOWN: Final = 5

Rows = Mapping[int, tuple[str, int]]


def _gb(amount: float) -> str:
    return f'{amount / GB:.1f}'.removesuffix('.0')


def _trees(rows: Rows, roots: set[int]) -> set[int]:
    """*roots* and every descendant of them in *rows*."""
    inside = set(roots)
    grew = True
    while grew:
        grown = {pid for pid, (_image, parent) in rows.items() if parent in inside and pid not in inside}
        inside |= grown
        grew = bool(grown)
    return inside


def memory_account(
    capacity: Capacity,
    held: Sequence[Holding],
    reading: Reading,
    *,
    rows: Callable[[], Rows | None] = _process_rows,
    resident: Callable[[int], int | None] = working_set_bytes,
) -> str:
    """The measured memory split of this box, ledger and outside it, as one clause of a refusal."""
    claims = sum(usage.resident_bytes for pid, usage in reading.usage.items() if any(h.pid == pid for h in held))
    outside = max(0, reading.total_bytes - reading.available_bytes - claims)
    head = (
        f'memory: {_gb(reading.total_bytes)} GB total, {_gb(reading.available_bytes)} GB available, '
        f'{_gb(capacity.kept_bytes)} GB kept as [reserve]; ledger claims hold {_gb(claims)} GB; '
        f'outside the ledger {_gb(outside)} GB'
    )
    table = rows()
    if table is None:
        return f'{head} (the process table could not be read, so its processes are not named)'
    ledger = _trees(table, {h.pid for h in held})
    by_image: dict[str, list[int]] = defaultdict(list)
    single: list[tuple[int, str, int]] = []
    for pid, (image, _parent) in table.items():
        if pid not in ledger and (size := resident(pid)):
            by_image[image].append(size)
            single.append((size, image, pid))
    ranked = sorted(by_image.items(), key=lambda item: -sum(item[1]))
    named = [f'{image}{f" x{len(sizes)}" if len(sizes) > 1 else ""} {_gb(sum(sizes))} GB' for image, sizes in ranked]
    big = [f'{image} pid {pid} {_gb(size)} GB' for size, image, pid in sorted(single, reverse=True) if size >= GB]
    ask = f'; over 1 GB alone: {", ".join(big[:SHOWN])}' if big else ''
    in_processes = sum(sum(sizes) for sizes in by_image.values())
    rest = max(0, outside - in_processes)
    return (
        f'{head} -- processes not on the ledger {_gb(in_processes)} GB (largest: {", ".join(named[:SHOWN])}{ask}), '
        f'{_gb(rest)} GB held by no process (kernel pools, drivers, the OS); stopping a ledger holder frees only '
        f'what it holds'
    )
