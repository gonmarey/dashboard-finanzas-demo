"""Changes made on the phone: only whitelisted, validated operations reach the database."""

import json
from contextlib import contextmanager
from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from connectors.importers.base import BankRow, Statement
from core.config import (
    AccountCfg,
    AccountsConfig,
    Bucket,
    BucketTarget,
    CategoriesConfig,
    Category,
    TargetsConfig,
)
from core.db import cashflow_repo as cr
from core.db import repo
from core.db.models import AccountType, Alert, Balance, CategorizationRule, Transaction
from jobs import apply_mobile_edits as ame

ACCOUNTS = AccountsConfig(
    accounts=[
        AccountCfg(name="Cuenta corriente", institution="B", type=AccountType.CURRENT),
        AccountCfg(name="Cuenta secundaria", institution="N", type=AccountType.CURRENT),
        AccountCfg(name="Tarjeta", institution="B", type=AccountType.CARD, holds_cash=False),
    ]
)
CATEGORIES = CategoriesConfig(
    categories=[
        Category(name="Supermercado", kind="expense"),
        Category(name="Ocio", kind="expense"),
    ]
)
TARGETS = TargetsConfig(
    buckets={
        Bucket.EQUITY: BucketTarget(weight=D("0.9"), band=D("0.05")),
        Bucket.REAL_ESTATE: BucketTarget(weight=D("0.1"), band=D("0.03")),
    },
    cash_buffer_eur=D(0),
)


@pytest.fixture
def db(migrated_engine, monkeypatch):
    saved = []
    monkeypatch.setattr(ame, "load_accounts", lambda: ACCOUNTS)
    monkeypatch.setattr(ame, "load_categories", lambda: CATEGORIES)
    monkeypatch.setattr(ame, "load_targets", lambda: TARGETS)
    monkeypatch.setattr(ame, "save_targets", saved.append)
    monkeypatch.setattr(cr, "load_categories", lambda: CATEGORIES)
    monkeypatch.setattr(cr, "load_accounts", lambda: ACCOUNTS)

    @contextmanager
    def scope():
        with Session(migrated_engine) as s, s.begin():
            yield s

    monkeypatch.setattr(ame, "session_scope", scope)
    monkeypatch.setattr("jobs.common.session_scope", scope)  # job_runs rows stay in the test DB
    with scope() as s:
        repo.sync_accounts(s, ACCOUNTS)
        rows = [
            BankRow(date(2026, 9, 1), D("-20"), "Supermercado Centro"),
            BankRow(date(2026, 9, 8), D("-30"), "Supermercado Centro"),
            BankRow(date(2026, 9, 9), D("-15"), "Cine Centro"),
        ]
        cr.import_statement(s, Statement("current", rows), "Cuenta corriente", "sha", "test")
        s.add(Alert(key="k1", kind="unusual", message="m", transaction_ids=[1], status="open"))
    migrated_engine.saved_targets = saved
    return migrated_engine


def _apply(engine, op, args):
    with Session(engine) as s, s.begin():
        return ame.apply_edit(s, op, args)


def test_recategorize_one_or_all_similar(db):
    _apply(db, "categorize", {"tx": 1, "category": "Ocio", "similar": False})
    with Session(db) as s:
        assert [t.category for t in s.scalars(select(Transaction).order_by(Transaction.id))][
            :2
        ] == ["Ocio", None]
    _apply(db, "categorize", {"tx": 2, "category": "Supermercado", "similar": True})
    with Session(db) as s:
        cats = [t.category for t in s.scalars(select(Transaction).order_by(Transaction.id))]
        # the rule reaches similar movements, but never one already categorised by hand
        assert cats[:2] == ["Ocio", "Supermercado"] and s.scalar(select(CategorizationRule))


@pytest.mark.parametrize(
    ("op", "args"),
    [
        ("categorize", {"tx": 1, "category": "Inventada"}),
        ("categorize", {"tx": 999, "category": "Ocio"}),
        ("categorize", {"tx": "1; DROP TABLE", "category": "Ocio"}),
        ("alert", {"id": 1, "status": "deleted"}),
        ("balance", {"account": "Tarjeta", "amount": 5}),  # not a cash account
        ("balance", {"account": "Cuenta secundaria", "amount": "NaN"}),
        (
            "targets",
            {
                "buckets": {
                    "Equity": {"weight": 0.8, "band": 0.05},
                    "RealEstate": {"weight": 0.1, "band": 0.03},
                }
            },
        ),
        ("targets", {"buckets": {"Equity": {"weight": 1, "band": 0.05}}}),
        ("transfer", {"amount": 1000}),
        ("review", "all"),
        ("share", {"tx": 1, "amount": 25}),  # more than the 20 € paid
        ("share", {"tx": 1, "amount": "Infinity"}),
        ("reimburse", {"tx": 1, "of": 2}),  # a payment cannot be a reimbursement
    ],
)
def test_invalid_edits_are_rejected(db, op, args):
    with pytest.raises(ValueError):  # InvalidEdit or a repository validation error
        _apply(db, op, args)


