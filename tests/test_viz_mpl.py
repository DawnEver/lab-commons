"""``lab_commons.viz.mpl`` — the matplotlib adapter, and the family's whole display policy.

MATPLOTLIB IS AN OPTIONAL EXTRA, so this module DEGRADES rather than stranding the suite when the
``viz-mpl`` extra is not installed: a module-scope ``pytest.importorskip`` leaves the file
collectable, which is the shape the kit's own collection census classifies as a DEGRADE rather than
as an error. It is deliberately not a ``skip`` mark, because a mark is not a guard -- the module body
runs before pytest can read one.

NO WINDOW IS EVER OPENED HERE, and Agg is selected for exactly that reason before any figure is
built -- a suite that pops a window on somebody's desktop is a suite that gets run nowhere. It is
also what makes the degrade path testable rather than assumed: under Agg a show CANNOT happen, and
every assertion below is about what happens instead.

THE FRAME VERBS ARE MEASURED ON THE ARTISTS THEY LEAVE, never on the call returning: a verb that
returned without drawing anything would satisfy every protocol and produce an empty picture, which
no signature can catch. THE SHAPES ARE MEASURED THE SAME WAY -- a panel grid by the limits its
frames share, a twin axis by the axes matplotlib actually built under it -- because "the picture has
four panels" is a claim about the figure and not about the code that asked for it.
"""

from __future__ import annotations

import itertools
from pathlib import Path

import numpy as np
import pytest
from _viz_figure import (
    _GRID,
    _SAMPLES,
    PANEL_RECTS,
    draw_continuum,
    draw_everything,
    draw_panels,
    draw_polar,
    draw_space,
    draw_twin,
)

from lab_commons.viz import (
    Colorbar,
    Contours,
    DisplayArray,
    Figure,
    Frame,
    Frame3D,
    Grid,
    Label,
    MeshField,
    Patch,
    PerFrame,
    Samples,
    Scale,
    Series,
    Style,
    Ticks,
    Vectors,
)

pytest.importorskip('matplotlib')

import matplotlib as mpl

from lab_commons.viz import mpl as viz_mpl

mpl.use('Agg')


def test_the_adapter_satisfies_both_protocols() -> None:
    """The adapter is checked against the SAME contracts the vocabulary declares, canvas and frame."""
    renderer = viz_mpl.MplRenderer()
    assert isinstance(renderer, Figure)
    assert isinstance(renderer.frame(), Frame)
    assert renderer.figure.get_size_inches().tolist() == [8.0, 6.0]
    renderer.close()


def test_the_shared_description_reaches_the_canvas() -> None:
    """Every subject in the shared description leaves an artist behind — measured on the figure.

    A count of artists is the honest reading here: a verb that returned without drawing anything
    would satisfy the protocol and produce an empty picture, which no signature can catch.

    ``images`` AND ``collections`` ARE TWO DIFFERENT DRAWINGS, which is the split this tier now
    carries: the grid map is a RASTER (one image over the array's rectangle) and the point cloud is a
    COLLECTION of marks at their own coordinates — and each draws its own color bar, so the canvas
    below holds the frame plus four bars rather than the frame plus two.
    """
    renderer = viz_mpl.MplRenderer()
    frame = renderer.frame()
    draw_everything(frame)
    axes = frame.axes
    assert len(axes.lines) >= 4, 'the chart, the waveform traces and the wire are lines'
    assert len(axes.patches) >= 3, 'two winding patches and a coil-side circle'
    assert len(axes.texts) >= 1, 'the label'
    assert len(axes.images) == 1, 'the masked grid map is a raster, not a pile of marks'
    assert axes.collections, 'the point cloud is a collection of marks'
    assert axes.quiver, 'the vector field is its own artist, not a pile of annotations'
    assert len(renderer.figure.axes) == 5, 'the grid and the cloud each owe a color bar'
    renderer.close()


def test_a_vectors_width_is_in_points_and_not_a_share_of_the_axes() -> None:
    """A shaft of 0.6 points was drawn 0.6 of the axes wide: one patch over the whole figure, whatever lay under it."""

    def inked(vectors: Vectors | None) -> int:
        renderer = viz_mpl.MplRenderer()
        frame = renderer.frame()
        frame.set_limits(x=(0.0, 4.0), y=(0.0, 4.0))
        if vectors is not None:
            frame.draw_vectors(vectors)
        renderer.figure.canvas.draw()
        page = np.asarray(renderer.figure.canvas.buffer_rgba())[..., :3]
        renderer.close()
        return int((page != 255).any(axis=-1).sum())

    arrows = Vectors(x=[1.0, 2.0], y=[1.0, 2.0], u=[1.0, 1.0], v=[0.0, 0.0], color='#000000', width=0.6)
    drawn = inked(arrows) - inked(None)
    page = viz_mpl.MplRenderer()
    pixels = float(np.prod(page.figure.canvas.get_width_height()))
    page.close()
    assert 0 < drawn < 0.01 * pixels


