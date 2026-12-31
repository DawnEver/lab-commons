"""THE 3D PROTOCOL — a third coordinate system, and the one shape only it draws.

WHY 3D IS NOT A THIRD ``projection`` ON :class:`~lab_commons.viz.Frame`. A protocol is a promise about
verbs, and the two arities make OPPOSITE promises: a 3D frame HAS verbs a plane frame does not (a
camera, a box aspect, a third axis label) and LACKS verbs it has (bars, circles, a raster grid, a
field, a quiver, ticks). Folding them into one type would leave half of every verb table refusing per
call, and ``isinstance(frame, Frame)`` — which this tier says is "a question with an answer instead of
an assumption" — would answer "of some arity". So the two are TWO protocols, a 3D frame is asked for
by NAME (:meth:`~lab_commons.viz.Figure.frame_3d`), and ``frame(projection='3d')`` is REFUSED with
that name as its remedy.

WHAT IS REUSED RATHER THAN DUPLICATED. A trace in space is a :class:`~lab_commons.viz.Series`
carrying a ``z``: matplotlib itself spells the two as one method (``plot(x, y)`` and
``plot(x, y, z)``), the fields a curve carries (color, width, dash, label, alpha) are the same
fields, and a second dataclass holding them would be one idea with two spellings — the duplication
this whole tier exists to remove. The rank is not silent either way: a plane frame REFUSES a trace
that carries a z, and a 3D frame refuses one that does not, so neither arity can quietly drop a
coordinate.

THE ONE SHAPE NOTHING ELSE HOLDS IS THE CONNECTED SURFACE. A :class:`~lab_commons.viz.Patch` is ONE
polygon whose boundary a producer already knows; a :class:`Mesh` is a vertex set AND the faces that
INDEX it, which is the shape a meshing layer holds (n vertices, m triangles) and what a solver hands
over. Repeated per face it would be several times the memory to say the same thing, and turning a
mesh into a polygon soup to describe a picture is the producer doing the adapter's job.

WHAT THIS MODULE IS NOT: a place to BUILD geometry. Sweeping a circle along a centreline — the tube
one consumer's 3D backend computes — is a surface GENERATOR, and nothing here draws one: a generator
belongs with the geometry it generates (a mesh layer), and what reaches a frame is the
:class:`Mesh` it produced.

A SHAPE THAT STANDS AT MANY PLACES IS ONE ARRAY AND MANY MESHES, each with a ``placement`` of its own. The occurrence
stays a :class:`Mesh`, so it keeps its color, its label, its groups, its values and its pick key like any other body,
and nothing that takes a mesh learns a second kind of thing. What is shared is the array it points to.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

import numpy as np
from numpy.typing import ArrayLike

from lab_commons.viz import _affordances
from lab_commons.viz._affordances import Axis, Bounds
from lab_commons.viz._arrays import MeshLevel, PerFrame, at_frame, check_levels
from lab_commons.viz._placement import Rect
from lab_commons.viz._text import TitleLine

if TYPE_CHECKING:  # a type-only import: the vocabulary imports THIS module, and a cycle is not a type
    from collections.abc import Mapping, Sequence

    from lab_commons.viz import Colorbar, Scale, Series

#: The three axes a :class:`Mesh` has, BY NAME — so the rank check in :meth:`Mesh.indexed` compares
#: against names rather than a literal, and the refusal can say what a vertex is a point IN.
_AXES: Final = ('x', 'y', 'z')

#: The two axes a mesh's VERTEX TABLE has, BY NAME for the same reason: one row per point, one
#: column per coordinate of it.
_VERTEX_AXES: Final = ('point', 'coordinate')

#: The two axes a mesh's CONNECTIVITY has, BY NAME for the same reason: one row per face, one column
#: per corner of it. A face list of any other rank has no corners to resolve.
_FACE_AXES: Final = ('face', 'corner')

#: The shape of a placement: one row per axis of the frame, a rotation's three columns and then the shift.
_PLACEMENT: Final = (3, 4)

#: How far a placement's rotation may be from one: a matrix that went through ``float32`` is within it.
_RIGID: Final = 1e-6


@dataclass(frozen=True)
class Mesh:
    """A surface in space: a vertex set and the faces that INDEX it — a tessellated body, a plate.

    WHY THIS IS NOT A LIST OF :class:`~lab_commons.viz.Patch`, and the difference is connectivity
    rather than shape. A patch is one polygon that CARRIES its own vertices; a mesh's faces SHARE
    theirs, and that sharing is how the data arrives (a meshing layer holds n vertices and m index
    triples, a tetrahedral cell is four shared corners). Exploding it back into a polygon soup would
    be the producer reshaping a mesh into a picture, and for a tessellated body it is several times
    the memory to say the same thing.

    Attributes:
        vertices: the shared points, shape ``(n, 3)``.
        faces: the connectivity, shape ``(m, k)`` — one row per face, each row an index per corner
            (``k`` is 3 for a triangle, 4 for the quads a swept body makes). An index names a row of
            *vertices*, so a mesh is one vertex set however many faces touch each of them.
        color: the face color, or ``None`` for an UNFILLED surface — the same statement
            :class:`~lab_commons.viz.Patch` makes with its own ``color``, so a mesh with no color
            and no edge color is a wireframe with no wires and a producer states one of the two.
        edgecolor: the color of the face outlines, or ``None`` for none.
        label: the legend entry; a mesh with no label is not legended.
        alpha: opacity, ``1.0`` for opaque — a set of bodies is read through itself.
        values: PROPOSED (scene schema 2) -- a SURFACE FIELD: a value per vertex or per face (as *at*
            says) colored through *scale* instead of one *color*; a :class:`~lab_commons.viz.PerFrame`
            of such arrays runs over the canvas's frames. ``None`` for a plain surface.
        at: ``'node'`` or ``'face'``, where *values* sit. A per-vertex value is interpolated over
            each face, and is the mean of its corners where a library colors only faces.
        scale: what the color means, when *values* is given; its bar is :meth:`Frame3D.draw_colorbar`.
        levels: PROPOSED (scene schema 2) -- coarser TRIANGULATED versions of the whole surface, finer first,
            each a :class:`~lab_commons.viz.MeshLevel` with ``(n, 3)`` points and values at *at* exactly when the
            mesh has values; a client draws one while zoomed out or orbiting. A drawing adapter ignores them.
        label_id: a translation id naming *label* for a client that renders text in its reader's
            language, or ``None``; *label* stays the text a drawing adapter draws, so the id only ADDS.
        groups: PROPOSED -- the groups the body is of, each under what it groups by: ``{'role': 'cap', 'phase':
            'A'}``. A client lists, hides and looks through bodies by them; the words are the producer's. A
            drawing adapter ignores them.
        placement: PROPOSED -- where the shape stands, ``(3, 4)`` rows ``[R | t]``: a point ``p`` of *vertices*, or of
            a level, is at ``R p + t`` in the frame. ``R`` is a rotation and ``t`` a shift in the frame's unit.
            ``None`` for vertices that are in the frame's coordinates already. Kept as plain numbers. Give every
            occurrence of a shape THE SAME arrays and its own placement, and a scene holds the shape once::

                bar = Mesh(vertices, faces, color='#cc7744')
                frame.draw_meshes([replace(bar, placement=p, label=f'bar {n}') for n, p in enumerate(places)])

            A mirror is refused: it turns every face inside out, which a client that draws all the occurrences of
            a shape at once cannot turn back for some of them. The mirrored shape is a second shape.

    """

    vertices: ArrayLike
    faces: ArrayLike
    color: str | None = None
    edgecolor: str | None = None
    label: str | None = None
    alpha: float = 1.0
    values: ArrayLike | PerFrame | None = None
    at: str = 'node'
    scale: Scale | None = None
    levels: tuple[MeshLevel, ...] = ()
    label_id: str | None = None
    groups: Mapping[str, str] | None = None
    placement: ArrayLike | None = None

    def __post_init__(self) -> None:
        """Refuse a field that also names one color, a location a mesh has not, a level unlike it, a place not rigid."""
        if self.placement is not None:
            object.__setattr__(self, 'placement', _rigid(self.placement))
        if self.values is not None and self.color is not None:
            msg = 'a Mesh colored by its values takes no color as well -- pass one of values or color'
            raise ValueError(msg)
        if self.at not in ('node', 'face'):
            msg = f"a Mesh's values sit at 'node' or 'face'; got {self.at!r}"
            raise ValueError(msg)
        check_levels(self.levels, dimensions=3, at=self.at, valued=self.values is not None)

    def values_at(self, index: int = 0) -> np.ndarray:
        """Frame *index*'s values as numbers, one per vertex or per face as *at* says."""
        if self.values is None:
            msg = 'this Mesh carries no values to color its faces by'
            raise ValueError(msg)
        values = np.asarray(at_frame(self.values, index), dtype=float)
        expected = len(np.asarray(self.faces)) if self.at == 'face' else len(np.asarray(self.vertices))
        if values.size != expected:
            msg = f'a Mesh with values at {self.at!r} carries {expected} per frame; frame {index} has {values.size}'
            raise ValueError(msg)
        return values.reshape(-1)

    def face_values(self, index: int = 0) -> np.ndarray:
        """Frame *index*'s values, one per face: a per-face array as is, a per-vertex one as each face's mean."""
        values = self.values_at(index)
        return values if self.at == 'face' else values[np.asarray(self.faces, dtype=int)].mean(axis=1)

    def placed(self, points: ArrayLike) -> np.ndarray:
        """*points* of this mesh's own, its vertices or a level's, where they stand in the frame."""
        own = np.asarray(points, dtype=float)
        if self.placement is None:
            return own
        table = np.asarray(self.placement)
        return own @ table[:, :3].T + table[:, 3]

    def indexed(self) -> tuple[np.ndarray, np.ndarray]:
        """The points WHERE THEY STAND and the faces that index them, as arrays -- THE ONE PLACE THE TWO ARE READ.

        Raises:
            ValueError: when the vertices are not ``(n, 3)``, or the faces are not ``(m, k)`` — a
                mesh of another rank has no surface to draw, and the refusal names the shape that
                does rather than failing inside a library.

        """
        vertices = np.asarray(self.vertices, dtype=float)
        if vertices.ndim != len(_VERTEX_AXES) or vertices.shape[1] != len(_AXES):
            msg = (
                f'a Mesh is points in space -- (n, {len(_AXES)}) vertices; got {vertices.shape}. A '
                f'triangulation in the plane is a Field or a Samples, and one polygon is a Patch'
            )
            raise ValueError(msg)
        faces = np.asarray(self.faces, dtype=int)
        if faces.ndim != len(_FACE_AXES):
            msg = (
                f'a Mesh indexes its faces one row per face and one column per corner -- '
                f'{" x ".join(_FACE_AXES)}; got {faces.shape}'
            )
            raise ValueError(msg)
        return self.placed(vertices), faces

    def polygons(self) -> np.ndarray:
        """The faces as point lists, shape ``(m, k, 3)``, for a drawing that takes each face by itself."""
        vertices, faces = self.indexed()
        return vertices[faces]


