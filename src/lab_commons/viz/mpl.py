"""The matplotlib adapter — importing THIS module is what opts a consumer in.

This is the canvas half of :mod:`lab_commons.viz`: the matplotlib ``Figure``, the style applied to
it, the palette cursor its frames share, the lifecycle verbs -- and :meth:`MplRenderer.frame`, which
creates the :class:`~lab_commons.viz.mpl_frame.MplFrame` that every draw verb belongs to. The
vocabulary module imports no plotting library at all; this one imports matplotlib at module scope, so
the import itself is the opt-in, and it is paid for by the ``viz-mpl`` extra. ``NO-LAZY-IMPORT`` is
why nothing here defers that import into a function: a deferred import makes the import graph a guess
for every reader and every cost model, and the honest spelling of "optional" is an OPTIONAL MODULE a
consumer names explicitly.

WHAT LIVES HERE BESIDE THE RENDERER, and why it is this module rather than the vocabulary one:
:func:`enable_interactive_backend`, :func:`is_interactive_backend` and :func:`show_or_save` are the
family's whole display policy -- the ONE place that knows GUI toolkits exist, whether a window may
open, and whether a figure is a file, a window or both. They are here because they are matplotlib's
answers: the scene recorder has no dead-canvas failure mode to guard against (its output is a
document an interactive viewer draws), and a policy shared with an adapter that cannot fail that way
would be a policy nobody could check.
"""

from __future__ import annotations

import math
import os
from collections.abc import Iterator, Sequence
from itertools import count
from pathlib import Path
from typing import Final

import matplotlib as mpl
import matplotlib.pyplot as plt
from matplotlib import animation, font_manager
from matplotlib.axes import Axes
from matplotlib.figure import Figure

from lab_commons.viz import Frame, FrameAxis, Style
from lab_commons.viz._placement import Rect, _page, _place, _place_3d, _stacked
from lab_commons.viz.mpl_frame import Animations, MplFrame
from lab_commons.viz.mpl_frame_3d import MplFrame3D, leave_room
from lab_commons.viz.style import plot_style

__all__ = [
    'MplRenderer',
    'apply_style',
    'enable_interactive_backend',
    'is_interactive_backend',
    'show_or_save',
]

#: The backends that CANNOT open a window. Lower-case, because ``mpl.get_backend()`` casing varies
#: while matplotlib normalizes its backend names case-insensitively.
_NONINTERACTIVE_BACKENDS: Final = frozenset({'agg', 'pdf', 'ps', 'svg', 'cairo', 'template'})

#: This library's own name for each coordinate system the vocabulary declares. ONE row per name in
#: :data:`~lab_commons.viz.PROJECTIONS`, and the lookup is what turns an unknown name into a
#: ``KeyError`` here rather than a figure drawn in the wrong system.
#:
#: ``cartesian`` IS ``None`` because matplotlib's default axes ARE the rectilinear system and its
#: projection registry has no entry for them: handing a name to ``add_axes`` that the registry
#: cannot resolve is an error, so the absence of a name is the spelling.
#: The file suffixes an animation is written as, and the matplotlib writer each needs.
_MOVIES: Final[dict[str, str]] = {'.gif': 'pillow', '.mp4': 'ffmpeg'}
#: The metadata key a saved vector picture holds its time under, by suffix: left out, so that one picture is one file.
_TIME_STAMP: Final[dict[str, str]] = {'.svg': 'Date', '.pdf': 'CreationDate'}
_MPL_PROJECTIONS: Final[dict[str, str | None]] = {'cartesian': None, 'polar': 'polar'}


def _opened(projection: str, sharex: Frame | None, sharey: Frame | None) -> dict[str, object]:
    """The keyword arguments matplotlib opens an axes with: its projection and the two shares.

    THE SHARES ARE TRANSLATED, NOT PASSED THROUGH. A shared frame's axis is an ``Axes`` of THIS
    adapter, so a frame from the other one has none to hand over -- refused by NAME here rather than
    by an ``AttributeError`` three frames later, because mixing the two adapters in one figure is a
    mistake worth reading about rather than a stack trace to decode.
    """
    for shared in (sharex, sharey):
        if shared is not None and not isinstance(shared, MplFrame):
            msg = f'a frame can share an axis only with a frame of its own adapter, not {type(shared).__name__}'
            raise TypeError(msg)
    return {
        'projection': _MPL_PROJECTIONS[projection],
        'sharex': None if sharex is None else sharex.axes,
        'sharey': None if sharey is None else sharey.axes,
    }


