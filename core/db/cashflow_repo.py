"""Bank transactions: import with duplicate detection, categorisation and review."""

import hashlib
import re
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from connectors.importers.base import Statement
from core.categorize import (
    BIZUM_RULE_PREFIX,
    OWN_TRANSFER,
    Categorizer,
    Rule,
    bizum_concept,
    dedupe_key,
    is_bizum,
    merchant_key,
    normalize,
)
from core.config import load_accounts, load_categories
from core.db import repo
from core.db.models import (
    Account,
    AccountType,
    CategorizationRule,
    CategorySource,
    ImportBatch,
    Lot,
    LotOrigin,
    Transaction,
)

USER_RULE_PRIORITY = 5
MATCH_WINDOW_DAYS = 3  # booking vs value date differences between bank exports and PSD2
SAME_TEXT_MIN = 0.75  # word overlap for two bank descriptions of the same movement
WALLET = "wallet"  # card payments logged at payment time (e.g. by a phone shortcut)
CARD_ALERT = "card_alert"  # card payments (and refunds) from The bank's email alerts
CARD_HOLD = "card_hold"  # card holds ("Dinero de tarjeta retenido"): a charge on its way
RECEIPT_EMAIL = "receipt_email"  # orders and rides from a merchant's receipt emails
# Provisional card movements: confirmed or replaced when the card statement is imported.
PROVISIONAL = (WALLET, CARD_ALERT, CARD_HOLD, RECEIPT_EMAIL)
# The same purchase can reach us from several emails: one movement, the most precise wins.
_EMAIL_SOURCES = (CARD_ALERT, RECEIPT_EMAIL, CARD_HOLD)  # payment alert > receipt > hold


@dataclass(frozen=True)
class ImportResult:
    new: int
    duplicates: int
    uncategorized: int
    already_imported: bool = False
    confirmed: int = 0  # provisional movements logged at payment time matched by this statement
    superseded: int = 0  # provisional ones the statement did not contain (removed)


def kinds() -> dict[str, str]:
    return {c.name: c.kind for c in load_categories().categories}


def bonus_patterns() -> list[str]:
    return load_categories().bonus_patterns


def groups() -> dict[str, str | None]:
    return {c.name: c.group for c in load_categories().categories}


def card_accounts() -> set[str]:
    return {a.name for a in load_accounts().accounts if a.type == AccountType.CARD}


def last_card_movement(s: Session) -> tuple[str, object] | None:
    """(card account, date of its latest known movement) — None if no card is configured.

    The bank's email alerts count (they are the card's day-to-day record); lines logged at
    payment time do not, since they miss online payments and the statement is still needed
    for those."""
    names = card_accounts()
    if not names:
        return None
    last = s.scalar(
        select(func.max(Transaction.booked_on))
        .join(Account, Account.id == Transaction.account_id)
        .where(Account.name.in_(names), Transaction.source != WALLET)
    )
    return sorted(names)[0], last


def categorizer(s: Session) -> Categorizer:
    cfg = load_categories()
    yaml_rules = [Rule(r.pattern, r.category, r.direction, r.priority) for r in cfg.rules]
    user_rules = [
        Rule(r.pattern, r.category, r.direction, r.priority, "user")
        for r in s.scalars(select(CategorizationRule))
    ]
    history, bizum_history = user_history(s)
    return Categorizer(
        yaml_rules + user_rules,
        load_accounts().own_names,
        history=history,
        bizum_rules=[Rule(r.pattern, r.category, r.direction) for r in cfg.bizum_concepts],
        bizum_default=cfg.bizum_default,
        bizum_received=cfg.bizum_received,
        bizum_history=bizum_history,
    )


def user_history(s: Session) -> tuple[dict[str, str], dict[str, str]]:
    """How the user has been categorising each merchant (and each Bizum concept): the category
    they gave it most often by hand. New movements from that merchant follow it."""
    merchants: dict[str, Counter] = {}
    concepts: dict[str, Counter] = {}
    rows = s.execute(
        select(Transaction.description, Transaction.category).where(
            Transaction.category_source.in_([CategorySource.USER, CategorySource.MANUAL]),
            Transaction.category.is_not(None),
        )
    ).all()
    for description, category in rows:
        if is_bizum(description):
            if concept := bizum_concept(description):
                concepts.setdefault(concept, Counter())[category] += 1
        elif key := merchant_key(description):
            merchants.setdefault(key, Counter())[category] += 1
    pick = {k: c.most_common(1)[0][0] for k, c in merchants.items()}
    return pick, {k: c.most_common(1)[0][0] for k, c in concepts.items()}


