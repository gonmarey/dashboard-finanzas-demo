from datetime import date

import pandas as pd

from core.anomalies import detect

KINDS = {"Restaurantes": "expense", "Nómina": "income"}


def frame(rows):
    return pd.DataFrame(
        rows, columns=["id", "date", "account", "amount", "description", "category"]
    )


def test_duplicate_only_for_equal_expenses_at_the_same_place_on_the_same_day_not_bizums():
    tx = frame(
        [
            (1, "2026-09-10", "Tarjeta", -25.0, "Reparto * Comida Pending", "Restaurantes"),
            (2, "2026-09-10", "Tarjeta", -25.0, "Reparto * Comida", "Restaurantes"),
            (
                3,
                "2026-09-11",
                "Tarjeta",
                -25.0,
                "Reparto * Comida",
                "Restaurantes",
            ),  # next day: real
            (4, "2026-09-10", "Tarjeta", -25.0, "Cafe Central", "Restaurantes"),  # other place
            (5, "2026-09-12", "Cuenta", 25.0, "Bizum recibido", None),  # not an expense
            (6, "2026-09-12", "Cuenta", 25.0, "Bizum recibido", None),
            (7, "2026-09-13", "Cuenta", -12.0, "Bizum A Favor De Ana: Cena", "Restaurantes"),
            (8, "2026-09-13", "Cuenta", -12.0, "Bizum A Favor De Luis: Cena", "Restaurantes"),
            (9, "2026-09-13", "Cuenta", -12.0, "Bizum A Favor De Ana: Cena", "Restaurantes"),
        ]
    )
    dups = [f for f in detect(tx, KINDS, date(2026, 9, 30)) if f.kind == "duplicate"]
    assert [f.transaction_ids for f in dups] == [(1, 2)]
    assert "dos veces el 10/09" in dups[0].message


def test_unusual_amount_vs_category_history():
    rows = [
        (i, f"2026-0{m}-10", "T", -30.0, f"Rest {i}", "Restaurantes")
        for i, m in enumerate(range(3, 9), start=1)
    ]
    rows.append((99, "2026-09-20", "T", -400.0, "Cena grande", "Restaurantes"))
    found = detect(frame(rows), KINDS, date(2026, 9, 30))
    assert [f.key for f in found if f.kind == "unusual"] == ["unusual:99"]


def test_new_merchant_large_and_unknown_income():
    tx = frame(
        [
            (1, "2026-09-20", "T", -450.0, "Tienda Nueva Sl", None),
            (2, "2026-09-21", "C", 800.0, "Transferencia De Alguien", None),
            (3, "2026-01-05", "T", -500.0, "Viejo Comercio", None),
        ]
    )  # too old
    kinds = sorted(f.kind for f in detect(tx, KINDS, date(2026, 9, 30)))
    assert kinds == ["new_merchant", "unknown_income"]


def test_bizums_never_raise_unusual_amount_alerts():
    rows = [(i, f"2026-09-0{i + 1}", "T", -12.0, f"Rest {i}", "Restaurantes") for i in range(6)]
    rows += [
        (10, "2026-09-20", "Cuenta", -226.0, "Bizum A Favor De Ana: Cena", "Restaurantes"),
        (11, "2026-09-21", "T", -300.0, "Rest Caro", "Restaurantes"),
    ]
    unusual = [f for f in detect(frame(rows), KINDS, date(2026, 9, 30)) if f.kind == "unusual"]
    assert [f.transaction_ids for f in unusual] == [(11,)]
