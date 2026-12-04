"""Export an aggregated snapshot for the mobile dashboard (claude.ai Artifact).

Usage: uv run python -m jobs.export_mobile   → <data dir>/mobile/snapshot.json

Privacy: totals, percentages, category totals, fund names and tax lots, plus the last
months of movements with ANONYMISED descriptions: transfers lose every person name and
their free text; a Bizum keeps the other person's name and its concept (at the user's
request: the artifact is private to them); merchants and bill issuers (businesses) are
kept. Never IBANs, card or account numbers, or transfer counterparties.
"""

import json
import logging
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

import pandas as pd
from sqlalchemy import select

from app.labels import BUCKET_LABELS, SLOTS, icon_name, month_label, short
from core import cashflow as cf
from core.analytics import build_view
from core.categorize import OWN_TRANSFER
from core.config import load_accounts, load_categories, load_targets, load_tax
from core.db import cashflow_repo, repo, tax_repo
from core.db.models import (
    Account,
    Balance,
    BankConsent,
    ImportBatch,
    JobRun,
    OtherIncome,
    Transaction,
)
from core.db.session import session_scope
from core.paths import data_dir
from jobs import apply_mobile_edits
from jobs.common import job_run

log = logging.getLogger("export_mobile")
OUT = data_dir() / "mobile" / "snapshot.json"
PERIODS = {"1M": "1 mes", "YTD": "Este año", "1A": "12 meses", "Inicio": "Desde inicio"}
SUMMARY_MONTHS = 6  # months shown in Resumen: their movements are all exported
MAX_MOVEMENTS = 900
_PERSON_FLOW = re.compile(r"^\s*(bizum|transferencia|transfer)", re.I)
_CUT = re.compile(
    r",|\s+concepto\b|\s+ref\.|\s+referencia\b|\s+n[ºo]\s|\s+fecha\b|\s+contrato\b", re.I
)
_NOISE = re.compile(r"\b\d{4,}\S*|\bpan:\S*|\*+", re.I)


DAILY_DAYS = 400  # daily growth points on the phone (1D … 1A ranges)


_BIZUM = re.compile(
    r"^\s*bizum\s+(?:a\s+favor\s+de|de)\s+(?P<who>.*?)\s*(?:\bconcepto\b\s*:?|:|$)"
    r"(?P<concept>.*)$",
    re.I,
)
_LOWER_WORDS = {"de", "del", "la", "las", "los", "y"}


# frequent first names that can be a second given name:
# "Carlos Maria Ruiz Suarez" → the first surname is the 3rd word
_GIVEN = {
    "alberto",
    "alejandro",
    "ana",
    "angel",
    "antonio",
    "carlos",
    "carmen",
    "cristina",
    "elena",
    "fernando",
    "francisco",
    "ignacio",
    "isabel",
    "javier",
    "jose",
    "juan",
    "laura",
    "lucia",
    "luis",
    "manuel",
    "maria",
    "miguel",
    "pablo",
    "pedro",
    "pilar",
    "rosa",
    "sara",
    "teresa",
}


def _first_and_surname(name: str) -> str:
    """ "Carlos Maria Ruiz Suarez" → "Carlos Ruiz"; "Maria de la Fuente Gil" → "Maria de la
    Fuente" (first given name and first surname, with its particles)."""
    words = name.lower().split()
    if len(words) <= 2:
        rest = words[1:]
    else:
        i = 2 if len(words) >= 4 and words[1] in _GIVEN else 1
        j = i
        while j < len(words) - 1 and words[j] in _LOWER_WORDS:
            j += 1
        # "Ruiz de Alda Mendez": a "de …" right after it is part of the first surname only
        # when another surname still follows ("Garcia de Leon" is two surnames)
        k = j + 1
        while k < len(words) and words[k] in _LOWER_WORDS:
            k += 1
        if k > j + 1 and k < len(words) - 1:
            j = k
        rest = words[i : j + 1]
    return " ".join(
        w if w in _LOWER_WORDS else w[:1].upper() + w[1:] for w in [words[0], *rest] if w
    )


def _bizum(text: str, amount: float) -> str:
    """ "Bizum a/de <persona> · <concepto>" (the concept the sender wrote, if any)."""
    m = _BIZUM.match(text)
    who = _first_and_surname(m["who"])[:40] if m else ""
    concept = re.sub(r"(?i)^\s*concepto:?\s*", "", m["concept"] if m else "").strip(" .:")
    if concept.lower() in ("sin concepto", "sin"):
        concept = ""
    label = (
        ("Bizum a " if amount < 0 else "Bizum de ") + who
        if who
        else ("Bizum enviado" if amount < 0 else "Bizum recibido")
    )
    concept = (concept[:1].upper() + concept[1:])[:40]
    return f"{label} · {concept}" if concept else label


