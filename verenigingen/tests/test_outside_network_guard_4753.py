"""#4753: no test may reach a host outside this machine, whatever credentials the site has stored.

The hosts below can never belong to anybody: `.invalid` (RFC 2606) and 192.0.2.0/24 (RFC 5737).
"""

import os
import socket
import threading
import unittest
from unittest import mock

import requests

from verenigingen.tests.harness_logger import LOGGER_NAME
from verenigingen.tests.support import outside_network_guard
from verenigingen.tests.support.outside_network_guard import OutsideNetworkRefused, running_test

NAME = "provider-4753.invalid"
ADDRESS = "192.0.2.1"


class TestTheSuiteCannotLeaveThisMachine(unittest.TestCase):
    """These use the guard the harness installed; they never install one themselves."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.named_in_class_setup = running_test()

    def test_a_name_is_refused_before_it_is_looked_up(self):
        with self.assertRaises(OutsideNetworkRefused) as refused:
            socket.create_connection((NAME, 443), timeout=1)
        self.assertIn(NAME, str(refused.exception))
        self.assertIn(self.id(), str(refused.exception))

    def test_an_address_is_refused(self):
        for method in ("connect", "connect_ex"):
            with self.subTest(method), socket.socket() as sock:
                sock.settimeout(1)
                with self.assertRaises(OutsideNetworkRefused):
                    getattr(sock, method)((ADDRESS, 443))

    def test_production_code_sees_an_ordinary_connection_error(self):
        with self.assertRaises(requests.exceptions.ConnectionError):
            requests.get(f"https://{NAME}/", timeout=1)

    def test_a_connection_from_a_worker_thread_names_the_test(self):
        errors = []

        def reach_out():
            try:
                socket.create_connection((NAME, 443), timeout=1)
            except OSError as error:
                errors.append(str(error))

        thread = threading.Thread(target=reach_out)
        thread.start()
        thread.join()
        self.assertEqual(len(errors), 1)
        self.assertIn(self.id(), errors[0])

    def test_an_attempt_during_class_setup_names_the_class(self):
        self.assertIn(f"{type(self).__qualname__}.setUpClass", self.named_in_class_setup)

    def test_the_log_names_the_test_once_per_host(self):
        with self.assertLogs(LOGGER_NAME, "WARNING") as logs:
            for _ in range(3):
                with self.assertRaises(OutsideNetworkRefused):
                    socket.create_connection((NAME, 443), timeout=1)
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn(NAME, logs.output[0])
        self.assertIn(self.id(), logs.output[0])

    def test_this_machine_stays_reachable(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
            for host in ("127.0.0.1", "localhost", "::ffff:127.0.0.1"):
                with self.subTest(host):
                    socket.create_connection((host, port), timeout=5).close()


class TestTheBenchsOwnServicesAreAllowed(unittest.TestCase):
    def setUp(self):
        self.guard = outside_network_guard._Guard(
            {
                "db_host": "db.internal",
                "redis_cache": "redis://10.0.0.7:13000",
                "host_name": "https://leden.example.org",
            },
            "test_site",
        )

    def _connect(self, address):
        with socket.socket() as sock:
            self.guard.check_address(sock, (address, 443))

    def test_database_and_redis_may_run_on_another_host(self):
        self.assertEqual(self.guard.services, {"db.internal", "10.0.0.7"})
        self._connect("10.0.0.7")

    def test_the_sites_own_name_does_not_open_a_public_address(self):
        """`host_name` can be a real domain; only a local answer for it is this bench's web server."""
        self.assertEqual(self.guard.own_names, {"test_site", "leden.example.org"})
        with mock.patch.object(outside_network_guard, "get_harness_logger"):
            with self.assertRaises(OutsideNetworkRefused):
                self._connect(ADDRESS)
        self._connect("127.0.0.1")


class TestAPersonCanAllowTheNetwork(unittest.TestCase):
    def test_only_the_variable_leaves_python_untouched(self):
        def untouched(host, *args, **kwargs):
            """Stands in for a `socket.getaddrinfo` that was not wrapped yet."""

        for value, installed in (("1", False), ("0", True), ("", True)):
            with (
                self.subTest(value),
                mock.patch.dict(os.environ, {outside_network_guard.ALLOW_ENV_VAR: value}),
                mock.patch.object(socket, "getaddrinfo", untouched),
                mock.patch.object(socket.socket, "connect", socket.socket.connect),
                mock.patch.object(socket.socket, "connect_ex", socket.socket.connect_ex),
            ):
                outside_network_guard.install_outside_network_guard()
                self.assertEqual(socket.getaddrinfo is not untouched, installed)
