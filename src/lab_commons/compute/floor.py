"""THE FREE-SPACE FLOOR -- the one bound on every regenerable cache: its volume keeps ``floor`` bytes free (D54).

A cache is bounded by what its DISK can spare, not by a fixed size: the same 200 GB is nothing on a 4 TB volume and
everything on a 256 GB one. So after each write a cache calls :func:`keep`, which measures the free space of the
volume holding it (:func:`free_bytes`, ``shutil.disk_usage``) and, while it is under the floor, evicts the entry of
lowest rank -- the cache's own order, by last hit at its simplest; never the entry just written -- re-measuring after
each. The floor is measured BEFORE the entries are read: a write that leaves the floor holding reads none, so a cache
may hand a lazy listing and pay for walking itself only when an entry must go (a walk per write is quadratic over a
run). An entry the caller SPARES (one whose only copy is here, so evicting it would lose it) is never a candidate. If
every candidate is gone and the floor still does not hold, the write is refused by name (:class:`BelowFloor`), naming
the spared entries and their door: free space, or publish them so a copy exists elsewhere.

Where the machine declares a QUOTA (:class:`lab_commons.headroom.Quota`), the free space is the smaller of the
volume's and the quota's, and a quota that limits files must also keep the floor's files (1% of that limit when the
machine declares no ``free_floor_files``). An unreadable declared quota is refused, never replaced by the volume.

The door owns no cache layout: the caller hands its live entries as ``(rank, path, bytes)`` and its own
``evict``, so the result store and a deck cache share one rule. The floor is the caller's -- the machine's
``[storage]`` floor (:func:`lab_commons.storage.free_floor`) -- never a value in this module.
"""

from __future__ import annotations

import math
import shutil
from collections.abc import Callable, Collection, Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from lab_commons.headroom import Floor, read

if TYPE_CHECKING:
    from _typeshed import SupportsRichComparison

__all__ = ['BelowFloor', 'free_bytes', 'keep', 'measure', 'total_bytes']


class BelowFloor(OSError):
    """A write refused: its volume cannot keep the free-space floor even with every candidate entry evicted."""

    def __init__(
        self,
        volume: Path,
        floor: int,
        free: int,
        files: tuple[int, int] | None = None,
        protected: tuple[Path, ...] = (),
    ) -> None:
        """Name *volume*, its *floor* and *free* bytes, *files* ``(floor, left)`` where a quota limits files.

        *protected* are the entries spared because their only copy is here.
        """
        self.volume, self.floor, self.free, self.files, self.protected = volume, floor, free, files, protected
        counted = f' and keeps {files[0]} files free but has {files[1]} left' if files else ''
        spared = (
            f'; spared because each is the only copy (never evicted): {", ".join(one.name for one in protected)} '
            '-- free space, or publish them so a copy exists elsewhere'
            if protected
            else ''
        )
        msg = (
            f'{volume}: the cache keeps a free-space floor {floor} bytes but has free {free} bytes{counted} with '
            f'every candidate cache entry evicted{spared} -- free space there (volume or quota), or lower [storage] '
            'free_floor / free_floor_files in the machine file (lab_commons.storage)'
        )
        super().__init__(msg)


def free_bytes(volume: Path) -> int:
    """The free bytes of the volume holding *volume*."""
    return shutil.disk_usage(volume).free


def total_bytes(volume: Path) -> int:
    """The size of the volume holding *volume*, in bytes."""
    return shutil.disk_usage(volume).total


def measure(volume: Path, floor: Floor) -> tuple[int, tuple[int, int] | None]:
    """The free bytes (volume, capped by the quota) and ``(files floor, files left)`` where a quota limits files."""
    free = free_bytes(volume)
    if floor.quota is None:
        return free, None
    usage = read(floor.quota)
    if usage.bytes_left is not None:
        free = min(free, usage.bytes_left)
    if usage.files_left is None or usage.files_limit is None:
        return free, None
    files_floor = floor.files if floor.files is not None else math.ceil(usage.files_limit / 100)
    return free, (files_floor, usage.files_left)


def _holds(need: int, free: int, files: tuple[int, int] | None) -> bool:
    return free >= need and (files is None or files[1] >= files[0])


def keep[Rank: SupportsRichComparison](
    volume: Path,
    live: Iterable[tuple[Rank, Path, int]],
    floor: Floor,
    *,
    evict: Callable[[Path], object],
    keep: Path | None = None,
    spare: Collection[Path] = (),
) -> list[Path]:
    """Evict *live* entries, lowest rank first, until *volume* keeps *floor*; return the evicted.

    *live* holds ``(rank, path, bytes)``; *keep* (the entry just written) is never evicted, nor is any entry in
    *spare* (its only copy is here). *live* is read only when the floor does not hold, and then read whole before
    *spare* is consulted, so one lazy walk may yield the entries and fill *spare* as it goes.

    Raises:
        BelowFloor: the floor still does not hold with every candidate evicted; it names the spared entries.
        QuotaUnreadable: the floor's declared quota could not be read.

    """
    need = floor.bytes if floor.share is None else floor.on(total_bytes(volume))
    free, files = measure(volume, floor)
    if _holds(need, free, files):
        return []
    gone: list[Path] = []
    entries = sorted(live, key=lambda entry: entry[0])
    for _, path, _ in entries:
        if _holds(need, free, files):
            return gone
        if path == keep or path in spare:
            continue
        evict(path)
        gone.append(path)
        free, files = measure(volume, floor)
    if not _holds(need, free, files):
        protected = tuple(path for _, path, _ in entries if path in spare and path != keep)
        raise BelowFloor(volume, need, free, files, protected)
    return gone
