"""Make a test fail when anything in it reaches for a host outside this machine (#4638).

Importer code catches transport errors and carries on, so refusing the connection is not enough:
a refused attempt would pass unnoticed here and reach the real provider wherever a token is
stored. The attempts are recorded and fail the test in a cleanup.
"""

import ipaddress
import socket
from unittest.mock import patch


def _is_local_host(host):
    if isinstance(host, bytes):
        host = host.decode()
    if host in (None, "", "localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def forbid_outside_network(test_case):
    """Refuse and record name lookups and connections to non-loopback hosts for one test."""
    attempts = []
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect

    def check(host):
        if not _is_local_host(host):
            attempts.append(host)
            raise OSError(f"outside network is forbidden in this test: {host}")

    def getaddrinfo(host, *args, **kwargs):
        check(host)
        return real_getaddrinfo(host, *args, **kwargs)

    def connect(sock, address):
        if isinstance(address, tuple):  # a unix socket address is a string
            check(address[0])
        return real_connect(sock, address)

    # Runs last (cleanups are LIFO), after the patches below are gone.
    test_case.addCleanup(lambda: test_case.assertEqual(attempts, [], "the test reached for an outside host"))
    for target, name, replacement in (
        (socket, "getaddrinfo", getaddrinfo),
        (socket.socket, "connect", connect),
    ):
        patcher = patch.object(target, name, replacement)
        patcher.start()
        test_case.addCleanup(patcher.stop)
