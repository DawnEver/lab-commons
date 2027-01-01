"""Places set by hand in a placement: they stay where they are set, and only what stands in their way moves."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from lab_commons.graph_layout.placement import Node

__all__ = ['Held', 'hold']

_Point = tuple[float, float]


class Held(NamedTuple):
    """Every box center, and the canvas: its least corner and its size."""

    positions: dict[str, _Point]
    left: float
    top: float
    width: float
    height: float


class _Box(NamedTuple):
    x: float
    y: float
    width: float
    height: float

    def meets(self, other: _Box, clearance: float) -> bool:
        return (
            abs(self.x - other.x) < (self.width + other.width) / 2 + clearance
            and abs(self.y - other.y) < (self.height + other.height) / 2 + clearance
        )


def hold(
    positions: Mapping[str, _Point],
    canvas: _Point,
    nodes: Mapping[str, Node],
    fixed: Mapping[str, _Point],
    *,
    gap: float,
    margin: float,
) -> Held:
    """*positions* on *canvas* (width, height) with the boxes of *fixed* at their own centers.

    A box less than half of *gap* from a fixed one goes to the nearest place a whole gap clear of every other; each
    other box stays exactly where it was, so that setting one place moves nothing else. The canvas only grows.
    """
    boxes = {key: _Box(*fixed.get(key, place), nodes[key].width, nodes[key].height) for key, place in positions.items()}
    held = [boxes[key] for key in sorted(fixed)]
    moved = sorted(key for key in boxes.keys() - fixed.keys() if any(boxes[key].meets(box, gap / 2) for box in held))
    standing = [boxes[key] for key in sorted(boxes.keys() - set(moved))]
    for key in moved:
        boxes[key] = _clear(boxes[key], standing, gap)
        standing.append(boxes[key])
    left = min(0.0, *(box.x - box.width / 2 - margin for box in held + standing))
    top = min(0.0, *(box.y - box.height / 2 - margin for box in held + standing))
    right = max(canvas[0], *(box.x + box.width / 2 + margin for box in held + standing))
    bottom = max(canvas[1], *(box.y + box.height / 2 + margin for box in held + standing))
    return Held({key: (box.x, box.y) for key, box in boxes.items()}, left, top, right - left, bottom - top)


def _clear(box: _Box, standing: Sequence[_Box], gap: float) -> _Box:
    """*box* at the nearest place *gap* clear of all of *standing*: beside or in line with one of them on each axis."""
    xs = _beside(box.x, box.width, ((other.x, other.width) for other in standing), gap)
    ys = _beside(box.y, box.height, ((other.y, other.height) for other in standing), gap)
    nearest = sorted((math.hypot(x - box.x, y - box.y), y, x) for x in xs for y in ys)
    places = (box._replace(x=x, y=y) for _far, y, x in nearest)
    # the place beyond the outermost box is free, so one is always found
    return next(place for place in places if not any(place.meets(other, gap - _SLACK * gap) for other in standing))


def _beside(at: float, size: float, others: Iterable[tuple[float, float]], gap: float) -> set[float]:
    """*at*, and each center at which a *size* stands *gap* before or after one of *others* (center, size)."""
    return {at} | {center + way * ((size + width) / 2 + gap) for center, width in others for way in (-1, 1)}


#: Of the gap: what rounding may take of it without two boxes counting as too near.
_SLACK = 1e-9