def _twin_of(base: Frame) -> Axes:
    """The axes of a twin frame -- matplotlib's own ``twinx`` of *base*, or a refusal by name."""
    if not isinstance(base, MplFrame):
        msg = f'a frame can be drawn over only a frame of its own adapter, not {type(base).__name__}'
        raise TypeError(msg)
    return base.axes.twinx()


#: Families that hold Chinese, those drawn with a brush first as the default's Times is: Office, Windows, Linux, macOS.
_CHINESE: Final = (
    'STFangsong', 'FangSong', 'SimSun', 'Noto Serif SC', 'Noto Serif CJK SC', 'Songti SC', 'Source Han Serif SC',
    'Microsoft YaHei', 'Noto Sans SC', 'Noto Sans CJK SC', 'PingFang SC', 'Source Han Sans SC', 'WenQuanYi Zen Hei',
    'SimHei',
)  # fmt: skip


def _families(wanted: Sequence[str]) -> list[str]:
    """Those of *wanted* this box has, in their order, and a family of its own that holds Chinese where none does.

    A family the box lacks is no error to matplotlib: each of its letters becomes an empty box in the saved picture.
    So a text in Chinese is drawn with what the box has, whichever family was asked for. A box with none of *wanted*
    gets the names as they are, for matplotlib to put its own in their place.
    """
    here = set(font_manager.get_font_names())
    held = [family for family in wanted if family in here]
    if not any(family in _CHINESE for family in held):
        held += [family for family in _CHINESE if family in here][:1]
    return held or list(wanted)


def apply_style(style: Style | None = None) -> None:
    """Apply *style* to matplotlib's ``rcParams`` — the ONE place the family's figure style is set.

    THIS FUNCTION IS THE SINGLE SOURCE OF TRUTH FOR FIGURE TYPOGRAPHY, and it earns that name by
    replacing a shape that had already drifted: several trees wiring ``rcParams`` by hand, with the
    same keys and different values, so two figures from the same family stopped matching and no
    disagreement was visible in any one of them. A style is a typed object now; restyling is
    ``Style(font_size=18)`` rather than a free-form dictionary, and a key that is not a real
    ``rcParam`` is a dataclass field that does not exist rather than a ``KeyError`` at plot time.

    THE COLORS AND SIZES ARE THE TABLE'S. Background, axis, grid, ticks, text, line width and the
    label, title and tick sizes come from ``plot_style.toml``'s row for ``style.theme``
    (:func:`lab_commons.viz.style.plot_style`); the type sizes there are stated at the table's
    ``font_size`` and scale with ``style.font_size``, so a projector figure stays in proportion.

    ``rcParams`` IS PROCESS-GLOBAL AND THIS DOES NOT PRETEND OTHERWISE. matplotlib resolves a text
    element's family and size from the global table when the figure is DRAWN, so there is no
    per-figure typography to set and the last style applied wins for everything drawn afterwards.
    That is the library's semantics; the repair is to apply one style in one place, which is this
    function, rather than to subtract from the library.
    """
    chosen = Style() if style is None else style
    look = plot_style(chosen.theme)
    sized = chosen.font_size / look.font_size
    mpl.rcParams.update(
        {
            'axes.unicode_minus': True,
            'figure.constrained_layout.use': True,
            'figure.figsize': chosen.figure_size,
            'figure.dpi': chosen.dpi,
            'font.family': _families(chosen.font_family),
            'font.size': chosen.font_size,
            'font.weight': chosen.font_weight,
            'axes.labelweight': chosen.font_weight,
            'axes.titleweight': chosen.font_weight,
            'figure.titleweight': chosen.font_weight,
            'axes.titlesize': look.title_size * sized,
            'axes.labelsize': look.label_size * sized,
            'xtick.labelsize': look.tick_size * sized,
            'ytick.labelsize': look.tick_size * sized,
            'figure.titlesize': look.title_size * sized,
            'legend.fontsize': chosen.font_size,
            'figure.facecolor': look.figure_background,
            'savefig.facecolor': look.figure_background,
            'axes.facecolor': look.axes_background,
            'axes.edgecolor': look.axis,
            'axes.linewidth': look.axis_width,
            'axes.labelcolor': look.text,
            'axes.titlecolor': look.text,
            'text.color': look.text,
            'grid.color': look.grid,
            'grid.linewidth': look.grid_width,
            'xtick.color': look.tick,
            'ytick.color': look.tick,
            'xtick.labelcolor': look.text,
            'ytick.labelcolor': look.text,
            'xtick.major.width': look.tick_width,
            'ytick.major.width': look.tick_width,
            'lines.linewidth': look.line_width,
            'lines.markersize': look.marker_size,
            'legend.facecolor': look.axes_background,
            'legend.edgecolor': look.grid,
            'legend.labelcolor': look.text,
        }
    )


