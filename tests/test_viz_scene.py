"""The recording adapter: the SAME description an mpl canvas takes comes out as one JSON-able scene.

A scene is the figure as data for a client that draws for itself. What is measured here is the adapter's own
datum: it satisfies the protocols, it records every verb in call order under the protocol's parameter names, it
places and refuses by the shared rule, and the document survives ``json.dumps`` with no NaN spelling.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import MappingProxyType

import numpy as np
import pytest
from _viz_figure import draw_everything, draw_panels, draw_space, draw_twin

from lab_commons.viz import (
    Bars,
    Circle,
    Figure,
    Frame,
    Frame3D,
    Label,
    Mesh,
    NullRenderer,
    Patch,
    Scale,
    Segment,
    Series,
    TitleLine,
)
from lab_commons.viz.scene import SCHEMA, SceneRenderer, decoded, scene


def test_the_recording_canvas_satisfies_the_one_contract() -> None:
    renderer = SceneRenderer()
    assert isinstance(renderer, Figure)
    assert isinstance(renderer.frame(), Frame)
    assert isinstance(renderer.frame_3d(), Frame3D)


def test_every_verb_of_a_description_is_recorded_in_call_order() -> None:
    renderer = SceneRenderer()
    frame = renderer.frame()
    frame.set_title('a title')
    frame.draw_line(Series(x=np.array([0.0, 1.0]), y=np.array([2.0, 3.0]), label='trace'))
    frame.legend()
    (recorded,) = scene(renderer)['frames']
    assert [verb['verb'] for verb in recorded['verbs']] == ['set_title', 'draw_line', 'legend']
    assert recorded['verbs'][0]['arguments'] == {'text': 'a title', 'label_id': None, 'lines': []}
    assert recorded['verbs'][2]['arguments'] == {'on': True}


def test_a_primitive_is_its_fields_and_an_array_keeps_its_shape() -> None:
    renderer = SceneRenderer()
    renderer.frame().draw_line(Series(x=np.array([0.0, 1.0, 2.0]), y=np.array([4.0, 5.0, 6.0]), label='trace'))
    document = scene(renderer)
    series = document['frames'][0]['verbs'][0]['arguments']['series']
    assert series['type'] == 'Series'
    assert series['label'] == 'trace'
    record = document['arrays'][series['x']['array']]
    assert (record['dtype'], record['shape']) == ('float32', [3])
    assert decoded(document, series['x']).tolist() == [0.0, 1.0, 2.0]


def test_a_verb_called_positionally_and_by_keyword_records_identically() -> None:
    first, second = SceneRenderer(), SceneRenderer()
    first.frame().set_title('same')
    second.frame().set_title(text='same')
    assert scene(first) == scene(second)


def test_a_non_finite_number_stays_in_the_binary_and_the_document_is_strict_json() -> None:
    renderer = SceneRenderer()
    renderer.frame().draw_line(Series(x=[0.0, math.nan], y=np.array([np.nan, np.inf])))
    document = scene(renderer)
    series = document['frames'][0]['verbs'][0]['arguments']['series']
    assert series['x'] == [0.0, None], 'a Python list stays inline, its non-finite number null'
    assert np.isnan(decoded(document, series['y'])[0])
    assert np.isinf(decoded(document, series['y'])[1])
    json.dumps(document, allow_nan=False)


def test_the_shared_descriptions_record_and_serialize() -> None:
    renderer = SceneRenderer()
    draw_everything(renderer.frame())
    draw_panels(renderer)
    draw_twin(renderer)
    draw_space(renderer)
    document = scene(renderer)
    assert document['schema'] == SCHEMA
    assert {frame['kind'] for frame in document['frames']} == {'plane', 'space'}
    assert all(frame['verbs'] for frame in document['frames'])
    assert json.loads(json.dumps(document, allow_nan=False)) == document


def test_a_shared_axis_is_the_index_of_the_frame_it_is_shared_with() -> None:
    renderer = SceneRenderer()
    base = renderer.frame()
    renderer.frame(sharex=base)
    frames = scene(renderer)['frames']
    assert (frames[0]['sharex'], frames[1]['sharex']) == (None, 0)


def test_placement_is_the_shared_rule_so_what_a_drawing_adapter_refuses_is_refused_here() -> None:
    with pytest.raises(ValueError, match='frame_3d') as recording:
        SceneRenderer().frame(projection='3d')
    with pytest.raises(ValueError, match='frame_3d') as null:
        NullRenderer().frame(projection='3d')
    assert str(recording.value) == str(null.value)


def test_saving_writes_the_scene_as_json(tmp_path: Path) -> None:
    renderer = SceneRenderer()
    renderer.frame().set_title('saved')
    written = renderer.save(tmp_path / 'figure.json')
    assert written == tmp_path / 'figure.json'
    assert json.loads(written.read_text(encoding='utf-8')) == scene(renderer)


def test_each_affordance_kind_is_recorded_against_where_its_item_was_drawn() -> None:
    renderer = SceneRenderer()
    frame = renderer.frame()
    frame.set_title('affordances')
    trace = Series(x=np.array([0.0, 1.0]), y=np.array([2.0, 3.0]))
    circles = [Circle(x=0.0, y=0.0, radius=1.0), Circle(x=2.0, y=0.0, radius=1.0)]
    frame.draw_line(trace)
    frame.draw_circles(circles)
    frame.pickable(trace, 'stator.slot.width')
    frame.handle(circles[1], 'rotor.angle', quantity='angle', axis='x', bounds=(0.0, 5.0), step=0.5)
    frame.port(circles[0], 'phase.a', kind='electric')
    (recorded,) = scene(renderer)['frames']
    assert recorded['affordances'] == [
        {'kind': 'pickable', 'item': {'verb': 1, 'element': None}, 'key': 'stator.slot.width'},
        {
            'kind': 'handle',
            'item': {'verb': 2, 'element': 1},
            'key': 'rotor.angle',
            'axis': 'x',
            'bounds': [0.0, 5.0],
            'quantity': 'angle',
            'step': 0.5,
        },
        {'kind': 'port', 'item': {'verb': 2, 'element': 0}, 'key': 'phase.a', 'port': 'electric'},
    ]
    json.dumps(scene(renderer), allow_nan=False)


def test_a_planar_drag_and_a_vector_drag_record_their_shapes() -> None:
    renderer = SceneRenderer()
    frame = renderer.frame()
    trace = Series(x=np.array([0.0, 1.0]), y=np.array([0.0, 1.0]))
    frame.draw_markers(trace)
    frame.handle(trace, 'free', quantity='length', axis='xy', bounds=((0.0, 1.0), (-1.0, 1.0)))
    frame.handle(trace, 'diagonal', quantity='length', axis=(0.6, 0.8), bounds=(0.0, 2.0))
    first, second = scene(renderer)['frames'][0]['affordances']
    assert (first['axis'], first['bounds'], first['step']) == ('xy', [[0.0, 1.0], [-1.0, 1.0]], None)
    assert (second['axis'], second['bounds']) == ([0.6, 0.8], [0.0, 2.0])


def test_an_open_end_records_as_null_and_a_fully_open_drag_is_valid() -> None:
    renderer = SceneRenderer()
    frame = renderer.frame()
    trace = Series(x=np.array([0.0, 1.0]), y=np.array([0.0, 1.0]))
    frame.draw_markers(trace)
    frame.handle(trace, 'minimum', quantity='length', axis='x', bounds=(0.5, None))
    frame.handle(trace, 'maximum', quantity='length', axis='y', bounds=(None, 2.0))
    frame.handle(trace, 'free', quantity='length', axis='xy', bounds=((None, None), (0.0, None)))
    first, second, third = json.loads(json.dumps(scene(renderer), allow_nan=False))['frames'][0]['affordances']
    assert first['bounds'] == [0.5, None]
    assert second['bounds'] == [None, 2.0]
    assert third['bounds'] == [[None, None], [0.0, None]]


def test_a_space_frame_records_affordances_too() -> None:
    renderer = SceneRenderer()
    frame = renderer.frame_3d()
    cloud = Series(x=np.array([0.0]), y=np.array([0.0]), z=np.array([0.0]))
    frame.draw_markers(cloud)
    frame.handle(cloud, 'lift', quantity='length', axis=(0.0, 0.0, 1.0), bounds=(0.0, 1.0))
    (affordance,) = scene(renderer)['frames'][0]['affordances']
    assert affordance['axis'] == [0.0, 0.0, 1.0]


def test_an_affordance_on_an_item_never_drawn_on_the_frame_is_refused_naming_the_fix() -> None:
    frame = SceneRenderer().frame()
    with pytest.raises(ValueError, match='not drawn on this frame; pass the very primitive'):
        frame.pickable(Series(x=np.array([0.0]), y=np.array([0.0])), 'orphan')


@pytest.mark.parametrize('renderer', [SceneRenderer, NullRenderer])
@pytest.mark.parametrize(
    ('axis', 'bounds', 'step', 'fix'),
    [
        ('x', (5.0, 0.0), None, r'inverted or empty.*low < high'),
        ('z', (0.0, 1.0), None, r"unknown handle axis 'z'; pass one of"),
        ((1.0, 1.0), (0.0, 1.0), None, 'not a unit vector; divide it by its length'),
        ('xy', (0.0, 1.0), None, r"'xy' handle takes bounds \(\(x_low"),
        ('x', (math.nan, None), None, 'finite numbers, or None for an open end'),
        ('x', (math.inf, None), None, 'finite numbers, or None for an open end'),
        ('x', (0.0, 1.0, 2.0), None, r'\(low, high\) pair, None for an open end'),
        ('xy', ((0.0, None), (2.0, 1.0)), None, r'on y are inverted or empty'),
        ('y', (0.0, 1.0), 0.0, 'positive finite increment'),
    ],
)
def test_a_handle_a_client_could_not_honor_is_refused_naming_the_fix(
    renderer: type[SceneRenderer | NullRenderer],
    axis: str | tuple[float, ...],
    bounds: object,
    step: float | None,
    fix: str,
) -> None:
    frame = renderer().frame()
    trace = Series(x=np.array([0.0]), y=np.array([0.0]))
    frame.draw_line(trace)
    with pytest.raises(ValueError, match=fix):
        frame.handle(trace, 'k', quantity='length', axis=axis, bounds=bounds, step=step)


@pytest.mark.parametrize('renderer', [SceneRenderer, NullRenderer])
def test_a_handle_without_a_named_quantity_is_refused_naming_the_fix(
    renderer: type[SceneRenderer | NullRenderer],
) -> None:
    frame = renderer().frame()
    trace = Series(x=np.array([0.0]), y=np.array([0.0]))
    frame.draw_line(trace)
    with pytest.raises(ValueError, match='affordance quantity is a non-empty string'):
        frame.handle(trace, 'k', quantity='', axis='x', bounds=(0.0, 1.0))


def test_every_labeled_primitive_carries_its_label_id_into_the_scene() -> None:

    renderer = SceneRenderer()
    frame = renderer.frame()
    frame.draw_line(Series(x=np.array([0.0, 1.0]), y=np.array([0.0, 1.0]), label='trace', label_id='terms.trace'))
    frame.draw_bars(Bars(x=np.array([0.0]), height=np.array([1.0]), label='bars', label_id='terms.bars'))
    frame.draw_patches(
        [
            Patch(
                vertices=np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0]]),
                value=1.0,
                label='region',
                label_id='terms.region',
            )
        ],
        scale=Scale(label='flux', label_id='terms.flux'),
    )
    frame.draw_circles([Circle(x=0.0, y=0.0, radius=1.0, label='circle', label_id='terms.circle')])
    frame.draw_segments([Segment(x0=0.0, y0=0.0, x1=1.0, y1=1.0, label='segment')])
    renderer.frame_3d().draw_meshes(
        [Mesh(vertices=np.eye(3), faces=np.array([[0, 1, 2]]), color='C0', label='body', label_id='terms.body')]
    )
    document = json.loads(json.dumps(scene(renderer), allow_nan=False))
    plane, space = (frame['verbs'] for frame in document['frames'])
    arguments = [verb['arguments'] for verb in plane]
    assert arguments[0]['series']['label_id'] == 'terms.trace'
    assert arguments[1]['bars']['label_id'] == 'terms.bars'
    assert arguments[2]['parts'][0]['label_id'] == 'terms.region'
    assert arguments[2]['scale']['label_id'] == 'terms.flux'
    assert arguments[3]['circles'][0]['label_id'] == 'terms.circle'
    assert arguments[4]['segments'][0] == {**arguments[4]['segments'][0], 'label': 'segment', 'label_id': None}
    assert space[0]['arguments']['meshes'][0]['label_id'] == 'terms.body'


def test_every_axis_text_carries_its_label_id_into_the_scene() -> None:
    renderer = SceneRenderer()
    frame = renderer.frame()
    frame.set_title('Torque', label_id='quantities.torque')
    frame.set_xlabel('angle (deg)', label_id='terms.rotor_angle')
    frame.set_ylabel('torque (N m)')
    space = renderer.frame_3d()
    space.set_zlabel('height (mm)', label_id='terms.height')
    document = json.loads(json.dumps(scene(renderer), allow_nan=False))
    plane, solid = (frame['verbs'] for frame in document['frames'])
    assert [(verb['verb'], verb['arguments']) for verb in plane] == [
        ('set_title', {'text': 'Torque', 'label_id': 'quantities.torque', 'lines': []}),
        ('set_xlabel', {'text': 'angle (deg)', 'label_id': 'terms.rotor_angle'}),
        ('set_ylabel', {'text': 'torque (N m)', 'label_id': None}),
    ]
    assert solid[0]['arguments'] == {'text': 'height (mm)', 'label_id': 'terms.height'}


def test_a_title_of_several_lines_carries_each_with_its_template_and_values() -> None:
    renderer = SceneRenderer()
    lines = [
        TitleLine('a machine'),
        TitleLine('points not reached: 3', label_id='terms.messages.unreached', values={'count': '3'}),
    ]
    text = 'a machine\npoints not\nreached: 3'  # broken to the width of the page
    renderer.frame().set_title(text, lines=lines)
    renderer.frame_3d().set_title('a machine')
    document = json.loads(json.dumps(scene(renderer), allow_nan=False))
    plane, solid = (frame['verbs'][0]['arguments'] for frame in document['frames'])
    assert (plane['text'], plane['label_id']) == (text, None)
    assert plane['lines'] == [
        {'type': 'TitleLine', 'text': 'a machine', 'label_id': None, 'values': None},
        {
            'type': 'TitleLine',
            'text': 'points not reached: 3',
            'label_id': 'terms.messages.unreached',
            'values': {'count': '3'},
        },
    ]
    assert solid == {'text': 'a machine', 'label_id': None, 'lines': []}


def test_a_label_that_is_a_template_carries_its_values_into_the_scene() -> None:
    renderer = SceneRenderer()
    said = Label(
        x=0.0, y=0.0, text='points: 3', label_id='terms.messages.points', values=MappingProxyType({'count': '3'})
    )
    renderer.frame().draw_labels([said, Label(x=1.0, y=1.0, text='plain')])
    (verb,) = json.loads(json.dumps(scene(renderer), allow_nan=False))['frames'][0]['verbs']
    assert [label['values'] for label in verb['arguments']['labels']] == [{'count': '3'}, None]


def test_a_space_frame_carries_its_unit_its_named_views_and_what_a_body_is_of() -> None:
    renderer = SceneRenderer()
    draw_space(renderer)
    renderer.frame_3d()
    renderer.frame()
    stated, silent, plane = json.loads(json.dumps(scene(renderer), allow_nan=False))['frames']
    assert (stated['unit'], silent['unit']) == ('mm', None)
    assert 'unit' not in plane, 'the axes of a plane frame each state their own'
    views = [verb['arguments'] for verb in stated['verbs'] if verb['verb'] == 'set_view']
    assert views == [
        {'elev': 90.0, 'azim': -90.0, 'name': 'top', 'label_id': 'terms.top'},
        {'elev': 22.0, 'azim': 35.0, 'name': None, 'label_id': None},
    ]
    (mesh,) = next(verb['arguments']['meshes'] for verb in stated['verbs'] if verb['verb'] == 'draw_meshes')
    assert mesh['groups'] == {'kind': 'cell', 'end': 'near'}


def test_a_label_carries_the_id_of_its_name_and_its_value_with_unit_into_the_scene() -> None:
    renderer = SceneRenderer()
    frame = renderer.frame()
    named = Label(x=0.0, y=0.0, text='tooth_width = 12.00 mm', label_id='terms.tooth_width', value=12.0, unit='mm')
    frame.draw_labels([named, Label(x=1.0, y=1.0, text='plain')])
    document = json.loads(json.dumps(scene(renderer), allow_nan=False))
    (verb,) = document['frames'][0]['verbs']
    first, second = verb['arguments']['labels']
    assert (first['label_id'], first['value'], first['unit']) == ('terms.tooth_width', 12.0, 'mm')
    assert (second['label_id'], second['value'], second['unit']) == (None, None, None)


def test_a_turned_label_carries_its_rotation_into_the_scene() -> None:
    renderer = SceneRenderer()
    renderer.frame().draw_labels([Label(x=0.0, y=0.0, text='along', halign='left', rotation=60.0)])
    (verb,) = json.loads(json.dumps(scene(renderer), allow_nan=False))['frames'][0]['verbs']
    assert verb['arguments']['labels'][0]['rotation'] == 60.0


def test_a_scene_carries_the_page_a_figure_states_and_null_when_it_states_none() -> None:
    canvas = SceneRenderer()
    assert scene(canvas)['page'] is None
    canvas.set_page(width=12.0, height=4.0)
    assert scene(canvas)['page'] == [12.0, 4.0]
