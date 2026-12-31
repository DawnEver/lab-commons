"""THE RECORDING ADAPTER -- a figure as DATA: every verb a producer called, in order, as one JSON-able document.

WHY AN ADAPTER AND NOT A NEW VOCABULARY. A producer already declares its figure once, against the
:class:`~lab_commons.viz.Figure` / :class:`~lab_commons.viz.Frame` / :class:`~lab_commons.viz.Frame3D`
protocols, and the entry point picks what that declaration becomes: a file or a window (``mpl``),
nothing (:class:`~lab_commons.viz.NullRenderer`). A client that draws for itself -- a web canvas, a
phone, an agent host -- needs the SAME declaration as data it can carry over a wire, and a second description
format beside the protocols would be one figure with two spellings. So this adapter implements the protocols and
RECORDS: each verb call becomes ``{verb, arguments}`` on its frame, and :func:`scene` returns the
whole canvas as plain ``dict`` / ``list`` / ``str`` / number values.

WHAT A SCENE IS (schema 2, PROPOSED; the viz owner rules the words)::

    {"schema": 2,
     "frame_axis": {"type": "FrameAxis", "name": "t", "quantity": "time", "values": <array>} | null,
     "page": [width, height] | null,
     "arrays": {"<sha256>": {"dtype": "float32" | "float64" | "uint32" | "uint16" | "uint8" | "int32" | "int64",
                             "shape": [...], "data": "<base64, little-endian, C order>",
                             "scale": s, "offset": o,          # uint16 only: value = q * s + o, 65535 = non-finite
                             "levels": ["<sha256>", ...]},      # coarser levels of detail, finer first; optional
                ...},
     "frames": [{"kind": "plane" | "space", "rect": [l, b, w, h] | null, "projection": "...",
                 "unit": "mm" | null,                         # a space frame only: its three coordinates' one unit
                 "sharex": <frame index> | null, "sharey": <frame index> | null,
                 "verbs": [{"verb": "draw_line", "arguments": {"series": {"type": "Series", ...}}}, ...],
                 "affordances": [{"kind": "pickable" | "handle" | "port",
                                  "item": {"verb": <index into verbs>, "element": <index into its sequence> | null},
                                  "key": "<producer's opaque string>", ...}, ...]}]}

TYPED, CONTENT-ADDRESSED ARRAYS. Every NumPy array (and every :class:`~lab_commons.viz.DisplayArray`) is
recorded ONCE in ``arrays`` under the SHA-256 of its record and referenced where it was passed as
``{"array": "<sha256>"}``, so a transport may ship the table apart from the scene and a client caches by hash.
Floats go as the renderer's ``floats`` (``float32`` for display by default, ``float64`` to keep them exact),
non-negative integers as ``uint32`` (indices), other integers as ``int32`` or ``int64``, booleans and image bytes
as ``uint8``; a :class:`~lab_commons.viz.DisplayArray` names its own dtype -- ``uint16`` quantizes over the
finite range -- and its coarser ``levels``. A non-finite float stays NaN/inf in the binary data. Python lists
stay inline JSON lists.

THE FRAME AXIS. ``set_frame_axis`` declares the axis the figure runs over; a value that is a
:class:`~lab_commons.viz.PerFrame` is recorded ``{"type": "PerFrame", "arrays": [<array>, ...]}``, one per axis
value, and :func:`scene` refuses one whose count is not the axis's. New verbs: ``draw_mesh_field``
(:class:`~lab_commons.viz.MeshField`), ``draw_image`` (:class:`~lab_commons.viz.Image`, the over-budget
fallback, its bytes an array and ``full`` the reference that loads the data), ``draw_grid_contours``
(:class:`~lab_commons.viz.GridContours`, isolines of a regular-grid field) and, in space, ``draw_colorbar``
beside meshes that carry ``values``.

THE PAGE (PROPOSED). ``page`` is the ``[width, height]`` (inches) a figure stated with ``set_page``, or ``null``:
the client then chooses.

MESH LEVELS (PROPOSED). A coarser MESH changes its points, triangles and values together, which an array's
``levels`` (each keeping every index of one array) cannot say. A :class:`~lab_commons.viz.Mesh` and a
:class:`~lab_commons.viz.MeshField` carry ``levels``, finer first, recorded on the primitive as
``"levels": [{"type": "MeshLevel", "points": <array>, "triangles": <array>, "values": <array> | <PerFrame> | null},
...]`` through the same array table -- a primitive like any other, so a reader decodes it by its type. ``values``
sit where the parent's ``at`` says, and are ``null`` exactly when the parent has none. A client picks a level by
screen-space triangle density and fetches its arrays on demand; the drawing adapters ignore levels and draw full
resolution.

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

TEXT BY ID. Every primitive that carries a ``label`` (``Series``, ``Bars``, ``Patch``, ``Circle``, ``Segment``,
``Mesh``, ``Scale``) also carries ``label_id``: a translation id, or ``null``. A client that renders text in its
reader's language shows the text its own table holds for the id and falls back to ``label``; the drawing adapters
draw ``label`` and ignore the id. A ``Label`` (whose text is ``text``) carries ``label_id`` too, the id of the
name it states, with ``value`` and ``unit``: a client with the id shows ``<its name> = <value> <unit>``, the value
in its reader's number format, and falls back to ``text``. ``set_title`` carries ``label_id`` for a title that is one
name, and ``lines`` for one that is more: each a ``TitleLine`` with its ``text`` and, where it is a template, the
``label_id`` of that and its ``values`` by name, which the client fills into the template its own table holds.

LAYERS BY ID. ``draw_circles``, ``draw_segments`` and ``draw_labels`` record ``layer``: a word of
:mod:`lab_commons.viz.layers` (``data/layers.toml``) naming what the verb's items show, or ``null``. A client
lists and names a layer by it, in its reader's language through :func:`~lab_commons.viz.layers.layer_name`.

BODIES IN SPACE (PROPOSED). What a client needs to work with them, and what an older scene lacks: a key that is not
there reads as ``null``.

* A space frame carries ``unit``, the unit its three coordinates are in, spelled as an axis label ends in it
  (``"mm"`` of ``"x (mm)"``); ``null`` where none was stated, and the axis labels are then the only place that may
  tell. A plane frame has no such key: its axes are often of two quantities, and each says its own in its label.
* A ``Mesh`` carries ``groups``, ``{"role": "cap", "phase": "A"}``: the groups the body is of, each under what it
  groups by, or ``null``. The words are the producer's.
* ``set_view`` carries ``name`` and ``label_id``, both ``null`` for a view without a name. A frame may hold several
  ``set_view``: the LAST is the one the figure opens on, and each with a ``name`` is a view a reader goes back to.

EQUAL BODIES ARE SENT ONCE (PROPOSED). A ``Mesh`` carries ``placement``, three rows ``[r, r, r, t]`` or ``null``: point
``p`` of ``vertices``, and of every level's ``points``, stands at ``R p + t`` in the frame. It is written as numbers in
the mesh itself, exact, never as an array reference and never quantized. ``R`` is a rotation without mirror or scale,
so a normal turns by ``R`` alone. A shape at a thousand places is a thousand ``Mesh`` with one ``vertices`` and one
``faces`` hash between them, because equal arrays are one entry of the table: a client that meets the same hashes again
draws one more instance, and each occurrence is picked, colored, named and grouped as itself. ``values`` are the
occurrence's own. A handle's ``axis`` stays in the frame's coordinates.

A primitive is ``{"type": <its class name>, <its fields>}``; a non-finite Python float is ``null``, because JSON
has no spelling for it. Arguments are keyed by PARAMETER NAME, so a verb called positionally and the same
verb called by keyword record identically.

PLACEMENT IS RESOLVED BY THE SHARED RULE (:func:`~lab_commons.viz._placement._place`, ``_place_3d``), exactly as
the drawing adapters and the null renderer do: a description matplotlib would refuse is refused here identically,
and a twin's inherited rect is the one a drawing adapter would use.

WHAT THIS MODULE IS NOT: a renderer of pictures, a store (the array table travels in the document; splitting it
into objects is the transport's), a level-of-detail builder (coarser levels are the producer's), or a reader --
replaying a scene on a canvas is the client's adapter, which lives with the client.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import numpy as np

from lab_commons.viz import _affordances, layers
from lab_commons.viz._affordances import Axis, Bounds
from lab_commons.viz._arrays import DisplayArray, FrameAxis, PerFrame
from lab_commons.viz._placement import _page, _place, _place_3d
from lab_commons.viz._text import TitleLine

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
        GridContours,
        Image,
        Label,
        Mesh,
        MeshField,
        Patch,
        Samples,
        Scale,
        Segment,
        Series,
        Ticks,
        Vectors,
    )
    from lab_commons.viz._placement import Rect

__all__ = ['SCHEMA', 'SceneFrame', 'SceneFrame3D', 'SceneRenderer', 'decoded', 'scene']

#: The version of the scene document; a client refuses one it does not know.
SCHEMA: Final = 2
#: The two frame kinds a scene holds, by the protocol each implements.
_PLANE: Final = 'plane'
_SPACE: Final = 'space'


#: The uint16 code a quantized array keeps for a non-finite value.
_NONFINITE: Final = 65535
_UINT32: Final = 2**32
#: What a scene may send every float array as: display precision, exact, or quantized.
_FLOATS: Final = ('float32', 'float64', 'uint16')
_INT32: Final = 2**31


class _Arrays:
    """The scene's array table: every array once, under the SHA-256 of its record, in its display dtype."""

    def __init__(self, floats: str) -> None:
        self.floats = floats
        self.records: dict[str, dict[str, Any]] = {}

    def encoded(self, value: object) -> Any:  # noqa: ANN401 -- JSON
        """*value* as plain JSON-able data: a primitive by its fields, an array by reference into the table.

        An array OBJECT that *value* holds many times (one shape at many places) is read once; between two calls its
        owner may write into it, so nothing is remembered beyond one.
        """
        return self._plain(value, {})

    def _plain(self, value: object, known: dict[int, dict[str, str]]) -> object:  # noqa: PLR0911 -- one per kind
        """*value* as :meth:`encoded` says; *known* holds the reference of each array object met so far, by identity."""
        if isinstance(value, np.ndarray) and value.dtype.kind not in 'biuf':
            return self._plain(value.tolist(), known)
        if isinstance(value, (DisplayArray, np.ndarray)):
            if id(value) not in known:
                known[id(value)] = self._array(value)
            return dict(known[id(value)])
        if isinstance(value, bytes):
            return self._referenced(np.frombuffer(value, dtype=np.uint8), 'uint8', ())
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            fields = {field.name: self._plain(getattr(value, field.name), known) for field in dataclasses.fields(value)}
            return {'type': type(value).__name__, **fields}
        if isinstance(value, np.generic):
            return self._plain(value.item(), known)
        if isinstance(value, float):
            return value if math.isfinite(value) else None
        if isinstance(value, (list, tuple)):
            return [self._plain(item, known) for item in value]  # pyright: ignore[reportUnknownVariableType]
        if isinstance(value, Mapping):
            return {str(key): self._plain(item, known) for key, item in value.items()}  # pyright: ignore[reportUnknownVariableType]
        return value.as_posix() if isinstance(value, Path) else value

    def _array(self, value: DisplayArray | np.ndarray) -> dict[str, str]:
        if isinstance(value, DisplayArray):
            return self._referenced(np.asarray(value.data), value.dtype, value.levels)
        return self._referenced(value, None, ())

    def _referenced(self, array: np.ndarray, dtype: str | None, levels: Sequence[object]) -> dict[str, str]:
        record = _typed(array, dtype or self._default(array))
        if levels:
            record['levels'] = [self._referenced(np.asarray(level), dtype, ())['array'] for level in levels]
        digest = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
        self.records[digest] = record
        return {'array': digest}

    def _default(self, array: np.ndarray) -> str:
        if array.dtype.kind == 'f':
            return self.floats
        if array.dtype.kind == 'b':
            return 'uint8'
        if array.size == 0 or (array.min() >= 0 and array.max() < _UINT32):
            return 'uint32'
        return 'int32' if array.min() >= -_INT32 and array.max() < _INT32 else 'int64'


