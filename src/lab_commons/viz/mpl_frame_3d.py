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

THE BODIES ARE NOT DRAWN BY MATPLOTLIB, BECAUSE IT CANNOT. It sorts faces by one depth each and paints them back to
front, so of two bodies that cross, or of a slender one beside a large one, the wrong one covers the other. What this
frame draws is collected in ONE artist, :class:`DepthPicture`, which asks the depth raster
(:mod:`lab_commons.viz.depth`) for a picture at the moment and in the resolution the figure is drawn, through the
camera of the axes as they then stand. The axes, their labels, the title, the legend and the color bar stay
matplotlib's, so in an SVG or a PDF they are text and the picture lies among them as an image.

THE EYE IS FAR AWAY: the frame opens with parallel sight lines, where equal lengths along one direction are drawn
equal. ``frame.axes.set_proj_type('persp')`` asks matplotlib for a near one, and the bodies follow.

WHAT IS SHARED WITH THE PLANE FRAME, AND IT IS THE THINGS A SECOND COPY WOULD DRIFT ON: the canvas's
palette cursor (:func:`lab_commons.viz.mpl_frame._next_color`) and the display policy the canvas
owns. What differs is the verbs, and only they are written here.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace

import matplotlib as mpl
import numpy as np
from matplotlib.artist import Artist
from matplotlib.axes import Axes
from matplotlib.backend_bases import RendererBase
from matplotlib.colors import Normalize, to_rgb
from matplotlib.lines import Line2D
from matplotlib.markers import MarkerStyle
from matplotlib.patches import Patch
from matplotlib.path import Path
from mpl_toolkits.mplot3d import Axes3D  # noqa: F401 -- importing it is what registers the projection

from lab_commons.viz import Colorbar, Mesh, Rect, Scale, Series, Style, TitleLine, _affordances
from lab_commons.viz._affordances import Axis, Bounds
from lab_commons.viz._arrays import frame_count
from lab_commons.viz.depth import Camera, Shading, Stamp, Stroke, Surface, render
from lab_commons.viz.mpl_frame import Animations, _colorbar, _colormap, _next_color

__all__ = ['DepthPicture', 'MplFrame3D', 'leave_room']

#: The dash patterns this library states in its own settings, by the vocabulary's line styles.
_DASHES = {'--': 'dashed', '-.': 'dashdot', ':': 'dotted'}

#: Where the legend of a 3D frame stands. This library's own choice ('best') tries every place against every point
#: drawn, which on a large model did not end within minutes.
_LEGEND_PLACE = 'upper right'


#: The room for the z axis's numbers and label between a 3D frame and its color bar, as a share of the frame's width.
_BAR_ROOM = 0.16


#: How a picture is made while the axes are being turned: so many times fewer pixels each way, one sample in each, flat
#: faces, and none of what is found from a pixel's neighbors.
_COARSE = 2
_TURNING = {'supersample': 1, 'crease': 0.0, 'outline': 0.0, 'occlusion': 0.0}


