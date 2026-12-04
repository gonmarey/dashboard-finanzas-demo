"""Display names, icons and palette slots shared by the page's snapshot (jobs.export_mobile)."""

import re

import pandas as pd

from core.config import load_categories

BUCKET_LABELS = {
    "Equity": "Renta variable",
    "Bonds": "Renta fija",
    "RealEstate": "Inmobiliario",
    "Cash": "Liquidez",
}
MONTHS_ES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]

# Names that only exist in the analyses (derived from real categories).
_DERIVED = {
    "Paga extra": ("payments", 1),
    "Bonus": ("workspace_premium", 2),
    "Tarjeta (sin detallar)": ("credit_card", None),
    "Sin categorizar": ("help", None),
}


def _maps() -> tuple[dict[str, int], dict[str, str]]:
    """Palette slot and icon per category/group name, from config/categories.yaml. Colours
    follow the entity, never its rank: each group has a fixed slot of the page's palette."""
    cfg = load_categories()
    slots = {g.name: g.slot for g in cfg.groups if g.slot is not None}
    slots |= {c.name: c.slot for c in cfg.categories if c.slot is not None}
    icons = {g.name: g.icon for g in cfg.groups} | {c.name: c.icon for c in cfg.categories}
    for name, (icon_, slot) in _DERIVED.items():
        icons[name] = icon_
        if slot is not None:
            slots[name] = slot
    return slots, icons


SLOTS, ICONS = _maps()
_NOISE = re.compile(r"\b(Fondo|Fund|UCITS|ETF|Acc|EUR)\b", re.I)


def icon_name(name: str) -> str:
    return ICONS.get(name) or "label"


def month_label(p: pd.Period) -> str:
    return f"{MONTHS_ES[p.month - 1]} {str(p.year)[2:]}"


def short(name: str) -> str:
    """'Fondo Ejemplo Renta Variable Global Acc EUR' → 'Ejemplo Renta Variable Global'."""
    return " ".join(_NOISE.sub("", name).split())