def _apply(tx: Transaction, category: str | None, source: str | None, k: dict[str, str]) -> None:
    tx.category = category
    tx.category_source = CategorySource(source) if source else None
    kind = k.get(category or "", "expense")
    tx.is_internal_transfer = kind == "internal" or category == OWN_TRANSFER
    tx.is_investment_contribution = kind == "investment"
    tx.needs_review = category is None


def import_statement(
    s: Session, st: Statement, account_name: str, file_sha256: str, source: str
) -> ImportResult:
    """Insert new movements; the same file or overlapping periods never create duplicates."""
    if s.scalar(select(ImportBatch).where(ImportBatch.file_sha256 == file_sha256)):
        return ImportResult(0, len(st.rows), 0, already_imported=True)
    account = s.scalar(select(Account).where(Account.name == account_name))
    if account is None:
        raise ValueError(f"cuenta desconocida: {account_name}")
    batch = ImportBatch(source=source, file_sha256=file_sha256)
    s.add(batch)
    s.flush()

    cat, k = categorizer(s), kinds()
    seen: Counter[str] = Counter()
    new = dup = uncategorized = confirmed = 0
    for row in st.rows:
        base = f"{account.id}|{row.booked_on}|{row.amount}|{dedupe_key(row.description)}"
        seen[base] += 1  # identical movements on the same day stay distinct
        h = hashlib.sha256(f"{base}|{seen[base]}".encode()).hexdigest()
        if s.scalar(select(Transaction.id).where(Transaction.dedupe_hash == h)):
            dup += 1
            continue
        synced = _unclaimed_api_match(s, account.id, row)
        if synced is not None:
            synced.dedupe_hash = h  # the bank sync already brought it: claim it, don't duplicate
            dup += 1
            continue
        provisional = _provisional_match(s, account.id, row)
        if provisional is not None:
            # logged at payment time: the statement confirms it (bank wording wins)
            provisional.source, provisional.dedupe_hash = source, h
            provisional.import_batch_id = batch.id
            provisional.booked_on, provisional.description = row.booked_on, row.description
            if provisional.category_source not in (CategorySource.USER, CategorySource.MANUAL):
                _apply(provisional, *cat.categorize(row.description, row.amount), k)
            confirmed += 1
            continue
        tx = Transaction(
            account_id=account.id,
            booked_on=row.booked_on,
            amount=row.amount,
            description=row.description,
            source=source,
            import_batch_id=batch.id,
            dedupe_hash=h,
        )
        _apply(tx, *cat.categorize(row.description, row.amount), k)
        uncategorized += tx.category is None
        s.add(tx)
        new += 1
    batch.rows_new, batch.rows_dup = new, dup + confirmed
    superseded = _drop_superseded(s, account.id, st.rows)
    if st.balance is not None and st.exported_on:
        repo.set_balance(s, account_name, st.exported_on, st.balance, "import")
    return ImportResult(new, dup, uncategorized, confirmed=confirmed, superseded=superseded)


def _api_hash(account_id: int, external_id: str) -> str:
    return hashlib.sha256(f"api|{account_id}|{external_id}".encode()).hexdigest()


def _unclaimed_api_match(s: Session, account_id: int, row) -> Transaction | None:
    """A synced movement (same amount, date ±3 days) not yet matched to a statement row."""
    candidates = [
        t
        for t in s.scalars(
            select(Transaction).where(
                Transaction.account_id == account_id,
                Transaction.amount == row.amount,
                Transaction.source == "bank_api",
                Transaction.booked_on.between(
                    row.booked_on - timedelta(days=MATCH_WINDOW_DAYS),
                    row.booked_on + timedelta(days=MATCH_WINDOW_DAYS),
                ),
            )
        )
        if t.dedupe_hash == _api_hash(account_id, t.external_id)
    ]
    return min(candidates, key=lambda t: abs((t.booked_on - row.booked_on).days), default=None)


def _provisional_match(s: Session, account_id: int, row) -> Transaction | None:
    """A movement logged at payment time (same amount, date ±3 days), not yet in a statement."""
    candidates = s.scalars(
        select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.amount == row.amount,
            Transaction.source.in_(PROVISIONAL),
            Transaction.booked_on.between(
                row.booked_on - timedelta(days=MATCH_WINDOW_DAYS),
                row.booked_on + timedelta(days=MATCH_WINDOW_DAYS),
            ),
        )
    ).all()
    return min(candidates, key=lambda t: abs((t.booked_on - row.booked_on).days), default=None)


