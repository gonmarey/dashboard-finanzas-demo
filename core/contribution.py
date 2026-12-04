"""Split a new contribution across assets: target weights, price vs history and risk.

Mechanical, transparent rule (no forecasts, never sells):
- Target gap: money goes first towards the user's own target weights (what is underweight).
- Price signal per asset = how far the price is below its 200-session average and below its
  12-month high, in units of the asset's own volatility (a 20% dip is routine for a volatile stock
  and rare for a bond fund).
- Risk: the price tilt of each asset is damped by its volatility relative to the portfolio's
  (a volatile asset needs a bigger discount to deserve the same extra money), and no asset may
  end above its target + band after the contribution.
- Final split = price_weight × risk-damped price tilt + (1 − price_weight) × target-gap split,
  then capped at target + band (the excess goes to the other assets).
"""

import math
from dataclasses import dataclass
from decimal import Decimal

import numpy as np
import pandas as pd

MA_DAYS = 200
HIGH_DAYS = 365
MIN_HISTORY = 120
SIGNAL_CAP = 2.0
PRICE_SENSITIVITY = 2.5  # exp(2.5 × signal)
RISK_WEEKS = 156  # volatility/correlation from up to 3 years of weekly returns
MIN_RISK_WEEKS = 26


@dataclass(frozen=True)
class PriceSignal:
    asset: str
    price: float
    vs_ma200: float | None  # price / MA200 − 1
    from_high: float | None  # price / 12m high − 1 (≤ 0)
    volatility: float | None  # annualised (weekly returns)
    signal: float  # > 0 = cheap vs its own history


def _series(prices: pd.Series) -> pd.Series:
    s = prices.dropna().astype(float)
    s.index = pd.to_datetime(s.index)
    return s.sort_index()


def weekly_returns(prices: pd.Series) -> pd.Series:
    """Friday-to-Friday returns: robust to fund NAV time zones and markets open every day."""
    s = _series(prices)
    return s.resample("W-FRI").last().pct_change().dropna().tail(RISK_WEEKS)


def annual_volatility(prices: pd.Series) -> float | None:
    w = weekly_returns(prices)
    return float(w.std() * math.sqrt(52)) if len(w) >= MIN_RISK_WEEKS else None


def price_signal(asset: str, prices: pd.Series) -> PriceSignal:
    """``prices``: daily closes (calendar or business days), oldest → newest."""
    s = _series(prices)
    last = float(s.iloc[-1])
    vol = annual_volatility(s)
    if len(s) < MIN_HISTORY or not vol:
        return PriceSignal(asset, last, None, None, vol, 0.0)
    ma = float(s.tail(MA_DAYS).mean())
    high = float(s[s.index > s.index[-1] - pd.Timedelta(days=HIGH_DAYS)].max())
    vs_ma, from_high = last / ma - 1, last / high - 1
    # Discount below the 200-session average plus drawdown from the 12m high, in units of
    # the asset's own yearly volatility.
    raw = (-vs_ma - from_high) / vol
    signal = max(-SIGNAL_CAP, min(SIGNAL_CAP, raw))
    return PriceSignal(asset, last, vs_ma, from_high, vol, signal)


@dataclass(frozen=True)
class RiskProfile:
    volatility: float | None  # annualised volatility of the portfolio with these weights
    risk_share: dict[str, float]  # share of the portfolio's risk each asset contributes
    max_drawdown: float | None  # worst peak-to-trough fall of these weights (weekly history)


def risk_profile(prices: dict[str, pd.Series], weights: dict[str, float]) -> RiskProfile:
    """Portfolio volatility and each asset's contribution to it (w_i·(Σw)_i / σ²)."""
    assets = [a for a in weights if weights[a] > 0 and a in prices]
    rets = pd.DataFrame({a: weekly_returns(prices[a]) for a in assets}).dropna(how="all")
    if rets.empty or len(rets.dropna()) < MIN_RISK_WEEKS:
        return RiskProfile(None, {}, None)
    w = np.array([weights[a] for a in assets])
    w = w / w.sum()
    cov = rets.cov(min_periods=MIN_RISK_WEEKS).fillna(0.0).to_numpy() * 52
    var = float(w @ cov @ w)
    contrib = w * (cov @ w)
    share = {a: float(c / var) for a, c in zip(assets, contrib, strict=True)} if var else {}
    port = (rets.dropna() @ w).add(1).cumprod()
    mdd = float((port / port.cummax() - 1).min())
    return RiskProfile(math.sqrt(var), share, mdd)


def split_contribution(
    amount: Decimal,
    targets: dict[str, Decimal],
    current: dict[str, Decimal],
    signals: dict[str, float],
    price_weight: float = 0.5,
    bands: dict[str, Decimal] | None = None,
    damping: dict[str, float] | None = None,
) -> dict[str, Decimal]:
    """Allocate ``amount`` across assets (no selling). Returns EUR per asset summing to amount.

    ``damping``: 0–1 per asset, multiplies its price signal (e.g. portfolio vol / asset vol).
    ``bands``: no asset ends above target + band after the contribution.
    """
    assets = [a for a in targets if targets[a] > 0]
    if not assets or amount <= 0:
        return {}
    damping = damping or {}
    # price-tilted target weights, the tilt damped for volatile assets
    tilt = {
        a: float(targets[a])
        * math.exp(PRICE_SENSITIVITY * signals.get(a, 0.0) * damping.get(a, 1.0))
        for a in assets
    }
    total_tilt = sum(tilt.values())
    by_price = {a: tilt[a] / total_tilt for a in assets}
    # target-gap weights (towards target after contributing, no selling)
    base = sum(current.get(a, Decimal(0)) for a in assets) + amount
    gaps = {a: max(float(targets[a] * base - current.get(a, Decimal(0))), 0.0) for a in assets}
    total_gap = sum(gaps.values())
    by_gap = {a: (gaps[a] / total_gap if total_gap else by_price[a]) for a in assets}
    mix = {a: price_weight * by_price[a] + (1 - price_weight) * by_gap[a] for a in assets}
    alloc = {a: float(amount) * mix[a] for a in assets}
    if bands is not None:
        alloc = _cap(alloc, mix, _room(assets, targets, bands, current, base))
    out = {a: Decimal(str(alloc[a])).quantize(Decimal("0.01")) for a in assets}
    out[max(out, key=out.get)] += amount - sum(out.values())  # rounding remainder
    return {a: v for a, v in out.items() if v > 0}


def _room(assets, targets, bands, current, base) -> dict[str, float]:
    """Most each asset can receive before ending above target + band."""
    return {
        a: max(float((targets[a] + bands.get(a, Decimal(0))) * base - current.get(a, 0)), 0.0)
        for a in assets
    }


def _cap(alloc: dict[str, float], mix: dict[str, float], room: dict[str, float]):
    """Clip at ``room`` and hand the excess to the uncapped assets, in proportion to ``mix``."""
    alloc = dict(alloc)
    for _ in range(len(alloc)):
        excess = sum(max(alloc[a] - room[a], 0.0) for a in alloc)
        if excess <= 0.005:
            break
        alloc = {a: min(alloc[a], room[a]) for a in alloc}
        free = {a: mix[a] for a in alloc if alloc[a] < room[a] - 0.005}
        if not free:
            break
        total = sum(free.values()) or len(free)
        for a in free:
            alloc[a] += excess * (free[a] / total if sum(free.values()) else 1 / total)
    return alloc
