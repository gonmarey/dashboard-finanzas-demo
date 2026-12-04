"""Common records produced by importers (bank statements and broker exports)."""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from core.db.models import LotOrigin


@dataclass(frozen=True)
class Acquisition:
    instrument_id: str
    platform: str
    acquired_on: date
    units: Decimal
    cost_eur: Decimal | None  # None = to be resolved (e.g. reward valued at market price)
    origin: LotOrigin
    source_ref: str
    notes: str | None = None


@dataclass(frozen=True)
class BankRow:
    booked_on: date
    amount: Decimal  # negative = outflow
    description: str


@dataclass(frozen=True)
class Statement:
    """A bank statement export: current account or credit card."""

    kind: str  # "current" | "card"
    rows: list[BankRow]
    balance: Decimal | None = None  # account balance at export time
    exported_on: date | None = None


def parse_decimal(text: str) -> Decimal:
    """Parse '1.234,56', '1234,56', '987.65' or '12,30' into Decimal."""
    s = text.strip().replace(" ", "").replace(" ", "")
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    return Decimal(s)


def unique_refs(keys: list[str]) -> list[str]:
    """Disambiguate identical keys (same day, same amount) with a stable occurrence suffix."""
    seen: Counter[str] = Counter()
    out = []
    for k in keys:
        seen[k] += 1
        out.append(k if seen[k] == 1 else f"{k}#{seen[k]}")
    return out


def parse_amount_es(text: str) -> Decimal | None:
    """An amount typed the Spanish way ('12.345,60', '12345,6', '12.345', '1234.56') to two
    decimals; None if it is not a number. Dots in groups of three are thousands separators."""
    s = re.sub(r"[\s€]", "", str(text)).replace("−", "-")
    if not s:
        return None
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"-?\d{1,3}(\.\d{3})+", s):
        s = s.replace(".", "")
    try:
        return Decimal(s).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None
