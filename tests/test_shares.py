"""Paying for others: your share of a payment and Bizums that pay you back."""

from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from connectors.importers.base import BankRow, Statement
from core import cashflow as cf
from core.config import AccountCfg, AccountsConfig, CategoriesConfig, Category
from core.db import cashflow_repo as cr
from core.db import repo
from core.db.models import AccountType, Transaction

CATEGORIES = CategoriesConfig(
    categories=[
        Category(name="Nómina", kind="income"),
        Category(name="Restaurantes", kind="expense"),
        Category(name="Bizum recibido", kind="expense"),
    ]
)


@pytest.fixture
def db(migrated_engine, monkeypatch):
    monkeypatch.setattr(cr, "load_categories", lambda: CATEGORIES)
    with Session(migrated_engine) as s, s.begin():
        repo.sync_accounts(
            s,
            AccountsConfig(
                accounts=[AccountCfg(name="Cta", institution="B", type=AccountType.CURRENT)]
            ),
        )
        rows = [
            BankRow(date(2026, 9, 1), D("2000"), "Nomina"),
            BankRow(date(2026, 9, 20), D("-120"), "Restaurante Casa Pepe"),  # id 2
            BankRow(date(2026, 9, 21), D("40"), "Bizum De Amigo Uno"),  # id 3
            BankRow(date(2026, 10, 2), D("40"), "Bizum De Amigo Dos"),  # id 4 (next month)
            BankRow(date(2026, 9, 25), D("-30"), "Restaurante Otro"),  # id 5
        ]
        cr.import_statement(s, Statement("current", rows), "Cta", "sha", "test")
        for tx in s.query(Transaction):
            tx.category = {"N": "Nómina", "R": "Restaurantes", "B": "Bizum recibido"}[
                tx.description[0]
            ]
    return migrated_engine


def _month(engine):
    with Session(engine) as s:
        raw = cr.transactions_frame(s)
    m = cf.monthly(cf.prepare(raw, cr.kinds(), cr.groups()))
    return raw, m


def test_without_links_the_bizums_reduce_the_bizum_category(db):
    _, m = _month(db)
    assert m.loc["2026-09", "Gastos"] == pytest.approx(120 + 30 - 40)


def test_reimbursements_net_the_dinner_in_its_own_month(db):
    with Session(db) as s, s.begin():
        cr.set_reimbursement(s, 3, 2)
        cr.set_reimbursement(s, 4, 2)
    raw, m = _month(db)
    dinner = raw.set_index("id").loc[2]
    assert (dinner["amount"], dinner["bank_amount"]) == (-40.0, -120.0)
    assert m.loc["2026-09", "Gastos"] == pytest.approx(40 + 30)
    assert "2026-10" not in m.index.astype(str)  # the second Bizum is neither income nor expense


def test_my_share_wins_and_is_validated(db):
    with Session(db) as s, s.begin():
        cr.set_my_share(s, 2, D("45.5"))
        cr.set_reimbursement(s, 3, 2)  # linked too: still excluded, the explicit share counts
    raw, m = _month(db)
    assert raw.set_index("id").loc[2, "amount"] == -45.5
    assert m.loc["2026-09", "Gastos"] == pytest.approx(45.5 + 30)
    with Session(db) as s, s.begin():
        with pytest.raises(ValueError):
            cr.set_my_share(s, 2, D("121"))
        with pytest.raises(ValueError):
            cr.set_my_share(s, 3, D("10"))  # an incoming payment has no "share"
        cr.set_my_share(s, 2, None)
    raw, _ = _month(db)
    assert raw.set_index("id").loc[2, "amount"] == -80.0  # back to bank amount net of Bizum


def test_reimbursements_cannot_exceed_the_payment_or_link_wrongly(db):
    with Session(db) as s, s.begin():
        with pytest.raises(ValueError):
            cr.set_reimbursement(s, 3, 5)  # 40 back on a 30 € payment
        cr.set_reimbursement(s, 3, 2)
        cr.set_reimbursement(s, 4, 2)
        with pytest.raises(ValueError):
            cr.set_reimbursement(s, 2, 5)  # a payment cannot be a reimbursement
        with pytest.raises(ValueError):
            cr.set_reimbursement(s, 4, 3)  # nor reimburse an incoming payment
        cr.set_reimbursement(s, 4, None)  # unlink
    raw, _ = _month(db)
    assert raw.set_index("id").loc[2, "amount"] == -80.0
