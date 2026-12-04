"""ORM models. Monetary amounts are EUR ``Decimal`` unless a currency column says otherwise."""

import enum
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from core.db.types import DecimalText


class Base(DeclarativeBase):
    pass


class AccountType(enum.StrEnum):
    CURRENT = "current"
    CARD = "card"
    BROKER = "broker"


class Bucket(enum.StrEnum):
    """Asset classes for the target allocation (a generic example set)."""

    EQUITY = "Equity"
    BONDS = "Bonds"
    REAL_ESTATE = "RealEstate"
    CASH = "Cash"


class LotOrigin(enum.StrEnum):
    BUY = "buy"
    TRANSFER = "transfer"  # child of a fund 'traspaso'
    REWARD = "reward"  # units received at no cost (a promotion); cost = market value on receipt


class CategorySource(enum.StrEnum):
    RULE = "rule"  # YAML rules, Bizum concepts, merchant history
    USER = "user"  # a rule the user created ("aplicar a similares")
    AI = "ai"
    MANUAL = "manual"  # a one-off category set by hand: never overwritten by rules


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    institution: Mapped[str] = mapped_column(String(100))
    type: Mapped[AccountType] = mapped_column(Enum(AccountType, native_enum=False))
    currency: Mapped[str] = mapped_column(String(3), default="EUR")
    # SHA-256 of the normalized IBAN: lets us detect own-account transfers without storing it.
    iban_hash: Mapped[str | None] = mapped_column(String(64))
    is_own: Mapped[bool] = mapped_column(Boolean, default=True)


class ImportBatch(Base):
    __tablename__ = "import_batches"

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(50))
    file_sha256: Mapped[str | None] = mapped_column(String(64), unique=True)
    imported_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    rows_new: Mapped[int] = mapped_column(default=0)
    rows_dup: Mapped[int] = mapped_column(default=0)


class Transaction(Base):
    __tablename__ = "transactions"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    booked_on: Mapped[date] = mapped_column(Date, index=True)
    amount: Mapped[Decimal] = mapped_column(DecimalText)  # negative = outflow
    description: Mapped[str] = mapped_column(Text)
    counterparty: Mapped[str | None] = mapped_column(String(200))
    category: Mapped[str | None] = mapped_column(String(50), index=True)
    category_source: Mapped[CategorySource | None] = mapped_column(
        Enum(CategorySource, native_enum=False)
    )
    is_internal_transfer: Mapped[bool] = mapped_column(Boolean, default=False)
    is_investment_contribution: Mapped[bool] = mapped_column(Boolean, default=False)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str] = mapped_column(String(30))  # csv:<importer> | bank_api | manual
    import_batch_id: Mapped[int | None] = mapped_column(ForeignKey("import_batches.id"))
    external_id: Mapped[str | None] = mapped_column(String(200))
    dedupe_hash: Mapped[str] = mapped_column(String(64), unique=True)
    # New movements start unreviewed (highlighted in the UI) until the user checks them.
    reviewed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="1")
    # What the user really spent when they paid for others (e.g. a whole dinner): negative,
    # |my_amount| ≤ |amount|. ``amount`` stays the bank's figure for reconciliation.
    my_amount: Mapped[Decimal | None] = mapped_column(DecimalText)
    # An incoming payment (a friend's Bizum) that pays back part of this outflow: it is left out
    # of income/expenses and reduces that outflow instead.
    reimburses_id: Mapped[int | None] = mapped_column(ForeignKey("transactions.id"), index=True)


class Alert(Base):
    """Something in the movements worth a look (possible duplicate, unusual amount...)."""

    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(200), unique=True)  # stable: kind + movement ids
    kind: Mapped[str] = mapped_column(String(30))
    message: Mapped[str] = mapped_column(Text)
    transaction_ids: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    status: Mapped[str] = mapped_column(String(10), default="open")  # open | seen | resolved


class OtherIncome(Base):
    """Income to declare in the Renta that no account shows on its own (a referral reward paid
    inside a platform, a prize...), kept as a reminder for that year's tax return."""

    __tablename__ = "other_income"

    id: Mapped[int] = mapped_column(primary_key=True)
    received_on: Mapped[date] = mapped_column(Date, index=True)
    concept: Mapped[str] = mapped_column(String(120))
    amount: Mapped[Decimal] = mapped_column(DecimalText)
    declared: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class CategorizationRule(Base):
    __tablename__ = "categorization_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    pattern: Mapped[str] = mapped_column(String(200))
    field: Mapped[str] = mapped_column(String(30), default="description")
    direction: Mapped[str] = mapped_column(String(3), default="any", server_default="any")
    category: Mapped[str] = mapped_column(String(50))
    priority: Mapped[int] = mapped_column(default=100)
    origin: Mapped[str] = mapped_column(String(10), default="user")  # yaml | user


class Instrument(Base):
    __tablename__ = "instruments"

    id: Mapped[str] = mapped_column(String(20), primary_key=True)  # ISIN or ticker
    name: Mapped[str] = mapped_column(String(200))
    type: Mapped[str] = mapped_column(String(20))  # fund | etf | stock | bond | cash
    asset_class: Mapped[str] = mapped_column(String(20))
    bucket: Mapped[Bucket] = mapped_column(Enum(Bucket, native_enum=False))
    ter: Mapped[Decimal | None] = mapped_column(DecimalText)  # fraction, 0.0012 = 0.12%
    accumulating: Mapped[bool] = mapped_column(Boolean, default=True)
    transferable: Mapped[bool] = mapped_column(Boolean, default=False)
    platform: Mapped[str | None] = mapped_column(String(50))
    currency: Mapped[str] = mapped_column(String(3), default="EUR")
    in_portfolio: Mapped[bool] = mapped_column(Boolean, default=True)  # False = watchlist
    price_source_ids: Mapped[dict] = mapped_column(JSON, default=dict)


