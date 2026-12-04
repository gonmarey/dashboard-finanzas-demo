"""Assemble the portfolio view shown by the UI (DB + config → pure computations)."""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

import pandas as pd

from core.config import load_instruments, load_targets
from core.db import repo
from core.db.session import session_scope
from core.history import daily_series
from core.lots import LotValuation, value_lots
from core.portfolio import (
    Allocation,
    BucketTarget,
    Overlap,
    Position,
    TerSummary,
    active_overlaps,
    allocation,
    build_positions,
    ter_summary,
)
from core.returns import (
    benchmark_capital_return,
    capital_return,
    period_twr,
    period_xirr,
    twr_daily,
)

ZERO = Decimal(0)
STALE_AFTER_DAYS = 5


@dataclass(frozen=True)
class PeriodReturn:
    label: str
    start: date
    twr: float | None  # time-weighted (strategy) return, not shown
    benchmark: float | None  # benchmark price change over the period
    capital: float | None  # cumulative return on the money at stake (timing counts)
    bench_capital: float | None  # same contributions, same dates, in the benchmark


@dataclass(frozen=True)
class CashAccount:
    name: str
    institution: str
    as_of: date
    amount: Decimal
    source: str


@dataclass
class PortfolioView:
    as_of: date
    positions: list[Position]
    alloc: Allocation
    ter: TerSummary
    overlaps: list[Overlap]
    cash: list[CashAccount]
    values: pd.Series  # daily market value of invested assets (excl. cash)
    invested: pd.Series  # cumulative net contributions
    benchmark_index: pd.Series  # benchmark rebased to the portfolio's TWR start
    twr_index: pd.Series  # cumulative TWR growth of 1
    returns: list[PeriodReturn]
    irr_since_inception: float | None  # annualized money-weighted return (TIR)
    stale: list[tuple[str, date]]
    lots: list[tuple[Position, list[LotValuation]]]
    value_by_instrument: pd.DataFrame  # daily market value per instrument
    invested_by_instrument: pd.DataFrame  # cumulative contributions per instrument
    prices: pd.DataFrame  # daily prices per instrument (for price signals)

    @property
    def invested_value(self) -> Decimal:
        return sum((p.value or ZERO for p in self.positions), ZERO)

    @property
    def capital_flows(self) -> tuple[float, float]:
        """(money put in, money taken out) over the portfolio's life, gross."""
        if not len(self.invested):
            return 0.0, 0.0
        f = self.invested.diff().fillna(self.invested.iloc[0])
        return float(f[f > 0].sum()), float(-f[f < 0].sum())

    @property
    def moic(self) -> float | None:
        """Multiple on invested capital: (current value + money taken out) / money put in."""
        put_in, taken_out = self.capital_flows
        return (float(self.invested_value) + taken_out) / put_in if put_in else None

    @property
    def cumulative_return(self) -> float | None:
        """What the money you put in has gained in total (MOIC − 1), not annualised."""
        return self.moic - 1 if self.moic is not None else None

    @property
    def cash_total(self) -> Decimal:
        return sum((c.amount for c in self.cash), ZERO)

    @property
    def net_worth(self) -> Decimal:
        return self.invested_value + self.cash_total

    @property
    def unrealized(self) -> Decimal:
        return sum((p.gain or ZERO for p in self.positions), ZERO)

    @property
    def unknown_cost_positions(self) -> list[Position]:
        return [p for p in self.positions if p.cost is None]


def _periods(today: date, first: date) -> list[tuple[str, date]]:
    return [
        ("1M", today - timedelta(days=30)),
        ("YTD", date(today.year - 1, 12, 31)),
        ("1A", today - timedelta(days=365)),
        ("Inicio", first),
    ]


