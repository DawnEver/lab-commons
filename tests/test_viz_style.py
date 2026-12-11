"""The plotting values are DATA: colormaps, palettes and plot style read from ``lab_commons/viz/data``.

Measured here: the tables carry the named colormaps and palettes in their declared shape; each matplotlib-published
row equals matplotlib's own (the reference the rows were sampled from); a :class:`Scale` resolves its name through the
tables and refuses any other name with the list; a :class:`Style` refuses a theme the plot style does not state; and
the matplotlib adapter draws from the tables rather than from its library's registry.
"""

from __future__ import annotations

import re
import tomllib
from importlib.resources import files
from pathlib import Path

import pytest

from lab_commons.viz import Scale, Style, style

_HEX = re.compile(r'#[0-9A-F]{6}')
_STEPS = 256
#: The colormaps and palettes the tables promise, by name.
_COLORMAPS = {
    'viridis', 'plasma', 'inferno', 'magma', 'cividis', 'coolwarm', 'RdBu', 'jet', 'turbo', 'gray', 'prism', 'flag',
    'rainbow', 'winter', 'copper', 'berlin', 'brg', 'Blues', 'Greens', 'Reds',
}  # fmt: skip
_PALETTES = {'tab10', 'tab20', 'tab20b', 'vivid12', 'categorical20'}
_REPO = Path(__file__).resolve().parents[1]


def test_the_tables_carry_every_named_colormap_and_palette() -> None:
    assert set(style.colormap_names()) == _COLORMAPS
    assert set(style.palette_names()) == _PALETTES
    assert style.themes() == ('light', 'dark')


@pytest.mark.parametrize('name', sorted(_COLORMAPS))
def test_a_colormap_is_256_hex_steps(name: str) -> None:
    steps = style.colormap(name)
    assert len(steps) == _STEPS
    assert all(_HEX.fullmatch(step) for step in steps)
    assert style.colormap_kind(name) in {'sequential', 'diverging', 'cyclic'}


@pytest.mark.parametrize('name', sorted(_PALETTES))
def test_a_palette_is_hex_and_its_dark_row_names_the_same_categories(name: str) -> None:
    light, dark = style.palette(name), style.palette(name, 'dark')
    assert all(_HEX.fullmatch(color) for color in (*light, *dark))
    assert len(light) == len(dark)
    assert len(set(light)) == len(light), 'two categories share a color'


def test_the_tables_ship_in_the_package() -> None:
    """The wheel packs ``src/lab_commons`` whole; the tables are package files read through importlib.resources."""
    wheel = tomllib.loads((_REPO / 'pyproject.toml').read_text(encoding='utf-8'))['tool']['hatch']['build']['targets']
    assert wheel['wheel']['packages'] == ['src/lab_commons']
    for name in ('colormaps', 'palettes', 'plot_style'):
        assert files('lab_commons.viz').joinpath('data', f'{name}.toml').is_file()


def test_an_unknown_name_is_refused_with_the_names_there_are() -> None:
    with pytest.raises(ValueError, match=r'no colormap or palette named .nope.; colormaps: viridis.*palettes: tab10'):
        Scale(cmap='nope')
    with pytest.raises(ValueError, match='no palette named'):
        style.palette('nope')
    with pytest.raises(ValueError, match='no theme named'):
        style.palette('tab10', 'sepia')


def test_a_scale_resolves_a_colormap_or_a_palette() -> None:
    assert Scale(cmap='viridis').colors() == style.colormap('viridis')
    assert Scale(cmap='tab10').colors() == style.palette('tab10')


def test_every_colormap_reads_reversed_as_its_r_name() -> None:
    assert Scale(cmap='RdBu_r').colors() == style.colormap('RdBu')[::-1]
    assert style.colormap_kind('RdBu_r') == style.colormap_kind('RdBu')
    with pytest.raises(ValueError, match=r"no colormap or palette named 'nope_r'; colormaps: viridis.*RdBu"):
        Scale(cmap='nope_r')
    with pytest.raises(ValueError, match='no colormap named'):
        style.colormap('tab10_r')


def test_the_mpl_adapter_draws_a_reversed_colormap_from_the_reversed_row() -> None:
    pytest.importorskip('matplotlib')
    from matplotlib.colors import to_hex  # noqa: PLC0415 -- the optional adapter library

    from lab_commons.viz.mpl_frame import _colormap  # noqa: PLC0415

    cmap = _colormap(Scale(cmap='RdBu_r'))
    assert cmap.name == 'RdBu_r'
    assert tuple(to_hex(cmap(at)).upper() for at in range(_STEPS)) == style.colormap('RdBu')[::-1]


def test_the_style_defaults_come_from_the_tables_and_refuse_an_unknown_theme() -> None:
    assert Style().palette == style.palette('tab10')
    with pytest.raises(ValueError, match=r'no plot style for theme .sepia.; plot_style\.toml states: light, dark'):
        Style(theme='sepia')
    light = style.plot_style('light')
    assert light.figure_background == '#FFFFFF'
    assert style.plot_style('dark').text != light.text


def test_matplotlib_publishes_the_same_rows() -> None:
    """The reference: every colormap and the tab palettes equal matplotlib's own, sampled at 256 steps."""
    mpl = pytest.importorskip('matplotlib')
    from matplotlib.colors import to_hex  # noqa: PLC0415 -- the optional reference library

    for name in _COLORMAPS:
        reference = mpl.colormaps[name].resampled(_STEPS)
        assert style.colormap(name) == tuple(to_hex(reference(at)).upper() for at in range(_STEPS)), name
    for name in ('tab10', 'tab20', 'tab20b'):
        assert style.palette(name) == tuple(to_hex(color).upper() for color in mpl.colormaps[name].colors), name


def test_the_mpl_adapter_draws_from_the_tables() -> None:
    pytest.importorskip('matplotlib')
    import matplotlib as mpl  # noqa: PLC0415 -- the optional adapter library
    from matplotlib.colors import to_hex  # noqa: PLC0415

    from lab_commons.viz import Field  # noqa: PLC0415
    from lab_commons.viz.mpl import MplRenderer  # noqa: PLC0415

    renderer = MplRenderer(Style(theme='dark'))
    try:
        assert mpl.rcParams['axes.facecolor'] == style.plot_style('dark').axes_background
        frame = renderer.frame()
        frame.draw_field(Field(x=[0, 1, 0, 1], y=[0, 0, 1, 1], values=[0, 1, 2, 3], scale=Scale(cmap='berlin')))
        cmap = frame.axes.collections[0].get_cmap()
        assert tuple(to_hex(cmap(at)).upper() for at in range(_STEPS)) == style.colormap('berlin')
    finally:
        renderer.close()
