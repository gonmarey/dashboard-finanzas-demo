"""Realised gains (FIFO disposals), capital income and repurchase-rule checks from the DB."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import extract, select
from sqlalchemy.orm import Session

from core.config import load_tax
from core.db.models import Disposal, Instrument, Lot, LotOrigin, Transaction
from core.db.repo import open_lots
from core.lots import plan_sale
from core.tax import blocking_purchases, wash_sale_window

ZERO = Decimal(0)
INTEREST_CATEGORY = "Intereses"


def sale_exists(s: Session, source_ref: str) -> bool:
    return (
        s.scalar(select(Disposal.id).where(Disposal.source_ref == source_ref).limit(1)) is not None
    )


def register_sale(
    s: Session,
    instrument_id: str,
    on: date,
    units: Decimal,
    proceeds: Decimal,
    source_ref: str | None = None,
) -> list[Disposal]:
    """Record a taxable sale/redemption: FIFO disposals and lot closing."""
    plans = plan_sale(open_lots(s, instrument_id), units, proceeds)
    out = []
    for p in plans:
        d = Disposal(
            lot_id=p.take.lot.id,
            disposed_on=on,
            units=p.take.units,
            proceeds_eur=p.proceeds,
            cost_eur=p.take.cost,
            gain_eur=p.gain,
            source_ref=source_ref,
        )
        s.add(d)
        s.get(Lot, p.take.lot.id).closed_units += p.take.units
        out.append(d)
    s.flush()
    return out


@dataclass(frozen=True)
class RealizedRow:
    year: int
    instrument_id: str
    name: str
    sold_on: date
    units: Decimal
    proceeds: Decimal
    cost: Decimal | None
    gain: Decimal | None
    blocked_by: list[date]  # repurchases that defer a loss (art. 33.5 LIRPF)


def realized(s: Session) -> list[RealizedRow]:
    tax = load_tax()
    grouped: dict[tuple, list[Disposal]] = defaultdict(list)
    for d in s.scalars(select(Disposal)):
        lot = s.get(Lot, d.lot_id)
        grouped[(lot.instrument_id, d.disposed_on)].append(d)
    rows = []
    for (iid, on), ds in sorted(grouped.items(), key=lambda kv: kv[0][1]):
        inst = s.get(Instrument, iid)
        costs = [d.cost_eur for d in ds]
        cost = None if any(c is None for c in costs) else sum(costs, ZERO)
        proceeds = sum((d.proceeds_eur for d in ds), ZERO)
        gain = None if cost is None else proceeds - cost
        blocked: list[date] = []
        if gain is not None and gain < 0:
            buys = s.scalars(
                select(Lot.acquired_on).where(Lot.instrument_id == iid, Lot.origin == LotOrigin.BUY)
            ).all()
            window = wash_sale_window(
                inst.type, tax.wash_sale_months, tax.wash_sale_months_unlisted
            )
            blocked = blocking_purchases(on, buys, window)
        rows.append(
            RealizedRow(
                on.year,
                iid,
                inst.name,
                on,
                sum((d.units for d in ds), ZERO),
                proceeds,
                cost,
                gain,
                blocked,
            )
        )
    return rows


def gp_for_year(s: Session, year: int) -> Decimal:
    """Net computable gains/losses of the year (deferred losses excluded)."""
    total = ZERO
    for r in realized(s):
        if r.year == year and r.gain is not None and not (r.gain < 0 and r.blocked_by):
            total += r.gain
    return total


def rcm_for_year(s: Session, year: int) -> dict[str, Decimal]:
    """Capital income of the year: account interest grossed up from the net amount credited
    (the bank withholds 19%), and units received at no cost, valued on receipt."""
    interest = ZERO
    for amount in s.scalars(
        select(Transaction.amount).where(
            Transaction.category == INTEREST_CATEGORY,
            extract("year", Transaction.booked_on) == year,
        )
    ):
        interest += amount
    rewards = ZERO
    for cost in s.scalars(
        select(Lot.cost_eur).where(
            Lot.origin == LotOrigin.REWARD,
            Lot.cost_eur.is_not(None),
            extract("year", Lot.acquired_on) == year,
        )
    ):
        rewards += cost
    gross = (interest / (1 - load_tax().interest_withholding)).quantize(Decimal("0.01"))
    return {"Intereses de cuentas (íntegro)": gross, "Participaciones recibidas sin coste": rewards}
