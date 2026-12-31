"""COVERAGE: which pixels a triangle, a stroke or a stamp covers, and how deep it lies there -- NumPy only.

The lowest layer of the depth raster (:mod:`lab_commons.viz.depth`). It knows screen coordinates and nothing else: no
camera, no color, no mesh. ``x`` runs right, ``y`` runs DOWN, both in pixels with pixel ``(i, j)`` centered at
``(j + 0.5, i + 0.5)``; ``depth`` is linear on the screen and SMALLER IS NEARER.

WHY A TRIANGLE IS COVERED ROW BY ROW. Testing every pixel of a bounding box costs the box, and the long thin triangle a
straight swept bar is made of covers a hundredth of its box when it lies diagonally. A row's first and last pixel follow
from the edges directly, so the work is the rows plus the pixels actually covered, whatever the shape.

WHY TWO NEIGHBORS LEAVE NO CRACK. The crossing of an edge with a row is computed from the edge's upper end, whichever
way round the triangle names it, so two triangles sharing an edge compute the same number to the last bit.

Everything is a generator of bounded pieces: no array here grows with the number of triangles.
"""

from __future__ import annotations

from collections.abc import Iterator

import numpy as np

__all__ = ['BUDGET', 'batches', 'covered', 'planes', 'runs', 'stroked']

#: The most rows, or pixels, one piece holds: large enough that NumPy's call overhead is lost in it, small enough that
#: its dozen work arrays stay in the processor's cache (twice as fast as eight times larger pieces).
BUDGET = 1 << 15

#: Twice the area in square pixels under which a triangle is seen edge-on and covers nothing.
_FLAT_AREA = 1e-12

#: The depth a pixel's step changes by on a face seen so nearly edge-on that its plane is round-off.
_SLIVER = 1e4

#: The longest piece a stroke's segment is cut in (pixels), so that a diagonal one is covered by many small boxes
#: instead of one as large as the picture.
_PIECE = 24.0

#: One piece of coverage: the flat pixel index, the depth there, and the index of what covers it.
Covered = tuple[np.ndarray, np.ndarray, np.ndarray]


