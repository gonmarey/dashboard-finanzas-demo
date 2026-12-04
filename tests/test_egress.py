import socket

import pytest
import requests

from core import egress


@pytest.fixture(autouse=True)
def _restore():
    yield
    egress.uninstall()


def test_blocks_unlisted_host_before_connecting():
    egress.install({"markets.ft.com"})
    with pytest.raises(egress.EgressBlockedError):
        socket.getaddrinfo("example.com", 443)
    assert "example.com" in egress.blocked_attempts()


def test_requests_to_unlisted_host_fail():
    egress.install(())
    with pytest.raises(requests.exceptions.ConnectionError):
        requests.get("https://example.com", timeout=5)


def test_raw_ip_not_resolved_from_allowed_host_is_blocked():
    egress.install({"markets.ft.com"})
    s = socket.socket()
    with pytest.raises(egress.EgressBlockedError):
        s.connect(("93.184.215.14", 443))
    s.close()


def test_loopback_always_allowed():
    egress.install(())
    assert socket.getaddrinfo("localhost", 8502)
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    cli = socket.socket()
    cli.connect(srv.getsockname())
    cli.close()
    srv.close()


def test_the_demo_registers_no_external_connection():
    # the demo generates its data locally: no job may reach any host
    assert egress.CONNECTIONS == ()
    for job in ("daily_prices", "export_mobile", "export_mcp", "anything"):
        assert egress.hosts_for(job) == set()
