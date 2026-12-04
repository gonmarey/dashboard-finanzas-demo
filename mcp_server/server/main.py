"""Finanzas (solo lectura): MCP server over stdio for Claude Desktop.

It exposes the dashboard's data from ONE local JSON file written by jobs/export_mcp.py
(<data dir>/mcp/finanzas.json; in this repository, the synthetic demo_data/). By design it:

- only reads that file: it never opens the database, writes nothing, has no write tool;
- holds no credentials, keys or tokens of any kind;
- opens no network connection and no port: it talks to Claude Desktop through stdin/stdout only;
- uses only Python's standard library (3.9+), so there is nothing to install.

Usage (what Claude Desktop runs): python3 main.py --data /path/to/finanzas.json
"""

import argparse
import contextlib
import json
import os
import stat
import sys
from datetime import date, datetime

SERVER = {"name": "finanzas-dashboard", "version": "1.0.1"}
PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
_HERE = os.path.dirname(os.path.abspath(__file__))
# Default data file: the demo data packed inside the .mcpb, or the repository's demo_data/ when
# run from a checkout. Real data is always chosen explicitly (--data / the extension setting).
DEFAULT_CANDIDATES = (
    os.path.join(_HERE, os.pardir, "data", "finanzas.json"),
    os.path.join(_HERE, os.pardir, os.pardir, "demo_data", "mcp", "finanzas.json"),
)
DEFAULT_DATA = os.path.normpath(
    next((c for c in DEFAULT_CANDIDATES if os.path.isfile(c)), DEFAULT_CANDIDATES[-1])
)
MAX_BYTES = 5 * 1024 * 1024  # the file is a few KB; anything bigger is not ours
SCHEMA = 1
READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

