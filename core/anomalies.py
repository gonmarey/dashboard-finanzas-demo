"""Detect movements worth a second look. Pure functions (DataFrame in, findings out).

Only recent movements raise alerts (older history is context), and each finding has a stable
key so the user's "seen"/"resolved" decision survives re-detection.
"""

from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd

from core.categorize import dedupe_key, is_bizum, merchant_key

RECENT_DAYS = 60
UNUSUAL_FACTOR = 3.0
UNUSUAL_MIN_EUR = 150.0
UNUSUAL_MIN_HISTORY = 5
NEW_MERCHANT_MIN_EUR = 300.0
UNKNOWN_INCOME_MIN_EUR = 100.0


@dataclass(frozen=True)
class Finding:
    key: str
    kind: str  # duplicate | unusual | new_merchant | unknown_income
    message: str
    transaction_ids: tuple[int, ...]


def _eur(x: float) -> str:
    return f"{abs(x):,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")


def detect(tx: pd.DataFrame, kinds: dict[str, str], today: date | None = None) -> list[Finding]:
    """``tx`` columns: id, date, account, amount (float), description, category."""
    if tx.empty:
        return []
    today = today or date.today()
    df = tx.copy()
    df["date"] = pd.to_datetime(df["date"]).dt.date
    df["kind"] = df["category"].map(kinds).fillna("expense")
    df["dkey"] = df["description"].map(dedupe_key)
    df["merchant"] = df["description"].map(merchant_key)
    recent = df[df["date"] >= today - timedelta(days=RECENT_DAYS)]
    out: list[Finding] = []

    # 1) possible duplicates: two equal expenses at the same place on the same day (the same
    #    amount another day is usually a real repeat purchase: coffee, metro, parking). Bizums
    #    are left out: paying several friends the same amount the same day is normal.
    seen_pairs: set[tuple[int, int]] = set()
    spent = recent[(recent["amount"] < 0) & ~recent["description"].map(is_bizum)]  # Bizums: never
    for (_acc, _amt, _k, _day), grp in spent.groupby(["account", "amount", "dkey", "date"]):
        rows = grp.sort_values("id").to_dict("records")
        for i, a in enumerate(rows):
            for b in rows[i + 1 :]:
                pair = (int(a["id"]), int(b["id"]))
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    out.append(
                        Finding(
                            f"duplicate:{pair[0]}:{pair[1]}",
                            "duplicate",
                            f"Posible duplicado: «{a['description'][:50]}» "
                            f"{_eur(a['amount'])} dos veces el {a['date']:%d/%m}.",
                            pair,
                        )
                    )

    # 2) unusual amount for its category (vs that category's own history); not for Bizums
    expenses = df[(df["kind"] == "expense") & (df["amount"] < 0) & df["category"].notna()]
    candidates = recent[(recent["kind"] == "expense") & (recent["amount"] < 0)]
    for _, t in candidates[~candidates["description"].map(is_bizum)].iterrows():
        hist = expenses[(expenses["category"] == t["category"]) & (expenses["id"] != t["id"])]
        if len(hist) < UNUSUAL_MIN_HISTORY:
            continue
        typical = float(hist["amount"].abs().median())
        if abs(t["amount"]) >= max(UNUSUAL_FACTOR * typical, UNUSUAL_MIN_EUR):
            out.append(
                Finding(
                    f"unusual:{int(t['id'])}",
                    "unusual",
                    f"Importe inusual en {t['category']}: {_eur(t['amount'])} "
                    f"(«{t['description'][:40]}»), lo habitual ronda {_eur(typical)}.",
                    (int(t["id"]),),
                )
            )

    # 3) first time at a merchant with a large charge (one alert per movement at most)
    flagged = {i for f in out if f.kind == "unusual" for i in f.transaction_ids}
    first_seen = df.sort_values("date").drop_duplicates("merchant", keep="first")
    for _, t in first_seen[first_seen["id"].isin(recent["id"])].iterrows():
        if int(t["id"]) in flagged:
            continue
        if t["kind"] == "expense" and t["amount"] <= -NEW_MERCHANT_MIN_EUR:
            out.append(
                Finding(
                    f"new_merchant:{int(t['id'])}",
                    "new_merchant",
                    f"Primer cargo de «{t['description'][:50]}»: {_eur(t['amount'])}.",
                    (int(t["id"]),),
                )
            )

    # 4) sizeable income nobody has identified yet
    unknown = recent[(recent["amount"] >= UNKNOWN_INCOME_MIN_EUR) & recent["category"].isna()]
    for _, t in unknown.iterrows():
        out.append(
            Finding(
                f"unknown_income:{int(t['id'])}",
                "unknown_income",
                f"Ingreso sin identificar: {_eur(t['amount'])} («{t['description'][:50]}»).",
                (int(t["id"]),),
            )
        )
    return out
