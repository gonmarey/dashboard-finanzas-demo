"""Phase 2: statement import, categorisation, no double counting, savings rate (synthetic data)."""

from datetime import date
from decimal import Decimal as D

import pandas as pd
import pytest
from sqlalchemy.orm import Session

from connectors.importers.base import BankRow, Statement
from core import cashflow as cf
from core.categorize import OWN_TRANSFER, Categorizer, Rule, merchant_key
from core.config import load_accounts
from core.db import cashflow_repo as cr
from core.db import repo


def _day(text: str) -> date:
    d, m, y = map(int, text.split("/"))
    return date(y, m, d)


def account_file(_tmp_path, rows, name="cuenta"):
    """A current-account statement (date, value date, concept, amount, balance rows)."""
    return Statement(
        "current",
        [BankRow(_day(r[0]), D(str(r[3])), r[2]) for r in rows],
        balance=D("1234.56"),
        exported_on=date(2026, 9, 30),
    )


def card_file(_tmp_path, rows, name="tarjeta"):
    """A credit-card statement (date, concept, amount rows)."""
    return Statement("card", [BankRow(_day(r[0]), D(str(r[2])), r[1]) for r in rows])


ACCOUNT_ROWS = [
    ["24/09/2026", "24/09/2026", "Nomina Banco", 1950.0, 3000.0],
    [
        "05/09/2026",
        "05/09/2026",
        "Pago Tarjeta Credito Contrato 0000",
        -300.0,
        800,
    ],
    ["10/09/2026", "10/09/2026", "Transferencia Inmediata A Favor De Test Titular", -500.0, 1100],
    ["12/09/2026", "12/09/2026", "Bizum De Amigo Uno Concepto Cena", 20.0, 1120],
    ["11/09/2026", "11/09/2026", "Bizum A Favor De Amigo Dos Concepto Cena", -60.0, 1100],
]
CARD_ROWS = [
    ["03/09/2026", "Supermercado Centro", -100.0],
    ["04/09/2026", "Reparto * Comida Pending", -25.0],
    ["04/09/2026", "Comercio Raro Sl", -40.0],
]


def test_own_transfers_are_internal_both_ways():
    c = Categorizer([], ["Test Titular"])
    assert c.categorize("Transferencia Inmediata A Favor De Test Titular", D(-5))[0] == OWN_TRANSFER
    assert c.categorize("Transferencia De Test Titular, Concepto X", D(5))[0] == OWN_TRANSFER
    assert c.categorize("Transferencia A Favor De Otra Persona", D(-5))[0] is None


def test_user_rules_win_and_direction_is_respected():
    c = Categorizer(
        [Rule("cine", "Ocio", priority=30), Rule("cine centro", "Regalos", "in", 5, "user")]
    )
    assert c.categorize("Cine Centro", D(10))[0] == "Regalos"
    assert c.categorize("Cine Centro", D(-10))[0] == "Ocio"


def test_bizum_follows_its_concept_then_defaults_to_restaurant():
    c = Categorizer(
        [Rule("bizum:festival", "Ocio y cultura", "out", 5, "user")],
        bizum_rules=[
            Rule("re:\\b(regalo)", "Otros ingresos", "in"),
            Rule("re:\\b(regalo)", "Regalos", "out"),
            Rule("re:\\b(copa|copas)", "Ocio y cultura"),
        ],
        bizum_default="Restaurantes",
        bizum_history={"chaqueta": "Ropa"},
    )
    assert c.categorize("Bizum A Favor De Ana Perez: Festival", D(-30))[0] == "Ocio y cultura"
    assert c.categorize("Bizum A Favor De Ana Perez: Regalo Cumple", D(-15))[0] == "Regalos"
    assert c.categorize("Bizum De Ana Perez: regalo cumple", D(15))[0] == "Otros ingresos"
    assert c.categorize("Bizum A Favor De Luis: Copa", D(-10))[0] == "Ocio y cultura"
    assert c.categorize("Bizum A Favor De Luis: Chaqueta", D(-70))[0] == "Ropa"  # history
    assert c.categorize("Bizum A Favor De Luis: Sin Concepto", D(-22))[0] == "Restaurantes"
    assert c.categorize("Bizum De Luis Garcia", D(8))[0] == "Restaurantes"


