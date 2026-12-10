"""LARGE AND TIME-VARYING DATA (PROPOSED, scene schema 2): how an array is sent, and an array per frame of an axis.

Three shapes, each usable wherever a primitive takes an array:

* :class:`DisplayArray` -- an array AND how a scene sends it: its display dtype (``float32``, ``float64``,
  ``uint32``, or ``uint16`` quantized with a scale and an offset) and its coarser levels of detail. A drawing
  adapter reads it as the array it holds (it implements ``__array__``); only the scene reads the rest.
* :class:`FrameAxis` -- the axis a canvas's frames run over (time, a sweep parameter): its name, the physical
  quantity its values are (SI), and the values. A canvas declares it once with ``set_frame_axis``.
* :class:`PerFrame` -- one array per value of that axis. A static drawing shows frame 0; an animation steps through
  them. Only the verbs that animate take it: ``draw_line``, ``draw_markers`` (a :class:`~lab_commons.viz.Series`'s
  x, y), ``draw_mesh_field`` (its values) and ``draw_meshes`` (a :class:`~lab_commons.viz.Mesh`'s values); any
  other verb meets its ``__array__`` refusal, which names those.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import numpy as np
from numpy.typing import ArrayLike

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ['DISPLAY_DTYPES', 'DisplayArray', 'FrameAxis', 'PerFrame', 'at_frame', 'frame_count']

#: The dtypes a scene sends an array as. ``uint16`` is quantized: ``value = q * scale + offset``, 65535 non-finite.
DISPLAY_DTYPES: Final = ('float32', 'float64', 'uint16', 'uint32')
#: The verbs that animate a :class:`PerFrame`, named by the refusal every other verb meets.
_ANIMATED: Final = 'draw_line / draw_markers (Series x, y), draw_mesh_field (values), draw_meshes (Mesh values)'


@dataclass(frozen=True)
class DisplayArray:
    """An array and how a scene sends it.

    Attributes:
        data: the array itself, full precision -- what a drawing adapter draws.
        dtype: the display dtype a scene sends it as (one of :data:`DISPLAY_DTYPES`), or ``None`` for the scene's
            default (floats as the scene renderer's ``floats``, non-negative integers as ``uint32``).
        levels: coarser versions of *data*, finer first -- a client loads one while the full array is on its way or
            over budget. Each is sent under its own hash and named by the full array's record.

    """

    data: ArrayLike
    dtype: str | None = None
    levels: Sequence[ArrayLike] = ()

    def __post_init__(self) -> None:
        """Refuse a display dtype a scene cannot send."""
        if self.dtype is not None and self.dtype not in DISPLAY_DTYPES:
            msg = f'no display dtype {self.dtype!r}; a scene sends {", ".join(DISPLAY_DTYPES)}'
            raise ValueError(msg)

    def __array__(self, dtype: np.dtype | None = None, copy: bool | None = None) -> np.ndarray:  # noqa: FBT001
        """The full array: a drawing adapter reads a display array as the data it holds."""
        del copy
        return np.asarray(self.data, dtype=dtype)


@dataclass(frozen=True)
class FrameAxis:
    """The axis a canvas's frames run over -- time, or a swept parameter.

    Attributes:
        name: what the axis is called on the figure, e.g. ``'t'``.
        quantity: the physical quantity its values are, e.g. ``'time'``; the values are SI.
        values: one value per frame, 1-D and non-empty.

    """

    name: str
    quantity: str
    values: ArrayLike

    def __post_init__(self) -> None:
        """Refuse an axis with no frames or with no name to show."""
        values = np.asarray(self.values, dtype=float)
        if values.ndim != 1 or values.size == 0:
            msg = f'a FrameAxis has one value per frame, 1-D and non-empty; got shape {values.shape}'
            raise ValueError(msg)
        if not self.name or not self.quantity:
            msg = 'a FrameAxis names itself and the quantity its values are'
            raise ValueError(msg)

    def __len__(self) -> int:
        """The number of frames."""
        return int(np.asarray(self.values).size)


@dataclass(frozen=True)
class PerFrame:
    """One array per frame of the canvas's :class:`FrameAxis`, in the axis's order.

    Attributes:
        arrays: the arrays, one per frame, each the shape the field takes in a static drawing.

    """

    arrays: Sequence[ArrayLike]

    def __post_init__(self) -> None:
        """Refuse a sequence with no frame in it."""
        if len(self.arrays) == 0:
            msg = 'a PerFrame holds one array per frame of the axis, and this one holds none'
            raise ValueError(msg)

    def __len__(self) -> int:
        """The number of frames it holds."""
        return len(self.arrays)

    def __array__(self, dtype: np.dtype | None = None, copy: bool | None = None) -> np.ndarray:  # noqa: FBT001
        """Refused: a PerFrame is read frame by frame, and only the verbs that animate read it so."""
        del dtype, copy
        msg = f'a PerFrame value animates only in {_ANIMATED}; this verb draws one array -- pass that array'
        raise TypeError(msg)


def at_frame(value: ArrayLike | PerFrame, index: int) -> ArrayLike:
    """*value*'s array at frame *index*: a :class:`PerFrame`'s member, any other value itself."""
    return value.arrays[index] if isinstance(value, PerFrame) else value


def frame_count(*values: object) -> int | None:
    """The frame count the :class:`PerFrame` among *values* agree on, or ``None`` when none is one.

    Raises:
        ValueError: when two of them hold different counts.

    """
    counts = {len(value) for value in values if isinstance(value, PerFrame)}
    if len(counts) > 1:
        msg = f'the PerFrame values of one primitive hold different frame counts: {sorted(counts)}'
        raise ValueError(msg)
    return counts.pop() if counts else None
