"""The matplotlib frame — ONE coordinate system on an :class:`~lab_commons.viz.mpl.MplRenderer`.

WHY THE TWO HALVES ARE TWO MODULES. ``mpl.py`` is the canvas (the matplotlib ``Figure``, the style,
the palette cursor, the lifecycle, and the display policy) and this is the coordinate system (an
``Axes`` and every verb that draws on it). They are split because they are the two concepts the
tier was rebuilt around, and because the drawn half is the larger one: the band this repo holds its
modules to is a refactor signal, and the joint it asks for is the one the vocabulary already names.

THE VERBS MOVED RATHER THAN CHANGED. Every spelling and every primitive is the one the renderer
carried before the split — ``draw_line``, ``draw_field``, ``set_ticks`` and the rest — and the only
thing that changed is their owner: a drawing verb belongs to the axes it draws on, which is what
lets one canvas hold several of them.

A TWIN FRAME IS AN ``Axes.twinx()``. When a frame is created over another one sharing its x axis,
this module lets matplotlib build the twin (its own y axis on the right, an invisible x axis, a
transparent patch, the base's y ticks moved left) rather than assembling the same state by hand:
matplotlib's constrained-layout engine keeps a joined twin pair aligned, and a second ``add_axes``
at the same rect would drift apart from its base the moment the layout recomputed.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Iterator, Sequence

import matplotlib.image as mpimg
import numpy as np
from matplotlib.axes import Axes
from matplotlib.cm import ScalarMappable
from matplotlib.collections import PatchCollection
from matplotlib.colors import BoundaryNorm, ListedColormap, Normalize
from matplotlib.patches import Circle as CirclePatch
from matplotlib.patches import PathPatch
from matplotlib.path import Path

from lab_commons.viz import (
    Bars,
    Circle,
    Colorbar,
    Contours,
    Field,
    Grid,
    GridContours,
    Image,
    Label,
    MeshField,
    Patch,
    Rect,
    Samples,
    Scale,
    Segment,
    Series,
    Style,
    Ticks,
    TitleLine,
    Vectors,
    _affordances,
    layers,
)
from lab_commons.viz._affordances import Axis, Bounds
from lab_commons.viz._arrays import at_frame, frame_count

__all__ = ['MplFrame']


def _compound_path(rings: Sequence[np.ndarray]) -> Path:
    """Matplotlib's nonzero fill needs opposite winding for exterior and interior rings."""
    paths = []
    for index, ring in enumerate(rings):
        following = np.roll(ring, -1, axis=0)
        area = np.sum(ring[:, 0] * following[:, 1] - following[:, 0] * ring[:, 1])
        oriented = ring if (area > 0) == (index == 0) else ring[::-1]
        vertices = np.concatenate((oriented, oriented[:1]))
        codes = np.full(len(vertices), Path.LINETO, dtype=np.uint8)
        codes[0], codes[-1] = Path.MOVETO, Path.CLOSEPOLY
        paths.append(Path(vertices, codes))
    return Path.make_compound_path(*paths)


def _colormap(scale: Scale) -> ListedColormap:
    """*scale*'s colors as a matplotlib colormap -- read from the vocabulary's tables, never from matplotlib's own."""
    return ListedColormap(scale.colors(), name=scale.cmap)


#: The most triangles a map keeps as shapes in a vector file; past them it is one picture inside the file, at the
#: figure's resolution. Every triangle of a smooth map is a gradient of its own there: two hundred thousand of them
#: made a file of 413 MB that took two minutes to write.
_VECTOR_TRIANGLES = 5_000

#: The vocabulary gives a width in points; this library's quiver takes its shaft's in the unit it is told.
_POINTS_PER_INCH = 72.0


def _cut_ends(values: object, scale: Scale) -> str:
    """Which ends of *scale* the *values* pass, in matplotlib's words: the bar is drawn pointed at those.

    A pinned range narrower than the samples paints everything past it in the end color; a bar with a flat end would
    say that no sample is there.
    """
    held = np.asarray(values, dtype=float)
    held = held[np.isfinite(held)]
    below = scale.vmin is not None and held.size > 0 and bool(held.min() < scale.vmin)
    above = scale.vmax is not None and held.size > 0 and bool(held.max() > scale.vmax)
    return {(False, False): 'neither', (True, False): 'min', (False, True): 'max', (True, True): 'both'}[below, above]