def enable_interactive_backend() -> bool:
    """Switch matplotlib to an available INTERACTIVE (GUI) backend for on-screen plots.

    Tries the common GUI backends in order and returns ``True`` as soon as one activates, so the
    caller may call ``plt.show()``. When NONE is available -- a headless / CI / bare-Windows box with
    no Qt or Tk -- it returns ``False`` without forcing anything, so the caller can honestly degrade
    to SAVING figures instead of calling ``plt.show()`` on the Agg canvas, which only emits the
    confusing "FigureCanvasAgg is non-interactive, and thus cannot be shown" warning and displays
    nothing. ``switch_backend`` raises when a backend's GUI toolkit is not importable, so a returned
    ``True`` means the backend really loaded, not just that its name was set.

    A NON-INTERACTIVE ``MPLBACKEND`` DECLARED IN THE ENVIRONMENT WINS: it is the process owner's
    statement that no window may open (a test harness sets ``Agg``), and a plotting request does not
    override it. MEASURED 2026-10-05: a light test run opened a live TkAgg window on the user's
    desktop because this function ignored that declaration.
    """
    declared = os.environ.get('MPLBACKEND', '').strip().lower()
    if declared in _NONINTERACTIVE_BACKENDS:
        return False
    for backend in ('QtAgg', 'Qt5Agg', 'TkAgg', 'MacOSX', 'GTK4Agg', 'wxAgg'):
        try:
            plt.switch_backend(backend)
        except Exception:  # noqa: BLE001, S112 -- a missing toolkit OR a display that cannot open is "try the next"
            continue
        if mpl.get_backend().lower() not in _NONINTERACTIVE_BACKENDS:
            return True
    return False


def is_interactive_backend() -> bool:
    """True when the LIVE matplotlib backend is a GUI (showable) backend right now."""
    return mpl.get_backend().lower() not in _NONINTERACTIVE_BACKENDS


#: The panel a lone 3D frame fills of its page: all but the line of the title; and how much further off (points) its
#: axes' numbers stand.
_SPACE_ROOM = 6.0
_SPACE_PANEL: Final[Rect] = (0.0, 0.0, 1.0, 0.95)


#: A range narrower than this share of its own values holds round-off alone: what it plots is constant.
_FLAT = 1e-9


def _widen_flat_axes(figure: Figure) -> None:
    """Show a constant that carries round-off as the constant it is: 5 % either side, not round-off wide.

    matplotlib widens a range only when it is exactly empty, so a 6 V trace moving by 1e-12 V was drawn on an axis
    reading "0" at an offset of ``1e-11+6``. A limit a producer stated is left alone.
    """
    for axes in figure.axes:
        for low, high, scaled, limit in (
            (*axes.dataLim.intervalx, axes.get_autoscalex_on(), axes.set_xlim),
            (*axes.dataLim.intervaly, axes.get_autoscaley_on(), axes.set_ylim),
        ):
            size = max(abs(low), abs(high))
            if scaled and math.isfinite(size) and 0.0 < high - low <= _FLAT * size:
                limit(low - 0.05 * size, high + 0.05 * size)