class DepthPicture(Artist):
    """Everything one 3D frame draws, as one artist: the depth raster's picture of it, made when the figure is drawn.

    Attributes:
        surfaces: the bodies, in the order they were drawn.
        strokes: the traces, likewise.
        stamps: the marker clouds, likewise.
        shading: how the bodies are shaded, outlined and smoothed; replace it to draw them otherwise.

    """

    def __init__(self) -> None:
        """Hold nothing yet."""
        super().__init__()
        self.surfaces: list[Surface] = []
        self.strokes: list[Stroke] = []
        self.stamps: list[Stamp] = []
        self.shading = Shading()
        self._made: tuple[object, np.ndarray] | None = None
        self._coarse = False
        self.set_zorder(2)  # over the panes and the grid, under a text this library draws

    def recolor(self, index: int, values: np.ndarray) -> None:
        """Color surface *index* by *values* from now on: the next frame of an animation."""
        self.surfaces[index] = replace(self.surfaces[index], values=values)
        self._made = None

    def camera(self, dots: float) -> Camera:
        """The axes' own camera as it stands, on a picture of *dots* pixels per unit of the canvas."""
        axes = self.axes
        matrix = axes.get_proj()
        page = axes.transData.get_affine().get_matrix()
        box = axes.bbox
        size = max(1, round(box.width * dots)), max(1, round(box.height * dots))
        across, up = dots * page[0, 0], dots * page[1, 1]
        parallel = not matrix[3, :3].any()
        focal = 2.0 if parallel else _focal(matrix)
        toward = -matrix[2, :3] / focal if parallel else -matrix[3, :3]
        return Camera(
            matrix=np.stack(
                [
                    across * matrix[0] + dots * (page[0, 2] - box.x0) * matrix[3],
                    -up * matrix[1] + dots * (box.y1 - page[1, 2]) * matrix[3],
                    across * matrix[2] * (1.0 if parallel else focal**2),
                    matrix[3],
                ]
            ),
            view=np.stack([matrix[0, :3] / focal, matrix[1, :3] / focal, toward]),
            size=size,
        )

    def draw(self, renderer: RendererBase) -> None:
        """Put the picture where the axes are, in the resolution *renderer* gives a picture.

        A tight save draws a figure twice, once to measure it: the picture is kept for as long as nothing it is made
        of has changed. While a mouse button turns the axes the picture is a coarse one, and :meth:`settle` asks for
        the whole one when it is let go.
        """
        if not self.get_visible() or not (self.surfaces or self.strokes or self.stamps):
            return
        dots = renderer.get_image_magnification()
        self._coarse = bool(getattr(self.axes, 'button_pressed', None))
        shading = replace(self.shading, **_TURNING) if self._coarse else self.shading
        full = self.camera(dots)
        camera = self.camera(dots / _COARSE) if self._coarse else full
        dpi = self.get_figure(root=True).dpi * dots
        drawn = (*map(id, self.surfaces), *map(id, self.strokes), *map(id, self.stamps))
        made = camera.matrix.round(6).tobytes(), camera.size, dpi, shading, drawn
        if self._made is None or self._made[0] != made:
            picture = render(
                self.surfaces,
                camera,
                strokes=self.strokes,
                stamps=self.stamps,
                shading=shading,
                dpi=dpi / (_COARSE if self._coarse else 1),
            )
            if self._coarse:
                (width, height), (columns, rows) = full.size, camera.size
                picture = picture[np.arange(height) * rows // height][:, np.arange(width) * columns // width]
            self._made = made, picture
        graphics = renderer.new_gc()
        self._set_gc_clip(graphics)
        # this library draws a picture from its last row up
        renderer.draw_image(graphics, self.axes.bbox.x0, self.axes.bbox.y0, self._made[1][::-1])
        graphics.restore()
        self.stale = False

    def settle(self, event: object) -> None:
        """Draw the whole picture again when the button that turned the axes is let go."""
        del event  # which button, and where, makes no difference
        if self._coarse:
            self.get_figure(root=True).canvas.draw_idle()


def _focal(matrix: np.ndarray) -> float:
    """The focal length in a near camera's *matrix*: the scale at which its three directions stand square again."""
    pairs = [(0, 1), (1, 2), (2, 0)]
    page = np.array([matrix[0, a] * matrix[0, b] + matrix[1, a] * matrix[1, b] for a, b in pairs])
    away = np.array([matrix[3, a] * matrix[3, b] for a, b in pairs])
    square = float(away @ away)
    return 1.0 if square == 0.0 else float(np.sqrt(max(-(page @ away) / square, 0.0))) or 1.0


def leave_room(axes: Axes, points: float) -> None:
    """Set the numbers and the labels of a 3D *axes* *points* further off than this library does.

    It draws a tick as a share of the axes and sets its number a fixed length away, so on a large page the tick runs
    into the number.
    """
    for axis in (axes.xaxis, axes.yaxis, axes.zaxis):
        axis.set_tick_params(pad=mpl.rcParams['xtick.major.pad'] + points)
        axis.labelpad = mpl.rcParams['axes.labelpad'] + 2.0 * points


class MplFrame3D:
    """One 3D coordinate system on a matplotlib canvas: an ``Axes3D`` and the verbs that draw in space.

    Attributes:
        axes: the matplotlib ``Axes3D`` itself — the adapter's own escape hatch, for the one call the
            vocabulary does not carry yet (a texture, a shading, a text pinned to the axes).
        picture: the one artist everything drawn here goes into; its ``shading`` is this adapter's own setting of how
            bodies look.
        rect: where this frame sits on the canvas, ``(left, bottom, width, height)`` in fractions —
            or ``None`` when the producer left the placement to the canvas (see
            :meth:`~lab_commons.viz.mpl.MplRenderer.frame_3d`).
        projection: this frame's coordinate system, ``'3d'`` — the name a plane
            :class:`~lab_commons.viz.Frame` is never built in.
        unit: the unit of the three coordinates as the producer stated it, or ``None``; not drawn.

    """

    def __init__(
        self,
        *,
        axes: Axes,
        rect: Rect | None,
        projection: str,
        unit: str | None = None,
        style: Style,
        drawn: Iterator[int],
        animations: Animations,
    ) -> None:
        """Bind a 3D axes to the canvas's style, palette cursor and animation registry."""
        self.axes = axes
        self.rect = rect
        self.projection = projection
        self.unit = unit
        self._style = style
        self._drawn = drawn
        self._animations = animations
        axes.set_proj_type('ortho')
        self.picture = DepthPicture()
        axes.add_artist(self.picture)
        axes.get_figure(root=True).canvas.mpl_connect('button_release_event', self.picture.settle)
        self._legend: list[Artist] = []
        self._reached = False

    def set_title(self, text: str, *, label_id: str | None = None, lines: Sequence[TitleLine] = ()) -> None:
        """Set this frame's title."""
        del label_id, lines  # what a client translates; this renderer draws *text*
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

    def set_view(self, *, elev: float, azim: float, name: str | None = None, label_id: str | None = None) -> None:
        """Point the camera: elevation above the xy plane and azimuth around it, in degrees; the last call holds."""
        del name, label_id  # what a client goes back to a view by; a picture has the one it was drawn from
        self.axes.view_init(elev=elev, azim=azim)

    def set_box_aspect(self, aspect: tuple[float, float, float]) -> None:
        """Draw one x, y and z unit in the ratio *aspect* — the page's proportions, not the data's."""
        self.axes.set_box_aspect(aspect)

    def legend(self, *, on: bool = True) -> None:
        """Show the legend of everything labeled on this frame at its upper right, or remove it."""
        existing = self.axes.get_legend()
        if on:
            others, _ = self.axes.get_legend_handles_labels()
            self.axes.legend(handles=[*self._legend, *others], loc=_LEGEND_PLACE)
        elif existing is not None:
            existing.remove()

    def draw_lines(self, lines: Sequence[Series]) -> None:
        """Draw *lines* as ONE group — one legend row, the traces colored apart.

        THE LABEL IS THE GROUP'S, WHICH IS WHY THE CALL AGREES ON ONE: a group carries a single legend entry, so two
        labels in one call could only be drawn by dropping one -- refused here rather than resolved silently, and the
        remedy is one call per group.

        A TRACE IS HIDDEN BY WHAT STANDS BEFORE IT and shows whole on the surface it runs over.
        """
        labels = {line.label for line in lines if line.label is not None}
        if len(labels) > 1:
            msg = (
                f'a set of traces drawn as one artist is ONE legend row, and these carry {sorted(labels)}: '
                'draw one call per group, or label them all the same'
            )
            raise ValueError(msg)
        points = [self._space(line) for line in lines]
        colors = [_next_color(self._drawn, self._style, line.color) for line in lines]
        for line, path, color in zip(lines, points, colors, strict=True):
            width = self._width(line.width)
            self.picture.strokes.append(
                Stroke(path, to_rgb(color), width=width, alpha=line.alpha, dash=_dash(line.style, width))
            )
        self._reach(points)
        if labels:
            first = lines[0]
            row = Line2D(
                [], [], color=colors[0], linestyle=first.style, linewidth=self._width(first.width), alpha=first.alpha
            )
            self._entitle(row, labels.pop())

    def draw_markers(self, series: Series) -> None:
        """Draw *series* as symbols at its points in space, facing the page, each hidden by what stands before it.

        ``size`` IS A LENGTH, in points, and this library's own marker size is where none is given.
        """
        points = self._space(series)
        color = _next_color(self._drawn, self._style, series.color)
        size = mpl.rcParams['lines.markersize'] if series.size is None else float(series.size)
        marker = MarkerStyle(series.marker or 'o')
        shape, reach = _symbol(marker, size, mpl.rcParams['lines.linewidth'])
        self.picture.stamps.append(Stamp(points, to_rgb(color), shape=shape, reach=reach, alpha=series.alpha))
        self._reach([points])
        if series.label is not None:
            row = Line2D([], [], color=color, linestyle='none', marker=marker, markersize=size, alpha=series.alpha)
            self._entitle(row, series.label)

    def draw_meshes(self, meshes: Sequence[Mesh]) -> None:
        """Draw *meshes* as surfaces, each pixel showing the body nearest to it whatever the order they come in.

        FACES THAT MEET GENTLY READ AS ONE CURVED SURFACE and faces that meet at a crease keep it. A body of one color
        is shaded by a light from the upper left; one colored by its values is shaded faintly, so that a color can be
        found on its bar. A transparent body is laid over what is behind it, pixel by pixel from far to near.

        AN UNCOLORED MESH IS AN UNFILLED ONE, the same statement :class:`~lab_commons.viz.Patch`
        makes: with an edge color it is a wireframe, and with neither it draws nothing — state one of the two.
        """
        for mesh in meshes:
            surface = _surface(mesh)
            self.picture.surfaces.append(surface)
            self._reach([surface.vertices])
            count = frame_count(mesh.values)
            if count is not None:
                index = len(self.picture.surfaces) - 1
                self._animations.append(
                    (count, lambda k, index=index, mesh=mesh: self.picture.recolor(index, mesh.values_at(k)))
                )
            if mesh.label is not None:
                # a surface colored by values is told by the middle of its scale
                fill = mesh.color if mesh.values is None else _colormap(mesh.scale or Scale())(0.5)
                row = Patch(facecolor=fill or 'none', edgecolor=mesh.edgecolor or 'none', alpha=mesh.alpha)
                self._entitle(row, mesh.label)

    def draw_colorbar(self, bar: Colorbar) -> None:
        """Draw *bar* beside this frame -- the plane frame's rule, :func:`~lab_commons.viz.mpl_frame._colorbar`.

        A space axis writes its numbers and its label beside its box, so the bar stands further off.
        """
        _colorbar(self.axes, bar, pad=_BAR_ROOM)

    def _entitle(self, row: Artist, label: str) -> None:
        """Keep *row* as the legend's sign for *label*."""
        row.set_label(label)
        self._legend.append(row)

    def _reach(self, clouds: Sequence[np.ndarray]) -> None:
        """Widen the axes to hold *clouds*, where no limit was stated."""
        known = [cloud[np.isfinite(cloud).all(axis=1)] for cloud in clouds]
        ends = [end for cloud in known if len(cloud) for end in (cloud.min(axis=0), cloud.max(axis=0))]
        if not ends:
            return
        x, y, z = np.asarray(ends).T
        self.axes.auto_scale_xyz(x, y, z, had_data=self._reached)
        self._reached = True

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


def _surface(mesh: Mesh) -> Surface:
    """*mesh* as the raster takes it, its values those of the first frame."""
    vertices, faces = mesh.indexed()
    edge = None if mesh.edgecolor is None else to_rgb(mesh.edgecolor)
    width = mpl.rcParams['patch.linewidth']
    surface = Surface(vertices, faces, alpha=mesh.alpha, edge=edge, edge_width=width, at_node=mesh.at == 'node')
    if mesh.values is None:
        return replace(surface, color=None if mesh.color is None else to_rgb(mesh.color))
    scale = mesh.scale or Scale()
    values = mesh.values_at(0)
    known = values[np.isfinite(values)]
    low, high = (known.min(), known.max()) if known.size else (0.0, 1.0)
    norm = Normalize(low if scale.vmin is None else scale.vmin, high if scale.vmax is None else scale.vmax)
    colormap = _colormap(scale)
    return replace(surface, values=values, colors=lambda array: colormap(np.asarray(norm(array)))[:, :3])


def _dash(style: str, width: float) -> tuple[float, tuple[float, ...]] | None:
    """The dashes of a line of *style* and *width*, as this library's settings state them; none for an unbroken one."""
    name = _DASHES.get(style, style)
    if name not in _DASHES.values():
        return None
    scale = width if mpl.rcParams['lines.scale_dashes'] else 1.0
    return 0.0, tuple(scale * length for length in mpl.rcParams[f'lines.{name}_pattern'])


def _symbol(marker: MarkerStyle, size: float, line: float) -> tuple[Callable[[np.ndarray], np.ndarray], float]:
    """*marker* at *size* points as the offsets it covers, and how far it reaches: its fill and a line about it."""
    path = marker.get_path().transformed(marker.get_transform().frozen().scale(size))
    outlines = path.to_polygons(closed_only=False)
    fill = [Path(outline) for outline in outlines] if marker.is_filled() else []
    start = np.concatenate([outline[:-1] for outline in outlines])
    run = np.concatenate([np.diff(outline, axis=0) for outline in outlines])
    length = np.maximum(np.einsum('ij,ij->i', run, run), 1e-12)

    def covers(points: np.ndarray) -> np.ndarray:
        offset = points[:, None] - start[None]
        share = np.clip(np.einsum('ijk,jk->ij', offset, run) / length, 0.0, 1.0)
        away = np.linalg.norm(offset - share[..., None] * run, axis=2).min(axis=1)
        covered = away <= line / 2.0
        for area in fill:
            covered |= area.contains_points(points)
        return covered

    corners = np.concatenate(outlines)
    return covers, float(np.hypot(*corners.T).max()) + line / 2.0
