"""A drawing layer is named by an id from ONE owned vocabulary, ``lab_commons/viz/data/layers.toml``.

Measured here: the vocabulary carries its words with a name in every language it states; a layer verb records its id
in the scene (``null`` when none); every adapter refuses a word the vocabulary does not carry, naming the words it
does; and a drawing adapter draws a named layer exactly as an unnamed one.
"""

from __future__ import annotations

import json

import pytest

from lab_commons.viz import Circle, Figure, Label, NullRenderer, Segment, layers
from lab_commons.viz.mpl import MplRenderer
from lab_commons.viz.scene import SceneRenderer, scene

_WORDS = ('dimension_lines', 'leader_lines', 'labels', 'round_sections')


def test_the_vocabulary_carries_its_words_with_a_name_in_every_language() -> None:
    assert layers.layer_ids() == _WORDS
    assert layers.languages() == ('en', 'zh')
    for word in _WORDS:
        for language in layers.languages():
            assert layers.layer_name(word, language).strip()
    assert layers.layer_name('dimension_lines', 'zh') == '\u5c3a\u5bf8\u7ebf'


def test_a_layer_verb_records_its_id_and_null_when_none() -> None:
    renderer = SceneRenderer()
    frame = renderer.frame()
    frame.draw_circles([Circle(x=0.0, y=0.0, radius=1.0)], layer='round_sections')
    frame.draw_segments([Segment(x0=0.0, y0=0.0, x1=1.0, y1=1.0)], layer='dimension_lines')
    frame.draw_labels([Label(x=0.0, y=0.0, text='a')], layer='labels')
    frame.draw_segments([Segment(x0=0.0, y0=0.0, x1=1.0, y1=1.0)])
    document = json.loads(json.dumps(scene(renderer), allow_nan=False))
    recorded = [verb['arguments']['layer'] for verb in document['frames'][0]['verbs']]
    assert recorded == ['round_sections', 'dimension_lines', 'labels', None]


@pytest.mark.parametrize('renderer', [SceneRenderer(), NullRenderer(), MplRenderer()], ids=['scene', 'null', 'mpl'])
def test_a_word_outside_the_vocabulary_is_refused_naming_the_words(renderer: Figure) -> None:
    with pytest.raises(ValueError, match='dimension_lines, leader_lines, labels, round_sections'):
        renderer.frame().draw_segments([Segment(x0=0.0, y0=0.0, x1=1.0, y1=1.0)], layer='strokes')


def test_a_drawing_adapter_draws_a_named_layer_as_an_unnamed_one() -> None:
    renderer = MplRenderer()
    frame = renderer.frame()
    frame.draw_segments([Segment(x0=0.0, y0=0.0, x1=1.0, y1=1.0)], layer='leader_lines')
    frame.draw_segments([Segment(x0=0.0, y0=0.0, x1=1.0, y1=1.0)])
    first, second = frame.axes.lines  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
    assert list(first.get_xydata().ravel()) == list(second.get_xydata().ravel())  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
    renderer.close()


def test_a_name_in_an_unstated_language_is_refused_naming_the_languages() -> None:
    with pytest.raises(ValueError, match='en, zh'):
        layers.layer_name('labels', 'fr')


def test_an_arrow_only_frame_views_its_arrows() -> None:
    # an arrow is an annotation, which does not grow the data limits by itself: a phasor diagram drawn with arrows
    # alone kept the default 0-1 view while its arrows ran to +-115, and a tight save then spanned 99 000 px
    renderer = MplRenderer()
    frame = renderer.frame()
    frame.draw_segments([Segment(0.0, 0.0, -115.0, 0.0, arrow=True), Segment(0.0, 0.0, 57.5, 99.6, arrow=True)])
    left, right = frame.axes.get_xlim()
    bottom, top = frame.axes.get_ylim()
    assert left <= -115.0
    assert right >= 57.5
    assert bottom <= 0.0
    assert top >= 99.6
    renderer.close()
