"""
#4776: a Mollie list that could not be fetched, or not completely, was handed on as an empty (or
shorter) list. The bulk import then reported "completed" with 0 transactions.

The real clients run against a stubbed transport (``HTTPAdapter.send``), so nothing leaves the process.
"""

from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import frappe
import requests
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.mollie_account_fixtures import provisioned_mollie_settings
from verenigingen.tests.payment.test_bank_transaction_reconciliation import BTRBase
from verenigingen.tests.payment.test_bulk_transaction_importer_sweep import _BulkImporterSweepBase
from verenigingen.tests.payment.test_mollie_bulk_import_payments_strategy_removed_4009 import (
    _FROM,
    _FROM_DT,
    _TO,
    _TO_DT,
)
from verenigingen.tests.support.mollie_transport_stub import stub_mollie_transport
from verenigingen.tests.support.no_worker_dispatch import NoWorkerDispatch
from verenigingen.verenigingen.doctype.mt940_import import mt940_import as controller
from verenigingen.verenigingen_payments.clients.balances_client import BalancesClient
from verenigingen.verenigingen_payments.clients.bulk_transaction_importer import estimate_bulk_import_size
from verenigingen.verenigingen_payments.clients.settlements_client import SettlementsClient
from verenigingen.verenigingen_payments.core.http_client import ResilientHTTPClient
from verenigingen.verenigingen_payments.core.mollie_base_client import IncompleteListError
from verenigingen.verenigingen_payments.utils import (
    bank_transaction_reconciliation as btr,
    bank_transaction_status as bts,
)

# Mock justified: the outgoing staff mail.
_ALERT_4776 = (
    "verenigingen.verenigingen_payments.utils.payment_alert_service.PaymentAlertService.send_reconciliation_alert"
)
# Refused by http.client, by requests, and by the latin-1 encoding of a header value.
_UNSENDABLE_TOKENS_4776 = (
    "access_secret4776\n",
    "access_\nsecret4776",
    "access_secret4776\u20ac",
    "access_secret4776\u200b",
)
_NEXT = "https://api.mollie.com/v2/settlements?from=stl_page2&limit=250"


def _status_4776(code):
    return lambda request: (code, {"status": code, "title": "stubbed", "detail": "stubbed failure"})


def _no_connection_4776(request):
    raise requests.exceptions.ConnectionError("stubbed: connection refused")


def _two_pages_4776(first_page_items, second, next_href=_NEXT):
    """Page 1 is fine and points to a next page; ``second(request)`` answers that one."""

    def answer(request):
        if "from" in parse_qs(urlsplit(request.url).query):
            return second(request)
        return 200, {"_embedded": {"settlements": first_page_items}, "_links": {"next": {"href": next_href}}}

    return answer


class _MollieFetchFailureMixin4776:
    def _stub_4776(self, **answers):
        # The retry policy waits seconds between attempts; the attempts themselves still run.
        waiting = patch("verenigingen.verenigingen_payments.core.resilience.retry_policy.time.sleep")
        waiting.start()
        self.addCleanup(waiting.stop)
        self.expectErrorLog("stubbed", "Mollie")
        return stub_mollie_transport(self, answers)