def _rigid(placement: ArrayLike) -> tuple[tuple[float, ...], ...]:
    """*placement* as rows of plain numbers, refusing what is no rotation and shift."""
    table = np.asarray(placement, dtype=float)
    if table.shape != _PLACEMENT or not np.isfinite(table).all():
        msg = (
            f'a placement is {_PLACEMENT} finite numbers, a rotation and in the last column a shift; got '
            f'{table.shape if table.shape != _PLACEMENT else "a number that is not finite"}. Of a (4, 4) matrix pass '
            'its first three rows'
        )
        raise ValueError(msg)
    turn = table[:, :3]
    if np.abs(turn @ turn.T - np.eye(len(turn))).max() > _RIGID:
        msg = 'a placement turns and shifts, and this one scales or shears: write the vertices at the size they have'
        raise ValueError(msg)
    if np.linalg.det(turn) < 0.0:
        msg = (
            'a placement turns and shifts, and this one mirrors, which turns every face inside out: draw the mirrored '
            'shape as a shape of its own, its vertices mirrored and the corners of each face listed the other way round'
        )
        raise ValueError(msg)
    return tuple(tuple(row) for row in table.tolist())


@runtime_checkable
class Frame3D(Protocol):
    """ONE 3D COORDINATE SYSTEM ON A CANVAS: a camera, three axes, and the verbs that draw in space.

    THE VERBS ARE ITS OWN, and the pair of them with :class:`~lab_commons.viz.Frame` is what makes
    this a second protocol rather than a third projection: everything a plane frame draws as a shape
    — a bar, a circle, a filled region, a raster, a contour — has no drawing here, and everything
    here (a camera, a box aspect, a surface) has none there.

    THE TWO AXIS VERBS THAT ARE NOT SHARED ARE THE CAMERA AND THE BOX: ``set_view`` points the view
    and ``set_box_aspect`` says how long each axis is drawn, and a 3D figure that states neither is
    read off the library's own default angle — which is a figure, but not a described one.

    Attributes:
        rect: where this frame sits on the canvas, ``(left, bottom, width, height)`` in canvas
            fractions — or ``None`` when the producer left the placement to the canvas, exactly as
            :attr:`~lab_commons.viz.Frame.rect` means it.
        projection: this frame's coordinate system — ``'3d'``, the one a
            :class:`~lab_commons.viz.Frame` is never built in and ``frame()`` refuses by name.
        unit: the one unit all three coordinates are in, as :meth:`~lab_commons.viz.Figure.frame_3d` was told it, or
            ``None``.

    """

    rect: Rect | None
    projection: str
    unit: str | None

    def set_title(self, text: str, *, label_id: str | None = None, lines: Sequence[TitleLine] = ()) -> None:
        """Set the panel's title."""

    def set_xlabel(self, text: str, *, label_id: str | None = None) -> None:
        """Set the x axis's label."""

    def set_ylabel(self, text: str, *, label_id: str | None = None) -> None:
        """Set the y axis's label."""

    def set_zlabel(self, text: str, *, label_id: str | None = None) -> None:
        """Set the z axis's label — the one axis a plane frame does not have."""

    def set_limits(
        self,
        *,
        x: tuple[float, float] | None = None,
        y: tuple[float, float] | None = None,
        z: tuple[float, float] | None = None,
    ) -> None:
        """Fix the axis limits; a pair given high-to-low INVERTS that axis — one more axis, same verb."""

    def set_view(self, *, elev: float, azim: float, name: str | None = None, label_id: str | None = None) -> None:
        """Point the camera: *elev* above the xy plane and *azim* around it, both in degrees.

        THE LAST CALL IS THE VIEW THE FIGURE OPENS ON. A call with a *name* also keeps its view, PROPOSED, for a
        client whose reader turns the bodies and goes back to a view by that name; *label_id* is a translation id
        naming *name*, as on every axis label. A drawing adapter shows the last view and ignores the names.
        """

    def set_box_aspect(self, aspect: tuple[float, float, float]) -> None:
        """Draw the axes in the ratio *aspect* — the length of one x, y and z unit on the page."""

    def legend(self, *, on: bool = True) -> None:
        """Show or hide the legend of everything labeled so far."""

    def draw_lines(self, lines: Sequence[Series]) -> None:
        """Draw *lines* as ONE set of traces — each a :class:`~lab_commons.viz.Series` with a z.

        THE CALL IS THE GROUP, AND ONE ARTIST DRAWS IT. A collection is what makes a figure of many
        conductors cheap (one artist rather than one per trace, measured at ~4x the draw time for
        200 of them), and it is why this verb is the collection where :meth:`~lab_commons.viz.Frame.draw_line`
        is the single trace: a set of traces drawn as ONE artist is ONE legend row, so the lines of
        one call share their label — a producer drawing two groups makes two calls.

        A line that carries no ``z`` is REFUSED rather than drawn at zero: a plane trace on this frame
        would be a coordinate nobody stated.
        """

    def draw_markers(self, series: Series) -> None:
        """Draw *series* as symbols at its points in space — the cloud, which is one artist already."""

    def draw_meshes(self, meshes: Sequence[Mesh]) -> None:
        """Draw *meshes* as surfaces — each its own body, with its own vertices and faces."""

    def draw_colorbar(self, bar: Colorbar) -> None:
        """PROPOSED. Draw *bar*, the color bar of the surface fields this frame drew -- the plane frame's verb."""

    def pickable(self, item: object, key: str) -> None:
        """PROPOSED. A client may pick *item* -- a primitive a draw verb of this frame drew; a pick yields *key*."""

    def handle(
        self, item: object, key: str, *, axis: Axis, bounds: Bounds, quantity: str, step: float | None = None
    ) -> None:
        """PROPOSED. A client may drag *item* along *axis* within *bounds*; a drag yields ``(key, value)``.

        *axis* is ``'x'``, ``'y'``, ``'xy'`` or a unit vector; the client previews locally and commits once,
        on release. The rule is :func:`lab_commons.viz._affordances.handle`'s, shared by every adapter.
        """

    def port(self, item: object, key: str, *, kind: str) -> None:
        """PROPOSED. *item* is a connection end of producer-chosen *kind*; two ports connect into ``(key_a, key_b)``."""


