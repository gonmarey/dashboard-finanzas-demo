"""Generate the synthetic demo data: a fictional person, 24 months of money in and out, a
generic mixed portfolio and its net worth over time, written with the dashboard's database schema.

    uv run python generate_demo_data.py                 # 24 months up to today → demo_data/
    uv run python generate_demo_data.py --end 2026-11-30 --months 24 --seed 7

Everything is a generic textbook example invented from scratch with a fixed seed: the person, the
employer, the merchants, the instruments (ISINs start with "ZZ", which is no country) and every
amount. Nothing is read from, scaled from or perturbed from anyone's real figures. The same seed,
end date and number of months always produce the same data.

It only ever writes the repository's demo_data/ folder: if FINANZAS_DATA_DIR points anywhere
else, it refuses to run, so it can never overwrite a real database.
"""

import argparse
import calendar
import hashlib
import math
import random
import shutil
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from alembic import command
from alembic.config import Config

from connectors.importers.base import Acquisition, BankRow, Statement
from connectors.prices.base import PricePoint
from core.config import load_accounts, load_instruments
from core.db import cashflow_repo, repo, tax_repo
from core.db.models import LotOrigin, Transaction
from core.db.session import ROOT, get_engine, session_scope
from core.paths import DEMO_DATA_DIR, data_dir

CENT = Decimal("0.01")
ACCOUNT, BROKER = "Cuenta corriente", "Bróker"
HOLDER = "Alex Ejemplo"
EQUITY_FUND, BOND_FUND, REIT, STOCK = "ZZEJRVG00001", "ZZEJRFE00002", "ZZEJINM00003", "ZZEJACC00004"
BENCHMARK = "ZZEJBMK00005"

# instrument → (first price, annual drift, annual volatility)
PRICES = {
    EQUITY_FUND: (100.0, 0.07, 0.15),
    BOND_FUND: (50.0, 0.025, 0.05),
    REIT: (30.0, 0.05, 0.18),
    STOCK: (20.0, 0.06, 0.25),
    BENCHMARK: (100.0, 0.055, 0.10),
}
MONTHLY = Decimal(500)  # monthly contribution, split as a textbook 50/30/5 mix plus cash
SPLIT = {EQUITY_FUND: Decimal("0.60"), BOND_FUND: Decimal("0.32"), REIT: Decimal("0.08")}
STARTING_LOTS = {  # euros invested before the first month shown
    EQUITY_FUND: Decimal(12000),
    BOND_FUND: Decimal(7000),
    REIT: Decimal(1200),
    STOCK: Decimal(2000),
}

# Everyday card purchases, charged to the current account: (descriptions, min €, max €, per month)
PURCHASES = [
    (("Supermercado Ejemplo", "Mercado Municipal Ejemplo", "Panaderia Ejemplo"), 12, 75, 9),
    (("Restaurante Ejemplo", "Cafeteria Ejemplo", "Pizzeria Ejemplo", "Taberna Ejemplo"), 8, 45, 5),
    (("Taxi Ejemplo", "Vtc Ejemplo"), 7, 22, 1.5),
    (("Cine Ejemplo", "Teatro Ejemplo", "Museo Ejemplo", "Libreria Ejemplo"), 8, 30, 1.5),
    (("Farmacia Ejemplo", "Optica Ejemplo"), 5, 40, 0.8),
    (("Moda Ejemplo", "Zapateria Ejemplo"), 20, 80, 1),
    (("Electronica Ejemplo", "Muebles Ejemplo", "Ferreteria Ejemplo"), 15, 120, 0.7),
]
SUBSCRIPTIONS = [
    ("Streaming Ejemplo", Decimal("9.99"), 5),
    ("Musica Online Ejemplo", Decimal("10.99"), 15),
]
TRAVEL_MONTHS = {4, 8}
FRIENDS = ("Persona Uno", "Persona Dos", "Persona Tres")


@dataclass
class Ledger:
    rows: list[BankRow]

    def add(self, on: date, amount, description: str) -> None:
        amt = Decimal(str(amount)).quantize(CENT, ROUND_HALF_UP)
        self.rows.append(BankRow(on, amt, description))


def _months(end: date, n: int) -> list[tuple[int, int]]:
    y, m = end.year, end.month
    out = []
    for _ in range(n):
        out.append((y, m))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return out[::-1]


