"""The depth raster, held by what an eye checks: which body a pixel shows, that a line is there, that nothing leaks.

No picture is compared byte by byte with a stored one. Coverage is judged against the definition (a pixel's center lies
in the triangle), everything else by a property of a small scene whose answer is known.
"""

from dataclasses import replace

import numpy as np
import pytest

from lab_commons.viz import depth
from lab_commons.viz._coverage import covered, stroked
from lab_commons.viz.depth import Camera, Shading, Stamp, Stroke, Surface, render

_RED, _BLUE, _GREEN = (0.9, 0.1, 0.1), (0.1, 0.1, 0.9), (0.1, 0.8, 0.1)
#: One sample a pixel, flat, unlit but for the light itself: a pixel's color says which body it shows.
_PLAIN = Shading(supersample=1, crease=0.0, key=1.0, sky=0.0, outline=0.0, occlusion=0.0, gloss=0.0)
#: Looking down z on a square of ten units, a hundred pixels each way: ten pixels a unit, y up.
_DOWN = Camera.orthographic(window=(-5.0, 5.0, -5.0, 5.0), size=(100, 100))


def _box(low: tuple[float, ...], high: tuple[float, ...], **look: object) -> Surface:
    ends = np.array([low, high], dtype=float)
    corners = np.stack(np.meshgrid(*ends.T, indexing='ij'), axis=-1).reshape(-1, 3)
    faces = np.array([[0, 1, 3, 2], [4, 6, 7, 5], [0, 4, 5, 1], [2, 3, 7, 6], [0, 2, 6, 4], [1, 5, 7, 3]])
    return Surface(corners, faces, **look)


def _plate(z: float, half: float = 4.0, **look: object) -> Surface:
    corners = np.array([[-half, -half, z], [half, -half, z], [half, half, z], [-half, half, z]])
    return Surface(corners, np.array([[0, 1, 2, 3]]), **look)


def _at(picture: np.ndarray, x: float, y: float) -> np.ndarray:
    """The pixel of :data:`_DOWN` that shows the point *x*, *y*."""
    return picture[round(50 - 10 * y - 0.5), round(50 + 10 * x - 0.5)].astype(int)


def _hue(pixel: np.ndarray) -> str:
    return 'none' if pixel[3] == 0 else ('red', 'green', 'blue')[int(np.argmax(pixel[:3]))]


def test_the_pixels_of_a_triangle_are_those_whose_center_lies_in_it() -> None:
    """Random triangles, slender ones and ones reaching past the picture included, against the definition."""
    rng = np.random.default_rng(7)
    corners = rng.uniform(-20.0, 84.0, (400, 3, 3))
    corners[::4, 2, :2] = corners[::4, 1, :2] + rng.uniform(-1.0, 1.0, (100, 2))
    width, height = 64, 48
    found = np.zeros((len(corners), height * width), dtype=int)
    depths = np.full((len(corners), height * width), np.nan)
    for sample, z, which in covered(corners, width, (0, height)):
        np.add.at(found, (which, sample), 1)
        depths[which, sample] = z
    y, x = np.divmod(np.arange(height * width), width)
    p = np.stack([x + 0.5, y + 0.5], axis=1)
    a, b, c = (corners[:, k, None, :2] for k in range(3))
    sides = [
        (q[..., 0] - o[..., 0]) * (p[:, 1] - o[..., 1]) - (q[..., 1] - o[..., 1]) * (p[:, 0] - o[..., 0])
        for o, q in ((a, b), (b, c), (c, a))
    ]
    inside = np.all(np.array(sides) >= 0, axis=0) | np.all(np.array(sides) <= 0, axis=0)
    assert (found == inside).all()
    total = sum(sides)
    expected = sum(side * corners[:, k, None, 2] for side, k in zip(sides, (2, 0, 1), strict=True)) / total
    assert np.allclose(depths[inside], expected[inside], atol=1e-6)


