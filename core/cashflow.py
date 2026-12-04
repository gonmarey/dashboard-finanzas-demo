"""Cash-flow analytics on categorised transactions. Pure functions (pandas in, pandas out).

Conventions:
- ``amount`` < 0 is an outflow. Expense categories are NET (refunds and Bizum received reduce
  them); uncategorised movements count as expenses ("Sin categorizar") until reviewed.
- Internal movements (own transfers, card settlement) and investment contributions are neither
  income nor expense, so the card settlement is never double counted with the card purchases.
- Savings = income − expenses; savings rate = savings / income.
- ``amount`` is what counts for the user: their share of a payment made for others, or the
  payment net of the reimbursements linked to it (those are dropped here).
- Card safety net: if a card cycle has no imported card movements, its settlement (paid from
  the synced account the following month) counts as "Tarjeta (sin detallar)" in the cycle
  month, so the savings rate is never inflated by a missing card statement. Provisional card
  movements (logged at payment time, column ``provisional``) do not make a cycle detailed:
  they only cover part of it, so the settlement counts minus what they already show.
"""

import re
from dataclasses import dataclass

import pandas as pd

UNCATEGORIZED = "Sin categorizar"
PAYROLL, EXTRA_PAY, BONUS = "Nómina", "Paga extra", "Bonus"
EXTRA_PAY_MONTHS = (6, 12)
EXTRA_PAY_THRESHOLD = 1.5  # payroll above 1.5x the usual one in Jun/Dec contains the extra pay
CARD_SETTLEMENT = "Pago de tarjeta"
CARD_UNDETAILED = "Tarjeta (sin detallar)"


def prepare(
    tx: pd.DataFrame,
    kinds: dict[str, str],
    groups: dict[str, str | None],
    card_accounts: set[str] | frozenset[str] = frozenset(),
    bonus_patterns: tuple[str, ...] | list[str] = (),
) -> pd.DataFrame:
    """Add month/kind/group columns. ``tx`` needs: date, amount (float), category
    (``account`` for the card safety net, ``description`` to tell the bonus from payroll)."""
    df = tx.copy()
    if "reimburses" in df:  # paid back an expense: already netted there, not income
        df = df[df["reimburses"].isna()]
    df["date"] = pd.to_datetime(df["date"])
    df["month"] = df["date"].dt.to_period("M")
    df["category"] = df["category"].fillna(UNCATEGORIZED)
    if bonus_patterns and "description" in df:  # the bonus is paid like payroll
        text = df["description"].astype(str).str.lower()
        is_bonus = pd.Series(False, index=df.index)
        for pattern in bonus_patterns:
            is_bonus |= text.str.contains(pattern.lower(), regex=False)
        df.loc[(df["category"] == PAYROLL) & is_bonus, "category"] = BONUS
    if card_accounts and "account" in df:
        df = card_safety_net(df, card_accounts)
    df["kind"] = df["category"].map(kinds).fillna("expense")
    df.loc[df["category"] == CARD_UNDETAILED, "kind"] = "expense"
    df.loc[df["category"].isin([BONUS, EXTRA_PAY]), "kind"] = "income"
    df["group"] = df["category"].map(groups).fillna(UNCATEGORIZED)
    return split_extra_pay(df)


def card_safety_net(df: pd.DataFrame, card_accounts) -> pd.DataFrame:
    """Settlements whose cycle (the previous month) has no card statement become an expense,
    net of the provisional card movements already registered for that cycle."""
    card = df["account"].isin(card_accounts)
    provisional = (
        df["provisional"].fillna(False).astype(bool)
        if "provisional" in df
        else pd.Series(False, index=df.index)
    )
    detailed = set(df.loc[card & ~provisional, "month"])
    logged = df[card & provisional].groupby("month")["amount"].sum()
    first_month = df["month"].min()
    for idx, row in df[df["category"] == CARD_SETTLEMENT].iterrows():
        cycle = row["month"] - 1
        if cycle >= first_month and cycle not in detailed:
            rest = min(row["amount"] - logged.get(cycle, 0.0), 0.0)  # both negative
            df.loc[idx, ["category", "month", "amount"]] = [CARD_UNDETAILED, cycle, rest]
            df.loc[idx, "date"] = cycle.end_time.normalize()
    return df


def undetailed_card_months(df: pd.DataFrame) -> list[pd.Period]:
    return sorted(set(df.loc[df["category"] == CARD_UNDETAILED, "month"]))


def split_extra_pay(df: pd.DataFrame) -> pd.DataFrame:
    """Split Jun/Dec payroll into regular payroll + extra pay (both arrive in one transfer)."""
    pay = df[df["category"] == PAYROLL]
    if pay.empty:
        return df
    regular = pay[~pay["month"].dt.month.isin(EXTRA_PAY_MONTHS)]["amount"]
    usual = float(regular.median()) if len(regular) else None
    if not usual:
        return df
    extra_rows = []
    for idx, row in pay.iterrows():
        if row["month"].month in EXTRA_PAY_MONTHS and row["amount"] > EXTRA_PAY_THRESHOLD * usual:
            extra = row.copy()
            extra["amount"] = row["amount"] - usual
            extra["category"] = EXTRA_PAY
            df.loc[idx, "amount"] = usual
            extra_rows.append(extra)
    return pd.concat([df, pd.DataFrame(extra_rows)], ignore_index=True) if extra_rows else df