def test_received_bizums_go_to_bizum_unless_the_user_made_a_rule_for_them():
    c = Categorizer(
        [
            Rule("bizum:cena", "Restaurantes", "out", 5, "user"),
            Rule("bizum:alquiler", "Otros Ingresos", "in", 5, "user"),
        ],
        bizum_rules=[Rule("re:\\b(cena|comida)", "Restaurantes")],
        bizum_default="Restaurantes",
        bizum_received="Bizum recibido",
        bizum_history={"cena": "Restaurantes"},
    )
    assert c.categorize("Bizum A Favor De Ana: Cena", D(-30)) == ("Restaurantes", "user")
    assert c.categorize("Bizum A Favor De Ana", D(-12))[0] == "Restaurantes"  # sent, no concept
    assert c.categorize("Bizum De Ana: Cena", D(30)) == ("Bizum recibido", "rule")
    assert c.categorize("Bizum De Ana: Comida viernes", D(12))[0] == "Bizum recibido"
    assert c.categorize("Bizum De Luis Garcia", D(8))[0] == "Bizum recibido"
    assert c.categorize("Bizum De Luis: Alquiler", D(500)) == ("Otros Ingresos", "user")


def test_new_movements_follow_how_the_user_categorised_that_merchant():
    c = Categorizer(
        [Rule("re:\\b(restaurante|cafe)", "Restaurantes", priority=80)],
        history={"bar ejemplo norte": "Ocio y cultura", "cafe ejemplo": "Ocio y cultura"},
    )
    assert c.categorize("Bar*ejemplo norte", D(-12))[0] == "Ocio y cultura"
    assert c.categorize("Cafe Ejemplo", D(-6))[0] == "Ocio y cultura"  # history beats generic rules
    assert c.categorize("Cafe Central", D(-3))[0] == "Restaurantes"


def test_merchant_key_is_stable():
    assert merchant_key("Reparto * Comida Pending") == "reparto comida"
    assert (
        merchant_key("Recibo Energia Ejemplo, S.a.u., Concepto: Factura 123")
        == "recibo energia ejemplo"
    )


@pytest.fixture
def db(migrated_engine, monkeypatch):
    monkeypatch.setattr(
        cr,
        "load_accounts",
        lambda: load_accounts().model_copy(update={"own_names": ["Test Titular"]}),
    )
    with Session(migrated_engine) as s, s.begin():
        from core.config import AccountCfg, AccountsConfig
        from core.db.models import AccountType

        repo.sync_accounts(
            s,
            AccountsConfig(
                accounts=[
                    AccountCfg(name="Cuenta", institution="B", type=AccountType.CURRENT),
                    AccountCfg(name="Tarjeta", institution="B", type=AccountType.CARD),
                ]
            ),
        )
    return migrated_engine


def _import(engine, st, sha):
    name = "Cuenta" if st.kind == "current" else "Tarjeta"
    with Session(engine) as s, s.begin():
        return cr.import_statement(s, st, name, sha, "test")


def test_month_without_double_counting_card_settlement(db, tmp_path):
    _import(db, account_file(tmp_path, ACCOUNT_ROWS), "a")
    _import(db, card_file(tmp_path, CARD_ROWS), "b")
    with Session(db) as s:
        df = cf.prepare(cr.transactions_frame(s), cr.kinds(), cr.groups())
    m = cf.monthly(df).iloc[0]
    # Expenses = card purchases (165) + Bizum sent (60); NOT the 300 card settlement nor the
    # transfer. The Bizum received (20) is income (category Bizum) until it is recategorised.
    assert m["Ingresos"] == pytest.approx(1950 + 20)
    assert m["Gastos"] == pytest.approx(165 + 60)
    assert m["Tasa de ahorro"] == pytest.approx((1970 - 225) / 1970)


def test_overlapping_statements_do_not_duplicate(db, tmp_path):
    first = _import(db, account_file(tmp_path, ACCOUNT_ROWS[:3], "a.xlsx"), "sha-a")
    second = _import(db, account_file(tmp_path, ACCOUNT_ROWS, "b.xlsx"), "sha-b")
    again = _import(db, account_file(tmp_path, ACCOUNT_ROWS, "b.xlsx"), "sha-b")
    assert (first.new, second.new, second.duplicates) == (3, 2, 3)
    assert again.already_imported


