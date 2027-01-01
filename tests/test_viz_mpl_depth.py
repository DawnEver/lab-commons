"""A 3D frame saved through matplotlib: the picture in the axes shows what is nearest, the text around it is text."""

import re
import zlib
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from lab_commons.viz import Colorbar, FrameAxis, Mesh, MeshLevel, PerFrame, Scale, Series, Style

pytest.importorskip('matplotlib')

from matplotlib.backend_bases import MouseEvent
from mpl_toolkits.mplot3d import proj3d
from PIL import Image as PILImage

from lab_commons.viz import mpl_frame_3d
from lab_commons.viz.depth import Camera, Shading, Surface, render
from lab_commons.viz.mpl import MplRenderer
from lab_commons.viz.mpl_frame_3d import MplFrame3D

_QUAD = [[0, 1, 2, 3]]


def _bar(z: float, *, along: int, color: str, **more: object) -> Mesh:
    """A flat bar through the origin at height *z*, along x (0) or y (1)."""
    corners = np.array([[-1.0, -0.2, z], [1.0, -0.2, z], [1.0, 0.2, z], [-1.0, 0.2, z]])
    return Mesh(vertices=corners if along == 0 else corners[:, [1, 0, 2]], faces=_QUAD, color=color, **more)


def _from_above(renderer: MplRenderer) -> MplFrame3D:
    frame = renderer.frame_3d(rect=(0.0, 0.0, 1.0, 1.0))
    frame.set_limits(x=(-1.0, 1.0), y=(-1.0, 1.0), z=(-1.0, 1.0))
    frame.set_view(elev=90.0, azim=-90.0)
    frame.axes.set_axis_off()
    return frame


def _pixel(renderer: MplRenderer, frame: MplFrame3D, point: tuple[float, ...]) -> tuple[int, int]:
    """Where matplotlib itself puts *point*, as a row and a column of the whole canvas."""
    x, y, _ = proj3d.proj_transform(*point, frame.axes.get_proj())
    column, up = frame.axes.transData.transform((x, y))
    return round(renderer.figure.bbox.height - up - 0.5), round(column - 0.5)


def _drawn(renderer: MplRenderer) -> np.ndarray:
    renderer.figure.canvas.draw()
    return np.asarray(renderer.figure.canvas.buffer_rgba())[..., :3].astype(int)


@pytest.fixture
def renderer() -> MplRenderer:
    made = MplRenderer(Style(figure_size=(3.0, 3.0), dpi=100))
    yield made
    made.close()


@pytest.mark.parametrize('turned', [False, True])
def test_the_nearer_of_two_crossing_bars_is_seen_where_they_cross(renderer: MplRenderer, *, turned: bool) -> None:
    """Matplotlib's own collections drew the one added last here, whatever its height."""
    frame = _from_above(renderer)
    bars = [_bar(0.5, along=0, color='#ff0000'), _bar(-0.5, along=1, color='#0000ff')]
    frame.draw_meshes(bars[::-1] if turned else bars)
    picture = _drawn(renderer)
    assert np.argmax(picture[_pixel(renderer, frame, (0.0, 0.0, 0.5))]) == 0
    assert np.argmax(picture[_pixel(renderer, frame, (0.0, 0.8, -0.5))]) == 2, 'and the lower one beside it'


@pytest.mark.parametrize('kind', ['ortho', 'persp'])
def test_the_picture_lies_where_matplotlib_puts_the_axes(renderer: MplRenderer, kind: str) -> None:
    """A mark drawn by the raster falls on the pixel matplotlib's own projection names, for either eye."""
    frame = renderer.frame_3d()
    frame.set_limits(x=(0.0, 4.0), y=(-1.0, 1.0), z=(0.0, 2.0))
    frame.set_box_aspect((4.0, 2.0, 2.0))
    frame.set_view(elev=20.0, azim=-35.0)
    frame.axes.set_proj_type(kind)
    point = (3.5, 0.5, 1.75)
    frame.draw_markers(Series(x=point[:1], y=point[1:2], z=point[2:], color='#ff00ff', size=4.0, marker='s'))
    picture = _drawn(renderer)
    marked = np.argwhere((picture[..., 0] > 200) & (picture[..., 1] < 60) & (picture[..., 2] > 200))
    assert marked.mean(axis=0) == pytest.approx(_pixel(renderer, frame, point), abs=1.0)


