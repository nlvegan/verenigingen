"""Processing several Mollie payments in one go: each payment is stored on its own (#4935).

A deadlock (1213) undoes the whole transaction, so payments of the same click that were already counted as
processed lost their booking. The errors are raised in the database driver; for a deadlock the transaction
is really rolled back, and the lost connection is a real KILL. Only the Mollie transport is a stand-in.
"""

import json
import threading
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import frappe
import MySQLdb
from frappe.utils.response import build_response
from werkzeug.test import EnvironBuilder

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.payment import test_bulk_payment_checker as _bulk
from verenigingen.tests.payment import test_mollie_gap_donation_financial_chain as _donation
from verenigingen.tests.support.mollie_settings import pin_mollie_clearing_account
from verenigingen.tests.unit.test_termination_sweep_4846 import FAULTS_4846
from verenigingen.verenigingen_payments.mollie.tests import test_dues_payment_processor_creation_unit as _dues
from verenigingen.verenigingen_payments.page.mollie_bulk_payment_discovery import (
    mollie_bulk_payment_discovery as page,
)

DEADLOCK_4935 = FAULTS_4846["deadlock"]
TIMEOUT_4935 = FAULTS_4846["job timeout"]
LOCK_WAIT_4935 = {"code": 1205}
ORDINARY_4935 = {"code": 1406, "error_class": MySQLdb.DataError, "message": "Data too long"}
MOLLIE_4935 = "verenigingen.verenigingen_payments.mollie"
SETTINGS_4935 = "verenigingen.verenigingen_payments.doctype.mollie_settings.mollie_settings.MollieSettings"


def _writes_4935(verb, table, payment_id):
    """Selects the driver statements that write this payment in this table."""
    start = f"{verb} `tab{table}`"
    return lambda text, args: text.lstrip().startswith(start) and payment_id in f"{text} {args}"


class _Transport4935:
    """The Mollie SDK client: answers with the payments of the test, and can run something first."""

    def __init__(self, payments, before):
        self.asked = []
        self._payments = payments
        self._before = before
        self.payments = SimpleNamespace(get=self._get)

    def set_api_key(self, _key):
        return None

    def _get(self, payment_id):
        self.asked.append(payment_id)
        self._before.pop(payment_id, lambda: None)()
        return self._payments[payment_id]


class _Bulk4935Mixin:
    def _create_committed_4935(self):
        """Store the fixture, as the run commits and rolls back, and open a connection as a request has."""
        # Mock justified: the live worker would run the jobs of the committed fixture
        no_jobs = patch("rq.Queue.enqueue_call")
        no_jobs.start()
        self.addCleanup(no_jobs.stop)
        self.expectErrorLog("")
        frappe.db.commit()
        frappe.db.close()

    def _create_end_of_request_4935(self):
        """Frappe commits at the end of a web request."""
        frappe.db.commit()

    def _process_4935(self, payments, *faults, before=None):
        """The real endpoint for several payments."""
        answer = self._call_page_4935(
            lambda: page.process_bulk_payments([p.id for p in payments]), payments, *faults, before=before
        )
        self.assertTrue(answer["success"], answer)
        return answer["data"]

    def _call_page_4935(self, call, payments, *faults, before=None):
        """Call an endpoint of the page while Mollie has these payments. Each fault must fire."""
        transport = _Transport4935({p.id: p for p in payments}, before or {})
        client = SimpleNamespace(sdk_client=transport, _get_mollie_client=lambda: transport)
        with ExitStack() as stack:
            # Mock justified: the Mollie transport; the constructor of the client needs a key
            for target in (
                "core.client.MollieClient",
                "services.dues_payment_processor.MollieClient",
                "services.order_payment_processor.MollieClient",
            ):
                stack.enter_context(patch(f"{MOLLIE_4935}.{target}", return_value=client))
            stack.enter_context(patch(f"{SETTINGS_4935}.get_mollie_client", return_value=transport))
            stack.enter_context(patch(f"{SETTINGS_4935}.get_api_key", return_value="test_4935"))
            stack.enter_context(patch("mollie.api.client.Client", return_value=transport))
            fired = [stack.enter_context(driver_fault(**fault)) for fault in faults]
            answer = call()
        self.assertTrue(all(fired), "a fault never fired")
        self.asked_4935 = transport.asked
        self._create_end_of_request_4935()
        return answer

    def _server_messages_4935(self, data):
        """The messages in the real answer. Frappe shows them, and first closes the page's own dialog."""
        request = EnvironBuilder(path="/api/method/x").get_request()
        with (
            patch.object(frappe.local, "request", request, create=True),
            patch.object(frappe.local, "response", frappe._dict(message=data)),
        ):
            answer = json.loads(build_response("json").data)
        self.assertEqual(answer["message"], data)
        return [json.loads(m)["message"] for m in json.loads(answer.get("_server_messages") or "[]")]

    def _assert_counts_4935(self, data, **expected):
        names = ("processed", "errors", "already_processed", "skipped", "not_tried")
        counts = {name: data.get(name) for name in names if data.get(name)}
        self.assertEqual(counts, expected, data)
        self.assertEqual(sum(counts.values()), data["total"], data)

    def _detail_4935(self, data, payment):
        (detail,) = [d for d in data["details"] if d["payment_id"] == payment.id]
        return detail

    def _bank_rows_4935(self, payment):
        return frappe.get_all("Bank Transaction", {"reference_number": payment.id}, pluck="docstatus")


