"""The local MCP server (mcp_server/): read-only, offline, stdlib-only, and its data file."""

import ast
import json
import subprocess
import sys
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from jobs import export_mcp

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "mcp_server" / "server" / "main.py"
MANIFEST = ROOT / "mcp_server" / "manifest.json"
EXPECTED = {"get_positions", "get_net_worth_history", "get_cashflow", "get_last_update"}

DATA = {
    "schema": 1,
    "datos_de": "2026-11-27T10:00",
    "precios_a": "2026-11-25",
    "patrimonio_neto_eur": 1000.0,
    "posiciones": [
        {
            "nombre": "Fondo",
            "isin": "ZZEJRVG00001",
            "plataforma": "Bróker Ejemplo",
            "valor_eur": 800.0,
            "peso": 0.8,
            "fecha_dato": "2026-11-25",
        },
        {
            "nombre": "Liquidez · Banco",
            "isin": None,
            "plataforma": "Banco",
            "valor_eur": 200.0,
            "peso": 0.2,
            "fecha_dato": "2026-11-27",
        },
    ],
    "patrimonio_mensual": [
        {"mes": "2026-09", "total_eur": 900.0},
        {"mes": "2026-10", "total_eur": 950.0},
        {"mes": "2026-11", "total_eur": 1000.0, "en_curso": True},
    ],
    "flujo_mensual": [
        {"mes": "2026-10", "ingresos_eur": 3000.0, "gastos_eur": 1000.0, "ahorro_eur": 2000.0},
    ],
    "ultimas_actualizaciones": {"precios": "2026-11-26T21:37"},
    "avisos": [],
}


def run_server(python: str, data_file: Path, messages: list[dict]) -> list[dict]:
    lines = "".join(json.dumps(m) + "\n" for m in messages)
    out = subprocess.run(
        [python, str(SERVER), "--data", str(data_file)],
        input=lines,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return [json.loads(x) for x in out.stdout.splitlines() if x.strip()]


def session(data_file: Path, python: str = sys.executable) -> dict:
    msgs = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_cashflow", "arguments": {"mes": "2026-10"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "get_cashflow", "arguments": {"mes": "2020-01"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "get_net_worth_history", "arguments": {"desde": "2026-10"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "get_positions", "arguments": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "delete_everything", "arguments": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {"name": "get_cashflow", "arguments": {"mes": "../../etc"}},
        },
        {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "get_last_update"}},
    ]
    replies = run_server(python, data_file, msgs)
    assert len(replies) == 9  # the notification gets no answer
    return {r["id"]: r for r in replies}


@pytest.fixture
def data_file(tmp_path):
    f = tmp_path / "finanzas.json"
    f.write_text(json.dumps(DATA))
    return f


def test_protocol_and_tools(data_file):
    r = session(data_file)
    assert r[1]["result"]["protocolVersion"] == "2025-06-18"
    tools = r[2]["result"]["tools"]
    assert {t["name"] for t in tools} == EXPECTED
    assert all(
        t["annotations"]["readOnlyHint"] and not t["annotations"]["destructiveHint"] for t in tools
    )
    cash = r[3]["result"]["structuredContent"]
    assert (cash["ingresos_eur"], cash["gastos_eur"], cash["ahorro_eur"]) == (
        3000.0,
        1000.0,
        2000.0,
    )
    assert r[4]["result"]["isError"] and "2026-10" in r[4]["result"]["content"][0]["text"]
    assert [m["mes"] for m in r[5]["result"]["structuredContent"]["meses"]] == [
        "2026-10",
        "2026-11",
    ]
    pos = r[6]["result"]["structuredContent"]["posiciones"]
    assert pos[0]["isin"] == "ZZEJRVG00001" and pos[0]["fecha_dato"] == "2026-11-25"
    assert r[7]["error"]["code"] == -32602
    assert r[8]["result"]["isError"]
    assert r[9]["result"]["structuredContent"]["precios_a"] == "2026-11-25"


def test_missing_file_is_a_tool_error_not_a_crash(tmp_path):
    r = session(tmp_path / "nope.json")
    assert r[3]["result"]["isError"]
    assert "No encuentro el archivo" in r[3]["result"]["content"][0]["text"]


@pytest.mark.skipif(not Path("/usr/bin/python3").exists(), reason="macOS system Python")
def test_runs_on_the_macs_own_python(data_file):
    """Claude Desktop runs `python3`: the system one is 3.9, with nothing installed."""
    r = session(data_file, python="/usr/bin/python3")
    assert r[3]["result"]["structuredContent"]["ahorro_eur"] == 2000.0


def test_server_is_offline_read_only_and_stdlib_only():
    tree = ast.parse(SERVER.read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"argparse", "contextlib", "json", "os", "stat", "sys", "datetime"}
    calls = {
        n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
    }
    builtin_open = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "open"
    ]
    assert not builtin_open  # the only open is os.open(path, O_RDONLY | O_NOFOLLOW)
    assert not calls & {
        "remove",
        "unlink",
        "rename",
        "replace",
        "system",
        "popen",
        "makedirs",
        "mkdir",
        "rmdir",
        "chmod",
        "exec",
        "eval",
    }
    source = SERVER.read_text()
    assert "O_RDONLY" in source and "O_WRONLY" not in source and "O_RDWR" not in source