def test_a_panel_grid_shares_the_axes_every_panel_named() -> None:
    """FOUR FRAMES ON ONE CANVAS, and the sharing measured by what a reader would see.

    A limit set on the first panel is the limit of all four.

    Reading ``get_shared_x_axes().joined(...)`` would be reading matplotlib's bookkeeping; reading
    the LIMITS is reading the picture. Both directions are set, because a share that only propagated
    one way would look linked and compare wrongly.
    """
    renderer = viz_mpl.MplRenderer()
    draw_panels(renderer)
    top_left, top_right, bottom_left, bottom_right = renderer.frames

    assert [frame.rect for frame in renderer.frames] == list(PANEL_RECTS)
    assert len(renderer.figure.axes) == 4, 'four frames are four axes'
    top_left.set_limits(x=(0.0, 5.0), y=(0.0, 9.0))
    for frame in (top_right, bottom_left, bottom_right):
        assert frame.axes.get_xlim() == (0.0, 5.0), 'a panel does not share the x axis it named'
        assert frame.axes.get_ylim() == (0.0, 9.0), 'a panel does not share the y axis it named'
    assert [frame.axes.get_title() for frame in (top_left, top_right)] == ['panel 0', 'panel 1']
    renderer.close()


def test_a_twin_axis_is_a_second_scale_on_the_same_pixels() -> None:
    """THE SHAPE ``twinx`` ASKS FOR, measured on the axes matplotlib built.

    One rect, two axes, the second one's y on the right, no second x axis, and a transparent patch
    so the first frame's drawing is not covered by the one drawn over it.
    """
    renderer = viz_mpl.MplRenderer()
    draw_twin(renderer)
    torque, power = renderer.frames

    assert power.rect == torque.rect, 'a twin is drawn over the frame it shares an x axis with'
    assert len(renderer.figure.axes) == 2, 'a twin is a second axes, not a second figure'
    assert power.axes.get_position().bounds == torque.axes.get_position().bounds
    assert power.axes.yaxis.get_ticks_position() == 'right', 'the second scale overprints the first'
    assert power.axes.yaxis.get_label().get_text() == 'power (kW)'
    assert power.axes.xaxis.get_visible() is False, 'a twin is not a second x axis'
    assert power.axes.patch.get_visible() is False, 'an opaque twin hides the frame under it'

    torque.set_limits(x=(0.0, 5000.0))
    power.set_limits(y=(-1.0, 1.0))
    assert power.axes.get_xlim() == (0.0, 5000.0), 'the twin does not share the x axis'
    assert torque.axes.get_ylim() != (-1.0, 1.0), 'the twin does not have its own y scale'
    renderer.close()


def test_a_named_rect_is_the_axes_box_and_an_unnamed_one_is_the_canvas_own_panel() -> None:
    """The two placement statements, measured on the axes matplotlib built.

    A STATED RECT IS EXACT — a producer computing a panel grid gets those panels, to the fraction.
    A frame that named none gets matplotlib's own subplot geometry, which is the box a normal plot
    leaves for its own labels: drawing that frame as if it had named the whole canvas is what puts
    a title outside the picture, and it is why the canvas decides rather than inventing a rect.
    """
    renderer = viz_mpl.MplRenderer()
    placed = renderer.frame(rect=(0.0, 0.0, 0.5, 1.0))
    unplaced = renderer.frame()
    placed.draw_line(Series(x=[0.0, 1.0], y=[0.0, 1.0]))
    unplaced.draw_line(Series(x=[0.0, 1.0], y=[1.0, 0.0]))

    assert tuple(placed.axes.get_position().bounds) == (0.0, 0.0, 0.5, 1.0)
    left, bottom, width, height = (float(value) for value in unplaced.axes.get_position().bounds)
    assert (left, bottom, width, height) != (0.0, 0.0, 1.0, 1.0), 'the canvas invented a rect'
    assert left > 0.0, 'the frame the canvas placed is flush with the left edge'
    assert left + width < 1.0, 'the frame the canvas placed is flush with the right edge'
    assert bottom > 0.0, 'the frame the canvas placed is flush with the bottom'
    assert bottom + height < 1.0, 'the frame the canvas placed is flush with the top'
    renderer.close()