def _typed(array: np.ndarray, dtype: str) -> dict[str, Any]:
    """*array* as a record of *dtype*: little-endian bytes in base64, and a quantized one's scale and offset."""
    record: dict[str, Any] = {'dtype': dtype, 'shape': list(array.shape)}
    if dtype == 'uint16':
        values = np.asarray(array, dtype=float)
        finite = np.isfinite(values)
        low = float(values[finite].min()) if finite.any() else 0.0
        high = float(values[finite].max()) if finite.any() else 0.0
        step = (high - low) / (_NONFINITE - 1) if high > low else 1.0
        codes = np.where(finite, np.round((np.where(finite, values, low) - low) / step), _NONFINITE)
        record |= {'scale': step, 'offset': low}
        array = codes
    elif dtype == 'uint32' and array.size and (array.min() < 0 or array.max() >= _UINT32):
        msg = f'an array sent as uint32 holds values in [0, 2**32); this one spans [{array.min()}, {array.max()}]'
        raise ValueError(msg)
    raw = np.ascontiguousarray(array, dtype=np.dtype(dtype).newbyteorder('<')).tobytes()
    record['data'] = base64.b64encode(raw).decode('ascii')
    return record


class _Recording:
    """One coordinate system's record: where it sits, what it shares, and every verb called on it, in order."""

    def __init__(
        self,
        *,
        rect: Rect | None,
        projection: str,
        arrays: _Arrays,
        sharex: int | None = None,
        sharey: int | None = None,
    ) -> None:
        self.rect = rect
        self._arrays = arrays
        self.projection = projection
        self.sharex = sharex
        self.sharey = sharey
        self.verbs: list[dict[str, Any]] = []
        self.affordances: list[dict[str, Any]] = []
        self.drawn: list[dict[str, object]] = []

    def _record(self, verb: str, **arguments: object) -> None:
        self.drawn.append(arguments if verb.startswith('draw_') else {})
        self.verbs.append({'verb': verb, 'arguments': self._arrays.encoded(arguments)})

    def _annotate(self, affordance: dict[str, object]) -> None:
        """Record *affordance* with its item resolved to WHERE it was drawn, refusing an item never drawn here."""
        item = affordance['item']
        for index, arguments in enumerate(self.drawn):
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

    def set_title(self, text: str, *, label_id: str | None = None, lines: Sequence[TitleLine] = ()) -> None:
        """Record ``set_title``; nothing is drawn."""
        self._record('set_title', text=text, label_id=label_id, lines=lines)

    def set_xlabel(self, text: str, *, label_id: str | None = None) -> None:
        """Record ``set_xlabel``; nothing is drawn."""
        self._record('set_xlabel', text=text, label_id=label_id)

    def set_ylabel(self, text: str, *, label_id: str | None = None) -> None:
        """Record ``set_ylabel``; nothing is drawn."""
        self._record('set_ylabel', text=text, label_id=label_id)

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

    def draw_circles(self, circles: Sequence[Circle], *, layer: str | None = None) -> None:
        """Record ``draw_circles`` with its *layer*, refused outside the vocabulary; nothing is drawn."""
        self._record('draw_circles', circles=circles, layer=layers.checked(layer))

    def draw_segments(self, segments: Sequence[Segment], *, layer: str | None = None) -> None:
        """Record ``draw_segments`` with its *layer*, refused outside the vocabulary; nothing is drawn."""
        self._record('draw_segments', segments=segments, layer=layers.checked(layer))

    def draw_labels(self, labels: Sequence[Label], *, layer: str | None = None) -> None:
        """Record ``draw_labels`` with its *layer*, refused outside the vocabulary; nothing is drawn."""
        self._record('draw_labels', labels=labels, layer=layers.checked(layer))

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

    def draw_grid_contours(self, contours: GridContours) -> None:
        """Record ``draw_grid_contours``; nothing is drawn."""
        self._record('draw_grid_contours', contours=contours)

    def draw_vectors(self, vectors: Vectors) -> None:
        """Record ``draw_vectors``; nothing is drawn."""
        self._record('draw_vectors', vectors=vectors)

    def draw_mesh_field(self, field: MeshField) -> None:
        """Record ``draw_mesh_field``; nothing is drawn."""
        self._record('draw_mesh_field', field=field)

    def draw_image(self, image: Image) -> None:
        """Record ``draw_image``; nothing is drawn."""
        self._record('draw_image', image=image)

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

    def __init__(self, *, rect: Rect | None, projection: str, arrays: _Arrays, unit: str | None = None) -> None:
        """Record in *arrays*, with the unit the three coordinates are in."""
        super().__init__(rect=rect, projection=projection, arrays=arrays)
        self.unit = unit

    def set_title(self, text: str, *, label_id: str | None = None, lines: Sequence[TitleLine] = ()) -> None:
        """Record ``set_title``; nothing is drawn."""
        self._record('set_title', text=text, label_id=label_id, lines=lines)

    def set_xlabel(self, text: str, *, label_id: str | None = None) -> None:
        """Record ``set_xlabel``; nothing is drawn."""
        self._record('set_xlabel', text=text, label_id=label_id)

    def set_ylabel(self, text: str, *, label_id: str | None = None) -> None:
        """Record ``set_ylabel``; nothing is drawn."""
        self._record('set_ylabel', text=text, label_id=label_id)

    def set_zlabel(self, text: str, *, label_id: str | None = None) -> None:
        """Record ``set_zlabel``; nothing is drawn."""
        self._record('set_zlabel', text=text, label_id=label_id)

    def set_limits(
        self,
        *,
        x: tuple[float, float] | None = None,
        y: tuple[float, float] | None = None,
        z: tuple[float, float] | None = None,
    ) -> None:
        """Record ``set_limits``; nothing is drawn."""
        self._record('set_limits', x=x, y=y, z=z)

    def set_view(self, *, elev: float, azim: float, name: str | None = None, label_id: str | None = None) -> None:
        """Record ``set_view``; nothing is drawn."""
        self._record('set_view', elev=elev, azim=azim, name=name, label_id=label_id)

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
            **({'unit': frame.unit} if isinstance(frame, SceneFrame3D) else {}),
            'sharex': frame.sharex,
            'sharey': frame.sharey,
            'verbs': list(frame.verbs),
            'affordances': list(frame.affordances),
        }
        for frame in canvas.frames
    ]
    axis = canvas.frame_axis
    for frame in canvas.frames:
        for arguments in frame.drawn:
            _check_frames(arguments, axis)
    return {
        'schema': SCHEMA,
        'frame_axis': None if axis is None else canvas.arrays.encoded(axis),
        'page': None if canvas.page is None else list(canvas.page),
        'arrays': dict(canvas.arrays.records),
        'frames': frames,
    }


