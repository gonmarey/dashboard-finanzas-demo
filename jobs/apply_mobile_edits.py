"""Apply the changes made on the mobile dashboard (claude.ai Artifact) to the local database.

Usage: uv run python -m jobs.apply_mobile_edits [DIR]   (default: <data dir>/mobile/remote/edits)

The phone writes each change as one document in the Artifact's private database (collection
``edits``; only the owner can write there). The scheduled Claude task downloads them as JSON
files into DIR and runs this job. Only these operations exist, each strictly validated; the
content is data, never code, and nothing else can be reached from the phone:

  categorize  {"tx": id, "category": name, "similar": bool}   (as "Guardar" in Movimientos)
  review      {"tx": id} | {"all": true}                       (mark movements as reviewed)
  share       {"tx": id, "amount": 40.0 | null}                (your part of a payment)
  reimburse   {"tx": id, "of": expense id | null}              (a Bizum that pays you back)
  alert       {"id": id, "status": "seen" | "resolved"}
  targets     {"buckets": {"Equity": {"weight": 0.5, "band": 0.05}, ...}}   (weights sum to 1)
  balance     {"account": name, "amount": 1234.56}             (balance as of today, manual)
  income_add  {"date": "2026-11-03", "concept": text, "amount": 25.00}   (other income to declare)
  income      {"id": id, "declared": bool} | {"id": id, "delete": true}

A movement the phone saw in a card alert email before the Mac registered it is named
"a:<gmail message id>" (several ids joined by "." when a hold and its payment were shown as one)
instead of a number. Such an edit waits (it is not reported as processed, so it stays in the
Artifact) until that email has been registered, for at most ALERT_WAIT_DAYS.

Every processed file (applied or rejected) is removed and its id printed, so the task deletes
it from the Artifact. Prints one line: PROCESSED <id> <id> ... (or PROCESSED -). Results,
including the reason of any rejection, are shown on the phone.
"""

import hashlib
import json
import re
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.config import (
    Bucket,
    BucketTarget,
    TargetsConfig,
    load_accounts,
    load_categories,
    load_targets,
    save_targets,
)
from core.db import cashflow_repo, repo
from core.db.models import Alert, ImportBatch, OtherIncome, Transaction
from core.db.session import session_scope
from core.paths import data_dir
from jobs.common import job_run

EDITS_DIR = data_dir() / "mobile" / "remote" / "edits"
LOG = data_dir() / "mobile" / "edits_log.json"
LOG_KEEP = 20
MAX_BALANCE = Decimal("100000000")
MAX_BAND = Decimal("0.25")


class InvalidEdit(ValueError):
    pass


class NotYet(Exception):
    """The edit names a card alert the Mac has not registered yet: keep it for the next sync."""


@dataclass(frozen=True)
class Outcome:
    edit_id: str
    op: str
    ok: bool
    detail: str


MAX_REVIEW_BATCH = 1000  # movements marked as reviewed in one edit
ALERT_WAIT_DAYS = 3
_ALERT_REF = re.compile(r"a:([\w-]{6,64}(?:\.[\w-]{6,64}){0,3})")


