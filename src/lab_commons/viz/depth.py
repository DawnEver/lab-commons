"""THE DEPTH RASTER -- surfaces, strokes and stamps in space as one picture, each pixel showing what is NEAREST there.

WHY IT EXISTS. A plotting library that sorts faces and paints them back to front has no answer for two bodies that cross
or enclose each other: whichever is painted last covers the other, and a model of many slender bars is unreadable. Here
every pixel keeps the nearest surface point, so the picture is right for any bodies in any order.

ONE DOOR, NO PLOTTING LIBRARY. :func:`render` takes surfaces and a :class:`Camera` and returns the picture as an array:
the matplotlib 3D frame (:mod:`lab_commons.viz.mpl_frame_3d`) puts it inside its axes, and a producer that
wants the bare picture of an assembly calls it directly::

    camera = Camera.orthographic(window=(x0, x1, y0, y1), size=(1140, 1140))
    rgba = render([Surface(vertices, faces, color=(0.8, 0.4, 0.2))], camera)

HOW A PICTURE IS MADE, in this order:

1. Every opaque triangle is tested pixel by pixel; a pixel keeps the depth and the number of the nearest one.
2. What is seen is shaded: smooth where faces meet gently, sharp at a crease; light, highlight, enclosure, outlines.
3. TRANSPARENT surfaces, strokes and stamps are gathered pixel by pixel where they stand before the opaque ones and are
   laid over them FROM FAR TO NEAR, by the depth at that pixel. Every layer counts, both walls of a closed body
   included, and no order of faces or bodies is involved, so two transparent bodies that cross are right on both sides
   of the crossing.
4. The samples are averaged (``supersample`` each way) to the picture's own size.

A STROKE OR A STAMP ON A SURFACE IS SEEN WHOLE. Its depth is its axis's, and the surface under its width may be nearer
by the surface's own slope; that much is allowed for, and no more, so a trace drawn on a body shows and one behind it
does not.

MEMORY. The working arrays follow the picture and the pieces of :mod:`~lab_commons.viz._coverage`, never the number of
triangles, with one exception: smooth normals hold about 30 bytes a face of the surfaces that are seen. ``crease=0``
holds none.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field

import numpy as np

from lab_commons.viz._coverage import BUDGET, covered, planes, runs, stroked
from lab_commons.viz._shading import (
    FIELD_SHADE,
    Relief,
    Shading,
    breaks,
    enclosed,
    face_normals,
    fading,
    lit,
    thickened,
)

__all__ = ['Camera', 'Shading', 'Stamp', 'Stroke', 'Surface', 'render']

RGB = tuple[float, float, float]

#: A sample nothing opaque covers. A covered one is ``depth level << 32 | triangle number``: the least is the nearest,
#: and of two triangles at one depth the first drawn.
_EMPTY = np.iinfo(np.int64).max
_NUMBER = (1 << 32) - 1
_LEVELS = float(2**31 - 1)

#: How many samples are shaded at once, and how many pieces of transparent layers are held at once.
_BAND = 1 << 20
_LAYERS = 6_000_000

#: How far before its true place a stroke or stamp is put (samples), and the steepest surface slope allowed for.
_LIFT = 1.0
_STEEP = 3.0

#: How far enclosure looks, as a share of the picture's smaller side.
_REACH = 0.02

#: A crease is drawn lighter than an outline, and on a color darker than this a line is drawn light.
_CREASE_SHARE = 0.55
_DARK = 0.15

#: What is narrower on the page than the first takes no line along it, what is wider than the second a whole one
#: (points: at a hundred dots an inch, some four and ten pixels).
_FINE, _BROAD = 3.0, 7.0

#: A transparent body's outline, as a share of an opaque one's.
_CLEAR_SHARE = 0.5

#: Corners of a triangle; and of a homogeneous point.
_TRIANGLE = 3


@dataclass(frozen=True)
class Camera:
    """Where a point in space falls on the picture, and which way the eye looks.

    Attributes:
        matrix: ``(4, 4)``, from ``(x, y, z, 1)`` to homogeneous ``(column, row, depth, w)`` in pixels, row 0 at the
            top; depth over w is SMALLER NEARER, and one unit of it is one pixel for a surface at the middle.
        view: ``(3, 3)``, the linear part from space to the page's right, its up, and toward the eye, in one scale.
        size: the picture's ``(width, height)`` in pixels.

    """

    matrix: np.ndarray
    view: np.ndarray
    size: tuple[int, int]

    @classmethod
    def orthographic(
        cls,
        *,
        window: tuple[float, float, float, float],
        size: tuple[int, int],
        elev: float = 90.0,
        azim: float = -90.0,
    ) -> Camera:
        """Parallel sight lines from *elev* above the xy plane and *azim* around it (degrees).

        *window* is ``(right_min, right_max, up_min, up_max)`` on the page through the origin, in the points' own unit;
        it is fitted into *size* at one scale and centered. The default looks down z with x to the right and y up, so
        points already in a camera's own axes are passed as they are.
        """
        e, a = np.radians([elev, azim])
        view = np.array(
            [
                [-np.sin(a), np.cos(a), 0.0],
                [-np.sin(e) * np.cos(a), -np.sin(e) * np.sin(a), np.cos(e)],
                [np.cos(e) * np.cos(a), np.cos(e) * np.sin(a), np.sin(e)],
            ]
        )
        view[np.abs(view) < np.finfo(float).eps] = 0.0
        width, height = size
        x0, x1, y0, y1 = window
        if not (x1 > x0 and y1 > y0):
            msg = f'a window is (right_min, right_max, up_min, up_max) with room between each pair; got {window}'
            raise ValueError(msg)
        scale = min(width / (x1 - x0), height / (y1 - y0))
        matrix = np.eye(4)
        matrix[0, :3], matrix[0, 3] = scale * view[0], width / 2 - scale * (x0 + x1) / 2
        matrix[1, :3], matrix[1, 3] = -scale * view[1], height / 2 + scale * (y0 + y1) / 2
        matrix[2, :3] = -scale * view[2]
        return cls(matrix=matrix, view=view, size=size)

    def finer(self, times: int) -> Camera:
        """The same camera on a picture *times* as many pixels each way."""
        matrix = np.diag([times, times, times, 1.0]) @ self.matrix
        return Camera(matrix=matrix, view=self.view, size=(self.size[0] * times, self.size[1] * times))

    def project(self, points: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """*points* ``(..., 3)`` as ``(column, row, depth)`` and their w; a point behind the eye is not a number."""
        # one table of points at once: a product per triangle costs three times as much
        table = points.reshape(-1, 3)
        if not self.matrix[3, :3].any():
            parallel = self.matrix[:3] / self.matrix[3, 3]
            seen = table @ parallel[:, :3].T
            seen += parallel[:, 3]
            return seen.reshape(points.shape), np.ones(points.shape[:-1])
        seen = (table @ self.matrix[:3, :3].T + self.matrix[:3, 3]).reshape(points.shape)
        w = points @ self.matrix[3, :3] + self.matrix[3, 3]
        w = np.where(w > 0.0, w, np.nan)
        return seen / w[..., None], w


@dataclass(frozen=True)
class Surface:
    """A surface to draw: points, the faces that index them, and what they look like.

    Attributes:
        vertices: ``(n, 3)`` points; a face with a corner that is not finite is not drawn.
        faces: ``(m, k)`` indices, each face convex.
        color: red, green, blue in 0 to 1, or ``None`` for no fill (a wireframe when *edge* is given).
        values: a value per vertex or per face instead of a color, with *colors*; a face with a value that is not a
            number is not drawn. Between vertices the VALUE is interpolated, never the color.
        at_node: whether *values* are per vertex.
        colors: from an array of values to its ``(n, 3)`` colors.
        alpha: opacity, 1 for opaque.
        edge: the color of the faces' outlines, drawn in place of the raster's own, or ``None``.
        edge_width: their width in points.

    """

    vertices: np.ndarray
    faces: np.ndarray
    color: RGB | None = None
    values: np.ndarray | None = None
    at_node: bool = True
    colors: Callable[[np.ndarray], np.ndarray] | None = None
    alpha: float = 1.0
    edge: RGB | None = None
    edge_width: float = 1.0

    @property
    def filled(self) -> bool:
        """Whether the faces themselves are drawn."""
        return self.color is not None or self.values is not None


@dataclass(frozen=True)
class Stroke:
    """A polyline in space, drawn at one width on the page.

    Attributes:
        points: ``(n, 3)``; a point that is not finite parts the line.
        color: red, green, blue in 0 to 1.
        width: in points.
        alpha: opacity; the line covers a pixel once, however often it passes there.
        dash: ``(offset, (on, off, ...))`` in points along the page, or ``None`` for an unbroken line.

    """

    points: np.ndarray
    color: RGB
    width: float = 1.0
    alpha: float = 1.0
    dash: tuple[float, tuple[float, ...]] | None = None


@dataclass(frozen=True)
class Stamp:
    """One symbol at each of several points in space, facing the page.

    Attributes:
        points: ``(n, 3)``.
        color: red, green, blue in 0 to 1.
        shape: which offsets from the symbol's middle it covers -- from ``(k, 2)`` points (right, up) to ``k`` booleans.
        reach: how far from its middle the symbol goes, in points.
        alpha: opacity.

    """

    points: np.ndarray
    color: RGB
    shape: Callable[[np.ndarray], np.ndarray]
    reach: float
    alpha: float = 1.0


def render(
    surfaces: Sequence[Surface],
    camera: Camera,
    *,
    strokes: Sequence[Stroke] = (),
    stamps: Sequence[Stamp] = (),
    shading: Shading | None = None,
    dpi: float = 72.0,
) -> np.ndarray:
    """The picture: ``(height, width, 4)`` bytes of red, green, blue and opacity, row 0 at the top.

    Where nothing is drawn the opacity is 0, so the picture lies on any background. *dpi* turns the widths, stated in
    points, into pixels.
    """
    return _Raster(surfaces, strokes, stamps, camera, shading=shading or Shading(), dpi=dpi).picture()


@dataclass
class _Body:
    """One surface on the raster: its triangles numbered from *first*, and what is found of it only when it is seen."""

    surface: Surface
    camera: Camera
    first: int = 0
    hidden: np.ndarray | None = field(default=None, repr=False)
    relief: Relief | None = field(default=None, repr=False)

    @property
    def fans(self) -> int:
        """How many triangles one face is drawn as."""
        return self.surface.faces.shape[1] - 2

    @property
    def count(self) -> int:
        return len(self.surface.faces) * self.fans

    def indices(self, triangles: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Each triangle's face, its three places in that face, and the vertices they name."""
        if self.fans == 1:
            places = np.broadcast_to(np.arange(_TRIANGLE), (len(triangles), _TRIANGLE))
            return triangles, places, self.surface.faces[triangles]
        face, fan = np.divmod(triangles, self.fans)
        places = np.stack([np.zeros_like(fan), fan + 1, fan + 2], axis=1)
        return face, places, self.surface.faces[face[:, None], places]

    def pieces(self) -> Iterator[tuple[np.ndarray, np.ndarray]]:
        """All its triangles, some at a time: their numbers within the body and their corners on the screen."""
        for start in range(0, self.count, BUDGET // 2):
            triangles = np.arange(start, min(start + BUDGET // 2, self.count))
            if self.hidden is not None:
                triangles = triangles[~self.hidden[triangles // self.fans]]
            yield triangles, self.camera.project(self.surface.vertices[self.indices(triangles)[2]])[0]


@dataclass
class _Layers:
    """Pieces of transparent layers, strokes and stamps: a sample, a depth, a color with its opacity, a drawing."""

    held: int = 0
    pieces: list[tuple[np.ndarray, ...]] = field(default_factory=list)

    def add(self, sample: np.ndarray, depth: np.ndarray, rgba: np.ndarray, drawing: np.ndarray) -> None:
        """Hold one more piece, or give up when the picture is too deep to be held at once."""
        self.held += len(sample)
        if self.held > _LAYERS:
            raise _TooDeepError
        self.pieces.append((sample.astype(np.int64), depth.astype(np.float32), rgba, drawing.astype(np.int32)))


class _TooDeepError(Exception):
    """More layers than are held at once: the rows are halved and gathered again."""


@dataclass
class _Segments:
    """Every stroke as straight pieces in space, with what each needs to be drawn."""

    start: np.ndarray
    end: np.ndarray
    drawing: np.ndarray
    rgba: np.ndarray
    half: np.ndarray
    dash: np.ndarray


class _Front:
    """The nearest of some bodies at every sample: which triangle it is, how it looks, and where lines run on it."""

    def __init__(self, bodies: list[_Body], camera: Camera, shading: Shading, point: float) -> None:
        self.bodies = bodies
        self.camera = camera
        self.shading = shading
        self.times = shading.supersample
        self.point = point
        self.width, self.height = camera.size
        self.firsts = np.cumsum([0, *(body.count for body in bodies)])
        for body, first in zip(bodies, self.firsts, strict=False):
            body.first = int(first)
        if self.firsts[-1] > _NUMBER:
            msg = f'one picture numbers at most {_NUMBER} triangles; these surfaces have {self.firsts[-1]}'
            raise ValueError(msg)
        # one more than there are bodies: -1 is where there is none
        self.edged = np.array([*(body.surface.edge is not None for body in bodies), False])
        self.near, self.level = self._depths()
        self.seen = np.full(self.width * self.height, _EMPTY, dtype=np.int64)

    def _depths(self) -> tuple[float, float]:
        """The nearest depth of the bodies, and the depth levels one unit of it is counted in.

        A box's corners bound what is in it, under any camera that has all of them before it.
        """
        low, high = np.inf, -np.inf
        for body in self.bodies:
            points = body.surface.vertices
            finite = points if np.isfinite(points).all() else points[np.isfinite(points).all(axis=1)]
            if not len(finite):
                continue
            ends = np.stack([finite.min(axis=0), finite.max(axis=0)])
            box = np.stack(np.meshgrid(*ends.T, indexing='ij'), axis=-1).reshape(-1, 3)
            depth, _ = self.camera.project(box)
            if np.isnan(depth).any():  # the eye is among the bodies: only the points themselves tell
                depth, _ = self.camera.project(finite)
            if np.isnan(depth).all():
                continue
            low, high = min(low, float(np.nanmin(depth[..., 2]))), max(high, float(np.nanmax(depth[..., 2])))
        if not low < high:
            return (low if np.isfinite(low) else 0.0), 1.0
        return low, _LEVELS / (high - low)

    def depth(self, seen: np.ndarray) -> np.ndarray:
        """The depth of samples as :attr:`seen` holds them; a sample nothing covers is infinitely far."""
        return np.where(seen == _EMPTY, np.inf, (seen >> 32) / self.level + self.near)

    @property
    def line(self) -> int:
        """How many samples wide an outline is drawn."""
        return max(1, round(self.shading.outline_width * self.point))

    def test(self, before: _Front | None = None) -> None:
        """Keep each body's triangles where they are the nearest, and nearer than what *before* holds."""
        for body in self.bodies:
            for triangles, corners in body.pieces():
                for sample, depth, which in covered(corners, self.width, (0, self.height)):
                    level = ((depth - self.near) * self.level).astype(np.int64)
                    mark = (np.maximum(level, 0) << 32) | (body.first + triangles[which])
                    nearer = mark < self.seen[sample]
                    if before is not None:
                        nearer &= depth < before.depth(before.seen[sample])
                    np.minimum.at(self.seen, sample[nearer], mark[nearer])

    def _by_body(self, number: np.ndarray) -> Iterator[tuple[int, np.ndarray]]:
        """The places in *number* (triangle numbers) that belong to each body, a bounded piece at a time."""
        owner = np.searchsorted(self.firsts, number, side='right') - 1
        order = np.argsort(owner, kind='stable')
        ends = np.cumsum(np.bincount(owner, minlength=len(self.bodies)))
        start = 0
        for body, end in enumerate(ends):
            for piece in range(start, end, BUDGET):
                yield body, order[piece : min(piece + BUDGET, end)]
            start = end

    def slopes(self, seen: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """How steeply the surface at each sample of *seen* recedes, along x and along y; flat where nothing is."""
        slope_x, slope_y = np.zeros(len(seen), dtype=np.float32), np.zeros(len(seen), dtype=np.float32)
        there = np.flatnonzero(seen != _EMPTY)
        number = seen[there] & _NUMBER
        for which, places in self._by_body(number):
            body = self.bodies[which]
            vertices = body.indices(number[places] - body.first)[2]
            corners, _ = self.camera.project(body.surface.vertices[vertices])
            slope_x[there[places]], slope_y[there[places]], _ = planes(corners)
        return slope_x, slope_y

    def enclosure(self) -> np.ndarray | None:
        """How enclosed each PIXEL of the picture is, read at the sample in its middle."""
        if not self.shading.occlusion:
            return None
        middle = self.times // 2
        rows, columns = self.height // self.times, self.width // self.times
        sample = np.arange(middle, self.height, self.times)[:, None] * self.width
        sample = (sample + np.arange(middle, self.width, self.times)).ravel()
        seen = self.seen[sample]
        slope_x, slope_y = np.zeros(len(seen), dtype=np.float32), np.zeros(len(seen), dtype=np.float32)
        there = np.flatnonzero(seen != _EMPTY)
        number = seen[there] & _NUMBER
        for which, places in self._by_body(number):
            body, at = self.bodies[which], there[places]
            # the plane the shaded normal stands on, not the facet's: a curved wall does not enclose itself
            x, y, z = self.look(body, number[places] - body.first, sample[at])[1].T
            z = np.maximum(z, 1.0 / _STEEP / 3.0)
            slope_x[at], slope_y[at] = x / z, -y / z
        depth = (self.depth(seen) / self.times).astype(np.float32).reshape(rows, columns)
        reach = max(3.0, _REACH * min(rows, columns))
        return enclosed(depth, slope_x.reshape(rows, columns), slope_y.reshape(rows, columns), reach)

    def shade(self, canvas: np.ndarray | None = None) -> np.ndarray | None:
        """Color every sample into *canvas*, some rows at a time, and return how dark a line is at each (0 to 255)."""
        dark = None if canvas is None else self.enclosure()
        shape = (self.height, self.width)
        down, across = (np.zeros(shape, dtype=np.uint8) if self.shading.outline else None for _ in range(2))
        if canvas is None and down is None:
            return None
        step = max(1, _BAND // self.width // self.times) * self.times
        for top in range(0, self.height, step):
            stop = min(top + step, self.height)
            # one row more than is colored: a line may run between the last row and the next
            below = min(stop + 1, self.height)
            offset = top * self.width
            seen = self.seen[offset : below * self.width]
            there = np.flatnonzero(seen != _EMPTY)
            number = seen[there] & _NUMBER
            rgb = np.empty((len(there), 3), dtype=np.float32)
            normals = np.zeros((len(seen), 3), dtype=np.float32)
            slope = np.zeros(len(seen), dtype=np.float32)
            owner = np.full(len(seen), -1, dtype=np.int32)
            asked, answer = self._once(seen, there)
            for which, chosen in self._by_body(number[asked]):
                body, places = self.bodies[which], asked[chosen]
                at = there[places]
                rgb[places], normals[at], slope[at] = self.look(body, number[places] - body.first, at + offset)
                if dark is not None:
                    row, column = np.divmod(at + offset, self.width)
                    lost = self.shading.occlusion * (1.0 if body.surface.values is None else FIELD_SHADE)
                    rgb[places] *= (1.0 - lost * dark[row // self.times, column // self.times])[:, None]
                owner[at] = which
            rgb, whole = rgb[answer], there[answer]
            normals[there], slope[there], owner[there] = normals[whole], slope[whole], owner[whole]
            if canvas is not None:
                colored = there < (stop - top) * self.width
                canvas[there[colored] + offset, :3] = np.clip(rgb[colored] * 255.0, 0.0, 255.0)
                canvas[there[colored] + offset, 3] = 255
            if down is None:
                continue
            part = (below - top, self.width)
            parts = owner.reshape(part), self.depth(seen).reshape(part), slope.reshape(part)
            normals = normals.reshape(*part, 3)
            found = breaks(*parts, normals, 0)
            down[top : top + len(found)] = found
            across[top:stop, :-1] = breaks(*parts, normals, 1)[: stop - top]
        for body in self.bodies:
            body.relief = None
        return None if down is None else self._lines(down, across)

    def _lines(self, down: np.ndarray, across: np.ndarray) -> np.ndarray:
        """How dark a line is at each sample, from the breaks below and beside it, some rows at a time."""
        wide, width = self.shading.outline_width * self.point, self.line
        none, full = _FINE * self.point, _BROAD * self.point
        # a strip as wide as *full* square to itself is told from a wider one within this many rows
        margin = int(np.ceil(2.0 * full))
        dark = np.zeros(down.shape, dtype=np.uint8)
        step = max(margin, _BAND // self.width)
        for top in range(0, self.height, step):
            stop = min(top + step, self.height)
            low, high = max(top - margin, 0), min(stop + margin, self.height)
            found = down[low:high], across[low:high]
            strength = fading(*found, none=none, full=full, crease=_CREASE_SHARE)[top - low : stop - low]
            # a line is whole samples wide, and as much darker or lighter as it is thinner or thicker than asked
            dark[top:stop] = np.rint(np.minimum(strength * self.shading.outline * wide / width, 1.0) * 255.0)
        # a body drawn with its faces' edges is outlined by them
        if self.edged.any():
            there = np.flatnonzero(self.seen != _EMPTY)
            owner = np.searchsorted(self.firsts, self.seen[there] & _NUMBER, side='right') - 1
            dark.ravel()[there[self.edged[owner]]] = 0
        return thickened(dark, width)

    def _once(self, seen: np.ndarray, there: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Which of the samples *there* are shaded, and the one each takes its color from.

        Where all the samples of a pixel show one triangle they are shaded together, by the middle one; a pixel on an
        edge has each of its own.
        """
        n = self.times
        index = np.empty(len(seen), dtype=np.int64)
        index[there] = np.arange(len(there))
        answer = np.arange(len(there))
        rows = len(seen) // self.width // n * n
        number = np.where(seen == _EMPTY, -1, seen & _NUMBER)[: rows * self.width].reshape(-1, n, self.width // n, n)
        middle = number[:, n // 2, :, n // 2]
        alike = (middle >= 0) & (number == middle[:, None, :, None]).all(axis=(1, 3))
        if self.edged.any():  # an edge line is finer than a pixel
            alike &= ~self.edged[np.searchsorted(self.firsts, np.maximum(middle, 0), side='right') - 1]
        row, column = np.nonzero(alike)
        source = index[(row * n + n // 2) * self.width + column * n + n // 2]
        for down in range(n):
            for right in range(n):
                answer[index[(row * n + down) * self.width + column * n + right]] = source
        return np.flatnonzero(answer == np.arange(len(there))), answer

    def look(self, body: _Body, triangles: np.ndarray, sample: np.ndarray) -> tuple[np.ndarray, ...]:
        """The color, the unit normal toward the eye and the slope of *body* at each *sample* its triangles cover."""
        surface = body.surface
        face, places, vertices = body.indices(triangles)
        corners, w = self.camera.project(surface.vertices[vertices])
        slope_x, slope_y, area = planes(corners)
        row, column = np.divmod(sample, self.width)
        dx, dy = column + 0.5 - corners[:, 0, 0], row + 0.5 - corners[:, 0, 1]
        ux, uy = (corners[:, 1, :2] - corners[:, 0, :2]).T
        vx, vy = (corners[:, 2, :2] - corners[:, 0, :2]).T
        safe = np.where(area == 0.0, 1.0, area)
        second, third = (dx * vy - dy * vx) / safe, (ux * dy - uy * dx) / safe
        shares = np.clip(np.stack([1.0 - second - third, second, third], axis=1), 0.0, 1.0)
        # what is linear on the body is not linear on the page when the eye is near: each corner counts by its nearness
        weights = shares / w
        weights /= weights.sum(axis=1, keepdims=True)
        if surface.values is None:
            rgb = np.broadcast_to(np.asarray(surface.color, dtype=np.float32), (len(sample), 3))
        else:
            values = surface.values[vertices] if surface.at_node else surface.values[face]
            rgb = np.asarray(surface.colors(np.einsum('ij,ij->i', weights, values) if surface.at_node else values))[
                :, :3
            ]
        normals = self._normals(body, face, places, weights)
        normals = np.where((area > 0.0)[:, None], -normals, normals)
        rgb = lit(rgb, normals, self.shading, field=surface.values is not None)
        if surface.edge is not None:
            on = _on_edge(shares, (ux, uy, vx, vy), np.abs(safe), places, surface.faces.shape[1])
            on = on <= surface.edge_width * self.point / 2.0
            rgb = np.where(on[:, None], np.asarray(surface.edge, dtype=np.float32), rgb)
        return rgb, normals, np.hypot(slope_x, slope_y)

    def _normals(self, body: _Body, face: np.ndarray, places: np.ndarray, weights: np.ndarray) -> np.ndarray:
        """The unit normal at each sample, on the side its face is listed counterclockwise from."""
        surface = body.surface
        if not self.shading.crease:
            seen, at = np.unique(face, return_inverse=True)
            normals = face_normals(surface.vertices, surface.faces[seen], self.camera.view)[at]
        else:
            if body.relief is None:
                body.relief = Relief(surface.vertices, surface.faces, self.camera.view, crease=self.shading.crease)
            seen, at = np.unique(face, return_inverse=True)
            corners = body.relief.corners(seen)[at[:, None], places]
            normals = np.einsum('ij,ijk->ik', weights, corners).astype(np.float32)
        length = np.sqrt(np.einsum('ij,ij->i', normals, normals))
        return normals / np.where(length > 0.0, length, 1.0)[:, None]


class _Raster:
    """One picture being made; its samples are *supersample* times finer than the picture each way."""

    def __init__(
        self,
        surfaces: Sequence[Surface],
        strokes: Sequence[Stroke],
        stamps: Sequence[Stamp],
        camera: Camera,
        *,
        shading: Shading,
        dpi: float,
    ) -> None:
        self.times = shading.supersample
        self.camera = camera.finer(self.times)
        self.width, self.height = self.camera.size
        self.point = dpi / 72.0 * self.times
        bodies = [_Body(surface, self.camera) for surface in surfaces if surface.filled and len(surface.faces)]
        for body in bodies:
            body.hidden = _unvalued(body.surface)
        self.clear = [body for body in bodies if body.surface.alpha < 1.0]
        opaque = [body for body in bodies if body.surface.alpha >= 1.0]
        self.opaque = _Front(opaque, self.camera, shading, self.point)
        self.shading = shading
        self.dashes = sorted({stroke.dash for stroke in strokes if stroke.dash is not None})
        self.segments = self._segments(surfaces, strokes)
        self.stamps = stamps
        self.drawings = len(self.clear) + len(surfaces) + len(strokes)
        self.canvas = np.zeros((self.width * self.height, 4), dtype=np.uint8)
        self.clear_lines: tuple[np.ndarray, np.ndarray] | None = None

    def picture(self) -> np.ndarray:
        """Make the picture, step by step as the module says."""
        if self.opaque.bodies:
            self.opaque.test()
            lines = self.opaque.shade(self.canvas)
            if lines is not None:
                self._ink(lines.ravel())
        if self.clear and self.shading.outline:
            self._outline_clear()
        self._overlay((0, self.height))
        return self._averaged()

    def _ink(self, lines: np.ndarray) -> None:
        """Lay the opaque bodies' outlines over the colored samples."""
        for start in range(0, len(lines), _BAND):
            on = np.flatnonzero(lines[start : start + _BAND]) + start
            share = lines[on].astype(np.float32)[:, None] / 255.0
            under = self.canvas[on].astype(np.float32)
            ink = np.zeros_like(under)
            ink[:, 3] = 255.0
            dark = (under[:, 3] > 0) & (under[:, :3].max(axis=1) < _DARK * 255.0)
            ink[dark, :3] = 160.0
            self.canvas[on] = under + share * (ink - under)

    def _outline_clear(self) -> None:
        """Find the lines of the nearest transparent surface, each at the depth of the surface it runs along."""
        front = _Front(self.clear, self.camera, self.shading, self.point)
        front.test(self.opaque)
        lines = front.shade()
        shape = (self.height, self.width)
        depth = front.depth(front.seen).astype(np.float32).reshape(shape)
        thickened(depth, front.line + 1, keep=np.minimum)
        sample = np.flatnonzero(lines)
        self.clear_lines = sample, depth.ravel()[sample], np.rint(lines.ravel()[sample] * _CLEAR_SHARE).astype(np.uint8)

    # -- what lies over the opaque bodies ----------------------------------------------------------------------------

    def _overlay(self, rows: tuple[int, int]) -> None:
        """Gather and lay over the transparent layers of *rows*, in halves when they are too many to hold."""
        if not self.clear and not len(self.segments.start) and not self.stamps:
            return
        layers = _Layers()
        try:
            self._gather_surfaces(layers, rows)
            self._gather_strokes(layers, rows)
            self._gather_stamps(layers, rows)
        except _TooDeepError:
            if rows[1] - rows[0] > 1:
                layers.pieces.clear()
                middle = (rows[0] + rows[1]) // 2
                self._overlay((rows[0], middle))
                self._overlay((middle, rows[1]))
                return
            msg = f'one row of the picture holds more than {_LAYERS} transparent layers: draw some of the bodies opaque'
            raise ValueError(msg) from None
        if layers.held:
            self._lay(*(np.concatenate(parts) for parts in zip(*layers.pieces, strict=True)))

    def _gather_surfaces(self, layers: _Layers, rows: tuple[int, int]) -> None:
        for drawing, body in enumerate(self.clear):
            for triangles, corners in body.pieces():
                for sample, depth, which in covered(corners, self.width, rows):
                    front = np.flatnonzero(depth < self.opaque.depth(self.opaque.seen[sample]))
                    if not front.size:
                        continue
                    rgb, _, _ = self.opaque.look(body, triangles[which[front]], sample[front])
                    layers.add(
                        sample[front],
                        depth[front],
                        _bytes(rgb, body.surface.alpha),
                        np.full(len(front), drawing),
                    )

        if self.clear_lines is not None:
            sample, depth, strength = self.clear_lines
            part = slice(*np.searchsorted(sample, [rows[0] * self.width, rows[1] * self.width]))
            rgba = np.zeros((len(sample[part]), 4), dtype=np.uint8)
            rgba[:, 3] = strength[part]
            layers.add(sample[part], depth[part] - _LIFT, rgba, np.zeros(len(rgba)))

    def _gather_strokes(self, layers: _Layers, rows: tuple[int, int]) -> None:
        segments = self.segments
        if not len(segments.start):
            return
        start, end = self.camera.project(segments.start)[0], self.camera.project(segments.end)[0]
        length = np.nan_to_num(np.hypot(end[:, 0] - start[:, 0], end[:, 1] - start[:, 1]))
        # how far along its own drawing each piece begins, on the page
        along = np.cumsum(length) - length
        first = np.flatnonzero(np.diff(segments.drawing, prepend=-1))
        along -= np.repeat(along[first], np.diff(first, append=len(along)))
        for at in range(0, len(start), BUDGET // 4):
            part = slice(at, at + BUDGET // 4)
            for sample, depth, which, distance, share in stroked(
                start[part], end[part], segments.half[part], self.width, rows
            ):
                i = which + at
                kept = self._dashed(segments.dash[i], along[i] + share * length[i])
                kept &= self._before(sample, depth, distance)
                front = np.flatnonzero(kept)
                i = i[front]
                layers.add(sample[front], depth[front] - _LIFT, segments.rgba[i], segments.drawing[i])

    def _dashed(self, dash: np.ndarray, along: np.ndarray) -> np.ndarray:
        """Whether a point *along* its line falls on a dash; ``-1`` is an unbroken line."""
        kept = np.ones(len(dash), dtype=bool)
        for number, (offset, pattern) in enumerate(self.dashes):
            on = np.flatnonzero(dash == number)
            ends = np.cumsum([*pattern, *(pattern if len(pattern) % 2 else ())]) * self.point
            phase = np.mod(along[on] + offset * self.point, ends[-1])
            kept[on] = np.searchsorted(ends, phase, side='right') % 2 == 0
        return kept

    def _gather_stamps(self, layers: _Layers, rows: tuple[int, int]) -> None:
        for number, stamp in enumerate(self.stamps):
            reach = int(np.ceil(stamp.reach * self.point))
            step = np.arange(-reach, reach + 1)
            right, down = (grid.ravel() for grid in np.meshgrid(step, step))
            on = np.asarray(stamp.shape(np.stack([right, -down], axis=1) / self.point), dtype=bool)
            right, down = right[on], down[on]
            if not len(right):
                continue
            distance = np.hypot(right, down)
            points = self.camera.project(np.asarray(stamp.points, dtype=float))[0]
            points = points[np.isfinite(points).all(axis=1)]
            inside = (np.abs(points[:, 0] - self.width / 2) < self.width / 2 + reach + 1) & (
                (points[:, 1] > rows[0] - reach - 1) & (points[:, 1] < rows[1] + reach + 1)
            )
            points = points[inside]
            rgba = _bytes(np.asarray([stamp.color], dtype=np.float32), stamp.alpha)
            for at in range(0, len(points), max(1, BUDGET // len(right))):
                owner, cell = runs(np.full(len(points[at : at + max(1, BUDGET // len(right))]), len(right)))
                owner += at
                column = np.floor(points[owner, 0]).astype(np.int64) + right[cell]
                row = np.floor(points[owner, 1]).astype(np.int64) + down[cell]
                here = np.flatnonzero((column >= 0) & (column < self.width) & (row >= rows[0]) & (row < rows[1]))
                sample, depth = row[here] * self.width + column[here], points[owner[here], 2]
                front = np.flatnonzero(self._before(sample, depth, distance[cell[here]]))
                layers.add(
                    sample[front],
                    depth[front] - _LIFT,
                    np.broadcast_to(rgba, (len(front), 4)),
                    np.full(len(front), self.drawings + number),
                )

    def _before(self, sample: np.ndarray, depth: np.ndarray, distance: np.ndarray) -> np.ndarray:
        """Whether a stroke or stamp, its axis *distance* away at *depth*, is seen before the opaque surface there."""
        seen = self.opaque.seen[sample]
        behind = depth - self.opaque.depth(seen)
        front = behind <= _LIFT
        # the slope is asked for only where it decides
        near = np.flatnonzero(~front & (behind <= _LIFT + _STEEP * distance))
        if near.size:
            slope = np.minimum(np.hypot(*self.opaque.slopes(seen[near])), _STEEP)
            front[near] = behind[near] <= _LIFT + slope * distance[near]
        return front

    def _lay(self, sample: np.ndarray, depth: np.ndarray, rgba: np.ndarray, drawing: np.ndarray) -> None:
        """Lay the gathered pieces over the canvas, the farthest first; a stroke covers a sample once."""
        order = np.lexsort((depth, drawing, sample))
        again = (np.diff(sample[order], prepend=-1) == 0) & (np.diff(drawing[order], prepend=-1) == 0)
        order = order[~again | (drawing[order] < len(self.clear))]
        order = order[np.lexsort((drawing[order], -depth[order], sample[order]))]
        sample, rgba = sample[order], rgba[order]
        first = np.flatnonzero(np.diff(sample, prepend=-1))
        layer = np.arange(len(sample)) - np.repeat(first, np.diff(first, append=len(sample)))
        touched = sample[first]
        place = np.repeat(np.arange(len(first)), np.diff(first, append=len(sample)))
        under = self.canvas[touched].astype(np.float32)
        order = np.argsort(layer, kind='stable')
        ends = np.cumsum(np.bincount(layer))
        for start, end in zip([0, *ends[:-1]], ends, strict=True):
            which = order[start:end]
            over = rgba[which].astype(np.float32)
            share = over[:, 3:] / 255.0
            over[:, 3] = 255.0
            under[place[which]] += share * (over - under[place[which]])
        self.canvas[touched] = np.rint(under)

    def _segments(self, surfaces: Sequence[Surface], strokes: Sequence[Stroke]) -> _Segments:
        """Every stroke, and the edges of every unfilled surface, as straight pieces; one drawing number each."""
        empty = np.empty((0, 3))
        starts, ends, drawings, colors, halves, dashes = [empty], [empty], [], [], [], []

        def add(start: np.ndarray, end: np.ndarray, rgba: np.ndarray, width: float, dash: int) -> None:
            starts.append(start)
            ends.append(end)
            drawings.append(len(start))
            colors.append(rgba)
            halves.append(max(width * self.point, 1.0) / 2.0)
            dashes.append(dash)

        for surface in surfaces:
            wires = not surface.filled and surface.edge is not None and len(surface.faces) > 0
            pairs = _edges(surface.faces) if wires else np.empty((0, 2), dtype=int)
            rgba = _bytes(np.asarray([surface.edge or (0.0, 0.0, 0.0)], dtype=np.float32), surface.alpha)
            add(surface.vertices[pairs[:, 0]], surface.vertices[pairs[:, 1]], rgba, surface.edge_width, -1)
        for stroke in strokes:
            points = np.asarray(stroke.points, dtype=float)
            dash = -1 if stroke.dash is None else self.dashes.index(stroke.dash)
            rgba = _bytes(np.asarray([stroke.color], dtype=np.float32), stroke.alpha)
            add(points[:-1], points[1:], rgba, stroke.width, dash)
        counts = np.asarray(drawings, dtype=int)
        return _Segments(
            start=np.concatenate(starts),
            end=np.concatenate(ends),
            drawing=np.repeat(np.arange(len(counts)) + len(self.clear), counts),
            rgba=np.repeat(np.concatenate([np.empty((0, 4), dtype=np.uint8), *colors]), counts, axis=0),
            half=np.repeat(np.asarray(halves, dtype=float), counts),
            dash=np.repeat(np.asarray(dashes, dtype=int), counts),
        )

    # -- the picture's own size --------------------------------------------------------------------------------------

    def _averaged(self) -> np.ndarray:
        """The samples averaged to pixels, the color weighted by its opacity and given back straight."""
        n = self.times
        rows, columns = self.height // n, self.width // n
        picture = np.empty((rows, columns, 4), dtype=np.uint8)
        fine = self.canvas.reshape(self.height, self.width, 4)
        for row in range(0, rows, 256):
            part = fine[row * n : (row + 256) * n].reshape(-1, n, columns, n, 4)
            mean = part.astype(np.float32).mean(axis=(1, 3))
            mean[..., :3] *= 255.0 / np.maximum(mean[..., 3:], 1e-6)
            picture[row : row + 256] = np.rint(np.clip(mean, 0.0, 255.0))
        return picture


def _bytes(rgb: np.ndarray, alpha: float) -> np.ndarray:
    """*rgb* rows with *alpha* beside each, as bytes."""
    rgba = np.empty((len(rgb), 4), dtype=np.uint8)
    rgba[:, :3] = np.clip(np.asarray(rgb) * 255.0, 0.0, 255.0)
    rgba[:, 3] = round(min(max(alpha, 0.0), 1.0) * 255.0)
    return rgba


def _unvalued(surface: Surface) -> np.ndarray | None:
    """Which faces of *surface* carry a value that is not a number, or ``None`` when none does."""
    if surface.values is None:
        return None
    missing = np.isnan(surface.values)
    if not missing.any():
        return None
    return missing[surface.faces].any(axis=1) if surface.at_node else missing


def _edges(faces: np.ndarray) -> np.ndarray:
    """Each edge of *faces* once, as its two vertices."""
    pairs = np.stack([faces, np.roll(faces, -1, axis=1)], axis=-1).reshape(-1, 2)
    low, high = pairs.min(axis=1).astype(np.int64), pairs.max(axis=1).astype(np.int64)
    once = np.unique(low << 32 | high)
    return np.stack([once >> 32, once & _NUMBER], axis=1)


def _on_edge(
    shares: np.ndarray, arms: tuple[np.ndarray, ...], area: np.ndarray, places: np.ndarray, corners: int
) -> np.ndarray:
    """How far each sample is from the nearest edge of its FACE; the cuts a polygon is fanned along are no edges."""
    ux, uy, vx, vy = arms
    across = shares * (area[:, None] / np.maximum(_lengths(ux, uy, vx, vy), 1e-12))
    across[places[:, 2] != corners - 1, 1] = np.inf
    across[places[:, 1] != 1, 2] = np.inf
    return across.min(axis=1)


def _lengths(ux: np.ndarray, uy: np.ndarray, vx: np.ndarray, vy: np.ndarray) -> np.ndarray:
    """The length of the side opposite each corner of a triangle given by two arms from its first corner."""
    return np.stack([np.hypot(vx - ux, vy - uy), np.hypot(vx, vy), np.hypot(ux, uy)], axis=1)