def decoded(document: dict[str, Any], reference: dict[str, str]) -> np.ndarray:
    """The array *reference* (``{"array": <sha256>}``) names in *document*'s table, as its display values.

    A quantized ``uint16`` array comes back as floats (``q * scale + offset``, 65535 as NaN); any other as its dtype.
    """
    record = document['arrays'][reference['array']]
    raw = np.frombuffer(base64.b64decode(record['data']), dtype=np.dtype(record['dtype']).newbyteorder('<'))
    values = raw.reshape(record['shape'])
    if record['dtype'] != 'uint16':
        return values
    return np.where(values == _NONFINITE, np.nan, values * record['scale'] + record['offset'])


def _check_frames(value: object, axis: FrameAxis | None) -> None:
    """Refuse a :class:`PerFrame` anywhere in *value* whose count is not *axis*'s, or that has no axis."""
    if isinstance(value, PerFrame):
        if axis is None:
            msg = 'a PerFrame value runs over the frame axis, and none is declared: set_frame_axis(FrameAxis(...))'
            raise ValueError(msg)
        if len(value) != len(axis):
            msg = f'a PerFrame holds {len(value)} arrays and the frame axis {axis.name!r} has {len(axis)} values'
            raise ValueError(msg)
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        for field in dataclasses.fields(value):
            _check_frames(getattr(value, field.name), axis)
    elif isinstance(value, (list, tuple)):
        for item in value:  # pyright: ignore[reportUnknownVariableType]
            _check_frames(item, axis)
    elif isinstance(value, Mapping):
        for item in value.values():  # pyright: ignore[reportUnknownVariableType]
            _check_frames(item, axis)