class NullFrame3D:
    """A 3D coordinate system that accepts every verb and draws nothing — what the default hands back.

    TOTAL BY CONSTRUCTION, for the reason :class:`~lab_commons.viz.NullFrame` gives: a producer
    declares its figure ONCE, unconditionally, and "does this box draw?" is answered by which canvas
    it built rather than by a branch at every drawing call. A batch that renders conductor previews
    must run on the box that has no plotting library at all.

    THE RECT, THE PROJECTION AND THE UNIT ARE KEPT and not the camera: what the production code asked for is
    the placement and the coordinate system, while a view and a box aspect are DRAWING decisions this
    class has nothing to resolve them for.
    """

    def __init__(self, *, rect: Rect | None, projection: str, unit: str | None = None) -> None:
        """Carry the placement and the coordinate system nothing is drawn on."""
        self.rect = rect
        self.projection = projection
        self.unit = unit

    def set_title(self, text: str, *, label_id: str | None = None, lines: Sequence[TitleLine] = ()) -> None:
        """Accepted and ignored."""

    def set_xlabel(self, text: str, *, label_id: str | None = None) -> None:
        """Accepted and ignored."""

    def set_ylabel(self, text: str, *, label_id: str | None = None) -> None:
        """Accepted and ignored."""

    def set_zlabel(self, text: str, *, label_id: str | None = None) -> None:
        """Accepted and ignored."""

    def set_limits(
        self,
        *,
        x: tuple[float, float] | None = None,
        y: tuple[float, float] | None = None,
        z: tuple[float, float] | None = None,
    ) -> None:
        """Accepted and ignored."""

    def set_view(self, *, elev: float, azim: float, name: str | None = None, label_id: str | None = None) -> None:
        """Accepted and ignored."""

    def set_box_aspect(self, aspect: tuple[float, float, float]) -> None:
        """Accepted and ignored."""

    def legend(self, *, on: bool = True) -> None:
        """Accepted and ignored."""

    def draw_lines(self, lines: Sequence[Series]) -> None:
        """Accepted and ignored."""

    def draw_markers(self, series: Series) -> None:
        """Accepted and ignored."""

    def draw_meshes(self, meshes: Sequence[Mesh]) -> None:
        """Accepted and ignored."""

    def draw_colorbar(self, bar: Colorbar) -> None:
        """Accepted and ignored."""

    def pickable(self, item: object, key: str) -> None:
        """Checked by the shared rule, then ignored: a picture has no hands."""
        _affordances.pickable(item, key)

    def handle(
        self, item: object, key: str, *, axis: Axis, bounds: Bounds, quantity: str, step: float | None = None
    ) -> None:
        """Checked by the shared rule, then ignored: a picture has no hands."""
        _affordances.handle(item, key, axis=axis, bounds=bounds, quantity=quantity, step=step, dimensions=3)

    def port(self, item: object, key: str, *, kind: str) -> None:
        """Checked by the shared rule, then ignored: a picture has no hands."""
        _affordances.port(item, key, kind=kind)
