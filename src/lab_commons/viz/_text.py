"""The text of a figure that is more than one name: a title of several lines, each a template with its values or plain.

ITS OWN MODULE because both arities of a frame take it (:class:`~lab_commons.viz.Frame`,
:class:`~lab_commons.viz.Frame3D`), and neither owns the other's vocabulary.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class TitleLine:
    """One line of a title, for a client that renders text in its reader's language.

    Attributes:
        text: the line as a drawing adapter's title says it, before that title was broken to the page.
        label_id: the translation id of the template *text* was filled from, whose text in each language names its
            *values* as ``{name}``; ``None`` for a line of no template (a case's name), which every reader
            sees as *text*.
        values: what each name of the template stands for, as *text* writes it; ``None`` for a line of no template.

    """

    text: str
    label_id: str | None = None
    values: Mapping[str, str] | None = None