def _day(y: int, m: int, d: int) -> date:
    return date(y, m, min(d, calendar.monthrange(y, m)[1]))


def price_paths(start: date, end: date, rng: random.Random) -> dict[str, dict[date, Decimal]]:
    """Geometric random walks on business days."""
    out = {}
    for iid, (p0, mu, sigma) in PRICES.items():
        p, day, path = p0, start, {}
        while day <= end:
            if day.weekday() < 5:
                p *= math.exp((mu - sigma**2 / 2) / 252 + sigma / math.sqrt(252) * rng.gauss(0, 1))
                path[day] = Decimal(str(round(p, 4)))
            day += timedelta(days=1)
        out[iid] = path
    return out


def price_on(path: dict[date, Decimal], day: date) -> tuple[date, Decimal]:
    """The first price on or after ``day`` (an order placed at the weekend fills on Monday);
    a day after the last price gets a date past the end, which callers skip."""
    d, last = day, max(path)
    while d not in path and d <= last:
        d += timedelta(days=1)
    return (d, path[d]) if d in path else (d, path[last])


def cash_flows(months: list[tuple[int, int]], end: date, rng: random.Random) -> Ledger:
    led = Ledger([])
    salary = Decimal(2300)
    for i, (y, m) in enumerate(months):
        if i == 12:
            salary = Decimal(2380)  # a yearly pay review

        def r(lo, hi):
            return round(rng.uniform(lo, hi), 2)

        # --- income
        led.add(_day(y, m, 28), salary, "Nomina Empresa Ejemplo Sl")
        if rng.random() < 0.25:
            led.add(_day(y, m, rng.randint(10, 25)), r(150, 450), "Factura Cliente Ejemplo")
        if m == 7:
            led.add(_day(y, m, 15), r(80, 300), "Devolucion Hacienda Irpf")

        # --- home and fixed costs
        led.add(_day(y, m, 1), -850, "Alquiler Vivienda Calle Ejemplo")
        cold = m in (12, 1, 2)
        led.add(_day(y, m, 9), -r(55, 90) if cold else -r(30, 55), "Recibo Electricidad Ejemplo")
        if m % 2 == 0:
            led.add(_day(y, m, 18), -r(20, 35), "Recibo Agua Ejemplo")
        led.add(_day(y, m, 12), -29.90, "Recibo Operadora Ejemplo")
        led.add(_day(y, m, 2), -34.90, "Recibo Gimnasio Ejemplo")
        led.add(_day(y, m, 3), -54.60, "Abono Transporte Ejemplo")
        if m == 5:
            led.add(_day(y, m, 20), -r(140, 180), "Recibo Seguro Hogar Ejemplo")
        if m == 1:
            led.add(_day(y, m, 15), -36, "Comision Mantenimiento Cuenta")
        led.add(_day(y, m, 4), -MONTHLY, "Aportacion Broker Ejemplo")

        # --- everyday card purchases
        for names, lo, hi, per_month in PURCHASES:
            n = int(per_month) + (rng.random() < per_month - int(per_month))
            for _ in range(n):
                led.add(
                    _day(y, m, rng.randint(1, 28)),
                    -r(lo, hi),
                    f"Compra Tarjeta {rng.choice(names)}",
                )
        for name, fee, d in SUBSCRIPTIONS:
            led.add(_day(y, m, d), -fee, f"Compra Tarjeta {name}")
        if m in TRAVEL_MONTHS:
            for desc, lo, hi in (
                ("Aerolinea Ejemplo Billetes", 90, 220),
                ("Hotel Ejemplo", 150, 380),
            ):
                led.add(_day(y, m, rng.randint(5, 20)), -r(lo, hi), f"Compra Tarjeta {desc}")
        if m == 12:
            led.add(_day(y, m, 20), -r(40, 120), "Compra Tarjeta Jugueteria Ejemplo")
        if i >= len(months) - 2:  # a shop no rule knows: it waits for review
            led.add(
                _day(y, m, rng.randint(1, 25)), -r(12, 60), "Compra Tarjeta Comercio Desconocido Sl"
            )

        # --- Bizum with friends
        for _ in range(rng.choice((0, 1, 2))):
            who = rng.choice(FRIENDS)
            if rng.random() < 0.5:
                what = rng.choice(("Cena", "Regalo Cumple", "Entradas"))
                led.add(
                    _day(y, m, rng.randint(1, 28)),
                    -r(8, 40),
                    f"Bizum A Favor De {who} Concepto {what}",
                )
            else:
                led.add(_day(y, m, rng.randint(1, 28)), r(8, 35), f"Bizum De {who} Concepto Cena")

    led.rows = sorted((x for x in led.rows if x.booked_on <= end), key=lambda x: x.booked_on)
    return led