class TestBulkProcessing4935(_Bulk4935Mixin, _dues.DuesCreationTestBase):
    def setUp(self):
        super().setUp()
        self.member = self._member_with_customer()
        self.customer_id = f"cst_{frappe.generate_hash(length=10)}"
        frappe.db.set_value("Member", self.member.name, "mollie_customer_id", self.customer_id)
        self.dues = [self._payment_4935("contributie", self.customer_id) for _ in range(3)]
        self.orders = [self._payment_4935(f"Bestelling 2025-5598{n}") for n in range(3)]
        self._create_committed_4935()

    def _payment_4935(self, description, customer_id=None):
        return _dues.FakeMolliePayment(
            id=f"tr_{frappe.generate_hash(length=12)}", description=description, customer_id=customer_id
        )

    def _at_second_4935(self, payments, fault, verb="INSERT INTO", table="Bank Transaction"):
        return {**fault, "predicate": _writes_4935(verb, table, payments[1].id)}

    def _assert_stopped_4935(self, data, payments):
        """The first is booked, the second failed and left nothing, the third was not tried."""
        self._assert_counts_4935(data, processed=1, errors=1, not_tried=1)
        self.assertTrue(data.get("stopped"), data)
        self.assertEqual([self._bank_rows_4935(p) for p in payments], [[1], [], []])
        self.assertEqual([self._detail_4935(data, p).get("booked") for p in payments], [True, False, False])
        self.assertNotIn(payments[2].id, self.asked_4935)

    def test_control_all_payments_are_booked(self):
        data = self._process_4935(self.dues)
        self._assert_counts_4935(data, processed=3)
        self.assertEqual([self._bank_rows_4935(p) for p in self.dues], [[1], [1], [1]])
        self.assertFalse(data.get("stopped"))
        self._assert_counts_4935(self._process_4935(self.dues), already_processed=3)

    def test_a_deadlock_stops_and_keeps_what_was_booked(self):
        for payments in (self.dues, self.orders):
            with self.subTest(payments[0].description):
                data = self._process_4935(payments, self._at_second_4935(payments, DEADLOCK_4935))
                self._assert_stopped_4935(data, payments)

    def test_a_deadlock_that_code_below_kept_or_changed_stops_too(self):
        """Also when the payment then reads as booked: what was done before the deadlock is gone."""
        from verenigingen.verenigingen_payments.mollie.services.payment_type_router import PaymentTypeRouter

        real = PaymentTypeRouter.classify_payment
        for payments, changed in ((self.dues, True), (self.orders, False)):

            def classify(router, payment, *args, payments=payments, changed=changed):
                if payment.id == payments[1].id:
                    try:
                        frappe.db.sql("SELECT 4935")
                    except frappe.QueryDeadlockError as error:
                        if changed:
                            raise RuntimeError("cannot classify") from error
                return real(router, payment, *args)

            with self.subTest(changed=changed), patch.object(PaymentTypeRouter, "classify_payment", classify):
                data = self._process_4935(payments, {**DEADLOCK_4935, "match": "SELECT 4935"})
                self._assert_stopped_4935(data, payments)

    def test_a_payment_entry_without_a_bank_transaction_is_a_booking_unless_it_is_a_draft(self):
        name = self.processor._create_payment_entry_for_dues(
            self.member.name, self.dues[0], allow_invoice_creation=False
        )
        draft = frappe.copy_doc(frappe.get_doc("Payment Entry", name))
        draft.docstatus = 0  # copy_doc keeps it in tests
        draft.reference_no = self.dues[1].id
        draft.insert()
        for entry in (name, draft.name):
            self.factory.track_document("Payment Entry", entry, priority=6)
        data = self._process_4935(self.dues)
        self._assert_counts_4935(data, processed=1, already_processed=1, errors=1)
        self.assertEqual([self._detail_4935(data, p)["booked"] for p in self.dues], [True, False, True])

    def test_without_a_mollie_account_staff_get_that_message(self):
        """Whether a payment is booked cannot be read then, so there is no list that could be wrong."""
        pin_mollie_clearing_account(self, "")
        self.assertRaisesRegex(
            frappe.ValidationError, "could not be resolved", self._process_4935, self.dues
        )

    def _create_open_invoice_4935(self):
        """With an invoice the dues code makes a Payment Entry, and turns its errors into ``frappe.throw``."""
        invoice = _dues._make_eur_invoice(
            self.company,
            self.member.customer,
            self.income_account,
            25.0,
            selling_price_list=self._ensure_selling_price_list("EUR"),
            coverage_start="2025-01-01",
            coverage_end="2025-01-31",
        )
        frappe.db.set_value("Sales Invoice", invoice.name, {"member": self.member.name})
        self._create_committed_4935()

    def test_the_message_of_a_failed_payment_does_not_hide_the_results(self):
        self._create_open_invoice_4935()
        payments = [self.orders[0], self.dues[0], self.orders[1]]
        for name, fault, rest in (
            ("ordinary", ORDINARY_4935, {"processed": 2}),
            ("deadlock", DEADLOCK_4935, {"processed": 1, "not_tried": 1}),
        ):
            with self.subTest(name):
                run = [self._payment_4935(p.description, p.customer_id) for p in payments]
                frappe.clear_messages()
                frappe.msgprint("from before the run")
                data = self._process_4935(run, self._at_second_4935(run, fault, table="Payment Entry"))
                self._assert_counts_4935(data, errors=1, **rest)
                failed = self._detail_4935(data, run[1])
                self.assertIn("creating payment entry", failed["error"])
                self.assertEqual(self._server_messages_4935(data), ["from before the run"])
                self.assertEqual(failed["messages"], [], "the text is there once")

    def test_a_message_of_a_payment_is_in_its_row(self):
        """Also of a payment that succeeded: it is not lost, and does not hide the results."""

        def tell():
            frappe.msgprint("Check <b>this</b> & that")
            frappe.msgprint(["one", "two"], as_list=True)
            frappe.msgprint([["a", "b"], ["c", "d"]], as_table=True)

        def tell_and_fail():
            frappe.msgprint("the cause")
            frappe.throw("<b>refused</b>")

        frappe.clear_messages()
        data = self._process_4935(self.dues, before={self.dues[0].id: tell, self.dues[1].id: tell_and_fail})
        self._assert_counts_4935(data, processed=2, errors=1)
        self.assertEqual(self._server_messages_4935(data), [])
        self.assertEqual(
            [self._detail_4935(data, p)["messages"] for p in self.dues],
            [["Check this & that", "one two", "a b c d"], ["the cause"], []],
        )

    def test_a_message_from_before_the_run_stays(self):
        frappe.clear_messages()
        frappe.msgprint("from before the run")
        data = self._process_4935(self.dues, before={self.dues[0].id: frappe.clear_messages})
        self._assert_counts_4935(data, processed=3)
        self.assertEqual(self._server_messages_4935(data), ["from before the run"])

    def test_a_job_timeout_stops_and_keeps_what_was_booked(self):
        for payments in (self.dues, self.orders):
            with self.subTest(payments[0].description):
                data = self._process_4935(payments, self._at_second_4935(payments, TIMEOUT_4935))
                self._assert_stopped_4935(data, payments)

    def test_a_job_timeout_outside_the_bank_transaction_stops_too(self):
        """These reads are under the broad handlers of the two processors and of the router."""
        for payments, frame in (
            (self.dues, "_get_member_with_customer"),
            (self.orders, "get_mollie_bank_account_config"),
            (self.orders, "extract_invoice_number"),
            (self.dues, "classify_payment"),
        ):
            with self.subTest(frame):
                mine = [self._payment_4935(p.description, p.customer_id) for p in payments]
                self._assert_stopped_4935(self._process_with_signal_4935(mine, frame), mine)

    def _process_with_signal_4935(self, payments, frame):
        """The signal can arrive anywhere, also where no statement is sent."""
        from verenigingen.verenigingen_payments.mollie.services import (
            dues_payment_processor,
            order_payment_processor,
        )
        from verenigingen.verenigingen_payments.mollie.services.payment_type_router import PaymentTypeRouter
        from verenigingen.verenigingen_payments.services.bank_transaction_creator import (
            BankTransactionCreator,
        )

        owner = {
            "_get_member_with_customer": dues_payment_processor.DuesPaymentProcessor,
            "get_mollie_bank_account_config": BankTransactionCreator,
            "extract_invoice_number": order_payment_processor.OrderPaymentProcessor,
            "classify_payment": PaymentTypeRouter,
        }[frame]
        real, arm = getattr(owner, frame), {}

        def signal(*args, **kwargs):
            if arm.pop("on", None):
                raise TIMEOUT_4935["error_class"](TIMEOUT_4935["message"])
            return real(*args, **kwargs)

        # Mock justified: raises the signal once, and is the real method otherwise
        with patch.object(owner, frame, signal):
            return self._process_4935(payments, before={payments[1].id: lambda: arm.update(on=True)})

    def test_a_lost_connection_stops_and_the_answer_comes_from_a_new_one(self):
        for payments in (self.dues, self.orders):
            with self.subTest(payments[0].description):
                selected = _writes_4935("INSERT INTO", "Bank Transaction", payments[1].id)
                killed = []

                def kill(text, args, selected=selected, killed=killed):
                    if not killed and selected(text, args):
                        killed.append(frappe.db._conn.thread_id())
                        other = frappe.db.get_connection()
                        other.cursor().execute(f"KILL {killed[0]}")
                        other.close()
                    return False

                try:
                    with driver_fault(predicate=kill):
                        data = self._process_4935(payments)
                finally:
                    if killed and frappe.db._conn and frappe.db._conn.thread_id() == killed[0]:
                        frappe.db.close()  # or every later test fails on the dead connection
                self.assertTrue(killed, "the connection was not killed")
                self.assertNotEqual(frappe.db._conn.thread_id(), killed[0], "control: a new connection")
                self._assert_stopped_4935(data, payments)

    def test_an_ordinary_error_undoes_that_payment_and_goes_on(self):
        """The Bank Transaction is inserted and its submit fails: no draft may stay behind."""
        data = self._process_4935(self.dues, self._at_second_4935(self.dues, ORDINARY_4935, "UPDATE"))
        self._assert_counts_4935(data, processed=2, errors=1)
        self.assertFalse(data.get("stopped"))
        self.assertEqual([self._bank_rows_4935(p) for p in self.dues], [[1], [], [1]])

    def test_an_error_that_leaves_the_router_goes_on(self):
        def refuse():
            raise RuntimeError("Mollie does not answer")

        data = self._process_4935(self.dues, before={self.dues[1].id: refuse})
        self._assert_counts_4935(data, processed=2, errors=1)
        self.assertIn("Mollie does not answer", self._detail_4935(data, self.dues[1])["error"])

    def test_a_lock_wait_undoes_that_payment_and_goes_on(self):
        data = self._process_4935(self.dues, self._at_second_4935(self.dues, LOCK_WAIT_4935))
        self._assert_counts_4935(data, processed=2, errors=1)
        self.assertEqual([self._bank_rows_4935(p) for p in self.dues], [[1], [], [1]])

    def test_a_draft_is_not_reported_as_booked(self):
        """The order processor answers success when the submit failed, and only a draft is stored."""
        data = self._process_4935(
            self.orders, self._at_second_4935(self.orders, ORDINARY_4935, "UPDATE")
        )
        self._assert_counts_4935(data, processed=2, errors=1)
        self.assertFalse(self._detail_4935(data, self.orders[1])["booked"])
        self.assertTrue(self._detail_4935(data, self.orders[1])["error"])

    def test_a_link_cannot_book_payments(self):
        """Frappe checks the CSRF token of a POST only, and a GET that commits is no longer harmless."""
        allowed = frappe.allowed_http_methods_for_whitelisted_func[page.process_bulk_payments]
        self.assertEqual(allowed, ["POST"])

    def test_each_payment_is_stored_before_the_next_one_starts(self):
        """So a web request that is killed halfway loses at most the open payment."""
        stored = []

        def look():
            other = frappe.db.get_connection()
            cursor = other.cursor()
            query = "SELECT COUNT(*) FROM `tabBank Transaction` WHERE docstatus = 1 AND reference_number = %s"
            cursor.execute(query, (self.dues[0].id,))
            stored.append(cursor.fetchone()[0])
            other.close()

        self._process_4935(self.dues, before={self.dues[1].id: look})
        self.assertEqual(stored, [1])

    def test_a_payment_that_was_asked_twice_is_one_payment(self):
        data = self._process_4935([self.dues[0], self.dues[0], self.dues[1]])
        self._assert_counts_4935(data, processed=2)
        self.assertEqual(data["total"], 2)

    def test_open_work_of_the_request_survives_a_failed_first_payment(self):
        todo = frappe.get_doc({"doctype": "ToDo", "description": frappe.generate_hash()}).insert()
        selected = _writes_4935("INSERT INTO", "Bank Transaction", self.dues[0].id)
        fault = {**ORDINARY_4935, "predicate": selected}
        self._assert_counts_4935(self._process_4935(self.dues, fault), processed=2, errors=1)
        self.assertTrue(frappe.db.exists("ToDo", todo.name))

    def _book_elsewhere_4935(self, payment):
        """Another process, with its own connection, books this payment and commits."""
        site, sites_path, failed = frappe.local.site, frappe.local.sites_path, []
        client = _dues._FakeMollieClient(payment=payment)

        def _create_booking():
            try:
                frappe.init(site=site, sites_path=sites_path)
                frappe.connect()
                frappe.set_user("Administrator")
                processor = _dues.DuesPaymentProcessor()
                processor.mollie_client = client
                result = processor.process_dues_payment(payment.id, payment)
                if result["status"] != "success":
                    failed.append(result)
                frappe.db.commit()
            except Exception as error:  # reported on the main thread below
                failed.append(repr(error))
            finally:
                frappe.destroy()

        other = threading.Thread(target=_create_booking)
        other.start()
        other.join(60)
        self.assertEqual(failed, [], "control: the other process booked the payment")

    def test_a_payment_another_process_books_at_the_same_moment_is_booked_once(self):
        payment = self.dues[1]

        def meanwhile():
            # This connection has already read, so it does not see what the other one stores
            self.assertEqual(self._bank_rows_4935(payment), [], "control")
            self._book_elsewhere_4935(payment)

        data = self._process_4935(self.dues, before={payment.id: meanwhile})
        self.assertEqual(self._bank_rows_4935(payment), [1], "booked once")
        self.assertTrue(self._detail_4935(data, payment)["booked"])
        self.assertEqual(self._bank_rows_4935(self.dues[0]), [1])
        self.assertEqual(data["processed"], 2 if not data.get("stopped") else 1, data)
        for row in frappe.get_all("Bank Transaction", {"reference_number": payment.id}, pluck="name"):
            self.track_test_record("Bank Transaction", row)