def anonymise(description: str, category: str | None, amount: float) -> str:
    """Business names stay; anything that can name a person or an address becomes generic."""
    text = " ".join(str(description).split())
    low = text.lower()
    if category == OWN_TRANSFER:
        return (
            "Transferencia a cuenta propia" if amount < 0 else "Transferencia desde cuenta propia"
        )
    if _PERSON_FLOW.match(text):
        if low.startswith("bizum"):
            return _bizum(text, amount)
        return "Transferencia enviada" if amount < 0 else "Transferencia recibida"
    if "cdad. prop" in low or "comunidad de propietarios" in low:
        return "Recibo comunidad de propietarios"  # the community name is the street address
    text = _CUT.split(text)[0]
    text = _NOISE.sub(" ", text)
    return " ".join(text.split())[:60] or "Movimiento"


def movements(raw: pd.DataFrame, kinds: dict, groups: dict) -> list[dict]:
    if raw.empty:
        return []
    since = (pd.Timestamp.today().to_period("M") - (SUMMARY_MONTHS - 1)).start_time.date()
    # the last months, plus anything older still waiting for review (so it can be done on the phone)
    keep = (pd.to_datetime(raw["date"]).dt.date >= since) | raw["needs_review"] | ~raw["reviewed"]
    recent = raw[keep].sort_values(["date", "id"], ascending=[False, False]).head(MAX_MOVEMENTS)
    out = []
    for _, t in recent.iterrows():
        raw_cat = None if pd.isna(t["category"]) else t["category"]
        category = raw_cat or "Sin categorizar"
        group = groups.get(category)
        out.append(
            {
                "id": int(t["id"]),
                "d": pd.Timestamp(t["date"]).date().isoformat(),
                "amt": _f(t["amount"]),
                "bank": _f(t["bank_amount"]),
                "of": None if pd.isna(t["reimburses"]) else int(t["reimburses"]),
                "mine": not pd.isna(t["my_amount"]),
                "desc": anonymise(t["description"], raw_cat, float(t["amount"])),
                "cat": category,
                "kind": kinds.get(category, "expense"),
                "slot": SLOTS.get(group) if group else SLOTS.get(category),
                "icon": icon_name(category),
                "acc": _account_label(t),
                "new": not bool(t["reviewed"]),
                "review": bool(t["needs_review"]),
            }
        )
    return out


ESTIMATED_MIN = Decimal(100)


def net_worth_months(v) -> list[dict]:
    """Net worth at the close of each month (the last day), comparable month to month, plus
    today's. Investments: their market value that day. Cash: each account's balance that day,
    rebuilt from its movements back from the next known balance; an account without movements
    keeps its last known balance (its first one before that: a month where that carried-back
    money is ESTIMATED_MIN or more is 'estimated').

    Starts at the close of the month before the first cash movement on record (before it the
    current account can't be rebuilt)."""
    with session_scope() as s:
        accounts = {a.id: a.name for a in s.scalars(select(Account))}
        cash_ids = {i for i, n in accounts.items() if n in {c.name for c in v.cash}}
        bals: dict[int, list[tuple[date, Decimal]]] = {i: [] for i in cash_ids}
        for b in s.scalars(select(Balance).where(Balance.account_id.in_(cash_ids))):
            bals[b.account_id].append((b.as_of, Decimal(b.amount)))
        txs: dict[int, list[tuple[date, Decimal]]] = {i: [] for i in cash_ids}
        for t in s.scalars(select(Transaction).where(Transaction.account_id.in_(cash_ids))):
            txs[t.account_id].append((t.booked_on, Decimal(t.amount)))
    firsts = [min(d for d, _ in rows) for rows in txs.values() if rows]
    if not firsts or not len(v.values):
        return []
    start = pd.Period(min(firsts), "M") - 1
    this_month = pd.Timestamp.today().to_period("M")
    values = v.values.sort_index()

    def cash_on(day: date) -> tuple[Decimal, bool]:
        total, guessed = Decimal(0), Decimal(0)
        for i in cash_ids:
            known = sorted(bals[i])
            if not known:
                continue
            after = [(d, a) for d, a in known if d >= day]
            before = [(d, a) for d, a in known if d <= day]
            if txs[i] and after:  # rebuilt from the next balance and the movements in between
                anchor, amount = after[0]
                total += amount - sum((a for d, a in txs[i] if day < d <= anchor), Decimal(0))
            elif before:
                total += before[-1][1]
            else:
                total += known[0][1]
                guessed += abs(known[0][1])
        return total, guessed >= ESTIMATED_MIN

    out = []
    p = start
    while p < this_month:
        day = p.end_time.date()
        upto = values[values.index <= pd.Timestamp(day)]
        invested = float(upto.iloc[-1]) if len(upto) else 0.0
        cash, estimated = cash_on(day)
        out.append(
            {
                "key": str(p),
                "label": month_label(p),
                "d": day.isoformat(),
                "total": _f(invested + float(cash)),
                "invested": _f(invested),
                "cash": _f(cash),
                "estimated": estimated,
            }
        )
        p += 1
    out.append(
        {
            "key": str(this_month),
            "label": month_label(this_month),
            "d": date.today().isoformat(),
            "total": _f(v.net_worth),
            "invested": _f(v.invested_value),
            "cash": _f(v.cash_total),
            "estimated": False,
            "in_progress": True,
        }
    )
    return out