def _units(eur: Decimal, px: Decimal) -> Decimal:
    return (eur / px).quantize(Decimal("0.001"))


def acquisitions(months, start: date, end: date, paths) -> list[Acquisition]:
    out = []
    for iid, eur in STARTING_LOTS.items():
        on, px = price_on(paths[iid], start)
        out.append(
            Acquisition(iid, BROKER, on, _units(eur, px), eur, LotOrigin.BUY, f"demo:start:{iid}")
        )
    for y, m in months:
        for iid, share in SPLIT.items():
            on, px = price_on(paths[iid], _day(y, m, 4) + timedelta(days=2))
            if on > end:
                continue
            eur = (MONTHLY * share).quantize(CENT)
            out.append(
                Acquisition(
                    iid, BROKER, on, _units(eur, px), eur, LotOrigin.BUY, f"demo:{iid}:{y}-{m:02d}"
                )
            )
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--end",
        type=date.fromisoformat,
        default=date.today(),
        help="last day with data (default: today)",
    )
    ap.add_argument("--months", type=int, default=24)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()

    if data_dir() != DEMO_DATA_DIR:
        raise SystemExit(
            "FINANZAS_DATA_DIR points at another folder: this script only writes the demo data "
            "(demo_data/). Unset it to generate the demo."
        )
    rng = random.Random(args.seed)
    months = _months(args.end, args.months)
    start = date(*months[0], 1) - timedelta(days=1)  # positions exist before the first month
    shutil.rmtree(DEMO_DATA_DIR, ignore_errors=True)

    cfg = Config(str(ROOT / "alembic.ini"))
    with get_engine().begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "head")

    paths = price_paths(start - timedelta(days=7), args.end, rng)
    ledger = cash_flows(months, args.end, rng)
    with session_scope() as s:
        repo.sync_instruments(s, load_instruments())
        repo.sync_accounts(s, load_accounts())
        for iid, path in paths.items():
            repo.upsert_prices(
                s, iid, [PricePoint(d, p, "EUR") for d, p in sorted(path.items())], "demo"
            )
        repo.upsert_acquisitions(s, acquisitions(months, start, args.end, paths))
        # one partial sale of the shares halfway through, so the tax view has a realised result
        sale_on, px = price_on(paths[STOCK], _day(*months[len(months) // 2], 14))
        units = Decimal(30)
        tax_repo.register_sale(
            s, STOCK, sale_on, units, (units * px).quantize(CENT), "demo:sale:stock"
        )
        ledger.add(sale_on + timedelta(days=2), units * px, "Venta Broker Ejemplo")
        ledger.rows.sort(key=lambda x: x.booked_on)

        balance = Decimal(6000) + sum((x.amount for x in ledger.rows), Decimal(0))
        sha = hashlib.sha256(f"demo|{args.seed}|{ACCOUNT}".encode()).hexdigest()
        st = Statement("current", ledger.rows, balance=balance, exported_on=args.end)
        cashflow_repo.import_statement(s, st, ACCOUNT, sha, "csv:demo")
        s.flush()
        recent = args.end - timedelta(days=6)
        old = s.query(Transaction.id).filter(Transaction.booked_on < recent).all()
        cashflow_repo.mark_reviewed(s, [i for (i,) in old])
        cashflow_repo.sync_alerts(s)

    from jobs import export_mcp, export_mobile  # after the database exists

    data = export_mobile.run()
    _, v, summary = export_mobile.build_parts()
    export_mcp.write(data, v, summary)
    print(
        f"Demo data written to {DEMO_DATA_DIR} (net worth {data['net_worth']:,.0f} €, "
        f"{len(data['movements'])} movements in the snapshot)"
    )


if __name__ == "__main__":
    main()
