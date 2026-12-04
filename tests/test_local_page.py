"""The dashboard page served locally, with nothing from the internet."""

import threading
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

import pytest

from app import local_page


def test_the_page_is_served_in_local_mode_without_google_fonts():
    html = local_page.page().decode()
    assert 'data-local="1"' in html and 'data-theme="light"' in html
    assert "fonts.googleapis" not in html and "fonts.gstatic" not in html
    assert "/fonts/material-symbols.woff2" in html


@pytest.fixture
def server(monkeypatch):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), local_page.Handler)
    port = httpd.server_address[1]
    monkeypatch.setattr(local_page, "HOSTS", {f"localhost:{port}"})
    monkeypatch.setattr(local_page, "ORIGINS", {f"http://localhost:{port}"})
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield port
    httpd.shutdown()


def _req(port, method, path, host=None, headers=None, body=None):
    conn = HTTPConnection("127.0.0.1", port, timeout=10)
    conn.putrequest(method, path, skip_host=True)
    conn.putheader("Host", host or f"localhost:{port}")
    for k, v in (headers or {}).items():
        conn.putheader(k, v)
    if body is not None:
        conn.putheader("Content-Length", str(len(body)))
    conn.endheaders(body)
    res = conn.getresponse()
    return res.status, res.read()


def test_only_localhost_and_its_own_page_can_talk_to_it(server):
    assert _req(server, "GET", "/")[0] == 200
    assert _req(server, "GET", "/", host="evil.example")[0] == 403  # DNS rebinding
    edit = b'{"op": "review", "args": {"all": true}}'
    json_ct = {"Content-Type": "application/json"}
    assert _req(server, "POST", "/api/edit", headers=json_ct, body=edit)[0] == 403  # no Origin
    other = {**json_ct, "Origin": "http://evil.example"}
    assert _req(server, "POST", "/api/edit", headers=other, body=edit)[0] == 403
    assert _req(server, "GET", "/etc/passwd")[0] == 404
    assert _req(server, "GET", "/api/mac")[0] == 404  # the private admin API is not in the demo


def test_demo_page_is_marked_as_demo(monkeypatch):
    monkeypatch.delenv("FINANZAS_DATA_DIR", raising=False)
    assert 'data-demo="1"' in local_page.page().decode()
