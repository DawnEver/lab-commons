"""The plotting VALUES, read from data: colormaps, categorical palettes and the plot style per theme.

DATA IS SEPARATE FROM CODE. The values live in ``lab_commons/viz/data`` -- ``colormaps.toml`` (256-step lookup
tables), ``palettes.toml`` (categorical sequences) and ``plot_style.toml`` (background, grid, axis, ticks, type
sizes and line widths, per theme) -- and ship in the wheel. This module is their ONE reader: every renderer, the
vocabulary's :class:`~lab_commons.viz.Scale` check and :class:`~lab_commons.viz.Style`'s default palette draw from
it, so a color changes in one file and every picture follows.

WHAT A SCALE NAMES. A :class:`~lab_commons.viz.Scale`'s ``cmap`` is a colormap or a palette name: a colormap is
read as its 256 steps, a palette as a listed colormap of its own colors (as matplotlib reads ``tab10``). Every colormap
also reads reversed as ``<name>_r`` (matplotlib's convention) -- one rule, never a second table row. A name in
neither table is refused with every name there is.

It imports no plotting library and nothing of :mod:`lab_commons.viz`, which imports it.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, fields
from functools import cache
from importlib.resources import files
from typing import Any

__all__ = [
    'PlotStyle',
    'colormap',
    'colormap_kind',
    'colormap_names',
    'palette',
    'palette_names',
    'plot_style',
    'scale_colors',
    'themes',
]


@cache
def _table(name: str) -> dict[str, Any]:
    """The parsed ``data/<name>.toml``, read once per process."""
    return tomllib.loads(files('lab_commons.viz').joinpath('data', f'{name}.toml').read_text(encoding='utf-8'))


def themes() -> tuple[str, ...]:
    """Every theme ``plot_style.toml`` states a style for, in file order."""
    return tuple(_table('plot_style'))


def colormap_names() -> tuple[str, ...]:
    """Every colormap ``colormaps.toml`` carries, in file order."""
    return tuple(_table('colormaps'))


def palette_names() -> tuple[str, ...]:
    """Every palette ``palettes.toml`` carries, in file order."""
    return tuple(_table('palettes'))


def _unknown(kind: str, name: str, names: tuple[str, ...]) -> str:
    return f'no {kind} named {name!r}; the tables carry: {", ".join(names)}'


def _colormap_row(name: str) -> tuple[str, bool] | None:
    """The table row colormap *name* reads and whether it reads it reversed (``<row>_r``); None for no row."""
    table = _table('colormaps')
    if name in table:
        return name, False
    if name.endswith('_r') and name[:-2] in table:
        return name[:-2], True
    return None


def colormap(name: str) -> tuple[str, ...]:
    """The 256 ``#RRGGBB`` steps of colormap *name*, bottom of the scale first; ``<row>_r`` reads *row* reversed."""
    row = _colormap_row(name)
    if row is None:
        raise ValueError(_unknown('colormap', name, colormap_names()))
    colors = tuple(_table('colormaps')[row[0]]['colors'])
    return colors[::-1] if row[1] else colors


def colormap_kind(name: str) -> str:
    """Whether colormap *name* is ``sequential``, ``diverging`` or ``cyclic`` (a reverse keeps its row's kind)."""
    row = _colormap_row(name)
    if row is None:
        raise ValueError(_unknown('colormap', name, colormap_names()))
    return _table('colormaps')[row[0]]['kind']


def palette(name: str, theme: str = 'light') -> tuple[str, ...]:
    """The color sequence of palette *name* for *theme* (its ``light`` or ``dark`` row)."""
    table = _table('palettes')
    if name not in table:
        raise ValueError(_unknown('palette', name, palette_names()))
    if theme not in themes():
        raise ValueError(_unknown('theme', theme, themes()))
    return tuple(table[name][theme])


def scale_colors(name: str) -> tuple[str, ...]:
    """The colors a scale named *name* maps values onto: a colormap's 256 steps, else a palette's own colors."""
    if _colormap_row(name) is not None:
        return colormap(name)
    if name in _table('palettes'):
        return palette(name)
    msg = (
        f'no colormap or palette named {name!r}; colormaps: {", ".join(colormap_names())} (each also as <name>_r); '
        f'palettes: {", ".join(palette_names())}'
    )
    raise ValueError(msg)


@dataclass(frozen=True)
class PlotStyle:
    """One theme's row of ``plot_style.toml``: colors ``#RRGGBB``, sizes in points stated at ``font_size``."""

    figure_background: str
    axes_background: str
    text: str
    axis: str
    grid: str
    tick: str
    font_size: float
    label_size: float
    title_size: float
    tick_size: float
    axis_width: float
    grid_width: float
    tick_width: float
    line_width: float
    marker_size: float


def plot_style(theme: str = 'light') -> PlotStyle:
    """The plot style of *theme*; a row with a missing or an unknown key is refused by the dataclass."""
    table = _table('plot_style')
    if theme not in table:
        raise ValueError(_unknown('theme', theme, themes()))
    row = table[theme]
    unknown = sorted(set(row) - {field.name for field in fields(PlotStyle)})
    if unknown:
        msg = f'plot_style.toml [{theme}] carries keys PlotStyle does not: {unknown}'
        raise ValueError(msg)
    return PlotStyle(**row)
