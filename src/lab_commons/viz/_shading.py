"""SHADING: how a visible point of a surface looks -- its normal, its light, its outline, how enclosed it is.

The middle layer of the depth raster (:mod:`lab_commons.viz.depth`), NumPy only. It works on what is SEEN: a pixel's
normal and color are found after the depth test, so their cost follows the picture and not the model.

Directions are in VIEW space: x to the right of the page, y up it, z toward the eye.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from lab_commons.viz._coverage import runs

__all__ = [
    'CREASE',
    'FIELD_SHADE',
    'SILHOUETTE',
    'SILHOUETTE_NEXT',
    'Relief',
    'Shading',
    'breaks',
    'enclosed',
    'face_normals',
    'fading',
    'lit',
    'sight',
    'thickened',
]

#: The one light, from the upper left and in front: a unit vector.
_LIGHT = np.array([-0.36, 0.48, 0.8], dtype=np.float32)

#: The direction halfway between the light and the eye, and how tight the highlight about it is.
_HALFWAY = np.array([-0.36, 0.48, 1.8], dtype=np.float32) / np.float32(np.sqrt(0.36**2 + 0.48**2 + 1.8**2))
_TIGHT = 32

#: A color read against a color bar loses at most this share to the light, none where the surface faces the eye, and
#: this share of what enclosure would take from a body of one color.
FIELD_SHADE = 0.25

#: A point where more faces than this meet (the middle of a disc cut in sectors) keeps each face's own normal: the
#: faces around it are averaged pair by pair, and the pairs grow with their square.
_CROWDED = 64

#: How many faces are resolved at once.
_FACES = 1 << 17

#: The lines :func:`breaks` finds after a pixel: a crease within a body, and the outline of a body before another, by
#: which of the two pixels it belongs to -- the nearer, this one or the next.
CREASE, SILHOUETTE, SILHOUETTE_NEXT = 1, 2, 3

#: How far two neighboring pixels' depths part before one surface ends there (pixels, on a surface facing the eye).
_STEP = 2.0

#: The angle between two neighboring pixels' normals that draws a crease (its cosine: 30 degrees).
_BEND = np.cos(np.radians(30.0))


#: A run is followed so many times the width of a whole line's body, and a greater width is looked for so far.
_LONG, _NEAR = 4.0, 2.0


@dataclass(frozen=True)
class Shading:
    """How the depth raster draws surfaces; the default reads like a technical illustration.

    Attributes:
        supersample: the raster is computed this many times finer each way and averaged; ``1`` leaves stairs.
        crease: two faces meeting at more than this angle (degrees) keep a sharp edge between them, and any smaller
            angle is shaded as one curved surface; ``0`` shades every face flat.
        key: the strength of the one light; above ``1`` a wall turned a little away from it still has its whole color.
        sky: how much light comes from the sky, ``0`` to ``1``: all of it on what faces up the page, half on what
            faces the eye. It is added to the one light, and a color fully lit is the color itself.
        ambient: the share of a color that no turning from the light takes away, ``0`` to ``1``.
        outline: how dark the line around a body and along its creases is, ``0`` (none) to ``1`` (black);
            it fades with the width on the page of what it runs along, so that a body as slender as its outline keeps
            its color. A transparent body's is half as dark.
        outline_width: that line's width in points.
        occlusion: how much of the light a point enclosed by nearer surfaces loses, ``0`` (none) to ``1``.
        gloss: the strength of the highlight on a surface of one color; a surface colored by values has none.

    """

    supersample: int = 2
    crease: float = 30.0
    key: float = 1.4
    sky: float = 0.35
    ambient: float = 0.55
    outline: float = 0.75
    outline_width: float = 0.5
    occlusion: float = 0.35
    gloss: float = 0.06

    def __post_init__(self) -> None:
        """Refuse a raster of no samples and a share outside its range, each named."""
        if self.supersample < 1:
            msg = f'supersample is a whole number of samples each way, 1 or more; got {self.supersample}'
            raise ValueError(msg)
        if self.key < 0.0:
            msg = f'key is the strength of a light, 0 or more; got {self.key}'
            raise ValueError(msg)
        for name in ('sky', 'ambient', 'outline', 'occlusion', 'gloss'):
            if not 0.0 <= getattr(self, name) <= 1.0:
                msg = f'{name} is a share between 0 and 1; got {getattr(self, name)}'
                raise ValueError(msg)


def face_normals(vertices: np.ndarray, faces: np.ndarray, view: np.ndarray) -> np.ndarray:
    """Each face's normal in view space, as long as the face is large; *view* is the linear part of the camera."""
    normals = np.empty((len(faces), 3), dtype=np.float32)
    for start in range(0, len(faces), _FACES):
        corners = vertices[faces[start : start + _FACES]]
        corners = (corners.reshape(-1, 3) @ view.T).reshape(corners.shape)
        arms = corners[:, 1:] - corners[:, :1]
        normals[start : start + _FACES] = np.cross(arms[:, :-1], arms[:, 1:]).sum(axis=1)
    return normals


