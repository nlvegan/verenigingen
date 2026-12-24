"""
#4797: the settlement lookup and the financial dashboard showed "Mollie could not be reached" as
"nothing found" / zero. (#4776 is the same defect in the bulk import.)

The real clients run against a stubbed transport (``HTTPAdapter.send``), so nothing leaves the process.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest.mock import patch

import frappe
import requests
from frappe.email.doctype.auto_email_report.auto_email_report import send_monthly
from frappe.utils import add_to_date, now_datetime, set_request
from rq.timeouts import JobTimeoutException

from verenigingen.tests.payment.test_mollie_reconciliation_engine import setup_mollie_backend_api
from verenigingen.tests.payment.test_mollie_settlements_fetch_failure_4776 import (
    _MollieFetchFailureMixin4776,
    _no_connection_4776,
    _status_4776,
)
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.report.mollie_balance_report import mollie_balance_report as balance_report
from verenigingen.verenigingen_payments.api import settlement_processing as api
from verenigingen.verenigingen_payments.clients.balances_client import BalancesClient
from verenigingen.verenigingen_payments.clients.payments_client import PaymentsClient
from verenigingen.verenigingen_payments.clients.settlements_client import SettlementsClient
from verenigingen.verenigingen_payments.dashboards.financial_dashboard import (
    FinancialDashboard,
    get_dashboard_data,
    get_financial_report,
)
from verenigingen.verenigingen_payments.services import settlement_cache

_NOT_MOLLIE_4797 = (frappe.QueryDeadlockError("stubbed"), frappe.QueryTimeoutError("stubbed"), JobTimeoutException())


def _markup_4797(request):
    # The real text of a refused connection holds "<urllib3.connection.HTTPSConnection object at 0x...>".
    raise requests.exceptions.ConnectionError("stubbed: <img src=x onerror=alert(1)>")


@contextmanager
def _web_request_4797():
    """A test has no ``frappe.request``, like a background job; inside this block there is one."""
    previous = getattr(frappe.local, "request", None)
    set_request(method="GET", path="/api/method/frappe.desk.query_report.run")
    try:
        yield
    finally:
        frappe.local.request = previous


FAILURES_4797 = {
    "connection": _no_connection_4776,
    "401": _status_4776(401),
    "500": _status_4776(500),
    "200 that is not JSON": lambda request: (200, "<html>maintenance</html>"),
}
# Mollie did answer. After one that cannot be reached the page asks nothing more (#4824).
ANSWERED_4797 = {name: answer for name, answer in FAILURES_4797.items() if name != "connection"}


class TestSettlementLookupOutage4797(_MollieFetchFailureMixin4776, VereningingenTestCase):
    def setUp(self):
        super().setUp()
        # The lookup keeps one cache per process; each test gets its own.
        own_cache = patch.object(settlement_cache, "_settlement_cache", None)
        own_cache.start()
        self.addCleanup(own_cache.stop)
        self.cache = settlement_cache.get_settlement_cache()
        self.settlement_id = f"stl_4797_{frappe.generate_hash(length=6)}"
        self.settlement = {
            "id": self.settlement_id,
            "reference": f"4797{frappe.generate_hash(length=6)}.2612.01",
            "status": "paidout",
            "amount": {"value": "27.50", "currency": "EUR"},
            "settledAt": datetime.now().strftime("%Y-%m-%dT00:00:00+00:00"),
        }

    def _forget_client_responses_4797(self):
        # The client keeps responses for five minutes, below the settlement cache.
        self.cache.settlements_client.clear_cache()

    def test_an_outage_is_not_reported_as_settlement_not_found(self):
        for name, answer in FAILURES_4797.items():
            for lookup in ({"settlement_id": self.settlement_id}, {"bank_reference": self.settlement["reference"]}):
                with self.subTest(failure=name, lookup=lookup):
                    requested = self._stub_4776(settlements=answer)
                    result = api.process_settlement_deposit(**lookup)
                    self.assertIn("/v2/settlements", requested, "premise: Mollie was asked")
                    self.assertEqual(result["status"], "error")
                    self.assertIn("could not be fetched from Mollie", result["error"])
                    self.assertNotIn("not found", result["error"])
                    self.assertNotIn("90 days", result["error"])
                    self.assertIsNone(self.cache._last_refresh, "a failure is not a fetched empty list")

    def test_control_a_settlement_mollie_does_not_list_is_not_found(self):
        self._stub_4776(settlements=[])
        result = api.process_settlement_deposit(settlement_id=self.settlement_id)
        self.assertIn("Settlement not found", result["error"])
        self.assertIn("90 days", result["error"])

    def test_a_result_that_is_still_valid_is_served_during_an_outage(self):
        self._stub_4776(settlements=[self.settlement])
        self.assertEqual(self.cache.get_settlement(self.settlement_id).id, self.settlement_id)
        self._forget_client_responses_4797()
        requested = self._stub_4776(settlements=_status_4776(500))
        self.assertEqual(self.cache.get_settlement(self.settlement_id).id, self.settlement_id)
        self.assertEqual(requested, [])
        # Another id may be a newer settlement: only Mollie can say it does not exist.
        with self.assertRaises(requests.exceptions.HTTPError):
            self.cache.get_settlement("stl_other")
        self.assertEqual(self.cache.get_settlement(self.settlement_id).id, self.settlement_id)

    def test_an_expired_result_is_not_used_and_the_next_lookup_recovers(self):
        self._stub_4776(settlements=[self.settlement])
        self.cache.get_settlement(self.settlement_id)
        long_ago = datetime.now() - timedelta(minutes=self.cache.CACHE_TTL_MINUTES + 1)
        self.cache._last_refresh = long_ago
        self.cache._cache[self.settlement_id] = (self.cache._cache[self.settlement_id][0], long_ago)
        self._forget_client_responses_4797()

        self._stub_4776(settlements=_status_4776(500))
        with self.assertRaises(requests.exceptions.HTTPError):
            self.cache.get_settlement(self.settlement_id)

        self._stub_4776(settlements=[self.settlement])
        self.assertEqual(self.cache.get_settlement(self.settlement_id).id, self.settlement_id)

    def test_lock_errors_and_job_timeouts_are_not_turned_into_a_result(self):
        for error in _NOT_MOLLIE_4797:
            # Mock justified: a database lock error or RQ's alarm inside the client.
            with self.subTest(error=type(error).__name__), patch.object(
                SettlementsClient, "list_settlements", side_effect=error
            ):
                self.expectErrorLog("stubbed")
                with self.assertRaises(type(error)):
                    api.process_settlement_deposit(settlement_id=self.settlement_id)
                with self.assertRaises(type(error)):
                    api.batch_process_recent_settlements(days=7)

    def test_a_batch_stops_at_a_lock_error_or_job_timeout_in_one_settlement(self):
        for error in _NOT_MOLLIE_4797:
            self.cache.settlements_client.clear_cache()
            self._stub_4776(settlements=[self.settlement])
            # Mock justified: a database lock error or RQ's alarm while one settlement is booked.
            with self.subTest(error=type(error).__name__), patch.object(
                settlement_cache.SettlementCache, "get_settlement", side_effect=error
            ) as looked_up:
                with self.assertRaises(type(error)):
                    api.batch_process_recent_settlements(days=7)
                looked_up.assert_called_once()


class _DashboardAnswersMixin4797:
    """An account where every part of the dashboard has something to show. Goes with the 4776 mixin."""

    def setUp(self):
        super().setUp()
        setup_mollie_backend_api(self)
        now = datetime.now().astimezone().isoformat()
        self.good = {
            "balances": [
                {
                    "resource": "balance",
                    "id": "bal_4797",
                    "currency": "EUR",
                    "status": "active",
                    "availableAmount": {"currency": "EUR", "value": "100.00"},
                    "pendingAmount": {"currency": "EUR", "value": "7.00"},
                }
            ],
            "settlements": [
                {
                    "id": "stl_4797",
                    "reference": "ref-4797",
                    "status": "paidout",
                    "amount": {"value": "58.50", "currency": "EUR"},
                    "settledAt": now,
                }
            ],
            "payments": [
                {
                    "id": "tr_4797",
                    "status": "paid",
                    "createdAt": now,
                    "amount": {"value": "12.50", "currency": "EUR"},
                }
            ],
            "chargebacks": [],
            "invoices": [],
            "next": lambda request: (
                200,
                {"id": "stl_next", "status": "pending", "amount": {"value": "5.00", "currency": "EUR"}},
            ),
            "open": lambda request: (
                200,
                {"id": "stl_open", "status": "open", "amount": {"value": "6.00", "currency": "EUR"}},
            ),
        }

    def _dashboard_4797(self, **failing):
        self._stub_4776(**{**self.good, **failing})
        result = get_dashboard_data()
        self.assertTrue(result["success"], result)
        return result["data"]


class TestFinancialDashboardOutage4797(
    _DashboardAnswersMixin4797, _MollieFetchFailureMixin4776, VereningingenTestCase
):
    LISTS = ("balances", "settlements", "payments", "chargebacks", "invoices")

    def test_control_everything_answers(self):
        data = self._dashboard_4797()
        self.assertEqual(data["errors"], {})
        self.assertEqual(data["balances"], {"available": 100.0, "pending": 7.0})
        self.assertEqual(data["revenue_metrics"]["this_quarter"], 12.5)
        self.assertEqual([s["reference"] for s in data["recent_settlements"]], ["ref-4797"])
        self.assertEqual(data["settlement_metrics"]["next_settlement"]["id"], "stl_next")
        self.assertEqual(data["reconciliation_status"], {"percentage": 100.0, "reconciled": 1, "total": 1})

    def test_control_an_account_without_anything_shows_zero(self):
        data = self._dashboard_4797(**{name: [] for name in self.LISTS})
        self.assertEqual(data["errors"], {})
        self.assertEqual(data["balances"], {"available": 0.0, "pending": 0.0})
        self.assertEqual(set(data["revenue_metrics"].values()), {0.0})
        self.assertEqual(data["recent_settlements"], [])

    def test_a_part_that_could_not_be_fetched_has_no_figures_and_a_reason(self):
        parts = {
            "balances": {"balances"},
            "payments": {"revenue_metrics", "reconciliation_status"},
            "settlements": {"recent_settlements"},
        }
        complete = self._dashboard_4797()
        for failure, answer in ANSWERED_4797.items():
            for resource, affected in parts.items():
                with self.subTest(failure=failure, resource=resource):
                    data = self._dashboard_4797(**{resource: answer})
                    self.assertEqual(set(data["errors"]), affected)
                    self.assertTrue(all(data["errors"].values()), data["errors"])
                    for part in ("balances", "revenue_metrics", "reconciliation_status", "recent_settlements"):
                        if part not in affected:
                            self.assertEqual(data[part], complete[part], part)
                        elif part == "recent_settlements":
                            self.assertIsNone(data[part])
                        else:
                            self.assertEqual(set(data[part].values()), {None}, part)

    def test_a_next_payout_that_could_not_be_fetched_is_marked(self):
        for failure, answer in ANSWERED_4797.items():
            for resource, other in (("next", "open"), ("open", "next")):
                with self.subTest(failure=failure, resource=resource):
                    data = self._dashboard_4797(**{resource: answer})
                    self.assertEqual(set(data["errors"]), {f"{resource}_settlement"})
                    self.assertIsNone(data["settlement_metrics"][f"{resource}_settlement"])
                    self.assertEqual(data["settlement_metrics"][f"{other}_settlement"]["id"], f"stl_{other}")
                    self.assertEqual(len(data["recent_settlements"]), 1, "the list was fetched")

    def test_no_next_payout_is_not_an_error(self):
        data = self._dashboard_4797(next=_status_4776(404), open=_status_4776(404))
        self.assertEqual(data["errors"], {})
        self.assertEqual(data["settlement_metrics"], {"next_settlement": None, "open_settlement": None})

    def test_the_whole_summary_has_no_figures_of_a_part_that_failed(self):
        down = _status_4776(500)
        self._stub_4776(**{name: down for name in self.good})
        summary = FinancialDashboard().get_dashboard_summary()
        figures = {
            "balance_overview": ("total_available_eur", "total_pending_eur"),
            "settlement_metrics": ("current_month", "last_30_days", "recent_settlements"),
            "revenue_analysis": ("current_week", "current_month", "current_quarter"),
            "cost_breakdown": ("current_month", "cost_rate"),
            "chargeback_metrics": ("current_month", "rate", "trend", "risk_level"),
            "reconciliation_status": ("success_rate_30d", "reconciled_payments", "total_payments"),
        }
        for section, names in figures.items():
            self.assertIn("500 Server Error", summary[section]["error"], section)
            for name in names:
                value = summary[section][name]
                values = set(value.values()) if isinstance(value, dict) else {value}
                self.assertEqual(values, {None}, f"{section}.{name}")

    def test_a_malformed_settlement_leaves_no_partial_figures(self):
        malformed = {**self.good["settlements"][0], "id": "stl_bad", "amount": {"value": "?", "currency": "EUR"}}
        self._stub_4776(**{**self.good, "settlements": [*self.good["settlements"], malformed]})
        metrics = FinancialDashboard()._get_settlement_metrics()
        self.assertTrue(metrics["error"])
        self.assertIsNone(metrics["recent_settlements"])
        for period in ("current_month", "last_30_days"):
            self.assertEqual(set(metrics[period].values()), {None}, period)

    def test_the_cost_rate_is_not_given_without_revenue_but_the_costs_are(self):
        self._stub_4776(**{**self.good, "payments": _status_4776(500)})
        breakdown = FinancialDashboard()._get_cost_breakdown()
        self.assertEqual(breakdown["current_month"]["total_costs"], 0.0)
        self.assertIsNone(breakdown["cost_rate"])
        self.assertIn("500 Server Error", breakdown["error"])

    def test_the_financial_report_has_no_totals_without_the_settlements(self):
        self._stub_4776(**{**self.good, "settlements": _status_4776(500)})
        report = get_financial_report("month")
        self.assertIn("500 Server Error", report["error"])
        self.assertEqual(set(report["summary"].values()), {None})

    def test_the_financial_report_keeps_its_totals_without_the_invoices(self):
        self._stub_4776(**{**self.good, "invoices": _status_4776(500)})
        report = get_financial_report("month")
        self.assertIn("500 Server Error", report["error"])
        self.assertNotIn("vat_summary", report)
        self.assertEqual((report["summary"]["settlement_count"], report["summary"]["net_income"]), (1, 0.0))

    def test_the_financial_report_gives_the_reason_its_totals_are_missing(self):
        self._stub_4776(**{**self.good, "settlements": _status_4776(500), "invoices": _status_4776(401)})
        report = get_financial_report("month")
        self.assertIn("500 Server Error", report["error"])
        self.assertNotIn("vat_summary", report)

    # -- Mollie Balance Report --------------------------------------------------------------

    def test_the_balance_report_fails_in_a_request_instead_of_showing_a_zero_balance(self):
        """Raised, because a Number Card shows no messages and would add an empty result up to 0.

        Called directly: the shipped report has no ``ref_doctype``, so no card can run it yet.
        """
        for name, answer in {**FAILURES_4797, "markup": _markup_4797}.items():
            with self.subTest(failure=name):
                self._stub_4776(**{**self.good, "balances": answer})
                with _web_request_4797(), self.assertRaises(frappe.ValidationError) as failed:
                    balance_report.execute({})
                self.assertIn("Error loading Mollie balance data", str(failed.exception))
                self.assertNotIn("<", str(failed.exception))

    def test_the_balance_report_has_a_row_without_amounts_in_a_background_job(self):
        for name, answer in {**FAILURES_4797, "markup": _markup_4797}.items():
            with self.subTest(failure=name):
                self._stub_4776(**{**self.good, "balances": answer})
                _columns, (row,) = balance_report.execute({})
                self.assertRegex(row["status"], "^Not available: .+")
                self.assertNotIn("<", row["status"])
                self.assertEqual([row[amount] for amount in ("available", "pending", "total")], [None] * 3)

    def test_a_failed_balance_report_does_not_stop_the_other_monthly_mails(self):
        """frappe's ``send_monthly`` sends all reports in one unguarded loop.

        The shipped report has no ``ref_doctype``, so no Auto Email Report of it works yet; this test
        fills it in for itself.
        """
        frappe.db.set_value("Report", "Mollie Balance Report", "ref_doctype", "Mollie Settings")
        frappe.clear_document_cache("Report", "Mollie Balance Report")
        self.addCleanup(frappe.clear_document_cache, "Report", "Mollie Balance Report")
        frappe.db.set_value("Auto Email Report", {"enabled": 1}, "enabled", 0)
        mails = []
        for position, report in enumerate(("ToDo", "Mollie Balance Report", "ToDo")):
            mail = self._monthly_mail_4797(report)
            # send_monthly takes the newest first
            mail.db_set("creation", add_to_date(now_datetime(), hours=-position), update_modified=False)
            mails.append(mail.name)
        order = frappe.get_all("Auto Email Report", {"enabled": 1, "frequency": "Monthly"}, pluck="name")
        self.assertEqual(order, mails, "premise: one before and one after the Mollie report")

        self._stub_4776(**{**self.good, "balances": _markup_4797})
        # Mock justified: in a test frappe.sendmail commits and opens an SMTP connection at once.
        with patch.object(frappe, "sendmail") as sendmail:
            send_monthly()

        sent = {call.kwargs["reference_name"]: call.kwargs["message"] for call in sendmail.call_args_list}
        self.assertEqual(list(sent), mails)
        html = sent[mails[1]]
        self.assertIn("Not available: ", html)
        self.assertNotIn("<img src=x", html)
        self.assertNotRegex(html, r"0[.,]00")

    def _monthly_mail_4797(self, report):
        mail = frappe.get_doc(
            {
                "doctype": "Auto Email Report",
                "report": report,
                "user": "Administrator",
                "enabled": 1,
                "send_if_data": 0,
                "email_to": "outage-4797@example.com",
                "frequency": "Monthly",
                "format": "HTML",
            }
        ).insert()
        self.track_doc("Auto Email Report", mail.name)
        return mail

    def test_the_balance_report_does_not_need_the_other_parts(self):
        down = _status_4776(500)
        self._stub_4776(**{**{name: down for name in self.good}, "balances": self.good["balances"]})
        _columns, data = balance_report.execute({})
        self.assertEqual([(r["currency"], r["available"], r["total"]) for r in data], [("EUR", 100.0, 107.0)])

    def test_control_the_balance_report_of_an_account_without_balances(self):
        self._stub_4776(**{**self.good, "balances": []})
        _columns, data = balance_report.execute({})
        self.assertEqual([row["total"] for row in data], [0.0])

    # -- not a Mollie failure ---------------------------------------------------------------

    def test_lock_errors_and_job_timeouts_are_not_turned_into_a_result(self):
        def report_in_a_request():
            with _web_request_4797():
                balance_report.execute({})

        calls = {
            "dashboard": get_dashboard_data,
            "balance report in a job": lambda: balance_report.execute({}),
            "balance report in a request": report_in_a_request,
        }
        for error in _NOT_MOLLIE_4797:
            for client, method in (
                (BalancesClient, "list_balances"),
                (SettlementsClient, "get"),
                (SettlementsClient, "get_next_settlement"),
                (PaymentsClient, "get"),
                (PaymentsClient, "__init__"),
            ):
                for name, call in calls.items():
                    with self.subTest(error=type(error).__name__, at=f"{client.__name__}.{method}", via=name):
                        self._stub_4776(**self.good)
                        # Mock justified: a database lock error or RQ's alarm inside the client.
                        with patch.object(client, method, side_effect=error):
                            with self.assertRaises(type(error)):
                                call()
            with self.subTest(error=type(error).__name__, via="financial report"):
                with patch.object(SettlementsClient, "get", side_effect=error):
                    with self.assertRaises(type(error)):
                        get_financial_report("month")

    def test_the_token_is_not_shown_or_logged(self):
        rows_before = set(frappe.get_all("Error Log", pluck="name", limit=0))
        seen = []

        def refuse(request):
            seen.append(request.headers["Authorization"])
            raise requests.exceptions.ConnectionError("stubbed: connection refused")

        with patch.dict(frappe.local.conf, {"developer_mode": 1}):
            self._stub_4776(**{name: refuse for name in self.good})
            shown = frappe.as_json(get_dashboard_data())
            mailed = frappe.as_json(balance_report.execute({}))
            with _web_request_4797(), self.assertRaises(frappe.ValidationError) as failed:
                balance_report.execute({})
        (header,) = set(seen)
        token = header.removeprefix("Bearer ")
        self.assertGreater(len(token), 10, "premise: a token was sent")
        new_rows = set(frappe.get_all("Error Log", pluck="name", limit=0)) - rows_before
        self.assertTrue(new_rows, "premise: it was logged")
        logged = "".join(frappe.get_all("Error Log", filters={"name": ["in", list(new_rows)]}, pluck="error"))
        for text in (shown, mailed, str(failed.exception), logged, frappe.as_json(frappe.local.message_log)):
            self.assertNotIn(token, text)