def test_a_polar_frame_is_built_as_a_polar_axes() -> None:
    """The projection is the LIBRARY's, so the frame is asked what it became rather than assumed.

    ``axes.name`` is matplotlib's own answer, and the trace is on it: a frame that was built
    cartesian would draw the same numbers as a circle-less spiral, which no protocol can catch.
    """
    renderer = viz_mpl.MplRenderer()
    draw_polar(renderer)
    star = renderer.frames[0]
    assert star.projection == 'polar'
    assert star.axes.name == 'polar'
    assert star.axes.lines, 'the star trace was not drawn'
    assert star.axes.get_title() == 'slot EMF star'
    assert star.rect is None, 'a frame that names no rect is placed by the canvas'
    renderer.close()


def test_a_3d_frame_is_built_as_an_axes3d() -> None:
    """THE THIRD AXIS, measured on the axes matplotlib actually built under the frame.

    The three limits, the camera, the box aspect and the z label are one picture's worth of reasons
    for this frame to be a protocol of its own, so all four are read here -- a frame that was built
    in the plane would draw the same numbers from above and no signature can catch that.
    ``axes.name`` is the library's own answer, which is the reading the polar frame's test takes too.
    """
    renderer = viz_mpl.MplRenderer()
    draw_space(renderer)
    frame = renderer.frames[0]

    assert isinstance(frame, Frame3D)
    assert isinstance(frame, Frame) is False, 'the two arities are one contract, and half its verbs lie'
    assert frame.projection == '3d'
    assert frame.axes.name == '3d', 'the frame was built in the plane and would draw from above'
    assert frame.axes.get_title() == 'conductors in space'
    assert frame.axes.get_zlabel() == 'z (mm)', 'the third axis lost its label'
    assert frame.axes.get_zlim() == (0.0, 2.0), 'the z limit the description stated is not the drawn one'
    assert (frame.axes.elev, frame.axes.azim) == (22.0, 35.0), 'the camera did not move'
    # THE BOX ASPECT IS READ AS THE RATIO, because this library normalizes it to the figure's own
    # shape on the way in: the statement that survives is "z is drawn 0.7 as long as x", not the triple.
    _x, _y, z = frame.axes.get_box_aspect()
    assert z / frame.axes.get_box_aspect()[0] == pytest.approx(0.7, abs=1e-9)
    picture = frame.picture
    assert [len(kind) for kind in (picture.strokes, picture.stamps, picture.surfaces)] == [3, 1, 1]
    rows = [text.get_text() for text in frame.axes.get_legend().get_texts()]
    assert rows == ['phase U', 'phase V', 'weld node', 'cell'], 'one row a group, in the order they were drawn'
    renderer.close()


def test_the_3d_subject_reaches_the_saved_file(tmp_path: Path) -> None:
    """One artifact for a canvas whose only frame is 3D — written, non-empty, no window."""
    renderer = viz_mpl.MplRenderer()
    draw_space(renderer)
    out = renderer.save(tmp_path / 'space.png')
    assert out is not None
    assert out.is_file()
    assert out.stat().st_size > 0
    assert len(renderer.figure.axes) == 1, 'the 3D frame is one axes, not a panel and a leftover'
    renderer.close()


def test_a_trace_in_space_is_refused_on_a_plane_frame() -> None:
    """THE COORDINATE CANNOT BE QUIETLY DROPPED: this library's ``plot(x, y)`` would drop the z.

    The failure the refusal prevents is a picture that looks drawn: the space curve would come out as
    its own projection onto the plane, and nothing in the figure would say a coordinate had gone. The
    refusal is per CALL, so the rest of the figure still draws.
    """
    frame = viz_mpl.MplRenderer().frame()
    with pytest.raises(ValueError, match='trace in space'):
        frame.draw_line(Series(x=[0.0, 1.0], y=[0.0, 1.0], z=[0.0, 1.0]))
    with pytest.raises(ValueError, match='trace in space'):
        frame.draw_markers(Series(x=[0.0], y=[0.0], z=[0.0]))
    frame.draw_line(Series(x=[0.0, 1.0], y=[0.0, 1.0]))
    assert frame.axes.lines, 'the refusal took the rest of the figure down with it'


def test_a_plane_trace_is_refused_on_a_3d_frame() -> None:
    """The other half of the arity contract: a trace with no z drawn at z = 0 invents a coordinate."""
    renderer = viz_mpl.MplRenderer()
    frame = renderer.frame_3d()
    with pytest.raises(ValueError, match='carries no z'):
        frame.draw_lines((Series(x=[0.0, 1.0], y=[0.0, 1.0]),))
    with pytest.raises(ValueError, match='carries no z'):
        frame.draw_markers(Series(x=[0.0], y=[0.0]))
    frame.draw_lines((Series(x=[0.0, 1.0], y=[0.0, 1.0], z=[0.0, 1.0]),))
    assert frame.picture.strokes, 'the refusal took the rest of the figure down with it'
    renderer.close()


