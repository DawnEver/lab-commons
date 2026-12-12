"""``lab_commons.viz.animate`` -- a sequence of drawn figures written as one animated GIF.

THE FRAMES ARE MEASURED IN THE FILE, never on the call returning: the GIF is opened again and its
frame count and per-frame time are read off it, because "it wrote a file" says nothing about whether
the file is the animation that was asked for.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from lab_commons.viz import NullRenderer, Series, animate

viz_mpl = pytest.importorskip('lab_commons.viz.mpl')
image = pytest.importorskip('PIL.Image')


def _drawn(renderer_type: type, phase: float) -> object:
    renderer = renderer_type()
    t = np.linspace(0.0, 1.0, 16)
    renderer.frame().draw_line(Series(t, np.sin(2 * np.pi * (t + phase)), label=f'phase {phase}'))
    return renderer


def test_raster_figures_become_one_gif_with_one_frame_each_at_the_stated_time(tmp_path: Path) -> None:
    figures = [_drawn(viz_mpl.MplRenderer, phase) for phase in (0.0, 0.25)]
    written = animate(figures, tmp_path / 'field.gif', frame_seconds=0.2)
    assert written == tmp_path / 'field.gif'
    with image.open(written) as gif:
        assert gif.n_frames == 2
        assert gif.info['duration'] == 200


def test_a_renderer_that_draws_nothing_writes_nothing(tmp_path: Path) -> None:
    written = animate([NullRenderer(), NullRenderer()], tmp_path / 'field.gif', frame_seconds=0.2)
    assert written is None
    assert not (tmp_path / 'field.gif').exists()


def test_a_page_renderer_an_empty_sequence_and_a_frameless_time_are_refused_by_name(tmp_path: Path) -> None:
    bokeh = pytest.importorskip('lab_commons.viz.bokeh')
    with pytest.raises(ValueError, match=r'writes \.html, not a raster frame'):
        animate([_drawn(bokeh.BokehRenderer, 0.0)], tmp_path / 'field.gif', frame_seconds=0.2)
    with pytest.raises(ValueError, match='no figures'):
        animate([], tmp_path / 'field.gif', frame_seconds=0.2)
    with pytest.raises(ValueError, match='frame_seconds'):
        animate([_drawn(viz_mpl.MplRenderer, 0.0)], tmp_path / 'field.gif', frame_seconds=0.0)
