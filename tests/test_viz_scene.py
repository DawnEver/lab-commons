"""The recording adapter: the SAME description an mpl or bokeh canvas takes comes out as one JSON-able scene.

A scene is the figure as data for a client that draws for itself. What is measured here is the adapter's own
datum: it satisfies the protocols, it records every verb in call order under the protocol's parameter names, it
places and refuses by the shared rule, and the document survives ``json.dumps`` with no NaN spelling.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from _viz_figure import draw_everything, draw_panels, draw_space, draw_twin

from lab_commons.viz import Figure, Frame, Frame3D, NullRenderer, Series
from lab_commons.viz.scene import SCHEMA, SceneRenderer, scene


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
    assert recorded['verbs'][0]['arguments'] == {'text': 'a title'}
    assert recorded['verbs'][2]['arguments'] == {'on': True}


def test_a_primitive_is_its_fields_and_an_array_keeps_its_shape() -> None:
    renderer = SceneRenderer()
    renderer.frame().draw_line(Series(x=np.array([0.0, 1.0, 2.0]), y=np.array([4.0, 5.0, 6.0]), label='trace'))
    series = scene(renderer)['frames'][0]['verbs'][0]['arguments']['series']
    assert series['type'] == 'Series'
    assert series['label'] == 'trace'
    assert series['x'] == {'dtype': 'float64', 'shape': [3], 'data': [0.0, 1.0, 2.0]}


def test_a_verb_called_positionally_and_by_keyword_records_identically() -> None:
    first, second = SceneRenderer(), SceneRenderer()
    first.frame().set_title('same')
    second.frame().set_title(text='same')
    assert scene(first) == scene(second)


def test_a_non_finite_number_is_null_so_the_document_is_strict_json() -> None:
    renderer = SceneRenderer()
    renderer.frame().draw_line(Series(x=np.array([0.0, 1.0]), y=np.array([np.nan, np.inf])))
    document = scene(renderer)
    assert document['frames'][0]['verbs'][0]['arguments']['series']['y']['data'] == [None, None]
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