class TestBulkImportFetchFailure4776(_MollieFetchFailureMixin4776, _BulkImporterSweepBase):
    def setUp(self):
        super().setUp()
        self.settlement = {
            "id": f"stl_4776_{self.uid}",
            "reference": f"ref-4776-{self.uid}",
            "amount": {"value": "58.50", "currency": "EUR"},
            "settledAt": "2024-03-12T00:00:00.000Z",
        }
        page = [self.settlement]
        self.failures = {
            "connection": _no_connection_4776,
            "401": _status_4776(401),
            "500": _status_4776(500),
            "200 that is not JSON": lambda request: (200, "<html>maintenance</html>"),
            "200 without a list": lambda request: (200, {}),
            "200 null": lambda request: (200, None),
            "200 with a null collection": lambda request: (200, {"_embedded": None}),
            "page 2: 500": _two_pages_4776(page, _status_4776(500)),
            "page 2: not JSON": _two_pages_4776(page, lambda request: (200, "<html>maintenance</html>")),
            "page 2: JSON without a list": _two_pages_4776(page, lambda request: (200, {"id": "stl_x"})),
            "page 2: no cursor in the link": _two_pages_4776(
                page, _status_4776(500), next_href="https://api.mollie.com/v2/settlements?page=2"
            ),
        }

    def _records_4776(self):
        return set(frappe.get_all("MT940 Import", filters={"bank_account": self.bank_account}, pluck="name"))

    def _import_4776(self):
        before = self._records_4776()
        result = self.imp.import_transactions(_FROM_DT, _TO_DT, "hybrid", self.company, self.bank_account)
        (record,) = self._records_4776() - before
        self.created_records.append(("MT940 Import", record))
        return result, frappe.get_doc("MT940 Import", record)

    def _booked_4776(self):
        return frappe.db.count("Bank Transaction", {"reference_number": self.settlement["id"]})

    def test_a_failed_fetch_is_not_reported_as_completed(self):
        for number, (name, answer) in enumerate(self.failures.items()):
            # Its own settlement each time: a row booked for one failure cannot redden the next.
            self.settlement["id"] = f"stl_4776_{number}_{self.uid}"
            with self.subTest(failure=name):
                requested = self._stub_4776(settlements=answer)
                result, record = self._import_4776()
                self.assertIn("/v2/settlements", requested, "premise: Mollie was asked")
                self.assertEqual(result["status"], "completed_with_errors")
                self.assertEqual(len(result["errors"]), 1, result["errors"])
                self.assertIn("Settlement data import failed", result["errors"][0])
                self.assertNotIn("NoneType", result["errors"][0])
                self.assertEqual(record.import_status, "Completed With Errors")
                self.assertIn("Settlement data import failed", record.error_log)
                # Nothing of a partial list is booked: the next run reads the whole list again.
                self.assertEqual(self._booked_4776(), 0)

    def test_control_an_empty_list_is_completed(self):
        self._stub_4776(settlements=[])
        result, record = self._import_4776()
        self.assertEqual((result["status"], result["errors"]), ("completed", []))
        self.assertEqual(record.import_status, "Completed")

    def test_control_both_pages_of_a_complete_list_are_booked(self):
        second = dict(self.settlement, id=f"stl_4776_b_{self.uid}", reference=f"ref-4776-b-{self.uid}")
        last_page = {"_embedded": {"settlements": [second]}, "_links": {"next": None}}
        self._stub_4776(settlements=_two_pages_4776([self.settlement], lambda request: (200, last_page)))
        result, _record = self._import_4776()
        self.assertEqual((result["status"], result["transactions"]["settlements_imported"]), ("completed", 2))

    def test_a_submitted_import_document_ends_failed_with_the_reason(self):
        self._stub_4776(settlements=_status_4776(500))
        before = self._records_4776()
        created = controller.create_mollie_bulk_import(_FROM, _TO, "hybrid", self.company, self.bank_account)
        self.assertTrue(created["success"], created)
        shown = controller.submit_import(created["import_doc_name"])
        self.created_records.extend(("MT940 Import", name) for name in self._records_4776() - before)
        self.assertEqual(shown["import_status"], "Failed")
        self.assertIn("500 Server Error", shown["import_summary"])
        stored = frappe.db.get_value("MT940 Import", created["import_doc_name"], "error_log")
        self.assertIn("500 Server Error", stored)

    def test_the_estimate_says_it_failed_instead_of_zero(self):
        self._stub_4776(settlements=_status_4776(500))
        estimate = estimate_bulk_import_size(_FROM, _TO)
        self.assertIn("500 Server Error", estimate.get("error", ""))
        self.assertNotIn("settlements_count", estimate)

    def test_control_the_estimate_of_an_empty_list_is_zero(self):
        self._stub_4776(settlements=[])
        estimate = estimate_bulk_import_size(_FROM, _TO)
        self.assertEqual((estimate["settlements_count"], estimate.get("error")), (0, None))