def test_a_surface_cut_in_triangles_has_no_crack() -> None:
    """Every pixel within the plate is covered, wherever the cuts run."""
    rng = np.random.default_rng(3)
    n = 24
    x, y = np.meshgrid(np.linspace(-4.0, 4.0, n), np.linspace(-4.0, 4.0, n))
    x[1:-1, 1:-1] += rng.uniform(-0.12, 0.12, (n - 2, n - 2))
    y[1:-1, 1:-1] += rng.uniform(-0.12, 0.12, (n - 2, n - 2))
    index = np.arange(n * n).reshape(n, n)
    faces = np.stack([index[:-1, :-1], index[:-1, 1:], index[1:, 1:], index[1:, :-1]], axis=-1).reshape(-1, 4)
    vertices = np.stack([x, y, np.zeros_like(x)], axis=-1).reshape(-1, 3)
    picture = render([Surface(vertices, faces, color=_RED)], _DOWN, shading=_PLAIN)
    assert (picture[10:90, 10:90, 3] == 255).all()
    assert picture[:9, :, 3].max() == 0


def test_two_bars_that_cross_twice_alternate() -> None:
    """A straight bar and one that dives under it: each is before the other once, which no order of bodies can draw."""
    straight = _box((-4.0, -0.5, 0.0), (4.0, 0.5, 1.0), color=_RED)
    path = np.array([[-2.0, -3.0, 2.0], [-2.0, 1.0, 2.0], [2.0, 1.0, -2.0], [2.0, -3.0, -2.0]])
    side = np.array([0.4, 0.4, 0.0])
    bent = Surface(
        np.concatenate([path - side, path + side]), np.array([[k, k + 1, k + 5, k + 4] for k in range(3)]), color=_BLUE
    )
    for bodies in ([straight, bent], [bent, straight]):
        picture = render(bodies, _DOWN, shading=_PLAIN)
        assert _hue(_at(picture, -2.0, 0.0)) == 'blue', 'the bent bar passes over here'
        assert _hue(_at(picture, 2.0, 0.0)) == 'red', 'and under here'


def test_the_nearest_body_is_seen_in_any_order_and_from_any_side() -> None:
    low, high = _box((-3.0, -3.0, -1.0), (3.0, 3.0, 0.0), color=_RED), _box((-1, -1, 1), (1, 1, 2), color=_BLUE)
    below = Camera.orthographic(window=(-5.0, 5.0, -5.0, 5.0), size=(100, 100), elev=-90.0)
    for bodies in ([low, high], [high, low]):
        assert _hue(_at(render(bodies, _DOWN, shading=_PLAIN), 0.0, 0.0)) == 'blue'
        assert _hue(_at(render(bodies, below, shading=_PLAIN), 0.0, 0.0)) == 'red'


def test_the_camera_stands_where_elevation_and_azimuth_say() -> None:
    """From the front at zero elevation z is up; from azimuth 0 the eye is on x and y runs to the right."""
    camera = Camera.orthographic(window=(-5.0, 5.0, -5.0, 5.0), size=(100, 100), elev=0.0, azim=0.0)
    points, _ = camera.project(np.array([[0.0, 2.0, 0.0], [0.0, 0.0, 3.0], [4.0, 0.0, 0.0]]))
    assert points[0] == pytest.approx([70.0, 50.0, 0.0])
    assert points[1] == pytest.approx([50.0, 20.0, 0.0])
    assert points[2] == pytest.approx([50.0, 50.0, -40.0]), 'a point toward the eye is nearer: its depth is less'


def test_gentle_bends_are_smooth_and_creases_stay() -> None:
    """Around a 24-sided post the shade runs on; at a box's edge it steps, though both share their corner points."""
    turn = np.linspace(0.0, 2.0 * np.pi, 25)[:-1]
    ring = np.stack([3.0 * np.cos(turn), 3.0 * np.sin(turn)], axis=1)
    post = np.concatenate([np.insert(ring, 2, z, axis=1) for z in (-4.0, 4.0)])
    walls = np.array([[k, (k + 1) % 24, (k + 1) % 24 + 24, k + 24] for k in range(24)])
    front = Camera.orthographic(window=(-5.0, 5.0, -5.0, 5.0), size=(400, 400), elev=0.0, azim=0.0)
    smooth = replace(_PLAIN, crease=30.0)
    rounded = render([Surface(post, walls, color=_RED)], front, shading=smooth)[200, 100:300, 0].astype(int)
    faceted = render([Surface(post, walls, color=_RED)], front, shading=_PLAIN)[200, 100:300, 0].astype(int)
    assert np.abs(np.diff(rounded)).max() <= 3
    assert np.abs(np.diff(faceted)).max() > 6
    # the same post as separate faces, as an exchange file delivers it, is one curved wall as well
    soup = Surface(post[walls].reshape(-1, 3), np.arange(96).reshape(24, 4), color=_RED)
    assert np.array_equal(render([soup], front, shading=smooth)[200, 100:300, 0].astype(int), rounded)
    corner = Camera.orthographic(window=(-5.0, 5.0, -5.0, 5.0), size=(400, 400), elev=0.0, azim=30.0)
    box = render([_box((-2.0, -2.0, -2.0), (2.0, 2.0, 2.0), color=_RED)], corner, shading=smooth)
    row = box[200][box[200, :, 3] == 255][:, 0].astype(int)
    assert len(np.unique(row)) == 2, 'each wall has one shade and the crease between them is sharp'