@pytest.mark.parametrize('focal', [None, 0.7, 2.5])
def test_the_camera_turns_and_does_not_shear(renderer: MplRenderer, focal: float | None) -> None:
    """With each axis drawn to one scale, the directions the light is reckoned in stand square and alike."""
    frame = renderer.frame_3d()
    frame.set_limits(x=(0.0, 4.0), y=(-1.0, 1.0), z=(0.0, 2.0))
    frame.set_box_aspect((4.0, 2.0, 2.0))
    frame.set_view(elev=25.0, azim=40.0)
    if focal is not None:
        frame.axes.set_proj_type('persp', focal_length=focal)
    view = frame.picture.camera(1.0).view
    square = view @ view.T
    assert square / square[0, 0] == pytest.approx(np.eye(3), abs=1e-9)
    eye = np.array([np.cos(np.radians(40.0)), np.sin(np.radians(40.0)), np.tan(np.radians(25.0))])
    assert view[2] / np.linalg.norm(view[2]) == pytest.approx(eye / np.linalg.norm(eye))


def test_a_frame_opens_with_parallel_sight_lines(renderer: MplRenderer) -> None:
    """Two equal bars at two heights are drawn equally long from above."""
    frame = _from_above(renderer)
    frame.draw_meshes([_bar(0.9, along=0, color='#ff0000')])
    high = _drawn(renderer)
    other = MplRenderer(renderer.style)
    lower = _from_above(other)
    lower.draw_meshes([_bar(-0.9, along=0, color='#ff0000')])
    assert np.array_equal(high, _drawn(other))
    other.close()


def test_the_last_of_several_views_is_the_one_drawn(renderer: MplRenderer) -> None:
    frame = renderer.frame_3d(unit='mm')
    frame.set_view(elev=90.0, azim=-90.0, name='top')
    frame.set_view(elev=20.0, azim=-35.0, name='side', label_id='terms.side')
    assert (frame.axes.elev, frame.axes.azim, frame.unit) == (20.0, -35.0, 'mm')


#: A wedge with no symmetry, so a turn the wrong way about or a shift before the turn is another picture.
_WEDGE = np.array([[0.0, 0.0, 0.0], [0.9, 0.0, 0.0], [0.0, 0.5, 0.0], [0.1, 0.1, 0.4]])
_SIDES = np.array([[0, 2, 1], [0, 1, 3], [1, 2, 3], [2, 0, 3]])
#: A quarter turn about z, then a shift.
_QUARTER = np.array([[0.0, -1.0, 0.0, 0.25], [1.0, 0.0, 0.0, -0.5], [0.0, 0.0, 1.0, 0.125]])


def _quarter(points: np.ndarray) -> np.ndarray:
    """What :data:`_QUARTER` does, coordinate by coordinate."""
    x, y, z = points.T
    return np.stack([0.25 - y, x - 0.5, z + 0.125], axis=1)