def test_one_collection_is_one_legend_row() -> None:
    """A set of traces drawn as ONE artist carries ONE label, so two in one call are refused by name.

    The alternative is the silent one: a collection has a single legend label, so a call holding two
    groups would draw one of them and drop the other's row without anything saying so. The remedy --
    one call per group -- is what the shared description does, and what the consumer's own 3D figure
    wants (one row per phase).
    """
    frame = viz_mpl.MplRenderer().frame_3d()
    with pytest.raises(ValueError, match='ONE legend row'):
        frame.draw_lines(
            (
                Series(x=[0.0, 1.0], y=[0.0, 1.0], z=[0.0, 1.0], label='phase U'),
                Series(x=[0.0, 1.0], y=[1.0, 0.0], z=[0.0, 1.0], label='phase V'),
            )
        )


def test_the_palette_cursor_is_the_canvas_of_BOTH_frame_classes() -> None:
    """A trace in space takes the color AFTER a trace in the plane, on one canvas.

    This is what makes the shared cursor a rule rather than a coincidence: the two frame classes of
    this adapter are two readers of ONE ``_next_color``, so the n-th artist's palette position is a
    property of the FIGURE whichever arity drew it -- and a second copy of that arithmetic in the 3D
    frame would hand the first trace in space the color the plane frame already used.
    """
    renderer = viz_mpl.MplRenderer()
    flat, space = renderer.frame(), renderer.frame_3d()
    flat.draw_line(Series(x=[0.0, 1.0], y=[0.0, 1.0]))
    space.draw_lines((Series(x=[0.0, 1.0], y=[0.0, 1.0], z=[0.0, 1.0]),))

    assert flat.axes.lines[0].get_color() == Style().palette[0]
    assert space.picture.strokes[0].color == mpl.colors.to_rgb(Style().palette[1])
    renderer.close()


def test_the_palette_cursor_belongs_to_the_canvas_and_not_to_a_frame() -> None:
    """Two frames of one canvas take DIFFERENT colors, which is what a twin axis needs.

    On a twin the two frames draw over the same pixels, so a per-frame cursor would give the second
    series the first one's color -- not a repeated color, an unreadable one. The cursor is the
    canvas's, so the n-th artist of the figure takes the n-th palette entry whichever frame drew it.
    """
    renderer = viz_mpl.MplRenderer()
    first, second = renderer.frame(), renderer.frame(rect=(0.0, 0.5, 1.0, 0.5))
    first.draw_line(Series(x=[0.0, 1.0], y=[0.0, 1.0]))
    second.draw_line(Series(x=[0.0, 1.0], y=[1.0, 0.0]))
    assert first.axes.lines[0].get_color() == Style().palette[0]
    assert second.axes.lines[0].get_color() == Style().palette[1]
    renderer.close()


def test_the_new_verbs_land_on_the_figure_they_describe() -> None:
    """Each added verb is measured by the ARTIST it leaves, not by the call returning.

    THE THREE THAT ARE NOT A COUNT OF EXISTING ARTISTS: ticks replace the axis's own locator, the
    contour is a collection with no fill, and a quiet axis (an empty label list) must still be
    tickED -- a figure that answered that with "no ticks" would move the marks the caller kept.
    """
    renderer = viz_mpl.MplRenderer()
    frame = renderer.frame()
    frame.set_ticks(
        x=Ticks(positions=[0.0, 1.0], labels=['a', 'b']),
        y=Ticks(positions=[0.0, 2.0], labels=()),
    )
    frame.draw_contours(Contours(x=[0.0, 1.0, 0.0, 1.0], y=[0.0, 0.0, 1.0, 1.0], values=[0.0, 1.0, 1.0, 2.0]))
    assert [text.get_text() for text in frame.axes.get_xticklabels()] == ['a', 'b']
    assert list(frame.axes.get_yticks()) == [0.0, 2.0]
    assert [text.get_text() for text in frame.axes.get_yticklabels()] == ['', ''], 'the ticks are there'
    assert frame.axes.collections, 'the contour lines are a collection'
    renderer.close()


def test_a_grid_map_is_an_image_that_KEEPS_its_voids() -> None:
    """The masked cells reach the artist masked, and the rectangle is the one the grid stated.

    THE VOID IS THE SUBJECT: an array drawn without its mask shows a value the grid never had, and a
    test that asserted only "an image was drawn" would pass on exactly that defect. The extent and
    the row order are checked together, because a map drawn upside down is still a map.
    """
    renderer = viz_mpl.MplRenderer()
    frame = renderer.frame()
    frame.draw_grid(_GRID)
    image = frame.axes.images[0]
    assert image.origin == 'lower', 'row 0 must be the smallest y, whatever the library defaults to'
    assert image.get_extent() == [0.0, 3.0, 0.0, 2.0], 'the image does not cover the grid it was given'
    mask = np.ma.getmaskarray(image.get_array())
    assert mask[1, 1], 'the void was drawn as a value'
    assert not mask[0, 0], 'a cell with a value was drawn as a void'
    assert image.get_clim() == (0.0, 2.5), 'the pinned scale was not honored'
    assert len(renderer.figure.axes) == 2, 'the map owes a color bar'
    renderer.close()