def _next_color(drawn: Iterator[int], style: Style, explicit: str | None) -> str:
    """*explicit* when it is given, else the next palette entry — one slot per drawn artist.

    THE CURSOR IS THE CANVAS'S, shared with every other frame of it — one of them a 3D frame, which
    is why this is a FUNCTION here rather than a method of either frame class: a series on a second
    panel, on a twin axis or in space therefore takes the NEXT color rather than the same one, and
    two copies of this arithmetic would be a color rule that holds until one of them is edited.

    The cursor advances whether or not the caller named a color, so the n-th artist's palette
    position does not depend on which of its predecessors happened to name one: the same figure
    drawn twice takes the same colors.
    """
    index = next(drawn)
    return explicit if explicit is not None else style.color(index)


#: The canvas's animation registry: per animated artist, its frame count and the call that shows frame *k*.
type Animations = list[tuple[int, Callable[[int], None]]]


def _colorbar(axes: Axes, bar: Colorbar, *, pad: float = 0.05) -> None:
    """Draw *bar* beside *axes* -- the one color-bar rule of the plane and the 3D frame.

    THE RANGE IS THE BAR'S OWN AND MUST BE PINNED: :class:`~lab_commons.viz.Colorbar` says why a bar
    over nothing cannot derive one. A DISCRETE BAR SAMPLES ITS COLORS AT THE BAND CENTERS: the palette
    is quantized to one color per tick and the boundaries sit half a step outside the outermost ticks,
    so a tick's label names the band it is centered in.

    *pad* is the room between *axes* and the bar, as a share of the axes' width.
    """
    scale = bar.scale
    if scale.vmin is None or scale.vmax is None:
        msg = (
            f'draw_colorbar needs Scale(vmin=..., vmax=...) pinned; got {scale!r}. A bar the figure '
            'draws for itself has no samples to derive a range from'
        )
        raise ValueError(msg)
    if bar.ticks is None:
        mappable = ScalarMappable(cmap=_colormap(scale), norm=Normalize(vmin=scale.vmin, vmax=scale.vmax))
        mappable.set_array([])
        axes.figure.colorbar(mappable, ax=axes, pad=pad, label=scale.label)
        return
    edges, centers = bar.bands()
    cmap = ListedColormap(_colormap(scale)(np.linspace(0.0, 1.0, len(centers) + 2)[1:-1]))
    mappable = ScalarMappable(cmap=cmap, norm=BoundaryNorm(np.asarray(edges, dtype=float), cmap.N))
    mappable.set_array([])
    drawn = axes.figure.colorbar(mappable, ax=axes, pad=pad, ticks=centers, label=scale.label)
    if bar.tick_labels is not None:
        drawn.set_ticklabels([str(text) for text in bar.tick_labels])


def _plane(series: Series) -> None:
    """Refuse a trace that carries a ``z``: this frame draws in the plane, and a space curve is not.

    THE DEFECT THIS PREVENTS IS SILENT, which is why the check is here rather than left to the
    library: ``plot(x, y)`` would draw the trace's own projection onto the plane and drop the z
    without a word, so a figure that was described in space would come out as a picture that looks
    drawn and means something else.
    """
    if series.z is not None:
        msg = (
            'a Series carrying a z is a trace in space, and this frame has no third axis to draw it on: '
            'plot() would drop the coordinate. Ask the canvas for a 3D coordinate system instead: '
            'figure.frame_3d()'
        )
        raise ValueError(msg)


