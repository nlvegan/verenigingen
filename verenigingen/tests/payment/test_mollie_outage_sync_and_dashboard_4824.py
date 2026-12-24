"""
#4824: the member sync called a Mollie outage a success with 0 subscriptions, and one load of the
Mollie dashboard could wait more than ten minutes for a Mollie that does not answer.

The real clients run against a stubbed transport (``HTTPAdapter.send``) or a server on 127.0.0.1, so
nothing leaves this machine.
"""

import socket
import threading
import time
from collections import Counter
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import frappe
import requests
from mollie.api.client import Client as MollieSDK
from rq.timeouts import JobTimeoutException

from verenigingen.tests.payment.test_mollie_outage_shown_as_empty_4797 import _DashboardAnswersMixin4797
from verenigingen.tests.payment.test_mollie_settlements_fetch_failure_4776 import (
    _MollieFetchFailureMixin4776,
    _no_connection_4776,
    _status_4776,
)
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.report.mollie_balance_report import mollie_balance_report as balance_report
from verenigingen.verenigingen_payments.clients.balances_client import BalancesClient
from verenigingen.verenigingen_payments.core.http_client import ResilientHTTPClient
from verenigingen.verenigingen_payments.core.mollie_base_client import MollieBaseClient
from verenigingen.verenigingen_payments.dashboards import financial_dashboard
from verenigingen.verenigingen_payments.dashboards.financial_dashboard import (
    FinancialDashboard,
    get_dashboard_data,
)
from verenigingen.verenigingen_payments.doctype.mollie_settings.mollie_settings import MollieSettings
from verenigingen.verenigingen_payments.mollie.api.sync import sync_member_subscriptions
from verenigingen.verenigingen_payments.mollie.exceptions import MollieIntegrationError

_MUST_PASS_4824 = (
    frappe.QueryDeadlockError("stubbed"),
    frappe.QueryTimeoutError("stubbed"),
    JobTimeoutException("stubbed"),
)


def _read_timeout_4824(request):
    raise requests.exceptions.ReadTimeout("stubbed: read timed out")


def _connect_timeout_4824(request):
    raise requests.exceptions.ConnectTimeout("stubbed: connect timed out")


UNREACHABLE_4824 = {
    "connection": _no_connection_4776,
    "connect timeout": _connect_timeout_4824,
    "read timeout": _read_timeout_4824,
}