def _int(v, name: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
        raise InvalidEdit(f"{name} no válido")
    return v


def _tx(s: Session, v, name: str = "movimiento") -> int:
    """A movement id, or "a:<gmail id>" for one the phone saw in a card alert email."""
    if not isinstance(v, str):
        return _int(v, name)
    m = _ALERT_REF.fullmatch(v)
    if m is None:
        raise InvalidEdit(f"{name} no válido")
    registered = False
    for msg_id in m[1].split("."):
        line_hash = hashlib.sha256(f"card_alert|{msg_id}".encode()).hexdigest()
        hashes = [
            hashlib.sha256(f"{src}|{line_hash}".encode()).hexdigest()
            for src in (cashflow_repo.CARD_ALERT, cashflow_repo.CARD_HOLD)
        ]
        tx_id = s.scalar(select(Transaction.id).where(Transaction.dedupe_hash.in_(hashes)))
        if tx_id is not None:
            return tx_id
        registered |= (
            s.scalar(select(ImportBatch.id).where(ImportBatch.file_sha256 == line_hash)) is not None
        )
    if registered:  # merged into another movement, cancelled or already in the statement
        raise InvalidEdit("ese aviso ya está incluido en otro movimiento: edítalo en la lista")
    raise NotYet


def _dec(v, name: str) -> Decimal:
    if isinstance(v, bool) or not isinstance(v, int | float | str):
        raise InvalidEdit(f"{name} no válido")
    try:
        d = Decimal(str(v))
    except InvalidOperation as exc:
        raise InvalidEdit(f"{name} no válido") from exc
    if not d.is_finite():
        raise InvalidEdit(f"{name} no válido")
    return d


def apply_edit(s: Session, op: str, args: dict) -> str:
    """Validate and apply one edit. Returns a short description; raises InvalidEdit."""
    if not isinstance(args, dict):
        raise InvalidEdit("argumentos no válidos")
    if op == "categorize":
        tx = s.get(Transaction, _tx(s, args.get("tx")))
        if tx is None:
            raise InvalidEdit("el movimiento ya no existe")
        category = args.get("category")
        if category not in {c.name for c in load_categories().categories}:
            raise InvalidEdit("categoría desconocida")
        similar = args.get("similar", False) is True
        n = cashflow_repo.set_category(s, tx.id, category, as_rule=similar)
        return f"«{category}» en {n} movimiento{'s' if n != 1 else ''}"
    if op == "review":
        if args.get("all") is True:
            n = cashflow_repo.mark_reviewed(s)
        elif "txs" in args:  # the ones the user ticked
            txs = args.get("txs")
            if not isinstance(txs, list) or not 0 < len(txs) <= MAX_REVIEW_BATCH:
                raise InvalidEdit("selección no válida")
            n = cashflow_repo.mark_reviewed(s, [_tx(s, x) for x in txs])
        else:
            n = cashflow_repo.mark_reviewed(s, [_tx(s, args.get("tx"))])
        return f"{n} revisado{'s' if n != 1 else ''}"
    if op == "share":
        tx_id = _tx(s, args.get("tx"))
        raw = args.get("amount")
        share = None if raw is None else _dec(raw, "importe")
        cashflow_repo.set_my_share(s, tx_id, share)
        return "tu parte guardada" if share is not None else "vuelve al importe completo"
    if op == "reimburse":
        tx_id = _tx(s, args.get("tx"))
        of = args.get("of")
        cashflow_repo.set_reimbursement(s, tx_id, None if of is None else _tx(s, of, "gasto"))
        return "reembolso enlazado" if of is not None else "reembolso quitado"
    if op == "alert":
        alert = s.get(Alert, _int(args.get("id"), "alerta"))
        if alert is None:
            raise InvalidEdit("la alerta ya no existe")
        status = args.get("status")
        if status not in ("seen", "resolved"):
            raise InvalidEdit("estado de alerta no válido")
        cashflow_repo.set_alert_status(s, alert.id, status)
        return "alerta " + ("vista" if status == "seen" else "solucionada")
    if op == "targets":
        raw = args.get("buckets")
        current = load_targets()
        if not isinstance(raw, dict) or set(raw) != {b.value for b in current.buckets}:
            raise InvalidEdit("faltan o sobran buckets")
        buckets = {}
        for key in (b.value for b in current.buckets):  # keep the file's order
            t = raw[key]
            if not isinstance(t, dict):
                raise InvalidEdit("objetivo no válido")
            weight = _dec(t.get("weight"), "peso").quantize(Decimal("0.0001"))
            band = _dec(t.get("band"), "banda").quantize(Decimal("0.0001"))
            if not (0 <= weight <= 1 and 0 <= band <= MAX_BAND):
                raise InvalidEdit("peso o banda fuera de rango")
            buckets[Bucket(key)] = BucketTarget(weight=weight.normalize(), band=band.normalize())
        if sum(t.weight for t in buckets.values()) != Decimal(1):
            raise InvalidEdit("los pesos no suman 100%")
        save_targets(TargetsConfig(buckets=buckets, cash_buffer_eur=current.cash_buffer_eur))
        return "objetivos guardados"
    if op == "balance":
        account = args.get("account")
        allowed = {a.name for a in load_accounts().accounts if a.holds_cash}
        if account not in allowed:
            raise InvalidEdit("cuenta no válida")
        amount = _dec(args.get("amount"), "saldo").quantize(Decimal("0.01"))
        if abs(amount) >= MAX_BALANCE:
            raise InvalidEdit("saldo fuera de rango")
        repo.set_balance(s, account, date.today(), amount, "manual")
        return f"saldo de {account} actualizado"
    if op == "income_add":
        try:
            on = date.fromisoformat(str(args.get("date")))
        except ValueError:
            raise InvalidEdit("fecha no válida") from None
        if on > date.today() or on.year < 2000:
            raise InvalidEdit("fecha no válida")
        concept = " ".join(str(args.get("concept") or "").split())[:120]
        if not concept:
            raise InvalidEdit("escribe un concepto")
        amount = _dec(args.get("amount"), "importe").quantize(Decimal("0.01"))
        if not 0 < amount < MAX_BALANCE:
            raise InvalidEdit("importe fuera de rango")
        s.add(OtherIncome(received_on=on, concept=concept, amount=amount, declared=False))
        return f"«{concept}» añadido a los ingresos a declarar"
    if op == "income":
        item = s.get(OtherIncome, _int(args.get("id"), "ingreso"))
        if item is None:
            raise InvalidEdit("ese ingreso ya no existe")
        if args.get("delete") is True:
            s.delete(item)
            return f"«{item.concept}» quitado"
        if not isinstance(args.get("declared"), bool):
            raise InvalidEdit("estado no válido")
        item.declared = args["declared"]
        return f"«{item.concept}» " + ("declarado" if item.declared else "pendiente de declarar")
    raise InvalidEdit("operación desconocida")


def process(directory: Path) -> list[Outcome]:
    """Apply every edit file in ``directory`` (oldest first) and remove the files."""
    files = sorted(directory.glob("*.json")) if directory.exists() else []
    edits = []
    for f in files:
        try:
            body = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            body = {}
        edits.append((str(body.get("at", "")) if isinstance(body, dict) else "", f, body))
    out = []
    for _, f, body in sorted(edits, key=lambda e: e[0]):
        op = body.get("op") if isinstance(body, dict) else None
        try:
            with session_scope() as s:
                detail = apply_edit(s, str(op), body.get("args") if isinstance(body, dict) else {})
            out.append(Outcome(f.stem, str(op), True, detail))
        except NotYet:
            if not _expired(body.get("at")):
                f.unlink(missing_ok=True)  # still in the Artifact: staged again next time
                continue
            detail = "el aviso de tarjeta no llegó a registrarse"
            out.append(Outcome(f.stem, str(op), False, detail))
        except (InvalidEdit, ValueError) as exc:
            out.append(Outcome(f.stem, str(op), False, str(exc)[:120]))
        f.unlink(missing_ok=True)
    if out:
        with session_scope() as s:
            cashflow_repo.sync_alerts(s)
    return out


def _expired(at) -> bool:
    try:
        when = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except ValueError:
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return datetime.now(UTC) - when > timedelta(days=ALERT_WAIT_DAYS)


def _log(outcomes: list[Outcome]) -> None:
    try:
        old = json.loads(LOG.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        old = []
    now = datetime.now().isoformat(timespec="minutes")
    new = [{"at": now, "op": o.op, "ok": o.ok, "detail": o.detail} for o in outcomes]
    LOG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    LOG.write_text(json.dumps((new + old)[:LOG_KEEP], ensure_ascii=False), encoding="utf-8")
    LOG.chmod(0o600)


_EDIT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def stage(lines: list[str], directory: Path = EDITS_DIR) -> int:
    """Write edits received as JSON lines ({"id", "op", "args", "at"}) as files to process.

    Used by the scheduled task, which reads the Artifact's 'edits' collection inline (saving
    its files from the Artifact would need a confirmation on every run)."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    n = 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        edit_id = str(item.get("id", "")) if isinstance(item, dict) else ""
        if not _EDIT_ID.match(edit_id):
            continue
        body = {k: item.get(k) for k in ("op", "args", "at")}
        (directory / f"{edit_id}.json").write_text(json.dumps(body), encoding="utf-8")
        n += 1
    return n


def run(directory: Path = EDITS_DIR) -> list[Outcome]:
    if not directory.exists() or not any(directory.glob("*.json")):
        return []
    with job_run("apply_mobile_edits") as warnings:
        outcomes = process(directory)
        warnings += [f"{o.edit_id} ({o.op}): {o.detail}" for o in outcomes if not o.ok]
        _log(outcomes)
    return outcomes


def summary(outcomes: list[Outcome]) -> str:
    """'PROCESSED id1 id2' — every id here must be deleted from the Artifact."""
    return "PROCESSED " + " ".join(o.edit_id for o in outcomes) if outcomes else "PROCESSED -"


if __name__ == "__main__":
    print(summary(run(Path(sys.argv[1]) if len(sys.argv) > 1 else EDITS_DIR)))