def test_a_body_is_outlined_before_another_of_its_own_color() -> None:
    bodies = [_plate(0.0, color=_RED), _plate(1.0, half=2.0, color=_RED)]
    drawn = Shading(supersample=2, occlusion=0.0)
    picture = render(bodies, _DOWN, shading=drawn, dpi=150.0)
    line, face = np.minimum(_at(picture, 0.0, 1.95), _at(picture, 0.0, 2.05)), _at(picture, 0.0, 1.0)
    without = render(bodies, _DOWN, shading=replace(drawn, outline=0.0), dpi=150.0)
    assert line[0] < 0.7 * face[0]
    assert (_at(without, 0.0, 2.0) == _at(without, 0.0, 1.0)).all()


def _strip(width: float, **look: object) -> Surface:
    """An upright bar *width* pixels of :data:`_DOWN` wide."""
    return _box((-width / 20.0, -4.0, 1.0), (width / 20.0, 4.0, 2.0), color=_RED, **look)


@pytest.mark.parametrize('turn', [0.0, 20.0, 40.0])
def test_a_body_facing_the_light_shows_its_own_color(turn: float) -> None:
    """The mean of the walls that face the light is within a tenth of the color given, and the hue is kept."""
    color = np.array([0.72, 0.52, 0.04])
    bar = _box((-3.0, -1.0, -3.0), (3.0, 1.0, 3.0), color=tuple(color))
    camera = Camera.orthographic(window=(-5.0, 5.0, -5.0, 5.0), size=(200, 200), elev=25.0, azim=-90.0 + turn)
    shading = Shading(outline=0.0, gloss=0.0)
    picture = render([bar], camera, shading=shading)[..., :3][render([bar], camera)[..., 3] == 255] / 255.0
    share = picture.mean(axis=1) / color.mean()
    # a wall turned less than sixty degrees from the light: the front and the top of what a reader looks at
    lit = share[share >= np.percentile(share, 60)]
    assert lit.mean() == pytest.approx(1.0, abs=0.1)
    assert share.min() > 0.5, 'and a wall turned away is still that body'
    hue = picture / picture.sum(axis=1, keepdims=True)
    assert np.abs(hue - color / color.sum()).max() < 0.01


def test_an_outline_fades_with_the_width_of_what_it_runs_along() -> None:
    """At a hundred dots an inch a bar three pixels wide has none and one of fourteen has it whole; between, a part."""
    ground = _plate(0.0, half=4.9, color=_RED)
    plain = Shading(occlusion=0.0, gloss=0.0, key=10.0)

    def darkest(width: float) -> float:
        rows = render([ground, _strip(width)], _DOWN, shading=plain, dpi=100.0)[40:60, 20:80, 0].astype(float)
        return float(rows.mean(axis=0).min() / rows.max())

    assert darkest(3.0) > 0.99
    assert darkest(14.0) < 0.75
    assert darkest(14.0) < darkest(7.0) < darkest(3.0)


def test_an_outline_runs_whole_between_two_bodies_that_cross_it() -> None:
    """A slanted bar seen in the gap between two others keeps its lines up to where it goes under them."""
    slanted = _strip(16.0)
    turn = np.radians(50.0)
    turned = slanted.vertices @ np.array([[np.cos(turn), np.sin(turn), 0], [-np.sin(turn), np.cos(turn), 0], [0, 0, 1]])
    bodies = [replace(slanted, vertices=turned)]
    bodies += [_box((x, -4.9, 3.0), (x + 3.0, 4.9, 4.0), color=_RED) for x in (-3.8, 0.8)]
    shading = Shading(occlusion=0.0, gloss=0.0, key=10.0, supersample=4)
    camera = replace(_DOWN.finer(4), view=_DOWN.view)
    picture = render([_plate(0.0, half=4.9, color=_RED), *bodies], camera, shading=shading, dpi=400.0)[..., 0]
    lines = picture[:, 180:230].min(axis=0).astype(float)
    assert lines.max() - lines.min() < 12, 'the line is as dark beside the crossing bar as in the middle of the gap'


