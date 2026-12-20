"""The matplotlib 3D frame — ONE coordinate system with a third axis, on an ``MplRenderer``.

WHY THIS IS A MODULE OF ITS OWN, and it is the band's seam rather than a taste: the plane frame
(:mod:`lab_commons.viz.mpl_frame`) is at the repo's module-size band, and this is a second frame
CLASS on the same canvas rather than more verbs on the first — the joint the tier already names is
"one coordinate system per class", so the file follows the concept.

THE IMPORT AT THE TOP OF THIS MODULE IS ALSO WHAT REGISTERS THE PROJECTION. ``mpl_toolkits.mplot3d``
is the module that teaches matplotlib the name ``'3d'``; importing its collection classes here means
the canvas can ask for that projection from the moment ``lab_commons.viz.mpl`` is imported, and there
is no second place to forget it. It ships WITH matplotlib, so it is not a dependency of its own —
which is why this tier's 3D support costs no new one.

WHAT IS SHARED WITH THE PLANE FRAME, AND IT IS THE THINGS A SECOND COPY WOULD DRIFT ON: the canvas's
palette cursor (:func:`lab_commons.viz.mpl_frame._next_color`) and the display policy the canvas
owns. What differs is the verbs, and only they are written here.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence

import matplotlib as mpl
import numpy as np
from matplotlib.axes import Axes
from mpl_toolkits.mplot3d.art3d import Line3DCollection, Poly3DCollection

from lab_commons.viz import Colorbar, Mesh, Rect, Scale, Series, Style, _affordances
from lab_commons.viz._affordances import Axis, Bounds
from lab_commons.viz._arrays import frame_count
from lab_commons.viz.mpl_frame import Animations, _colorbar, _colormap, _next_color

__all__ = ['MplFrame3D']


class MplFrame3D:
    """One 3D coordinate system on a matplotlib canvas: an ``Axes3D`` and the verbs that draw in space.

    Attributes:
        axes: the matplotlib ``Axes3D`` itself — the adapter's own escape hatch, for the one call the
            vocabulary does not carry yet (a texture, a shading, a text pinned to the axes).
        rect: where this frame sits on the canvas, ``(left, bottom, width, height)`` in fractions —
            or ``None`` when the producer left the placement to the canvas (see
            :meth:`~lab_commons.viz.mpl.MplRenderer.frame_3d`).
        projection: this frame's coordinate system, ``'3d'`` — the name a plane
            :class:`~lab_commons.viz.Frame` is never built in.

    """

    def __init__(
        self,
        *,
        axes: Axes,
        rect: Rect | None,
        projection: str,
        style: Style,
        drawn: Iterator[int],
        animations: Animations,
    ) -> None:
        """Bind a 3D axes to the canvas's style, palette cursor and animation registry."""
        self.axes = axes
        self.rect = rect
        self.projection = projection
        self._style = style
        self._drawn = drawn
        self._animations = animations

    def set_title(self, text: str, *, label_id: str | None = None) -> None:
        """Set this frame's title."""
        del label_id  # a translation id is a client's; this renderer draws *text*
        self.axes.set_title(text)

    def set_xlabel(self, text: str, *, label_id: str | None = None) -> None:
        """Set the x axis's label."""
        del label_id  # a translation id is a client's; this renderer draws *text*
        self.axes.set_xlabel(text)

    def set_ylabel(self, text: str, *, label_id: str | None = None) -> None:
        """Set the y axis's label."""
        del label_id  # a translation id is a client's; this renderer draws *text*
        self.axes.set_ylabel(text)

    def set_zlabel(self, text: str, *, label_id: str | None = None) -> None:
        """Set the z axis's label — the axis a plane frame has no counterpart for."""
        del label_id  # a translation id is a client's; this renderer draws *text*
        self.axes.set_zlabel(text)

    def set_limits(
        self,
        *,
        x: tuple[float, float] | None = None,
        y: tuple[float, float] | None = None,
        z: tuple[float, float] | None = None,
    ) -> None:
        """Fix the axis limits; a pair given high-to-low inverts that axis, which matplotlib honors."""
        if x is not None:
            self.axes.set_xlim(x)
        if y is not None:
            self.axes.set_ylim(y)
        if z is not None:
            self.axes.set_zlim(z)

    def set_view(self, *, elev: float, azim: float) -> None:
        """Point the camera: elevation above the xy plane and azimuth around it, both in degrees."""
        self.axes.view_init(elev=elev, azim=azim)

    def set_box_aspect(self, aspect: tuple[float, float, float]) -> None:
        """Draw one x, y and z unit in the ratio *aspect* — the page's proportions, not the data's."""
        self.axes.set_box_aspect(aspect)

    def legend(self, *, on: bool = True) -> None:
        """Show the legend of everything labeled on this frame, or remove it."""
        existing = self.axes.get_legend()
        if on:
            self.axes.legend()
        elif existing is not None:
            existing.remove()

    def draw_lines(self, lines: Sequence[Series]) -> None:
        """Draw *lines* as ONE collection — one artist, one legend row, the traces colored apart.

        THE LABEL IS THE GROUP'S, WHICH IS WHY THE CALL AGREES ON ONE: a collection carries a single
        legend entry, so two labels in one call could only be drawn by dropping one -- refused here
        rather than resolved silently, and the remedy is one call per group.

        ``Line3DCollection`` TAKES A POLYLINE PER MEMBER, so each :class:`Series` reaches it as its
        own point path rather than as segment pairs: the collection is a drawing of the same traces
        the plane frame's ``plot`` draws, in one artist.
        """
        labels = {line.label for line in lines if line.label is not None}
        if len(labels) > 1:
            msg = (
                f'a set of traces drawn as one artist is ONE legend row, and these carry {sorted(labels)}: '
                'draw one call per group, or label them all the same'
            )
            raise ValueError(msg)
        collection = Line3DCollection(
            [self._space(line) for line in lines],
            colors=[_next_color(self._drawn, self._style, line.color) for line in lines],
            linewidths=[self._width(line.width) for line in lines],
            linestyles=[line.style for line in lines],
            alpha=[line.alpha for line in lines],
        )
        if labels:
            collection.set_label(labels.pop())
        self.axes.add_collection3d(collection)

    def draw_markers(self, series: Series) -> None:
        """Draw *series* as symbols at its points in space — a cloud is one artist already.

        ``size`` IS A LENGTH HERE AND AN AREA THERE, the same conversion the plane frame's
        :meth:`~lab_commons.viz.Frame.draw_samples` makes: this library's ``scatter(s=...)`` takes a
        marker's area in points squared, and the vocabulary states a length.
        """
        points = self._space(series)
        self.axes.scatter(
            points[:, 0],
            points[:, 1],
            points[:, 2],
            color=_next_color(self._drawn, self._style, series.color),
            marker=series.marker or 'o',
            s=None if series.size is None else float(series.size) ** 2,
            label=series.label,
            alpha=series.alpha,
        )

    def draw_meshes(self, meshes: Sequence[Mesh]) -> None:
        """Draw *meshes* as surfaces — a body each, its faces resolved by the primitive.

        EACH MESH IS ITS OWN ARTIST, because each has its own vertex set and its own color, and this
        library sorts a collection's faces by depth within it: merging two bodies into one collection
        would let the sort decide which of them is in front.

        AN UNCOLORED MESH IS AN UNFILLED ONE, the same statement :class:`~lab_commons.viz.Patch`
        makes: this library reads a ``None`` face color as "no fill", so a mesh with neither a color
        nor an edge color is a wireframe with no wires — state one of the two.
        """
        for mesh in meshes:
            collection = Poly3DCollection(
                mesh.polygons(),
                facecolors=mesh.color,
                edgecolors=mesh.edgecolor,
                alpha=mesh.alpha,
            )
            if mesh.values is not None:
                self._color_by_values(collection, mesh)
            if mesh.label is not None:
                collection.set_label(mesh.label)
            self.axes.add_collection3d(collection)

    def draw_colorbar(self, bar: Colorbar) -> None:
        """Draw *bar* beside this frame -- the plane frame's rule, :func:`~lab_commons.viz.mpl_frame._colorbar`."""
        _colorbar(self.axes, bar)

    def _color_by_values(self, collection: Poly3DCollection, mesh: Mesh) -> None:
        """Color *collection*'s faces by *mesh*'s values through its scale, and step them through the frames.

        THE SURFACE FIELD IS PER FACE HERE: this library colors a 3D polygon collection face by face, so a
        per-vertex value is drawn as its face's corner mean (:meth:`~lab_commons.viz.Mesh.face_values`).
        """
        scale = Scale() if mesh.scale is None else mesh.scale
        collection.set_cmap(_colormap(scale))
        collection.set_array(mesh.face_values(0))
        collection.set_clim(scale.vmin, scale.vmax)
        count = frame_count(mesh.values)
        if count is not None:
            self._animations.append((count, lambda k: collection.set_array(mesh.face_values(k))))

    def _space(self, series: Series) -> np.ndarray:
        """*series* as ``(k, 3)`` points — and a trace with no ``z`` is REFUSED, never drawn at zero.

        THE OTHER HALF OF THE ARITY CONTRACT :func:`lab_commons.viz.mpl_frame._plane` enforces for the
        plane frame: between them, a trace cannot be drawn on the wrong one of the two, and the
        refusal names the canvas verb that builds the frame it belongs on.
        """
        if series.z is None:
            msg = (
                'this frame draws in space and the Series it was handed carries no z: drawing it at z = 0 '
                'would be a coordinate nobody stated. A trace in the plane belongs on a plane frame: '
                'figure.frame()'
            )
            raise ValueError(msg)
        return np.column_stack(
            [np.asarray(series.x, dtype=float), np.asarray(series.y, dtype=float), np.asarray(series.z, dtype=float)]
        )

    def _width(self, width: float | None) -> float:
        """*width*, or this library's own line width — a collection has no per-artist default to take."""
        return mpl.rcParams['lines.linewidth'] if width is None else width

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
