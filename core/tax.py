"""Spanish savings-base taxation (IRPF). Pure functions.

Scope and simplifications (shown in the UI):
- Savings base = gains/losses from transfers (GP) + capital income (RCM: interest, dividends).
  A negative GP offsets up to 25% of a positive RCM and vice versa (art. 49 LIRPF); losses
  carried forward from previous years are not modelled.
- Marginal tax of a redemption = tax(base with the sale) − tax(base without it).
- Traspasos between funds are not taxable events and never go through here.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from core.config import TaxBracket
from core.lots import EUR_Q, OpenLot, Take, fifo_take

ZERO = Decimal(0)


def scale_tax(base: Decimal, brackets: Sequence[TaxBracket]) -> Decimal:
    """Progressive tax on a savings base."""
    tax, lower = ZERO, ZERO
    for b in brackets:
        upper = b.up_to if b.up_to is not None else max(base, lower)
        if base > lower:
            tax += (min(base, upper) - lower) * b.rate
        lower = upper
    return tax.quantize(EUR_Q)


def savings_base(gp: Decimal, rcm: Decimal, limit: Decimal = Decimal("0.25")) -> Decimal:
    """Taxable savings base from the net GP and RCM balances of the year."""
    if gp < 0 < rcm:
        return rcm - min(-gp, rcm * limit)
    if rcm < 0 < gp:
        return gp - min(-rcm, gp * limit)
    return max(gp, ZERO) + max(rcm, ZERO)


@dataclass(frozen=True)
class RedemptionSim:
    units: Decimal
    proceeds: Decimal
    takes: list[Take]
    cost: Decimal | None
    gain: Decimal | None
    tax: Decimal | None  # marginal tax of this sale given the year's other savings income
    effective_rate: Decimal | None  # tax / gain

    @property
    def net(self) -> Decimal | None:
        return None if self.tax is None else self.proceeds - self.tax


def simulate_redemption(
    lots: Sequence[OpenLot],
    price: Decimal,
    amount: Decimal,
    brackets: Sequence[TaxBracket],
    gp_ytd: Decimal = ZERO,
    rcm_ytd: Decimal = ZERO,
    limit: Decimal = Decimal("0.25"),
) -> RedemptionSim:
    """Sell ``amount`` EUR worth of one instrument (FIFO) and estimate the tax."""
    units = (amount / price).quantize(Decimal("0.000001"))
    takes = fifo_take(lots, units)
    proceeds = (units * price).quantize(EUR_Q)
    if any(t.cost is None for t in takes):
        return RedemptionSim(units, proceeds, takes, None, None, None, None)
    cost = sum((t.cost for t in takes), ZERO)
    gain = proceeds - cost
    before = scale_tax(savings_base(gp_ytd, rcm_ytd, limit), brackets)
    after = scale_tax(savings_base(gp_ytd + gain, rcm_ytd, limit), brackets)
    tax = max(after - before, ZERO)
    rate = (tax / gain) if gain > 0 else None
    return RedemptionSim(units, proceeds, takes, cost, gain, tax, rate)


# --- norma antiaplicación (art. 33.5 e/f LIRPF) ---------------------------------------


def wash_sale_window(asset_type: str, months_listed: int, months_unlisted: int) -> int | None:
    """Window in days for repurchases of homogeneous securities; None = not applicable."""
    if asset_type in ("etf", "stock", "bond"):
        return months_listed * 31
    if asset_type == "fund":
        return months_unlisted * 366
    return None  # cash and anything that is not a security: art. 33.5 does not apply


def blocking_purchases(
    sale_on: date, purchases: Iterable[date], window_days: int | None
) -> list[date]:
    """Purchases of the same instrument within the window before/after a loss-making sale."""
    if window_days is None:
        return []
    lo, hi = sale_on - timedelta(days=window_days), sale_on + timedelta(days=window_days)
    return sorted(d for d in purchases if lo <= d <= hi and d != sale_on)