def test_a_point_cloud_is_a_colored_collection_with_its_scale() -> None:
    """The values ride on the collection, its size is the vocabulary's length SQUARED, and it scales.

    The square is the one unit conversion in this adapter: the vocabulary states a mark's size as a
    length and this library takes its area, so a description that says 6 must not draw a 6-point
    area. Both halves are asserted, because a conversion that silently did nothing would look right
    on every description whose sizes happen to be small.
    """
    renderer = viz_mpl.MplRenderer()
    frame = renderer.frame()
    frame.draw_samples(_SAMPLES)
    cloud = frame.axes.collections[0]
    assert list(cloud.get_array()) == [0.0, 1.0, 2.0, 3.0], 'the values are not what the color means'
    assert cloud.get_clim() == (0.0, 3.0), 'the pinned scale was not honored'
    assert list(cloud.get_sizes()) == [36.0], 'the mark size reached the marker as an AREA of 6'
    np.testing.assert_allclose(cloud.get_offsets(), [(0.0, 0.0), (1.0, 1.0), (2.0, 0.5), (3.0, 1.5)])
    assert len(renderer.figure.axes) == 2, 'the cloud owes a color bar'
    renderer.close()


def test_one_size_per_sample_is_honored_as_each_mark_its_own() -> None:
    """A bubble map: the size carries a second quantity, so the marks are not all alike."""
    renderer = viz_mpl.MplRenderer()
    frame = renderer.frame()
    frame.draw_samples(Samples(x=[0.0, 1.0], y=[0.0, 1.0], values=[0.0, 1.0], size=[2.0, 5.0]))
    assert list(frame.axes.collections[0].get_sizes()) == [4.0, 25.0]
    renderer.close()


def test_a_field_map_is_drawn_as_a_surface_through_its_samples() -> None:
    """The CONTINUUM shape: drawn as a filled contour over the samples, never as marks at them.

    This is the half the split decided. Measured here on the artist: a filled contour is a
    collection matplotlib builds from a triangulation, and there is no image and no offset cloud.
    """
    renderer = viz_mpl.MplRenderer()
    draw_continuum(renderer)
    frame = renderer.frames[0]
    assert frame.axes.collections, 'a filled contour is a collection'
    assert not frame.axes.images, 'a continuum is not a raster'
    assert len(renderer.figure.axes) == 2, 'the surface owes a color bar'
    renderer.close()


def test_an_unpinned_color_range_is_refused_rather_than_drawn() -> None:
    """A bar over nothing has no samples to derive a range from, and says so by name."""
    with pytest.raises(ValueError, match='vmin'):
        viz_mpl.MplRenderer().frame().draw_colorbar(Colorbar(scale=Scale(cmap='viridis', label='L')))


def test_saving_writes_a_file_and_opens_no_window(tmp_path: Path) -> None:
    """The batch tail: a path back, a non-empty file, and no window however headless the box."""
    renderer = viz_mpl.MplRenderer()
    draw_everything(renderer.frame())
    out = renderer.save(tmp_path / 'figure.png')
    assert out == tmp_path / 'figure.png'
    assert out is not None
    assert out.is_file()
    assert out.stat().st_size > 0


def test_every_frame_of_a_canvas_reaches_the_saved_file(tmp_path: Path) -> None:
    """A multi-panel canvas is ONE artifact: saving writes the whole figure, not the last frame."""
    renderer = viz_mpl.MplRenderer()
    draw_panels(renderer)
    out = renderer.save(tmp_path / 'panels.png')
    assert out is not None
    assert out.is_file()
    assert out.stat().st_size > 0
    assert len(renderer.figure.axes) == 4, 'the saved figure lost the panels it was asked for'