class MplFrame:
    """One coordinate system on a matplotlib figure: an ``Axes`` and every verb that draws on it.

    Attributes:
        axes: the matplotlib ``Axes`` itself -- the adapter's own escape hatch, for the one call the
            vocabulary does not carry yet.
        rect: where this frame sits on the canvas, ``(left, bottom, width, height)`` in fractions —
            or ``None`` when the producer left the placement to the canvas, which drew it as its own
            panel (see :meth:`~lab_commons.viz.mpl.MplRenderer.frame`).
        projection: this frame's coordinate system, one of ``lab_commons.viz.PROJECTIONS``.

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
        """Bind an axes to the canvas's style, palette cursor and animation registry."""
        self.axes = axes
        self.rect = rect
        self.projection = projection
        self._style = style
        self._drawn = drawn
        self._animations = animations

    def set_title(self, text: str, *, label_id: str | None = None, lines: Sequence[TitleLine] = ()) -> None:
        """Set this frame's title."""
        del label_id, lines  # what a client translates; this renderer draws *text*
        self.axes.set_title(text)

    def set_xlabel(self, text: str, *, label_id: str | None = None) -> None:
        """Set this frame's x axis label."""
        del label_id  # a translation id is a client's; this renderer draws *text*
        self.axes.set_xlabel(text)

    def set_ylabel(self, text: str, *, label_id: str | None = None) -> None:
        """Set this frame's y axis label."""
        del label_id  # a translation id is a client's; this renderer draws *text*
        self.axes.set_ylabel(text)

    def set_limits(self, *, x: tuple[float, float] | None = None, y: tuple[float, float] | None = None) -> None:
        """Fix the axis limits; a pair given high-to-low inverts that axis, which matplotlib honors."""
        if x is not None:
            self.axes.set_xlim(x)
        if y is not None:
            self.axes.set_ylim(y)

    def set_ticks(self, *, x: Ticks | None = None, y: Ticks | None = None) -> None:
        """Place the ticks of either axis at the positions a :class:`Ticks` names.

        THE LABELS ARE READ ON PRESENCE, NOT ON TRUTH: an empty sequence means "these positions and
        no text", which is what an under-labeled index axis asks for, and ``None`` means "number
        them". ``labels or None`` here would collapse the first into the second.
        """
        if x is not None:
            self.axes.set_xticks(np.asarray(x.positions, dtype=float))
            if x.labels is not None:
                self.axes.set_xticklabels([str(label) for label in x.labels])
        if y is not None:
            self.axes.set_yticks(np.asarray(y.positions, dtype=float))
            if y.labels is not None:
                self.axes.set_yticklabels([str(label) for label in y.labels])

    def set_equal_aspect(self, *, on: bool = True) -> None:
        """Draw one unit of x at the same size as one unit of y, so a shape keeps its shape."""
        self.axes.set_aspect('equal' if on else 'auto')

    def set_axis_off(self, *, off: bool = True) -> None:
        """Hide the axes, their ticks and their frame — a drawing, not a chart."""
        if off:
            self.axes.set_axis_off()
        else:
            self.axes.set_axis_on()

    def grid(self, *, on: bool = True) -> None:
        """Show or hide this frame's grid."""
        self.axes.grid(on)

    def legend(self, *, on: bool = True) -> None:
        """Show the legend of everything labeled on this frame, or remove it."""
        existing = self.axes.get_legend()
        if on:
            self.axes.legend()
        elif existing is not None:
            existing.remove()

    def draw_line(self, series: Series) -> None:
        """Draw *series* as a line, taking the next palette color when it names none."""
        _plane(series)
        (line,) = self.axes.plot(
            at_frame(series.x, 0),
            at_frame(series.y, 0),
            linestyle=series.style,
            linewidth=series.width,
            color=_next_color(self._drawn, self._style, series.color),
            label=series.label,
            alpha=series.alpha,
        )
        self._animate_series(line, series)

    def draw_markers(self, series: Series) -> None:
        """Draw *series* as symbols, with no connecting line."""
        _plane(series)
        (line,) = self.axes.plot(
            at_frame(series.x, 0),
            at_frame(series.y, 0),
            linestyle='none',
            marker=series.marker or 'o',
            markersize=series.size,
            color=_next_color(self._drawn, self._style, series.color),
            label=series.label,
            alpha=series.alpha,
        )
        self._animate_series(line, series)

    def _animate_series(self, line: object, series: Series) -> None:
        """Register *line* to step through *series*'s per-frame x and y, when it has any."""
        count = frame_count(series.x, series.y)
        if count is not None:
            self._animations.append(
                (count, lambda k: line.set_data(at_frame(series.x, k), at_frame(series.y, k)))  # pyright: ignore[reportAttributeAccessIssue]
            )

    def draw_bars(self, bars: Bars) -> None:
        """Draw *bars* as bars."""
        self.axes.bar(
            bars.x,
            bars.height,
            width=bars.width,
            color=_next_color(self._drawn, self._style, bars.color),
            label=bars.label,
            alpha=bars.alpha,
        )

    def draw_patches(self, parts: Sequence[Patch], scale: Scale | None = None) -> None:
        """Draw filled regions; *scale* colors them by value when the patches carry one.

        VALUE-COLORED AND NAME-COLORED ARE DIFFERENT FIGURES, not two spellings of one: a region
        carrying a ``value`` gets a colormap and a color bar (the region map), and a region carrying
        a ``color`` gets that color and a legend entry (the identity map).

        THE VALUE PATH TAKES ONE TRANSPARENCY FOR THE WHOLE MAP, which is what a region map has: the
        patches of one scale are one surface, and matplotlib colors them from the COLLECTION. A
        figure whose regions each need their own alpha is drawn with colors and not with values --
        and a description that asks for both at once is refused rather than silently flattened.
        """
        polygons = [PathPatch(_compound_path(part.rings())) for part in parts]
        values = [part.value for part in parts]
        if scale is not None and any(value is not None for value in values):
            alphas = {part.alpha for part in parts}
            if len(alphas) != 1:
                msg = f'a value-colored region map carries one transparency for its regions, not {sorted(alphas)}'
                raise ValueError(msg)
            collection = PatchCollection(
                polygons,
                cmap=_colormap(scale),
                norm=Normalize(vmin=scale.vmin, vmax=scale.vmax),
                alpha=parts[0].alpha,
            )
            carried = np.asarray([np.nan if value is None else value for value in values], dtype=float)
            collection.set_array(carried)
            self.axes.add_collection(collection)
            self.axes.autoscale_view()
            self.axes.figure.colorbar(collection, ax=self.axes, label=scale.label, extend=_cut_ends(carried, scale))
            return
        for polygon, part in zip(polygons, parts, strict=True):
            polygon.set_facecolor(part.color if part.color is not None else 'none')
            polygon.set_edgecolor(part.edgecolor if part.edgecolor is not None else 'none')
            polygon.set_alpha(part.alpha)
            if part.hatch is not None:
                polygon.set_hatch(part.hatch)
            if part.label is not None:
                polygon.set_label(part.label)
            self.axes.add_patch(polygon)

    def draw_circles(self, circles: Sequence[Circle], *, layer: str | None = None) -> None:
        """Draw circles; *layer* is checked and not drawn."""
        layers.checked(layer)
        for circle in circles:
            artist = CirclePatch(
                (circle.x, circle.y),
                circle.radius,
                facecolor=circle.color if circle.color is not None else 'none',
                edgecolor=circle.edgecolor if circle.edgecolor is not None else 'none',
            )
            if circle.label is not None:
                artist.set_label(circle.label)
            self.axes.add_patch(artist)

    def draw_segments(self, segments: Sequence[Segment], *, layer: str | None = None) -> None:
        """Draw straight segments, a head at the end point where asked for; *layer* is checked and not drawn."""
        layers.checked(layer)
        for segment in segments:
            color = _next_color(self._drawn, self._style, segment.color)
            if segment.arrow:
                self.axes.annotate(
                    '',
                    xy=(segment.x1, segment.y1),
                    xytext=(segment.x0, segment.y0),
                    arrowprops={
                        'arrowstyle': '-|>',
                        'color': color,
                        'linewidth': segment.width,
                        'linestyle': segment.style,
                        'alpha': segment.alpha,
                    },
                    label=segment.label,
                )
                # an annotation does not grow the data limits: an arrow-only frame (a phasor diagram) would keep its
                # default 0-1 view while its arrows run far outside, and a tight bounding box then spans them all
                self.axes.update_datalim(((segment.x0, segment.y0), (segment.x1, segment.y1)))
                self.axes.autoscale_view()
            else:
                self.axes.plot(
                    (segment.x0, segment.x1),
                    (segment.y0, segment.y1),
                    linestyle=segment.style,
                    linewidth=segment.width,
                    color=color,
                    label=segment.label,
                    alpha=segment.alpha,
                )

    def draw_labels(self, labels: Sequence[Label], *, layer: str | None = None) -> None:
        """Draw text at its anchor, on a chip of its own where one was asked for; *layer* is checked and not drawn."""
        layers.checked(layer)
        for label in labels:
            self.axes.text(
                label.x,
                label.y,
                label.text,
                color=label.color,
                fontsize=label.size,
                ha=label.halign,
                va=label.valign,
                rotation=label.rotation,
                rotation_mode='anchor',
                bbox={'boxstyle': 'round,pad=0.3', 'facecolor': 'white', 'alpha': 0.7} if label.box else None,
            )

    def draw_field(self, field: Field) -> None:
        """Draw a scalar over a CONTINUUM and its color scale — the field map.

        The samples go to a FILLED CONTOUR OVER A TRIANGULATION, which is the primitive that accepts
        a point set with no structure: a structured chart, a skewed one and an unstructured mesh all
        arrive here as coordinates and values, and nothing has to be reshaped to a rectangle the
        samples never had. THE SURFACE IS WHAT THE SHAPE ASKS FOR, and the other drawing of the same
        data — marks at the samples, colored by their values — is :class:`Samples`, which a
        producer asks for by name rather than getting it because a backend could not contour.
        """
        scale = Scale() if field.scale is None else field.scale
        artist = self.axes.tricontourf(
            np.asarray(field.x, dtype=float),
            np.asarray(field.y, dtype=float),
            np.asarray(field.values, dtype=float),
            cmap=_colormap(scale),
            vmin=scale.vmin,
            vmax=scale.vmax,
        )
        self.axes.figure.colorbar(artist, ax=self.axes, label=scale.label)

    def draw_grid(self, grid: Grid) -> None:
        """Draw a scalar on a rectilinear grid and its color scale — the maskable map.

        THE VOIDS ARE DRAWN AS NOTHING, which is the shape's subject rather than a detail: the cells
        arrive at the image masked (a masked array stays masked, a NaN is masked by the primitive),
        so the page shows through instead of a value the grid never had.

        THE ASPECT IS NOT THIS VERB'S TO SET. ``imshow`` sets the axes aspect on EVERY call — from
        ``rcParams['image.aspect']`` when none is passed — so an image drawn after
        :meth:`set_equal_aspect` would silently undo it; the aspect in force is therefore handed
        back unchanged, which leaves the one statement about it where the producer made it.
        """
        scale = Scale() if grid.scale is None else grid.scale
        artist = self.axes.imshow(
            grid.cells(),
            origin='lower',
            extent=grid.span(),
            cmap=_colormap(scale),
            vmin=scale.vmin,
            vmax=scale.vmax,
            aspect=self.axes.get_aspect(),
        )
        self.axes.figure.colorbar(
            artist, ax=self.axes, label=scale.label, extend=_cut_ends(np.ma.filled(grid.cells(), np.nan), scale)
        )

    def draw_samples(self, samples: Samples) -> None:
        """Draw points colored by the values they carry — the point cloud and its color scale.

        ``size`` IS A LENGTH HERE AND AN AREA THERE: this library's ``scatter(s=...)`` is a marker's
        area in points squared, so a size given is squared. The vocabulary states a length because a
        length is what a reader of the description means — see :class:`Samples`.
        """
        scale = Scale() if samples.scale is None else samples.scale
        artist = self.axes.scatter(
            np.asarray(samples.x, dtype=float),
            np.asarray(samples.y, dtype=float),
            c=np.asarray(samples.values, dtype=float),
            cmap=_colormap(scale),
            vmin=scale.vmin,
            vmax=scale.vmax,
            marker=samples.marker if samples.marker is not None else 'o',
            s=None if samples.size is None else np.asarray(samples.size, dtype=float) ** 2,
            alpha=samples.alpha,
        )
        self.axes.figure.colorbar(artist, ax=self.axes, label=scale.label, extend=_cut_ends(samples.values, scale))

    def draw_contours(self, contours: Contours) -> None:
        """Draw *contours* as isolines over a triangulation of the samples, with no fill.

        THE SAME POINT SET :meth:`draw_field` TAKES, drawn the other way: this library computes
        isolines over a Delaunay triangulation of the samples, so a scattered set and a mesh's nodes
        both arrive here unchanged. A color given is used for EVERY level rather than cycled -- the
        caller is drawing a set of lines that mean one thing, which is what an overlay is.
        """
        self.axes.tricontour(
            np.asarray(contours.x, dtype=float),
            np.asarray(contours.y, dtype=float),
            np.asarray(contours.values, dtype=float),
            levels=contours.levels,
            colors=None if contours.color is None else [contours.color],
            linewidths=contours.width,
            alpha=contours.alpha,
        )

    def draw_grid_contours(self, contours: GridContours) -> None:
        """Draw isolines of a regular-grid field over its extent, with no fill.

        ``contour`` with ``origin='lower'`` and the grid's span reads the extent as ``imshow`` does, so the
        lines sit over the very rectangle :meth:`draw_grid` paints from the same values and extent.
        """
        levels = contours.levels
        self.axes.contour(
            contours.cells(),
            levels=levels if isinstance(levels, int) else [float(level) for level in levels],
            origin='lower',
            extent=contours.span(),
            colors=None if contours.color is None else [contours.color],
            linewidths=contours.width,
            alpha=contours.alpha,
        )

    def draw_vectors(self, vectors: Vectors) -> None:
        """Draw *vectors* as arrows — this library's quiver, ONE artist over every sample.

        ``angles='xy', scale_units='xy'`` pins the arrow to the data coordinates and ``scale`` to the
        vocabulary's meaning (``|(u, v)| / scale`` data units long) instead of matplotlib's own
        default of normalizing to the axes. A direction that reads as a number in the description has
        to read as the same number on the page.
        """
        self.axes.quiver(
            np.asarray(vectors.x, dtype=float),
            np.asarray(vectors.y, dtype=float),
            np.asarray(vectors.u, dtype=float),
            np.asarray(vectors.v, dtype=float),
            angles='xy',
            scale_units='xy',
            scale=vectors.scale,
            units='inches',  # of the shaft's width alone; the library's own unit is a share of the axes
            width=None if vectors.width is None else vectors.width / _POINTS_PER_INCH,
            color=_next_color(self._drawn, self._style, vectors.color),
            alpha=vectors.alpha,
        )

    def draw_mesh_field(self, field: MeshField) -> None:
        """Draw a scalar on its own triangles and its color bar -- ``tripcolor``.

        A per-node value is interpolated across each triangle (Gouraud shading), a per-face value fills its
        triangle flat; a per-frame value steps the same artist's array through the frames.
        """
        scale = Scale() if field.scale is None else field.scale
        triangles = np.asarray(field.triangles, dtype=int)
        artist = self.axes.tripcolor(
            np.asarray(field.x, dtype=float),
            np.asarray(field.y, dtype=float),
            triangles,
            *([field.values_at(0)] if field.at == 'node' else []),
            **({} if field.at == 'node' else {'facecolors': field.values_at(0)}),
            shading='gouraud' if field.at == 'node' else 'flat',
            cmap=_colormap(scale),
            vmin=scale.vmin,
            vmax=scale.vmax,
            edgecolors='none' if field.edgecolor is None else field.edgecolor,
            rasterized=len(triangles) > _VECTOR_TRIANGLES,
        )
        count = frame_count(field.values)
        every = np.concatenate([np.ravel(field.values_at(k)) for k in range(count or 1)])
        self.axes.figure.colorbar(artist, ax=self.axes, label=scale.label, extend=_cut_ends(every, scale))
        if count is not None:
            self._animations.append((count, lambda k: artist.set_array(field.values_at(k))))

    def draw_image(self, image: Image) -> None:
        """Draw the picture where its data would be, at its extent -- the over-budget fallback."""
        pixels = mpimg.imread(io.BytesIO(image.data), format=image.format)
        self.axes.imshow(pixels, extent=image.extent, aspect=self.axes.get_aspect())

    def draw_colorbar(self, bar: Colorbar) -> None:
        """Draw *bar* — a continuous bar, or one discrete band per tick when ticks are given.

        THE RANGE IS REFUSED WHEN IT IS OPEN, and that is this adapter's own error rather than the
        vocabulary's: :class:`~lab_commons.viz.Colorbar` says why a bar over nothing cannot derive
        one, and the alternative to this refusal is a legend of unknown extent drawn as if it had
        one -- the declaration-that-lies shape, on the axis a reader trusts most.

        A DISCRETE BAR SAMPLES ITS COLORS AT THE BAND CENTERS, which mirrors the region maps the
        family draws: the palette is quantized to one color per tick and the boundaries sit half a
        step outside the outermost ticks, so a tick's label names the band it is centered in.
        """
        _colorbar(self.axes, bar)

    def pickable(self, item: object, key: str) -> None:
        """Checked by the shared rule, then ignored: a picture has no hands."""
        _affordances.pickable(item, key)

    def handle(
        self, item: object, key: str, *, axis: Axis, bounds: Bounds, quantity: str, step: float | None = None
    ) -> None:
        """Checked by the shared rule, then ignored: a picture has no hands."""
        _affordances.handle(item, key, axis=axis, bounds=bounds, quantity=quantity, step=step)

    def port(self, item: object, key: str, *, kind: str) -> None:
        """Checked by the shared rule, then ignored: a picture has no hands."""
        _affordances.port(item, key, kind=kind)