def build_view(today: date | None = None) -> PortfolioView:
    today = today or date.today()
    icfg = load_instruments()
    tcfg = load_targets()
    targets = {b.value: BucketTarget(t.weight, t.band) for b, t in tcfg.buckets.items()}

    with session_scope() as s:
        infos = repo.instrument_infos(s)
        quotes = repo.latest_quotes(s)
        lots = repo.open_lots(s)
        events = repo.unit_events(s)
        held = {e.instrument_id for e in events}
        ids = held | ({icfg.benchmark} if icfg.benchmark else set())
        prices = repo.price_frame(s, ids)
        cash = [CashAccount(*row) for row in repo.latest_balances(s)]

    positions = build_positions(lots, infos, quotes)
    cash_total = sum((c.amount for c in cash), ZERO)
    alloc = allocation(positions, cash_total, targets)
    rules = [Overlap(o.instrument, list(o.overlaps_with), o.reason) for o in icfg.overlaps]

    values, flows, by_instrument = daily_series(
        events, prices.drop(columns=[icfg.benchmark], errors="ignore"), today
    )
    invested_by_instrument = pd.DataFrame()
    if len(values):
        fl = pd.DataFrame(
            [(pd.Timestamp(e.on), e.instrument_id, float(e.flow)) for e in events],
            columns=["date", "instrument", "flow"],
        )
        invested_by_instrument = (
            fl.pivot_table(index="date", columns="instrument", values="flow", aggfunc="sum")
            .reindex(values.index, fill_value=0.0)
            .fillna(0.0)
            .cumsum()
        )
    returns: list[PeriodReturn] = []
    twr_index = benchmark_index = pd.Series(dtype=float)
    xirr_all = None
    if len(values):
        first = values.index[0].date()
        bench = pd.Series(dtype=float)
        if icfg.benchmark in prices:
            bench = prices[icfg.benchmark].copy()
            bench.index = pd.to_datetime(bench.index)
            bench = bench.reindex(bench.index.union(values.index)).ffill().reindex(values.index)
        for label, start in _periods(today, first):
            ts = pd.Timestamp(max(start, first))
            b = None
            if len(bench) and pd.notna(bench.get(ts)) and bench.iloc[-1]:
                b = float(bench.iloc[-1] / bench[ts] - 1)
            returns.append(
                PeriodReturn(
                    label,
                    ts.date(),
                    period_twr(values, flows, ts),
                    b,
                    capital_return(values, flows, ts),
                    benchmark_capital_return(bench, values, flows, ts) if len(bench) else None,
                )
            )
        xirr_all = period_xirr(values, flows, values.index[0])
        twr_index = (1 + twr_daily(values, flows)).cumprod()
        if len(bench):
            benchmark_index = bench / bench.iloc[0]

    stale = [
        (p.instrument.id, p.quote.on)
        for p in positions
        if p.quote and (today - p.quote.on).days > STALE_AFTER_DAYS
    ]
    by_instr: dict[str, list] = {}
    for lot in lots:
        by_instr.setdefault(lot.instrument_id, []).append(lot)
    lot_views = [
        (p, value_lots(by_instr[p.instrument.id], p.quote.price, today))
        for p in positions
        if p.quote
    ]
    return PortfolioView(
        as_of=today,
        positions=positions,
        alloc=alloc,
        ter=ter_summary(positions),
        overlaps=active_overlaps(positions, rules),
        cash=cash,
        values=values,
        invested=flows.cumsum(),
        benchmark_index=benchmark_index,
        twr_index=twr_index,
        returns=returns,
        irr_since_inception=xirr_all,
        stale=stale,
        lots=lot_views,
        value_by_instrument=by_instrument,
        invested_by_instrument=invested_by_instrument,
        prices=prices,
    )


CHART_RANGES = ("1M", "3M", "6M", "YTD", "1A", "3A", "Todo")


def chart_range(values: pd.Series, invested: pd.Series, key: str) -> tuple[pd.Series, pd.Series]:
    """The part of the daily value / contributions series shown for a chart range, starting at
    the last point on or before the range's start (so the change over the range is visible)."""
    if key == "Todo" or values.empty:
        return values, invested
    last = values.index[-1]
    offsets = {
        "1M": pd.DateOffset(months=1),
        "3M": pd.DateOffset(months=3),
        "6M": pd.DateOffset(months=6),
        "1A": pd.DateOffset(years=1),
        "3A": pd.DateOffset(years=3),
    }
    start = pd.Timestamp(last.year - 1, 12, 31) if key == "YTD" else last - offsets[key]
    before = values.index[values.index <= start]
    first = before[-1] if len(before) else values.index[0]
    first = min(first, values.index[-2]) if len(values) > 1 else first
    return values[values.index >= first], invested[invested.index >= first]


def range_gain(values: pd.Series, invested: pd.Series) -> tuple[float, float | None, float]:
    """Market gain over the shown range (value change minus money put in), its return on the
    starting value plus the money added, and the money added."""
    if len(values) < 2:
        return 0.0, None, 0.0
    added = float(invested.iloc[-1] - invested.iloc[0])
    gain = float(values.iloc[-1] - values.iloc[0]) - added
    base = float(values.iloc[0]) + max(added, 0.0)
    return gain, (gain / base if base else None), added