def _drop_superseded(s: Session, account_id: int, rows: list) -> int:
    """Remove payment-time movements inside the statement's period that it did not contain.

    The statement is the record: an unmatched provisional movement was cancelled, refunded or
    settled for a different amount (tip, pre-authorisation), which the statement already holds.
    The first and last days of the period are kept: a payment there may belong to the previous
    or the next statement (statements are cut by settlement, not by payment date, and may be
    imported in any order).
    """
    if not rows:
        return 0
    start = min(r.booked_on for r in rows) + timedelta(days=MATCH_WINDOW_DAYS)
    end = max(r.booked_on for r in rows) - timedelta(days=MATCH_WINDOW_DAYS)
    stale = s.scalars(
        select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.source.in_(PROVISIONAL),
            Transaction.booked_on.between(start, end),
        )
    ).all()
    ids = [tx.id for tx in stale]
    for child in s.scalars(select(Transaction).where(Transaction.reimburses_id.in_(ids))):
        child.reimburses_id = None  # its expense is gone: the payment counts again on its own
    for tx in stale:
        s.delete(tx)
    return len(stale)


def _covered_by_statement(s: Session, account_id: int, day) -> bool:
    """True if imported statements already span ``day`` (movements before and after it)."""
    confirmed = (Transaction.account_id == account_id) & (Transaction.source.not_in(PROVISIONAL))
    before = s.scalar(
        select(Transaction.id).where(confirmed, Transaction.booked_on <= day).limit(1)
    )
    after = s.scalar(
        select(Transaction.id)
        .where(confirmed, Transaction.booked_on >= day + timedelta(days=MATCH_WINDOW_DAYS))
        .limit(1)
    )
    return before is not None and after is not None


def import_wallet(s: Session, account_name: str, payments: list) -> ImportResult:
    """Card payments logged at payment time, before the statement."""
    return import_provisional(s, account_name, payments, WALLET)


def import_provisional(s: Session, account_name: str, payments: list, source: str) -> ImportResult:
    """Register card payments known before the statement (phone wallet, email alerts).

    Each payment is processed once (an import batch keyed by its hash: the logged line, the
    email id). Payments the card statement already covers are not added again.
    """
    account = s.scalar(select(Account).where(Account.name == account_name))
    if account is None:
        raise ValueError(f"cuenta desconocida: {account_name}")
    cat, k = categorizer(s), kinds()
    new = dup = uncategorized = 0
    for p in payments:
        if s.scalar(select(ImportBatch.id).where(ImportBatch.file_sha256 == p.line_hash)):
            continue  # processed in an earlier run
        batch = ImportBatch(source=source, file_sha256=p.line_hash)
        s.add(batch)
        s.flush()
        row = p.row
        in_statement = s.scalar(
            select(Transaction.id)
            .where(
                Transaction.account_id == account.id,
                Transaction.amount == row.amount,
                Transaction.source.not_in(PROVISIONAL),
                Transaction.booked_on.between(
                    row.booked_on - timedelta(days=MATCH_WINDOW_DAYS),
                    row.booked_on + timedelta(days=MATCH_WINDOW_DAYS),
                ),
            )
            .limit(1)
        )
        if in_statement is not None or _covered_by_statement(s, account.id, row.booked_on):
            batch.rows_dup = 1
            dup += 1
            continue
        if (twin := _hold_twin(s, account.id, row, source)) is not None:
            # the same purchase from another email (a hold, its payment alert, a receipt):
            # one movement, the most precise source gives it its description
            if _EMAIL_SOURCES.index(source) < _EMAIL_SOURCES.index(twin.source):
                twin.source, twin.description = source, row.description
            batch.rows_dup = 1
            dup += 1
            continue
        tx = Transaction(
            account_id=account.id,
            booked_on=row.booked_on,
            amount=row.amount,
            description=row.description,
            source=source,
            import_batch_id=batch.id,
            dedupe_hash=hashlib.sha256(f"{source}|{p.line_hash}".encode()).hexdigest(),
        )
        _apply(tx, *cat.categorize(row.description, row.amount), k)
        uncategorized += tx.category is None
        s.add(tx)
        s.flush()
        batch.rows_new = 1
        new += 1
    return ImportResult(new, dup, uncategorized)