@pytest.mark.parametrize(
    'look',
    [
        {'color': '#cc7744'},
        {'color': '#cc7744', 'alpha': 0.5},
        {'edgecolor': '#000000'},
        {'values': np.array([0.0, 1.0, 2.0, 3.0]), 'scale': Scale(vmin=0.0, vmax=3.0)},
        {'values': np.array([0.0, 1.0, 2.0, 3.0]), 'at': 'face'},
    ],
    ids=['solid', 'clear', 'wires', 'per node', 'per face'],
)
def test_a_placed_mesh_is_the_picture_of_its_moved_copy(look: dict[str, object]) -> None:
    """Drawn in axes nobody gave limits, so the axes too must hold it where it stands."""
    values = {'values': look['values']} if 'values' in look else {}
    level = MeshLevel(_WEDGE, _SIDES, **values)
    placed = Mesh(_WEDGE, _SIDES, placement=_QUARTER, levels=(level,), **look)
    moved = Mesh(_quarter(_WEDGE), _SIDES, levels=(replace(level, points=_quarter(_WEDGE)),), **look)
    pictures = []
    for mesh in (placed, moved, replace(placed, placement=None)):
        made = MplRenderer(Style(figure_size=(3.0, 3.0), dpi=100))
        frame = made.frame_3d()
        frame.draw_meshes([mesh])
        frame.axes.set_axis_off()
        pictures.append((_drawn(made), frame.axes.get_xlim()))
        made.close()
    (seen, reach), (expected, limits), (_, unplaced) = pictures
    assert np.array_equal(seen, expected)
    assert reach == limits != unplaced
    assert np.array_equal(placed.placed(placed.levels[0].points), moved.levels[0].points)


def test_a_placement_turns_the_way_a_right_hand_does() -> None:
    """A sixth of a turn about a slanted line, against the rotation formula, through the bare raster."""
    axis, angle, shift = np.array([1.0, 2.0, 2.0]) / 3.0, np.pi / 3.0, np.array([0.2, -0.1, 0.3])
    moved = np.array(
        [
            p * np.cos(angle) + np.cross(axis, p) * np.sin(angle) + axis * (axis @ p) * (1.0 - np.cos(angle)) + shift
            for p in _WEDGE
        ]
    )
    x, y, z = axis
    cross = np.array([[0.0, -z, y], [z, 0.0, -x], [-y, x, 0.0]])
    turn = np.eye(3) + np.sin(angle) * cross + (1.0 - np.cos(angle)) * cross @ cross
    points, faces = Mesh(_WEDGE, _SIDES, placement=np.column_stack([turn, shift])).indexed()
    assert points == pytest.approx(moved, abs=1e-12)
    camera = Camera.orthographic(window=(-1.0, 1.0, -1.0, 1.0), size=(80, 80), elev=30.0, azim=-60.0)
    drawn, copy = (render([Surface(p, faces, color=(0.8, 0.4, 0.2))], camera).astype(int) for p in (points, moved))
    assert drawn[..., 3].any()
    assert np.abs(drawn - copy).max() <= 1


def test_limits_nobody_stated_hold_everything_drawn(renderer: MplRenderer) -> None:
    frame = renderer.frame_3d()
    frame.draw_lines([Series(x=[-3.0, 0.0], y=[1.0, 2.0], z=[0.0, 0.5])])
    frame.draw_markers(Series(x=[5.0], y=[np.nan], z=[7.0]))
    frame.draw_markers(Series(x=[5.0], y=[4.0], z=[7.0]))
    for limits, ends in (
        (frame.axes.get_xlim(), (-3, 5)),
        (frame.axes.get_ylim(), (1, 4)),
        (frame.axes.get_zlim(), (0, 7)),
    ):
        assert limits[0] <= ends[0] < ends[1] <= limits[1]
        assert limits[1] - limits[0] < 1.2 * (ends[1] - ends[0]), 'the origin was held as well, and nothing is there'


def test_the_legend_has_one_place_and_a_sign_for_everything(renderer: MplRenderer) -> None:
    """Matplotlib's search for a free place is never started: it did not end on a large model."""
    frame = renderer.frame_3d()
    frame.draw_meshes([_bar(0.0, along=0, color='#ff0000', label='bar'), _bar(0.1, along=1, color='#00ff00')])
    frame.draw_meshes([Mesh(vertices=np.eye(3), faces=[[0, 1, 2]], values=[0.0, 1.0, 2.0], label='field')])
    frame.draw_markers(Series(x=[0.0], y=[0.0], z=[0.0], marker='^', label='mark'))
    frame.axes.plot([0.0, 1.0], [0.0, 1.0], [0.0, 1.0], label='by hand')
    frame.legend()
    legend = frame.axes.get_legend()
    assert [text.get_text() for text in legend.get_texts()] == ['bar', 'field', 'mark', 'by hand']
    renderer.figure.canvas.draw()
    box, axes = legend.get_window_extent(), frame.axes.bbox
    assert (box.x0 + box.x1) / 2 > (axes.x0 + axes.x1) / 2
    assert (box.y0 + box.y1) / 2 > (axes.y0 + axes.y1) / 2
    frame.legend(on=False)
    assert frame.axes.get_legend() is None


