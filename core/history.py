"""Rebuild daily portfolio value and external flows from unit events and price history."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import pandas as pd


@dataclass(frozen=True)
class UnitEvent:
    on: date
    instrument_id: str
    units: Decimal  # + received, - delivered
    flow: Decimal  # external money: + contribution, - withdrawal, 0 for traspasos/rewards


def daily_series(
    events: Iterable[UnitEvent], prices: pd.DataFrame, end: date
) -> tuple[pd.Series, pd.Series, pd.DataFrame]:
    """Return (value, flows, value_by_instrument) on a calendar-day index.

    ``prices``: DataFrame indexed by date, one column per instrument (gaps allowed; they are
    forward-filled, e.g. fund NAVs over weekends). Units without any price yet are valued at 0.
    """
    events = list(events)
    if not events:
        empty = pd.Series(dtype=float)
        return empty, empty, pd.DataFrame()
    start = min(e.on for e in events)
    idx = pd.date_range(start, end, freq="D")

    units = pd.DataFrame(0.0, index=idx, columns=sorted({e.instrument_id for e in events}))
    flows = pd.Series(0.0, index=idx)
    for e in events:
        ts = pd.Timestamp(e.on)
        units.loc[ts, e.instrument_id] += float(e.units)
        flows.loc[ts] += float(e.flow)
    units = units.cumsum()

    px = prices.copy()
    px.index = pd.to_datetime(px.index)
    px = px.reindex(px.index.union(idx)).sort_index().ffill().reindex(idx)
    px = px.reindex(columns=units.columns)
    by_instrument = (units * px).fillna(0.0)
    return by_instrument.sum(axis=1), flows, by_instrument