class TestSettlementsClientFetchFailure4776(_MollieFetchFailureMixin4776, EnhancedTestCase):
    def test_settlement_payments_raise_and_are_not_guessed_from_another_list(self):
        requested = self._stub_4776(
            stl_4776=lambda request: (200, {"id": "stl_4776"}),
            payments=_status_4776(500),
        )
        with self.assertRaises(requests.exceptions.HTTPError):
            SettlementsClient().get_payments_for_settlement("stl_4776")
        # "/v2/payments" holds recent payments of every settlement: an answer from there can be short.
        self.assertEqual(set(requested), {"/v2/settlements/stl_4776", "/v2/settlements/stl_4776/payments"})

    def test_control_a_settlement_without_payments_is_an_empty_list(self):
        self._stub_4776(stl_4776=lambda request: (200, {"id": "stl_4776"}), payments=[])
        self.assertEqual(SettlementsClient().get_payments_for_settlement("stl_4776"), [])

    def test_a_settlement_list_cut_off_at_the_page_limit_is_an_error(self):
        # Mock justified: the transport's rate limiter would make 100 real passes take many seconds.
        endless = ({"_embedded": {"x": [{"id": "x"}]}, "_links": {"next": {"href": _NEXT}}}, 200)
        with patch.object(ResilientHTTPClient, "request", return_value=endless):
            self.expectErrorLog("Mollie")
            with self.assertRaises(IncompleteListError):
                SettlementsClient().get("settlements", paginated=True)
            # Other lists (balance transactions, newest first) keep the documented cut-off.
            self.assertEqual(len(BalancesClient().get("balances", paginated=True)), 100)

    def test_a_token_that_cannot_be_sent_is_not_in_the_error(self):
        self.expectErrorLog("Mollie")
        # Port 9 on loopback: the header is refused before anything is sent.
        for token in _UNSENDABLE_TOKENS_4776:
            with self.subTest(token=token), patch.object(
                SettlementsClient, "BASE_URL", "http://127.0.0.1:9/v2/"
            ), patch("verenigingen.verenigingen_payments.core.resilience.retry_policy.time.sleep"):
                with self.assertRaises(requests.exceptions.InvalidHeader) as refused:
                    SettlementsClient(api_key=token).get_settlements_by_date_range(_FROM, _TO)
                self.assertNotIn("secret4776", str(refused.exception))
        logged = frappe.get_all("Error Log", filters={"method": ["like", "Mollie%"]}, pluck="error", limit=20)
        self.assertTrue([row for row in logged if "cannot be sent" in row], "premise: it was logged")
        # The traceback in the row prints a chained exception too.
        self.assertEqual(frappe.db.count("Error Log", {"error": ["like", "%secret4776%"]}), 0)