def cancel_provisional(s: Session, account_name: str, payment) -> bool:
    """A cancelled card payment ("¡Pago con tarjeta anulado!"): remove its provisional movement
    (same amount, same merchant first word, date ±3 days). Each email counts once; True if one
    was removed. A payment the statement already holds is left alone (the statement is the
    record)."""
    if s.scalar(select(ImportBatch.id).where(ImportBatch.file_sha256 == payment.line_hash)):
        return False
    s.add(ImportBatch(source=CARD_ALERT, file_sha256=payment.line_hash))
    account = s.scalar(select(Account).where(Account.name == account_name))
    if account is None:
        return False
    row = payment.row
    word = (normalize(row.description).split() or [""])[0]
    candidates = s.scalars(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.amount == -abs(row.amount),
            Transaction.source.in_(PROVISIONAL),
            Transaction.booked_on.between(
                row.booked_on - timedelta(days=MATCH_WINDOW_DAYS),
                row.booked_on + timedelta(days=MATCH_WINDOW_DAYS),
            ),
        )
    ).all()
    same = [t for t in candidates if (normalize(t.description).split() or [""])[0] == word]
    tx = min(same, key=lambda t: abs((t.booked_on - row.booked_on).days), default=None)
    if tx is None:
        return False
    for child in s.scalars(select(Transaction).where(Transaction.reimburses_id == tx.id)):
        child.reimburses_id = None
    s.delete(tx)
    s.flush()
    return True


def _hold_twin(s: Session, account_id: int, row, source: str) -> Transaction | None:
    """The same purchase already registered from another email (a hold, its payment alert or
    the merchant's receipt): same amount, same merchant (first word) and date ±3 days."""
    if source not in _EMAIL_SOURCES or row.amount >= 0:
        return None
    other = [x for x in _EMAIL_SOURCES if x != source]
    word = (normalize(row.description).split() or [""])[0]
    candidates = s.scalars(
        select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.amount == row.amount,
            Transaction.source.in_(other),
            Transaction.booked_on.between(
                row.booked_on - timedelta(days=MATCH_WINDOW_DAYS),
                row.booked_on + timedelta(days=MATCH_WINDOW_DAYS),
            ),
        )
    ).all()
    same = [t for t in candidates if (normalize(t.description).split() or [""])[0] == word]
    return min(same, key=lambda t: abs((t.booked_on - row.booked_on).days), default=None)


def recategorize(s: Session) -> int:
    """Re-apply the rules. Returns changed rows.

    Movements categorised by a user rule follow that rule when it changes; a one-off category
    set by hand (MANUAL) is never overwritten."""
    cat, k = categorizer(s), kinds()
    changed = 0
    for tx in s.scalars(select(Transaction)):
        if tx.category_source == CategorySource.MANUAL:
            continue
        category, source = cat.categorize(tx.description, tx.amount)
        if tx.category_source == CategorySource.USER and source != "user":
            continue
        if category != tx.category:
            _apply(tx, category, source, k)
            changed += 1
    return changed


def set_category(s: Session, tx_id: int, category: str, as_rule: bool) -> int:
    """Correct one movement; with ``as_rule`` it becomes a rule for all similar movements."""
    tx = s.get(Transaction, tx_id)
    tx.reviewed = True
    if as_rule and is_bizum(tx.description):
        # a Bizum is categorised by its concept: the rule is for that concept, not the person
        concept = bizum_concept(tx.description)
        as_rule = bool(concept)
        pattern = f"{BIZUM_RULE_PREFIX}{concept}"
    elif as_rule:
        pattern = merchant_key(tx.description)
    if as_rule:
        direction = "in" if tx.amount > 0 else "out"
        rule = s.scalar(
            select(CategorizationRule).where(
                CategorizationRule.pattern == pattern, CategorizationRule.direction == direction
            )
        )
        if rule is None:
            rule = CategorizationRule(
                pattern=pattern, direction=direction, priority=USER_RULE_PRIORITY, origin="user"
            )
            s.add(rule)
        rule.category = category
        s.flush()
        _apply(tx, category, "user", kinds())  # this movement always takes it
        return recategorize(s) + 1
    _apply(tx, category, "manual", kinds())  # just this one: rules will leave it alone
    return 1


REIMBURSE_BEFORE_DAYS = 7  # a friend may pay you back right before the card charge books
REIMBURSE_AFTER_DAYS = 120