def show_or_save(
    fig: Figure,
    out_path: Path | str | None = None,
    *,
    interactive: bool = False,
    dpi: int = 150,
) -> Path | None:
    """Save a figure, show it, or both — and never ``plt.show()`` on a dead canvas.

    ``plt.show()`` runs ONLY when the caller asked for interactive display AND the live backend is
    actually a GUI backend at THIS moment (any code path may have switched the process-global backend
    to Agg in between -- a headless box, a prior save-only figure). Otherwise the run degrades to
    files instead of emitting the confusing "FigureCanvasAgg is non-interactive, and thus cannot be
    shown" warning and showing nothing. Every renderer routes its show/save tail through here so no
    plotting site can reintroduce the bug.

    SAVING AND SHOWING ARE NOT ALTERNATIVES, and the name's ``or`` is historical. A version of this
    function returned from the show branch before it could ever write the file, so asking for a
    window DISCARDED the output -- measured on a run whose every same-config sibling without the
    interactive flag wrote its PNG and which wrote none. In a workflow where a figure IS an output,
    that is the code disagreeing with the workflow's own stated rule, and the code was wrong.

    THE SAVE COMES FIRST, which is the half that is not merely tidiness. ``plt.show()`` BLOCKS until
    the window is closed, so a figure saved afterwards is one a Ctrl-C at the window never gets.
    Written first, the file is on disk before the caller is handed a window they may kill.

    ONE PICTURE IS ONE FILE: a vector file holds no time of its making and no random id, so a picture
    of unchanged facts is the same file again and a store or a comparison by content sees it is.

    Returns the saved path when a file was written -- INCLUDING when a window was also shown -- and
    ``None`` when there was nothing to write. A show that was asked for and could not happen is not
    reported here: this function returns where the figure went, not whether a window appeared, and
    the Agg fallback above is the documented degrade.
    """
    out = None
    if out_path is not None:
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        stamp = _TIME_STAMP.get(out.suffix.lower())
        # an SVG's ids are random unless salted: with one salt they follow the content alone
        with mpl.rc_context({'svg.hashsalt': 'lab_commons.viz'}):
            fig.savefig(out, dpi=dpi, bbox_inches='tight', metadata={stamp: None} if stamp else None)

    if interactive and is_interactive_backend():
        # `plt.show()` blocks and then the window owns the figure's lifetime, so this branch does
        # NOT close it -- closing a shown figure is what produced the "window flashes and vanishes"
        # shape on backends that return from `show()` immediately.
        plt.show()
        return out

    plt.close(fig)
    return out