def test_manifest_matches_the_server():
    m = json.loads(MANIFEST.read_text())
    for key in ("manifest_version", "name", "version", "description", "author", "server"):
        assert key in m
    assert {t["name"] for t in m["tools"]} == EXPECTED
    assert (ROOT / "mcp_server" / m["server"]["entry_point"]).exists()
    assert "${user_config.data_file}" in m["server"]["mcp_config"]["args"]
    assert not any(c.get("sensitive") for c in m["user_config"].values())  # no secrets asked


def test_bundle_holds_only_the_extension(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "mcp_server"))
    try:
        import build_mcpb
    finally:
        sys.path.pop(0)
    demo = tmp_path / "demo.json"
    demo.write_text("{}")
    monkeypatch.setattr(build_mcpb, "DIST", tmp_path)
    monkeypatch.setattr(build_mcpb, "DEMO_DATA", demo)  # only ever the demo data file
    assert build_mcpb.main() == 0
    (bundle,) = tmp_path.glob("*.mcpb")
    with zipfile.ZipFile(bundle) as z:
        names = sorted(z.namelist())
    assert names == ["data/finanzas.json", "icon.png", "manifest.json", "server/main.py"]
    assert build_mcpb.DEMO_DATA.name == "demo.json"
    assert "demo_data" in str(build_mcpb.HERE.parent / "demo_data")


def test_data_file_from_the_dashboard(tmp_path, monkeypatch):
    info = SimpleNamespace(id="ZZEJRVG00001", name="Fondo", type="fund")
    reit = SimpleNamespace(id="ZZEJINM00003", name="ETF inmobiliario", type="etf")
    quote = SimpleNamespace(price=Decimal("10"), on=date(2026, 11, 25), source="broker")
    pos = [
        SimpleNamespace(
            instrument=info,
            platform="Bróker Ejemplo",
            units=Decimal(80),
            quote=quote,
            value=Decimal(800),
            cost=Decimal(700),
            gain=Decimal(100),
            gain_pct=Decimal("0.142857"),
        ),
        SimpleNamespace(
            instrument=reit,
            platform="Bróker Ejemplo",
            units=Decimal("0.001"),
            quote=None,
            value=None,
            cost=None,
            gain=None,
            gain_pct=None,
        ),
    ]
    cash = [
        SimpleNamespace(
            name="Cuenta corriente",
            institution="Banco Ejemplo",
            as_of=date(2026, 11, 27),
            amount=Decimal(200),
            source="bank_api",
        )
    ]
    v = SimpleNamespace(positions=pos, cash=cash, net_worth=Decimal(1000))
    summary = pd.DataFrame(
        {
            "Ingresos": [3000.0],
            "Gastos": [1000.0],
            "Ahorro": [2000.0],
            "Tasa de ahorro": [2 / 3],
            "Aportado a inversión": [500.0],
        },
        index=pd.PeriodIndex(["2026-10"], freq="M"),
    )
    data = {
        "generated_at": "2026-11-27T10:00",
        "prices_as_of": "2026-11-25",
        "net_worth": 1000.0,
        "net_worth_months": [
            {
                "key": "2026-10",
                "d": "2026-10-31",
                "total": 950.0,
                "invested": 800.0,
                "cash": 150.0,
                "estimated": False,
            }
        ],
        "problems": ["aviso"],
    }
    monkeypatch.setattr(export_mcp, "OUT", tmp_path / "mcp" / "finanzas.json")
    monkeypatch.setattr(export_mcp, "last_runs", lambda: {"precios": "2026-11-26T21:37"})
    assert export_mcp.write(data, v, summary)
    assert not export_mcp.write({**data, "generated_at": "2026-11-27T10:05"}, v, summary)
    out = json.loads(export_mcp.OUT.read_text())
    assert (export_mcp.OUT.stat().st_mode & 0o777) == 0o600
    fund, cash_row, reit_row = out["posiciones"]
    assert (fund["isin"], fund["plataforma"], fund["peso"], fund["fecha_dato"]) == (
        "ZZEJRVG00001",
        "Bróker Ejemplo",
        0.8,
        "2026-11-25",
    )
    assert cash_row["isin"] is None and cash_row["fecha_dato"] == "2026-11-27"
    assert reit_row["isin"] == "ZZEJINM00003" and reit_row["valor_eur"] is None
    assert out["flujo_mensual"][0]["ahorro_eur"] == 2000.0
    assert "IBAN" not in json.dumps(out) and out["avisos"] == ["aviso"]
    # and the server reads it
    r = session(export_mcp.OUT)
    assert r[3]["result"]["structuredContent"]["ahorro_eur"] == 2000.0


def test_a_wrong_pick_in_the_settings_falls_back_to_the_usual_file(tmp_path, monkeypatch):
    sys.path.insert(0, str(SERVER.parent))
    try:
        import main as server
    finally:
        sys.path.pop(0)
    usual = server.os.path.expanduser(server.DEFAULT_DATA)
    assert server.data_path("/home/x/Desktop/finanzas-dashboard-1.0.0.mcpb") == usual
    assert server.data_path("") == usual
    assert server.data_path(str(tmp_path / "f.json")) == str(tmp_path / "f.json")
