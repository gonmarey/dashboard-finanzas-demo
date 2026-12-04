from datetime import date
from decimal import Decimal as D

import pytest
from hypothesis import given
from hypothesis import strategies as st

from core.lots import InsufficientUnitsError, OpenLot, fifo_take, plan_sale, plan_transfer


def lot(i, day, units, cost, inst="F1"):
    return OpenLot(
        i, inst, "Bróker Ejemplo", date(2024, 1, day), D(units), None if cost is None else D(cost)
    )


LOTS = [lot(2, 20, "10", "200"), lot(1, 5, "10", "100"), lot(3, 25, "5", None)]


def test_fifo_consumes_oldest_first_with_partial_lot():
    takes = fifo_take(LOTS, D("15"))
    assert [(t.lot.id, t.units, t.cost) for t in takes] == [(1, D(10), D(100)), (2, D(5), D(100))]


def test_unknown_cost_propagates_as_none():
    takes = fifo_take(LOTS, D("25"))
    assert takes[-1].lot.id == 3 and takes[-1].cost is None


def test_insufficient_units():
    with pytest.raises(InsufficientUnitsError):
        fifo_take(LOTS, D("25.0001"))


def test_transfer_keeps_dates_and_cost_and_exact_units():
    takes, children = plan_transfer(LOTS[:2], D("15"), D("13.333333"), "F2")
    assert [c.acquired_on for c in children] == [date(2024, 1, 5), date(2024, 1, 20)]
    assert [c.cost for c in children] == [D(100), D(100)]
    assert sum(c.units for c in children) == D("13.333333")
    assert {c.instrument_id for c in children} == {"F2"}
    assert [c.parent_id for c in children] == [1, 2]


def test_chained_partial_transfers_preserve_total_cost():
    _, first = plan_transfer(LOTS[:2], D("20"), D("40"), "F2")
    as_open = [
        OpenLot(f"c{i}", c.instrument_id, c.platform, c.acquired_on, c.units, c.cost)
        for i, c in enumerate(first)
    ]
    _, second = plan_transfer(as_open, D("25"), D("5"), "F3")
    assert sum(c.cost for c in second) == D("150.00")  # 25/40 of 300 → first lot 100 + half of 2nd
    assert second[0].acquired_on == date(2024, 1, 5)


def test_sale_splits_proceeds_and_computes_gain():
    plans = plan_sale(LOTS[:2], D("15"), D("450"))
    assert [p.proceeds for p in plans] == [D("300.00"), D("150.00")]
    assert [p.gain for p in plans] == [D("200.00"), D("50.00")]


@given(
    st.lists(st.integers(1, 10_000), min_size=1, max_size=8),
    st.floats(0.01, 1.0),
)
def test_transfer_conserves_units_and_cost(sizes, fraction):
    lots = [lot(i, 1 + i % 28, str(n), str(n * 3)) for i, n in enumerate(sizes)]
    total = sum(D(n) for n in sizes)
    out = (total * D(str(round(fraction, 4)))).quantize(D("0.0001")) or D("0.0001")
    takes, children = plan_transfer(lots, out, out * 2, "X")
    assert sum(t.units for t in takes) == out
    assert sum(c.units for c in children) == out * 2
    assert abs(sum(c.cost for c in children) - out * 3) <= D("0.01") * len(children)
