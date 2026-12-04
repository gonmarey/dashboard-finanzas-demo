"""Outbound network control: the registry of every external connection + a per-process allowlist.

Defence in depth against data leaks:
- The dashboard page's server installs an empty allowlist: it can only talk to this Mac.
- Each job installs only the hosts it needs (see CONNECTIONS).
- Anything else is refused before a socket is opened and recorded as a blocked attempt.

Scope: every socket opened from Python in this process (requests, urllib3, http.client, asyncio).
Native code with its own networking would bypass it, which is why price data is fetched with
plain `requests` instead of libcurl-based clients. For OS-level enforcement across all apps, use a
per-process firewall (e.g. LuLu).
"""

import fnmatch
import ipaddress
import logging
import socket
import threading
from collections.abc import Iterable
from dataclasses import dataclass

log = logging.getLogger("egress")


@dataclass(frozen=True)
class Connection:
    name: str
    hosts: tuple[str, ...]
    purpose: str
    data_sent: str
    access: str
    used_by: tuple[str, ...]  # job names allowed to open it
    status: str  # "activa" | "Fase N (pendiente)"


# Every external connection a job may open, with what it sends. The demo opens none: its data is
# generated locally and the dashboard server installs an empty allowlist. A real deployment
# registers its providers here, e.g.:
#   Connection("Public prices", ("query1.finance.yahoo.com",), "Daily NAV/prices",
#              "Public tickers only", "Public data, no account or key", ("daily_prices",), "active")
CONNECTIONS: tuple[Connection, ...] = ()


def hosts_for(job: str) -> set[str]:
    return {h for c in CONNECTIONS if job in c.used_by for h in c.hosts}


class EgressBlockedError(ConnectionError):
    pass


_lock = threading.Lock()
_allowed: frozenset[str] | None = None
_resolved_ips: set[str] = set()
_blocked: list[str] = []
_orig_getaddrinfo = socket.getaddrinfo
_orig_connect = socket.socket.connect
_orig_connect_ex = socket.socket.connect_ex


def _is_loopback(host: str) -> bool:
    if host in ("localhost", "") or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


def _host_allowed(host: str) -> bool:
    if _allowed is None or _is_loopback(host):
        return True
    return any(fnmatch.fnmatch(host.lower(), pat) for pat in _allowed)


def _block(target: str) -> None:
    with _lock:
        _blocked.append(target)
    log.error("EGRESS BLOCKED: %s", target)
    raise EgressBlockedError(f"outbound connection to {target} is not allowed in this process")


def _guarded_getaddrinfo(host, *args, **kwargs):
    if host is None:  # binding a local listening socket
        return _orig_getaddrinfo(host, *args, **kwargs)
    name = host.decode() if isinstance(host, bytes) else str(host)
    if not _host_allowed(name):
        _block(name)
    infos = _orig_getaddrinfo(host, *args, **kwargs)
    with _lock:
        _resolved_ips.update(str(i[4][0]) for i in infos)
    return infos


def _check_address(sock: socket.socket, address) -> None:
    if _allowed is None or sock.family not in (socket.AF_INET, socket.AF_INET6):
        return
    ip = str(address[0])
    if _is_loopback(ip):
        return
    with _lock:
        known = ip in _resolved_ips
    if not known:
        _block(ip)  # raw IP not obtained from an allowed hostname


def _guarded_connect(self, address):
    _check_address(self, address)
    return _orig_connect(self, address)


def _guarded_connect_ex(self, address):
    _check_address(self, address)
    return _orig_connect_ex(self, address)


def install(allowed_hosts: Iterable[str]) -> None:
    """Restrict this process's outbound connections to ``allowed_hosts`` (+ loopback)."""
    global _allowed
    with _lock:
        _allowed = frozenset(h.lower() for h in allowed_hosts)
        _resolved_ips.clear()
    socket.getaddrinfo = _guarded_getaddrinfo
    socket.socket.connect = _guarded_connect
    socket.socket.connect_ex = _guarded_connect_ex


def uninstall() -> None:
    global _allowed
    with _lock:
        _allowed = None
    socket.getaddrinfo = _orig_getaddrinfo
    socket.socket.connect = _orig_connect
    socket.socket.connect_ex = _orig_connect_ex


def blocked_attempts() -> list[str]:
    with _lock:
        return list(_blocked)