def _account_label(t) -> str:
    if str(t["account"]) not in cashflow_repo.card_accounts():
        return "Cuenta"
    if t.get("origin") == cashflow_repo.WALLET:
        return "Tarjeta · pendiente de extracto"
    if t.get("origin") == cashflow_repo.CARD_HOLD:
        return "Tarjeta · retención"
    if t.get("origin") == cashflow_repo.RECEIPT_EMAIL:
        return "Tarjeta · recibo por email"
    return "Tarjeta"


def tax_section(v) -> dict:
    """Latent gains, FIFO lots for the on-device redemption simulator and the Renta summary."""
    cfg = load_tax()
    year = date.today().year
    with session_scope() as s:
        gp = tax_repo.gp_for_year(s, year)
        rcm = tax_repo.rcm_for_year(s, year)
        realized = [r for r in tax_repo.realized(s) if r.year == year]
        lots = {p.instrument.id: repo.open_lots(s, p.instrument.id) for p in v.positions}
    return {
        "year": year,
        "brackets": [{"up_to": _f(b.up_to), "rate": _f(b.rate)} for b in cfg.savings_base_brackets],
        "cross_limit": _f(cfg.cross_compensation_limit),
        "gp_ytd": _f(gp),
        "rcm": {k: _f(val) for k, val in rcm.items()},
        "realized": [
            {
                "d": r.sold_on.isoformat(),
                "name": short(r.name),
                "proceeds": _f(r.proceeds),
                "gain": _f(r.gain),
                "deferred": bool(r.blocked_by),
            }
            for r in realized
        ],
        "positions": [
            {
                "id": p.instrument.id,
                "name": short(p.instrument.name),
                "transferable": p.instrument.transferable,
                "type": p.instrument.type,
                "price": _f(p.quote.price) if p.quote else None,
                "value": _f(p.value),
                "cost": _f(p.cost),
                "gain": _f(p.gain),
                "gain_pct": _f(p.gain_pct),
                "lots": [
                    {"d": lot.acquired_on.isoformat(), "u": float(lot.units), "c": _f(lot.cost)}
                    for lot in sorted(
                        lots[p.instrument.id], key=lambda x: (x.acquired_on, str(x.id))
                    )
                ],
            }
            for p in v.positions
        ],
        "other_income": other_income(),
    }


def other_income() -> list[dict]:
    """Income to declare that no account shows (kept by hand), newest first, last 3 years."""
    since = date(date.today().year - 2, 1, 1)
    with session_scope() as s:
        rows = s.scalars(
            select(OtherIncome)
            .where(OtherIncome.received_on >= since)
            .order_by(OtherIncome.received_on.desc(), OtherIncome.id.desc())
        ).all()
        return [
            {
                "id": r.id,
                "d": r.received_on.isoformat(),
                "concept": r.concept,
                "amount": _f(r.amount),
                "declared": bool(r.declared),
            }
            for r in rows
        ]


