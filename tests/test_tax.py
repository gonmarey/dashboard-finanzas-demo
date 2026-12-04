from datetime import date
from decimal import Decimal as D

import pytest

from core.config import load_tax
from core.lots import OpenLot
from core.tax import (
    blocking_purchases,
    savings_base,
    scale_tax,
    simulate_redemption,
    wash_sale_window,
)

BR = load_tax().savings_base_brackets


@pytest.mark.parametrize(
    "base,expected",
    [
        (D(0), D("0.00")),
        (D(6000), D("1140.00")),  # 6000 × 19%
        (D(10000), D("1980.00")),  # 1140 + 4000 × 21%
        (D(60000), D("12680.00")),  # 1140 + 9240 + 10000 × 23%
        (D(350000), D("1140") + D("9240") + D("34500") + D("27000") + D("15000")),
    ],
)
def test_scale_matches_aeat_brackets(base, expected):
    assert scale_tax(base, BR) == expected


def test_savings_base_cross_compensation_limited_to_25pct():
    assert savings_base(D(-1000), D(2000)) == D(1500)  # only 25% of RCM absorbed
    assert savings_base(D(-100), D(2000)) == D(1900)
    assert savings_base(D(3000), D(500)) == D(3500)
    assert savings_base(D(-3000), D(0)) == D(0)


def test_redemption_fifo_and_marginal_tax_with_prior_income():
    lots = [
        OpenLot(1, "F", "MI", date(2023, 1, 1), D(100), D(1000)),  # cost 10/unit
        OpenLot(2, "F", "MI", date(2024, 1, 1), D(100), D(1500)),
    ]  # cost 15/unit
    sim = simulate_redemption(lots, D(20), D(3000), BR, gp_ytd=D(0), rcm_ytd=D(5000))
    assert sim.units == D(150)
    assert sim.cost == D(1000) + D(750)
    assert sim.gain == D(1250)
    # base goes 5000 → 6250: 1000 € at 19% + 250 € at 21%
    assert sim.tax == D("242.50")


def test_redemption_with_unknown_cost_does_not_guess():
    lots = [OpenLot(1, "B", "BV", date(2024, 1, 1), D(1), None)]
    sim = simulate_redemption(lots, D(50000), D(10000), BR)
    assert sim.gain is None and sim.tax is None


def test_wash_sale_windows_by_asset_type():
    assert wash_sale_window("etf", 2, 12) == 62
    assert wash_sale_window("fund", 2, 12) == 366 * 12
    assert wash_sale_window("cash", 2, 12) is None
    buys = [date(2026, 1, 10), date(2026, 5, 1), date(2026, 9, 1)]
    assert blocking_purchases(date(2026, 6, 15), buys, 62) == [date(2026, 5, 1)]


def test_register_sale_and_wash_rule(migrated_engine):
    from sqlalchemy.orm import Session

    from connectors.importers.base import Acquisition
    from core.config import load_instruments
    from core.db import repo, tax_repo
    from core.db.models import LotOrigin

    with Session(migrated_engine) as s, s.begin():
        repo.sync_instruments(s, load_instruments())
        repo.upsert_acquisitions(
            s,
            [
                Acquisition(
                    "ZZEJINM00003",
                    "Bróker Ejemplo",
                    date(2025, 1, 10),
                    D(10),
                    D(1200),
                    LotOrigin.BUY,
                    "a",
                ),
                Acquisition(
                    "ZZEJINM00003",
                    "Bróker Ejemplo",
                    date(2026, 5, 20),
                    D(5),
                    D(500),
                    LotOrigin.BUY,
                    "b",
                ),
            ],
        )
        tax_repo.register_sale(s, "ZZEJINM00003", date(2026, 6, 1), D(10), D(1000))
        (row,) = tax_repo.realized(s)
        assert row.gain == D(-200)  # FIFO: the 2025 lot at 120/unit
        assert row.blocked_by == [date(2026, 5, 20)]  # ETF bought within 2 months
        assert tax_repo.gp_for_year(s, 2026) == D(0)  # deferred loss is not computable
        assert sum(lot.units for lot in repo.open_lots(s, "ZZEJINM00003")) == D(5)
