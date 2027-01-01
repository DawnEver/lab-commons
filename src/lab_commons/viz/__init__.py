"""Tier 2 — the family's ONE plotting vocabulary: what a figure IS, before any library draws it.

A DESCRIPTION IS DATA, A CANVAS HOLDS COORDINATE SYSTEMS, AND A RENDERER IS A CHOICE OF LIBRARY. This
module is the first two: it imports NO plotting library — not a module-scope one and not a lazy one
(`NO-LAZY-IMPORT`: a deferred import makes the graph a guess) — so a producer (a sweep, a report, a
solver's post-processing step) can declare the picture it wants on a box where no plotting library
exists at all. An adapter is then imported EXPLICITLY, and that import is what opts a consumer in::

    from lab_commons.viz.mpl import MplRenderer        # pip install 'lab-commons[viz-mpl]'
    from lab_commons.viz.scene import SceneRenderer    # no plotting library at all

TWO ADAPTERS, ONE VOCABULARY. ``mpl`` draws a static figure (a file or a window); ``scene`` records
the same description as a JSON-able document that an interactive viewer draws for itself. Both
implement the same protocols, so a producer declares its figure once and the entry point chooses.

A CANVAS IS NOT A COORDINATE SYSTEM, and separating the two is the shape of this tier rather than a
convenience:

* :class:`Figure` is the CANVAS — the page, the style, the palette cursor and the lifecycle. It
  creates frames (:meth:`Figure.frame`), writes them (:meth:`Figure.save`), shows them
  (:meth:`Figure.show`) and lets them go (:meth:`Figure.close`).
* :class:`Frame` is ONE COORDINATE SYSTEM on that canvas — its projection, its axes, its limits,
  its ticks, its title, and EVERY DRAW VERB. A figure with two panels has two frames; a figure with
  a second y scale over the first has two frames sharing an x axis; a polar figure's frame says
  ``projection='polar'``.

Collapsing those two is what made a polar figure, a twin axis and a panel grid INEXPRESSIBLE here:
there was one place to say which coordinate system a picture was in, and it was decided at
construction. A verb that cannot be honored is an error in the ADAPTER that cannot honor it, never
a silent omission here or there.

A THIRD COORDINATE SYSTEM IS A SECOND PROTOCOL, NOT A THIRD PROJECTION. A 3D frame has verbs a plane
frame does not (a camera, a box aspect, a third axis label) and LACKS verbs it has (bars, circles, a
raster, a field, a quiver, ticks), so :class:`Frame3D` is a contract of its own, reached by name
(:meth:`Figure.frame_3d`) while ``frame(projection='3d')`` is refused with that name as the remedy.
The vocabulary is reused rather than duplicated: a trace in space is a :class:`Series` carrying a
``z``, and the one shape nothing else holds is :class:`Mesh` — a vertex set AND the faces that index
it, which is how meshed data arrives.

WHY THE VOCABULARY IS TYPED RATHER THAN DUCK-TYPED. A renderer is checked against :class:`Figure`
and a frame against :class:`Frame` with ``isinstance``, so "this object is a renderer" is a question
with an answer instead of an assumption that survives until the first missing verb. Every primitive
below is a frozen dataclass: a description handed to a renderer is not a place for a producer and a
consumer to share mutable state, and a figure can then be described once and drawn, in a test, by a
renderer that records it.

THREE SHAPES CARRY A SCALAR OVER A PLANE, AND WHICH ONE A PRODUCER PICKS IS THE DRAWING IT GETS. A
:class:`Field` is a CONTINUUM — samples on a point set, drawn as a surface through them; a
:class:`Samples` is DISCRETE — marks that each carry a value, drawn as marks; and a :class:`Grid` is
a 2-D array on a rectilinear grid, drawn as a raster with its voids transparent. An adapter that
picked between the first two per backend would decide, for the producer, which of the two its figure
was — which is what this vocabulary did until the split, and why both now exist.

WHERE A FRAME SITS IS NOT THIS MODULE. The rect convention, the coordinate systems a frame may be
built in, the rule that resolves a ``frame(...)`` request and the panel-grid arithmetic live in
:mod:`lab_commons.viz._placement` and are re-exported here — they are what both adapters READ, while
the primitives are what a picture IS, and the two are different files for the same reason the canvas
and the coordinate system are different objects.

WHAT A PRODUCER MAY ASSUME, stated once here because a consumer reads no other page. A canvas starts
EMPTY — frames are created by :meth:`Figure.frame` and there is no implicit one — and every frame
draws in its own coordinate system while sharing the canvas's style and palette cursor. ``save`` and
``show`` publish the whole canvas, whatever frames it holds.

SCENE SCHEMA 2 (PROPOSED) types an array for display: a :class:`DisplayArray` names the dtype a scene
sends it as, one of :data:`DISPLAY_DTYPES` -- the one public set a downstream reader checks against.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Final, Protocol, runtime_checkable

import numpy as np
from numpy.typing import ArrayLike

# The PLACEMENT — the rect convention, the coordinate systems a frame may be built in, the one rule
# that resolves a ``frame(...)`` request and the panel-grid arithmetic — lives in its own module and
# is re-exported here: it is what a producer and both adapters READ, while the primitives above it
# are what a picture IS. See `lab_commons.viz._placement` for why the seam is there.
from lab_commons.viz import _affordances, layers
from lab_commons.viz import style as _style
from lab_commons.viz._affordances import Axis, Bounds
from lab_commons.viz._arrays import DISPLAY_DTYPES, DisplayArray, FrameAxis, MeshLevel, PerFrame, at_frame, check_levels
from lab_commons.viz._placement import PROJECTIONS, Rect, _page, _place, _place_3d, panel_rects
from lab_commons.viz._text import TitleLine

# THE 3D PROTOCOL IS THE SECOND SUCH SEAM, at the tier's other joint: a frame with a third axis is a
# different contract with a different verb set, and it takes the module budget of one. See
# `lab_commons.viz._three_d` for the argument that made it two protocols rather than one.
from lab_commons.viz._three_d import Frame3D, Mesh, NullFrame3D

__all__ = [
    'DISPLAY_DTYPES',
    'PROJECTIONS',
    'Bars',
    'Circle',
    'Colorbar',
    'Contours',
    'DisplayArray',
    'Field',
    'Figure',
    'Frame',
    'Frame3D',
    'FrameAxis',
    'Grid',
    'GridContours',
    'Image',
    'Label',
    'Mesh',
    'MeshField',
    'MeshLevel',
    'NullFrame',
    'NullFrame3D',
    'NullRenderer',
    'Patch',
    'PerFrame',
    'Rect',
    'Samples',
    'Scale',
    'Segment',
    'Series',
    'Style',
    'Ticks',
    'TitleLine',
    'Vectors',
    'animate',
    'panel_rects',
]

#: The two axes a :class:`Grid` has, BY NAME — so the rank check in :meth:`Grid.cells` compares
#: against names rather than a literal, and the refusal can say what a 2-D array is a grid OVER.
_GRID_AXES: Final = ('rows', 'columns')
#: Where a :class:`MeshField`'s values sit: one per node, or one per triangle.
MESH_LOCATIONS: Final = ('node', 'face')
#: The encodings an :class:`Image` may carry.
IMAGE_FORMATS: Final = ('png', 'jpeg')
#: The weights a :class:`Style` may set its text in.
FONT_WEIGHTS: Final = ('normal', 'bold')


@dataclass(frozen=True)
class Style:
    """The figure style, ONCE — size, typeface, type size and the categorical palette.

    THIS OBJECT IS WHY THERE IS ONE STYLE AND NOT N. Wiring a plotting library's global defaults by
    hand in several trees is how two figures from the same lab stop matching: the figure size, the
    typeface and the type size are family decisions, they are made here, and an adapter maps this
    object onto whatever its library actually has (matplotlib's process-global ``rcParams``, a scene
    viewer's per-document properties).

    THE DEFAULTS ARE THE SMALLER TYPE SIZE ON PURPOSE. ``font_size`` is 10: it is the readable
    default beside an 8x6in figure, and a consumer presenting on a projector passes
    ``Style(font_size=18)`` in the one place its figures are built. Whichever number a consumer
    wanted, it now states it instead of inheriting a copy of a copy.

    Attributes:
        figure_size: inches, ``(width, height)``.
        dpi: dots per inch for raster output.
        font_family: families in preference order — those the box has are used, and after them one of its own that
            holds Chinese where none of them does.
        font_size: the base type size every other size is derived from.
        font_weight: how heavy every text is drawn, one of :data:`FONT_WEIGHTS`.
        palette: the categorical color cycle, index-stable so a series keeps its color -- by default
            ``tab10`` of ``data/palettes.toml``, the cycle matplotlib itself defaults to.
        theme: the row of ``data/plot_style.toml`` the figure's background, axes, grid, ticks and
            line widths are drawn from (``'light'`` or ``'dark'``).

    """

    figure_size: tuple[float, float] = (8.0, 6.0)
    dpi: int = 100
    font_family: tuple[str, ...] = ('Times New Roman', 'STFangsong')
    font_size: float = 10.0
    font_weight: str = 'normal'
    palette: tuple[str, ...] = _style.palette('tab10')
    theme: str = 'light'

    def __post_init__(self) -> None:
        """Refuse a theme ``plot_style.toml`` states no style for, or a weight that is none, naming those there are."""
        if self.font_weight not in FONT_WEIGHTS:
            msg = f'no font weight {self.font_weight!r}; give one of: {", ".join(FONT_WEIGHTS)}'
            raise ValueError(msg)
        if self.theme not in _style.themes():
            msg = f'no plot style for theme {self.theme!r}; plot_style.toml states: {", ".join(_style.themes())}'
            raise ValueError(msg)

    def color(self, index: int) -> str:
        """The palette color for series *index*, wrapping — deterministic, never a shared cursor."""
        return self.palette[index % len(self.palette)]


@dataclass(frozen=True)
class Scale:
    """What a color MEANS: the colormap, its label, and the range it is read against.

    A SCALE IS DATA BECAUSE A FIGURE IS COMPARED AGAINST ANOTHER FIGURE. Two field maps drawn from
    two runs are only comparable while the same value maps to the same color, so the range is
    carried with the field rather than re-derived from whatever samples the second run happened to
    have. ``vmin``/``vmax`` left as ``None`` mean "derive from these values", which is the honest
    default for a single run and the wrong choice for a sweep.

    Attributes:
        cmap: a colormap or palette name of ``data/colormaps.toml`` / ``data/palettes.toml``
            (:mod:`lab_commons.viz.style`); any other name is refused at construction, listing the names
            there are, so no adapter is left to substitute a scale of its own.
        label: the color bar's text — the quantity's name, and its unit when it has one.
        vmin: the value at the bottom of the scale, or ``None`` to derive it.
        vmax: the value at the top of the scale, or ``None`` to derive it.
        label_id: a translation id naming *label* for a client that renders text in its reader's
            language, or ``None``; *label* stays the text a drawing adapter draws, so the id only ADDS.

    """

    cmap: str = 'viridis'
    label: str | None = None
    vmin: float | None = None
    vmax: float | None = None
    label_id: str | None = None

    def __post_init__(self) -> None:
        """Resolve ``cmap`` through the tables now, so an unknown name is refused where it was written."""
        _style.scale_colors(self.cmap)

    def colors(self) -> tuple[str, ...]:
        """The ``#RRGGBB`` colors this scale maps values onto, bottom of the scale first."""
        return _style.scale_colors(self.cmap)


@dataclass(frozen=True)
class Colorbar:
    """A color bar for a scale the FIGURE drew itself, rather than one a field drew for it.

    WHY THIS IS A PRIMITIVE AND NOT A FLAG ON A DRAWING VERB. A field map and a region map publish
    their own color bar as part of drawing, and that is right: the bar belongs to the map. But a
    figure that colors its own glyphs — a region map assembled from per-element colors, a scatter
    whose palette was computed by hand — has no mappable to hang a bar on, and an axis with no scale
    is a picture whose colors mean nothing. This is that bar: the figure says what its colors MEAN,
    in the same vocabulary it drew them with.

    ``vmin``/``vmax`` ARE REQUIRED HERE, and the reason is the one place this primitive differs from
    a :class:`Scale` used on a field. A scale left open is derived from the samples the field carries;
    a bar over nothing has no samples, so an open range would be a bar of unknown extent that draws
    as if it had one. :meth:`Frame.draw_colorbar` refuses it instead.

    ``ticks`` GIVEN IS WHAT MAKES THE BAR DISCRETE, with one color band centered on each tick — the
    spelling of a categorical legend, where the value between two bands does not exist (a layer
    index, a material, a phase). A bar with no ticks is continuous, and the library places its own.
    This is deliberately not a ``discrete: bool``: the ticks ARE the band edges, so a flag beside
    them could disagree with them.

    Attributes:
        scale: what the colors mean — colormap, label and the range the bar spans.
        ticks: the tick positions, or ``None`` for a continuous bar over ``scale``'s range.
        tick_labels: the text at each tick, or ``None`` to print the numbers; the two are read
            positionally, so a label list has one entry per tick.

    """

    scale: Scale
    ticks: Sequence[float] | None = None
    tick_labels: Sequence[str] | None = None

    def bands(self) -> tuple[tuple[float, ...], tuple[float, ...]]:
        """``(edges, centers)`` of a discrete bar — what ``ticks`` MEANS, read in ONE place.

        THIS IS ON THE PRIMITIVE BECAUSE IT IS PART OF THE DESCRIPTION, not a rendering choice. Two
        adapters each deciding where a band starts would be two pictures of one figure the moment
        either arithmetic drifted, which is the failure this whole tier exists to prevent; here both
        call the same method, and the rule is the one the family's own region maps already use — each
        band is centered on its tick, the edges sit midway between neighboring ticks, and the two
        outer edges are half a step beyond the outermost ones (a lone tick gets a unit-wide band).

        Raises:
            ValueError: when ``ticks`` is ``None``, because a continuous bar has no bands.

        """
        if self.ticks is None:
            msg = 'a continuous Colorbar has no bands -- ticks is None, so no band edge exists to name'
            raise ValueError(msg)
        centers = tuple(float(tick) for tick in self.ticks)
        step = (centers[-1] - centers[0]) / (len(centers) - 1) if len(centers) > 1 else 1.0
        middles = tuple((before + after) / 2.0 for before, after in pairwise(centers))
        return (centers[0] - step / 2.0, *middles, centers[-1] + step / 2.0), centers


@dataclass(frozen=True)
class Series:
    """A labeled ``x``/``y`` trace: a chart line, a waveform, or a marker cloud.

    One type covers line and markers because a producer holds one pair of arrays; which of the two
    verbs it passes them to decides how they are drawn. A waveform is several of these sharing an
    ``x`` axis, distinguished by ``label``.

    A ``z`` MAKES IT A TRACE IN SPACE, and that is an extra coordinate rather than a second type: the
    fields a curve carries are the same fields, and the library that draws both spells them as one
    method (``plot(x, y)``, ``plot(x, y, z)``). WHICH ARITY A TRACE IS, IS NOT A DRAWING CHOICE — a
    plane frame REFUSES a trace that carries a ``z`` and a 3D frame refuses one that does not, so
    neither frame can silently drop the coordinate it has no room for.

    Attributes:
        x: the abscissa, one coordinate per sample.
        y: the ordinate, the same length as *x*.
        z: the third coordinate, the same length as *x*, for a trace drawn on a
            :class:`Frame3D` — ``None`` for a trace in the plane.
        label: the legend entry; a series with no label is not legended.
        color: an explicit color, or ``None`` to take the next palette color.
        style: the line style — ``'-'``, ``'--'``, ``':'``, ``'-.'``.
        width: the line width in points, or ``None`` for the library's own default.
        marker: the symbol :meth:`Frame.draw_markers` draws, e.g. ``'o'``, ``'s'``, ``'^'``.
        size: the symbol size in points, or ``None`` for the library's own default.
        alpha: opacity, ``1.0`` for opaque — a trace behind another is read through it.
        label_id: a translation id naming *label* for a client that renders text in its reader's
            language, or ``None``; *label* stays the text a drawing adapter draws, so the id only ADDS.

    """

    x: ArrayLike
    y: ArrayLike
    z: ArrayLike | None = None
    label: str | None = None
    color: str | None = None
    style: str = '-'
    width: float | None = None
    marker: str | None = None
    size: float | None = None
    alpha: float = 1.0
    label_id: str | None = None


@dataclass(frozen=True)
class Bars:
    """A bar chart's bars: a position and a height per bar.

    THE WIDTH HAS A VALUE HERE RATHER THAN "LET THE RENDERER DECIDE", and it is the one field in this
    vocabulary that does. Plotting libraries' own defaults DISAGREE -- matplotlib draws a bar 0.8
    wide, others 1.0 -- so a None would mean a description drawn as different pictures by different
    backends, which is the one thing this layer exists to prevent. A producer
    with a bar chart whose widths carry meaning states them; one that does not gets the conventional
    gap between bars either way.

    Attributes:
        x: the position of each bar's center.
        height: the bar's value at that position.
        width: the bar width, in the same units as *x*.
        label: the legend entry; a chart with no label is not legended.
        color: an explicit color, or ``None`` to take the next palette color.
        alpha: opacity, ``1.0`` for opaque.
        label_id: a translation id naming *label* for a client that renders text in its reader's
            language, or ``None``; *label* stays the text a drawing adapter draws, so the id only ADDS.

    """

    x: ArrayLike
    height: ArrayLike
    width: float = 0.8
    label: str | None = None
    color: str | None = None
    alpha: float = 1.0
    label_id: str | None = None


@dataclass(frozen=True)
class Patch:
    """A closed region given by its boundary — a slot's conductor, a magnet pocket, a cell.

    ``value`` is how a region map is drawn: the region is colored by a number rather than by a
    name, through the :class:`Scale` its verb is given. ``color`` is the other half, for a figure
    where the region's identity is a category (a phase) rather than a magnitude.

    Attributes:
        vertices: the boundary, shape ``(n, 2)``, closed implicitly (do not repeat the first point).
        holes: interior boundaries in the same coordinates, closed implicitly. Ring winding does
            not change which regions are empty; a separate patch may occupy a hole.
        value: the scalar this region carries, or ``None`` when it is colored by name.
        color: the face color, used when *value* is ``None``; ``None`` means unfilled.
        edgecolor: the boundary color, or ``None`` for no outline.
        label: the legend entry; a patch with no label is not legended.
        alpha: opacity, ``1.0`` for opaque — a winding layout stacks conductors and reads through.
        hatch: ONE hatch character over the face, e.g. ``'/'``, or ``None`` for a flat fill. It is
            one character and not a string because that is what every drawing library carries:
            matplotlib spells density by REPEATING the character and others take it once, so a
            two-character pattern is a description two renderers would draw differently.
        label_id: a translation id naming *label* for a client that renders text in its reader's
            language, or ``None``; *label* stays the text a drawing adapter draws, so the id only ADDS.

    """

    vertices: ArrayLike
    value: float | None = None
    color: str | None = None
    edgecolor: str | None = None
    label: str | None = None
    alpha: float = 1.0
    hatch: str | None = None
    holes: Sequence[ArrayLike] = ()
    label_id: str | None = None

    def rings(self) -> tuple[np.ndarray, ...]:
        """Exterior then holes as finite float arrays of shape ``(n, 2)``, with at least three rows.

        This validates numeric shape, not polygon topology: containment, self-intersection and
        overlap remain the producer's responsibility. No plotting backend is imported here, and
        mutable descriptions are read anew on every draw rather than cached.
        """
        rings = []
        matrix_dimensions, coordinate_dimensions, minimum_vertices = 2, 2, 3
        for index, boundary in enumerate((self.vertices, *self.holes)):
            msg = f'patch boundary {index} must be a finite (n, 2) array with n >= 3'
            try:
                ring = np.asarray(boundary, dtype=float)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(msg) from exc
            if (
                ring.ndim != matrix_dimensions
                or ring.shape[1] != coordinate_dimensions
                or ring.shape[0] < minimum_vertices
                or not np.isfinite(ring).all()
            ):
                raise ValueError(msg)
            rings.append(ring)
        return tuple(rings)


@dataclass(frozen=True)
class Circle:
    """A circle at a point — a coil side's symbol, a shaft, a node in a connection diagram.

    Attributes:
        x: the center's abscissa.
        y: the center's ordinate.
        radius: the radius, in the figure's own units.
        color: the face color, or ``None`` to leave it unfilled.
        edgecolor: the boundary color, or ``None`` for no outline.
        label: the legend entry; a circle with no label is not legended.
        label_id: a translation id naming *label* for a client that renders text in its reader's
            language, or ``None``; *label* stays the text a drawing adapter draws, so the id only ADDS.

    """

    x: float
    y: float
    radius: float
    color: str | None = None
    edgecolor: str | None = None
    label: str | None = None
    label_id: str | None = None


@dataclass(frozen=True)
class Segment:
    """A straight segment between two points, optionally headed — a wire, an axis, an arrow.

    Attributes:
        x0: the start's abscissa.
        y0: the start's ordinate.
        x1: the end's abscissa.
        y1: the end's ordinate.
        label: the legend entry; a segment with no label is not legended.
        color: an explicit color, or ``None`` to take the next palette color.
        width: the line width in points, or ``None`` for the library's own default.
        style: the line style — ``'-'``, ``'--'``, ``':'``, ``'-.'``.
        arrow: draw a head at the END point, which is what makes direction readable.
        alpha: opacity, ``1.0`` for opaque.
        label_id: a translation id naming *label* for a client that renders text in its reader's
            language, or ``None``; *label* stays the text a drawing adapter draws, so the id only ADDS.

    """

    x0: float
    y0: float
    x1: float
    y1: float
    label: str | None = None
    color: str | None = None
    width: float | None = None
    style: str = '-'
    arrow: bool = False
    alpha: float = 1.0
    label_id: str | None = None


@dataclass(frozen=True)
class Label:
    """Text at a point, with the anchor that decides what the point MEANS.

    Attributes:
        x: the abscissa the anchor is placed at.
        y: the ordinate the anchor is placed at.
        text: the text itself.
        color: the text color, or ``None`` for the library's own default.
        size: the type size in points, or ``None`` to inherit the style's.
        halign: the horizontal anchor — ``'left'``, ``'center'`` or ``'right'``.
        valign: the vertical anchor — ``'top'``, ``'center'`` or ``'bottom'``.
        box: draw a translucent chip between the text and what is under it.
        label_id: a translation id naming what the label names, for a client that renders text in its
            reader's language, or ``None``; *text* stays what a drawing adapter draws, so the id only ADDS.
        value: the number the label states after its name, in *unit*, or ``None`` for a name alone; a
            client with *label_id* shows ``<its name> = <value in its reader's number format> <unit>``.
        unit: the unit *value* is stated in (``'mm'``, ``'deg'``), or ``None`` for a pure number.
        rotation: how far the text is turned about its anchor, in degrees counterclockwise; the anchor is that of
            the text as written, so a left anchor at 60 degrees leaves the point upward to the right.
        values: for a *label_id* that names a template and no plain name, what each ``{name}`` of it stands for, as
            *text* writes it; a client fills them into the template of its reader's language.

    THE ANCHORS ARE SPELLED OUT rather than left at matplotlib's ``ha``/``va``: a two-letter name is
    one unit symbol away from a quantity, and this vocabulary is data a producer reads without the
    plotting library's abbreviations in mind.

    ``box`` EXISTS BECAUSE A LABEL IS OFTEN DRAWN ON TOP OF SOMETHING. A slot id over a colored
    conductor, a value over a filled region map: the text and the picture are the same pixels, and
    the chip is what keeps the first readable. It defaults to OFF, because a label over white paper
    needs no chip and one silently added would be a box the description never asked for.

    """

    x: float
    y: float
    text: str
    color: str | None = None
    size: float | None = None
    halign: str = 'center'
    valign: str = 'center'
    box: bool = False
    label_id: str | None = None
    value: float | None = None
    unit: str | None = None
    rotation: float = 0.0
    values: Mapping[str, str] | None = None


@dataclass(frozen=True)
class Ticks:
    """Where one axis's ticks ARE, and what they SAY — the slot numbers, the layer names, the degrees.

    WHY A PRODUCER ASKS FOR THIS AT ALL. Left alone, an axis labels itself with round numbers, which
    is right for a physical quantity and wrong for an INDEX: a winding figure's abscissa is a slot id
    and its ordinate is a layer id, and a reader who cannot find slot 7 on the axis cannot read the
    picture. The positions are stated rather than implied because the two are independent — a slot
    figure ticks every slot and labels every one of them, a dense one ticks each slot and labels
    every other.

    ``labels`` IS READ ON PRESENCE, NOT ON TRUTH, and that distinction is the whole reason this is a
    dataclass. ``None`` means "let the library number them"; an EMPTY sequence means "these positions
    and no text at all" — which is how a figure keeps its tick marks for alignment while showing
    none of their numbers. A ``labels or None`` in an adapter would collapse the second into the
    first, so both adapters read ``is not None``.

    Attributes:
        positions: the tick positions, in the axis's own units.
        labels: one label per position, an empty sequence for no labels, or ``None`` to number them.

    """

    positions: ArrayLike
    labels: Sequence[str] | None = None


@dataclass(frozen=True)
class Field:
    """A scalar over a CONTINUUM — the field map, drawn as a surface through its samples.

    The samples are a POINT SET rather than a rectangular grid, because the meshes a field is
    computed on are not rectangular: a structured polar chart and an unstructured mesh both arrive
    here as coordinates and values, and the adapter draws a surface through them (contours over a
    triangulation) rather than making the producer reshape.

    THE SURFACE IS THE DRAWING, and that is the whole of what this shape claims: the figure
    interpolates between the samples, so a reader takes a value anywhere the continuum covers. The
    other drawing of the same data is a :class:`Samples` — marks whose color is the value, where
    every mark is an observation and nothing is claimed between them — and the two were ONE shape
    here until the split, drawn as a surface by one adapter and as a cloud by the other, which left
    the producer unable to ask for either. A scalar on a rectangular grid is neither of these two;
    it is a :class:`Grid`.

    Attributes:
        x: the sample abscissae.
        y: the sample ordinates.
        values: one value per sample, the same length as *x*.
        scale: what the color means — colormap, label and range.

    """

    x: ArrayLike
    y: ArrayLike
    values: ArrayLike
    scale: Scale | None = None


@dataclass(frozen=True)
class Grid:
    """A scalar on a RECTILINEAR grid — the maskable map, drawn as a raster.

    WHY THIS IS NEITHER A :class:`Field` NOR A LIST OF :class:`Patch`. A field is a POINT SET: its
    samples are coordinates and values, and the adapter picks the surface it can draw through them. A
    patch set is GEOMETRY: every region is a boundary a producer already knows. This is a 2-D array
    on a regular grid, and the figures the family draws from one — a |B| map on a mesh's bounding
    box, a slots-per-pole-per-phase table, a speed/torque cell map, an annotated efficiency heatmap —
    have no spelling in this vocabulary without it: the array is not a point set, and turning it into
    one is a reshape the producer should not be doing to describe a picture.

    THE VOIDS ARE PART OF THE SHAPE. A masked cell (or a NaN) is a cell that has NO VALUE — a shaft,
    an exterior, an infeasible combination — and it must be drawn as NOTHING rather than as zero or
    as the bottom of the color scale. ``values`` is read as a masked array for that reason, and a
    grid rendered without its mask is the defect this shape exists to prevent.

    ROW 0 IS THE SMALLEST Y. The array's first row is drawn at the BOTTOM of the map, the convention
    every consumer of this shape writes by hand (``imshow(..., origin='lower')``) and the one the
    family's physical maps need, since radius, angle and torque increase with the row index. It is
    stated HERE so that neither adapter inherits the opposite from its own library's default.

    Attributes:
        values: the 2-D array, shape ``(nrows, ncols)`` — a masked array, or one carrying NaN in the
            cells that have no value.
        extent: ``(x0, x1, y0, y1)``, the rectangle the array spans in data coordinates — the
            convention matplotlib's ``imshow`` takes and the one a producer already computes from a
            mesh's bounding box. ``None`` means THE INDICES ARE THE COORDINATES: cell ``(row, col)``
            covers ``[col - 0.5, col + 0.5]`` by ``[row - 0.5, row + 0.5]``, which is the table case
            (a q-factor matrix, a heatmap of a DataFrame).
        scale: what the color means — colormap, label and range.

    """

    values: ArrayLike
    extent: tuple[float, float, float, float] | None = None
    scale: Scale | None = None

    def cells(self) -> np.ma.MaskedArray:
        """The values as a 2-D masked float array — masked where a cell carries no value.

        THE ONE PLACE THE ARRAY IS READ, so that "a void is a cell with no value" is the same
        statement in both adapters and in the shape itself: a masked cell and a NaN are the same
        thing here, and neither becomes a number on the way to a library.

        Raises:
            ValueError: when ``values`` is not 2-D — a rectilinear grid of any other rank has no
                rectangle to draw, and no adapter could honor it.

        """
        array = np.ma.masked_invalid(np.ma.asarray(self.values, dtype=float))
        if len(array.shape) != len(_GRID_AXES):
            msg = (
                f'a Grid is a 2-D array of values on a rectilinear grid -- {" x ".join(_GRID_AXES)}; got '
                f'{array.ndim} dimension(s). A point set is a Field or a Samples, and a boundary is a Patch'
            )
            raise ValueError(msg)
        return array

    def span(self) -> tuple[float, float, float, float]:
        """The rectangle the grid covers in data coordinates — the stated extent, or the indices.

        THE ONE PLACE THE DEFAULT IS COMPUTED, for the reason the discrete color bar's band geometry
        is on :meth:`Colorbar.bands`: two adapters each deciding what "no extent" means would be two
        pictures of one description the moment either arithmetic drifted, and a grid drawn half a
        cell off is still a grid — nothing about the figure would say which one moved.
        """
        rows, columns = self.cells().shape
        if self.extent is not None:
            x0, x1, y0, y1 = (float(value) for value in self.extent)
            return x0, x1, y0, y1
        return (-0.5, columns - 0.5, -0.5, rows - 0.5)


@dataclass(frozen=True)
class Samples:
    """Points that CARRY VALUES — the color-mapped point cloud, drawn as marks.

    WHY THIS IS NOT A :class:`Field`, AND WHY IT IS NOT :meth:`Frame.draw_markers`. A field is a
    CONTINUUM: the adapter draws a surface through the samples and a reader takes values off the
    color BETWEEN the marks. This is DISCRETE: every mark IS an observation, and what a reader takes
    off it is the cloud's own shape — a parameter sweep, a map of operating points, a residual plot.
    The two are different statements about data, and this vocabulary used to make one shape carry
    both, with each adapter choosing which to draw; the split is what lets a producer ask.

    ``values`` IS REQUIRED AND THERE IS NO ``color``. A cloud drawn in one color is a
    :class:`Series` handed to :meth:`Frame.draw_markers`, which already exists; what makes this shape
    itself is the THIRD QUANTITY per point and the scale its color means.

    Attributes:
        x: the sample abscissae.
        y: the sample ordinates.
        values: one value per sample, the same length as *x* — what the color means.
        scale: what the color means — colormap, label and range. Two clouds from two runs are only
            comparable while both are read against the same scale, which is why the range travels
            with the description rather than being re-derived per cloud.
        marker: the symbol to draw, e.g. ``'o'``, ``'s'``, ``'^'`` — or ``None`` for the library's.
        size: the mark's size — ONE number for every sample, or one per sample where the size carries
            a second quantity (a bubble map), or ``None`` for the library's own default. It is a
            LENGTH in points: matplotlib takes a marker's AREA, and that adapter squares this value.
        alpha: opacity, ``1.0`` for opaque — a dense cloud is read through itself.

    """

    x: ArrayLike
    y: ArrayLike
    values: ArrayLike
    scale: Scale | None = None
    marker: str | None = None
    size: ArrayLike | None = None
    alpha: float = 1.0


@dataclass(frozen=True)
class Contours:
    """The ISOLINES of a scalar over a point set — a contour drawn as LINES, over something else.

    THIS IS NOT A :class:`Field` WITH A FLAG, which is why it is its own primitive. A field is a
    surface that carries a scale and publishes a color bar; a contour is a set of lines at stated
    levels, drawn OVER a surface whose colors already mean something — a set of equipotentials
    over a flux-density map, a phase boundary over a region map. A field has no ``color`` because
    its color IS its value; a contour does, because its lines are an annotation of a scale that
    lives elsewhere. Folding the two into one type would give every renderer a mode it must honor
    in half its calls.

    Attributes:
        x: the sample abscissae.
        y: the sample ordinates.
        values: one value per sample, the same length as *x*.
        levels: how many contour levels to draw between the smallest and largest value.
        color: the line color, or ``None`` for the library's own cycle.
        width: the line width in points, or ``None`` for the library's own default.
        alpha: opacity, ``1.0`` for opaque — an overlay is usually drawn translucent.

    """

    x: ArrayLike
    y: ArrayLike
    values: ArrayLike
    levels: int = 10
    color: str | None = None
    width: float | None = None
    alpha: float = 1.0


@dataclass(frozen=True)
class GridContours:
    """The ISOLINES of a 2-D field sampled on a REGULAR grid -- :class:`Contours` for a :class:`Grid`'s array.

    :class:`Contours` is the scattered form: a point set the adapter triangulates. A field a producer already
    holds on a regular grid (a potential sampled over a mesh's bounding box) is contoured on that grid as it
    stands; flattening it into a point set only to triangulate it again would throw away the very regularity
    a renderer contours fastest. ``values`` and ``extent`` mean EXACTLY what they mean on :class:`Grid` --
    row 0 at the smallest y, the extent the rectangle the cells span, a masked cell or a NaN a void the lines
    stop at -- and are read through it, so the two shapes cannot drift apart.

    Attributes:
        values: the 2-D array, shape ``(nrows, ncols)``, as :class:`Grid`'s.
        extent: ``(x0, x1, y0, y1)`` or ``None`` for the indices, as :class:`Grid`'s.
        levels: how many levels to draw between the smallest and largest value, or the levels themselves.
        color: the line color, or ``None`` for the library's own cycle.
        width: the line width in points, or ``None`` for the library's own default.
        alpha: opacity, ``1.0`` for opaque.

    """

    values: ArrayLike
    extent: tuple[float, float, float, float] | None = None
    levels: int | Sequence[float] = 10
    color: str | None = None
    width: float | None = None
    alpha: float = 1.0

    def cells(self) -> np.ma.MaskedArray:
        """The values as a 2-D masked float array -- :meth:`Grid.cells`."""
        return Grid(values=self.values, extent=self.extent).cells()

    def span(self) -> tuple[float, float, float, float]:
        """The rectangle the grid covers in data coordinates -- :meth:`Grid.span`."""
        return Grid(values=self.values, extent=self.extent).span()


@dataclass(frozen=True)
class Vectors:
    """A vector sampled at points — the quiver: one arrow per sample, its direction and length.

    WHY A VECTOR IS NOT A :class:`Segment` WITH A HEAD. They are different objects at every level.
    A segment is two points that a producer already knows; a vector is a POSITION AND A COMPONENT
    PAIR, and the arrow's length is a SCALING decision rather than a coordinate — ``scale`` is the
    one number that makes a field of arrows readable, and a segment list would bury it in N
    multiplications the producer then has to redo to change it. The same difference separates the
    libraries' primitives: a quiver is ONE artist over N samples in both, and a vectorized glyph is
    what makes drawing a field of 10 000 arrows a single call rather than 10 000 of them.

    THE LENGTH IN DATA UNITS IS ``|(u, v)| / scale``, which is matplotlib's convention and the one
    a scene viewer computes from. A producer may equally pass already-scaled components and leave
    ``scale`` at its default.

    Attributes:
        x: the sample abscissae.
        y: the sample ordinates.
        u: the abscissa component of each sample's vector.
        v: the ordinate component of each sample's vector.
        scale: how long ``|(u, v)|`` is drawn — the arrow is ``|(u, v)| / scale`` data units long.
        color: an explicit color, or ``None`` to take the next palette color.
        width: the shaft width in points, or ``None`` for the library's own default.
        alpha: opacity, ``1.0`` for opaque.

    """

    x: ArrayLike
    y: ArrayLike
    u: ArrayLike
    v: ArrayLike
    scale: float = 1.0
    color: str | None = None
    width: float | None = None
    alpha: float = 1.0


@dataclass(frozen=True)
class MeshField:
    """PROPOSED (scene schema 2). A scalar on a TRIANGULATED plane mesh -- the field on the mesh it was computed on.

    WHY THIS IS NOT A :class:`Field`. A field is a point set the adapter triangulates for itself; a mesh field
    carries ITS OWN triangles, so a value per face (an element result) is drawn as a flat face and a value per node
    is interpolated across each triangle -- the solver's own discretization, not a re-triangulation of it.

    THE VALUES MAY RUN OVER FRAMES. ``values`` may be a :class:`PerFrame` (one array per frame of the canvas's
    :class:`FrameAxis`); the geometry is one and refuses it. Like a field, the verb draws the scale's color bar.

    Attributes:
        x: the node abscissae, ``(n,)``.
        y: the node ordinates, ``(n,)``.
        triangles: the connectivity, ``(m, 3)`` node indices.
        values: ``(n,)`` per node or ``(m,)`` per face, as *at* says -- or a :class:`PerFrame` of such arrays.
        at: ``'node'`` or ``'face'``, where the values sit (:data:`MESH_LOCATIONS`).
        scale: what the color means -- colormap, label and range.
        edgecolor: the triangle outlines' color, or ``None`` for none.
        levels: PROPOSED -- coarser versions of the whole mesh, finer first, each a :class:`MeshLevel` with
            ``(n, 2)`` points and values at *at*; a client draws one while zoomed out. A drawing adapter ignores them.

    """

    x: ArrayLike
    y: ArrayLike
    triangles: ArrayLike
    values: ArrayLike | PerFrame
    at: str = 'node'
    scale: Scale | None = None
    edgecolor: str | None = None
    levels: tuple[MeshLevel, ...] = ()

    def __post_init__(self) -> None:
        """Refuse a location, a moving geometry or a value count the mesh does not have."""
        if self.at not in MESH_LOCATIONS:
            msg = f"a MeshField's values sit at {' or '.join(MESH_LOCATIONS)}; got {self.at!r}"
            raise ValueError(msg)
        for name in ('x', 'y', 'triangles'):
            if isinstance(getattr(self, name), PerFrame):
                msg = f"a MeshField's geometry is one for every frame; {name} may not be a PerFrame -- only values"
                raise TypeError(msg)
        nodes, triangles = np.asarray(self.x).size, np.asarray(self.triangles)
        if triangles.ndim != len(_GRID_AXES) or triangles.shape[1] != 3:  # noqa: PLR2004 -- a triangle's corners
            msg = f"a MeshField's triangles are (m, 3) node indices; got {triangles.shape}"
            raise ValueError(msg)
        expected = nodes if self.at == 'node' else len(triangles)
        arrays = self.values.arrays if isinstance(self.values, PerFrame) else [self.values]
        for index, array in enumerate(arrays):
            if np.asarray(array).size != expected:
                found = np.asarray(array).size
                msg = f'a MeshField at {self.at!r} has {expected} values per frame; frame {index} has {found}'
                raise ValueError(msg)
        check_levels(self.levels, dimensions=2, at=self.at, valued=True)

    def values_at(self, index: int) -> np.ndarray:
        """The values of frame *index* (frame 0 is a static drawing's), as floats."""
        return np.asarray(at_frame(self.values, index), dtype=float)


@dataclass(frozen=True)
class Image:
    """PROPOSED (scene schema 2). A rendered picture standing in for data -- the over-budget fallback.

    A frame whose data would exceed what a client may load carries the picture instead, placed where the data
    would be, and *full* names where the full data is (a scene, an object hash, a URL): a client that wants it
    loads it from there. A drawing adapter draws the picture.

    Attributes:
        data: the encoded image bytes.
        format: their encoding, one of :data:`IMAGE_FORMATS`.
        extent: ``(left, right, bottom, top)`` in data coordinates, or ``None`` to place it by pixel index.
        full: the reference that loads the full data, or ``None`` when there is none.

    """

    data: bytes
    format: str = 'png'
    extent: tuple[float, float, float, float] | None = None
    full: str | None = None

    def __post_init__(self) -> None:
        """Refuse an encoding no client is promised to decode."""
        if self.format not in IMAGE_FORMATS:
            msg = f'an Image is {" or ".join(IMAGE_FORMATS)}; got {self.format!r}'
            raise ValueError(msg)


@runtime_checkable
class Frame(Protocol):
    """ONE COORDINATE SYSTEM ON A CANVAS: its projection, its axes, and every draw verb.

    THE DRAWING VERBS TAKE THE PRIMITIVES ABOVE AND NOTHING ELSE. A verb with a bag of keyword
    arguments would let a producer spell the same figure two ways and the two adapters disagree
    about which spelling they honor; a primitive is the one spelling, and an extension is a field
    on a dataclass — visible to every renderer at once, which is the property this layer exists for.

    THE AXIS VERBS AND THE DRAW VERBS ARE BOTH HERE, and the split against :class:`Figure` is not
    "drawing versus lifecycle" but "this coordinate system versus the page": a title, a label, a
    limit, a tick, an aspect, a grid and a legend all belong to ONE axes, which is why they are not
    on the canvas. A frame that is drawn OVER another one (a twin axis) has its own y axis while
    sharing the x one — the rule for that is :meth:`Figure.frame`'s.

    Attributes:
        rect: where this frame sits on the canvas, ``(left, bottom, width, height)`` in canvas
            fractions — or ``None`` when the producer left the placement to the canvas, which draws
            it as its own default panel. Two frames of one canvas may carry the same rect, which is
            what an overlaid twin axis IS.
        projection: this frame's coordinate system, one of :data:`PROJECTIONS` — every one of which
            is a system in the PLANE. A frame with a third axis is :class:`Frame3D`, a protocol of
            its own, because the two arities promise different verbs.

    """

    rect: Rect | None
    projection: str

    def set_title(self, text: str, *, label_id: str | None = None, lines: Sequence[TitleLine] = ()) -> None:
        """Set the figure's title.

        *label_id*, here and on every axis label, is a translation id naming *text* for a client that renders text
        in its reader's language (as on :class:`Series`); a renderer that draws *text* itself ignores it. *lines* are
        the title's lines by themselves, unbroken, for a title that is more than one name: such a client reads each
        :class:`TitleLine` in its reader's language and lays them out itself.
        """

    def set_xlabel(self, text: str, *, label_id: str | None = None) -> None:
        """Set the x axis's label."""

    def set_ylabel(self, text: str, *, label_id: str | None = None) -> None:
        """Set the y axis's label."""

    def set_limits(self, *, x: tuple[float, float] | None = None, y: tuple[float, float] | None = None) -> None:
        """Fix the axis limits; a pair given high-to-low INVERTS that axis."""

    def set_ticks(self, *, x: Ticks | None = None, y: Ticks | None = None) -> None:
        """Place the ticks of either axis at the positions a :class:`Ticks` names."""

    def set_equal_aspect(self, *, on: bool = True) -> None:
        """Draw one unit of x at the same size as one unit of y, so a shape keeps its shape."""

    def set_axis_off(self, *, off: bool = True) -> None:
        """Hide the axes, their ticks and their frame — a drawing, not a chart."""

    def grid(self, *, on: bool = True) -> None:
        """Show or hide the grid."""

    def legend(self, *, on: bool = True) -> None:
        """Show or hide the legend of everything labeled so far."""

    def draw_line(self, series: Series) -> None:
        """Draw *series* as a line.

        A series that carries a ``z`` is a trace IN SPACE and this frame has no third axis: an adapter
        REFUSES it rather than drawing its projection, and :meth:`Figure.frame_3d` is where it goes.
        """

    def draw_markers(self, series: Series) -> None:
        """Draw *series* as symbols, with no connecting line — and the same refusal of a ``z``."""

    def draw_bars(self, bars: Bars) -> None:
        """Draw *bars* as bars."""

    def draw_patches(self, parts: Sequence[Patch], scale: Scale | None = None) -> None:
        """Draw filled regions; *scale* colors them by value when they carry one."""

    def draw_circles(self, circles: Sequence[Circle], *, layer: str | None = None) -> None:
        """Draw circles; *layer* names what they show, a word of :mod:`lab_commons.viz.layers` or ``None``."""

    def draw_segments(self, segments: Sequence[Segment], *, layer: str | None = None) -> None:
        """Draw straight segments, with a head where one was asked for; *layer* as for :meth:`draw_circles`."""

    def draw_labels(self, labels: Sequence[Label], *, layer: str | None = None) -> None:
        """Draw text; *layer* as for :meth:`draw_circles`."""

    def draw_field(self, field: Field) -> None:
        """Draw a scalar over a CONTINUUM and its color scale — the field map.

        The drawing is a surface through the samples, and an adapter whose library has no such glyph
        over a point set REFUSES this by name rather than substituting one; the remedy for a cloud of
        marks is :meth:`draw_samples`.
        """

    def draw_grid(self, grid: Grid) -> None:
        """Draw a scalar on a rectilinear grid and its color scale — the maskable map.

        THE VOIDS ARE THE SHAPE, so a cell the grid does not carry is drawn as NOTHING rather than as
        a value: see :class:`Grid`. The color bar is the grid's, as it is a field's.
        """

    def draw_samples(self, samples: Samples) -> None:
        """Draw points colored by the values they carry — the point cloud and its color scale."""

    def draw_contours(self, contours: Contours) -> None:
        """Draw *contours* as isolines, with no fill and no color bar of their own."""

    def draw_grid_contours(self, contours: GridContours) -> None:
        """PROPOSED. Draw isolines of a regular-grid field, with no fill and no color bar -- :class:`GridContours`."""

    def draw_vectors(self, vectors: Vectors) -> None:
        """Draw *vectors* as arrows — the quiver, one head per sample."""

    def draw_mesh_field(self, field: MeshField) -> None:
        """PROPOSED. Draw a scalar on its own triangulated mesh and its color bar -- see :class:`MeshField`."""

    def draw_image(self, image: Image) -> None:
        """PROPOSED. Draw a rendered picture where its data would be -- the over-budget fallback, :class:`Image`."""

    def draw_colorbar(self, bar: Colorbar) -> None:
        """Draw *bar* as a color bar for a scale the figure itself set.

        THE RANGE MUST BE PINNED, and an adapter that cannot read a range from the bar REFUSES it
        rather than inventing one: see :class:`Colorbar`, where the alternative to a refusal is a
        legend whose extent is a guess. A bar with ticks is drawn in DISCRETE bands, one per tick.
        """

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


@runtime_checkable
class Figure(Protocol):
    """THE CANVAS: the page a producer builds frames on, and what gets written or shown.

    ONE PICTURE PER FIGURE, and a picture may hold SEVERAL coordinate systems. A canvas starts
    EMPTY -- :meth:`frame` creates every frame, and the absence of an implicit one is what lets a
    two-panel comparison, a polar star and a twin axis be the same kind of object. It also keeps a
    renderer cheap to pass into a function as "where the picture goes": the function creates the
    frame it draws on.

    THE STYLE AND THE PALETTE CURSOR ARE THE CANVAS'S, NOT A FRAME'S. Two frames of one canvas draw
    in one typeface and from one palette sequence, so a series on a second panel — or on a twin
    axis, where the two y scales share the same pixels — never takes the color of the series it is
    drawn beside.
    """

    def frame(
        self,
        *,
        rect: Rect | None = None,
        projection: str | None = None,
        sharex: Frame | None = None,
        sharey: Frame | None = None,
    ) -> Frame:
        """Create a frame on this canvas and return it — the coordinate system the verbs draw on.

        ``rect`` is ``(left, bottom, width, height)`` in canvas fractions; ``None`` means THE CANVAS
        DECIDES — several such frames are stacked in one column.
        One exception: a frame that names no rect and shares an X axis is drawn OVER
        the frame it shares with, at that frame's rect, which is what a twin axis is. State a rect
        to lay a frame out anywhere else (a panel below, beside, or in a grid).

        ``projection`` is one of :data:`PROJECTIONS`, or ``None`` for ``'cartesian'`` — and for the
        projection of the frame an overlaying frame is drawn over. An unknown name RAISES, naming
        the set: a coordinate system nobody implemented must not draw as if it were cartesian.

        ``sharex``/``sharey`` name another frame whose axis this one shares (one limit, one zoom,
        both directions). Three combinations are the shapes this vocabulary exists for, and the
        rest are refused by name:

        * two frames, two rects, ``sharex`` — a panel grid, where a reader compares columns;
        * the same rect and ``sharex``, or ``sharex`` and no rect — a TWIN AXIS: a second y scale
          over one panel, its axis on the right, sharing the x axis and the pixels;
        * ``sharey`` between frames at different rects — the transposed panel grid.

        A frame may share an axis only with a frame in the SAME coordinate system, a frame drawn
        over another has its own y (so ``sharey`` on a twin RAISES), and a frame that shares only a
        y axis must name its rect — placement by inheritance means "drawn over", which is an x-axis
        relationship and cannot be read off a shared y. Two frames that would coincide while
        sharing only their y — a twin whose axis is on the top — RAISE for the same reason rather
        than overlapping two y axes on one side.
        """

    def save(self, path: Path | str) -> Path | None:
        """Write the figure — EVERY frame of it — to *path* and return where it went.

        ``None`` means nothing was written. The resolution is the style's ``dpi``, for the reason
        the frame verbs give above.
        """

    def set_frame_axis(self, axis: FrameAxis) -> None:
        """PROPOSED. Declare the axis this canvas's frames run over; :class:`PerFrame` values step along it.

        A static output shows frame 0; an animated one (a GIF or MP4 of the mpl adapter, the scene viewer's
        playback) steps through every value. Declared once: a second call replaces the first.
        """

    def set_page(self, *, width: float, height: float) -> None:
        """PROPOSED. State the size (inches) this figure needs, for one whose panels do not fit the canvas's own.

        A figure that states none takes the style's ``figure_size``, grown by the frames the canvas stacks -- but one
        whose only frame is a 3D one, in the style's default size, which fills a square page of the style's width. A
        body of many small parts is given the page it needs here: text keeps its size in points. A stated page is
        the size, whatever is stacked on it. Stated once: a second call replaces the first.

        Raises:
            ValueError: a side that is not positive and finite.

        """

    def frame_3d(self, *, rect: Rect | None = None, unit: str | None = None) -> Frame3D:
        """Create a 3D coordinate system on this canvas and return it.

        WHY THIS IS NOT ``frame(projection='3d')``, and the refusal that spelling gets: a frame with a
        third axis has verbs :class:`Frame` does not and lacks verbs it has, so it is a DIFFERENT
        PROTOCOL and not a third projection — see :class:`Frame3D`. A producer who writes the name
        anyway is told where to go rather than told it does not exist.

        ``rect`` means what it means on :meth:`frame`: a stated box, or ``None`` for the canvas's own
        panel. THE TWO VERBS THIS ONE HAS NOT are the shares and the projection — a shared axis is a
        relationship between two PLANE coordinate systems and a twin is a second axis on one of them,
        so neither has a meaning here.

        ``unit`` (PROPOSED) is the one unit of the frame's three coordinates, spelled as an axis label's text ends
        in it (``'mm'`` of ``'x (mm)'``) and a :class:`Label` states it. A client that measures bodies reads it here,
        whether the axes are labeled or not; the labels stay the text a reader sees. ``None`` where the axes are of
        different quantities, each then stating its own in its label, or where the producer states none.
        """

    @property
    def frames(self) -> tuple[Frame | Frame3D, ...]:
        """Every frame this canvas holds, in creation order — the canvas's own registry.

        READ-ONLY ON PURPOSE: a consumer that could append to it could corrupt the layout an adapter
        builds from it, and a frame is created by :meth:`frame` (or :meth:`frame_3d`) rather than
        inserted. It exists so that a producer holding a canvas (rather than each frame it made) can
        still reach them — restyling every panel of a finished figure, or handing a renderer's own
        frames to a second pass. THE TWO ARITIES ARE BOTH HERE: which coordinate system a frame is, is
        what ``isinstance`` against :class:`Frame` or :class:`Frame3D` answers.
        """

    def show(self, *, interactive: bool = True) -> None:
        """Display the figure, degrading to nothing when this box cannot open a window."""

    def close(self) -> None:
        """Release the figure."""


class NullFrame:
    """A coordinate system that accepts every verb and draws nothing — what the default hands back.

    TOTAL BY CONSTRUCTION, and that is the whole of its job: a producer declares its figure ONCE,
    unconditionally, and "does this box draw?" is answered by which canvas it built rather than by
    a branch at every drawing call. A frame that dropped a verb would move that branch back, so
    every verb of :class:`Frame` — including the ones an adapter refuses to DRAW — is here.

    THE RECT AND THE PROJECTION ARE KEPT, because they are the description rather than the drawing:
    a producer (or a test) can still read the coordinate system it asked for, and a frame with no
    library behind it is still the shape the adapters were asked for.
    """

    def __init__(self, *, rect: Rect, projection: str) -> None:
        """Carry the placement nothing is drawn on."""
        self.rect = rect
        self.projection = projection

    def set_title(self, text: str, *, label_id: str | None = None, lines: Sequence[TitleLine] = ()) -> None:
        """Accepted and ignored."""

    def set_xlabel(self, text: str, *, label_id: str | None = None) -> None:
        """Accepted and ignored."""

    def set_ylabel(self, text: str, *, label_id: str | None = None) -> None:
        """Accepted and ignored."""

    def set_limits(self, *, x: tuple[float, float] | None = None, y: tuple[float, float] | None = None) -> None:
        """Accepted and ignored."""

    def set_ticks(self, *, x: Ticks | None = None, y: Ticks | None = None) -> None:
        """Accepted and ignored."""

    def set_equal_aspect(self, *, on: bool = True) -> None:
        """Accepted and ignored."""

    def set_axis_off(self, *, off: bool = True) -> None:
        """Accepted and ignored."""

    def grid(self, *, on: bool = True) -> None:
        """Accepted and ignored."""

    def legend(self, *, on: bool = True) -> None:
        """Accepted and ignored."""

    def draw_line(self, series: Series) -> None:
        """Accepted and ignored."""

    def draw_markers(self, series: Series) -> None:
        """Accepted and ignored."""

    def draw_bars(self, bars: Bars) -> None:
        """Accepted and ignored."""

    def draw_patches(self, parts: Sequence[Patch], scale: Scale | None = None) -> None:
        """Accepted and ignored."""

    def draw_circles(self, circles: Sequence[Circle], *, layer: str | None = None) -> None:
        """Accepted and ignored; a *layer* outside the vocabulary is refused."""
        del circles
        layers.checked(layer)

    def draw_segments(self, segments: Sequence[Segment], *, layer: str | None = None) -> None:
        """Accepted and ignored; a *layer* outside the vocabulary is refused."""
        del segments
        layers.checked(layer)

    def draw_labels(self, labels: Sequence[Label], *, layer: str | None = None) -> None:
        """Accepted and ignored; a *layer* outside the vocabulary is refused."""
        del labels
        layers.checked(layer)

    def draw_field(self, field: Field) -> None:
        """Accepted and ignored."""

    def draw_grid(self, grid: Grid) -> None:
        """Accepted and ignored."""

    def draw_samples(self, samples: Samples) -> None:
        """Accepted and ignored."""

    def draw_contours(self, contours: Contours) -> None:
        """Accepted and ignored."""

    def draw_grid_contours(self, contours: GridContours) -> None:
        """Accepted and ignored."""

    def draw_vectors(self, vectors: Vectors) -> None:
        """Accepted and ignored."""

    def draw_mesh_field(self, field: MeshField) -> None:
        """Accepted and ignored."""

    def draw_image(self, image: Image) -> None:
        """Accepted and ignored."""

    def draw_colorbar(self, bar: Colorbar) -> None:
        """Accepted and ignored — the range a drawing adapter must be able to read is not read here.

        An adapter that DRAWS the bar refuses an unpinned range; this one has nothing to read it for,
        and raising would make a description refuse to exist rather than refuse to be drawn.
        """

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


class NullRenderer:
    """The DEFAULT renderer: every verb accepted, nothing drawn, no plotting library involved.

    WHY DRAWS-NOTHING IS THE DEFAULT AND NOT AN ERROR. A sweep, a batch or an unattended report runs
    on boxes where no plotting library is installed, and the alternatives to this class are both
    worse: make a plotting library a hard dependency of every consumer, or scatter ``if plot:``
    branches through every producer so that "draw me this" and "decide whether to draw" are the same
    line of code. Here a producer declares its figure ONCE, unconditionally, and the renderer decides
    whether that figure becomes a file, a window, or nothing at all — the decision lives at the one
    place that built the renderer.

    IT RESOLVES FRAMES BY THE SAME RULE THE ADAPTERS DO. :func:`_place` is called here too — and
    :func:`_place_3d` for a 3D one, so both arities are placed and refused by one rule each — and a
    description that would raise against matplotlib raises identically against nothing: a batch that
    runs unattended on a box with no plotting library is exactly where a figure that cannot be drawn
    must still be caught, and "it only fails where it is drawn" would be a surprise saved for the
    one machine nobody is watching.

    It is also the renderer a TEST passes: a function that takes a renderer can be driven with this
    one and its drawing calls are then an executed, assertion-free part of the covered code path
    rather than a branch nobody runs.

    EXAMPLE (the whole of it — a producer needs no other import)::

        renderer = NullRenderer()
        renderer.frame().set_title('no window, no file, no library')
    """

    def __init__(self) -> None:
        """Build an empty canvas — the frames a producer creates are the only thing it holds."""
        self._frames: list[NullFrame | NullFrame3D] = []
        self.frame_axis: FrameAxis | None = None
        self.page: tuple[float, float] | None = None

    def set_frame_axis(self, axis: FrameAxis) -> None:
        """Kept, and nothing drawn: the axis is the description."""
        self.frame_axis = axis

    def set_page(self, *, width: float, height: float) -> None:
        """Kept, checked by the rule the adapters read."""
        self.page = _page(width, height)

    def frame(
        self,
        *,
        rect: Rect | None = None,
        projection: str | None = None,
        sharex: Frame | None = None,
        sharey: Frame | None = None,
    ) -> NullFrame:
        """Create a frame that accepts every verb and draws nothing, and return it.

        The placement is resolved by the shared rule (:func:`_place`), so the rect a twin inherits,
        the projection a frame is built in and every refusal are the same ones the drawing adapters
        apply — a figure declared on a box with no plotting library is the figure that would have
        been drawn.
        """
        placement = _place(rect=rect, projection=projection, sharex=sharex, sharey=sharey)
        frame = NullFrame(rect=placement.rect, projection=placement.projection)
        self._frames.append(frame)
        return frame

    def frame_3d(self, *, rect: Rect | None = None, unit: str | None = None) -> NullFrame3D:
        """Create a 3D coordinate system that accepts every verb and draws nothing, and return it.

        THE BOX THAT DRAWS NOTHING IS WHERE THIS MATTERS MOST: a batch that renders conductor
        previews declares them unconditionally, and the placement — and the refusal of the very
        request ``frame(projection='3d')`` is — is resolved by the same rule the drawing adapters
        read (:func:`_place_3d`).
        """
        placement = _place_3d(rect=rect)
        frame = NullFrame3D(rect=placement.rect, projection=placement.projection, unit=unit)
        self._frames.append(frame)
        return frame

    @property
    def frames(self) -> tuple[NullFrame | NullFrame3D, ...]:
        """Every frame this canvas holds, in creation order."""
        return tuple(self._frames)

    def save(self, path: Path | str) -> Path | None:
        """Write nothing, and answer ``None`` rather than the path it was handed.

        A caller may branch on the return value to mean "the file is there", so answering the path
        would be the declaration-that-lies shape in miniature -- one boolean's worth of it.
        """

    def show(self, *, interactive: bool = True) -> None:
        """Accepted and ignored — there is no window without a plotting library, and no pretense."""

    def close(self) -> None:
        """Accepted and ignored, because nothing was opened."""


from lab_commons.viz.animation import animate  # noqa: E402 -- the frame-sequence writer reads Figure from above
