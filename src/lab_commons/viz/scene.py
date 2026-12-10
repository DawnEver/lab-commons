"""THE RECORDING ADAPTER -- a figure as DATA: every verb a producer called, in order, as one JSON-able document.

WHY A THIRD ADAPTER AND NOT A NEW VOCABULARY. A producer already declares its figure once, against the
:class:`~lab_commons.viz.Figure` / :class:`~lab_commons.viz.Frame` / :class:`~lab_commons.viz.Frame3D`
protocols, and the entry point picks what that declaration becomes: a file or a window (``mpl``), a page
(``bokeh``), nothing (:class:`~lab_commons.viz.NullRenderer`). A client that draws for itself -- a web canvas, a
phone, an agent host -- needs the SAME declaration as data it can carry over a wire, and a second description
format beside the protocols would be one figure with two spellings. So this adapter implements the protocols and
RECORDS: each verb call becomes ``{verb, arguments}`` on its frame, and :func:`scene` returns the
whole canvas as plain ``dict`` / ``list`` / ``str`` / number values.

WHAT A SCENE IS::

    {"schema": 1,
     "frames": [{"kind": "plane" | "space", "rect": [l, b, w, h] | null, "projection": "...",
                 "sharex": <frame index> | null, "sharey": <frame index> | null,
                 "verbs": [{"verb": "draw_line", "arguments": {"series": {"type": "Series", ...}}}, ...],
                 "affordances": [{"kind": "pickable" | "handle" | "port",
                                  "item": {"verb": <index into verbs>, "element": <index into its sequence> | null},
                                  "key": "<producer's opaque string>", ...}, ...]}]}

AFFORDANCES (PROPOSED; the viz owner rules the words) are what a client may DO with an item already drawn, recorded
by ``pickable`` / ``handle`` / ``port`` (:mod:`lab_commons.viz._affordances` holds the rule every adapter shares;
the drawing adapters check and ignore them). The producer names the item by passing the very primitive a draw verb
of the same frame took, and the record names it by POSITION: the draw verb's index in ``verbs`` and, when that verb
took a sequence (``parts``, ``circles``, ...), the member's index in it -- so no draw verb grew an id. Beyond
``{kind, item, key}`` a ``handle`` carries ``axis`` (``"x"`` | ``"y"`` | ``"xy"`` | a unit vector), ``bounds``
(``[low, high]``, or ``[[x_low, x_high], [y_low, y_high]]`` for ``"xy"``; an open end is ``null``),
``quantity`` (the caller's name of the physical quantity the value is; value and bounds stay SI) and ``step``
(a positive increment or ``null``); a drag yields ``(key, value)``, previewed by the client and committed
once, on release. A ``port`` carries ``port``, the producer's opaque connection kind; two ports connect into
``(key_a, key_b)``.

A primitive is ``{"type": <its class name>, <its fields>}``; an array is ``{"dtype", "shape", "data"}`` with the
data flat in C order, so a client rebuilds the shape without guessing; a non-finite number is ``null``, because
JSON has no spelling for it. Arguments are keyed by PARAMETER NAME, so a verb called positionally and the same
verb called by keyword record identically.

PLACEMENT IS RESOLVED BY THE SHARED RULE (:func:`~lab_commons.viz._placement._place`, ``_place_3d``), exactly as
the drawing adapters and the null renderer do: a description matplotlib would refuse is refused here identically,
and a twin's inherited rect is the one a drawing adapter would use.

WHAT THIS MODULE IS NOT: a renderer of pictures, a store (an array is inlined whole; a caller that must not
inline a field passes a reference instead of the array before it describes), or a reader -- replaying a scene on
a canvas is the client's adapter, which lives with the client.
"""

from __future__ import annotations

import dataclasses
import json
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import numpy as np

from lab_commons.viz import _affordances
from lab_commons.viz._affordances import Axis, Bounds
from lab_commons.viz._placement import _place, _place_3d

if TYPE_CHECKING:
    from collections.abc import Sequence

    from lab_commons.viz import (
        Bars,
        Circle,
        Colorbar,
        Contours,
        Field,
        Frame,
        Grid,
        Label,
        Mesh,
        Patch,
        Samples,
        Scale,
        Segment,
        Series,
        Ticks,
        Vectors,
    )
    from lab_commons.viz._placement import Rect

__all__ = ['SCHEMA', 'SceneFrame', 'SceneFrame3D', 'SceneRenderer', 'scene']

