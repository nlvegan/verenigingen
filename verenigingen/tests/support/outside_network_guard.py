"""The whole test process may only connect to this machine and the bench's own services (#4753).

A test that does not stub its provider passes either way, because the callers catch transport errors:
with a credential stored on the site it sent real login requests to e-Boekhouden. So the connection is
refused for every test, as if the machine were offline, and the harness logger names the test that tried.

A refusal does not fail the test; a test that must prove it makes no attempt needs its own check.
The live sandbox modules (`*_live.py`, `test_real_api.py`) need the network. They used to run wherever the
site had a key; now a person asks for them: `VERENIGINGEN_ALLOW_OUTSIDE_NETWORK=1 bench ... run-tests ...`.
Not covered: other processes, C code that does not go through Python's `socket` module, and UDP datagrams
sent without `connect()`. Other processes are the bench worker, headless Chrome, and the Python children
tests start with `subprocess` (mostly to drive the real WSGI app; about 45 modules, each with its own
script, ten of them through `wsgi_http_session.py`). Such a script must stub its provider itself, as
`test_webhook_error_row_dedupe_2251.py` does. A child made with `os.fork()` does inherit the guard.
"""

import ipaddress
import os
import socket
import sys
import threading
import unittest
from urllib.parse import urlsplit

import frappe

from verenigingen.tests.harness_logger import get_harness_logger

ALLOW_ENV_VAR = "VERENIGINGEN_ALLOW_OUTSIDE_NETWORK"
_MARKER = "_outside_network_guard_4753"


class OutsideNetworkRefused(socket.gaierror):
    """A `gaierror` (so an `OSError`): callers see what they see on a machine without a network."""


def _text(host) -> str:
    return host.decode() if isinstance(host, bytes) else str(host or "")


def _is_loopback(host: str) -> bool:
    if host in ("", "localhost"):
        return True
    try:
        address = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_loopback or address.is_unspecified


def _service_hosts(conf) -> set:
    """Database and Redis, which a bench may run on another host."""
    redis_urls = (conf.get(key) for key in ("redis_cache", "redis_queue", "redis_socketio"))
    hosts = [conf.get("db_host"), *(urlsplit(url or "").hostname for url in redis_urls)]
    return {host for host in hosts if host}


def _own_names(conf, site) -> set:
    """Names of the bench's own web server. They may be looked up; the address must still be local."""
    return {name for name in (site, urlsplit(conf.get("host_name") or "").hostname) if name}


def running_test() -> str:
    """Id of the test on the stack; of the main thread's test when a worker thread connects."""
    frames = [sys._getframe(1), sys._current_frames().get(threading.main_thread().ident)]
    for frame in frames:
        found = None
        while frame:
            for name in ("self", "cls"):
                owner = frame.f_locals.get(name)
                if isinstance(owner, unittest.TestCase):
                    found = owner.id()
                elif isinstance(owner, type) and issubclass(owner, unittest.TestCase):
                    found = found or f"{owner.__module__}.{owner.__qualname__}.{frame.f_code.co_name}"
            frame = frame.f_back
        if found:
            return found
    return "outside any test"


class _Guard:
    def __init__(self, conf, site):
        self.services = _service_hosts(conf)
        self.own_names = _own_names(conf, site)
        self.reported = set()

    def refuse(self, host):
        test = running_test()
        if (test, host) not in self.reported:  # one line per test and host, not per retry
            self.reported.add((test, host))
            get_harness_logger("outside-network").warning("refused a connection to %s by %s", host, test)
        reason = f"tests may not leave this machine: {host} ({test}); {ALLOW_ENV_VAR}=1 allows it"
        raise OutsideNetworkRefused(socket.EAI_FAIL, reason)

    def check_address(self, sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            host = _text(address[0])
            if not _is_loopback(host) and host not in self.services:
                self.refuse(host)


def outside_network_allowed() -> bool:
    return os.environ.get(ALLOW_ENV_VAR) == "1"


def skip_unless_outside_network_allowed() -> None:
    """For live modules, once they have credentials: skip, instead of failing on the refusal."""
    if not outside_network_allowed():
        raise unittest.SkipTest(f"live test: it runs only with {ALLOW_ENV_VAR}=1")


def install_outside_network_guard() -> None:
    """Refuse outside connections for the rest of this process. Call it in test mode only."""
    if outside_network_allowed() or getattr(socket.getaddrinfo, _MARKER, False):
        return
    guard = _Guard(frappe.local.conf, frappe.local.site)
    real_getaddrinfo = socket.getaddrinfo
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def getaddrinfo(host, *args, **kwargs):
        name = _text(host)
        if not (_is_loopback(name) or name in guard.services or name in guard.own_names):
            guard.refuse(name)
        found = real_getaddrinfo(host, *args, **kwargs)
        if name in guard.services:  # connect() only sees the address
            guard.services.update(entry[4][0] for entry in found)
        return found

    def connect(sock, address):
        guard.check_address(sock, address)
        return real_connect(sock, address)

    def connect_ex(sock, address):
        guard.check_address(sock, address)
        return real_connect_ex(sock, address)

    setattr(getaddrinfo, _MARKER, True)
    socket.getaddrinfo = getaddrinfo
    socket.socket.connect, socket.socket.connect_ex = connect, connect_ex