def _welded(vertices: np.ndarray) -> np.ndarray:
    """One number per point in space: vertices at one place share it, so a body cut along its faces is whole again."""
    mixed = np.zeros(len(vertices), dtype=np.uint64)
    low = np.nanmin(vertices, axis=0)
    span = float(np.nanmax(np.nanmax(vertices, axis=0) - low)) or 1.0
    for axis in range(3):
        cell = np.nan_to_num(np.rint((vertices[:, axis] - low[axis]) * (2.0**30 / span)))
        mixed = mixed * np.uint64(0x9E3779B97F4A7C15) + cell.astype(np.int64).astype(np.uint64)
    return np.unique(mixed, return_inverse=True)[1].astype(np.int32)


class Relief:
    """One surface's normals: the face's own, or at a corner the mean of the faces around that make no crease with it.

    A face counts by its area, so a bend's narrow facets do not tilt the long straight side they run into.
    """

    def __init__(self, vertices: np.ndarray, faces: np.ndarray, view: np.ndarray, *, crease: float) -> None:
        """Find every face's normal, and which faces meet at each point."""
        self._cosine = float(np.cos(np.radians(crease)))
        self._faces = faces
        self._normals = face_normals(vertices, faces, view)
        self._point = _welded(vertices)
        met = self._point[faces.ravel()]
        self._count = np.bincount(met, minlength=int(self._point.max(initial=0)) + 1).astype(np.int32)
        self._start = np.cumsum(self._count) - self._count
        self._around = (np.argsort(met) // faces.shape[1]).astype(np.int32)

    def corners(self, faces: np.ndarray) -> np.ndarray:
        """The unit normal at every corner of *faces*, ``(len(faces), corners, 3)``, on the side of the face's own."""
        own = _unit(self._normals[faces])
        width = self._faces.shape[1]
        points = self._point[self._faces[faces]].ravel()
        count = self._count[points].astype(np.int64)
        alone = count > _CROWDED
        count[alone] = 1
        corner, index = runs(count)
        near = self._around[self._start[points[corner]] + index]
        near = np.where(alone[corner], faces[corner // width], near)
        around = self._normals[near]
        size = np.sqrt(np.einsum('ij,ij->i', around, around))
        along = np.einsum('ij,ij->i', around, own[corner // width])
        share = np.where(np.abs(along) >= self._cosine * size, np.sign(along), 0.0)
        total = np.stack([np.bincount(corner, around[:, k] * share, len(points)) for k in range(3)], axis=1)
        length = np.sqrt(np.einsum('ij,ij->i', total, total))
        mean = np.where((length > 0)[:, None], total, np.repeat(own, width, axis=0))
        return _unit(mean.astype(np.float32)).reshape(len(faces), width, 3)


def _unit(vectors: np.ndarray) -> np.ndarray:
    length = np.sqrt(np.einsum('ij,ij->i', vectors, vectors))
    return vectors / np.where(length > 0, length, 1.0)[:, None]


def lit(rgb: np.ndarray, normals: np.ndarray, shading: Shading, *, field: bool) -> np.ndarray:
    """*rgb* under the light, on unit *normals* toward the eye; *field* keeps a value's color readable on its bar."""
    diffuse = np.clip(normals @ _LIGHT, 0.0, 1.0)[:, None]
    if field:
        facing = _LIGHT[2]
        return rgb * (1.0 - FIELD_SHADE * (1.0 - np.minimum(diffuse / facing, 1.0)))
    light = np.minimum(shading.key * diffuse + shading.sky * (0.5 + 0.5 * normals[:, 1:2]), 1.0)
    shaded = rgb * (shading.ambient + (1.0 - shading.ambient) * light)
    if shading.gloss:
        shaded = shaded + shading.gloss * np.clip(normals @ _HALFWAY, 0.0, 1.0)[:, None] ** _TIGHT
    return shaded


def breaks(body: np.ndarray, depth: np.ndarray, slope: np.ndarray, normals: np.ndarray, axis: int) -> np.ndarray:
    """Which line runs between each pixel and the next along *axis*: none, a crease or the outline of one of them.

    A surface ends where the body changes or where the depth steps further than both sides' own slopes explain; a
    crease is where the normal turns. *body* is ``-1`` where nothing is.
    """
    one = tuple(slice(None, -1) if k == axis else slice(None) for k in range(2))
    two = tuple(slice(1, None) if k == axis else slice(None) for k in range(2))
    seen = (body[one] >= 0) & (body[two] >= 0)
    allowed = _STEP * (1.0 + slope[one] + slope[two])
    with np.errstate(invalid='ignore'):
        apart = np.abs(depth[one] - depth[two]) > allowed
    turned = np.einsum('ijk,ijk->ij', normals[one], normals[two]) < _BEND
    line = np.where(seen & turned, CREASE, 0).astype(np.uint8)
    ends = (body[one] != body[two]) | (seen & apart)
    line[ends] = np.where(depth[one] <= depth[two], SILHOUETTE, SILHOUETTE_NEXT)[ends]
    return line


def thickened(values: np.ndarray, width: int, *, keep: np.ufunc = np.maximum) -> np.ndarray:
    """*values* spread *width* pixels wide each way; where two meet *keep* chooses. Done in place."""
    for axis in range(2):
        source = values.copy()
        for shift in range(-(width // 2), width - width // 2):
            if shift == 0:
                continue
            ahead, behind = slice(max(shift, 0), min(shift, 0) or None), slice(max(-shift, 0), min(-shift, 0) or None)
            into = (ahead, slice(None)) if axis == 0 else (slice(None), ahead)
            out_of = (behind, slice(None)) if axis == 0 else (slice(None), behind)
            keep(values[into], source[out_of], out=values[into])
    return values


def _spans(broken: np.ndarray, longest: float) -> tuple[np.ndarray, np.ndarray]:
    """The unbroken run along the second axis each pixel lies in: its number and its length, *longest* at most."""
    first = np.ones(broken.shape, dtype=bool)
    first[:, 1:] = broken[:, :-1]
    start = np.flatnonzero(first)
    length = np.diff(start, append=first.size)
    number = np.repeat(np.arange(len(start), dtype=np.int32), length)
    held = np.repeat(np.minimum(length, longest).astype(np.float32), length)
    return number.reshape(broken.shape), held.reshape(broken.shape)


def _greatest(values: np.ndarray, number: np.ndarray, reach: int) -> np.ndarray:
    """The greatest of *values* within *reach* pixels along the second axis, in the same run (*number*)."""
    shift, left = 1, reach
    while left > 0:
        shift = min(shift, left)
        most = values.copy()
        same = number[:, :-shift] == number[:, shift:]
        np.maximum(most[:, :-shift], np.where(same, values[:, shift:], 0.0), out=most[:, :-shift])
        np.maximum(most[:, shift:], np.where(same, values[:, :-shift], 0.0), out=most[:, shift:])
        values, left, shift = most, left - shift, 2 * shift
    return values


def _widths(down: np.ndarray, across: np.ndarray, full: float) -> np.ndarray:
    """How wide the strip is that each pixel lies in, *down* and *across* saying where it ends below and beside one.

    A strip's runs along the row and along the column span its width, square to it, whatever way it lies. Where it is
    cut short, by what crosses before it, the runs are short too: a pixel has the greatest width found near it along
    its own runs. Nothing further than :func:`sight` of *full* counts, so rows can be worked some at a time.
    """
    (beside, along), (below, up) = _spans(across, _LONG * full), _spans(down.T, _LONG * full)
    width = along * up.T / np.hypot(along, up.T)
    reach = min(int(_NEAR * full), min(width.shape) - 1)
    return _greatest(_greatest(width, beside, reach).T, below, reach).T


def sight(full: float) -> int:
    """How many rows away the width at a pixel depends on, *full* being the width from which a line is whole."""
    return int(np.ceil((_LONG + _NEAR) * full)) + 1


def fading(down: np.ndarray, across: np.ndarray, *, none: float, full: float, crease: float) -> np.ndarray:
    """How strongly a line is drawn after each pixel, 0 to 1, by the width on the page of what it runs along.

    *down* and *across* are the lines :func:`breaks` found below and to the right of each pixel. An outline runs along
    the nearer body, so a sliver of a far one takes nothing from it; a crease, drawn *crease* times as strongly, runs
    along the narrower of its two sides. Under *none* pixels wide it takes no line, from *full* a whole one.
    """
    strength = np.zeros(down.shape, dtype=np.float32)
    for least in (CREASE, SILHOUETTE):
        share = np.clip((_widths(down >= least, across >= least, full) - none) / (full - none), 0.0, 1.0)
        for line, axis in ((down, 0), (across, 1)):
            one = (slice(None, -1), slice(None)) if axis == 0 else (slice(None), slice(None, -1))
            two = (slice(1, None), slice(None)) if axis == 0 else (slice(None), slice(1, None))
            kind, this, following = line[one], share[one], share[two]
            if least == CREASE:
                drawn = np.where(kind == CREASE, crease * np.minimum(this, following), 0.0)
            else:
                drawn = np.where(kind == SILHOUETTE, this, np.where(kind == SILHOUETTE_NEXT, following, 0.0))
            np.maximum(strength[one], drawn, out=strength[one])
    return strength


def enclosed(depth: np.ndarray, slope_x: np.ndarray, slope_y: np.ndarray, reach: float) -> np.ndarray:
    """How enclosed each pixel is by nearer surfaces within *reach* pixels, 0 (open) to 1.

    Eight directions at three distances; what stands before the pixel's own tangent plane hides light, and the less
    the further before it stands, so a body far in front leaves a soft trace and not a black band.
    """
    dark = np.zeros(depth.shape, dtype=np.float32)
    rows, columns = depth.shape
    plane = np.where(np.isfinite(depth), depth, -np.inf)  # nothing is enclosed where nothing is
    for ring, share in enumerate((0.3, 0.6, 1.0)):
        for turn in range(8):
            angle = np.pi * (turn / 4.0 + ring / 12.0)
            dx, dy = round(reach * share * np.cos(angle)), round(reach * share * np.sin(angle))
            if (dx == 0 and dy == 0) or abs(dx) >= columns or abs(dy) >= rows:
                continue
            here = (slice(max(-dy, 0), rows - max(dy, 0)), slice(max(-dx, 0), columns - max(dx, 0)))
            there = (slice(max(dy, 0), rows + min(dy, 0)), slice(max(dx, 0), columns + min(dx, 0)))
            before = plane[here] + slope_x[here] * dx + slope_y[here] * dy - depth[there]
            before = np.maximum(before / np.float32(np.hypot(dx, dy)) - 0.1, 0.0)
            dark[here] += np.minimum(before, 1.0) / (1.0 + (0.25 * before) ** 2)
    return _evened(np.minimum(dark / 14.0, 1.0), depth, max(1, round(reach / 8.0)))


def _evened(dark: np.ndarray, depth: np.ndarray, reach: int) -> np.ndarray:
    """*dark* averaged over *reach* pixels each way, within one surface: a pixel whose depth steps away is another.

    The few directions :func:`enclosed` looks in leave streaks behind slender bodies.
    """
    for axis in range(2):
        total, count = dark.copy(), np.ones_like(dark)
        for shift in range(1, reach + 1):
            one = (slice(None, -shift), slice(None)) if axis == 0 else (slice(None), slice(None, -shift))
            two = (slice(shift, None), slice(None)) if axis == 0 else (slice(None), slice(shift, None))
            with np.errstate(invalid='ignore'):
                same = np.abs(depth[one] - depth[two]) <= 2.0 * _STEP * shift
            total[one] += np.where(same, dark[two], 0.0)
            total[two] += np.where(same, dark[one], 0.0)
            count[one] += same
            count[two] += same
        dark = total / count
    return dark