class TestMemberSyncOutage4824(_MollieFetchFailureMixin4776, VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.customer, self.subscription = (f"{kind}_{frappe.generate_hash(length=10)}" for kind in ("cst", "sub"))
        self.member = self._member_4824(self.customer, self.subscription)
        sdk = MollieSDK()
        sdk.set_api_key("test_" + "d" * 30)
        # Mock justified: a test site has no Mollie key. The SDK itself is real.
        configured = patch.object(MollieSettings, "get_mollie_client", return_value=sdk)
        configured.start()
        self.addCleanup(configured.stop)

    def _member_4824(self, customer, subscription):
        token = frappe.generate_hash(length=8)
        member = self.create_test_member(
            first_name="Outage", last_name=f"Sync{token}", email=f"sync-4824-{token}@example.com"
        )
        frappe.db.set_value(
            "Member",
            member.name,
            {
                "mollie_customer_id": customer,
                "mollie_subscription_id": subscription,
                "subscription_status": "active",
            },
        )
        return member.name

    def _mollie_4824(self, *subscription_answers):
        """Mollie knows the customer; each request for the subscription gets the next answer, the last
        one from then on."""
        answers = list(subscription_answers)

        def subscription(request):
            return (answers.pop(0) if len(answers) > 1 else answers[0])(request)

        return self._stub_4776(
            **{
                self.customer: lambda request: (200, {"resource": "customer", "id": self.customer}),
                self.subscription: subscription,
            }
        )

    def _found_4824(self, status="active"):
        return lambda request: (
            200,
            {
                "resource": "subscription",
                "id": self.subscription,
                "_links": {"customer": {"href": f"https://api.mollie.com/v2/customers/{self.customer}"}},
                "status": status,
                "amount": {"value": "25.00", "currency": "EUR"},
                "interval": "1 month",
            },
        )

    def _stored_status_4824(self):
        return frappe.db.get_value("Member", self.member, "subscription_status")

    def test_an_outage_is_reported_and_not_a_success_without_subscriptions(self):
        failures = {**UNREACHABLE_4824, "401": _status_4776(401), "500": _status_4776(500), "404": _status_4776(404)}
        for name, answer in failures.items():
            with self.subTest(failure=name):
                requested = self._mollie_4824(answer)
                with self.assertRaises(MollieIntegrationError) as failed:
                    sync_member_subscriptions(self.member)
                self.assertIn(f"/v2/customers/{self.customer}/subscriptions/{self.subscription}", requested)
                self.assertIn("Failed to sync member subscriptions", str(failed.exception))
                self.assertIn("stubbed", str(failed.exception), "the reason is given")
                self.assertEqual(self._stored_status_4824(), "active")

    def test_an_outage_after_the_first_answer_is_not_a_success_either(self):
        self._mollie_4824(self._found_4824("canceled"), _no_connection_4776)
        result = sync_member_subscriptions(self.member)
        self.assertEqual((result["status"], result["subscriptions_synced"]), ("error", 0))
        self.assertIn("stubbed", result["subscriptions"][0]["error"])
        self.assertEqual(self._stored_status_4824(), "active")

    def test_a_member_that_cannot_be_saved_is_not_a_success(self):
        self._mollie_4824(self._found_4824("canceled"))
        # Mock justified: any reason for which the member is refused.
        with patch("frappe.model.document.Document.save", side_effect=frappe.ValidationError("refused 4824")):
            result = sync_member_subscriptions(self.member)
        self.assertEqual((result["status"], result["subscriptions_synced"]), ("error", 0))
        self.assertIn("refused 4824", result["subscriptions"][0]["local_updates"]["error"])

    def test_control_a_subscription_that_answers_is_synced(self):
        self._mollie_4824(self._found_4824("suspended"))
        result = sync_member_subscriptions(self.member)
        self.assertEqual((result["status"], result["subscriptions_synced"]), ("success", 1), result)
        self.assertEqual(self._stored_status_4824(), "suspended")

    def test_control_a_member_without_a_subscription_is_a_success_with_none(self):
        member = self._member_4824(self.customer, None)
        requested = self._mollie_4824(_no_connection_4776)
        result = sync_member_subscriptions(member)
        self.assertEqual((result["status"], result["subscriptions_synced"]), ("success", 0))
        self.assertEqual(requested, [], "there is nothing to ask Mollie")

    def test_lock_errors_and_job_timeouts_keep_their_type(self):
        """The client wraps every error in a MolliePaymentError, so the type is only in its context."""

        def fail(error):
            def answer(request):
                raise error

            return answer

        for error in _MUST_PASS_4824:
            for name, answers in {
                "first request": (fail(error),),
                "second request": (self._found_4824(), fail(error)),
            }.items():
                with self.subTest(error=type(error).__name__, at=name):
                    self._mollie_4824(*answers)
                    with self.assertRaises(type(error)):
                        sync_member_subscriptions(self.member)

    def test_a_job_timeout_while_the_member_is_updated_keeps_its_type(self):
        email_service = "verenigingen.services.communication.email_service.get_email_service"
        for target in ("frappe.model.document.Document.save", email_service):
            with self.subTest(at=target):
                self._mollie_4824(self._found_4824("canceled"))
                # Mock justified: RQ's alarm goes off inside this call.
                with patch(target, side_effect=JobTimeoutException("stubbed")) as reached:
                    with self.assertRaises(JobTimeoutException):
                        sync_member_subscriptions(self.member)
                reached.assert_called()


class TestDashboardWait4824(_DashboardAnswersMixin4797, _MollieFetchFailureMixin4776, VereningingenTestCase):
    """The page of ``get_dashboard_data``; ``FinancialDashboard()`` itself keeps the usual limits."""

    # In the order in which the page needs them, with the parts that cannot be shown from there on.
    # After these the summary asks three times for chargebacks, which the page does not show.
    ORDER = (
        ("balances", {"balances"}),
        ("settlements", {"recent_settlements"}),
        ("next", {"next_settlement"}),
        ("open", {"open_settlement"}),
        ("payments", {"revenue_metrics", "reconciliation_status"}),
    )

    @contextmanager
    def _mollie_server_4824(self, server_address):
        address = "http://{}:{}/v2/".format(*server_address)
        with patch.object(MollieBaseClient, "BASE_URL", address):
            yield

    def test_a_mollie_that_accepts_but_does_not_answer_is_asked_once(self):
        """A real connection: the stubbed transport is above the retries and the time limit."""
        self.expectErrorLog("Mollie", "timed out")
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        accepted = []

        def accept():
            while True:
                try:
                    accepted.append(server.accept()[0])
                except OSError:  # the test is over
                    return

        threading.Thread(target=accept, daemon=True).start()
        with self._mollie_server_4824(server.getsockname()), patch.object(
            financial_dashboard, "PAGE_TIMEOUT", (1, 0.5)
        ):
            started = time.monotonic()
            result = get_dashboard_data()
            waited = time.monotonic() - started
        for connection in accepted:
            connection.close()
        self.assertEqual(len(accepted), 1)
        self.assertGreater(waited, 0.4, "premise: it did wait for an answer")
        self.assertLess(waited, 10)
        self.assertTrue(result["data"]["mollie_unreachable"])
        self.assertEqual(set(result["data"]["errors"]), set().union(*(parts for _name, parts in self.ORDER)))

    def test_the_time_limits_of_the_page(self):
        connect, read = financial_dashboard.PAGE_TIMEOUT
        self.assertLessEqual(connect + read, 15)

    def test_a_server_error_is_not_retried_and_the_other_parts_are_still_asked(self):
        """503 with Retry-After: urllib3 does not ask again and does not wait."""
        self.expectErrorLog("Mollie", "503")
        asked = Counter()

        class Unavailable(BaseHTTPRequestHandler):
            def do_GET(self):
                asked[self.path.split("?")[0]] += 1
                self.send_response(503)
                self.send_header("Retry-After", "7")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Unavailable)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        pauses = "verenigingen.verenigingen_payments.core.http_client.time.sleep"
        with self._mollie_server_4824(server.server_address), patch(pauses) as pause:
            data = get_dashboard_data()["data"]
        self.assertEqual(set(asked.values()), {1}, asked)
        self.assertLessEqual(
            {f"/v2/{path}" for path in ("balances", "settlements", "settlements/next", "settlements/open", "payments")},
            set(asked),
        )
        pause.assert_not_called()
        self.assertFalse(data["mollie_unreachable"], "Mollie did answer")

    def test_the_page_does_not_wait_as_long_as_a_retry_after_header_says(self):
        """urllib3 deals with the header of a 429 or 503; on any other answer the client itself waits."""
        pauses = "verenigingen.verenigingen_payments.core.http_client.time.sleep"
        for limited, waits in ((True, []), (False, [3600])):
            for status in (200, 403):
                client = ResilientHTTPClient("https://api.mollie.com/v2/")
                if limited:
                    client.limit_waiting((1, 1))
                response = requests.Response()
                response.status_code = status
                response.headers["Retry-After"] = "3600"
                with self.subTest(limited=limited, status=status), patch.object(
                    client.session, "request", return_value=response
                ), patch(pauses) as pause:
                    try:
                        client.get("balances")
                    except requests.HTTPError:
                        self.assertEqual(status, 403)
                    self.assertEqual([call.args[0] for call in pause.call_args_list], waits)

    def test_the_retry_policy_of_the_client_does_not_retry_either(self):
        # requests raises its own errors; the policy retries the built-in ones, such as a reset connection.
        client = ResilientHTTPClient("https://api.mollie.com/v2/")
        client.limit_waiting((1, 1))
        with patch.object(client.session, "request", side_effect=ConnectionResetError("stubbed")) as sent:
            with self.assertRaises(ConnectionResetError):
                client.get("balances")
        sent.assert_called_once()

    def test_nothing_is_asked_after_the_first_part_that_cannot_be_reached(self):
        complete = self._dashboard_4797()
        for failure, answer in UNREACHABLE_4824.items():
            for position, (resource, _parts) in enumerate(self.ORDER):
                with self.subTest(failure=failure, resource=resource):
                    requested = self._stub_4776(**{**self.good, resource: answer})
                    data = get_dashboard_data()["data"]
                    self.assertEqual(requested[-1].rsplit("/", 1)[-1], resource)
                    self.assertEqual(len(requested), position + 1, requested)
                    missing = set().union(*(parts for _name, parts in self.ORDER[position:]))
                    self.assertEqual(set(data["errors"]), missing)
                    self.assertEqual(len(set(data["errors"].values())), 1, "one outage, one reason")
                    self.assertTrue(data["mollie_unreachable"])
                    for part in missing & {"balances", "revenue_metrics", "reconciliation_status"}:
                        self.assertEqual(set(data[part].values()), {None}, part)
                    for part in ("balances", "recent_settlements"):
                        if part not in missing:
                            self.assertEqual(data[part], complete[part], "fetched before the outage")

    def test_the_outage_is_logged_by_the_client_once(self):
        titles = []
        with patch.object(frappe, "log_error", side_effect=lambda *a, **k: titles.append(k.get("title"))):
            self._stub_4776(**{name: _no_connection_4776 for name in self.good})
            get_dashboard_data()
        self.assertEqual(titles.count("Mollie api_connection: ConnectionError"), 1, titles)

    def test_the_next_load_asks_again(self):
        self._stub_4776(**{**self.good, "balances": _no_connection_4776})
        self.assertTrue(get_dashboard_data()["data"]["mollie_unreachable"])
        data = self._dashboard_4797()
        self.assertEqual((data["errors"], data["mollie_unreachable"]), ({}, False))
        self.assertEqual(data["balances"], {"available": 100.0, "pending": 7.0})

    def test_a_job_timeout_or_lock_error_is_not_an_outage(self):
        for error in _MUST_PASS_4824:

            def answer(request, error=error):
                raise error

            with self.subTest(error=type(error).__name__):
                self._stub_4776(**{**self.good, "settlements": answer})
                with self.assertRaises(type(error)):
                    get_dashboard_data()

    # -- only this page ---------------------------------------------------------------------

    def test_other_users_of_the_clients_keep_the_usual_limits(self):
        self._stub_4776(**self.good)
        get_dashboard_data()
        for client in (BalancesClient(), FinancialDashboard().settlements_client):
            http = client.http_client
            self.assertEqual((http.timeout, http.max_retries, http.retry_policy.retry_budget), (30, 3, 30))
            self.assertEqual(http.session.get_adapter(client.BASE_URL).max_retries.total, 3)

    def test_the_balance_report_still_asks_the_other_parts_after_a_failure(self):
        requested = self._stub_4776(**{**self.good, "settlements": _no_connection_4776})
        balance_report.execute({})
        self.assertIn("/v2/payments", requested)
