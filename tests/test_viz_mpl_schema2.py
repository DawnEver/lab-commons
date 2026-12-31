"""The mpl adapter draws scene schema 2: mesh fields (tripcolor), images, 3D surface fields with a bar, animations.

An animation is a GIF (or an MP4 where ffmpeg is present) written from the frame axis: one image per axis value,
each per-frame artist stepped to it. A static file of the same canvas shows frame 0.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

pytest.importorskip('matplotlib')

from matplotlib import animation
from matplotlib.collections import TriMesh
from PIL import Image as PILImage

from lab_commons.viz import (
    Colorbar,
    FrameAxis,
    GridContours,
    Image,
    Mesh,
    MeshField,
    MeshLevel,
    PerFrame,
    Scale,
    Series,
)
from lab_commons.viz.mpl import MplRenderer

_X, _Y = np.array([0.0, 1.0, 0.0, 1.0]), np.array([0.0, 0.0, 1.0, 1.0])
_TRIANGLES = np.array([[0, 1, 2], [1, 3, 2]])
_PNG = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00'
    b'\x00\x00\rIDATx\x9cc\xf8\xcf\xc0\xf0\x1f\x00\x05\x00\x01\xff\x89\x99=\x1d\x00\x00\x00\x00IEND\xaeB`\x82'
)
_AXIS = FrameAxis(name='t', quantity='time', values=[0.0, 0.5, 1.0])


def _field(values: object, at: str = 'node') -> MeshField:
    return MeshField(x=_X, y=_Y, triangles=_TRIANGLES, values=values, at=at, scale=Scale(cmap='viridis', label='B'))


def test_a_mesh_field_is_a_tripcolor_with_its_bar() -> None:
    renderer = MplRenderer()
    try:
        frame = renderer.frame()
        frame.draw_mesh_field(_field(np.arange(4.0)))
        frame.draw_mesh_field(_field(np.array([1.0, 2.0]), at='face'))
        node, face = frame.axes.collections
        assert isinstance(node, TriMesh), 'a per-node value is Gouraud-shaded'
        assert face.get_array().tolist() == [1.0, 2.0]
        assert len(renderer.figure.axes) == 3, 'the frame and one bar per field'
    finally:
        renderer.close()


def test_an_image_is_drawn_at_its_extent() -> None:
    renderer = MplRenderer()
    try:
        frame = renderer.frame()
        frame.draw_image(Image(data=_PNG, extent=(0.0, 2.0, 0.0, 1.0)))
        assert frame.axes.images[0].get_extent() == [0.0, 2.0, 0.0, 1.0]
    finally:
        renderer.close()


def test_a_surface_field_colors_its_faces_and_takes_a_bar() -> None:
    renderer = MplRenderer()
    try:
        space = renderer.frame_3d()
        scale = Scale(cmap='plasma', label='T', vmin=0.0, vmax=1.0)
        space.draw_meshes([Mesh(vertices=np.eye(3), faces=[[0, 1, 2]], values=[0.0, 0.5, 1.0], scale=scale)])
        space.draw_colorbar(Colorbar(scale=scale))
        assert space.picture.surfaces[0].values.tolist() == [0.0, 0.5, 1.0]
        assert len(renderer.figure.axes) == 2
    finally:
        renderer.close()


def test_a_gif_steps_every_per_frame_artist_through_the_axis(tmp_path: Path) -> None:
    renderer = MplRenderer(fps=5)
    renderer.set_frame_axis(_AXIS)
    frame = renderer.frame()
    frame.draw_mesh_field(_field(PerFrame([np.arange(4.0) * k for k in range(3)])))
    frame.draw_line(Series(x=_X, y=PerFrame([_Y, _Y * 2, _Y * 3])))
    space = renderer.frame_3d()
    space.draw_meshes([Mesh(vertices=np.eye(3), faces=[[0, 1, 2]], values=PerFrame([[0.0], [0.5], [1.0]]), at='face')])
    written = renderer.save(tmp_path / 'field.gif')
    assert written == tmp_path / 'field.gif'
    with PILImage.open(written) as movie:
        assert movie.n_frames == len(_AXIS)
    assert frame.axes.lines[0].get_ydata().tolist() == (_Y * 3).tolist(), 'the last frame was shown last'
    assert space.picture.surfaces[0].values.tolist() == [1.0]


def test_a_static_file_of_an_animated_canvas_shows_frame_zero(tmp_path: Path) -> None:
    renderer = MplRenderer()
    renderer.set_frame_axis(_AXIS)
    frame = renderer.frame()
    frame.draw_line(Series(x=_X, y=PerFrame([_Y, _Y * 2, _Y * 3])))
    assert frame.axes.lines[0].get_ydata().tolist() == _Y.tolist()
    assert renderer.save(tmp_path / 'still.png') is not None


def test_an_animation_without_an_axis_or_of_another_count_is_refused(tmp_path: Path) -> None:
    renderer = MplRenderer()
    try:
        renderer.frame().draw_line(Series(x=_X, y=PerFrame([_Y, _Y])))
        with pytest.raises(ValueError, match='none is declared: set_frame_axis'):
            renderer.save(tmp_path / 'a.gif')
        renderer.set_frame_axis(_AXIS)
        with pytest.raises(ValueError, match=r'has 3 values and PerFrame values hold \[2\]'):
            renderer.save(tmp_path / 'a.gif')
    finally:
        renderer.close()


def test_an_mp4_needs_ffmpeg_and_names_the_gif_door(tmp_path: Path) -> None:
    renderer = MplRenderer()
    renderer.set_frame_axis(FrameAxis(name='t', quantity='time', values=[0.0, 1.0]))
    renderer.frame().draw_line(Series(x=_X, y=PerFrame([_Y, _Y * 2])))
    if animation.writers.is_available('ffmpeg'):
        assert renderer.save(tmp_path / 'a.mp4') == tmp_path / 'a.mp4'
        return
    with pytest.raises(RuntimeError, match=r'write a \.gif instead'):
        renderer.save(tmp_path / 'a.mp4')
    renderer.close()


def test_grid_contours_are_lines_over_the_grid_extent() -> None:
    renderer = MplRenderer()
    try:
        frame = renderer.frame()
        values = np.add.outer(np.arange(5.0), np.arange(4.0))
        frame.draw_grid_contours(GridContours(values=values, extent=(0.0, 3.0, 10.0, 14.0), levels=[2.0, 4.0]))
        (artist,) = frame.axes.collections
        assert list(artist.levels) == [2.0, 4.0]
        vertices = np.concatenate([path.vertices for path in artist.get_paths() if len(path.vertices)])
        assert vertices[:, 0].min() >= 0.0
        assert vertices[:, 0].max() <= 3.0
        assert vertices[:, 1].min() >= 10.0
        assert vertices[:, 1].max() <= 14.0
    finally:
        renderer.close()


def test_mesh_levels_are_ignored_and_full_resolution_is_drawn() -> None:
    level = MeshLevel(points=np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0]]), triangles=[[0, 1, 2]], values=[7.0])
    field = MeshField(x=_X, y=_Y, triangles=_TRIANGLES, values=[1.0, 2.0], at='face', levels=(level,))
    renderer = MplRenderer()
    try:
        frame = renderer.frame()
        frame.draw_mesh_field(field)
        assert frame.axes.collections[0].get_array().tolist() == [1.0, 2.0]
    finally:
        renderer.close()