def set_my_share(s: Session, tx_id: int, share: Decimal | None) -> None:
    """What you really paid of an outflow (e.g. your part of a dinner you paid for everyone).

    ``share`` is a positive amount in EUR, between 0 and the payment; None goes back to the
    bank amount. The bank amount itself never changes (statements still reconcile).
    """
    tx = s.get(Transaction, tx_id)
    if tx is None:
        raise ValueError("el movimiento ya no existe")
    if tx.amount >= 0:
        raise ValueError("solo se puede indicar tu parte en un pago")
    tx.reviewed = True
    if share is None:
        tx.my_amount = None
        return
    share = Decimal(share).quantize(Decimal("0.01"))
    if not (0 <= share <= -tx.amount):
        raise ValueError("tu parte debe estar entre 0 y el importe del pago")
    tx.my_amount = -share


def set_reimbursement(s: Session, tx_id: int, expense_id: int | None) -> None:
    """Mark an incoming payment as paying back part of ``expense_id`` (None to unlink).

    It then counts neither as income nor as expense, and the expense counts net of it.
    """
    tx = s.get(Transaction, tx_id)
    if tx is None:
        raise ValueError("el movimiento ya no existe")
    if tx.amount <= 0:
        raise ValueError("solo un cobro puede ser un reembolso")
    tx.reviewed = True
    if expense_id is None:
        tx.reimburses_id = None
        return
    expense = s.get(Transaction, expense_id)
    if expense is None or expense.id == tx.id:
        raise ValueError("el gasto ya no existe")
    if expense.amount >= 0 or expense.reimburses_id is not None:
        raise ValueError("solo se puede reembolsar un pago")
    days = (tx.booked_on - expense.booked_on).days
    if not -REIMBURSE_BEFORE_DAYS <= days <= REIMBURSE_AFTER_DAYS:
        raise ValueError("el reembolso está demasiado lejos de la fecha del gasto")
    paid_back = sum(
        (
            t.amount
            for t in s.scalars(
                select(Transaction).where(
                    Transaction.reimburses_id == expense.id, Transaction.id != tx.id
                )
            )
        ),
        Decimal(0),
    )
    if paid_back + tx.amount > -expense.amount:
        raise ValueError("los reembolsos superarían el importe del gasto")
    tx.reimburses_id = expense.id


def effective_amounts(df: pd.DataFrame) -> pd.Series:
    """Amount that counts for you: your share if set, else the payment net of reimbursements."""
    back = (
        df["id"]
        .map(df.dropna(subset=["reimburses"]).groupby("reimburses")["bank_amount"].sum())
        .fillna(0.0)
    )
    net = (df["bank_amount"] + back).where(back == 0, (df["bank_amount"] + back).clip(upper=0.0))
    return df["my_amount"].where(df["my_amount"].notna(), net).astype(float)


def transactions_frame(s: Session) -> pd.DataFrame:
    rows = s.execute(
        select(
            Transaction.id,
            Transaction.booked_on,
            Account.name,
            Transaction.amount,
            Transaction.description,
            Transaction.category,
            Transaction.category_source,
            Transaction.needs_review,
            Transaction.reviewed,
            Transaction.source,
            Transaction.my_amount,
            Transaction.reimburses_id,
        )
        .join(Account, Account.id == Transaction.account_id)
        .order_by(Transaction.booked_on.desc(), Transaction.id)
    ).all()
    df = pd.DataFrame(
        rows,
        columns=[
            "id",
            "date",
            "account",
            "amount",
            "description",
            "category",
            "source",
            "needs_review",
            "reviewed",
            "origin",
            "my_amount",
            "reimburses",
        ],
    )
    # amount = what counts for you (your share / net of reimbursements); bank_amount = statement
    df["bank_amount"] = df["amount"].astype(float)
    df["my_amount"] = pd.to_numeric(df["my_amount"].map(lambda x: None if x is None else float(x)))
    df["reimburses"] = df["reimburses"].astype("Int64")
    df["amount"] = effective_amounts(df) if len(df) else df["bank_amount"]
    df["provisional"] = df["origin"].isin(PROVISIONAL)
    return df