TOOLS = [
    {
        "name": "get_positions",
        "title": "Posiciones",
        "description": (
            "Posiciones actuales de la cartera y la liquidez: nombre, ISIN, plataforma, valor en "
            "euros, peso sobre el patrimonio neto (0-1), plusvalía y fecha del dato (del precio o "
            "del saldo). Ordenadas de mayor a menor valor."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"title": "Posiciones", **READ_ONLY},
    },
    {
        "name": "get_net_worth_history",
        "title": "Evolución del patrimonio",
        "description": (
            "Patrimonio neto al cierre de cada mes (último día): total, invertido y liquidez en "
            "euros, más el de hoy (en_curso). 'estimado' marca meses con liquidez estimada."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "desde": {
                    "type": "string",
                    "pattern": r"^\d{4}-\d{2}$",
                    "description": "Primer mes (AAAA-MM). Opcional.",
                },
                "hasta": {
                    "type": "string",
                    "pattern": r"^\d{4}-\d{2}$",
                    "description": "Último mes (AAAA-MM). Opcional.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": {"title": "Evolución del patrimonio", **READ_ONLY},
    },
    {
        "name": "get_cashflow",
        "title": "Ingresos, gastos y ahorro del mes",
        "description": (
            "Ingresos, gastos y ahorro (ingresos - gastos) de un mes en euros, con la tasa de "
            "ahorro (0-1) y lo aportado a inversión. Sin 'mes', el mes en curso."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mes": {
                    "type": "string",
                    "pattern": r"^\d{4}-\d{2}$",
                    "description": "Mes en formato AAAA-MM, p. ej. 2026-10.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": {"title": "Ingresos, gastos y ahorro", **READ_ONLY},
    },
    {
        "name": "get_last_update",
        "title": "Última actualización",
        "description": (
            "Cuándo se generaron estos datos, a qué fecha están los precios, la última lectura "
            "correcta de cada fuente (precios, banco, correos, móvil) y los avisos activos."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"title": "Última actualización", **READ_ONLY},
    },
]


class ToolError(Exception):
    """A problem to tell the model (shown as a tool error, not a protocol error)."""


def data_path(given) -> str:
    """The configured file, or the default (demo) one when the setting is empty or points to
    something that can't be it (e.g. the .mcpb picked by mistake in the file chooser)."""
    given = os.path.expanduser(str(given or "").strip())
    return given if given.lower().endswith(".json") else os.path.expanduser(DEFAULT_DATA)


def load(path: str) -> dict:
    """The data file, read-only and checked. Read on every call, so it is always the latest."""
    try:
        st = os.stat(path)
    except OSError:
        raise ToolError(
            f"No encuentro el archivo de datos ({path}). Lo genera el dashboard "
            "(uv run python -m jobs.export_mcp); revisa la ruta en la configuración de la "
            "extensión."
        ) from None
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BYTES:
        raise ToolError("El archivo de datos no es válido.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        raise ToolError(
            "No se pudo leer el archivo de datos (¿se está escribiendo?). Reinténtalo."
        ) from None
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise ToolError("El archivo de datos tiene un formato que esta versión no conoce.")
    return data


def age_hours(stamp):
    try:
        return round((datetime.now() - datetime.fromisoformat(stamp)).total_seconds() / 3600, 1)
    except (TypeError, ValueError):
        return None


def get_positions(data: dict, args: dict) -> dict:
    return {
        "datos_de": data.get("datos_de"),
        "patrimonio_neto_eur": data.get("patrimonio_neto_eur"),
        "posiciones": data.get("posiciones", []),
        "nota": "peso = valor / patrimonio neto; fecha_dato = día del precio o del saldo usado.",
    }


def get_net_worth_history(data: dict, args: dict) -> dict:
    rows = data.get("patrimonio_mensual", [])
    lo, hi = args.get("desde"), args.get("hasta")
    if lo:
        rows = [r for r in rows if r.get("mes", "") >= lo]
    if hi:
        rows = [r for r in rows if r.get("mes", "") <= hi]
    return {"datos_de": data.get("datos_de"), "meses": rows}


def get_cashflow(data: dict, args: dict) -> dict:
    rows = data.get("flujo_mensual", [])
    month = args.get("mes") or date.today().strftime("%Y-%m")
    for r in rows:
        if r.get("mes") == month:
            return {"datos_de": data.get("datos_de"), **r}
    have = [r.get("mes") for r in rows]
    span = f"de {have[0]} a {have[-1]}" if have else "ninguno"
    raise ToolError(f"No hay datos de {month}. Meses disponibles: {span}.")


def get_last_update(data: dict, args: dict) -> dict:
    return {
        "datos_de": data.get("datos_de"),
        "horas_desde_datos": age_hours(data.get("datos_de")),
        "precios_a": data.get("precios_a"),
        "ultimas_lecturas_correctas": data.get("ultimas_actualizaciones", {}),
        "avisos": data.get("avisos", []),
    }


HANDLERS = {
    "get_positions": get_positions,
    "get_net_worth_history": get_net_worth_history,
    "get_cashflow": get_cashflow,
    "get_last_update": get_last_update,
}


def check_args(name: str, args) -> dict:
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ToolError("Los argumentos deben ser un objeto.")
    schema = next(t["inputSchema"] for t in TOOLS if t["name"] == name)
    allowed = schema["properties"]
    extra = set(args) - set(allowed)
    if extra:
        raise ToolError(f"Argumentos no admitidos: {', '.join(sorted(extra))}.")
    for key, value in args.items():
        if value is None:
            continue
        if not (
            isinstance(value, str)
            and len(value) == 7
            and value[4] == "-"
            and value[:4].isdigit()
            and value[5:].isdigit()
            and 1 <= int(value[5:]) <= 12
        ):
            raise ToolError(f"'{key}' debe ser un mes AAAA-MM, p. ej. 2026-10.")
    return {k: v for k, v in args.items() if v is not None}


def call_tool(path: str, params: dict) -> dict:
    name = params.get("name")
    if name not in HANDLERS:
        raise LookupError(name)
    try:
        args = check_args(name, params.get("arguments"))
        result = HANDLERS[name](load(path), args)
    except ToolError as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    text = json.dumps(result, ensure_ascii=False, indent=1)
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": result,
        "isError": False,
    }


def handle(path: str, msg: dict):
    """One JSON-RPC message → the response to send, or None for notifications."""
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    is_request = "id" in msg and method is not None

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def fail(code, message):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}

    if not is_request:
        return None  # notifications (initialized, cancelled…) and stray responses
    if method == "initialize":
        asked = params.get("protocolVersion")
        return ok(
            {
                "protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER,
                "instructions": (
                    "Datos del dashboard de finanzas personales, solo lectura. Importes en euros; "
                    "pesos y tasas en tanto por uno. Mira get_last_update si importa la frescura."
                ),
            }
        )
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        if not isinstance(params, dict):
            return fail(-32602, "params inválidos")
        try:
            return ok(call_tool(path, params))
        except LookupError:
            return fail(-32602, f"Herramienta desconocida: {params.get('name')}")
    if method in ("resources/list", "prompts/list"):
        return ok({method.split("/")[0]: []})
    return fail(-32601, f"Método no soportado: {method}")


def error_reply(code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}


def serve(path: str, stdin=None, stdout=None) -> None:
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = error_reply(-32700, "JSON inválido")
        else:
            if isinstance(msg, list):  # batches (older protocol versions)
                replies = [r for r in (handle(path, m) for m in msg if isinstance(m, dict)) if r]
                reply = replies or None
            elif isinstance(msg, dict):
                reply = handle(path, msg)
            else:
                reply = error_reply(-32600, "Petición inválida")
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            stdout.flush()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--data",
        default=DEFAULT_DATA,
        help="ruta de finanzas.json (por defecto, los datos de demo)",
    )
    path = data_path(ap.parse_args().data)
    with contextlib.suppress(KeyboardInterrupt, BrokenPipeError):
        serve(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