class TestBulkDonation4935(_Bulk4935Mixin, _donation.TestMollieDonationFinancialChain):
    """The donation path answers every error with a result, and commits halfway."""

    # Only the fixture is shared: the tests of the parent run in their own module
    for _name in [n for n in dir(_donation.TestMollieDonationFinancialChain) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def setUp(self):
        super().setUp()
        self.others = [
            _dues.FakeMolliePayment(
                id=f"tr_{frappe.generate_hash(length=12)}", description=f"Bestelling 2025-{n}"
            )
            for n in (11111, 22222)
        ]
        # A donor id makes the router choose the donation path
        self.fake_payment.customer_id = f"cst_{frappe.generate_hash(length=10)}"
        frappe.db.set_value("Donor", self.donor, "mollie_customer_id", self.fake_payment.customer_id)
        self._create_committed_4935()

    def _process_donation_4935(self, *faults):
        self.run_4935 = [self.others[0], self.fake_payment, self.others[1]]
        return self._process_4935(self.run_4935, *faults)

    def _journal_4935(self):
        return frappe.get_all("Journal Entry", {"cheque_no": self.payment_id}, pluck="docstatus")

    def test_control_a_donation_is_booked(self):
        data = self._process_donation_4935()
        self._assert_counts_4935(data, processed=3)
        self.assertEqual((self._bank_rows_4935(self.fake_payment), self._journal_4935()), ([1], [1]))

    def test_a_deadlock_the_donation_path_kept_to_itself_stops_the_run(self):
        data = self._process_donation_4935(
            {**DEADLOCK_4935, "match": "INSERT INTO `tabJournal Entry`"}
        )
        self._assert_counts_4935(data, processed=1, errors=1, not_tried=1)
        self.assertTrue(data.get("stopped"))
        self.assertEqual((self._bank_rows_4935(self.fake_payment), self._journal_4935()), ([], []))
        self.assertEqual(self._bank_rows_4935(self.others[0]), [1])

    def test_a_deadlock_after_the_booking_was_stored_says_it_is_booked(self):
        """The donation path commits the booking first, and then updates the donation."""
        data = self._process_donation_4935(
            {**DEADLOCK_4935, "frames": {"_update_donation_status"}, "write_only": True}
        )
        self._assert_counts_4935(data, processed=1, errors=1, not_tried=1)
        self.assertTrue(data.get("stopped"))
        self.assertTrue(self._detail_4935(data, self.fake_payment)["booked"])
        self.assertEqual(self._journal_4935(), [1])

    def _assert_complete_without_audit_row_4935(self, fault):
        """#4699: the booking is stored just before that row, and nothing comes back for the rest."""
        data = self._process_donation_4935({**fault, "match": "financial_entries_created"})
        self._assert_counts_4935(data, processed=3)
        self.assertFalse(data.get("stopped"))
        self.assertEqual(self._journal_4935(), [1])
        rows = frappe.get_all("Donation Payment", {"mollie_payment_id": self.payment_id})
        self.assertEqual(len(rows), 1, "the payment row of the donation")

    def test_a_deadlock_on_the_audit_row_after_the_booking_does_not_stop_the_donation(self):
        self._assert_complete_without_audit_row_4935(DEADLOCK_4935)

    def test_a_lock_wait_on_the_audit_row_after_the_booking_does_not_stop_the_donation(self):
        self._assert_complete_without_audit_row_4935(LOCK_WAIT_4935)

    def test_an_ordinary_error_leaves_no_half_donation(self):
        data = self._process_donation_4935({**ORDINARY_4935, "match": "INSERT INTO `tabJournal Entry`"})
        self._assert_counts_4935(data, processed=2, errors=1)
        self.assertFalse(data.get("stopped"))
        self.assertEqual((self._bank_rows_4935(self.fake_payment), self._journal_4935()), ([], []))

    def test_a_mollie_that_is_unavailable_for_one_payment_is_not_the_answer_for_all(self):
        """The donation path sets HTTP 503 for Mollie's webhook; staff would then get no answer at all."""

        def down():
            raise RuntimeError("Mollie is down")

        self.fake_payment.refunds = SimpleNamespace(list=down)
        data = self._process_donation_4935()
        self._assert_counts_4935(data, processed=2, errors=1)
        self.assertIsNone(frappe.local.response.get("http_status_code"))
        self.assertNotIn("Retry-After", frappe.local.response_headers)
        self.assertTrue(self._detail_4935(data, self.fake_payment)["error"])


class TestBulkDiscovery4935(_dues.DuesCreationTestBase):
    """Finding payments: the checks per customer and per payment also stop."""

    def setUp(self):
        super().setUp()
        self.expectErrorLog("")
        self.checker = _bulk._build_checker(_bulk._FakeSDKClient())

    def _assert_leaves_4935(self, call, where):
        errors = {"deadlock": frappe.QueryDeadlockError, "job timeout": TIMEOUT_4935["error_class"]}
        for name, error in errors.items():
            with self.subTest(name):
                fault = {k: v for k, v in FAULTS_4846[name].items() if k != "rollback_sql"}
                with driver_fault(**fault, frames={where}) as fired, self.assertRaises(error):
                    call()
                self.assertTrue(fired, "the fault never fired")

    def test_a_customer_whose_payments_are_checked(self):
        sdk = _bulk._FakeSDKClient({"cst_4935": [_bulk._sdk_payment("tr_4935")]})
        self.checker = _bulk._build_checker(sdk)
        self._assert_leaves_4935(
            lambda: self.checker.check_payments_for_customer("cst_4935", "Member 4935"),
            "check_mollie_payment_processed",
        )

    def _check_balance_4935(self):
        """The default mode of the page, with one payment in the balance."""

        class Reads:
            def identify_payment_type(self, payment):
                return frappe.db.get_value("Company", {}, "name") and "other"

            def find_member_for_payment(self, payment):
                return None

        now = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        line = SimpleNamespace(
            id="baltr_4935", created_at=now, type="payment", amount={"value": "1.00"},
            context={"paymentId": "tr_4935_balance"},
        )
        balances = SimpleNamespace(
            get_primary_balance=lambda: SimpleNamespace(id="bal_4935"),
            list_balance_transactions=lambda **kwargs: [line],
        )
        self.checker.dues_processor = Reads()
        payment = _dues.FakeMolliePayment(id="tr_4935_balance")
        self.checker.mollie_client = _dues._FakeMollieClient(payment=payment)
        # Mock justified: the client of Mollie's balance API needs a key and the network
        target = "verenigingen.verenigingen_payments.clients.balances_client.BalancesClient"
        with patch(target, return_value=balances):
            return self.checker.check_all_customers_for_new_payments(retrieval_mode="balance_transactions")

    def test_the_balance_check(self):
        control = self._check_balance_4935()
        self.assertEqual((control["total_payments_found"], control["errors"]), (1, 0), control)
        for where in ("identify_payment_type", "_batch_check_already_processed"):
            with self.subTest(where):
                self._assert_leaves_4935(self._check_balance_4935, where)
