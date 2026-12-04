"""The dashboard (web/dashboard.html) on localhost, with live data from the configured database.

  uv run python -m app.local_page      → http://localhost:8600   (FINANZAS_PORT to change it)

The page renders a JSON snapshot (jobs.export_mobile.build) read straight from the database;
changes made on the page go through a whitelist of validated operations
(jobs.apply_mobile_edits.apply_edit) and the page reloads its data when they land.

Local only: listens on 127.0.0.1, answers only to localhost Host headers, accepts changes only
from its own page (same-origin POST), and this process may not open any outbound connection
(egress guard). Nothing comes from the internet: the icon font is kept in app/static and the
text uses the Mac's system font.
"""

import json
import logging
import os
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from core import egress
from core.config import CONFIG_DIR
from core.db import cashflow_repo
from core.db.session import ROOT, db_path, session_scope
from core.paths import is_demo
from jobs import apply_mobile_edits as ame
from jobs import export_mobile

log = logging.getLogger("local_page")
HOST = "127.0.0.1"
PORT = int(os.environ.get("FINANZAS_PORT", "8600"))
HOSTS = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}
ORIGINS = {f"http://{h}" for h in HOSTS}
PAGE = ROOT / "web" / "dashboard.html"
MAX_BODY = 64 * 1024
# Google's Material Symbols (Apache 2.0), kept in the project: nothing is loaded from the internet
FONT = Path(__file__).parent / "static" / "material-symbols-rounded.woff2"
CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "font-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)
# GitHub Pages can't send headers: the static demo carries its policy in a <meta> tag
STATIC_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "font-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
    "form-action 'none'"
)
_GOOGLE_FONTS = ('<link rel="preconnect"', '<link rel="stylesheet" href="https://fonts.')
_lock = threading.Lock()
_cache: dict[str, bytes | str] = {}


def stamp() -> str:
    """Changes whenever the data can have changed: the database (and its WAL) or the config."""
    db = db_path()
    paths = [db, db.with_name(db.name + "-wal")]
    paths += sorted(CONFIG_DIR.glob("*.yaml"))
    return str(max((p.stat().st_mtime_ns for p in paths if p.exists()), default=0))


def snapshot() -> tuple[str, bytes]:
    """The phone's snapshot, rebuilt only when the data changed."""
    with _lock:
        now = stamp()
        if _cache.get("stamp") != now:
            data = export_mobile.build()
            _cache["body"] = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
            _cache["stamp"] = now
        return str(_cache["stamp"]), bytes(_cache["body"])  # type: ignore[arg-type]


def page(static: bool = False) -> bytes:
    """The page as a full document, without Google Fonts (the icon font is served alongside).

    Local mode (default): data and changes through this server's API. ``static=True``: the
    read-only online demo (jobs.build_static), which loads snapshot.json next to the page."""
    text = PAGE.read_text(encoding="utf-8")
    lines = [ln for ln in text.splitlines() if not ln.startswith(_GOOGLE_FONTS)]
    if static:
        mode, font = ' data-static="1" data-demo="1"', "fonts/material-symbols.woff2"
        csp = f'<meta http-equiv="Content-Security-Policy" content="{STATIC_CSP}">'
    else:
        mode = ' data-local="1"' + (' data-demo="1"' if is_demo() else "")
        font, csp = "/fonts/material-symbols.woff2", ""
    head = (
        f'<!doctype html><html lang="es" data-theme="light"{mode}><head>'
        '<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f"{csp}<title>Finanzas · demo</title>"
        "<style>@font-face{font-family:'Material Symbols Rounded';font-style:normal;"
        f"font-weight:100 700;font-display:block;src:url({font}) "
        "format('woff2')}</style></head><body>"
    )
    return (head + "\n".join(lines) + "</body></html>").encode()


def apply(op: str, args) -> dict:
    """One change from the page, through the phone's validated operations."""
    try:
        with session_scope() as s:
            detail = ame.apply_edit(s, str(op), args)
        ok = True
    except ame.NotYet:
        ok, detail = False, "ese movimiento aún no está registrado"
    except (ame.InvalidEdit, ValueError) as exc:
        ok, detail = False, str(exc)[:120]
    with session_scope() as s:
        cashflow_repo.sync_alerts(s)
    ame._log([ame.Outcome("local", str(op), ok, detail)])
    return {"ok": ok, "detail": detail}


class Handler(BaseHTTPRequestHandler):
    server_version = "finanzas"
    sys_version = ""

    def log_message(self, fmt, *args):  # quiet: no request log with paths or data
        pass

    def _send(
        self, code: int, body: bytes, ctype: str, extra: dict | None = None, csp: str = CSP
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", csp)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self) -> bool:
        if self.headers.get("Host") in HOSTS:
            return True
        self._send(HTTPStatus.FORBIDDEN, b"", "text/plain")  # DNS rebinding and the like
        return False

    def do_GET(self):
        if not self._host_ok():
            return
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(HTTPStatus.OK, page(), "text/html; charset=utf-8")
        elif path == "/api/snapshot":
            st, body = snapshot()
            self._send(HTTPStatus.OK, body, "application/json", {"X-Stamp": st})
        elif path == "/api/stamp":
            self._send(HTTPStatus.OK, stamp().encode(), "text/plain")
        elif path == "/fonts/material-symbols.woff2":
            self._send(HTTPStatus.OK, FONT.read_bytes(), "font/woff2")
        else:
            self._send(HTTPStatus.NOT_FOUND, b"", "text/plain")

    def _json(self, body: dict) -> None:
        self._send(HTTPStatus.OK, json.dumps(body, ensure_ascii=False).encode(), "application/json")

    def _body(self, ctype: str, limit: int) -> bytes | None:
        """The request body if it has that type and size; otherwise answers and returns None."""
        if not self.headers.get("Content-Type", "").startswith(ctype):
            self._send(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, b"", "text/plain")
            return None
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 < size <= limit:
            self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, b"", "text/plain")
            return None
        return self.rfile.read(size)

    def do_POST(self):
        if not self._host_ok():
            return
        if self.path != "/api/edit" or self.headers.get("Origin") not in ORIGINS:
            self._send(HTTPStatus.FORBIDDEN, b"", "text/plain")
            return
        raw = self._body("application/json", MAX_BODY)
        if raw is None:
            return
        try:
            body = json.loads(raw)
            op, args = body["op"], body.get("args", {})
        except (ValueError, KeyError, TypeError):
            self._send(HTTPStatus.BAD_REQUEST, b"", "text/plain")
            return
        self._json(apply(op, args))


def main() -> None:
    egress.install(())  # this process talks to nobody outside this machine
    with ThreadingHTTPServer((HOST, PORT), Handler) as httpd:
        log.info("http://localhost:%d", PORT)
        httpd.serve_forever()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