def monthly(df: pd.DataFrame, contributions: pd.Series | None = None) -> pd.DataFrame:
    """One row per month: income breakdown, expenses, savings, rate and investment contributions."""
    if df.empty:
        return pd.DataFrame()
    income = df[df["kind"] == "income"].pivot_table(
        index="month", columns="category", values="amount", aggfunc="sum", fill_value=0.0
    )
    expenses = -df[df["kind"] == "expense"].groupby("month")["amount"].sum()
    months = pd.period_range(df["month"].min(), df["month"].max(), freq="M")
    out = pd.DataFrame(index=months)
    for col in income.columns:
        out[col] = income[col]
    out = out.fillna(0.0)
    out["Ingresos"] = income.sum(axis=1).reindex(months, fill_value=0.0)
    out["Gastos"] = expenses.reindex(months, fill_value=0.0)
    out["Ahorro"] = out["Ingresos"] - out["Gastos"]
    out["Tasa de ahorro"] = (out["Ahorro"] / out["Ingresos"]).where(out["Ingresos"] > 0)
    out["Aportado a inversión"] = (
        contributions.reindex(months, fill_value=0.0) if contributions is not None else 0.0
    )
    out["Bonus en el mes"] = out.get(BONUS, 0.0) > 0
    out["Paga extra en el mes"] = out.get(EXTRA_PAY, 0.0) > 0
    return out


def period_rate(
    summary: pd.DataFrame, months: int = 12, exclude_bonus: bool = False
) -> float | None:
    """Savings rate over the last ``months`` rows (fewer if history is shorter)."""
    window = summary.tail(months)
    income = window["Ingresos"].sum()
    expenses = window["Gastos"].sum()
    if exclude_bonus and BONUS in window:
        income -= window[BONUS].sum()
    return None if income <= 0 else float((income - expenses) / income)


def rolling_rate(summary: pd.DataFrame, months: int = 12) -> pd.Series:
    inc = summary["Ingresos"].rolling(months, min_periods=1).sum()
    exp = summary["Gastos"].rolling(months, min_periods=1).sum()
    return ((inc - exp) / inc).where(inc > 0)


def expenses_by_group(df: pd.DataFrame, month: pd.Period, avg_months: int = 6) -> pd.DataFrame:
    """Net expenses per group in ``month`` vs the average of the previous ``avg_months``."""
    exp = df[df["kind"] == "expense"]
    by = -exp.pivot_table(
        index="month", columns="group", values="amount", aggfunc="sum", fill_value=0.0
    )
    prev = by[(by.index < month) & (by.index >= month - avg_months)]
    current = by.loc[month] if month in by.index else pd.Series(0.0, index=by.columns)
    out = pd.DataFrame({"Mes": current, f"Media {avg_months}m": prev.mean() if len(prev) else 0.0})
    out["Diferencia"] = out["Mes"] - out[f"Media {avg_months}m"]
    return out.sort_values("Mes", ascending=False)


def last_closed_month(today: pd.Timestamp) -> pd.Period:
    """The previous calendar month (the current one is still incomplete)."""
    return today.to_period("M") - 1


KIND_VIEWS = {
    "Gastos": ("expense",),
    "Ingresos": ("income",),
    "No computable": ("internal", "investment"),
}


def breakdown(df: pd.DataFrame, month: pd.Period, view: str) -> pd.DataFrame:
    """Per-group totals for one month and view (Gastos / Ingresos / No computable).

    Expenses are grouped by the user's expense groups and shown as positive net amounts;
    income and non-computable movements are grouped by category (absolute amounts).
    Returns columns: name, amount, count, share (of the positive total), sorted by amount.
    """
    sel = df[(df["month"] == month) & (df["kind"].isin(KIND_VIEWS[view]))]
    if sel.empty:
        return pd.DataFrame(columns=["name", "amount", "count", "share"])
    key = "group" if view == "Gastos" else "category"
    sign = -1.0 if view == "Gastos" else 1.0
    out = sel.groupby(key).agg(amount=("amount", "sum"), count=("amount", "size")).reset_index()
    out["amount"] = out["amount"] * sign if view != "No computable" else out["amount"].abs()
    out = out.rename(columns={key: "name"}).sort_values("amount", ascending=False)
    positive = out.loc[out["amount"] > 0, "amount"].sum()
    out["share"] = out["amount"] / positive if positive else 0.0
    return out.reset_index(drop=True)


# --- fixed vs variable expenses -----------------------------------------------------------

FIXED_MIN_MONTHS = 3  # a charge repeated in 3+ months with a stable amount is a fixed cost
FIXED_TOLERANCE = 0.10  # ±10% around its usual amount (a fee, not a habit)
FIXED_MAX_PER_MONTH = 1.3  # about one charge a month
FIXED_STABLE_SHARE = 0.75  # ...for at least 75% of its charges
FIXED_WINDOW = 12  # months used for the monthly equivalent (annual bills spread over 12)