def test_correction_becomes_rule_for_similar_movements(db, tmp_path):
    _import(db, card_file(tmp_path, CARD_ROWS + [["20/09/2026", "Comercio Raro Sl", -10.0]]), "c")
    with Session(db) as s, s.begin():
        df = cr.transactions_frame(s)
        tx_id = int(df[df.description == "Comercio Raro Sl"].id.iloc[0])
        cr.set_category(s, tx_id, "Regalos", as_rule=True)
    with Session(db) as s:
        df = cr.transactions_frame(s)
    assert set(df[df.description == "Comercio Raro Sl"].category) == {"Regalos"}


def test_extra_pay_split_and_rates_with_and_without_bonus():
    tx = pd.DataFrame(
        {
            "date": ["2026-02-24", "2026-02-13", "2026-05-24", "2026-06-24", "2026-06-10"],
            "amount": [2000.0, 10000.0, 2000.0, 4500.0, -1000.0],
            "category": ["Nómina", "Bonus", "Nómina", "Nómina", "Supermercado"],
        }
    )
    df = cf.prepare(
        tx,
        {"Nómina": "income", "Bonus": "income", "Paga extra": "income", "Supermercado": "expense"},
        {},
    )
    m = cf.monthly(df)
    june = m.loc[pd.Period("2026-06")]
    assert (june["Nómina"], june["Paga extra"]) == (2000.0, 2500.0)
    assert m.loc[pd.Period("2026-02"), "Bonus en el mes"]
    assert cf.period_rate(m) == pytest.approx((18500 - 1000) / 18500)
    assert cf.period_rate(m, exclude_bonus=True) == pytest.approx((8500 - 1000) / 8500)


def test_card_safety_net_counts_settlement_only_when_detail_is_missing():
    tx = pd.DataFrame(
        {
            "date": [
                "2026-01-24",
                "2026-01-15",
                "2026-02-02",
                "2026-02-24",
                "2026-03-02",
                "2026-03-24",
            ],
            "amount": [2000.0, -300.0, -300.0, 2000.0, -450.0, 2000.0],
            "category": [
                "Nómina",
                "Supermercado",
                "Pago de tarjeta",
                "Nómina",
                "Pago de tarjeta",
                "Nómina",
            ],
            "account": ["Cta", "Tarjeta", "Cta", "Cta", "Cta", "Cta"],
        }
    )
    kinds = {
        "Nómina": "income",
        "Supermercado": "expense",
        "Pago de tarjeta": "internal",
    }
    df = cf.prepare(tx, kinds, {}, {"Tarjeta"})
    m = cf.monthly(df)
    # January has card detail → its settlement (paid 2 Feb) stays internal.
    assert m.loc[pd.Period("2026-01"), "Gastos"] == pytest.approx(300)
    # February has no card detail → the 2 Mar settlement is February's card spending.
    assert m.loc[pd.Period("2026-02"), "Gastos"] == pytest.approx(450)
    assert cf.undetailed_card_months(df) == [pd.Period("2026-02")]
    assert m.loc[pd.Period("2026-03"), "Gastos"] == pytest.approx(0)


def test_breakdown_groups_expenses_net_and_income_by_category():
    tx = pd.DataFrame(
        {
            "date": ["2026-09-01", "2026-09-02", "2026-09-03", "2026-09-24", "2026-09-05"],
            "amount": [-100.0, -50.0, 20.0, 1950.0, -500.0],
            "category": [
                "Supermercado",
                "Restaurantes",
                "Restaurantes",
                "Nómina",
                "Pago de tarjeta",
            ],
        }
    )
    kinds = {
        "Supermercado": "expense",
        "Restaurantes": "expense",
        "Nómina": "income",
        "Pago de tarjeta": "internal",
    }
    groups = {"Supermercado": "Personal", "Restaurantes": "Ocio"}
    df = cf.prepare(tx, kinds, groups)
    m = pd.Period("2026-09")
    exp = cf.breakdown(df, m, "Gastos")
    assert list(exp["name"]) == ["Personal", "Ocio"]
    assert list(exp["amount"]) == [100.0, 30.0]  # Ocio net of the 20 € refund
    assert list(exp["count"]) == [1, 2]
    assert cf.breakdown(df, m, "Ingresos")["amount"].tolist() == [1950.0]
    assert cf.breakdown(df, m, "No computable")["amount"].tolist() == [500.0]