class MplRenderer:
    """A matplotlib figure — THE CANVAS, and the frames a producer creates on it.

    Attributes:
        style: the :class:`~lab_commons.viz.Style` this canvas was built with.
        figure: the matplotlib ``Figure`` itself -- the adapter's own escape hatch. A consumer that
            imported this module has matplotlib already, so a figure-level call the vocabulary does
            not carry (a figure legend over two twin axes, a ``suptitle``) is reachable without
            rebuilding anything by hand.

    """

    def __init__(self, style: Style | None = None, *, fps: float = 10.0) -> None:
        """Build one empty canvas: apply the style, then create the matplotlib figure it draws on.

        THE STYLE IS APPLIED HERE because matplotlib resolves type from the process-global
        ``rcParams`` at draw time -- see :func:`apply_style` for the consequence, which is stated
        rather than worked around.

        THE LAYOUT ENGINE IS TURNED OFF FOR THIS FIGURE, and that is a decision about what a frame
        IS rather than a style override. A figural layout engine places axes nobody placed; every
        frame of this canvas carries its own geometry, so the engine has nothing to decide -- and
        matplotlib says so on every draw of a figure whose axes were all added by hand ("there are
        no gridspecs with layoutgrids"), which a batch would then print for every figure it writes.
        A consumer that wants the engine back for this figure asks for it by name::

            renderer.figure.set_layout_engine('constrained')   # its own call, its own consequence

        NO FRAME IS CREATED HERE, and that is the difference between a canvas and a picture: a
        producer that wants a two-panel figure creates both of its frames, and one that wants a
        single panel creates the one -- an implicit default axes would be a third panel nobody asked
        for, exactly on the figures that grew past one.
        """
        self.style = Style() if style is None else style
        apply_style(self.style)
        self.figure = plt.figure(figsize=self.style.figure_size, dpi=self.style.dpi)
        self.figure.set_layout_engine('none')
        self._drawn: Iterator[int] = count()
        self._frames: list[MplFrame | MplFrame3D] = []
        self._placed: list[MplFrame | MplFrame3D] = []
        self._grown = 1.0
        self._animations: Animations = []
        self.fps = fps
        self.frame_axis: FrameAxis | None = None
        self.page: tuple[float, float] | None = None

    def set_frame_axis(self, axis: FrameAxis) -> None:
        """Declare the axis the frames run over -- see :meth:`lab_commons.viz.Figure.set_frame_axis`.

        A ``.gif`` or ``.mp4`` :meth:`save` then steps every per-frame artist through it at ``fps``, the axis
        value shown as ``name = value`` at the canvas's top left; any other format draws frame 0.
        """
        self.frame_axis = axis

    def set_page(self, *, width: float, height: float) -> None:
        """Give the figure the size it states (inches) -- see :meth:`lab_commons.viz.Figure.set_page`."""
        self.page = _page(width, height)
        self.figure.set_size_inches(*self.page)

    def frame(
        self,
        *,
        rect: Rect | None = None,
        projection: str | None = None,
        sharex: Frame | None = None,
        sharey: Frame | None = None,
    ) -> MplFrame:
        """Create a coordinate system on this canvas — see :meth:`lab_commons.viz.Figure.frame`.

        THE PLACEMENT IS NOT DECIDED HERE. Which rect a frame occupies, which coordinate system it
        is built in and whether it is a twin axis are the vocabulary's rules, resolved once in
        :func:`lab_commons.viz._placement._place` so both adapters apply the same ones; this method only
        translates the answer into matplotlib objects.

        A STATED RECT IS THE AXES' BOX, exactly, and a frame that named none gets the canvas's own
        panel — matplotlib's subplot geometry, with the room a normal plot leaves for its own labels
        and title around it; several that named none are stacked in one column (:meth:`_stack`).
        Those are the two statements a producer can make, and they are drawn as
        the two different things they are rather than as one rectangle with a default.

        A TWIN IS BUILT BY ``Axes.twinx()`` RATHER THAN BY A SECOND ``add_axes`` AT THE SAME RECT.
        matplotlib's own twin carries the whole treatment -- the y axis on the right, an invisible x
        axis, a transparent patch, the base's y ticks moved left, and a joined pair whose position
        follows its base's. Assembling that by hand, or leaving two independent axes to coincide
        today and drift apart the moment either moved, is what this call is for.
        """
        placement = _place(rect=rect, projection=projection, sharex=sharex, sharey=sharey)
        if placement.twin_of is not None:
            axes = _twin_of(placement.twin_of)
        elif placement.rect is None:
            axes = self.figure.add_subplot(**_opened(placement.projection, sharex, sharey))
        else:
            axes = self.figure.add_axes(placement.rect, **_opened(placement.projection, sharex, sharey))
        frame = MplFrame(
            axes=axes,
            rect=placement.rect,
            projection=placement.projection,
            style=self.style,
            drawn=self._drawn,
            animations=self._animations,
        )
        self._frames.append(frame)
        if placement.rect is None and placement.twin_of is None:
            self._stack(frame)
        self._give_page()
        return frame

    def frame_3d(self, *, rect: Rect | None = None, unit: str | None = None) -> MplFrame3D:
        """Create a 3D coordinate system on this canvas — see :meth:`lab_commons.viz.Figure.frame_3d`.

        THE AXES ARE BUILT WITH ``projection='3d'``, which is matplotlib's own name for the system —
        and the reason :meth:`~lab_commons.viz.Frame` cannot carry it is not this library's: the two
        arities promise different verbs, so the vocabulary declares two protocols and this method is
        the one door into the second.

        IMPORTING THIS MODULE IS WHAT MAKES THAT PROJECTION RESOLVABLE. matplotlib learns the name
        ``'3d'`` when ``mpl_toolkits.mplot3d`` is imported, which is what
        :mod:`lab_commons.viz.mpl_frame_3d` does at module scope: the import that draws 3D is the
        import that registers it, so there is no second place to forget.

        THE PLACEMENT IS NOT DECIDED HERE, for the reason :meth:`frame` gives: a stated rect is this
        axes' box and one that named none gets the canvas's own panel, resolved once in
        :func:`lab_commons.viz._placement._place_3d` for every canvas that can build one. The unit is kept on the
        frame and drawn nowhere: a reader of the picture is told it by the axis labels.
        """
        placement = _place_3d(rect=rect)
        axes = (
            self.figure.add_subplot(projection='3d')
            if placement.rect is None
            else self.figure.add_axes(placement.rect, projection='3d')
        )
        frame = MplFrame3D(
            axes=axes,
            rect=placement.rect,
            projection=placement.projection,
            unit=unit,
            style=self.style,
            drawn=self._drawn,
            animations=self._animations,
        )
        self._frames.append(frame)
        if placement.rect is None:
            self._stack(frame)
        self._give_page()
        return frame

    def _stack(self, frame: MplFrame | MplFrame3D) -> None:
        """Place *frame* among those the canvas places: a lone one keeps its panel, several form a column.

        An axes moved by ``set_position`` leaves the layout, which a tight save reads to find what to keep, so it is
        put back.
        """
        self._placed.append(frame)
        if len(self._placed) == 1:
            return
        rects, self._grown = _stacked(len(self._placed))
        for placed, rect in zip(self._placed, rects, strict=True):
            placed.axes.set_position(rect)
            placed.axes.set_in_layout(True)

    def _give_page(self) -> None:
        """Size a page nobody stated: the style's, as many times as high as the column needs.

        A LONE 3D FRAME FILLS ITS PAGE, a square as wide as the style's: a body in space is read by its small parts, and
        a chart's panel left it some five hundred pixels. Only the producer knows that a body needs more of them, and
        states the page (:meth:`set_page`): a library that enlarged every picture would enlarge every file and every
        image of a movie. A second frame of any kind gives the page back.
        """
        first = self._frames[0]
        stated = self.page is not None
        spacious = isinstance(first, MplFrame3D) and (stated or self.style.figure_size == Style.figure_size)
        if spacious and len(self._frames) == 1:
            if not stated:
                self.figure.set_size_inches(*[max(self.style.figure_size)] * 2)
            leave_room(first.axes, _SPACE_ROOM)
            if first.rect is None:
                first.axes.set_position(_SPACE_PANEL)
                first.axes.set_in_layout(True)
            return
        if spacious:
            leave_room(first.axes, 0.0)
            if first.rect is None and len(self._placed) == 1:
                first.axes.set_position(first.axes.get_subplotspec().get_position(self.figure))
                first.axes.set_in_layout(True)
        if not stated and (spacious or len(self._placed) > 1):
            width, height = self.style.figure_size
            self.figure.set_size_inches(width, height * self._grown)

    @property
    def frames(self) -> tuple[MplFrame | MplFrame3D, ...]:
        """Every frame this canvas holds, in creation order — the escape hatch for a kept-nowhere one."""
        return tuple(self._frames)

    def save(self, path: Path | str) -> Path | None:
        """Write the figure — and never open a window, which is the batch-run tail.

        Routed through :func:`show_or_save` so there is ONE place the display invariant lives: this
        call is ``interactive=False`` by construction, so a batch that saves cannot pop a window on
        an unattended box, and the resolution is the style's (see the protocol).
        """
        if Path(path).suffix.lower() in _MOVIES:
            return self._animate(Path(path))
        _widen_flat_axes(self.figure)
        return show_or_save(self.figure, path, dpi=self.style.dpi)

    def _animate(self, path: Path) -> Path:
        """Write the canvas as a movie over its frame axis, one image per axis value."""
        axis = self.frame_axis
        if axis is None:
            msg = f'a {path.suffix} animates over the frame axis, and none is declared: set_frame_axis(FrameAxis(...))'
            raise ValueError(msg)
        wrong = sorted({frames for frames, _ in self._animations if frames != len(axis)})
        if wrong:
            msg = f'the frame axis {axis.name!r} has {len(axis)} values and PerFrame values hold {wrong}'
            raise ValueError(msg)
        writer = _MOVIES[path.suffix.lower()]
        if not animation.writers.is_available(writer):
            msg = f'writing {path.suffix} needs the {writer!r} movie writer, absent on this box; write a .gif instead'
            raise RuntimeError(msg)
        values = [float(value) for value in axis.values]  # pyright: ignore[reportGeneralTypeIssues]
        caption = self.figure.text(0.01, 0.99, '', ha='left', va='top')

        def show(index: int) -> None:
            for _, update in self._animations:
                update(index)
            caption.set_text(f'{axis.name} = {values[index]:.4g}')

        path.parent.mkdir(parents=True, exist_ok=True)
        movie = animation.FuncAnimation(self.figure, show, frames=len(values))  # pyright: ignore[reportArgumentType]
        movie.save(path, writer=writer, fps=self.fps, dpi=self.style.dpi)
        plt.close(self.figure)
        return path

    def show(self, *, interactive: bool = True) -> None:
        """Display the figure, degrading to nothing when this box cannot open a window."""
        _widen_flat_axes(self.figure)
        show_or_save(self.figure, None, interactive=interactive)

    def close(self) -> None:
        """Release the figure."""
        plt.close(self.figure)
