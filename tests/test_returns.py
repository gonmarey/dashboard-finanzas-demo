from datetime import date
from decimal import Decimal as D

import pandas as pd
import pytest

from core.history import UnitEvent, daily_series
from core.returns import chain, period_twr, period_xirr, twr_daily, xirr


def test_xirr_one_year_ten_percent():
    # 2024-01-01 → 2024-12-31 is exactly 365 days (actual/365 convention)
    assert xirr([(date(2024, 1, 1), -1000), (date(2024, 12, 31), 1100)]) == pytest.approx(0.10)


def test_xirr_matches_excel_reference():
    # Excel XIRR({-10000, 2750, 4250, 3250, 2750}, dates) = 0.373362535
    flows = [
        (date(2008, 1, 1), -10000),
        (date(2008, 3, 1), 2750),
        (date(2008, 10, 30), 4250),
        (date(2009, 2, 15), 3250),
        (date(2009, 4, 1), 2750),
    ]
    assert xirr(flows) == pytest.approx(0.373362535, abs=1e-6)


def test_xirr_undefined_without_sign_change():
    assert xirr([(date(2024, 1, 1), 100), (date(2024, 2, 1), 100)]) is None


def test_twr_ignores_contribution_timing():
    idx = pd.date_range("2024-01-01", periods=3, freq="D")
    # Day 1: invest 100. Day 2: +10%. Day 3: invest 1000 more, then flat.
    values = pd.Series([100.0, 110.0, 1110.0], index=idx)
    flows = pd.Series([100.0, 0.0, 1000.0], index=idx)
    assert chain(twr_daily(values, flows)) == pytest.approx(0.10)
    assert period_twr(values, flows, idx[1]) == pytest.approx(0.0)


def test_period_xirr_uses_opening_value():
    idx = pd.date_range("2024-01-01", "2025-01-01", freq="D")
    values = pd.Series(100.0, index=idx)
    values.iloc[-1] = 110.0
    flows = pd.Series(0.0, index=idx)
    flows.iloc[0] = 100.0
    assert period_xirr(values, flows, idx[0]) == pytest.approx(0.10, abs=1e-3)


def test_daily_series_forward_fills_prices_and_counts_flows():
    events = [
        UnitEvent(date(2024, 1, 1), "A", D(10), D(100)),
        UnitEvent(date(2024, 1, 3), "A", D(5), D(60)),
        UnitEvent(date(2024, 1, 3), "R", D(1), D(0)),  # reward: units without external flow
    ]
    prices = pd.DataFrame(
        {"A": [10.0, 12.0], "R": [1.0, 1.0]},
        index=[date(2024, 1, 1), date(2024, 1, 3)],
    )
    values, flows, by_inst = daily_series(events, prices, date(2024, 1, 4))
    assert list(values) == [100.0, 100.0, 181.0, 181.0]
    assert list(flows) == [100.0, 0.0, 60.0, 0.0]


def test_moic_and_cumulative_return_count_each_euro_once():
    from decimal import Decimal
    from types import SimpleNamespace

    from core.analytics import PortfolioView

    # 1.000 € in 2023, 9.000 € in 2026, worth 11.000 € today, 500 € withdrawn on the way
    invested = pd.Series(
        [1000.0, 10000.0, 9500.0],
        index=pd.to_datetime(["2023-01-02", "2026-01-02", "2026-06-01"]),
    )
    v = SimpleNamespace(invested=invested, invested_value=Decimal(11000))
    v.capital_flows = PortfolioView.capital_flows.fget(v)
    assert v.capital_flows == (10000.0, 500.0)
    v.moic = PortfolioView.moic.fget(v)
    assert v.moic == pytest.approx(1.15)
    assert PortfolioView.cumulative_return.fget(v) == pytest.approx(0.15)


def test_capital_return_counts_when_money_arrived():
    from core.returns import benchmark_capital_return, capital_return

    idx = pd.date_range("2026-01-01", periods=3, freq="D")
    # 100 € in on day 1, doubles; 900 € more on day 2, flat after → 1100 € at the end
    values = pd.Series([100.0, 200.0, 1100.0], index=idx)
    flows = pd.Series([100.0, 0.0, 900.0], index=idx)
    assert capital_return(values, flows, idx[0]) == pytest.approx(100 / 1000)  # TWR would say +100%
    # opening value 200 on day 2, +900 put in, gain 0 in the last day
    assert capital_return(values, flows, idx[1]) == pytest.approx(0.0)
    bench = pd.Series([10.0, 20.0, 20.0], index=idx)  # same path as the portfolio
    assert benchmark_capital_return(bench, values, flows, idx[0]) == pytest.approx(0.1)
