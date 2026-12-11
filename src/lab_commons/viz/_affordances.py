"""AFFORDANCES -- what a client may DO with an item a frame already drew (PROPOSED; the viz owner rules the words).

AN ANNOTATION, NEVER A DRAWING. An affordance attaches to an item a draw verb of the SAME frame already drew --
the primitive object passed to that verb (a :class:`~lab_commons.viz.Series`, one
:class:`~lab_commons.viz.Patch` of a ``parts`` sequence, ...) -- and adds nothing to the picture: a file or a
page has no hands, so the drawing adapters accept and ignore it, and the recording adapter
(:mod:`lab_commons.viz.scene`) records it for a client that draws for itself. Three kinds:

- ``pickable(item, key)`` -- the item answers a pick with *key*.
- ``handle(item, key, axis=, bounds=, quantity=, step=)`` -- the item may be dragged along *axis* within *bounds*;
  a drag yields ``(key, value)``, a value of the named physical *quantity* in SI;
  the client previews locally and commits once, on release.
- ``port(item, key, kind=)`` -- a connection end; two ports connect into ``(key_a, key_b)``.

*key* and *kind* are OPAQUE strings the producer chooses (a parameter path, a terminal name): the client hands
them back without knowing the domain.

ONE RULE FOR EVERY ADAPTER. A handle a client could not honor -- an unknown axis, inverted bounds, a step that
does not advance -- is refused HERE, by every adapter alike, so a description one adapter refuses is refused by
all of them rather than only by the one that records it.
"""

from __future__ import annotations

import math
import numbers
from typing import Final

__all__ = ['AXES', 'Axis', 'Bounds', 'End', 'handle', 'pickable', 'port']

#: The named drag directions; any other direction is a unit vector in the frame's own coordinates.
AXES: Final = ('x', 'y', 'xy')
_UNIT_TOLERANCE: Final = 1e-9

#: A drag direction: one of :data:`AXES` or a unit vector of the frame's dimension.
type Axis = str | tuple[float, ...]
#: One end of an interval: a finite number, or ``None`` for an open end (no limit on that side).
type End = float | None
#: ``(low, high)`` along one direction, or one such pair per axis for ``'xy'``; either end may be ``None``.
type Bounds = tuple[End, End] | tuple[tuple[End, End], tuple[End, End]]


def _text(name: str, value: object) -> str:
    if not isinstance(value, str) or not value:
        msg = f'an affordance {name} is a non-empty string the producer chooses, got {value!r}; pass one'
        raise ValueError(msg)
    return value


def _end(value: object, bounds: object, what: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, numbers.Real) or not math.isfinite(value):
        msg = f'handle bounds {what} must be finite numbers, or None for an open end, got {bounds!r}'
        raise ValueError(msg)
    return float(value)


def _interval(bounds: object, what: str) -> list[float | None]:
    if not (isinstance(bounds, (tuple, list)) and len(bounds) == 2):  # noqa: PLR2004 -- an interval is a pair
        msg = f'handle bounds {what} must be a (low, high) pair, None for an open end, got {bounds!r}'
        raise ValueError(msg)
    low, high = _end(bounds[0], bounds, what), _end(bounds[1], bounds, what)
    if low is not None and high is not None and not low < high:
        msg = f'handle bounds {what} are inverted or empty, got {bounds!r}; pass them as (low, high) with low < high'
        raise ValueError(msg)
    return [low, high]


def _direction(axis: object, dimensions: int) -> str | list[float]:
    if isinstance(axis, str):
        if axis not in AXES:
            msg = f'unknown handle axis {axis!r}; pass one of {AXES} or a unit vector of {dimensions} components'
            raise ValueError(msg)
        return axis
    if not (isinstance(axis, (tuple, list)) and len(axis) == dimensions):
        msg = f'unknown handle axis {axis!r}; pass one of {AXES} or a unit vector of {dimensions} components'
        raise ValueError(msg)
    vector = [float(component) for component in axis]
    if abs(math.hypot(*vector) - 1.0) > _UNIT_TOLERANCE:
        msg = f'handle axis {axis!r} is not a unit vector; divide it by its length {math.hypot(*vector)!r}'
        raise ValueError(msg)
    return vector


def pickable(item: object, key: str) -> dict[str, object]:
    """The pickable annotation on *item*, checked: ``{kind, item, key}``."""
    return {'kind': 'pickable', 'item': item, 'key': _text('key', key)}


def handle(
    item: object,
    key: str,
    *,
    axis: Axis,
    bounds: Bounds,
    quantity: str,
    step: float | None = None,
    dimensions: int = 2,
) -> dict[str, object]:
    """The handle annotation on *item*, checked: ``{kind, item, key, axis, bounds, quantity, step}``.

    *bounds* is ``(low, high)`` along *axis* -- a coordinate for ``'x'`` / ``'y'``, the distance along the vector
    for a unit vector -- and ``((x_low, x_high), (y_low, y_high))`` for ``'xy'``. Either end may be ``None``: that
    side is open (recorded as JSON ``null``); a fully open interval is a valid drag. *step*, when given, is the
    positive increment a drag snaps to. *quantity* names the physical quantity the dragged value is (``'length'``,
    ``'angle'``, ...): the caller's word, opaque here, so a client shows and converts the value without guessing;
    the value and *bounds* stay in SI.
    """
    direction = _direction(axis, dimensions)
    if direction == 'xy':
        if not (
            isinstance(bounds, (tuple, list))
            and len(bounds) == 2  # noqa: PLR2004 -- one interval per axis
            and all(isinstance(pair, (tuple, list)) for pair in bounds)
        ):
            msg = f"an 'xy' handle takes bounds ((x_low, x_high), (y_low, y_high)), got {bounds!r}"
            raise ValueError(msg)
        interval: object = [_interval(bounds[0], 'on x'), _interval(bounds[1], 'on y')]
    else:
        interval = _interval(bounds, f'along {axis!r}')
    if step is not None and not (math.isfinite(step) and step > 0):
        msg = f'handle step must be a positive finite increment, got {step!r}; pass None for a continuous drag'
        raise ValueError(msg)
    return {
        'kind': 'handle',
        'item': item,
        'key': _text('key', key),
        'axis': direction,
        'bounds': interval,
        'quantity': _text('quantity', quantity),
        'step': step,
    }


def port(item: object, key: str, *, kind: str) -> dict[str, object]:
    """The port annotation on *item*, checked: ``{kind: 'port', item, key, port}`` -- *kind* recorded as ``port``.

    The record's own ``kind`` names the affordance, so the producer's connection kind is carried as ``port``.
    """
    return {'kind': 'port', 'item': item, 'key': _text('key', key), 'port': _text('kind', kind)}