@pytest.mark.parametrize('suffix', ['.svg', '.pdf', '.png'])
def test_one_description_is_one_file(suffix: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same picture saved twice, at two times, is the same bytes: no time of making, no random id."""
    written = []
    for index, epoch in enumerate(('1700000000', '1800000000')):  # the time matplotlib would write
        monkeypatch.setenv('SOURCE_DATE_EPOCH', epoch)
        renderer = viz_mpl.MplRenderer()
        draw_panels(renderer)
        out = tmp_path / f'{index}{suffix}'
        renderer.save(out)
        written.append(out.read_bytes())
    assert written[0] == written[1]


def test_one_description_takes_the_same_colors_every_time() -> None:
    """The palette position is a function of one figure, not of what an earlier figure did."""
    first, second = viz_mpl.MplRenderer(), viz_mpl.MplRenderer()
    for renderer in (first, second):
        renderer.frame().draw_line(Series(x=[0.0, 1.0], y=[0.0, 1.0]))
    assert first.frames[0].axes.lines[0].get_color() == Style().palette[0]
    assert second.frames[0].axes.lines[0].get_color() == Style().palette[0]
    first.close()
    second.close()


def test_a_noninteractive_backend_is_never_talked_into_a_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """The process owner's declaration wins: a harness that sets Agg must not get a Tk window.

    MEASURED in the tree this policy was ported from -- a light test run opened a live window on the
    user's desktop because the probe ignored the declared backend.
    """
    monkeypatch.setenv('MPLBACKEND', 'Agg')
    assert viz_mpl.enable_interactive_backend() is False
    assert viz_mpl.is_interactive_backend() is False


def test_saving_and_showing_are_not_alternatives(tmp_path: Path) -> None:
    """A window asked for and unavailable must NOT discard the file.

    The bug this pins: a version of the display tail returned from the show branch before writing,
    so asking for a window produced no output at all -- in a workflow where the figure IS an output.
    """
    figure = viz_mpl.MplRenderer().figure
    out = viz_mpl.show_or_save(figure, tmp_path / 'shown.png', interactive=True)
    assert out == tmp_path / 'shown.png'
    assert out is not None
    assert out.is_file()
    assert viz_mpl.is_interactive_backend() is False, 'this test is only meaningful with no window available'


def test_a_show_with_nothing_to_show_returns_no_path() -> None:
    """``None`` means "there was nothing to write", and a dead canvas is not an exception."""
    assert viz_mpl.show_or_save(viz_mpl.MplRenderer().figure, None, interactive=True) is None


@pytest.mark.parametrize(
    ('here', 'wanted', 'drawn'),
    [
        (('Times New Roman', 'STFangsong', 'SimSun'), None, ['Times New Roman', 'STFangsong']),
        (('Times New Roman', 'SimSun', 'Microsoft YaHei'), None, ['Times New Roman', 'SimSun']),
        (('Arial', 'Noto Sans SC'), ('Arial',), ['Arial', 'Noto Sans SC']),
        (('Arial', 'SimHei', 'SimSun'), ('SimHei', 'Arial'), ['SimHei', 'Arial']),
        (('Arial',), ('Arial', 'Gone'), ['Arial']),
        (('DejaVu Sans',), None, ['Times New Roman', 'STFangsong']),
    ],
)
def test_a_figure_is_drawn_in_the_families_the_box_has_and_one_that_holds_chinese(
    here: tuple[str, ...], wanted: tuple[str, ...] | None, drawn: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A box without Office has no STFangsong: its Chinese was drawn as empty boxes though it had six other families."""
    monkeypatch.setattr(viz_mpl.font_manager, 'get_font_names', lambda: list(here))
    before = dict(mpl.rcParams)
    try:
        viz_mpl.apply_style(Style() if wanted is None else Style(font_family=wanted))
        assert mpl.rcParams['font.family'] == drawn
    finally:
        mpl.rcParams.update(before)


def test_chinese_is_drawn_with_letters_wherever_the_box_has_a_family_for_it(
    tmp_path: Path, recwarn: pytest.WarningsRecorder
) -> None:
    """The saved picture misses no glyph; a box with no Chinese family at all cannot, and is told so by matplotlib."""
    renderer = viz_mpl.MplRenderer(Style(font_family=('Times New Roman',)))
    renderer.frame().draw_labels([Label(0.5, 0.5, '\u6548\u7387')])
    renderer.save(tmp_path / 'text.png')
    missing = [str(w.message) for w in recwarn if 'missing from' in str(w.message)]
    holds = set(viz_mpl.font_manager.get_font_names()) & set(viz_mpl._CHINESE)
    assert bool(missing) is not bool(holds)


def test_a_style_sets_the_weight_of_every_text_of_a_figure() -> None:
    """Labels, axis names, ticks and titles are drawn in the one weight; the next style sets it back."""
    try:
        for weight in ('bold', 'normal'):
            renderer = viz_mpl.MplRenderer(Style(font_weight=weight))
            frame = renderer.frame()
            frame.draw_labels([Label(0.5, 0.5, 'a')])
            frame.set_title('t')
            frame.set_xlabel('x')
            axes = renderer.figure.axes[0]
            assert {text.get_fontweight() for text in (*axes.texts, axes.title, axes.xaxis.label)} == {weight}
            assert axes.xaxis.get_major_ticks()[0].label1.get_fontweight() == weight
            renderer.close()
    finally:
        viz_mpl.apply_style()
    with pytest.raises(ValueError, match='font weight'):
        Style(font_weight='heavy')


def test_apply_style_is_the_one_place_rcparams_are_set() -> None:
    """The style object maps onto matplotlib's globals in ONE function, and it is reversible."""
    before = dict(mpl.rcParams)
    try:
        viz_mpl.apply_style(Style(font_size=18.0, figure_size=(4.0, 3.0)))
        assert mpl.rcParams['font.size'] == 18.0
        assert list(mpl.rcParams['figure.figsize']) == [4.0, 3.0]
        viz_mpl.apply_style()
        assert mpl.rcParams['font.size'] == Style().font_size
    finally:
        mpl.rcParams.update(before)


def test_affordances_are_accepted_and_draw_nothing() -> None:
    renderer = viz_mpl.MplRenderer()
    frame = renderer.frame()
    trace = Series(x=np.array([0.0, 1.0]), y=np.array([0.0, 1.0]))
    frame.draw_line(trace)
    drawn = len(frame.axes.get_children())
    frame.pickable(trace, 'a')
    frame.handle(trace, 'b', quantity='length', axis='y', bounds=(0.0, 1.0))
    frame.port(trace, 'c', kind='k')
    assert len(frame.axes.get_children()) == drawn
    space = renderer.frame_3d()
    space.pickable(trace, 'a')
    space.handle(trace, 'b', quantity='length', axis=(0.0, 0.0, 1.0), bounds=(0.0, 1.0))
    space.port(trace, 'c', kind='k')
    with pytest.raises(ValueError, match='inverted or empty'):
        frame.handle(trace, 'b', quantity='length', axis='x', bounds=(1.0, 0.0))
    renderer.close()


def test_a_label_id_is_ignored_and_the_legend_draws_the_label() -> None:
    """The id is for a client with its own text table; the picture reads ``label``."""
    renderer = viz_mpl.MplRenderer()
    frame = renderer.frame()
    frame.draw_line(Series(x=[0.0, 1.0], y=[0.0, 1.0], label='phase U', label_id='terms.phase'))
    frame.legend()
    assert [text.get_text() for text in frame.axes.get_legend().get_texts()] == ['phase U']
    renderer.close()


def test_frames_that_name_no_rect_are_stacked_and_the_figure_grows_with_them() -> None:
    """The canvas decides where such a frame goes, and two on one place are one unreadable picture."""
    renderer = viz_mpl.MplRenderer(Style(figure_size=(8.0, 6.0)))
    lone = renderer.frame()
    alone = lone.axes.get_position().bounds
    twin = renderer.frame(sharex=lone)
    assert lone.axes.get_position().bounds == alone, 'a twin is drawn over its base: it stacks nothing'
    others = [renderer.frame(), renderer.frame_3d(), renderer.frame()]

    boxes = [frame.axes.get_position() for frame in (lone, *others)]
    for upper, lower in itertools.pairwise(boxes):
        assert upper.y0 > lower.y1, 'two frames placed by the canvas overlap'
    assert twin.axes.get_position().bounds == lone.axes.get_position().bounds
    assert all(frame.axes.get_in_layout() for frame in renderer.frames), 'a tight save would cut its labels off'
    width, height = renderer.figure.get_size_inches()
    assert width == 8.0
    assert height > 6.0, 'four panels were squeezed into the height of one'
    renderer.close()


def test_a_stated_rect_keeps_its_place_beside_a_frame_the_canvas_places() -> None:
    """One frame placed by the canvas stacks nothing, whatever else is on the figure."""
    renderer = viz_mpl.MplRenderer()
    stated = renderer.frame(rect=(0.6, 0.6, 0.3, 0.3))
    renderer.frame()
    assert stated.axes.get_position().bounds == pytest.approx((0.6, 0.6, 0.3, 0.3))
    assert tuple(renderer.figure.get_size_inches()) == renderer.style.figure_size
    renderer.close()


def test_a_stated_page_is_the_figures_size_whatever_the_canvas_stacks_on_it() -> None:
    renderer = viz_mpl.MplRenderer(Style(figure_size=(8.0, 6.0)))
    renderer.frame()
    renderer.set_page(width=12.0, height=4.0)
    assert renderer.figure.get_size_inches().tolist() == [12.0, 4.0]
    renderer.frame()
    assert renderer.figure.get_size_inches().tolist() == [12.0, 4.0]
    renderer.close()


def test_a_constant_carrying_round_off_is_drawn_as_a_constant(tmp_path: Path) -> None:
    """The axis reads the value, not the round-off; a small real change and a stated limit keep theirs."""
    renderer = viz_mpl.MplRenderer()
    flat, moving, stated = (renderer.frame() for _ in range(3))
    flat.draw_line(Series([0.0, 1.0, 2.0], [6.0, 6.0 + 1e-12, 6.0]))
    moving.draw_line(Series([0.0, 1.0, 2.0], [6.0, 6.0 + 1e-6, 6.0]))
    stated.draw_line(Series([0.0, 1.0, 2.0], [6.0, 6.0 + 1e-12, 6.0]))
    stated.set_limits(y=(0.0, 12.0))
    renderer.save(tmp_path / 'flat.png')
    assert flat.axes.get_ylim() == pytest.approx((5.7, 6.3))
    low, high = moving.axes.get_ylim()
    assert high - low < 1e-5
    assert stated.axes.get_ylim() == (0.0, 12.0)


def test_a_mesh_field_takes_its_triangles_as_a_display_array() -> None:
    """An array and how a scene sends it draws as the array it holds, and it has no length of its own."""
    renderer = viz_mpl.MplRenderer()
    triangles = DisplayArray(np.array([[0, 1, 2], [0, 2, 3]]))
    field = MeshField(x=[0.0, 1.0, 1.0, 0.0], y=[0.0, 0.0, 1.0, 1.0], triangles=triangles, values=np.arange(4.0))
    renderer.frame().draw_mesh_field(field)
    renderer.close()


def _bar_ends(drawn: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """Record, in *drawn*, which ends every color bar is drawn pointed at."""
    true_bar = mpl.figure.Figure.colorbar

    def recorded(figure: object, *args: object, **keywords: object) -> object:
        drawn.append(str(keywords.get('extend')))
        return true_bar(figure, *args, **keywords)

    monkeypatch.setattr(mpl.figure.Figure, 'colorbar', recorded)


@pytest.mark.parametrize(
    ('vmin', 'vmax', 'ends'),
    [(None, None, 'neither'), (0.0, 3.0, 'neither'), (1.0, None, 'min'), (None, 2.0, 'max'), (1.0, 2.0, 'both')],
)
def test_a_range_narrower_than_its_samples_is_a_bar_pointed_at_the_cut_ends(
    monkeypatch: pytest.MonkeyPatch, vmin: float | None, vmax: float | None, ends: str
) -> None:
    drawn: list[str] = []
    _bar_ends(drawn, monkeypatch)
    scale = Scale(vmin=vmin, vmax=vmax)
    x, y, triangles = [0.0, 1.0, 1.0, 0.0], [0.0, 0.0, 1.0, 1.0], [[0, 1, 2], [0, 2, 3]]
    values = np.arange(4.0)
    renderer = viz_mpl.MplRenderer()
    frame = renderer.frame()
    frame.draw_mesh_field(MeshField(x=x, y=y, triangles=triangles, values=values, scale=scale))
    later = PerFrame([np.full(4, 1.5), values])  # the first picture alone passes no end
    frame.draw_mesh_field(MeshField(x=x, y=y, triangles=triangles, values=later, scale=scale))
    frame.draw_samples(Samples(x=x, y=y, values=[0.0, np.nan, 2.0, 3.0], scale=scale))
    frame.draw_grid(Grid(values=[[0.0, np.nan], [2.0, 3.0]], extent=(0.0, 1.0, 0.0, 1.0), scale=scale))
    square = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)]
    frame.draw_patches([Patch(vertices=square, value=value) for value in (0.0, 3.0)], scale=scale)
    assert drawn == [ends] * 5
    renderer.close()


