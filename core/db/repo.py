"""Database reads/writes. Bridges the ORM and the pure domain modules (lots, portfolio, history)."""

from collections.abc import Iterable, Sequence
from datetime import date, timedelta
from decimal import Decimal

import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from connectors.importers.base import Acquisition
from connectors.prices.base import PricePoint
from core.config import AccountsConfig, InstrumentsConfig
from core.db.models import (
    Account,
    Balance,
    Disposal,
    Instrument,
    Lot,
    LotOrigin,
    Price,
    Transfer,
)
from core.history import UnitEvent
from core.lots import EUR_Q, OpenLot, plan_transfer
from core.portfolio import InstrumentInfo, Quote

ZERO = Decimal(0)


class ImportConflictError(ValueError):
    pass


# --- reference data ------------------------------------------------------------


def sync_instruments(s: Session, cfg: InstrumentsConfig) -> None:
    for i in cfg.instruments:
        row = s.get(Instrument, i.id) or Instrument(id=i.id)
        row.name, row.type, row.asset_class, row.bucket = i.name, i.type, i.asset_class, i.bucket
        if i.ter is not None or row.ter is None:
            row.ter = i.ter  # YAML null keeps the TER fetched from the platform
        row.accumulating, row.transferable = i.accumulating, i.transferable
        row.platform, row.in_portfolio = i.platform, i.in_portfolio
        row.price_source_ids = dict(i.price_source_ids)
        s.add(row)


def sync_accounts(s: Session, cfg: AccountsConfig) -> None:
    for a in cfg.accounts:
        row = s.scalar(select(Account).where(Account.name == a.name)) or Account(name=a.name)
        row.institution, row.type, row.currency, row.is_own = (
            a.institution,
            a.type,
            a.currency,
            True,
        )
        s.add(row)


def instrument_infos(s: Session) -> dict[str, InstrumentInfo]:
    return {
        i.id: InstrumentInfo(i.id, i.name, i.type, i.bucket.value, i.ter, i.transferable)
        for i in s.scalars(select(Instrument))
    }


# --- lots ----------------------------------------------------------------------


def upsert_acquisitions(s: Session, acquisitions: Iterable[Acquisition]) -> tuple[int, int]:
    """Insert new lots by ``source_ref``; existing ones must match (imports are idempotent)."""
    new = same = 0
    for a in acquisitions:
        lot = s.scalar(select(Lot).where(Lot.source_ref == a.source_ref))
        if lot is None and (email := _email_lot(s, a)) is not None:
            # registered earlier from the broker's confirmation email: the export is the record
            email.source_ref, email.acquired_on, email.cost_eur = (
                a.source_ref,
                a.acquired_on,
                a.cost_eur if a.cost_eur is not None else email.cost_eur,
            )
            same += 1
            continue
        if lot is None:
            s.add(
                Lot(
                    instrument_id=a.instrument_id,
                    platform=a.platform,
                    acquired_on=a.acquired_on,
                    units=a.units,
                    cost_eur=a.cost_eur,
                    origin=a.origin,
                    source_ref=a.source_ref,
                    notes=a.notes,
                )
            )
            new += 1
            continue
        if (lot.units, lot.acquired_on, lot.instrument_id) != (
            a.units,
            a.acquired_on,
            a.instrument_id,
        ) or (a.cost_eur is not None and lot.cost_eur != a.cost_eur):
            raise ImportConflictError(f"{a.source_ref} differs from the stored lot {lot.id}")
        same += 1
    s.flush()
    return new, same


def _email_lot(s: Session, a: Acquisition) -> Lot | None:
    """The lot an order email created for this exported purchase (same fund and units, email
    up to 10 days after the order date)."""
    if not a.source_ref.startswith("broker:"):
        return None
    return s.scalar(
        select(Lot)
        .where(
            Lot.source_ref.like("broker-email:%"),
            Lot.instrument_id == a.instrument_id,
            Lot.units == a.units,
            Lot.acquired_on.between(a.acquired_on, a.acquired_on + timedelta(days=10)),
        )
        .limit(1)
    )


def open_lots(s: Session, instrument_id: str | None = None) -> list[OpenLot]:
    q = select(Lot)
    if instrument_id:
        q = q.where(Lot.instrument_id == instrument_id)
    out = []
    for lot in s.scalars(q):
        open_units = lot.units - lot.closed_units
        if open_units <= 0:
            continue
        if lot.cost_eur is None:
            cost = None
        elif lot.closed_units == 0:
            cost = lot.cost_eur
        else:
            cost = (lot.cost_eur * open_units / lot.units).quantize(EUR_Q)
        out.append(
            OpenLot(lot.id, lot.instrument_id, lot.platform, lot.acquired_on, open_units, cost)
        )
    return out


def lots_missing_cost(s: Session) -> list[Lot]:
    return list(s.scalars(select(Lot).where(Lot.cost_eur.is_(None))))


def value_rewards_at_market(s: Session) -> int:
    """Set cost = market value on receipt for reward lots with unknown cost."""
    n = 0
    for lot in lots_missing_cost(s):
        if lot.origin != LotOrigin.REWARD:
            continue
        price = s.scalar(
            select(Price.price)
            .where(Price.instrument_id == lot.instrument_id, Price.price_date <= lot.acquired_on)
            .order_by(Price.price_date.desc())
            .limit(1)
        )
        if price is not None:
            lot.cost_eur = (lot.units * price).quantize(Decimal("0.0001"))
            n += 1
    return n