@pytest.mark.parametrize('suffix', ['.svg', '.pdf'])
def test_a_vector_file_holds_the_bodies_as_one_picture_and_the_text_as_text(
    renderer: MplRenderer, tmp_path: Path, suffix: str
) -> None:
    frame = renderer.frame_3d()
    frame.set_title('two bars')
    frame.set_xlabel('x (mm)')
    frame.draw_meshes([_bar(0.5, along=0, color='#ff0000'), _bar(-0.5, along=1, color='#0000ff')])
    written = renderer.save(tmp_path / f'bars{suffix}')
    assert written is not None
    held = written.read_bytes()
    if suffix == '.svg':
        assert held.count(b'<image') == 1
        assert b'<!-- two bars -->' in held, 'a text is glyphs under its own words'
        assert b'<!-- x (mm) -->' in held
        return
    assert held.count(b'/Subtype /Image') == 2, 'the picture and its opacity'
    # the last byte of a stream may be the carriage return the pattern takes for a line's end: what is there is enough
    pages = [
        zlib.decompressobj().decompress(part)
        for part in re.findall(rb'stream\r?\n(.*?)\r?\nendstream', held, re.DOTALL)
        if part[:1] == b'x'
    ]
    assert any(b'BT' in page and b'Tf' in page for page in pages), 'the page writes its text'