@dataclass(frozen=True)
class FixedItem:
    label: str  # category for fixed categories, the merchant for recurring charges
    category: str
    monthly: float  # average per month over the window (annual bills spread)
    months: int  # months with a charge in the window
    last: pd.Timestamp


@dataclass(frozen=True)
class FixedView:
    by_month: pd.DataFrame  # index month; columns fixed, variable
    items: list[FixedItem]
    fixed_avg: float  # €/month, last closed months
    variable_avg: float
    window: int  # closed months the averages cover


def fixed_vs_variable(
    df: pd.DataFrame,
    fixed_categories: set[str] | frozenset[str],
    today: pd.Timestamp | None = None,
    window: int = FIXED_WINDOW,
    variable_categories: set[str] | frozenset[str] = frozenset(),
) -> FixedView:
    """Split expenses into fixed (bills, insurance, monthly fees) and variable.

    ``df``: prepared transactions (month, kind, category, amount, description). Fixed = the
    categories marked ``fixed`` plus any merchant charged about once a month in
    ``FIXED_MIN_MONTHS``+ months with an almost identical amount (gym fee, subscriptions).
    Averages use the last ``window`` closed months (fewer if the history is shorter), so a
    yearly insurance counts as 1/12 per month.
    """
    from core.categorize import merchant_key

    today = today or pd.Timestamp.today()
    closed = last_closed_month(today)
    exp = df[(df["kind"] == "expense") & (df["category"] != CARD_UNDETAILED)].copy()
    empty = FixedView(pd.DataFrame(columns=["fixed", "variable"]), [], 0.0, 0.0, 0)
    if exp.empty:
        return empty
    first = df["month"].min()
    months = [m for m in pd.period_range(closed - (window - 1), closed, freq="M") if m >= first]
    exp["key"] = exp["description"].astype(str).map(merchant_key)
    charges = exp[
        (exp["amount"] < 0)
        & exp["month"].isin(months)
        & ~exp["category"].isin(variable_categories)  # e.g. the hairdresser: not a fixed cost
    ]
    recurring = set()
    for key, g in charges.groupby("key"):
        n_months = g["month"].nunique()
        if not key or n_months < FIXED_MIN_MONTHS or len(g) / n_months > FIXED_MAX_PER_MONTH:
            continue
        usual = g["amount"].abs().median()
        stable = ((g["amount"].abs() - usual).abs() <= FIXED_TOLERANCE * usual).mean()
        if stable >= FIXED_STABLE_SHARE:
            recurring.add(key)
    exp["fixed"] = exp["category"].isin(fixed_categories) | (
        exp["key"].isin(recurring) & ~exp["category"].isin(variable_categories)
    )

    shown = sorted(set(months[-6:]) | ({today.to_period("M")} & set(exp["month"])))
    total = -exp.groupby("month")["amount"].sum()
    fixed = -exp[exp["fixed"]].groupby("month")["amount"].sum()
    by_month = pd.DataFrame(
        {
            "fixed": fixed.reindex(shown, fill_value=0.0),
            "total": total.reindex(shown, fill_value=0.0),
        }
    )
    by_month["variable"] = (by_month["total"] - by_month["fixed"]).clip(lower=0.0)

    n = max(len(months), 1)
    in_window = exp[exp["month"].isin(months)]
    fixed_rows = in_window[in_window["fixed"]].copy()
    fixed_rows["label"] = fixed_rows.apply(
        lambda r: r["category"] if r["category"] in fixed_categories else _label(r["description"]),
        axis=1,
    )
    fixed_rows["group"] = fixed_rows.apply(
        lambda r: r["category"] if r["category"] in fixed_categories else r["key"], axis=1
    )
    items = [
        FixedItem(
            label=str(g.sort_values("date")["label"].iloc[-1]),
            category=str(g["category"].mode().iloc[0]),
            monthly=float(-g["amount"].sum() / n),
            months=int(g["month"].nunique()),
            last=pd.Timestamp(g["date"].max()),
        )
        for _, g in fixed_rows.groupby("group")
    ]
    items = sorted((i for i in items if i.monthly > 0.5), key=lambda i: -i.monthly)
    fixed_total = float(-fixed_rows["amount"].sum())
    total_window = float(-in_window["amount"].sum())
    return FixedView(
        by_month[["fixed", "variable"]],
        items,
        fixed_total / n,
        max(total_window - fixed_total, 0.0) / n,
        len(months),
    )


def _label(description: str) -> str:
    """'Recibo Gimnasio Ejemplo, S.a., Concepto: Cuota' → 'Gimnasio Ejemplo'."""
    text = re.split(r",|\s+concepto\b|\s+n[ºo]\s", str(description), flags=re.I)[0]
    text = re.sub(r"^recibo\s+", "", text.strip(), flags=re.I)
    return " ".join(text.split())[:48] or str(description)[:48]