def contributions_by_month(s: Session) -> pd.Series:
    """Money put into investments per month (purchases, not traspasos or rewards)."""
    rows = s.execute(
        select(Lot.acquired_on, Lot.cost_eur).where(
            Lot.origin == LotOrigin.BUY, Lot.cost_eur.is_not(None)
        )
    ).all()
    if not rows:
        return pd.Series(dtype=float)
    df = pd.DataFrame(rows, columns=["date", "cost"])
    df["cost"] = df["cost"].astype(float)
    return df.groupby(pd.to_datetime(df["date"]).dt.to_period("M"))["cost"].sum()


def _words(description: str) -> set[str]:
    """The words of a description, ignoring case, accents and punctuation: the bank may send
    'CONCEPTO bbq' one day and 'CONCEPTO: bbq' the next."""
    return set(re.sub(r"[^a-z0-9]+", " ", dedupe_key(description)).split())


def same_text(a: str, b: str) -> bool:
    """Two descriptions of the same movement (equal words, or nearly: the bank may add a name)."""
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return wa == wb
    return wa == wb or len(wa & wb) / len(wa | wb) >= SAME_TEXT_MIN


def _has_bank_ref(external_id: str | None) -> bool:
    """False for the id built from date|amount|text when the bank sent no reference."""
    return bool(external_id) and "|" not in str(external_id)


def import_api_transactions(
    s: Session, account_name: str, items: list, source: str = "bank_api"
) -> ImportResult:
    """Insert PSD2 movements. Each one is matched first by its bank id, then against movements
    imported from statements (same account and amount, date ±3 days), which get linked instead
    of duplicated. ``items``: bank API transactions (``ApiTransaction``-like records)."""
    account = s.scalar(select(Account).where(Account.name == account_name))
    if account is None:
        raise ValueError(f"cuenta desconocida: {account_name}")
    batch = ImportBatch(source=source)
    s.add(batch)
    s.flush()
    cat, k = categorizer(s), kinds()
    new = dup = uncategorized = 0
    seen: Counter[tuple] = Counter()
    for item in items:
        row = item.row
        content = (row.booked_on, row.amount, " ".join(sorted(_words(row.description))))
        seen[content] += 1  # identical movements on the same day stay distinct
        # Bank ids are not reliable on their own: the bank may send a movement first without
        # a reference and later with one, and its references ('2026-10-01.0') are per-day
        # counters. Trust an id only for the same amount and a close date (statement rows
        # linked to it may carry the booking date)...
        same_id = s.scalar(
            select(Transaction).where(
                Transaction.account_id == account.id, Transaction.external_id == item.external_id
            )
        )
        if (
            same_id is not None
            and same_id.amount == row.amount
            and abs((same_id.booked_on - row.booked_on).days) <= MATCH_WINDOW_DAYS
        ):
            dup += 1
            continue
        # ...and also recognise a movement already synced under another id by its content: the
        # same day and amount and the same words (the bank may first send a movement without
        # a reference and later with one, rewording its text at the same time).
        synced = [
            t
            for t in s.scalars(
                select(Transaction).where(
                    Transaction.account_id == account.id,
                    Transaction.source == source,
                    Transaction.booked_on == row.booked_on,
                    Transaction.amount == row.amount,
                )
            )
            if same_text(t.description, row.description)
        ]
        if len(synced) >= seen[content]:
            unref = [t for t in synced if not _has_bank_ref(t.external_id)]
            if _has_bank_ref(item.external_id) and unref and same_id is None:
                _adopt_ref(unref[0], account.id, item.external_id)  # now it has a reference
            dup += 1
            continue
        candidates = s.scalars(
            select(Transaction).where(
                Transaction.account_id == account.id,
                Transaction.amount == row.amount,
                Transaction.external_id.is_(None),
                Transaction.booked_on.between(
                    row.booked_on - timedelta(days=MATCH_WINDOW_DAYS),
                    row.booked_on + timedelta(days=MATCH_WINDOW_DAYS),
                ),
            )
        ).all()
        if candidates:
            best = min(candidates, key=lambda t: abs((t.booked_on - row.booked_on).days))
            best.external_id = item.external_id  # same movement already imported from a file
            dup += 1
            continue
        ext = item.external_id
        if same_id is not None:  # a per-day counter reused by a different movement: keep both
            ext = f"{ext}|{row.amount}|{seen[content]}"
        h = _api_hash(account.id, ext)
        tx = Transaction(
            account_id=account.id,
            booked_on=row.booked_on,
            amount=row.amount,
            description=row.description,
            source=source,
            import_batch_id=batch.id,
            external_id=ext,
            dedupe_hash=h,
        )
        _apply(tx, *cat.categorize(row.description, row.amount), k)
        uncategorized += tx.category is None
        s.add(tx)
        s.flush()
        new += 1
    batch.rows_new, batch.rows_dup = new, dup
    merge_bank_duplicates(s, account.id, source)
    return ImportResult(new, dup, uncategorized)


