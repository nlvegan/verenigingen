"""#4753: no test may reach a host outside this machine, whatever credentials the site has stored.

The hosts below can never belong to anybody: `.invalid` (RFC 2606) and 192.0.2.0/24 (RFC 5737).
"""

import os
import socket
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

import frappe
import requests

from verenigingen.tests.harness_logger import LOGGER_NAME
from verenigingen.tests.support import outside_network_guard
from verenigingen.tests.support.outside_network_guard import OutsideNetworkRefused, running_test
from verenigingen.verenigingen_payments.ing_checkout.tests.fixtures.ing_checkout_test_helper import (
    ensure_ing_checkout_test_credentials,
)
from verenigingen.verenigingen_payments.mollie.tests.mollie_test_helper import ensure_mollie_test_credentials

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


class TestLookupAndConnectTogether(unittest.TestCase):
    """The installed functions over a fake resolver and transport, because `connect` only sees an address."""

    ANSWERS = {
        "db.internal": [(socket.AF_INET, "10.0.0.9"), (socket.AF_INET6, "2001:db8::9")],
        "leden.example.org": [(socket.AF_INET, ADDRESS)],
    }
    OUTSIDE = ((socket.AF_INET, "10.0.0.9"), (socket.AF_INET6, "2001:db8::9"), (socket.AF_INET, ADDRESS))

    def setUp(self):
        self.connected = []

        def resolver(host, *args, **kwargs):
            """Not wrapped by a guard yet, like `socket.getaddrinfo` in a new process."""
            return [(family, None, 0, "", (address, 0)) for family, address in self.ANSWERS[host]]

        def transport(sock, address):
            self.connected.append(address[0])

        conf = {"db_host": "db.internal", "host_name": "https://leden.example.org"}
        for patcher in (
            mock.patch.dict(os.environ, {outside_network_guard.ALLOW_ENV_VAR: ""}),
            mock.patch.dict(frappe.local.conf, conf),
            mock.patch.object(socket, "getaddrinfo", resolver),
            mock.patch.object(socket.socket, "connect", transport),
            mock.patch.object(socket.socket, "connect_ex", transport),
            mock.patch.object(outside_network_guard, "get_harness_logger"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        outside_network_guard.install_outside_network_guard()

    def _connect_4753(self, family, address):
        # Only `family` is read; a real IPv6 socket needs a kernel that has IPv6.
        for method in (socket.socket.connect, socket.socket.connect_ex):
            method(SimpleNamespace(family=family), (address, 3306))

    def _assert_refused_4753(self, family, address):
        for method in (socket.socket.connect, socket.socket.connect_ex):
            with self.subTest(address=address), self.assertRaises(OutsideNetworkRefused):
                method(SimpleNamespace(family=family), (address, 3306))

    def test_nothing_outside_is_open_before_a_lookup(self):
        for family, address in self.OUTSIDE:
            self._assert_refused_4753(family, address)
        self.assertEqual(self.connected, [])

    def test_the_looked_up_address_of_a_service_is_open(self):
        socket.getaddrinfo("db.internal", 3306)
        self._connect_4753(socket.AF_INET, "10.0.0.9")
        self._connect_4753(socket.AF_INET6, "2001:db8::9")
        self.assertEqual(self.connected, ["10.0.0.9"] * 2 + ["2001:db8::9"] * 2)
        self._assert_refused_4753(socket.AF_INET6, "2001:db8::10")

    def test_the_looked_up_address_of_the_sites_own_name_stays_closed(self):
        self.assertEqual(socket.getaddrinfo("leden.example.org", 443)[0][4][0], ADDRESS)
        self._assert_refused_4753(socket.AF_INET, ADDRESS)
        self.assertEqual(self.connected, [])


class TestLiveModulesSkipWithoutTheVariable(unittest.TestCase):
    CREDENTIALS = {
        "mollie_test_secret_key": "test_dummy_4753",
        "paynl_test_service_id": "SL-0000-4753",
        "paynl_test_token_code": "AT-0000-4753",
        "paynl_test_api_token": "dummy-4753",
    }

    def test_stored_credentials_alone_skip_and_change_no_settings(self):
        went_on = AssertionError("went on to the settings")
        for ensure in (ensure_mollie_test_credentials, ensure_ing_checkout_test_credentials):
            with (
                self.subTest(ensure.__name__),
                mock.patch.dict(os.environ, {outside_network_guard.ALLOW_ENV_VAR: ""}),
                mock.patch.dict(frappe.local.conf, self.CREDENTIALS),
                mock.patch.object(frappe, "get_single", side_effect=went_on),
            ):
                with self.assertRaisesRegex(unittest.SkipTest, outside_network_guard.ALLOW_ENV_VAR):
                    ensure()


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