#: The version of the scene document; a client refuses one it does not know.
SCHEMA: Final = 1
#: The two frame kinds a scene holds, by the protocol each implements.
_PLANE: Final = 'plane'
_SPACE: Final = 'space'


def _encoded(value: object) -> object:
    """*value* as plain JSON-able data: a primitive by its fields, an array by dtype, shape and flat data."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        fields = {field.name: _encoded(getattr(value, field.name)) for field in dataclasses.fields(value)}
        return {'type': type(value).__name__, **fields}
    if isinstance(value, (np.ndarray, np.generic)):
        return _numeric(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (list, tuple)):
        return [_encoded(item) for item in value]  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, dict):
        return {str(key): _encoded(item) for key, item in value.items()}  # pyright: ignore[reportUnknownVariableType]
    return value.as_posix() if isinstance(value, Path) else value


def _numeric(value: np.ndarray | np.generic) -> object:
    """An array by dtype, shape and flat C-order data; a NumPy scalar as the Python number it holds."""
    if isinstance(value, np.generic):
        return _encoded(value.item())
    flat = [_encoded(item) for item in value.ravel(order='C').tolist()]
    return {'dtype': str(value.dtype), 'shape': list(value.shape), 'data': flat}


class _Recording:
    """One coordinate system's record: where it sits, what it shares, and every verb called on it, in order."""

    def __init__(
        self, *, rect: Rect | None, projection: str, sharex: int | None = None, sharey: int | None = None
    ) -> None:
        self.rect = rect
        self.projection = projection
        self.sharex = sharex
        self.sharey = sharey
        self.verbs: list[dict[str, Any]] = []
        self.affordances: list[dict[str, Any]] = []
        self._drawn: list[dict[str, object]] = []

    def _record(self, verb: str, **arguments: object) -> None:
        self._drawn.append(arguments if verb.startswith('draw_') else {})
        self.verbs.append({'verb': verb, 'arguments': {name: _encoded(value) for name, value in arguments.items()}})

    def _annotate(self, affordance: dict[str, object]) -> None:
        """Record *affordance* with its item resolved to WHERE it was drawn, refusing an item never drawn here."""
        item = affordance['item']
        for index, arguments in enumerate(self._drawn):
            for value in arguments.values():
                if value is item and item is not None:
                    self.affordances.append({**affordance, 'item': {'verb': index, 'element': None}})
                    return
                if isinstance(value, (list, tuple)):
                    element = next((at for at, member in enumerate(value) if member is item), None)  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
                    if element is not None:
                        self.affordances.append({**affordance, 'item': {'verb': index, 'element': element}})
                        return
        msg = (
            f'{affordance["kind"]} {affordance["key"]!r}: its item was not drawn on this frame; pass the very '
            'primitive object a draw verb of this frame took (or one member of the sequence it took)'
        )
        raise ValueError(msg)


