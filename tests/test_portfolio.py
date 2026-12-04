from datetime import date
from decimal import Decimal as D

from core.lots import OpenLot
from core.portfolio import (
    BucketTarget,
    InstrumentInfo,
    Overlap,
    Quote,
    active_overlaps,
    allocate_contribution,
    allocation,
    build_positions,
    ter_summary,
)

INSTR = {
    "W": InstrumentInfo("W", "Equity fund", "fund", "Equity", D("0.0012"), True),
    "E": InstrumentInfo("E", "Bonds", "fund", "Bonds", None, True),
    "B": InstrumentInfo("B", "Real estate ETF", "etf", "RealEstate", D(0), False),
}
QUOTES = {
    k: Quote(D(p), date(2026, 9, 1), "t") for k, p in {"W": "10", "E": "5", "B": "100"}.items()
}
LOTS = [
    OpenLot(1, "W", "MI", date(2024, 1, 1), D(700), D(5000)),
    OpenLot(2, "E", "MI", date(2024, 1, 1), D(200), D(900)),
    OpenLot(3, "B", "BV", date(2024, 1, 1), D(1), None),
]
TARGETS = {
    "Equity": BucketTarget(D("0.6"), D("0.05")),
    "Bonds": BucketTarget(D("0.2"), D("0.03")),
    "RealEstate": BucketTarget(D("0.2"), D("0.03")),
    "Cash": BucketTarget(D(0), D("0.02")),
}


def positions():
    return build_positions(LOTS, INSTR, QUOTES)


def test_positions_value_and_unknown_cost():
    pos = {p.instrument.id: p for p in positions()}
    assert pos["W"].value == D(7000) and pos["W"].gain == D(2000)
    assert pos["B"].cost is None and pos["B"].gain is None


def test_allocation_includes_cash_and_flags_drift():
    alloc = allocation(positions(), cash=D(500), targets=TARGETS)
    rows = {r.bucket: r for r in alloc.rows}
    assert alloc.base == D(7000 + 1000 + 100 + 500)
    assert rows["Cash"].value == D(500)
    assert rows["Equity"].out_of_band  # 81% vs 60%
    assert rows["RealEstate"].gap_eur(alloc.base) > 0


def test_ter_summary_reports_missing():
    t = ter_summary(positions())
    assert t.missing == ["E"]
    assert t.annual_cost == D("8.40")


def test_overlaps_only_when_both_held():
    rules = [Overlap("W", ["E", "X"], "r")]
    assert active_overlaps(positions(), rules)[0].overlaps_with == ["E"]


def test_contribution_goes_to_underweight_without_selling():
    alloc = allocation(positions(), cash=D(0), targets=TARGETS)
    split = allocate_contribution(alloc, D(1000), eligible={"Equity", "Bonds", "RealEstate"})
    assert "Equity" not in split  # overweight bucket gets nothing
    assert sum(split.values()) == D(1000)
