"""Drawing layers -- the ONE vocabulary a layer of a drawing is named by, read from ``data/layers.toml``.

A layer verb (:meth:`~lab_commons.viz.Frame.draw_circles`, ``draw_segments``, ``draw_labels``) takes ``layer``,
one of :func:`layer_ids` or ``None``; the scene records it and a client names the layer by it, in its reader's
language through :func:`layer_name`. Every adapter refuses a word outside the vocabulary through :func:`checked`, so
a description is refused identically whichever adapter draws it.
"""

from __future__ import annotations

import tomllib
from functools import cache
from importlib.resources import files
from typing import Any

__all__ = ['checked', 'languages', 'layer_ids', 'layer_name']

_META = frozenset({'meaning'})


@cache
def _rows() -> dict[str, Any]:
    """The parsed ``data/layers.toml``, read once per process."""
    return tomllib.loads(files('lab_commons.viz').joinpath('data', 'layers.toml').read_text(encoding='utf-8'))


def layer_ids() -> tuple[str, ...]:
    """Every layer word ``layers.toml`` carries, in file order."""
    return tuple(_rows())


def languages() -> tuple[str, ...]:
    """Every language each layer is named in, in file order of the first row."""
    return tuple(key for key in next(iter(_rows().values())) if key not in _META)


def checked(layer: str | None) -> str | None:
    """*layer* when it is ``None`` or a word of the vocabulary; refuse any other, naming the words."""
    if layer is not None and layer not in _rows():
        msg = f'no drawing layer named {layer!r}; lab_commons/viz/data/layers.toml carries: {", ".join(layer_ids())}'
        raise ValueError(msg)
    return layer


def layer_name(layer: str, language: str) -> str:
    """The name of *layer* in *language*; refuse a word or language the vocabulary does not state."""
    checked(layer)
    row = _rows()[layer]
    if language not in languages():
        msg = f'drawing layers are named in {", ".join(languages())}, not {language!r}'
        raise ValueError(msg)
    return row[language]
