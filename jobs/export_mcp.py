"""Data file for the local, read-only MCP server (mcp_server/).

The server never opens the database, holds no credentials and reaches no network: it only reads
this JSON file, which the Mac rewrites whenever the dashboard's data changes (jobs.phone_sync
calls ``write`` on every run with the snapshot it already builds, before any Claude call, so it
stays fresh even when Claude Code is signed out). Same privacy as the phone: no IBAN, account or
card numbers, no addresses, no movements — positions, month totals and update times only.

  uv run python -m jobs.export_mcp      # write it now
"""

import hashlib
import json
import os
import re
from datetime import datetime

import pandas as pd
from sqlalchemy import select

from core.db.models import JobRun
from core.db.session import session_scope
from core.paths import data_dir

OUT = data_dir() / "mcp" / "finanzas.json"
SCHEMA = 1
_ISIN = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}\d$")
# (job, what it updates) for get_last_update
SOURCES = (
    ("daily_prices", "precios"),
    ("daily_bank_sync", "banco"),
    ("claude_sync", "correos"),
    ("phone_sync", "móvil"),
)


def _f(x) -> float | None:
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return None
    return round(float(x), 6)


def _eur(x) -> float | None:
    return None if x is None else round(float(x), 2)


def positions(v) -> list[dict]:
    total = v.net_worth or 0
    out = []
    for p in v.positions:
        i = p.instrument
        out.append(
            {
                "nombre": i.name,
                "isin": i.id if _ISIN.match(i.id) else None,
                "id": i.id,
                "tipo": i.type,
                "plataforma": p.platform,
                "participaciones": _f(p.units),
                "precio": _f(p.quote.price) if p.quote else None,
                "valor_eur": _f(p.value),
                "peso": _f(p.value / total) if p.value is not None and total else None,
                "coste_eur": _f(p.cost),
                "plusvalia_eur": _f(p.gain),
                "plusvalia_pct": _f(p.gain_pct),
                "fecha_dato": p.quote.on.isoformat() if p.quote else None,
                "fuente_dato": p.quote.source if p.quote else None,
            }
        )
    for c in v.cash:
        out.append(
            {
                "nombre": f"Liquidez · {c.name}",
                "isin": None,
                "id": None,
                "tipo": "liquidez",
                "plataforma": c.institution,
                "participaciones": None,
                "precio": None,
                "valor_eur": _f(c.amount),
                "peso": _f(c.amount / total) if total else None,
                "coste_eur": None,
                "plusvalia_eur": None,
                "plusvalia_pct": None,
                "fecha_dato": c.as_of.isoformat(),
                "fuente_dato": c.source,
            }
        )
    return sorted(out, key=lambda x: -(x["valor_eur"] or 0))


def cashflow(summary: pd.DataFrame) -> list[dict]:
    this_month = pd.Timestamp.today().to_period("M")
    return [
        {
            "mes": str(p),
            "en_curso": p == this_month,
            "ingresos_eur": _f(row["Ingresos"]),
            "gastos_eur": _f(row["Gastos"]),
            "ahorro_eur": _f(row["Ahorro"]),
            "tasa_ahorro": _f(row["Tasa de ahorro"]),
            "aportado_inversion_eur": _f(row["Aportado a inversión"]),
        }
        for p, row in summary.iterrows()
    ]


def last_runs() -> dict:
    out = {}
    with session_scope() as s:
        for job, what in SOURCES:
            ok = s.scalar(
                select(JobRun.started_at)
                .where(JobRun.job == job, JobRun.status == "ok")
                .order_by(JobRun.started_at.desc())
                .limit(1)
            )
            out[what] = ok.isoformat(timespec="minutes") if ok else None
    return out


def build(data: dict, v, summary: pd.DataFrame) -> dict:
    """``data`` is the phone's snapshot (jobs.export_mobile.build); ``v`` and ``summary`` the
    portfolio view and month table it was made from."""
    return {
        "schema": SCHEMA,
        "datos_de": data["generated_at"],
        "precios_a": data.get("prices_as_of"),
        "patrimonio_neto_eur": data.get("net_worth"),
        "posiciones": positions(v),
        "patrimonio_mensual": [
            {
                "mes": p["key"],
                "fecha": p["d"],
                "total_eur": _eur(p["total"]),
                "invertido_eur": _eur(p["invested"]),
                "liquidez_eur": _eur(p["cash"]),
                "estimado": bool(p.get("estimated")),
                "en_curso": bool(p.get("in_progress")),
            }
            for p in data.get("net_worth_months", [])
        ],
        "flujo_mensual": cashflow(summary),
        "ultimas_actualizaciones": last_runs(),
        "avisos": list(data.get("problems", [])),
    }


def _digest(body: dict) -> str:
    rest = {k: v for k, v in body.items() if k != "datos_de"}
    return hashlib.sha256(json.dumps(rest, sort_keys=True).encode()).hexdigest()


def write(data: dict, v, summary: pd.DataFrame) -> bool:
    """Rewrite the file when something in it changed (atomically, owner-only). True if written."""
    body = build(data, v, summary)
    try:
        old = json.loads(OUT.read_text(encoding="utf-8"))
        if _digest(old) == _digest(body):
            return False
    except (OSError, ValueError):
        pass
    OUT.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(body, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    tmp.chmod(0o600)
    os.replace(tmp, OUT)
    return True


def main() -> int:
    from jobs import export_mobile

    data, v, summary = export_mobile.build_parts()
    write(data, v, summary)
    print(f"{OUT} ({datetime.now():%H:%M})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