def fixed_section(tx: pd.DataFrame, groups: dict) -> dict:
    """Fixed vs variable expenses (monthly averages, last months, the fixed bills)."""
    cats = load_categories().categories
    fixed_cats = {c.name for c in cats if c.fixed}
    fx = cf.fixed_vs_variable(
        tx, fixed_cats, variable_categories={c.name for c in cats if c.variable}
    )
    return {
        "window": fx.window,
        "fixed_avg": _f(fx.fixed_avg),
        "variable_avg": _f(fx.variable_avg),
        "months": [
            {
                "key": str(m),
                "label": month_label(m),
                "fixed": _f(r["fixed"]),
                "variable": _f(r["variable"]),
            }
            for m, r in fx.by_month.iterrows()
        ],
        "items": [
            {
                # merchant names are businesses; anything person-to-person is anonymised
                "label": i.label if i.label in fixed_cats else anonymise(i.label, i.category, -1),
                "category": i.category,
                "monthly": _f(i.monthly),
                "months": i.months,
                "icon": icon_name(i.category),
                "slot": SLOTS.get(groups.get(i.category)) if groups.get(i.category) else None,
            }
            for i in fx.items[:15]
        ],
    }


def edit_section(v) -> dict:
    """What the phone needs to make changes: categories, targets, manual balances, results."""
    targets = load_targets()
    latest = {c.name: c for c in v.cash}
    try:
        log = json.loads(apply_mobile_edits.LOG.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        log = []
    return {
        "categories": [  # picker order: block, then subcategory, A→Z inside each
            {
                "name": c.name,
                "kind": c.kind,
                "group": c.group,
                "block": block,
                "section": section,
                "slot": SLOTS.get(c.group) if c.group else SLOTS.get(c.name),
                "icon": icon_name(c.name),
            }
            for block, sections in load_categories().blocks()
            for section, cats in sections
            for c in cats
        ],
        "targets": [
            {
                "bucket": b.value,
                "label": BUCKET_LABELS.get(b.value, b.value),
                "weight": _f(t.weight),
                "band": _f(t.band),
            }
            for b, t in targets.buckets.items()
        ],
        "balances": [
            {
                "account": a.name,
                "amount": _f(latest[a.name].amount) if a.name in latest else None,
                "as_of": latest[a.name].as_of.isoformat() if a.name in latest else None,
                "source": latest[a.name].source if a.name in latest else None,
            }
            for a in load_accounts().accounts
            if a.holds_cash
        ],
        "log": log[:10],
    }


def _f(x) -> float | None:
    if x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if v != v else round(v, 4)


def _anonymise_alert(message: str) -> str:
    """Alert texts quote descriptions: hide person names in Bizum/transfer quotes."""
    return re.sub(r"«([^»]*)»", lambda m: "«" + anonymise(m.group(1), None, -1) + "»", message)


def _first_price_date(v) -> str | None:
    d = min((p.quote.on for p in v.positions if p.quote), default=None)
    return d.isoformat() if d else None


def build() -> dict:
    return build_parts()[0]


def build_parts() -> tuple[dict, object, pd.DataFrame]:
    """The snapshot, plus the portfolio view and month table it was made from (the local MCP
    server's file, jobs.export_mcp, is made from the same three without computing them again)."""
    v = build_view()
    with session_scope() as s:
        raw = cashflow_repo.transactions_frame(s)
        contrib = cashflow_repo.contributions_by_month(s)
        alerts = [(a.id, a.kind, a.message) for a in cashflow_repo.open_alerts(s)]
    groups = cashflow_repo.groups()
    tx = cf.prepare(
        raw,
        cashflow_repo.kinds(),
        groups,
        cashflow_repo.card_accounts(),
        cashflow_repo.bonus_patterns(),
    )
    summary = cf.monthly(tx, contrib)
    this_month = pd.Timestamp.today().to_period("M")
    closed = cf.last_closed_month(pd.Timestamp.today())

    contributed = float(v.invested.iloc[-1]) if len(v.invested) else 0.0
    by_bank: dict[str, float] = {}
    for acc in v.cash:
        by_bank[acc.institution] = by_bank.get(acc.institution, 0.0) + float(acc.amount)
    cash_rows = sorted(((k, a) for k, a in by_bank.items() if a), key=lambda kv: -kv[1])

    # growth: value vs contributions for the phone's chart ranges (1D … Todo): daily for the
    # last DAILY_DAYS, weekly before that (enough for the long ranges, keeps the snapshot small)
    growth = []
    if len(v.values):
        frame = pd.DataFrame({"value": v.values, "invested": v.invested}).dropna()
        cut = frame.index[-1] - pd.Timedelta(days=DAILY_DAYS)
        weekly = frame[frame.index < cut].resample("W-FRI").last().dropna()
        weekly = weekly[weekly.index < cut]
        both = pd.concat([weekly, frame[frame.index >= cut]])
        growth = [
            {"d": ts.strftime("%Y-%m-%d"), "value": _f(r.value), "invested": _f(r.invested)}
            for ts, r in both.iterrows()
        ]

    months, categories = [], {}
    for p in summary.index[-12:]:
        row = summary.loc[p]
        months.append(
            {
                "key": str(p),
                "label": month_label(p),
                "in_progress": p == this_month,
                "income": _f(row["Ingresos"]),
                "expenses": _f(row["Gastos"]),
                "net": _f(row["Ahorro"]),
                "rate": _f(row["Tasa de ahorro"]),
                "bonus": bool(row["Bonus en el mes"]),
                "extra": bool(row["Paga extra en el mes"]),
            }
        )
    for p in summary.index[-6:]:
        avg6 = cf.expenses_by_group(tx, p)["Media 6m"]
        views = {}
        for view in cf.KIND_VIEWS:
            table = cf.breakdown(tx, p, view)
            views[view] = [
                {
                    "name": g["name"],
                    "amount": _f(g["amount"]),
                    "count": int(g["count"]),
                    "share": _f(g["share"]),
                    "slot": SLOTS.get(g["name"]),
                    "icon": icon_name(g["name"]),
                    "avg6": _f(avg6.get(g["name"])) if view == "Gastos" else None,
                }
                for _, g in table.iterrows()
            ]
        categories[str(p)] = views

    hist = summary[summary.index <= closed]
    total = float(v.net_worth)
    positions = [
        {
            "name": short(p.instrument.name),
            "value": _f(p.value),
            "weight": _f(p.value / v.net_worth) if p.value and v.net_worth else None,
            "gain": _f(p.gain),
            "gain_pct": _f(p.gain_pct),
            "kind": "invest",
        }
        for p in v.positions
    ]
    for institution, amount in cash_rows:
        label = f"Liquidez · {institution}"
        if amount:
            positions.append(
                {
                    "name": label,
                    "value": _f(amount),
                    "weight": _f(amount / total) if total else None,
                    "gain": None,
                    "gain_pct": None,
                    "kind": "cash",
                }
            )

    cost = sum((p.cost or Decimal(0) for p in v.positions), Decimal(0))
    data = {
        "generated_at": datetime.now().isoformat(timespec="minutes"),
        "prices_as_of": _first_price_date(v),
        "net_worth": _f(v.net_worth),
        "invested": _f(v.invested_value),
        "contributed": _f(contributed),
        "unrealized": _f(v.unrealized),
        "unrealized_pct": _f(v.unrealized / cost) if cost else None,
        "irr_annual": _f(v.irr_since_inception),
        "cum_return": _f(v.cumulative_return),
        "cash": {
            "total": _f(sum(by_bank.values())),
            "accounts": [{"name": k, "amount": _f(a)} for k, a in cash_rows],
        },
        "returns": [
            {
                "label": PERIODS.get(r.label, r.label),
                "ret": _f(r.capital),
                "bench": _f(r.bench_capital),
            }
            for r in v.returns
        ],
        "growth": growth,
        "net_worth_months": net_worth_months(v),
        "months": months,
        "savings": {
            "n_months": len(hist.tail(12)),
            "rate": _f(cf.period_rate(hist)),
            "rate_ex_bonus": _f(cf.period_rate(hist, exclude_bonus=True)),
        },
        "categories": categories,
        "allocation": [
            {
                "label": BUCKET_LABELS.get(r.bucket, r.bucket),
                "weight": _f(r.weight),
                "target": _f(r.target),
                "band": _f(r.band),
                "out": r.out_of_band,
                "gap": _f(r.gap_eur(v.alloc.base)),
            }
            for r in v.alloc.rows
        ],
        "positions": positions,
        "movements": movements(raw, cashflow_repo.kinds(), groups),
        "alerts": [{"id": i, "kind": k, "msg": _anonymise_alert(m)} for i, k, m in alerts],
        "edit": edit_section(v),
        "fixed": fixed_section(tx, groups),
        "tax": tax_section(v),
        "live": live_section(),
        "problems": sync_problems(),
        "notices": {
            "alerts": len(alerts),
            "new_movements": int((~raw["reviewed"]).sum()) if not raw.empty else 0,
            "uncategorized": int(raw["needs_review"].sum()) if not raw.empty else 0,
        },
    }
    return data, v, summary


LIVE_DAYS = 14  # card alert emails the phone may show before the Mac registers them


def live_section() -> dict:
    """What the phone needs to show card alert emails right away (it reads them itself, with
    the Gmail connector, read-only): the alert emails this snapshot already holds, as the first
    16 hex characters of sha256("card_alert|<gmail id>") — no ids, amounts or merchants."""
    since = datetime.now() - timedelta(days=LIVE_DAYS)
    with session_scope() as s:
        hashes = s.scalars(
            select(ImportBatch.file_sha256).where(
                ImportBatch.source.in_((cashflow_repo.CARD_ALERT, cashflow_repo.CARD_HOLD)),
                ImportBatch.imported_at >= since,
            )
        ).all()
    return {"days": LIVE_DAYS, "seen": sorted({h[:16] for h in hashes if h})}


# (job, what it brings, hours without a good run before saying so)
WATCHED_JOBS = (
    ("claude_sync", "los correos", 12),
    ("daily_bank_sync", "el banco", 72),
    ("daily_prices", "los precios", 96),  # no prices at weekends: 4 days
)
CONSENT_WARN_DAYS = 14  # the bank's read-only permission lasts 180 days
UNREAD_JOBS = ("import_card_alerts", "import_receipts")
UNREAD_WITHIN = timedelta(days=2)
LOGIN_JOBS = ("claude_sync", "phone_sync")  # both use Claude Code's sign-in
LOGIN_LOST = ("sin sesión", "Failed to authenticate")


def sync_problems() -> list[str]:
    """Automatic imports that are not working, for the dashboard to say so instead of silently
    missing movements. Fixed texts only (no merchants or amounts), stable until the state
    changes so they don't trigger uploads by themselves."""
    now = datetime.now()
    out = []
    with session_scope() as s:
        last_error = s.scalar(
            select(JobRun.error)
            .where(JobRun.job.in_(LOGIN_JOBS), JobRun.status != "running")
            .order_by(JobRun.started_at.desc())
            .limit(1)
        )
        login_lost = any(x in (last_error or "") for x in LOGIN_LOST)
        if login_lost:
            out.append(
                "Claude Code ha perdido la sesión en el Mac: no se leen los correos ni se "
                "actualiza el móvil. Ejecuta en Terminal: claude auth login"
            )
        for job, what, hours in WATCHED_JOBS:
            if login_lost and job in LOGIN_JOBS:
                continue
            last_ok = s.scalar(
                select(JobRun.started_at)
                .where(JobRun.job == job, JobRun.status == "ok")
                .order_by(JobRun.started_at.desc())
                .limit(1)
            )
            if last_ok is not None and now - last_ok >= timedelta(hours=hours):
                out.append(
                    f"El Mac no consigue leer {what} desde el {last_ok:%d/%m a las %H:%M}: "
                    "pueden faltar movimientos."
                )
        unread = 0
        for job in UNREAD_JOBS:
            last = s.execute(
                select(JobRun.started_at, JobRun.error)
                .where(JobRun.job == job, JobRun.status == "ok")
                .order_by(JobRun.started_at.desc())
                .limit(1)
            ).first()
            if last and last[1] and now - last[0] <= UNREAD_WITHIN:
                unread += last[1].count("se reintentará")
    with session_scope() as s:
        consents = s.execute(
            select(BankConsent.aspsp, BankConsent.valid_until).where(
                BankConsent.status.in_(("active", "expired"))
            )
        ).all()
    for bank, until in consents:
        if until - now <= timedelta(days=CONSENT_WARN_DAYS):
            verb = "caducó" if until <= now else "caduca"
            out.append(
                f"El permiso de lectura de {bank} {verb} el {until:%d/%m}: renuévalo en el Mac "
                "(Ajustes → Bancos) o dejará de llegar su movimiento."
            )
    if unread:
        out.append(
            f"{unread} aviso{'s' if unread > 1 else ''} de tarjeta del correo sin poder "
            "registrar: se reintenta cada hora, pero puede faltar ese movimiento."
        )
    return out


def run() -> dict:
    with job_run("export_mobile"):
        data = build()
        OUT.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        OUT.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        OUT.chmod(0o600)
        log.info("snapshot → %s (%d bytes)", OUT, OUT.stat().st_size)
    return data


if __name__ == "__main__":
    run()
