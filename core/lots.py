"""FIFO lot accounting for Spanish taxation.

Pure functions: no DB access. A lot's ``cost`` is its tax cost basis for the *open* units;
``None`` means unknown and propagates (never silently treated as zero).

- Partial redemptions/sales consume the oldest lots first (FIFO, per instrument).
- A fund 'traspaso' is not a sale: consumed lots are replaced by child lots in the target
  fund that keep the original acquisition date and the proportional cost basis.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal

UNITS_Q = Decimal("0.00000001")  # 8 dp: enough for fund units and satoshis
EUR_Q = Decimal("0.01")


class InsufficientUnitsError(ValueError):
    pass


@dataclass(frozen=True)
class OpenLot:
    id: int | str
    instrument_id: str
    platform: str
    acquired_on: date
    units: Decimal  # open (not yet consumed) units
    cost: Decimal | None  # tax cost basis of the open units


@dataclass(frozen=True)
class Take:
    """A portion of a lot consumed by a sale or a traspaso."""

    lot: OpenLot
    units: Decimal
    cost: Decimal | None


@dataclass(frozen=True)
class ChildLot:
    parent_id: int | str
    instrument_id: str
    platform: str
    acquired_on: date  # inherited from the parent: key for the tax treatment
    units: Decimal
    cost: Decimal | None


@dataclass(frozen=True)
class DisposalPlan:
    take: Take
    proceeds: Decimal
    gain: Decimal | None


def _q(x: Decimal, q: Decimal) -> Decimal:
    return x.quantize(q, rounding=ROUND_HALF_EVEN)


def fifo_order(lots: Iterable[OpenLot]) -> list[OpenLot]:
    return sorted(lots, key=lambda lot: (lot.acquired_on, str(lot.id)))


def fifo_take(lots: Iterable[OpenLot], units: Decimal) -> list[Take]:
    """Consume ``units`` from the oldest open lots of a single instrument."""
    if units <= 0:
        raise ValueError("units must be positive")
    ordered = [lot for lot in fifo_order(lots) if lot.units > 0]
    if len({lot.instrument_id for lot in ordered}) > 1:
        raise ValueError("fifo_take expects lots of a single instrument")
    available = sum((lot.units for lot in ordered), Decimal(0))
    if units > available:
        raise InsufficientUnitsError(f"requested {units}, only {available} open")

    takes: list[Take] = []
    remaining = units
    for lot in ordered:
        if remaining == 0:
            break
        n = min(lot.units, remaining)
        if lot.cost is None:
            cost = None
        elif n == lot.units:
            cost = lot.cost
        else:
            cost = _q(lot.cost * n / lot.units, EUR_Q)
        takes.append(Take(lot, n, cost))
        remaining -= n
    return takes


def plan_transfer(
    lots: Sequence[OpenLot],
    units_out: Decimal,
    units_in: Decimal,
    to_instrument: str,
    to_platform: str | None = None,
) -> tuple[list[Take], list[ChildLot]]:
    """Plan a traspaso: FIFO-consume ``units_out`` and create child lots for ``units_in``.

    Units received are split in proportion to the units taken from each parent lot; the
    last child absorbs rounding so the total matches ``units_in`` exactly.
    """
    if units_in <= 0:
        raise ValueError("units_in must be positive")
    takes = fifo_take(lots, units_out)
    children: list[ChildLot] = []
    allocated = Decimal(0)
    for i, t in enumerate(takes):
        if i == len(takes) - 1:
            n_in = units_in - allocated
        else:
            n_in = _q(units_in * t.units / units_out, UNITS_Q)
            allocated += n_in
        children.append(
            ChildLot(
                parent_id=t.lot.id,
                instrument_id=to_instrument,
                platform=to_platform or t.lot.platform,
                acquired_on=t.lot.acquired_on,
                units=n_in,
                cost=t.cost,
            )
        )
    return takes, children


def plan_sale(lots: Sequence[OpenLot], units: Decimal, proceeds: Decimal) -> list[DisposalPlan]:
    """Plan a taxable sale/redemption: FIFO takes with proceeds split by units."""
    takes = fifo_take(lots, units)
    plans: list[DisposalPlan] = []
    allocated = Decimal(0)
    for i, t in enumerate(takes):
        if i == len(takes) - 1:
            p = proceeds - allocated
        else:
            p = _q(proceeds * t.units / units, EUR_Q)
            allocated += p
        gain = None if t.cost is None else p - t.cost
        plans.append(DisposalPlan(t, p, gain))
    return plans


@dataclass(frozen=True)
class LotValuation:
    lot: OpenLot
    price: Decimal
    value: Decimal
    gain: Decimal | None
    holding_days: int


def value_lots(lots: Iterable[OpenLot], price: Decimal, on: date) -> list[LotValuation]:
    out = []
    for lot in fifo_order(lots):
        value = _q(lot.units * price, EUR_Q)
        gain = None if lot.cost is None else value - lot.cost
        out.append(LotValuation(lot, price, value, gain, (on - lot.acquired_on).days))
    return out