class SceneFrame(_Recording):
    """A plane coordinate system that records every :class:`~lab_commons.viz.Frame` verb and draws nothing."""

    kind = _PLANE

    def set_title(self, text: str) -> None:
        """Record ``set_title``; nothing is drawn."""
        self._record('set_title', text=text)

    def set_xlabel(self, text: str) -> None:
        """Record ``set_xlabel``; nothing is drawn."""
        self._record('set_xlabel', text=text)

    def set_ylabel(self, text: str) -> None:
        """Record ``set_ylabel``; nothing is drawn."""
        self._record('set_ylabel', text=text)

    def set_limits(self, *, x: tuple[float, float] | None = None, y: tuple[float, float] | None = None) -> None:
        """Record ``set_limits``; nothing is drawn."""
        self._record('set_limits', x=x, y=y)

    def set_ticks(self, *, x: Ticks | None = None, y: Ticks | None = None) -> None:
        """Record ``set_ticks``; nothing is drawn."""
        self._record('set_ticks', x=x, y=y)

    def set_equal_aspect(self, *, on: bool = True) -> None:
        """Record ``set_equal_aspect``; nothing is drawn."""
        self._record('set_equal_aspect', on=on)

    def set_axis_off(self, *, off: bool = True) -> None:
        """Record ``set_axis_off``; nothing is drawn."""
        self._record('set_axis_off', off=off)

    def grid(self, *, on: bool = True) -> None:
        """Record ``grid``; nothing is drawn."""
        self._record('grid', on=on)

    def legend(self, *, on: bool = True) -> None:
        """Record ``legend``; nothing is drawn."""
        self._record('legend', on=on)

    def draw_line(self, series: Series) -> None:
        """Record ``draw_line``; nothing is drawn."""
        self._record('draw_line', series=series)

    def draw_markers(self, series: Series) -> None:
        """Record ``draw_markers``; nothing is drawn."""
        self._record('draw_markers', series=series)

    def draw_bars(self, bars: Bars) -> None:
        """Record ``draw_bars``; nothing is drawn."""
        self._record('draw_bars', bars=bars)

    def draw_patches(self, parts: Sequence[Patch], scale: Scale | None = None) -> None:
        """Record ``draw_patches``; nothing is drawn."""
        self._record('draw_patches', parts=parts, scale=scale)

    def draw_circles(self, circles: Sequence[Circle]) -> None:
        """Record ``draw_circles``; nothing is drawn."""
        self._record('draw_circles', circles=circles)

    def draw_segments(self, segments: Sequence[Segment]) -> None:
        """Record ``draw_segments``; nothing is drawn."""
        self._record('draw_segments', segments=segments)

    def draw_labels(self, labels: Sequence[Label]) -> None:
        """Record ``draw_labels``; nothing is drawn."""
        self._record('draw_labels', labels=labels)

    def draw_field(self, field: Field) -> None:
        """Record ``draw_field``; nothing is drawn."""
        self._record('draw_field', field=field)

    def draw_grid(self, grid: Grid) -> None:
        """Record ``draw_grid``; nothing is drawn."""
        self._record('draw_grid', grid=grid)

    def draw_samples(self, samples: Samples) -> None:
        """Record ``draw_samples``; nothing is drawn."""
        self._record('draw_samples', samples=samples)

    def draw_contours(self, contours: Contours) -> None:
        """Record ``draw_contours``; nothing is drawn."""
        self._record('draw_contours', contours=contours)

    def draw_vectors(self, vectors: Vectors) -> None:
        """Record ``draw_vectors``; nothing is drawn."""
        self._record('draw_vectors', vectors=vectors)

    def draw_colorbar(self, bar: Colorbar) -> None:
        """Record ``draw_colorbar``; nothing is drawn."""
        self._record('draw_colorbar', bar=bar)

    def pickable(self, item: object, key: str) -> None:
        """Check by the shared rule and record ``pickable`` as an affordance; nothing is drawn."""
        self._annotate(_affordances.pickable(item, key))

    def handle(
        self, item: object, key: str, *, axis: Axis, bounds: Bounds, quantity: str, step: float | None = None
    ) -> None:
        """Check by the shared rule and record ``handle`` as an affordance; nothing is drawn."""
        self._annotate(_affordances.handle(item, key, axis=axis, bounds=bounds, quantity=quantity, step=step))

    def port(self, item: object, key: str, *, kind: str) -> None:
        """Check by the shared rule and record ``port`` as an affordance; nothing is drawn."""
        self._annotate(_affordances.port(item, key, kind=kind))


class SceneFrame3D(_Recording):
    """A 3D coordinate system that records every :class:`~lab_commons.viz.Frame3D` verb and draws nothing."""

    kind = _SPACE

    def set_title(self, text: str) -> None:
        """Record ``set_title``; nothing is drawn."""
        self._record('set_title', text=text)

    def set_xlabel(self, text: str) -> None:
        """Record ``set_xlabel``; nothing is drawn."""
        self._record('set_xlabel', text=text)

    def set_ylabel(self, text: str) -> None:
        """Record ``set_ylabel``; nothing is drawn."""
        self._record('set_ylabel', text=text)

    def set_zlabel(self, text: str) -> None:
        """Record ``set_zlabel``; nothing is drawn."""
        self._record('set_zlabel', text=text)

    def set_limits(
        self,
        *,
        x: tuple[float, float] | None = None,
        y: tuple[float, float] | None = None,
        z: tuple[float, float] | None = None,
    ) -> None:
        """Record ``set_limits``; nothing is drawn."""
        self._record('set_limits', x=x, y=y, z=z)

    def set_view(self, *, elev: float, azim: float) -> None:
        """Record ``set_view``; nothing is drawn."""
        self._record('set_view', elev=elev, azim=azim)

    def set_box_aspect(self, aspect: tuple[float, float, float]) -> None:
        """Record ``set_box_aspect``; nothing is drawn."""
        self._record('set_box_aspect', aspect=aspect)

    def legend(self, *, on: bool = True) -> None:
        """Record ``legend``; nothing is drawn."""
        self._record('legend', on=on)

    def draw_lines(self, lines: Sequence[Series]) -> None:
        """Record ``draw_lines``; nothing is drawn."""
        self._record('draw_lines', lines=lines)

    def draw_markers(self, series: Series) -> None:
        """Record ``draw_markers``; nothing is drawn."""
        self._record('draw_markers', series=series)

    def draw_meshes(self, meshes: Sequence[Mesh]) -> None:
        """Record ``draw_meshes``; nothing is drawn."""
        self._record('draw_meshes', meshes=meshes)

    def pickable(self, item: object, key: str) -> None:
        """Check by the shared rule and record ``pickable`` as an affordance; nothing is drawn."""
        self._annotate(_affordances.pickable(item, key))

    def handle(
        self, item: object, key: str, *, axis: Axis, bounds: Bounds, quantity: str, step: float | None = None
    ) -> None:
        """Check by the shared rule and record ``handle`` as an affordance; nothing is drawn."""
        self._annotate(
            _affordances.handle(item, key, axis=axis, bounds=bounds, quantity=quantity, step=step, dimensions=3)
        )

    def port(self, item: object, key: str, *, kind: str) -> None:
        """Check by the shared rule and record ``port`` as an affordance; nothing is drawn."""
        self._annotate(_affordances.port(item, key, kind=kind))


