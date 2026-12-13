"""Color legibility: contrast, hue separation and distinguishability under color-vision deficiency.

Owns the three measures a color choice is held to:

- :func:`contrast_ratio`: WCAG 2.2 contrast ``(L1 + 0.05) / (L2 + 0.05)`` of the sRGB relative luminances; text is
  held to 4.5:1, a required graphic or control boundary to 3:1 (WCAG 1.4.3, 1.4.11).
- :func:`hue_distance`: the OKLCH hue angle between two colors in degrees -- what keeps one color role (an accent,
  a highlight) apart from a categorical sequence.
- :func:`distinguishability`: the smallest pairwise OKLab distance (Delta E_OK, 1.0 = black to white) of a color
  sequence as seen with normal vision and under full-severity protanopia, deuteranopia and tritanopia (Machado,
  Oliveira and Fernandes 2009, applied in linear sRGB); a categorical sequence is held to a floor per vision.

Never: reading a color table (:mod:`lab_commons.viz.style` does), choosing a color, a threshold of its own (the
caller passes the floor it holds a sequence to).
"""

from __future__ import annotations

import math
from itertools import combinations
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ['VISIONS', 'contrast_ratio', 'distinguishability', 'hue_distance', 'oklab', 'simulate']

type Matrix = tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]

#: The full-severity color-vision-deficiency matrices of Machado et al. 2009, on linear sRGB, by vision.
VISIONS: dict[str, Matrix | None] = {
    'normal': None,
    'protanopia': ((0.152286, 1.052583, -0.204868), (0.114503, 0.786281, 0.099216), (-0.003882, -0.048116, 1.051998)),
    'deuteranopia': ((0.367322, 0.860646, -0.227968), (0.280085, 0.672501, 0.047413), (-0.011820, 0.042940, 0.968881)),
    'tritanopia': ((1.255528, -0.076749, -0.178779), (-0.078411, 0.930809, 0.147602), (0.004733, 0.691367, 0.303900)),
}
_HEX_DIGITS = (6, 8)


def _linear(color: str) -> tuple[float, float, float]:
    """The linear sRGB channels of ``#RRGGBB`` (an ``AA`` alpha suffix is ignored)."""
    code = color.removeprefix('#')
    if len(code) not in _HEX_DIGITS:
        msg = f'{color!r} is no #RRGGBB color -- write it as a six-digit hex'
        raise ValueError(msg)
    channels = (int(code[at : at + 2], 16) / 255 for at in (0, 2, 4))
    red, green, blue = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels)  # noqa: PLR2004
    return red, green, blue


def contrast_ratio(foreground: str, background: str) -> float:
    """The WCAG contrast ratio of two opaque ``#RRGGBB`` colors, 1 to 21."""
    lighter, darker = sorted((_luminance(_linear(foreground)), _luminance(_linear(background))), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def _luminance(rgb: tuple[float, float, float]) -> float:
    return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]


def simulate(color: str, vision: str) -> tuple[float, float, float]:
    """The linear sRGB *color* is seen as under *vision* (a key of :data:`VISIONS`), clipped to the gamut."""
    rgb = _linear(color)
    matrix = VISIONS[vision]
    if matrix is None:
        return rgb
    red, green, blue = (min(1.0, max(0.0, sum(m * c for m, c in zip(row, rgb, strict=True)))) for row in matrix)
    return red, green, blue


def oklab(rgb: tuple[float, float, float]) -> tuple[float, float, float]:
    """The OKLab ``(L, a, b)`` of linear sRGB *rgb* (Ottosson 2020)."""
    red, green, blue = rgb
    long = math.cbrt(0.4122214708 * red + 0.5363325363 * green + 0.0514459929 * blue)
    medium = math.cbrt(0.2119034982 * red + 0.6806995451 * green + 0.1073969566 * blue)
    short = math.cbrt(0.0883024619 * red + 0.2817188376 * green + 0.6299787005 * blue)
    return (
        0.2104542553 * long + 0.7936177850 * medium - 0.0040720468 * short,
        1.9779984951 * long - 2.4285922050 * medium + 0.4505937099 * short,
        0.0259040371 * long + 0.7827717662 * medium - 0.8086757660 * short,
    )


def hue_distance(first: str, second: str) -> float:
    """The OKLCH hue angle between two colors, 0 to 180 degrees."""
    angles = [math.degrees(math.atan2(lab[2], lab[1])) for lab in (oklab(_linear(first)), oklab(_linear(second)))]
    gap = abs(angles[0] - angles[1]) % 360
    return min(gap, 360 - gap)


def distinguishability(colors: Sequence[str], vision: str) -> tuple[float, tuple[int, int]]:
    """The smallest pairwise Delta E_OK of *colors* under *vision*, and the index pair that reaches it."""
    labs = [oklab(simulate(color, vision)) for color in colors]
    return min((math.dist(labs[i], labs[j]), (i, j)) for i, j in combinations(range(len(labs)), 2))