def test_review_only_the_ticked_movements(db):
    with Session(db) as s:
        ids = sorted(t.id for t in s.scalars(select(Transaction)))
    assert _apply(db, "review", {"txs": ids[:2]}) == "2 revisados"
    with Session(db) as s:
        reviewed = {t.id: t.reviewed for t in s.scalars(select(Transaction))}
    assert [reviewed[i] for i in ids] == [True, True] + [False] * (len(ids) - 2)
    for bad in ([], ["1"], [0], "1,2"):
        with pytest.raises(ValueError):
            _apply(db, "review", {"txs": bad})


def test_review_alert_targets_and_balance(db):
    _apply(db, "review", {"all": True})
    _apply(db, "alert", {"id": 1, "status": "resolved"})
    _apply(db, "balance", {"account": "Cuenta secundaria", "amount": 12345.6})
    _apply(
        db,
        "targets",
        {
            "buckets": {
                "Equity": {"weight": 0.85, "band": 0.05},
                "RealEstate": {"weight": 0.15, "band": 0.03},
            }
        },
    )
    with Session(db) as s:
        assert all(t.reviewed for t in s.scalars(select(Transaction)))
        assert s.get(Alert, 1).status == "resolved"
        assert s.scalar(select(Balance.amount)) == D("12345.60")
    (saved,) = db.saved_targets
    assert saved.buckets[Bucket.REAL_ESTATE].weight == D("0.15")


def test_process_applies_in_order_and_removes_files(db, tmp_path, monkeypatch):
    monkeypatch.setattr(ame, "LOG", tmp_path / "log.json")
    edits = tmp_path / "edits"
    edits.mkdir()
    (edits / "b.json").write_text(
        json.dumps({"op": "categorize", "args": {"tx": 3, "category": "Ocio"}, "at": "2"})
    )
    (edits / "a.json").write_text(
        json.dumps({"op": "categorize", "args": {"tx": 3, "category": "Supermercado"}, "at": "1"})
    )
    (edits / "c.json").write_text("not json")
    out = ame.run(edits)
    assert [(o.edit_id, o.ok) for o in out] == [("c", False), ("a", True), ("b", True)]
    assert not list(edits.glob("*.json"))
    assert ame.summary(out) == "PROCESSED c a b"
    with Session(db) as s:
        assert s.get(Transaction, 3).category == "Ocio"  # the later change wins
    assert len(json.loads((tmp_path / "log.json").read_text())) == 3


def test_share_from_the_phone(db):
    assert _apply(db, "share", {"tx": 2, "amount": 12.5}) == "tu parte guardada"
    with Session(db) as s:
        assert s.get(Transaction, 2).my_amount == D("-12.50")
    _apply(db, "share", {"tx": 2, "amount": None})
    with Session(db) as s:
        assert s.get(Transaction, 2).my_amount is None


def test_edits_read_inline_are_staged_safely(db, tmp_path, monkeypatch):
    monkeypatch.setattr(ame, "LOG", tmp_path / "log.json")
    edits = tmp_path / "edits"
    lines = [
        json.dumps(
            {"id": "emuq1", "op": "categorize", "args": {"tx": 3, "category": "Ocio"}, "at": "1"}
        ),
        json.dumps({"id": "../../escape", "op": "review", "args": {"all": True}, "at": "2"}),
        "not json",
    ]
    assert ame.stage(lines, edits) == 1
    assert [p.name for p in edits.glob("*.json")] == ["emuq1.json"]
    out = ame.run(edits)
    assert [(o.edit_id, o.ok) for o in out] == [("emuq1", True)]


def test_an_old_or_malformed_alert_reference_is_rejected(db, tmp_path, monkeypatch):
    with pytest.raises(ame.InvalidEdit):
        _apply(db, "categorize", {"tx": "a:../x", "category": "Ocio"})
    monkeypatch.setattr(ame, "LOG", tmp_path / "log.json")
    edits = tmp_path / "edits"
    old = {"tx": "a:msgGONE001", "category": "Ocio"}
    ame.stage(
        [json.dumps({"id": "e3", "op": "categorize", "args": old, "at": "2020-01-01"})], edits
    )
    assert [(o.edit_id, o.ok) for o in ame.run(edits)] == [("e3", False)]


def test_other_income_to_declare_can_be_added_marked_and_removed(db):
    from core.db.models import OtherIncome

    args = {"date": "2026-11-03", "concept": "Recompensa plataforma", "amount": 25.00}
    assert "añadido" in _apply(db, "income_add", args)
    with Session(db) as s:
        item = s.scalar(select(OtherIncome))
        assert (item.concept, str(item.amount), item.declared) == (
            "Recompensa plataforma",
            "25.00",
            False,
        )
        iid = item.id
    _apply(db, "income", {"id": iid, "declared": True})
    with Session(db) as s:
        assert s.get(OtherIncome, iid).declared
    _apply(db, "income", {"id": iid, "delete": True})
    with Session(db) as s:
        assert s.scalar(select(OtherIncome)) is None
    for bad in (
        {**args, "amount": -5},
        {**args, "concept": "  "},
        {**args, "date": "2999-01-01"},
        {**args, "amount": "abc"},
    ):
        with pytest.raises(ame.InvalidEdit):
            _apply(db, "income_add", bad)
    with pytest.raises(ame.InvalidEdit):
        _apply(db, "income", {"id": iid, "declared": True})  # gone
