"""Performance: XIRR (money-weighted) and TWR (time-weighted).

Rates are floats (they are statistics, not accounting amounts).
Sign convention for external flows: positive = money the investor put in.
"""

from collections.abc import Sequence
from datetime import date

import pandas as pd


def xirr(flows: Sequence[tuple[date, float]], tol: float = 1e-10) -> float | None:
    """Annualized IRR of dated cash flows (investor view: outflows negative, inflows positive).

    Solved by bisection on the NPV, which is monotonic in the rate for a single sign change.
    Returns None when there is no sign change (IRR undefined).
    """
    flows = [(d, float(a)) for d, a in flows if a]
    if not flows or all(a > 0 for _, a in flows) or all(a < 0 for _, a in flows):
        return None
    t0 = min(d for d, _ in flows)
    years = [((d - t0).days / 365.0, a) for d, a in flows]

    def npv(rate: float) -> float:
        return sum(a / (1.0 + rate) ** t for t, a in years)

    lo, hi = -0.9999, 10.0
    f_lo, f_hi = npv(lo), npv(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(300):
        mid = (lo + hi) / 2
        f_mid = npv(mid)
        if abs(f_mid) < tol or hi - lo < tol:
            return mid
        if f_lo * f_mid < 0:
            hi = mid
        else:
            lo, f_lo = mid, f_mid
    return (lo + hi) / 2


def twr_daily(values: pd.Series, flows: pd.Series) -> pd.Series:
    """Daily time-weighted returns.

    ``values``: portfolio market value at each day's close (daily DatetimeIndex).
    ``flows``: external contributions that day (positive = money in), assumed invested
    at that day's price, i.e. at the start of the day's return period:
        r_t = V_t / (V_{t-1} + F_t) - 1
    Days where the denominator is zero (nothing invested yet) get a return of 0.
    """
    flows = flows.reindex(values.index, fill_value=0.0)
    base = values.shift(1, fill_value=0.0) + flows
    r = (values / base.where(base != 0)) - 1.0
    return r.fillna(0.0)


def chain(returns: pd.Series) -> float:
    return float((1.0 + returns).prod() - 1.0)


def period_twr(values: pd.Series, flows: pd.Series, start: pd.Timestamp) -> float | None:
    """Cumulative TWR from the close of ``start``'s previous day to the last value."""
    r = twr_daily(values, flows)
    r = r[r.index > start] if start > values.index[0] else r
    return chain(r) if len(r) else None


def period_xirr(values: pd.Series, flows: pd.Series, start: pd.Timestamp) -> float | None:
    """XIRR over [start, end]: opening value as a contribution, closing value as a return."""
    flows = flows.reindex(values.index, fill_value=0.0)
    if start > values.index[0]:
        opening = values[values.index <= start]
        inner = flows[flows.index > start]
        cf = [(start.date(), -float(opening.iloc[-1]))] if len(opening) else []
    else:
        inner = flows
        cf = []
    cf += [(d.date(), -float(a)) for d, a in inner.items() if a]
    cf.append((values.index[-1].date(), float(values.iloc[-1])))
    return xirr(cf)


def annualize(total: float, days: int) -> float:
    return (1.0 + total) ** (365.0 / days) - 1.0 if days > 0 else total


def _opening(values: pd.Series, flows: pd.Series, start: pd.Timestamp):
    """(opening value, opening date or None, flows inside the period)."""
    flows = flows.reindex(values.index, fill_value=0.0)
    if start > values.index[0]:
        opening = values[values.index <= start]
        if len(opening):
            return float(opening.iloc[-1]), opening.index[-1], flows[flows.index > start]
    return 0.0, None, flows


def capital_return(values: pd.Series, flows: pd.Series, start: pd.Timestamp) -> float | None:
    """Cumulative return on the money at stake: period gain / (opening value + money put in).

    Unlike TWR, timing counts: money added late has had less time to earn. Since inception
    it equals (value − contributions) / contributions.
    """
    v0, _, inner = _opening(values, flows, start)
    gain = float(values.iloc[-1]) - v0 - float(inner.sum())
    base = v0 + float(inner[inner > 0].sum())
    return gain / base if base > 0 else None


def benchmark_capital_return(
    bench: pd.Series, values: pd.Series, flows: pd.Series, start: pd.Timestamp
) -> float | None:
    """The same opening value and the same contributions, on the same dates, in ``bench``."""
    b = bench.reindex(values.index).ffill()
    v0, d0, inner = _opening(values, flows, start)
    moves = [(d0, v0)] if d0 is not None and v0 else []
    moves += [(d, float(f)) for d, f in inner.items() if f]
    if not moves or b.isna().any() and any(pd.isna(b[d]) for d, _ in moves):
        return None
    units = sum(amount / float(b[d]) for d, amount in moves)
    end_value = units * float(b.iloc[-1])
    base = v0 + float(inner[inner > 0].sum())
    return (end_value - v0 - float(inner.sum())) / base if base > 0 else None
