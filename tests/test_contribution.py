from decimal import Decimal as D

import numpy as np
import pandas as pd
import pytest

from core.contribution import annual_volatility, price_signal, risk_profile, split_contribution


def series(values):
    return pd.Series(values, index=pd.date_range("2025-01-01", periods=len(values)))


def test_signal_positive_after_a_dip_and_negative_at_highs():
    rng = np.random.default_rng(0)
    base = 100 * np.cumprod(1 + rng.normal(0.0003, 0.008, 400))
    dipped = np.concatenate([base, base[-1] * np.linspace(1, 0.85, 20)])
    rallied = np.concatenate([base, base[-1] * np.linspace(1, 1.15, 20)])
    assert price_signal("A", series(dipped)).signal > 0.5
    assert price_signal("A", series(rallied)).signal < 0


def test_short_history_is_neutral():
    assert price_signal("A", series([10.0] * 30)).signal == 0.0


def test_price_dominates_when_weighted():
    targets = {"Equity": D("0.6"), "Bonds": D("0.25"), "RealEstate": D("0.15")}
    current = {"Equity": D(60000), "Bonds": D(25000), "RealEstate": D(15000)}  # exactly on target
    split = split_contribution(D(10000), targets, current, {"Bonds": 1.5}, price_weight=1.0)
    assert sum(split.values()) == D(10000)
    assert split["Bonds"] > D(2500) * 2  # the cheap asset gets far more than its 25% target share


def test_gap_only_when_price_weight_zero():
    targets = {"Equity": D("0.5"), "Bonds": D("0.5")}
    current = {"Equity": D(10000), "Bonds": D(0)}
    split = split_contribution(D(10000), targets, current, {"Equity": 2.0}, price_weight=0.0)
    assert split == {"Bonds": D(10000)}


def walk(vol, seed, n=900):
    rng = np.random.default_rng(seed)
    return series(100 * np.cumprod(1 + rng.normal(0.0003, vol / np.sqrt(365), n)))


def test_volatility_is_annualised_from_weekly_returns():
    assert 0.12 < annual_volatility(walk(0.15, 1)) < 0.19
    assert 0.48 < annual_volatility(walk(0.60, 2)) < 0.72


def test_band_caps_a_cheap_asset_and_hands_the_excess_to_the_rest():
    targets = {"Equity": D("0.8"), "RealEstate": D("0.2")}
    current = {"Equity": D(80000), "RealEstate": D(20000)}
    bands = {"Equity": D("0.05"), "RealEstate": D("0.03")}
    split = split_contribution(
        D(10000), targets, current, {"RealEstate": 2.0}, price_weight=1.0, bands=bands
    )
    assert sum(split.values()) == D(10000)
    # the volatile asset may end at most at 23% of 110k = 25.3k → at most 5.3k of the contribution
    assert split["RealEstate"] <= D("5300.01") and split["Equity"] >= D("4699.99")


def test_volatile_assets_need_a_bigger_discount():
    targets = {"Equity": D("0.5"), "RealEstate": D("0.5")}
    current = {"Equity": D(50000), "RealEstate": D(50000)}
    full = split_contribution(D(10000), targets, current, {"RealEstate": 1.0}, price_weight=1.0)
    damped = split_contribution(
        D(10000),
        targets,
        current,
        {"RealEstate": 1.0},
        price_weight=1.0,
        damping={"RealEstate": 0.25},
    )
    assert D(5000) < damped["RealEstate"] < full["RealEstate"]


def test_risk_share_of_a_volatile_asset_exceeds_its_weight():
    prices = {"Equity": walk(0.15, 3), "RealEstate": walk(0.60, 4)}
    r = risk_profile(prices, {"Equity": 0.8, "RealEstate": 0.2})
    assert r.volatility and 0.1 < r.volatility < 0.25
    assert sum(r.risk_share.values()) == pytest.approx(1)
    assert r.risk_share["RealEstate"] > 0.3 and r.max_drawdown < 0  # weight is 0.20