def register_transfer(
    s: Session,
    executed_on: date,
    from_id: str,
    to_id: str,
    units_out: Decimal,
    units_in: Decimal,
    value_eur: Decimal,
) -> Transfer:
    """Record a traspaso: FIFO-close source lots and create child lots keeping date and cost."""
    takes, children = plan_transfer(open_lots(s, from_id), units_out, units_in, to_id)
    tr = Transfer(
        executed_on=executed_on,
        from_instrument=from_id,
        to_instrument=to_id,
        units_out=units_out,
        units_in=units_in,
        value_eur=value_eur,
    )
    s.add(tr)
    s.flush()
    for t in takes:
        s.get(Lot, t.lot.id).closed_units += t.units
    for c in children:
        s.add(
            Lot(
                instrument_id=c.instrument_id,
                platform=c.platform,
                acquired_on=c.acquired_on,
                units=c.units,
                cost_eur=c.cost,
                origin=LotOrigin.TRANSFER,
                parent_lot_id=c.parent_id,
                transfer_id=tr.id,
                source_ref=f"transfer:{tr.id}:{c.parent_id}",
            )
        )
    s.flush()
    return tr


# --- prices --------------------------------------------------------------------


def upsert_prices(
    s: Session,
    instrument_id: str,
    points: Sequence[PricePoint],
    source: str,
    authoritative: bool = False,
) -> int:
    """Insert or update prices. ``authoritative`` sources (the fund's own platform) win ties."""
    existing = {
        p.price_date: p
        for p in s.scalars(
            select(Price).where(
                Price.instrument_id == instrument_id,
                Price.price_date.in_([pt.on for pt in points]),
            )
        )
    }
    n = 0
    for pt in points:
        row = existing.get(pt.on)
        if row is None:
            s.add(
                Price(
                    instrument_id=instrument_id,
                    price_date=pt.on,
                    price=pt.price,
                    currency=pt.currency,
                    source=source,
                )
            )
            n += 1
        elif row.source == "manual" or (row.source == "broker" and not authoritative):
            continue  # never override a manual price or the official NAV with a secondary source
        elif row.price != pt.price or (authoritative and row.source != source):
            row.price, row.source = pt.price, source  # restatement or official override
            n += 1
    return n


def last_price_date(s: Session, instrument_id: str) -> date | None:
    return s.scalar(select(func.max(Price.price_date)).where(Price.instrument_id == instrument_id))


def latest_quotes(s: Session) -> dict[str, Quote]:
    latest = (
        select(Price.instrument_id, func.max(Price.price_date).label("d"))
        .group_by(Price.instrument_id)
        .subquery()
    )
    rows = s.execute(
        select(Price).join(
            latest,
            (Price.instrument_id == latest.c.instrument_id) & (Price.price_date == latest.c.d),
        )
    ).scalars()
    return {p.instrument_id: Quote(p.price, p.price_date, p.source) for p in rows}


def price_frame(s: Session, instrument_ids: Iterable[str]) -> pd.DataFrame:
    rows = s.execute(
        select(Price.price_date, Price.instrument_id, Price.price).where(
            Price.instrument_id.in_(list(instrument_ids))
        )
    ).all()
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows, columns=["date", "instrument", "price"])
    df["price"] = df["price"].astype(float)
    return df.pivot(index="date", columns="instrument", values="price").sort_index()


# --- history -------------------------------------------------------------------


def unit_events(s: Session) -> list[UnitEvent]:
    """Unit movements with their external cash flows, for TWR/XIRR reconstruction."""
    events = []
    for lot in s.scalars(select(Lot)):
        if lot.origin == LotOrigin.TRANSFER:
            continue  # arrives via the transfer record below
        flow = lot.cost_eur if lot.origin == LotOrigin.BUY and lot.cost_eur else ZERO
        events.append(UnitEvent(lot.acquired_on, lot.instrument_id, lot.units, flow))
    for tr in s.scalars(select(Transfer)):
        events.append(UnitEvent(tr.executed_on, tr.from_instrument, -tr.units_out, ZERO))
        events.append(UnitEvent(tr.executed_on, tr.to_instrument, tr.units_in, ZERO))
    for d in s.scalars(select(Disposal)):
        lot = s.get(Lot, d.lot_id)
        events.append(UnitEvent(d.disposed_on, lot.instrument_id, -d.units, -d.proceeds_eur))
    return events


# --- cash ----------------------------------------------------------------------


def account_exists(s: Session, name: str) -> bool:
    return s.scalar(select(Account.id).where(Account.name == name)) is not None


def set_balance(s: Session, account_name: str, as_of: date, amount: Decimal, source: str) -> None:
    acc = s.scalar(select(Account).where(Account.name == account_name))
    if acc is None:
        raise ValueError(f"unknown account {account_name!r} (add it to accounts.yaml)")
    row = s.scalar(select(Balance).where(Balance.account_id == acc.id, Balance.as_of == as_of))
    if row is None:
        s.add(Balance(account_id=acc.id, as_of=as_of, amount=amount, source=source))
    else:
        row.amount, row.source = amount, source


def latest_balances(s: Session) -> list[tuple[str, str, date, Decimal, str]]:
    """(account, institution, as_of, amount, source) — latest balance per account."""
    latest = (
        select(Balance.account_id, func.max(Balance.as_of).label("d"))
        .group_by(Balance.account_id)
        .subquery()
    )
    rows = s.execute(
        select(Account.name, Account.institution, Balance.as_of, Balance.amount, Balance.source)
        .join(Balance, Balance.account_id == Account.id)
        .join(latest, (Balance.account_id == latest.c.account_id) & (Balance.as_of == latest.c.d))
    ).all()
    # Amounts are stored as TEXT: sort in Python, not SQL.
    return sorted((tuple(r) for r in rows), key=lambda r: -r[3])