def test_new_movements_start_unreviewed_and_can_be_marked(db, tmp_path):
    _import(db, card_file(tmp_path, CARD_ROWS), "fresh")
    with Session(db) as s, s.begin():
        df = cr.transactions_frame(s)
        assert not df["reviewed"].any()
        cr.set_category(s, int(df.id.iloc[0]), "Regalos", as_rule=False)  # reviewing = done
        assert cr.mark_reviewed(s) == len(df) - 1
    with Session(db) as s:
        assert cr.transactions_frame(s)["reviewed"].all()


def test_fixed_vs_variable_finds_bills_and_monthly_fees():
    rows = []
    for m in range(1, 7):  # Jan-Jun 2026
        d = f"2026-{m:02d}-05"
        rows += [
            (d, -100.0, "Suministros", "Recibo Energia Demo"),  # fixed category
            (d, -40.0, "Gimnasio", "Recibo Gimnasio Sl, Concepto: Cuota"),  # monthly fee
            (d, -30.0 - 7 * m, "Restaurantes", "Reparto Comida"),  # repeats, amount varies
            (d, -200.0, "Supermercado", "Supermercado Barrio"),
            (f"2026-{m:02d}-20", -200.0, "Supermercado", "Supermercado Barrio"),  # twice a month
        ]
    rows.append(("2026-03-10", -600.0, "Seguro de hogar", "Aseguradora Demo"))  # yearly
    tx = pd.DataFrame(rows, columns=["date", "amount", "category", "description"])
    kinds = {c: "expense" for c in tx["category"]}
    df = cf.prepare(tx, kinds, {})
    v = cf.fixed_vs_variable(
        df, {"Suministros", "Seguro de hogar"}, today=pd.Timestamp("2026-07-15")
    )
    labels = {i.label: round(i.monthly, 2) for i in v.items}
    assert labels == {"Suministros": 100.0, "Seguro de hogar": 100.0, "Gimnasio Sl": 40.0}
    no_hair = cf.fixed_vs_variable(
        df,
        {"Suministros", "Seguro de hogar"},
        today=pd.Timestamp("2026-07-15"),
        variable_categories={"Gimnasio"},
    )
    assert "Gimnasio Sl" not in {i.label for i in no_hair.items}  # variable: never fixed
    assert v.window == 6
    assert v.fixed_avg == pytest.approx(240.0)
    assert v.by_month.loc[pd.Period("2026-03"), "fixed"] == pytest.approx(740.0)


def test_recategorising_always_changes_the_movement(db, tmp_path):
    """Regression 2026-10-02: with 'similar' ticked, nothing changed for movements categorised
    before by a user rule, or whose text has symbols the rule key drops ('Sq *Bar Ejemplo')."""
    rows = CARD_ROWS + [["06/09/2026", "Sq *Bar Ejemplo Sl", -27.0]]
    _import(db, card_file(tmp_path, rows), "c")

    def cat_of(desc):
        with Session(db) as s:
            df = cr.transactions_frame(s)
        return set(df[df.description == desc].category)

    def set_cat(desc, category, similar):
        with Session(db) as s, s.begin():
            df = cr.transactions_frame(s)
            cr.set_category(s, int(df[df.description == desc].id.iloc[0]), category, similar)

    set_cat("Sq *Bar Ejemplo Sl", "Ocio y cultura", True)
    assert cat_of("Sq *Bar Ejemplo Sl") == {"Ocio y cultura"}
    set_cat("Comercio Raro Sl", "Regalos", True)
    set_cat("Comercio Raro Sl", "Ropa", True)  # change it again: the rule and the row follow
    assert cat_of("Comercio Raro Sl") == {"Ropa"}
    set_cat("Supermercado Centro", "Regalos", False)  # a one-off by hand...
    set_cat("Comercio Raro Sl", "Ocio y cultura", True)
    with Session(db) as s, s.begin():
        cr.recategorize(s)
    assert cat_of("Supermercado Centro") == {"Regalos"}  # ...is never overwritten by rules


def test_user_rules_match_whole_words_only():
    """Regression 2026-10-02: a one-word user rule ('once') caught every 'Concepto:' bill."""
    c = Categorizer(
        [Rule("once", "Otros gastos", "out", 5, "user"), Rule("Energia Demo", "Suministros")]
    )
    assert c.categorize("Once", D(-5))[0] == "Otros gastos"
    assert c.categorize("Recibo Energia Demo Clientes, Concepto: Luz", D(-80))[0] == "Suministros"
    assert c.categorize("Bar*ejemplo norte", D(-9))[0] is None