def test_a_dense_bundle_keeps_its_colors() -> None:
    """Forty bars three pixels wide, four deep: neither lines nor enclosure turn them black."""
    bars = [
        _box((-4.9 + 0.5 * k + 0.25 * (deep % 2), -4.5, -deep), (-4.6 + 0.5 * k + 0.25 * (deep % 2), 4.5, 0.3 - deep))
        for k in range(19)
        for deep in range(4)
    ]
    bodies = [replace(bar, color=(_RED, _BLUE)[number % 2]) for number, bar in enumerate(bars)]
    picture = render(bodies, _DOWN, dpi=100.0)[20:80, 5:95].astype(float)
    brightest = picture[..., :3].max(axis=2)[picture[..., 3] == 255] / 255.0
    assert np.median(brightest) > 0.75 * 0.9
    assert np.percentile(brightest, 5) > 0.4 * 0.9


def test_a_picture_twice_as_fine_looks_the_same() -> None:
    """Lines, their fading and enclosure are measured on the page and not in pixels."""
    bodies = [
        _plate(0.0, half=4.9, color=_BLUE),
        *(
            replace(_strip(w), vertices=_strip(w).vertices + np.array([x, 0.0, 0.0]))
            for w, x in ((3.0, -4.0), (6.0, -2.5), (9.0, 0.0), (16.0, 3.0))
        ),
    ]
    coarse = render(bodies, replace(_DOWN.finer(3), view=_DOWN.view), dpi=100.0).astype(float)
    fine = render(bodies, replace(_DOWN.finer(6), view=_DOWN.view), dpi=200.0).astype(float)
    halved = fine.reshape(300, 2, 300, 2, 4).mean(axis=(1, 3))
    across, twice = coarse[100:200].mean(axis=0), halved[100:200].mean(axis=0)
    assert np.abs(across - twice).mean() < 2.0
    # the ink of the lines, a line's place being free by half a pixel
    assert across.sum() == pytest.approx(twice.sum(), rel=0.01)


