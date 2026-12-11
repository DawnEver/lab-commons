"""Color legibility measured, and the shipped plot style and designed palette held to it.

The measures (:mod:`lab_commons.viz.legibility`) against known values: WCAG contrast of black on white is 21:1, a hue
gap is symmetric and at most 180 degrees, a CVD simulation of a grey is the grey. The data against the measures: the
plot style's text reads at 4.5:1 and its axis and ticks at 3:1 on its own background; every ``categorical20`` color
reads at 3:1 on the plot background of its theme; its first three stay 0.10 apart (Delta E_OK) and its first six
0.075 apart under every vision, and the whole sequence 0.08 apart under normal vision -- beyond six, a category is
told by its line, marker and label too.
"""

from __future__ import annotations

import pytest

from lab_commons.viz import style
from lab_commons.viz.legibility import VISIONS, contrast_ratio, distinguishability, hue_distance, simulate

_TEXT, _GRAPHIC = 4.5, 3.0
_FLOORS = {3: 0.10, 6: 0.075}
_SEQUENCE_FLOOR = 0.08


def test_the_measures_meet_their_known_values() -> None:
    assert contrast_ratio('#000000', '#FFFFFF') == pytest.approx(21.0)
    assert contrast_ratio('#777777', '#777777') == pytest.approx(1.0)
    assert hue_distance('#FF0000', '#00FF00') == pytest.approx(hue_distance('#00FF00', '#FF0000'))
    assert 0.0 <= hue_distance('#FF0000', '#00FFFF') <= 180.0
    for vision in VISIONS:
        assert simulate('#808080', vision) == pytest.approx(simulate('#808080', 'normal'), abs=1e-3)
    distance, pair = distinguishability(['#000000', '#FFFFFF', '#000001'], 'normal')
    assert pair == (0, 2)
    assert distance < distinguishability(['#000000', '#FFFFFF'], 'normal')[0] / 10


def test_a_color_that_is_no_hex_is_refused() -> None:
    with pytest.raises(ValueError, match='six-digit hex'):
        contrast_ratio('red', '#FFFFFF')


@pytest.mark.parametrize('theme', style.themes())
def test_the_plot_style_reads_on_its_background(theme: str) -> None:
    look = style.plot_style(theme)
    for background in (look.figure_background, look.axes_background):
        assert contrast_ratio(look.text, background) >= _TEXT
        assert contrast_ratio(look.axis, background) >= _GRAPHIC
        assert contrast_ratio(look.tick, background) >= _GRAPHIC


@pytest.mark.parametrize('theme', style.themes())
def test_every_designed_category_reads_on_the_plot_background(theme: str) -> None:
    background = style.plot_style(theme).axes_background
    for at, color in enumerate(style.palette('categorical20', theme)):
        ratio = contrast_ratio(color, background)
        assert ratio >= _GRAPHIC, f'{theme} category {at + 1}: {ratio:.2f}:1'


@pytest.mark.parametrize('theme', style.themes())
@pytest.mark.parametrize('vision', VISIONS)
def test_the_designed_categories_are_distinguishable(theme: str, vision: str) -> None:
    colors = style.palette('categorical20', theme)
    for count, floor in _FLOORS.items():
        distance, pair = distinguishability(colors[:count], vision)
        assert distance >= floor, f'{theme} {vision}: categories {pair} only {distance:.3f} apart in the first {count}'
    if vision == 'normal':
        distance, pair = distinguishability(colors, vision)
        assert distance >= _SEQUENCE_FLOOR, f'{theme}: categories {pair} only {distance:.3f} apart'