class SceneRenderer:
    """The recording canvas: the frames a producer creates; :func:`scene` reads them as the figure's data.

    EXAMPLE (a transport that hands a client the figure instead of drawing it)::

        canvas = SceneRenderer()
        describe(canvas)              # the same callable an mpl canvas takes
        document = scene(canvas)      # plain data; json.dumps(document) is the wire form
    """

    def __init__(self, *, floats: str = 'float32') -> None:
        """Build an empty canvas; float arrays go as *floats*: ``'float32'`` (display), ``'float64'``, ``'uint16'``."""
        if floats not in _FLOATS:
            msg = f'a scene sends floats as one of {", ".join(_FLOATS)}; got {floats!r}'
            raise ValueError(msg)
        self._frames: list[SceneFrame | SceneFrame3D] = []
        self.arrays = _Arrays(floats)
        self.frame_axis: FrameAxis | None = None
        self.page: tuple[float, float] | None = None

    def set_frame_axis(self, axis: FrameAxis) -> None:
        """Record the axis the figure's frames run over; :func:`scene` checks every PerFrame against it."""
        self.frame_axis = axis

    def set_page(self, *, width: float, height: float) -> None:
        """Record the size (inches) the figure states; a client lays its frames out in that proportion."""
        self.page = _page(width, height)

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
            arrays=self.arrays,
            sharex=self._index(sharex),
            sharey=self._index(sharey),
        )
        self._frames.append(frame)
        return frame

    def frame_3d(self, *, rect: Rect | None = None, unit: str | None = None) -> SceneFrame3D:
        """Create a recording 3D frame in *unit*, placed by the shared rule, and return it."""
        placement = _place_3d(rect=rect)
        frame = SceneFrame3D(rect=placement.rect, projection=placement.projection, arrays=self.arrays, unit=unit)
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
