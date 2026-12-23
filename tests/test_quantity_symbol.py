"""One rule writes a unit as a reader reads it: figures, tables and clients keep no list of symbols."""

from __future__ import annotations

import pytest

from lab_commons import quantity


@pytest.mark.parametrize(
    ('unit', 'shown'),
    [
        ('mm', 'mm'),
        ('N*m', 'N·m'),
        ('W/m**2', 'W/m²'),
        ('W/(m**2*K)', 'W/(m²·K)'),
        ('m^3/s', 'm³/s'),
        ('s**-1', 's⁻¹'),
        ('1/V**2', '1/V²'),
        ('degC', '°C'),
        ('deg', '°'),
        ('percent', '%'),
        ('%', '%'),
        ('dimensionless', ''),
        ('', ''),
        ('ohm*m', 'Ω·m'),
        ('mohm', 'mΩ'),
        ('um', 'µm'),
        ('uohm', 'µΩ'),
        ('rpm', 'rpm'),
        ('Wb', 'Wb'),
    ],
)
def test_a_unit_is_written_by_one_rule(unit: str, shown: str) -> None:
    assert quantity.symbol(unit) == shown


def test_a_name_that_only_begins_with_u_is_no_micro() -> None:
    assert quantity.symbol('unit') == 'unit'


@pytest.mark.parametrize('unit', ['W/m**', 'N m', 'm**x', 'kg&m', '*m', 'm/', 'W/(m*K', 'm)', '()'])
def test_planted_a_text_that_is_no_unit_expression_is_refused_by_name(unit: str) -> None:
    with pytest.raises(quantity.QuantityRefused, match='write unit names joined by'):
        quantity.symbol(unit)