class Transfer(Base):
    """A Spanish 'traspaso' between funds: preserves tax cost and acquisition dates."""

    __tablename__ = "transfers"

    id: Mapped[int] = mapped_column(primary_key=True)
    executed_on: Mapped[date] = mapped_column(Date)
    from_instrument: Mapped[str] = mapped_column(ForeignKey("instruments.id"))
    to_instrument: Mapped[str] = mapped_column(ForeignKey("instruments.id"))
    units_out: Mapped[Decimal] = mapped_column(DecimalText)
    units_in: Mapped[Decimal] = mapped_column(DecimalText)
    value_eur: Mapped[Decimal] = mapped_column(DecimalText)


class Lot(Base):
    __tablename__ = "lots"

    id: Mapped[int] = mapped_column(primary_key=True)
    instrument_id: Mapped[str] = mapped_column(ForeignKey("instruments.id"), index=True)
    platform: Mapped[str] = mapped_column(String(50))
    acquired_on: Mapped[date] = mapped_column(Date)  # tax acquisition date (kept across transfers)
    units: Mapped[Decimal] = mapped_column(DecimalText)
    # Tax cost basis of `units`; None = unknown (shown as such, never assumed 0).
    cost_eur: Mapped[Decimal | None] = mapped_column(DecimalText)
    origin: Mapped[LotOrigin] = mapped_column(Enum(LotOrigin, native_enum=False))
    parent_lot_id: Mapped[int | None] = mapped_column(ForeignKey("lots.id"))
    transfer_id: Mapped[int | None] = mapped_column(ForeignKey("transfers.id"))
    closed_units: Mapped[Decimal] = mapped_column(DecimalText, default=Decimal(0))
    # Stable id of the originating record (import row / UI entry) for idempotent imports.
    source_ref: Mapped[str | None] = mapped_column(String(200), unique=True)
    notes: Mapped[str | None] = mapped_column(Text)


class Disposal(Base):
    """A realized (taxable) FIFO sale of part of a lot."""

    __tablename__ = "disposals"

    id: Mapped[int] = mapped_column(primary_key=True)
    lot_id: Mapped[int] = mapped_column(ForeignKey("lots.id"), index=True)
    disposed_on: Mapped[date] = mapped_column(Date)
    units: Mapped[Decimal] = mapped_column(DecimalText)
    proceeds_eur: Mapped[Decimal] = mapped_column(DecimalText)
    cost_eur: Mapped[Decimal | None] = mapped_column(DecimalText)
    gain_eur: Mapped[Decimal | None] = mapped_column(DecimalText)
    source_ref: Mapped[str | None] = mapped_column(String(200), index=True)  # e.g. exchange tx id


class Price(Base):
    __tablename__ = "prices"
    __table_args__ = (UniqueConstraint("instrument_id", "price_date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    instrument_id: Mapped[str] = mapped_column(ForeignKey("instruments.id"), index=True)
    price_date: Mapped[date] = mapped_column(Date)
    price: Mapped[Decimal] = mapped_column(DecimalText)
    currency: Mapped[str] = mapped_column(String(3), default="EUR")
    source: Mapped[str] = mapped_column(String(30))


class Balance(Base):
    """Cash balance of an account on a date (manual in Phase 1, PSD2 sync in Phase 3)."""

    __tablename__ = "balances"
    __table_args__ = (UniqueConstraint("account_id", "as_of"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    as_of: Mapped[date] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(DecimalText)
    source: Mapped[str] = mapped_column(String(30))  # manual | bank_api | import


class Snapshot(Base):
    __tablename__ = "snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    snapshot_date: Mapped[date] = mapped_column(Date, unique=True)
    total_eur: Mapped[Decimal] = mapped_column(DecimalText)
    by_bucket: Mapped[dict] = mapped_column(JSON)
    by_platform: Mapped[dict] = mapped_column(JSON)


class BankConsent(Base):
    """A PSD2 read-only consent. The session token itself lives in the macOS keychain;
    ``session_id`` here only stores a short fingerprint of it for reference."""

    __tablename__ = "bank_consents"

    id: Mapped[int] = mapped_column(primary_key=True)
    aspsp: Mapped[str] = mapped_column(String(100))
    session_id: Mapped[str] = mapped_column(String(200))
    valid_until: Mapped[datetime] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(20))  # active | expired | revoked
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now())


class BankLink(Base):
    """Bank account exposed by a consent → local account it feeds."""

    __tablename__ = "bank_links"
    __table_args__ = (UniqueConstraint("consent_id", "account_uid"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    consent_id: Mapped[int] = mapped_column(ForeignKey("bank_consents.id"), index=True)
    account_uid: Mapped[str] = mapped_column(String(100))
    local_account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"))
    cash_account_type: Mapped[str | None] = mapped_column(String(10))
    label: Mapped[str] = mapped_column(String(200))  # product name + masked IBAN
    last_synced_on: Mapped[date | None] = mapped_column(Date)


class JobRun(Base):
    __tablename__ = "job_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    job: Mapped[str] = mapped_column(String(50), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(20))  # running | ok | failed
    error: Mapped[str | None] = mapped_column(Text)
