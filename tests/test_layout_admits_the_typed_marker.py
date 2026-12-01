"""DECLARED-LAYOUT admits the PEP 561 marker at the package root, and nowhere else.

``src/lab_commons/py.typed`` ships so consumers type-check against this package. It landed without its layout row,
and every verify of this repo then stopped at the layout step before running a test (measured 2026-12-01).
"""

from __future__ import annotations

from pathlib import Path

from dev_lab.dev._layout_table import declared_layout
from dev_lab.dev.layout import judge, layout_violations

_ROOT = Path(__file__).resolve().parents[1]


def test_the_typed_marker_is_admitted_at_the_package_root() -> None:
    assert (_ROOT / 'src' / 'lab_commons' / 'py.typed').is_file(), 'the floor: the marker this row exists for'
    assert judge('src/lab_commons/py.typed', declared_layout(_ROOT)) is None


def test_a_typed_marker_in_a_subpackage_is_still_refused() -> None:
    """PLANTED CONTROL: one marker types the whole package; a second one below it is not a declared format."""
    why = judge('src/lab_commons/box/py.typed', declared_layout(_ROOT))
    assert why is not None
    assert '.typed is not allowed' in why


def test_this_checkout_holds_its_declared_layout() -> None:
    """The whole tree, as verify's layout step reads it: no violation stands, so a verify reaches its tests."""
    _scanned, violations = layout_violations(_ROOT)
    assert violations == []
