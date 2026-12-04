from decimal import Decimal as D

import pytest

from connectors.importers.base import parse_amount_es


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("12.345,60", D("12345.60")),
        ("12345,6", D("12345.60")),
        ("12.345", D("12345.00")),
        ("1.234,56 €", D("1234.56")),
        ("1234.56", D("1234.56")),
        ("1.234.567", D("1234567.00")),
        ("−120,00", D("-120.00")),
        ("", None),
        ("abc", None),
    ],
)
def test_spanish_amounts(text, value):
    assert parse_amount_es(text) == value
