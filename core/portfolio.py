"""Valuation, allocation vs target, drift, weighted TER and overlap detection. Pure functions."""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from core.lots import EUR_Q, OpenLot

ZERO = Decimal(0)


@dataclass(frozen=True)
class InstrumentInfo:
    id: str
    name: str
    type: str
    bucket: str
    ter: Decimal | None
    transferable: bool


@dataclass(frozen=True)
class Quote:
    price: Decimal
    on: date
    source: str


@dataclass(frozen=True)
class Position:
    instrument: InstrumentInfo
    platform: str
    units: Decimal
    cost: Decimal | None  # None if any lot has unknown cost
    quote: Quote | None
    value: Decimal | None

    @property
    def gain(self) -> Decimal | None:
        if self.cost is None or self.value is None:
            return None
        return self.value - self.cost

    @property
    def gain_pct(self) -> Decimal | None:
        g = self.gain
        return None if g is None or not self.cost else g / self.cost


def build_positions(
    lots: Iterable[OpenLot],
    instruments: Mapping[str, InstrumentInfo],
    quotes: Mapping[str, Quote],
) -> list[Position]:
    grouped: dict[tuple[str, str], list[OpenLot]] = defaultdict(list)
    for lot in lots:
        if lot.units > 0:
            grouped[(lot.instrument_id, lot.platform)].append(lot)
    out = []
    for (iid, platform), group in grouped.items():
        units = sum((lot.units for lot in group), ZERO)
        costs = [lot.cost for lot in group]
        cost = None if any(c is None for c in costs) else sum(costs, ZERO)
        quote = quotes.get(iid)
        value = (units * quote.price).quantize(EUR_Q) if quote else None
        out.append(Position(instruments[iid], platform, units, cost, quote, value))
    return sorted(out, key=lambda p: -(p.value or ZERO))


@dataclass(frozen=True)
class BucketTarget:
    weight: Decimal
    band: Decimal


@dataclass(frozen=True)
class AllocationRow:
    bucket: str
    value: Decimal
    weight: Decimal
    target: Decimal
    band: Decimal

    @property
    def drift(self) -> Decimal:
        return self.weight - self.target

    @property
    def out_of_band(self) -> bool:
        return abs(self.drift) > self.band

    def gap_eur(self, base: Decimal) -> Decimal:
        """EUR needed to reach target (positive = underweight)."""
        return (self.target * base - self.value).quantize(EUR_Q)


@dataclass(frozen=True)
class Allocation:
    rows: list[AllocationRow]
    base: Decimal  # net worth: positions + cash


def allocation(
    positions: Sequence[Position],
    cash: Decimal,
    targets: Mapping[str, BucketTarget],
    cash_bucket: str = "Cash",
) -> Allocation:
    by_bucket: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for p in positions:
        if p.value is not None:
            by_bucket[p.instrument.bucket] += p.value
    by_bucket[cash_bucket] += cash
    base = sum(by_bucket.values(), ZERO)
    buckets = list(targets) + [b for b in by_bucket if b not in targets]
    rows = []
    for b in buckets:
        t = targets.get(b, BucketTarget(ZERO, ZERO))
        value = by_bucket.get(b, ZERO)
        if value == 0 and t.weight == 0:
            continue
        rows.append(AllocationRow(b, value, value / base if base else ZERO, t.weight, t.band))
    return Allocation(rows, base)


@dataclass(frozen=True)
class TerSummary:
    weighted_ter: Decimal | None  # over positions with known TER
    annual_cost: Decimal
    covered_value: Decimal
    missing: list[str]  # instrument ids with unknown TER


def ter_summary(positions: Sequence[Position]) -> TerSummary:
    covered = ZERO
    cost = ZERO
    missing = []
    for p in positions:
        if p.value is None:
            continue
        if p.instrument.ter is None:
            missing.append(p.instrument.id)
            continue
        covered += p.value
        cost += p.value * p.instrument.ter
    return TerSummary(
        cost / covered if covered else None, cost.quantize(EUR_Q), covered, sorted(set(missing))
    )


@dataclass(frozen=True)
class Overlap:
    instrument: str
    overlaps_with: list[str]
    reason: str


def active_overlaps(positions: Sequence[Position], rules: Iterable[Overlap]) -> list[Overlap]:
    held = {p.instrument.id for p in positions if p.units > 0}
    out = []
    for r in rules:
        others = [o for o in r.overlaps_with if o in held]
        if r.instrument in held and others:
            out.append(Overlap(r.instrument, others, r.reason))
    return out


def allocate_contribution(
    alloc: Allocation, amount: Decimal, eligible: Iterable[str] | None = None
) -> dict[str, Decimal]:
    """Split a new contribution across underweight buckets without selling (flows-only rebalance).

    Fills the buckets with the largest EUR gap first, targeting the post-contribution base.
    """
    eligible = set(eligible) if eligible is not None else {r.bucket for r in alloc.rows}
    new_base = alloc.base + amount
    gaps = {
        r.bucket: max(r.target * new_base - r.value, ZERO)
        for r in alloc.rows
        if r.bucket in eligible
    }
    total_gap = sum(gaps.values(), ZERO)
    if total_gap == 0:
        return {}
    if total_gap <= amount:
        return {b: g.quantize(EUR_Q) for b, g in gaps.items() if g > 0}
    # Not enough to close all gaps: distribute proportionally to the gaps.
    return {b: (amount * g / total_gap).quantize(EUR_Q) for b, g in gaps.items() if g > 0}
