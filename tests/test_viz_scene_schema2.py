"""Scene schema 2 (PROPOSED): typed content-addressed arrays, levels, a frame axis, mesh fields, surface fields, images.

Measured through the recording adapter: each array is recorded once under its hash in its display dtype and decodes
back to its values (quantized ones to within a step); a PerFrame is checked against the declared frame axis; the new
verbs record their primitives. Through the null renderer: it accepts every new verb.
The mpl drawing of the same verbs is
``test_viz_mpl_schema2``.
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from lab_commons import viz
from lab_commons.viz import (
    DISPLAY_DTYPES,
    Colorbar,
    DisplayArray,
    Figure,
    Frame,
    Frame3D,
    FrameAxis,
    GridContours,
    Image,
    Mesh,
    MeshField,
    MeshLevel,
    NullRenderer,
    PerFrame,
    Scale,
    Series,
)
from lab_commons.viz.scene import SCHEMA, SceneRenderer, decoded, scene

_X, _Y = np.array([0.0, 1.0, 0.0, 1.0]), np.array([0.0, 0.0, 1.0, 1.0])
_TRIANGLES = np.array([[0, 1, 2], [1, 3, 2]])
_PNG = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00'
    b'\x00\x00\rIDATx\x9cc\xf8\xcf\xc0\xf0\x1f\x00\x05\x00\x01\xff\x89\x99=\x1d\x00\x00\x00\x00IEND\xaeB`\x82'
)


def _field(values: object, at: str = 'node') -> MeshField:
    return MeshField(x=_X, y=_Y, triangles=_TRIANGLES, values=values, at=at, scale=Scale(cmap='viridis', label='B'))


def test_the_schema_is_two_and_the_document_is_strict_json() -> None:
    renderer = SceneRenderer()
    renderer.frame().draw_mesh_field(_field(np.arange(4.0)))
    document = scene(renderer)
    assert document['schema'] == SCHEMA == 2
    assert document['frame_axis'] is None
    assert json.loads(json.dumps(document, allow_nan=False)) == document


def test_arrays_are_typed_for_display_and_decode_back() -> None:
    renderer = SceneRenderer()
    renderer.frame().draw_mesh_field(_field(np.array([0.1, 0.2, 0.3, 0.4])))
    document = scene(renderer)
    field = document['frames'][0]['verbs'][0]['arguments']['field']
    assert document['arrays'][field['values']['array']]['dtype'] == 'float32'
    assert document['arrays'][field['triangles']['array']]['dtype'] == 'uint32'
    np.testing.assert_allclose(decoded(document, field['values']), [0.1, 0.2, 0.3, 0.4], rtol=1e-7)
    assert decoded(document, field['triangles']).tolist() == _TRIANGLES.tolist()


def test_floats_may_go_exact_and_a_negative_integer_is_signed() -> None:
    renderer = SceneRenderer(floats='float64')
    renderer.frame().draw_line(Series(x=np.array([0.1, 0.2]), y=np.array([-3, 4])))
    document = scene(renderer)
    series = document['frames'][0]['verbs'][0]['arguments']['series']
    assert decoded(document, series['x']).tolist() == [0.1, 0.2]
    assert document['arrays'][series['y']['array']]['dtype'] == 'int32'
    with pytest.raises(ValueError, match='float32, float64, uint16'):
        SceneRenderer(floats='uint32')


def test_a_quantized_array_keeps_its_range_and_marks_a_non_finite_value() -> None:
    values = np.array([1.0, 1.5, np.nan, 3.0])
    renderer = SceneRenderer()
    renderer.frame().draw_mesh_field(_field(DisplayArray(values, dtype='uint16')))
    document = scene(renderer)
    reference = document['frames'][0]['verbs'][0]['arguments']['field']['values']
    record = document['arrays'][reference['array']]
    assert (record['dtype'], record['offset']) == ('uint16', 1.0)
    back = decoded(document, reference)
    assert np.isnan(back[2])
    np.testing.assert_allclose(back[[0, 1, 3]], values[[0, 1, 3]], atol=record['scale'])


def test_an_array_is_recorded_once_and_names_its_coarser_levels() -> None:
    coarse = np.array([0.0, 2.0])
    renderer = SceneRenderer()
    frame = renderer.frame()
    frame.draw_line(Series(x=_X, y=DisplayArray(_Y, levels=[coarse])))
    frame.draw_markers(Series(x=_X, y=_Y))
    document = scene(renderer)
    first, second = (verb['arguments']['series'] for verb in document['frames'][0]['verbs'])
    assert first['x'] == second['x'], 'the same array is one record'
    (level,) = document['arrays'][first['y']['array']]['levels']
    assert decoded(document, {'array': level}).tolist() == coarse.tolist()


def test_a_per_frame_value_runs_over_the_declared_axis() -> None:
    renderer = SceneRenderer()
    renderer.set_frame_axis(FrameAxis(name='t', quantity='time', values=np.array([0.0, 0.5, 1.0])))
    renderer.frame().draw_mesh_field(_field(PerFrame([np.arange(4.0) * k for k in range(3)])))
    document = scene(renderer)
    axis = document['frame_axis']
    assert (axis['type'], axis['name'], axis['quantity']) == ('FrameAxis', 't', 'time')
    assert decoded(document, axis['values']).tolist() == [0.0, 0.5, 1.0]
    values = document['frames'][0]['verbs'][0]['arguments']['field']['values']
    assert values['type'] == 'PerFrame'
    assert decoded(document, values['arrays'][2]).tolist() == [0.0, 2.0, 4.0, 6.0]


def test_a_per_frame_value_without_an_axis_or_of_another_count_is_refused() -> None:
    renderer = SceneRenderer()
    renderer.frame().draw_line(Series(x=_X, y=PerFrame([_Y, _Y])))
    with pytest.raises(ValueError, match=r'none is declared: set_frame_axis'):
        scene(renderer)
    renderer.set_frame_axis(FrameAxis(name='t', quantity='time', values=[0.0, 1.0, 2.0]))
    with pytest.raises(ValueError, match=r'holds 2 arrays and the frame axis .t. has 3 values'):
        scene(renderer)


def test_the_primitives_refuse_what_they_cannot_mean() -> None:
    with pytest.raises(ValueError, match='node or face'):
        _field(np.arange(4.0), at='edge')
    with pytest.raises(ValueError, match="at 'face' has 2 values per frame; frame 0 has 4"):
        _field(np.arange(4.0), at='face')
    with pytest.raises(TypeError, match='geometry is one for every frame'):
        MeshField(x=PerFrame([_X]), y=_Y, triangles=_TRIANGLES, values=np.arange(4.0))
    with pytest.raises(ValueError, match='1-D and non-empty'):
        FrameAxis(name='t', quantity='time', values=[])
    with pytest.raises(ValueError, match='no display dtype'):
        DisplayArray(_X, dtype='float16')
    with pytest.raises(ValueError, match='png or jpeg'):
        Image(data=_PNG, format='gif')
    with pytest.raises(ValueError, match='values or color'):
        Mesh(vertices=np.zeros((3, 3)), faces=[[0, 1, 2]], color='red', values=[1.0])


def test_a_per_frame_value_handed_to_a_static_verb_names_the_verbs_that_animate() -> None:
    with pytest.raises(TypeError, match='animates only in draw_line'):
        np.asarray(PerFrame([_X]))


def test_an_image_and_a_surface_field_record_with_their_bar() -> None:
    renderer = SceneRenderer()
    renderer.frame().draw_image(Image(data=_PNG, extent=(0.0, 1.0, 0.0, 1.0), full='scene:abc'))
    space = renderer.frame_3d()
    bar = Colorbar(scale=Scale(cmap='plasma', label='T', vmin=0.0, vmax=1.0))
    mesh = Mesh(vertices=np.eye(3), faces=[[0, 1, 2]], values=[0.0, 0.5, 1.0], scale=bar.scale)
    space.draw_meshes([mesh])
    space.draw_colorbar(bar)
    document = scene(renderer)
    image = document['frames'][0]['verbs'][0]['arguments']['image']
    assert (image['format'], image['full'], image['extent']) == ('png', 'scene:abc', [0.0, 1.0, 0.0, 1.0])
    assert decoded(document, image['data']).tobytes() == _PNG
    assert [verb['verb'] for verb in document['frames'][1]['verbs']] == ['draw_meshes', 'draw_colorbar']
    assert mesh.face_values().tolist() == [0.5]


def test_the_null_renderer_accepts_every_new_verb() -> None:
    renderer = NullRenderer()
    assert isinstance(renderer, Figure)
    renderer.set_frame_axis(FrameAxis(name='t', quantity='time', values=[0.0]))
    frame, space = renderer.frame(), renderer.frame_3d()
    assert isinstance(frame, Frame)
    assert isinstance(space, Frame3D)
    frame.draw_mesh_field(_field(np.arange(4.0)))
    frame.draw_image(Image(data=_PNG))
    space.draw_colorbar(Colorbar(scale=Scale(vmin=0.0, vmax=1.0)))
    assert renderer.frame_axis is not None


def test_grid_contours_record_their_grid_extent_and_levels() -> None:
    renderer = SceneRenderer()
    values = np.arange(6.0).reshape(2, 3)
    renderer.frame().draw_grid_contours(GridContours(values=values, extent=(0.0, 3.0, 0.0, 2.0), levels=[1.0, 2.5]))
    document = scene(renderer)
    verb = document['frames'][0]['verbs'][0]
    assert verb['verb'] == 'draw_grid_contours'
    contours = verb['arguments']['contours']
    assert contours['type'] == 'GridContours'
    assert contours['extent'] == [0.0, 3.0, 0.0, 2.0]
    assert contours['levels'] == [1.0, 2.5]
    assert decoded(document, contours['values']).tolist() == values.tolist()


def test_grid_contours_read_values_and_extent_exactly_as_grid() -> None:
    contours = GridContours(values=[[1.0, float('nan')], [3.0, 4.0]])
    assert contours.span() == (-0.5, 1.5, -0.5, 1.5)
    assert contours.cells().mask.tolist() == [[False, True], [False, False]]
    assert contours.levels == 10
    with pytest.raises(ValueError, match='2-D array'):
        GridContours(values=[1.0, 2.0]).cells()
    NullRenderer().frame().draw_grid_contours(contours)


_LEVEL_POINTS_2D = np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0]])
_LEVEL_TRIANGLE = np.array([[0, 1, 2]])


def test_a_mesh_field_records_its_levels_through_the_array_table() -> None:
    level = MeshLevel(points=_LEVEL_POINTS_2D, triangles=_LEVEL_TRIANGLE, values=np.array([1.0, 2.0, 3.0]))
    renderer = SceneRenderer()
    renderer.frame().draw_mesh_field(
        MeshField(x=_X, y=_Y, triangles=_TRIANGLES, values=np.arange(4.0), levels=(level,))
    )
    document = scene(renderer)
    (recorded,) = document['frames'][0]['verbs'][0]['arguments']['field']['levels']
    assert set(recorded) == {'type', 'points', 'triangles', 'values'}
    assert recorded['type'] == 'MeshLevel'
    np.testing.assert_allclose(decoded(document, recorded['points']), _LEVEL_POINTS_2D)
    assert decoded(document, recorded['triangles']).tolist() == _LEVEL_TRIANGLE.tolist()
    np.testing.assert_allclose(decoded(document, recorded['values']), [1.0, 2.0, 3.0])
    assert json.loads(json.dumps(document, allow_nan=False)) == document


def test_a_mesh_records_levels_finer_first_and_null_values_when_it_has_none() -> None:
    vertices = np.array([[0.0, 0, 0], [1, 0, 0], [0, 1, 0], [1, 1, 0]])
    finer = MeshLevel(points=vertices, triangles=_TRIANGLES)
    coarser = MeshLevel(points=vertices[:3], triangles=_LEVEL_TRIANGLE)
    renderer = SceneRenderer()
    renderer.frame_3d().draw_meshes([Mesh(vertices=vertices, faces=_TRIANGLES, color='C0', levels=(finer, coarser))])
    document = scene(renderer)
    levels = document['frames'][0]['verbs'][0]['arguments']['meshes'][0]['levels']
    assert [level['values'] for level in levels] == [None, None]
    assert [decoded(document, level['triangles']).shape[0] for level in levels] == [2, 1]


def test_a_shape_at_many_places_is_sent_once_and_each_place_is_a_body_of_its_own() -> None:
    vertices, faces = np.random.default_rng(5).uniform(size=(4, 3)), np.asarray(_TRIANGLES)
    level = MeshLevel(points=vertices[:3], triangles=np.array([[0, 1, 2]]))
    turned = np.array([[0.0, -1.0, 0.0, 5.0], [1.0, 0.0, 0.0, 6.0], [0.0, 0.0, 1.0, 7.0]])
    bodies = [
        Mesh(vertices, faces, color='#ff0000', label='first', groups={'row': '1'}, levels=(level,), placement=turned),
        # equal numbers in another array are the same entry
        Mesh(vertices.copy(), faces.copy(), color='#0000ff', label='second', levels=(level,), placement=np.eye(4)[:3]),
        Mesh(vertices, faces, color='#00ff00', label='third'),
    ]
    renderer = SceneRenderer(floats='uint16')
    frame = renderer.frame_3d()
    frame.draw_meshes(bodies)
    for body in bodies:
        frame.pickable(body, f'key of {body.label}')
    document = json.loads(json.dumps(scene(renderer), allow_nan=False))
    (recorded,) = document['frames']
    meshes = recorded['verbs'][0]['arguments']['meshes']
    assert len(document['arrays']) == 4, 'the vertices, the faces and the two of the level'
    assert all((mesh['vertices'], mesh['faces']) == (meshes[0]['vertices'], meshes[0]['faces']) for mesh in meshes)
    assert [mesh['placement'] for mesh in meshes] == [turned.tolist(), np.eye(4)[:3].tolist(), None], 'never quantized'
    assert [(mesh['label'], mesh['color'], mesh['groups']) for mesh in meshes] == [
        ('first', '#ff0000', {'row': '1'}),
        ('second', '#0000ff', None),
        ('third', '#00ff00', None),
    ]
    assert [(each['item']['element'], each['key']) for each in recorded['affordances']] == [
        (0, 'key of first'),
        (1, 'key of second'),
        (2, 'key of third'),
    ]


def test_an_array_written_into_between_two_verbs_is_sent_as_it_was_at_each() -> None:
    renderer = SceneRenderer()
    frame, vertices = renderer.frame_3d(), np.eye(3)
    frame.draw_meshes([Mesh(vertices, [[0, 1, 2]], color='C0')])
    vertices[0, 0] = 9.0
    frame.draw_meshes([Mesh(vertices, [[0, 1, 2]], color='C0')])
    document = scene(renderer)
    first, second = (verb['arguments']['meshes'][0]['vertices'] for verb in document['frames'][0]['verbs'])
    assert (decoded(document, first)[0, 0], decoded(document, second)[0, 0]) == (1.0, 9.0)


@pytest.mark.parametrize(
    ('placement', 'match'),
    [
        (np.eye(4), 'first three rows'),
        (np.full((3, 4), np.nan), 'not finite'),
        (0.001 * np.eye(4)[:3], 'at the size they have'),
        (np.diag([1.0, 1.0, -1.0, 1.0])[:3], 'the other way round'),
    ],
    ids=['homogeneous', 'not finite', 'scaled', 'mirrored'],
)
def test_a_placement_that_does_not_just_turn_and_shift_is_refused_naming_the_way_on(
    placement: np.ndarray, match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        Mesh(np.eye(3), [[0, 1, 2]], color='C0', placement=placement)


def test_a_level_follows_the_parents_face_kind() -> None:
    face = MeshLevel(points=_LEVEL_POINTS_2D, triangles=_LEVEL_TRIANGLE, values=np.array([5.0]))
    MeshField(x=_X, y=_Y, triangles=_TRIANGLES, values=np.arange(2.0), at='face', levels=(face,))
    with pytest.raises(ValueError, match=r"mesh level 0 at 'node' has 3 values per frame; frame 0 has 1"):
        MeshField(x=_X, y=_Y, triangles=_TRIANGLES, values=np.arange(4.0), levels=(face,))


@pytest.mark.parametrize(
    ('level', 'error', 'match'),
    [
        (MeshLevel(points=_LEVEL_POINTS_2D, triangles=np.array([[0, 1, 3]])), ValueError, r'index points \[0, 3\)'),
        (MeshLevel(points=_LEVEL_POINTS_2D, triangles=np.array([[0, -1, 2]])), ValueError, r'index points'),
        (MeshLevel(points=_LEVEL_POINTS_2D, triangles=np.array([0, 1, 2])), ValueError, r'\(m, 3\) triangles'),
        (MeshLevel(points=np.zeros((3, 3)), triangles=_LEVEL_TRIANGLE), ValueError, r'\(n, 2\) points'),
        (MeshLevel(points=_LEVEL_POINTS_2D, triangles=_LEVEL_TRIANGLE), ValueError, 'parent carries values'),
        ('coarse', TypeError, 'level 0 is str'),
    ],
)
def test_a_mesh_field_refuses_a_level_unlike_it(level: object, error: type[Exception], match: str) -> None:
    with pytest.raises(error, match=match):
        MeshField(x=_X, y=_Y, triangles=_TRIANGLES, values=np.arange(4.0), levels=(level,))  # pyright: ignore[reportArgumentType]


def test_a_plain_mesh_refuses_a_level_with_values() -> None:
    vertices = np.zeros((3, 3))
    level = MeshLevel(points=vertices, triangles=_LEVEL_TRIANGLE, values=np.zeros(3))
    with pytest.raises(ValueError, match='parent carries none'):
        Mesh(vertices=vertices, faces=_LEVEL_TRIANGLE, color='C0', levels=(level,))


def test_the_display_dtypes_are_public_and_are_what_the_recorder_accepts() -> None:
    assert 'DISPLAY_DTYPES' in viz.__all__
    for dtype in DISPLAY_DTYPES:
        assert DisplayArray(_X, dtype=dtype).dtype == dtype
    for dtype in ('float16', 'uint8', 'int32', 'int64'):
        with pytest.raises(ValueError, match='no display dtype'):
            DisplayArray(_X, dtype=dtype)