def scene(canvas: SceneRenderer) -> dict[str, Any]:
    """The whole of *canvas* as ONE JSON-able document (the module docstring gives its shape).

    A FUNCTION AND NOT A CANVAS VERB, because the canvas's verbs ARE the :class:`~lab_commons.viz.Figure`
    contract, the same set on every adapter: reading the record is what this adapter is for, and it is asked of
    the module that owns the document, not added to a protocol no other adapter could honor.
    """
    frames = [
        {
            'kind': frame.kind,
            'rect': None if frame.rect is None else list(frame.rect),
            'projection': frame.projection,
            'sharex': frame.sharex,
            'sharey': frame.sharey,
            'verbs': list(frame.verbs),
            'affordances': list(frame.affordances),
        }
        for frame in canvas.frames
    ]
    return {'schema': SCHEMA, 'frames': frames}


class SceneRenderer:
    """The recording canvas: the frames a producer creates; :func:`scene` reads them as the figure's data.

    EXAMPLE (a transport that hands a client the figure instead of drawing it)::

        canvas = SceneRenderer()
        describe(canvas)              # the same callable an mpl or bokeh canvas takes
        document = scene(canvas)      # plain data; json.dumps(document) is the wire form
    """

    def __init__(self) -> None:
        """Build an empty canvas."""
        self._frames: list[SceneFrame | SceneFrame3D] = []

    def frame(
        self,
        *,
        rect: Rect | None = None,
        projection: str | None = None,
        sharex: Frame | None = None,
        sharey: Frame | None = None,
    ) -> SceneFrame:
        """Create a recording frame, placed by the shared rule, and return it.

        A shared axis is recorded as the INDEX of the frame it is shared with, so a client rebuilds the link
        without object identity.
        """
        placement = _place(rect=rect, projection=projection, sharex=sharex, sharey=sharey)
        frame = SceneFrame(
            rect=placement.rect,
            projection=placement.projection,
            sharex=self._index(sharex),
            sharey=self._index(sharey),
        )
        self._frames.append(frame)
        return frame

    def frame_3d(self, *, rect: Rect | None = None) -> SceneFrame3D:
        """Create a recording 3D frame, placed by the shared rule, and return it."""
        placement = _place_3d(rect=rect)
        frame = SceneFrame3D(rect=placement.rect, projection=placement.projection)
        self._frames.append(frame)
        return frame

    @property
    def frames(self) -> tuple[SceneFrame | SceneFrame3D, ...]:
        """Every frame this canvas holds, in creation order."""
        return tuple(self._frames)

    def save(self, path: Path | str) -> Path | None:
        """Write the scene as UTF-8 JSON to *path* and return where it went."""
        target = Path(path)
        target.write_text(json.dumps(scene(self), allow_nan=False), encoding='utf-8')
        return target

    def show(self, *, interactive: bool = True) -> None:
        """Accepted and ignored: a scene is shown by the client that replays it."""

    def close(self) -> None:
        """Accepted and ignored, because nothing was opened."""

    def _index(self, shared: Frame | None) -> int | None:
        if shared is None:
            return None
        return next(index for index, frame in enumerate(self._frames) if frame is shared)
