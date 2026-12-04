"""Ranges of the "Valor vs aportado" chart and the market gain shown for each."""

import pandas as pd
import pytest

from core.analytics import CHART_RANGES, chart_range, range_gain

DAYS = pd.date_range("2024-01-01", "2026-10-30", freq="D")
VALUES = pd.Series(range(len(DAYS)), index=DAYS, dtype=float) + 1000
INVESTED = pd.Series(1000.0, index=DAYS)


@pytest.mark.parametrize(
    ("key", "first"),
    [
        ("1M", "2026-09-30"),
        ("3M", "2026-07-30"),
        ("YTD", "2025-12-31"),
        ("1A", "2025-10-30"),
        ("3A", "2024-01-01"),  # before the first point: everything
        ("Todo", "2024-01-01"),
    ],
)
def test_each_range_starts_on_or_before_its_start(key, first):
    vals, inv = chart_range(VALUES, INVESTED, key)
    assert vals.index[0] == pd.Timestamp(first)
    assert vals.index[-1] == DAYS[-1] and len(inv) == len(vals)


def test_all_ranges_have_at_least_two_points():
    for key in CHART_RANGES:
        assert len(chart_range(VALUES, INVESTED, key)[0]) >= 2


def test_gain_excludes_the_money_put_in():
    idx = pd.to_datetime(["2026-10-01", "2026-10-30"])
    values = pd.Series([10_000.0, 12_000.0], index=idx)
    invested = pd.Series([8_000.0, 9_000.0], index=idx)  # 1.000 € added during the range
    gain, ret, added = range_gain(values, invested)
    assert (gain, added) == (1_000.0, 1_000.0)
    assert ret == pytest.approx(1_000 / 11_000)