class TestReconciliationFetchFailure4776(_MollieFetchFailureMixin4776, NoWorkerDispatch, BTRBase):
    """The daily pool run: a Mollie outage must not stop it or take a deposit out of the pool."""

    def _deposit_4776(self, accounts, amount):
        return self._make_bank_transaction(
            deposit=amount,
            description=f"REF {self.reference_4776} Mollie betalingen",
            date=today(),
            bank_account=accounts["bank_account_doc"],
            submit=True,
        ).name

    def _run_pool_4776(self, accounts):
        return self.mgr.reconcile_bank_transactions(
            bank_account=accounts["bank_account_doc"], from_date=add_days(today(), -1), to_date=today()
        )

    def setUp(self):
        super().setUp()
        self.settlement_id_4776 = f"stl_4776_{frappe.generate_hash(length=6)}"
        self.reference_4776 = f"4776{frappe.generate_hash(length=6)}.2612.01".upper()

    def test_without_the_settlement_list_the_run_finishes_and_asks_once(self):
        with provisioned_mollie_settings(company=self._company, commits=False) as accounts:
            requested = self._stub_4776(settlements=_status_4776(401))
            deposits = [self._deposit_4776(accounts, amount) for amount in (27.5, 28.5)]
            with patch.object(
                SettlementsClient,
                "get_settlements_by_date_range",
                autospec=True,
                side_effect=SettlementsClient.get_settlements_by_date_range,
            ) as fetch:
                result = self._run_pool_4776(accounts)
            self.assertEqual((result["total_transactions"], result["matched"]), (2, 0))
            self.assertIn("/v2/settlements", requested)
            self.assertEqual(fetch.call_count, 1, "one window: not once per transaction")
            for name in deposits:
                self.assertNotIn(
                    frappe.db.get_value("Bank Transaction", name, bts.FIELD), bts.TERMINAL_OUTCOMES
                )

    def test_without_the_payments_nothing_is_booked_and_the_reason_is_on_the_deposit(self):
        settlement = {
            "id": self.settlement_id_4776,
            "reference": self.reference_4776,
            "amount": {"value": "27.50", "currency": "EUR"},
            "settledAt": f"{today()}T10:00:00+00:00",
        }
        with provisioned_mollie_settings(company=self._company, commits=False) as accounts:
            self._stub_4776(
                settlements=[settlement],
                payments=_status_4776(500),
                **{self.settlement_id_4776: lambda request: (200, settlement)},
            )
            deposit = self._deposit_4776(accounts, 27.5)
            self.assertEqual(self._run_pool_4776(accounts)["matched"], 0)

            for doctype in ("Payment Entry", "Journal Entry"):
                self.assertFalse(
                    frappe.db.exists(doctype, {"custom_mollie_settlement_id": self.settlement_id_4776})
                )
            self.assertNotIn(
                frappe.db.get_value("Bank Transaction", deposit, bts.FIELD), bts.TERMINAL_OUTCOMES
            )
            comments = frappe.get_all(
                "Comment",
                filters={"reference_doctype": "Bank Transaction", "reference_name": deposit},
                pluck="content",
            )
            retry = [c for c in comments if self.mgr.RETRY_COMMENT_MARKER in c]
            self.assertEqual(len(retry), 1, comments)
            self.assertIn("500 Server Error", retry[0])

    def test_a_lock_error_during_a_fetch_is_not_taken_for_a_mollie_failure(self):
        with provisioned_mollie_settings(company=self._company, commits=False) as accounts:
            deposit = frappe.get_doc("Bank Transaction", self._deposit_4776(accounts, 27.5))
            for method, call in (
                ("get_settlements_by_date_range", lambda: self._run_pool_4776(accounts)),
                (
                    "get_payments_for_settlement",
                    lambda: self.mgr.process_mollie_settlement(deposit, self.settlement_id_4776, {}),
                ),
            ):
                # Mock justified: a database lock error inside the client's own logging.
                with self.subTest(method=method), patch.object(
                    SettlementsClient, method, side_effect=frappe.QueryDeadlockError("stubbed")
                ):
                    self.expectErrorLog("stubbed")
                    with self.assertRaises(frappe.QueryDeadlockError):
                        call()

    # -- a settlement booked over several runs ---------------------------------------------

    def _two_payment_settlement_4776(self, accounts):
        """Payments of 30 and 20, costs 1.50, deposit 48.50. The second invoice is still a draft, so
        a first run can book only the first payment."""
        invoices = [
            self._make_member_with_invoice(first_name=f"S4776{n}", grand_total=amount, submit=submit)["invoice"]
            for n, (amount, submit) in enumerate(((30.0, True), (20.0, False)))
        ]
        settlement = {
            "id": self.settlement_id_4776,
            "reference": self.reference_4776,
            "amount": {"value": "48.50", "currency": "EUR"},
            "settledAt": f"{today()}T10:00:00+00:00",
            "periods": {"2026": {"12": {"costs": [{"amountNet": {"value": "1.50"}}]}}},
        }
        payments = [
            {
                "id": f"tr_{n}_{self.settlement_id_4776}",
                "metadata": {"invoice_id": invoice.name},
                "amount": {"value": value, "currency": "EUR"},
            }
            for n, (invoice, value) in enumerate(zip(invoices, ("30.00", "20.00")))
        ]
        return settlement, payments, invoices, self._deposit_4776(accounts, 48.5)

    def _pool_run_answered_4776(self, accounts, settlement, payments):
        self._stub_4776(
            settlements=[settlement],
            payments=payments,
            **{settlement["id"]: lambda request: (200, settlement)},
        )
        self.mgr = type(self.mgr)()  # every scheduled run builds a new manager
        return self._run_pool_4776(accounts)

    def _posted_4776(self):
        stamped = {"custom_mollie_settlement_id": self.settlement_id_4776, "docstatus": ["<", 2]}
        return (
            sorted(frappe.get_all("Payment Entry", filters=stamped, pluck="received_amount")),
            sorted(frappe.get_all("Journal Entry", filters=stamped, pluck="total_debit")),
        )

    def _comments_4776(self, deposit):
        return frappe.get_all(
            "Comment",
            filters={"reference_doctype": "Bank Transaction", "reference_name": deposit},
            pluck="content",
            order_by="creation asc",
        )

    def test_an_outage_between_two_runs_does_not_end_a_partly_booked_settlement(self):
        for code in (500, 429):
            self.settlement_id_4776 = f"stl_4776_{code}_{frappe.generate_hash(length=6)}"
            self.reference_4776 = f"4776{frappe.generate_hash(length=6)}.2612.01".upper()
            with self.subTest(code=code), provisioned_mollie_settings(
                company=self._company, commits=False
            ) as accounts, patch(_ALERT_4776) as alert:
                settlement, payments, invoices, deposit = self._two_payment_settlement_4776(accounts)

                self._pool_run_answered_4776(accounts, settlement, payments)
                self.assertEqual(self._posted_4776(), ([30.0], []), "premise: one of two booked")

                self._pool_run_answered_4776(accounts, settlement, _status_4776(code))
                self.assertEqual(self._posted_4776(), ([30.0], []))
                self.assertEqual(
                    frappe.db.get_value("Bank Transaction", deposit, bts.FIELD), bts.PARTIAL
                )
                self.assertIn(f"{code} ", self._comments_4776(deposit)[-1])
                self.assertNotIn("re-queue", " ".join(self._comments_4776(deposit)))

                invoices[1].submit()
                self._pool_run_answered_4776(accounts, settlement, payments)
                everything = ([20.0, 30.0], [1.5, 48.5])
                self.assertEqual(self._posted_4776(), everything)
                self.assertEqual(
                    frappe.db.get_value("Bank Transaction", deposit, bts.FIELD), "Mollie Settlement Processed"
                )
                self._pool_run_answered_4776(accounts, settlement, payments)
                self.assertEqual(self._posted_4776(), everything, "booked once")
                alert.assert_not_called()

    def test_a_refused_token_is_not_logged_with_the_local_variables(self):
        """With developer_mode the reconciliation's Error Log rows hold the locals of every frame."""
        self.expectErrorLog("Mollie", "mollie")
        deposit = self._make_bank_transaction(deposit=27.5, date=today())
        match = {"type": "mollie_settlement", "reference": self.settlement_id_4776, "settlement_data": {}}
        for token in _UNSENDABLE_TOKENS_4776:
            # Port 9 on loopback: the header is refused before anything is sent.
            with self.subTest(token=ascii(token)), patch.dict(
                frappe.local.conf, {"developer_mode": 1}
            ), patch.object(SettlementsClient, "BASE_URL", "http://127.0.0.1:9/v2/"), patch.object(
                btr, "SettlementsClient", side_effect=lambda token=token: SettlementsClient(api_key=token)
            ):
                rows_before = frappe.db.count("Error Log")
                self.assertFalse(self.mgr.create_reconciliation(self._txn_dict(deposit), match))
                self.assertGreater(frappe.db.count("Error Log"), rows_before, "premise: it was logged")
                self.assertTrue(
                    frappe.db.exists("Error Log", {"error": ["like", "%Traceback with variables%"]}),
                    "premise: a row with local variables",
                )
                self.assertEqual(frappe.db.count("Error Log", {"error": ["like", "%secret4776%"]}), 0)

    def test_a_lasting_outage_ends_with_a_true_account_of_what_is_booked(self):
        with provisioned_mollie_settings(company=self._company, commits=False) as accounts, patch(
            _ALERT_4776
        ) as alert:
            settlement, payments, _invoices, deposit = self._two_payment_settlement_4776(accounts)
            self._pool_run_answered_4776(accounts, settlement, payments)
            for _run in range(3):
                self.assertNotEqual(
                    frappe.db.get_value("Bank Transaction", deposit, bts.FIELD), bts.FAILED
                )
                alert.assert_not_called()
                self._pool_run_answered_4776(accounts, settlement, _status_4776(500))
            self.assertEqual(frappe.db.get_value("Bank Transaction", deposit, bts.FIELD), bts.FAILED)
            self.assertEqual(self._posted_4776(), ([30.0], []))
            self._pool_run_answered_4776(accounts, settlement, _status_4776(500))

            last = self._comments_4776(deposit)[-1]
            entry = frappe.db.get_value(
                "Payment Entry", {"custom_mollie_settlement_id": self.settlement_id_4776}, "name"
            )
            for text in ("giving up after 4 attempts", "500 Server Error", "this run booked nothing", entry):
                self.assertIn(text, last)
            self.assertIn("left at least one payment of the settlement open", last)
            self.assertNotIn("re-queue", last)

            alert.assert_called_once()
            sent = alert.call_args.kwargs
            self.assertEqual(sent["transaction_id"], deposit)
            for text in (entry, "500 Server Error", "at least one payment of the settlement open"):
                self.assertIn(text, sent["details"])
            self.assertNotIn("re-queue", sent["details"])

    def test_an_earlier_outage_does_not_excuse_a_later_failure_after_booking(self):
        """The same manager: the payments cannot be read, then they can, the second payment is
        booked and the payout fails. That is #4552's case, not "this run booked nothing"."""
        with provisioned_mollie_settings(company=self._company, commits=False) as accounts, patch(
            _ALERT_4776
        ) as alert:
            settlement, payments, invoices, deposit = self._two_payment_settlement_4776(accounts)
            self._pool_run_answered_4776(accounts, settlement, payments)
            self._pool_run_answered_4776(accounts, settlement, _status_4776(500))
            invoices[1].submit()
            self._stub_4776(payments=payments, **{settlement["id"]: lambda request: (200, settlement)})
            # Injected fault: the payout entry cannot be booked.
            with patch.object(self.mgr, "_book_settlement_payout", side_effect=RuntimeError("stubbed")):
                self._run_pool_4776(accounts)
            self.assertEqual(self._posted_4776(), ([20.0, 30.0], []), "premise: this run booked one")
            self.assertEqual(frappe.db.get_value("Bank Transaction", deposit, bts.FIELD), bts.FAILED)
            alert.assert_called_once()

    def test_vouchers_the_deposit_does_not_know_about_stay_terminal(self):
        """#4552: same outage, but the deposit has no record of a partial run of THIS settlement, or
        the payout is already booked."""
        for case in ("no partial label", "partial label of another settlement", "payout booked"):
            self.settlement_id_4776 = f"stl_4776_{frappe.generate_hash(length=6)}"
            self.reference_4776 = f"4776{frappe.generate_hash(length=6)}.2612.01".upper()
            with self.subTest(case=case), provisioned_mollie_settings(
                company=self._company, commits=False
            ) as accounts, patch(_ALERT_4776) as alert:
                settlement, payments, _invoices, deposit = self._two_payment_settlement_4776(accounts)
                self._pool_run_answered_4776(accounts, settlement, payments)
                if case == "no partial label":
                    frappe.db.set_value("Bank Transaction", deposit, bts.FIELD, "")
                elif case == "payout booked":
                    self.mgr._book_settlement_payout(frappe.get_doc("Bank Transaction", deposit), settlement)
                else:
                    for name in frappe.get_all("Comment", filters={"reference_name": deposit}, pluck="name"):
                        frappe.db.set_value(
                            "Comment", name, "content", "Mollie settlement stl_other only partly allocated"
                        )
                posted = self._posted_4776()

                self._pool_run_answered_4776(accounts, settlement, _status_4776(500))
                self.assertEqual(frappe.db.get_value("Bank Transaction", deposit, bts.FIELD), bts.FAILED)
                alert.assert_called_once()
                self._pool_run_answered_4776(accounts, settlement, payments)
                self.assertEqual(self._posted_4776(), posted, "out of the pool: nothing booked twice")