def _adopt_ref(tx: Transaction, account_id: int, external_id: str) -> None:
    tx.external_id = external_id
    tx.dedupe_hash = _api_hash(account_id, external_id)


def merge_bank_duplicates(s: Session, account_id: int, source: str = "bank_api") -> int:
    """Safety net after every bank sync: a movement synced twice (once without a bank
    reference, once with one: same day, amount and words) is merged into one. The copy you
    already worked on wins (category, review, your part, reimbursements); it takes the bank
    reference. Two movements that both have their own reference are never merged: those can be
    two real, identical payments. Returns how many copies were removed."""
    s.flush()
    rows = s.scalars(
        select(Transaction)
        .where(Transaction.account_id == account_id, Transaction.source == source)
        .order_by(Transaction.booked_on, Transaction.id)
    ).all()
    groups: dict[tuple, list[Transaction]] = {}
    for tx in rows:
        groups.setdefault((tx.booked_on, tx.amount), []).append(tx)
    removed = 0
    for group in groups.values():
        unref = [t for t in group if not _has_bank_ref(t.external_id)]
        for ref in [t for t in group if _has_bank_ref(t.external_id)]:
            twin = next((u for u in unref if same_text(u.description, ref.description)), None)
            if twin is None:
                continue
            unref.remove(twin)
            keep, drop = (twin, ref) if _worked_on(twin) or not _worked_on(ref) else (ref, twin)
            for child in s.scalars(select(Transaction).where(Transaction.reimburses_id == drop.id)):
                child.reimburses_id = keep.id
            if keep.reimburses_id is None:
                keep.reimburses_id = drop.reimburses_id
            if keep.my_amount is None:
                keep.my_amount = drop.my_amount
            keep.reviewed = keep.reviewed or drop.reviewed
            real = ref.external_id
            s.delete(drop)
            s.flush()
            _adopt_ref(keep, account_id, real)
            removed += 1
    s.flush()
    return removed


def _worked_on(tx: Transaction) -> bool:
    return bool(
        tx.reviewed
        or tx.category_source in (CategorySource.USER, CategorySource.MANUAL)
        or tx.my_amount is not None
        or tx.reimburses_id is not None
    )


# --- review & alerts ----------------------------------------------------------------------


def mark_reviewed(s: Session, ids: list[int] | None = None) -> int:
    """Mark given movements (or all unreviewed ones) as reviewed."""
    q = select(Transaction).where(Transaction.reviewed.is_(False))
    if ids is not None:
        q = q.where(Transaction.id.in_(ids))
    n = 0
    for tx in s.scalars(q):
        tx.reviewed = True
        n += 1
    return n


def sync_alerts(s: Session) -> int:
    """Run the detectors and store new findings (existing ones keep their status)."""
    from core.anomalies import detect
    from core.db.models import Alert

    frame = transactions_frame(s)
    frame["amount"] = frame["bank_amount"]  # duplicates/unusual amounts: as the bank sees them
    found = detect(frame, kinds())
    current = {f.key for f in found}
    stale_kinds = ("duplicate", "unusual")
    for a in s.scalars(select(Alert).where(Alert.kind.in_(stale_kinds), Alert.status == "open")):
        if a.key not in current:  # the detector no longer sees it (e.g. its rule got stricter)
            a.status = "resolved"
    existing = set(s.scalars(select(Alert.key)))
    new = 0
    for f in found:
        if f.key not in existing:
            s.add(
                Alert(
                    key=f.key,
                    kind=f.kind,
                    message=f.message,
                    transaction_ids=list(f.transaction_ids),
                    status="open",
                )
            )
            new += 1
    return new


def open_alerts(s: Session) -> list:
    from core.db.models import Alert

    return list(
        s.scalars(
            select(Alert)
            .where(Alert.status == "open")
            .order_by(Alert.created_at.desc(), Alert.id.desc())
        )
    )


def set_alert_status(s: Session, alert_id: int, status: str) -> None:
    from core.db.models import Alert

    if status not in ("open", "seen", "resolved"):
        raise ValueError(status)
    s.get(Alert, alert_id).status = status