def runs(counts: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """``counts[i]`` entries for every ``i``, consecutively: each entry's owner and its index within the owner."""
    owner = np.repeat(np.arange(len(counts)), counts)
    start = np.cumsum(counts) - counts
    return owner, np.arange(len(owner)) - start[owner]


def batches(counts: np.ndarray, budget: int = BUDGET) -> Iterator[slice]:
    """Slices of *counts* whose sums stay within *budget*; an entry larger than it is a slice of its own."""
    total = np.cumsum(counts)
    start = 0
    while start < len(counts):
        before = total[start - 1] if start else 0
        stop = max(start + 1, int(np.searchsorted(total, before + budget, side='right')))
        yield slice(start, stop)
        start = stop


def planes(corners: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Each triangle's depth plane: its slope along x and along y, and twice its signed area (0 when edge-on)."""
    ux, uy, uz = (corners[:, 1] - corners[:, 0]).T
    vx, vy, vz = (corners[:, 2] - corners[:, 0]).T
    area = ux * vy - uy * vx
    area[np.abs(area) <= _FLAT_AREA] = 0.0
    with np.errstate(divide='ignore', invalid='ignore'):
        slope_x = np.where(area == 0.0, 0.0, (uz * vy - vz * uy) / area)
        slope_y = np.where(area == 0.0, 0.0, (ux * vz - vx * uz) / area)
    return slope_x, slope_y, area


def covered(corners: np.ndarray, width: int, rows: tuple[int, int]) -> Iterator[Covered]:
    """The pixels of ``rows[0] <= row < rows[1]`` that *corners* ``(n, 3, (x, y, depth))`` cover.

    A triangle with a corner that is not a number covers nothing.
    """
    low, high = corners.min(axis=1), corners.max(axis=1)
    left, right = np.maximum(np.ceil(low[:, 0] - 0.5), 0), np.minimum(np.floor(high[:, 0] - 0.5), width - 1)
    top = np.maximum(np.ceil(low[:, 1] - 0.5), rows[0])
    bottom = np.minimum(np.floor(high[:, 1] - 0.5), rows[1] - 1)
    kept = np.flatnonzero((left <= right) & (top <= bottom))
    if not kept.size:
        return
    slope_x, slope_y, area = planes(corners[kept])
    seen = area != 0.0
    kept, slope_x, slope_y, area = kept[seen], slope_x[seen], slope_y[seen], area[seen]
    corners, left, right = corners[kept], left[kept], right[kept]
    near, far = low[kept, 2], high[kept, 2]
    top, count = top[kept].astype(np.int64), (bottom[kept] - top[kept]).astype(np.int64) + 1
    edges = [_edge(corners[:, k], corners[:, (k + 1) % 3], area) for k in range(3)]
    for part in batches(count):
        owner, down = runs(count[part])
        owner += part.start
        row = top[owner] + down
        y = row + 0.5
        first, last = left[owner], right[owner]
        for x0, y0, slope, side in edges:
            crossing = x0[owner] + slope[owner] * (y - y0[owner]) - 0.5
            ends = side[owner]
            first = np.where(ends < 0, np.maximum(first, np.ceil(crossing)), first)
            last = np.where(ends > 0, np.minimum(last, np.floor(crossing)), last)
        span = last - first + 1
        drawn = np.flatnonzero(span > 0)
        owner, row, first, y = owner[drawn], row[drawn], first[drawn], y[drawn]
        span = span[drawn].astype(np.int64)
        depth = corners[owner, 0, 2] + slope_y[owner] * (y - corners[owner, 0, 1])
        depth += slope_x[owner] * (first + 0.5 - corners[owner, 0, 0])
        start = row * width + first.astype(np.int64)
        slope = slope_x[owner]
        # a sliver's plane is steep past any meaning: its depth is held between its own corners'
        steep = bool((np.abs(slope) > _SLIVER).any())
        for piece in batches(span):
            length = span[piece]
            before = np.cumsum(length) - length
            index = np.arange(int(length.sum()))
            z = np.repeat(depth[piece] - slope[piece] * before, length) + np.repeat(slope[piece], length) * index
            face = np.repeat(owner[piece], length)
            if steep:
                z = np.clip(z, near[face], far[face])
            yield np.repeat(start[piece] - before, length) + index, z, kept[face]


def _edge(p: np.ndarray, q: np.ndarray, area: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """The edge *p*-*q* of each triangle: its upper end, its x per row, and the end of a row it is (-1, 1, 0: none)."""
    rise = q[:, 1] - p[:, 1]
    upper = np.where((rise >= 0)[:, None], p[:, :2], q[:, :2])
    lower = np.where((rise >= 0)[:, None], q[:, :2], p[:, :2])
    drop = lower[:, 1] - upper[:, 1]
    with np.errstate(divide='ignore', invalid='ignore'):
        slope = np.where(drop == 0.0, 0.0, (lower[:, 0] - upper[:, 0]) / drop)
    return upper[:, 0], upper[:, 1], slope, np.sign(rise) * np.sign(area)


def stroked(
    start: np.ndarray, end: np.ndarray, half: np.ndarray, width: int, rows: tuple[int, int]
) -> Iterator[tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]]:
    """The pixels within ``half[i]`` of the segment ``start[i]``-``end[i]`` (rows of ``(x, y, depth)``), ends round.

    Yields the pixel, the depth of the segment's nearest point, the segment's index, the distance from its axis and how
    far along it the pixel lies, as a share of its length (below 0 or above 1 in a round end). A pixel near two pieces
    of one segment comes twice.
    """
    enter, leave = _within(start, end, half, width, rows)
    kept = np.flatnonzero(enter <= leave)
    if not kept.size:
        return
    span = end[kept] - start[kept]
    cuts = np.ceil((leave - enter)[kept] * np.hypot(span[:, 0], span[:, 1]) / _PIECE).astype(np.int64)
    cuts = np.maximum(cuts, 1)
    for part in batches(cuts, BUDGET // 8):
        owner, index = runs(cuts[part])
        segment = kept[part][owner]
        step = (leave[segment] - enter[segment]) / cuts[part][owner]
        a = start[segment] + (end[segment] - start[segment]) * (enter[segment] + index * step)[:, None]
        b = start[segment] + (end[segment] - start[segment]) * (enter[segment] + (index + 1) * step)[:, None]
        reach = half[segment]
        lo = np.minimum(a, b)[:, :2] - reach[:, None]
        hi = np.maximum(a, b)[:, :2] + reach[:, None]
        left = np.maximum(np.ceil(lo[:, 0] - 0.5), 0).astype(np.int64)
        top = np.maximum(np.ceil(lo[:, 1] - 0.5), rows[0]).astype(np.int64)
        across = np.maximum(np.minimum(np.floor(hi[:, 0] - 0.5), width - 1).astype(np.int64) - left + 1, 0)
        down = np.maximum(np.minimum(np.floor(hi[:, 1] - 0.5), rows[1] - 1).astype(np.int64) - top + 1, 0)
        for piece in batches(across * down):
            box, cell = runs((across * down)[piece])
            box += piece.start
            column, row = left[box] + cell % across[box], top[box] + cell // across[box]
            i = segment[box]
            dx, dy = column + 0.5 - start[i, 0], row + 0.5 - start[i, 1]
            ex, ey = end[i, 0] - start[i, 0], end[i, 1] - start[i, 1]
            length = ex * ex + ey * ey
            along = (dx * ex + dy * ey) / np.where(length == 0.0, 1.0, length)
            share = np.clip(along, 0.0, 1.0)
            distance = np.hypot(dx - share * ex, dy - share * ey)
            on = np.flatnonzero(distance <= half[i])
            i, share = i[on], share[on]
            depth = start[i, 2] + share * (end[i, 2] - start[i, 2])
            yield (row * width + column)[on], depth, i, distance[on], along[on]


def _within(
    start: np.ndarray, end: np.ndarray, half: np.ndarray, width: int, rows: tuple[int, int]
) -> tuple[np.ndarray, np.ndarray]:
    """The shares of each segment's length between which it is inside the picture, its width allowed for."""
    enter, leave = np.zeros(len(start)), np.ones(len(start))
    enter[~(np.isfinite(start) & np.isfinite(end)).all(axis=1)] = np.inf
    for axis, (low, high) in enumerate(((0, width), rows)):
        origin, run = start[:, axis], end[:, axis] - start[:, axis]
        still = run == 0.0
        with np.errstate(divide='ignore', invalid='ignore'):
            one, other = (low - half - origin) / run, (high + half - origin) / run
        enter = np.where(still, enter, np.fmax(enter, np.fmin(one, other)))
        leave = np.where(still, leave, np.fmin(leave, np.fmax(one, other)))
        enter[still & ((origin < low - half) | (origin > high + half))] = np.inf
    return enter, leave