def test_a_tight_save_makes_the_picture_once(
    renderer: MplRenderer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such a save draws the figure once to measure it and once to write it."""
    made = []
    real = mpl_frame_3d.render
    monkeypatch.setattr(mpl_frame_3d, 'render', lambda *a, **k: made.append(1) or real(*a, **k))
    renderer.frame_3d().draw_meshes([_bar(0.0, along=0, color='#ff0000')])
    renderer.save(tmp_path / 'one.png')
    assert made == [1]


def test_a_movie_shows_each_frame_s_values(tmp_path: Path) -> None:
    renderer = MplRenderer(Style(figure_size=(3.0, 3.0), dpi=60))
    renderer.set_frame_axis(FrameAxis(name='t', quantity='time', values=[0.0, 1.0]))
    frame = _from_above(renderer)
    corners = np.array([[-1.0, -1.0, 0.0], [1.0, -1.0, 0.0], [1.0, 1.0, 0.0], [-1.0, 1.0, 0.0]])
    values = PerFrame([[0.0] * 4, [1.0] * 4])
    scale = Scale(cmap='gray', vmin=0.0, vmax=1.0)
    frame.draw_meshes([Mesh(vertices=corners, faces=_QUAD, values=values, scale=scale)])
    written = renderer.save(tmp_path / 'field.gif')
    with PILImage.open(written) as movie:
        shades = []
        for index in range(2):
            movie.seek(index)
            shades.append(movie.convert('L').getpixel((90, 90)))
    assert shades[0] < 40
    assert shades[1] > 215


def test_the_color_bar_leaves_the_z_axis_its_numbers() -> None:
    renderer = MplRenderer()
    frame = renderer.frame_3d()
    frame.set_zlabel('z (mm)')
    scale = Scale(vmin=0.0, vmax=1.0, label='T')
    frame.draw_meshes([Mesh(vertices=np.eye(3), faces=[[0, 1, 2]], values=[0.0, 0.5, 1.0], scale=scale)])
    frame.draw_colorbar(Colorbar(scale=scale))
    renderer.figure.canvas.draw()
    bar = next(axes for axes in renderer.figure.axes if axes is not frame.axes)
    assert frame.axes.zaxis.label.get_window_extent().x1 < bar.bbox.x0
    renderer.close()


@pytest.mark.parametrize('marker', ['o', 's', '^', 'x', '+', '*', 'D'])
def test_every_marker_is_drawn_about_its_point(renderer: MplRenderer, marker: str) -> None:
    frame = _from_above(renderer)
    frame.draw_markers(Series(x=[0.0], y=[0.0], z=[0.0], marker=marker, size=20.0, color='#ff0000'))
    rows, columns = np.nonzero(_drawn(renderer)[..., 1] < 128)
    row, column = _pixel(renderer, frame, (0.0, 0.0, 0.0))
    assert (rows.min() + rows.max()) / 2 == pytest.approx(row, abs=4.0)
    assert (columns.min() + columns.max()) / 2 == pytest.approx(column, abs=1.5)
    assert 20 <= np.ptp(columns) <= 46


def test_a_figure_of_one_space_frame_has_a_page_to_be_read_on(tmp_path: Path) -> None:
    """It fills a square as wide as the style's page, no larger file than a chart's by default; its text is as large."""
    wide = max(Style().figure_size)
    for dpi in (100, 250):
        renderer = MplRenderer(Style(dpi=dpi))
        frame = renderer.frame_3d()
        frame.set_title('one')
        assert renderer.figure.get_size_inches().tolist() == [wide, wide]
        assert frame.axes.get_position().width > 0.9
        assert frame.axes.title.get_fontsize() == pytest.approx(MplRenderer().frame().axes.title.get_fontsize())
        frame.draw_meshes([_bar(0.0, along=0, color='#ff0000')])
        with PILImage.open(renderer.save(tmp_path / f'{dpi}.png')) as picture:
            assert 0.9 * wide * dpi < max(picture.size) < 1.3 * wide * dpi


def test_the_page_is_given_back_and_a_stated_one_is_kept() -> None:
    """A second frame, a style with a size of its own and a stated page each leave the figure as it was."""
    renderer = MplRenderer()
    space = renderer.frame_3d()
    renderer.frame(rect=(0.7, 0.7, 0.2, 0.2))
    assert tuple(renderer.figure.get_size_inches()) == Style().figure_size
    chart = MplRenderer().frame_3d(rect=None)
    assert space.axes.get_position().width < chart.axes.get_position().width
    assert tuple(MplRenderer(Style(figure_size=(4.0, 3.0))).frame_3d().axes.figure.get_size_inches()) == (4.0, 3.0)
    stated = MplRenderer()
    stated.set_page(width=12.0, height=4.0)
    stated.frame_3d()
    assert tuple(stated.figure.get_size_inches()) == (12.0, 4.0)
    large = MplRenderer()
    large.set_page(width=16.0, height=16.0)
    assert large.frame_3d().axes.get_position().width > 0.9  # a stated page is filled as the given one is
    stacked = MplRenderer()
    first, second = stacked.frame_3d(), stacked.frame_3d()
    assert first.axes.get_position().y0 > second.axes.get_position().y1
    assert stacked.figure.get_size_inches()[0] == Style().figure_size[0]


def test_a_window_draws_a_coarse_picture_while_it_turns(renderer: MplRenderer, monkeypatch: pytest.MonkeyPatch) -> None:
    """The mouse goes down and moves: fewer pixels, one sample each. It is let go: the whole picture again."""
    asked = []
    real = mpl_frame_3d.render
    monkeypatch.setattr(
        mpl_frame_3d, 'render', lambda *a, **k: asked.append((a[1].size[0], k['shading'].supersample)) or real(*a, **k)
    )
    frame = _from_above(renderer)
    frame.draw_meshes([_bar(0.0, along=0, color='#ff0000')])
    canvas = renderer.figure.canvas
    canvas.draw()
    for name, x in (('button_press_event', 150), ('motion_notify_event', 170), ('button_release_event', 170)):
        event = MouseEvent(name, canvas, x, 150, button=1)
        canvas.callbacks.process(name, event)
        canvas.draw()
    whole = Shading().supersample
    assert asked[0] == (300, whole)
    assert (150, 1) in asked
    assert asked[-1] == (300, whole)
    assert asked.index((150, 1)) > 0