def test_the_rows_worked_at_once_leave_no_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bars slender along their length and broad at one end: no line begins where a band of rows does."""
    bodies = [_plate(0.0, half=4.9, color=_BLUE)]
    for x in (-3.0, 0.0, 3.0):
        head = _box((x - 1.0, -4.5, 1.0), (x + 1.0, -3.0, 2.0), color=_RED)
        bodies += [head, _box((x - 0.06, -3.0, 1.0), (x + 0.06, 4.5, 2.0), color=_RED)]
    leaning = [
        replace(body, vertices=body.vertices @ np.array([[1.0, 0.3, 0], [-0.3, 1.0, 0], [0, 0, 1]])) for body in bodies
    ]
    for scene in (bodies, leaning):
        monkeypatch.setattr(depth, '_BAND', 1 << 20)
        whole = render(scene, replace(_DOWN.finer(5), view=_DOWN.view), dpi=100.0)
        monkeypatch.setattr(depth, '_BAND', 1000)
        assert np.array_equal(render(scene, replace(_DOWN.finer(5), view=_DOWN.view), dpi=100.0), whole)


def test_a_transparent_body_keeps_a_faint_outline() -> None:
    """The coat of a bar: seen through, and its rim told from the bar and from the page."""
    core, coat = _strip(20.0), _box((-1.6, -4.4, 0.9), (1.6, 4.4, 2.1), color=_GREEN, alpha=0.2)
    drawn = render([core, coat], _DOWN, dpi=150.0)[50].astype(int)
    without = render([core, coat], _DOWN, shading=Shading(outline=0.0), dpi=150.0)[50].astype(int)
    rim = slice(30, 34)
    assert drawn[rim, 3].max() > without[rim, 3].max() + 40, 'a line on the page about the coat'
    whole = render([replace(coat, alpha=1.0)], _DOWN, dpi=150.0)[50].astype(int)
    assert drawn[rim, 3].max() < 0.6 * whole[rim, 3].max(), 'fainter than an opaque body has'
    hidden = render([_plate(3.0, half=4.9, color=_RED), coat], _DOWN, dpi=150.0)
    assert np.array_equal(hidden, render([_plate(3.0, half=4.9, color=_RED)], _DOWN, dpi=150.0)), (
        'none where it is not seen'
    )


def test_a_place_among_nearer_bodies_is_darker() -> None:
    bodies = [_plate(0.0, color=_RED), _box((0.5, -4.0, 0.0), (4.0, 4.0, 2.0), color=_BLUE)]
    shading = replace(_PLAIN, occlusion=0.6)
    picture = render(bodies, _DOWN, shading=shading)
    assert _at(picture, 0.35, 0.0)[0] < 0.95 * _at(picture, -3.0, 0.0)[0]


def test_transparent_bodies_are_laid_by_depth_and_not_by_order() -> None:
    """Two transparent plates that cross: each is before the other on one side, whichever is listed first."""
    tilt = np.array([[-4.0, -4.0, 2.0], [4.0, -4.0, -2.0], [4.0, 4.0, -2.0], [-4.0, 4.0, 2.0]])
    face = np.array([[0, 1, 2, 3]])
    one = Surface(tilt, face, color=_RED, alpha=0.6)
    other = Surface(tilt * [1.0, 1.0, -1.0], face, color=_BLUE, alpha=0.6)
    picture = render([one, other], _DOWN, shading=_PLAIN)
    assert np.abs(picture.astype(int) - render([other, one], _DOWN, shading=_PLAIN)).max() <= 1
    assert _hue(_at(picture, -3.0, 0.0)) == 'red'
    assert _hue(_at(picture, 3.0, 0.0)) == 'blue'
    assert _at(picture, 3.0, 0.0)[3] == pytest.approx(255 * (1 - 0.4**2), abs=2), 'both layers count'


def test_an_opaque_body_hides_a_transparent_one_and_shows_through_it() -> None:
    glass = _plate(1.0, color=_BLUE, alpha=0.5)
    behind, before = _plate(0.0, half=2.0, color=_RED), _plate(2.0, half=2.0, color=_RED)
    through = _at(render([glass, behind], _DOWN, shading=_PLAIN), 0.0, 0.0)
    hidden = _at(render([glass, before], _DOWN, shading=_PLAIN), 0.0, 0.0)
    assert through[0] > 60
    assert through[2] > 60
    assert hidden.tolist() == _at(render([before], _DOWN, shading=_PLAIN), 0.0, 0.0).tolist()


def test_more_layers_than_are_held_at_once_give_the_same_picture(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies = [_plate(0.3 * k, half=4.0 - 0.3 * k, color=color, alpha=0.4) for k, color in enumerate([_RED, _BLUE] * 4)]
    whole = render(bodies, _DOWN, shading=_PLAIN)
    monkeypatch.setattr(depth, '_LAYERS', 3000)
    assert np.array_equal(render(bodies, _DOWN, shading=_PLAIN), whole)
    monkeypatch.setattr(depth, '_LAYERS', 50)
    with pytest.raises(ValueError, match='draw some of the bodies opaque'):
        render(bodies, _DOWN, shading=_PLAIN)


def test_a_line_is_hidden_behind_a_body_and_whole_on_it() -> None:
    body = _box((-2.0, -4.0, -1.0), (2.0, 4.0, 1.0), color=_RED)
    across = np.array([[-4.0, 0.0, 0.0], [4.0, 0.0, 0.0]])
    for z, seen in ((-2.0, 'red'), (0.0, 'red'), (1.0, 'blue'), (2.0, 'blue')):
        stroke = Stroke(across + np.array([0.0, 0.0, z]), _BLUE, width=4.0)
        picture = render([body], _DOWN, strokes=[stroke], shading=_PLAIN)
        assert _hue(_at(picture, 0.0, 0.0)) == seen, f'the line at z = {z}'
        assert _hue(_at(picture, 3.0, 0.0)) == 'blue', 'beside the body the line is seen'
    inside = Stroke(across / 4.0, _BLUE)
    assert np.array_equal(render([body], _DOWN, strokes=[inside]), render([body], _DOWN)), 'wholly hidden is not drawn'
    # on a slope half of the line's width lies under the surface beside it, and shows all the same
    slope = np.array([[-4.0, -4.0, -6.0], [4.0, -4.0, -6.0], [4.0, 4.0, 6.0], [-4.0, 4.0, 6.0]])
    hill = Surface(slope, np.array([[0, 1, 2, 3]]), color=_RED)
    column = render([hill], _DOWN, strokes=[Stroke(across, _BLUE, width=8.0)], shading=_PLAIN)[:, 50, 2]
    assert (column > 150).sum() == 8


def test_a_transparent_line_covers_a_pixel_once_and_a_dash_leaves_gaps() -> None:
    bent = np.array([[-4.0, 0.0, 0.0], [0.0, 0.0, 0.0], [4.0, 0.0, 0.0]])
    drawn = render([], _DOWN, strokes=[Stroke(bent, _BLUE, width=4.0, alpha=0.5)], shading=_PLAIN)
    assert drawn[50, 12:88, 3].tolist() == [128] * 76, 'the joint is no darker than the line'
    dashed = Stroke(bent, _BLUE, width=2.0, dash=(0.0, (6.0, 4.0)))
    row = render([], _DOWN, strokes=[dashed], shading=_PLAIN)[50, 10:90, 3] > 0
    assert row.reshape(8, 10).tolist() == [[True] * 6 + [False] * 4] * 8, 'the pattern runs on past the joint'


def test_a_long_line_is_drawn_only_where_the_picture_is() -> None:
    far = np.array([[-1e7, -1e7, 0.0], [1e7, 1e7, 0.0]])
    picture = render([], _DOWN, strokes=[Stroke(far, _BLUE, width=3.0)], shading=_PLAIN)
    assert (picture[np.arange(99, -1, -1), np.arange(100), 3] == 255).all()
    ends, start = np.array([[1e9, 5.0, 0.0]]), np.array([[-1e9, 5.0, 0.0]])
    assert sum(len(piece[0]) for piece in stroked(start, ends, np.array([1.0]), 100, (0, 100))) < 2000


def test_a_symbol_is_hidden_by_what_stands_before_it() -> None:
    def disc(offset: np.ndarray) -> np.ndarray:
        return np.hypot(*offset.T) <= 4.0

    body = _box((-2.0, -4.0, -1.0), (2.0, 4.0, 1.0), color=_RED)
    points = np.array([[0.0, 2.0, 1.0], [0.0, -2.0, -2.0], [3.0, 0.0, 0.0], [np.nan, 0.0, 0.0]])
    picture = render([body], _DOWN, stamps=[Stamp(points, _BLUE, shape=disc, reach=4.0)], shading=_PLAIN)
    assert _hue(_at(picture, 0.0, 2.0)) == 'blue', 'on the body'
    assert _hue(_at(picture, 0.0, -2.0)) == 'red', 'behind it'
    assert _hue(_at(picture, 3.0, 0.0)) == 'blue', 'beside it'
    assert (picture[:, :, 2] > 150).sum() == pytest.approx(2 * np.pi * 16, rel=0.15)


def _gray(values: np.ndarray) -> np.ndarray:
    return np.repeat(np.asarray(values)[:, None], 3, axis=1)


def test_a_value_is_interpolated_between_vertices_and_constant_on_a_face() -> None:
    corners = np.array([[-4.0, -4.0, 0.0], [4.0, -4.0, 0.0], [4.0, 4.0, 0.0], [-4.0, 4.0, 0.0]])
    halves = np.array([[0, 1, 2], [0, 2, 3]])
    along = Surface(corners, halves, values=np.array([0.0, 1.0, 1.0, 0.0]), colors=_gray)
    row = render([along], _DOWN, shading=_PLAIN)[50, 10:90, 0].astype(float)
    assert row == pytest.approx(255 * (np.arange(80) + 0.5) / 80, abs=1.5), 'a field facing the eye keeps its colors'
    faces = replace(along, values=np.array([0.2, 0.8]), at_node=False)
    picture = render([faces], _DOWN, shading=_PLAIN)
    assert _at(picture, 3.0, -3.0)[0] == 51
    assert _at(picture, -3.0, 3.0)[0] == 204


def test_a_face_without_a_value_is_a_hole() -> None:
    corners = np.array([[-4.0, -4.0, 1.0], [4.0, -4.0, 1.0], [4.0, 4.0, 1.0], [-4.0, 4.0, 1.0]])
    field = Surface(
        corners, np.array([[0, 1, 2], [0, 2, 3]]), values=np.array([1.0, np.nan]), at_node=False, colors=_gray
    )
    picture = render([field, _plate(0.0, color=_BLUE)], _DOWN, shading=_PLAIN)
    assert _hue(_at(picture, -3.0, 3.0)) == 'blue', 'what lies behind the missing face is seen'
    assert _at(picture, 3.0, -3.0).tolist() == [255, 255, 255, 255]


def test_the_edges_of_a_face_are_drawn_and_the_cut_of_its_drawing_is_not() -> None:
    picture = render([_plate(0.0, color=_RED, edge=_BLUE, edge_width=4.0)], _DOWN, shading=_PLAIN)
    assert _hue(_at(picture, 0.0, 3.95)) == 'blue'
    assert _hue(_at(picture, -3.95, 0.0)) == 'blue'
    assert _hue(_at(picture, 1.0, 1.0)) == 'red', 'the diagonal of the quad is no edge of it'
    assert _hue(_at(picture, 0.0, 0.0)) == 'red'


def test_an_unfilled_surface_is_its_edges_and_is_seen_through() -> None:
    cage = _box((-3.0, -3.0, -1.0), (3.0, 3.0, 1.0), edge=_BLUE, edge_width=2.0)
    picture = render([cage, _plate(0.0, half=1.0, color=_RED)], _DOWN, shading=_PLAIN)
    assert _hue(_at(picture, 3.0, 0.0)) == 'blue'
    assert _hue(_at(picture, 0.0, 0.0)) == 'red'
    assert _hue(_at(picture, 2.0, 0.0)) == 'none'
    assert render([_plate(0.0)], _DOWN).max() == 0, 'neither a color nor an edge draws nothing'


def test_a_near_eye_sees_values_where_they_are() -> None:
    """Half way along a receding strip is not half way along its picture; behind the eye nothing is drawn."""
    strip = np.array([[-1.0, 1.0, -1.0], [1.0, 1.0, -1.0], [1.0, 1.0, -9.0], [-1.0, 1.0, -9.0]])
    # the eye at the origin looks down -z; w is the distance before it
    matrix = np.array(
        [[50.0, 0.0, -50.0, 0.0], [0.0, -50.0, -50.0, 0.0], [0.0, 0.0, 0.0, -50.0], [0.0, 0.0, -1.0, 0.0]]
    )
    camera = Camera(matrix=matrix, view=np.eye(3), size=(100, 100))
    strip[:, 1] = 0.5
    surface = Surface(strip, np.array([[0, 1, 2, 3]]), values=np.array([1.0, 1.0, 9.0, 9.0]) / 10.0, colors=_gray)
    column = render([surface], camera, shading=_PLAIN)[:, 50]
    shading = column[:, 0][column[:, 3] > 0] / 255.0
    row = np.flatnonzero(column[:, 3] > 0) + 0.5
    distance = 0.5 * 50.0 / (50.0 - row)
    # the light takes one share of every value on a flat strip; a byte is the picture's own resolution
    lit = float(shading @ distance / (distance @ distance))
    assert np.abs(shading - lit * distance)[1:-1].max() < 1.0 / 255.0, 'a pixel has the value of the point it shows'
    behind = replace(surface, vertices=strip * [1.0, 1.0, -1.0])
    assert render([behind], camera, shading=_PLAIN).max() == 0


def test_a_picture_can_ask_for_what_it_cannot_have() -> None:
    with pytest.raises(ValueError, match='1 or more'):
        Shading(supersample=0)
    with pytest.raises(ValueError, match='key is the strength'):
        Shading(key=-1.0)
    with pytest.raises(ValueError, match='occlusion is a share'):
        Shading(occlusion=1.5)
    with pytest.raises(ValueError, match='with room between each pair'):
        Camera.orthographic(window=(0.0, 0.0, 0.0, 1.0), size=(10, 10))


def test_nothing_drawn_is_an_empty_picture() -> None:
    assert render([], _DOWN).shape == (100, 100, 4)
    assert render([Surface(np.zeros((0, 3)), np.zeros((0, 3), dtype=int), color=_RED)], _DOWN).max() == 0
