"""Price provider interface. Providers only read public market data (no accounts, no keys)."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Protocol


@dataclass(frozen=True)
class PricePoint:
    on: date
    price: Decimal
    currency: str


class PriceProvider(Protocol):
    name: str

    def history(self, symbol: str, start: date, end: date) -> list[PricePoint]:
        """Daily closes/NAVs in [start, end]. Raise on transport errors; [] if no data."""
        ...