@pytest.mark.parametrize(('cells', 'pictures'), [(8, 0), (60, 1)])
def test_a_large_map_is_one_picture_inside_a_vector_file(tmp_path: Path, cells: int, pictures: int) -> None:
    # Smooth shading writes one gradient a triangle: 413 MB for a real section's 200 thousand.
    grid = np.arange((cells + 1) ** 2).reshape(cells + 1, -1)
    corners = [grid[:-1, :-1], grid[:-1, 1:], grid[1:, 1:], grid[1:, :-1]]
    a, b, c, d = (corner.ravel() for corner in corners)
    y, x = np.divmod(grid.ravel(), cells + 1)
    renderer = viz_mpl.MplRenderer()
    renderer.frame().draw_mesh_field(
        MeshField(x=x, y=y, triangles=np.vstack([np.c_[a, b, c], np.c_[a, c, d]]), values=np.sin(x) * y)
    )
    renderer.figure.savefig(tmp_path / 'map.svg')
    drawn = (tmp_path / 'map.svg').read_text(encoding='utf-8')
    renderer.close()
    of_the_map = drawn.partition('id="axes_1"')[2].partition('id="axes_2"')[0]
    assert of_the_map.count('<image') == pictures
    assert len(drawn) < 2_000_000, 'thousands of gradients'
