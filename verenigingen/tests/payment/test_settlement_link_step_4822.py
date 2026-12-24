"""
#4822: after booking a Mollie settlement, the step that adds a note to its Payment Entries dropped
every failure. A deadlock there rolls back the new Bank Transaction, and the caller still got
"success" with its name; notes that could not be added were never added later.

The real API, clients and booking run against a stubbed transport (``HTTPAdapter.send``), so nothing
leaves the process.
"""

import threading
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import patch

import frappe
from frappe.utils import today
from rq.timeouts import JobTimeoutException

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.mollie_account_fixtures import provisioned_mollie_settings
from verenigingen.tests.payment.test_mollie_reconciliation_engine import setup_mollie_backend_api
from verenigingen.tests.payment.test_mollie_settlements_fetch_failure_4776 import (
    _MollieFetchFailureMixin4776,
    _status_4776,
)
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.tests.support.verenigingen_settings import own_settings_company
from verenigingen.verenigingen_payments.api import settlement_processing as api
from verenigingen.verenigingen_payments.core.compliance.audit_trail import get_audit_trail
from verenigingen.verenigingen_payments.core.resilience.rate_limiter import AdaptiveRateLimiter
from verenigingen.verenigingen_payments.services import settlement_cache
from verenigingen.verenigingen_payments.services.bank_transaction_creator import BankTransactionCreator
from verenigingen.verenigingen_payments.services.settlement_bank_transaction_processor import (
    SettlementBankTransactionProcessor,
)

_UPDATE_4822 = "UPDATE `tabPayment Entry`"
_WAIT_4822 = 60


def _is_note_lock_4822(text, args):
    return "`tabPayment Entry`" in text and "for update" in text.lower()


class TestSettlementLinkStep4822(_MollieFetchFailureMixin4776, EnhancedTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Settlements are in euros and are booked in the company of the settings.
        own_settings_company(cls, get_eur_test_company())

    def setUp(self):
        super().setUp()
        # The code under test commits, so the settings are restored with a commit as well.
        self.accounts = self.enterContext(provisioned_mollie_settings())
        setup_mollie_backend_api(self)
        # The lookup keeps one cache per run; each test gets its own.
        settlement_cache.clear_settlement_cache()
        self.addCleanup(settlement_cache.clear_settlement_cache)
        # Mock justified: answers from memory come faster than the ten calls per second the client allows.
        self.enterContext(patch.object(AdaptiveRateLimiter, "acquire", return_value=True))
        # A full audit buffer is written to the database; these tests leave no rows there.
        for state, value in (("buffer", []), ("last_hash", None)):
            self.enterContext(patch.object(get_audit_trail(), state, value))
        self.customer = (
            frappe.get_doc(
                {"doctype": "Customer", "customer_name": f"Settle4822 {frappe.generate_hash(length=8)}"}
            )
            .insert()
            .name
        )
        self.settlements = []
        self.payments = {}
        self.payment_answers = {}
        self.requested = self._stub_4776(
            settlements=lambda request: (200, self._page_4822("settlements", self.settlements)),
            payments=self._answer_payments_4822,
            refunds=[],
            chargebacks=[],
            captures=[],
        )

    # ------------------------------------------------------------------ fixtures

    @staticmethod
    def _page_4822(resource, items):
        return {"_embedded": {resource: items}, "count": len(items), "_links": {"next": None}}

    def _answer_payments_4822(self, request):
        """The settlement's payments, unless ``payment_answers`` has something else for the next call."""
        settlement_id = request.url.split("/settlements/")[1].split("/")[0]
        answer = self.payment_answers.pop(settlement_id, None)
        if answer:
            return answer(request)
        return 200, self._page_4822("payments", self.payments[settlement_id])

    def _create_settlement_4822(self, payment_count=1, submit=True):
        """A paid out settlement in Mollie; returns its id and its Payment Entries.

        Committed, because the injected deadlocks roll back and other connections read these rows. The
        harness deletes them after the test.
        """
        token = frappe.generate_hash(length=10)
        settlement_id = f"stl_4822{token}"
        entries = []
        self.payments[settlement_id] = []
        for number in range(payment_count):
            payment_id = f"tr_4822{token}{number}"
            self.payments[settlement_id].append(
                {"id": payment_id, "settlementAmount": {"value": "25.00", "currency": "EUR"}}
            )
            entries.append(self._payment_entry_4822(payment_id, submit))
        self.settlements.append(
            {
                "id": settlement_id,
                "reference": f"4822{token}.2612.01",
                "status": "paidout",
                "amount": {"value": f"{25 * payment_count}.00", "currency": "EUR"},
                "settledAt": datetime.now().strftime("%Y-%m-%dT00:00:00+00:00"),
            }
        )
        frappe.db.commit()
        settlement_cache.clear_settlement_cache()
        return settlement_id, entries

    def _payment_entry_4822(self, payment_id, submit):
        company = self.accounts["company"]
        entry = frappe.get_doc(
            {
                "doctype": "Payment Entry",
                "payment_type": "Receive",
                "company": company,
                "posting_date": today(),
                "party_type": "Customer",
                "party": self.customer,
                "paid_from": frappe.db.get_value(
                    "Account", {"company": company, "account_type": "Receivable", "is_group": 0}, "name"
                ),
                "paid_to": self.accounts["bank_account"],
                "paid_amount": 25.0,
                "received_amount": 25.0,
                "reference_no": payment_id,
                "reference_date": today(),
            }
        ).insert()
        if submit:
            entry.submit()
        return entry.name

    @contextmanager
    def _after_booking_4822(self, action):
        """Run ``action`` right after the real Bank Transaction is made; its result replaces the name if given."""
        real = BankTransactionCreator.create_from_settlement

        def create(creator, **kwargs):
            return action(real(creator, **kwargs))

        with patch.object(BankTransactionCreator, "create_from_settlement", create):
            yield

    def _refused_update_4822(self, entry):
        """The database refuses the note of this Payment Entry, once."""
        return driver_fault(
            1406,
            predicate=lambda text, args: _UPDATE_4822 in text and entry in str(args),
            message="stubbed: refused",
        )

    def _logged_4822(self, title, settlement_id):
        return frappe.get_all(
            "Error Log", {"method": title, "error": ["like", f"%{settlement_id}%"]}, pluck="error"
        )

    @contextmanager
    def _create_audit_rows_at_once_4822(self):
        """The Mollie client stores each audit entry at once; gives a function that returns the new rows."""

        def new_rows():
            return set(frappe.get_all("Mollie Audit Log", pluck="name")) - before

        before = set(frappe.get_all("Mollie Audit Log", pluck="name"))
        try:
            with patch.object(get_audit_trail(), "buffer_size", 1):
                yield new_rows
        finally:
            frappe.db.rollback()
            # The document itself refuses to be deleted.
            for name in new_rows():
                frappe.db.delete("Mollie Audit Log", {"name": name})
            frappe.db.commit()

    # ---------------------------------------------------------------- assertions

    def _process_4822(self, settlement_id):
        """Call the API; a Bank Transaction it names must be in the database."""
        result = api.process_settlement_deposit(settlement_id=settlement_id)
        if result.get("bank_transaction"):
            self.assertTrue(
                frappe.db.exists("Bank Transaction", result["bank_transaction"]),
                f"the result names a Bank Transaction that does not exist: {result}",
            )
        return result

    def _booked_4822(self, settlement_id):
        return frappe.get_all("Bank Transaction", {"reference_number": settlement_id}, pluck="name")

    @staticmethod
    def _note_4822(settlement_id, bank_transaction):
        return f"[Mollie Settlement: {settlement_id}, Bank Transaction: {bank_transaction}]"

    def _assert_booked_with_notes_4822(self, settlement_id, entries, with_note):
        (bank_transaction,) = self._booked_4822(settlement_id)
        for entry in entries:
            remarks = frappe.db.get_value("Payment Entry", entry, "remarks") or ""
            note = self._note_4822(settlement_id, bank_transaction)
            self.assertEqual(remarks.count(note), int(entry in with_note), f"{entry}: {remarks}")
        return bank_transaction

    # ------------------------------------------------- lock errors and time limit

    def test_a_lock_error_or_job_timeout_reaches_the_caller_and_a_new_call_books(self):
        faults = {
            "deadlock at the update": (frappe.QueryDeadlockError, {"code": 1213, "match": _UPDATE_4822}),
            "lock wait at the update": (frappe.QueryTimeoutError, {"code": 1205, "match": _UPDATE_4822}),
            "changed row at the update": (frappe.QueryDeadlockError, {"code": 1020, "match": _UPDATE_4822}),
            "deadlock at the lock": (
                frappe.QueryDeadlockError,
                {"code": 1213, "predicate": _is_note_lock_4822},
            ),
            "job timeout at the update": (
                JobTimeoutException,
                {"code": 0, "match": _UPDATE_4822, "error_class": JobTimeoutException},
            ),
        }
        for name, (error, fault) in faults.items():
            with self.subTest(fault=name):
                settlement_id, entries = self._create_settlement_4822()
                with driver_fault(rollback_sql="ROLLBACK", **fault) as fired:
                    with self.assertRaises(error):
                        self._process_4822(settlement_id)
                self.assertTrue(fired, "premise: the fault was raised")
                frappe.db.rollback()  # what the request or the job does with the error
                self.assertEqual(self._booked_4822(settlement_id), [])

                result = self._process_4822(settlement_id)
                self.assertEqual((result["status"], result["linked_payment_entries"]), ("success", 1), result)
                self._assert_booked_with_notes_4822(settlement_id, entries, with_note=entries)

    def test_a_lock_error_or_job_timeout_while_the_payments_are_fetched_reaches_the_caller(self):
        for error in (frappe.QueryDeadlockError("stubbed"), JobTimeoutException("stubbed")):
            with self.subTest(error=type(error).__name__):
                settlement_id, _entries = self._create_settlement_4822()

                def answer(request, error=error):
                    raise error

                self.payment_answers[settlement_id] = answer
                with self.assertRaises(type(error)):
                    self._process_4822(settlement_id)
                frappe.db.rollback()
                self.assertEqual(self._booked_4822(settlement_id), [])

    def test_a_booking_that_was_rolled_back_unnoticed_is_not_reported_as_booked(self):
        """Code that runs on every document can drop a deadlock, and the server has then undone the booking."""
        settlement_id, entries = self._create_settlement_4822()

        def dropped_deadlock(bank_transaction):
            frappe.db.rollback()
            return bank_transaction

        self.expectErrorLog("rolled back")
        with self._after_booking_4822(dropped_deadlock):
            result = self._process_4822(settlement_id)
        self.assertEqual(result["status"], "error", result)
        self.assertIn("rolled back", result["error"])
        self.assertEqual(self._booked_4822(settlement_id), [])
        self.assertEqual(self._process_4822(settlement_id)["status"], "success")
        self._assert_booked_with_notes_4822(settlement_id, entries, with_note=entries)

    def test_an_error_after_the_booking_leaves_nothing_booked(self):
        def fail(bank_transaction):
            raise RuntimeError("stubbed: failed after the booking")

        for name, action in {"error": fail, "no name returned": lambda bank_transaction: None}.items():
            with self.subTest(failure=name):
                settlement_id, _entries = self._create_settlement_4822()
                self.expectErrorLog("Settlement Bank Transaction Processing Error")
                with self._after_booking_4822(action):
                    result = self._process_4822(settlement_id)
                self.assertEqual(result["status"], "error", result)
                # A request that returns normally commits, as does the next settlement of a batch.
                self._process_4822(self._create_settlement_4822()[0])
                self.assertEqual(self._booked_4822(settlement_id), [])

    def test_a_failed_booking_keeps_the_audit_rows_of_the_mollie_client(self):
        settlement_id, _entries = self._create_settlement_4822()
        stored = set()

        def fail(bank_transaction):
            stored.update(new_rows())
            raise RuntimeError("stubbed: failed after the booking")

        self.expectErrorLog("Settlement Bank Transaction Processing Error")
        with self._create_audit_rows_at_once_4822() as new_rows, self._after_booking_4822(fail):
            self.assertEqual(self._process_4822(settlement_id)["status"], "error")
            self.assertTrue(stored, "premise: the client stored audit rows before the booking")
            self.assertEqual(stored - new_rows(), set())
        self.assertEqual(self._booked_4822(settlement_id), [])

    def test_mollie_is_not_called_between_the_booking_and_the_commit(self):
        """An open booking blocks everybody who books a Bank Transaction, for as long as Mollie takes."""
        settlement_id, _entries = self._create_settlement_4822()
        before = []

        def booked(bank_transaction):
            before.extend(self.requested)
            return bank_transaction

        with self._after_booking_4822(booked):
            self.assertEqual(self._process_4822(settlement_id)["linked_payment_entries"], 1)
        self.assertIn(f"/v2/settlements/{settlement_id}/payments", before, "premise: fetched before it")
        self.assertEqual(self.requested, before)

    def test_a_batch_keeps_what_it_did_before_the_lock_error_and_a_new_batch_does_the_rest(self):
        noted_late, late_entries = self._create_settlement_4822()
        self.expectErrorLog("Settlement Notes Missing", "Settlement Batch Stopped")
        with self._refused_update_4822(late_entries[0]):
            self._process_4822(noted_late)
        self._assert_booked_with_notes_4822(noted_late, late_entries, with_note=[])
        new, new_entries = self._create_settlement_4822()
        locked, locked_entries = self._create_settlement_4822()
        after, after_entries = self._create_settlement_4822()

        with driver_fault(
            1213,
            predicate=lambda text, args: _UPDATE_4822 in text and locked_entries[0] in str(args),
            rollback_sql="ROLLBACK",
        ) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                api.batch_process_recent_settlements(days=7)
        self.assertTrue(fired, "premise: the fault was raised")
        frappe.db.rollback()
        self._assert_booked_with_notes_4822(noted_late, late_entries, with_note=late_entries)
        self._assert_booked_with_notes_4822(new, new_entries, with_note=new_entries)
        self.assertEqual(self._booked_4822(locked), [])
        self.assertEqual(self._booked_4822(after), [])
        # The rollback of the request does not take the report with it.
        (report,) = self._logged_4822("Settlement Batch Stopped", locked)
        self.assertIn("QueryDeadlockError", report)
        done, not_done = report.split("Done: ")[1].split("Not done: ")
        for settlement_id, status in ((noted_late, "already_processed"), (new, "success")):
            self.assertIn(f"{settlement_id} ({status})", done)
            self.assertNotIn(settlement_id, not_done)
        for settlement_id in (locked, after):
            self.assertIn(settlement_id, not_done)
            self.assertNotIn(settlement_id, done)

        result = api.batch_process_recent_settlements(days=7)
        self.assertEqual(
            (result["processed"], result["already_processed"], result["errors"], result["unlinked_payments"]),
            (2, 2, 0, 0),
            result,
        )
        self._assert_booked_with_notes_4822(locked, locked_entries, with_note=locked_entries)
        self._assert_booked_with_notes_4822(after, after_entries, with_note=after_entries)

    def test_a_batch_stopped_by_a_job_timeout_does_not_book_half_a_settlement(self):
        """A job timeout does not roll back by itself, so the report must not store the open booking."""
        failed, _entries = self._create_settlement_4822()
        stopped, (entry,) = self._create_settlement_4822()
        self.payment_answers[failed] = _status_4776(500)
        self.expectErrorLog("Settlement Bank Transaction Processing Error", "Settlement Batch Stopped")
        with driver_fault(
            0,
            predicate=lambda text, args: _UPDATE_4822 in text and entry in str(args),
            error_class=JobTimeoutException,
        ) as fired:
            with self.assertRaises(JobTimeoutException):
                api.batch_process_recent_settlements(days=7)
        self.assertTrue(fired, "premise: the fault was raised")
        frappe.db.rollback()
        self.assertEqual(self._booked_4822(stopped), [])
        (report,) = self._logged_4822("Settlement Batch Stopped", stopped)
        self.assertIn(f"Done: none\nNot done: {failed} (error), {stopped}\n", report)

    def test_a_batch_that_stops_after_the_last_settlement_is_reported(self):
        """A job timeout can strike between the last settlement and the end of the loop."""
        settlement_id = f"stl_4822{frappe.generate_hash(length=10)}"
        self.expectErrorLog("Settlement Batch Stopped")
        SettlementBankTransactionProcessor()._log_stopped_batch(
            [settlement_id], [{"status": "success"}], JobTimeoutException("stubbed")
        )
        (report,) = self._logged_4822("Settlement Batch Stopped", settlement_id)
        self.assertIn(f"Done: {settlement_id} (success)\nNot done: none\n", report)

    def test_a_report_that_fails_does_not_replace_the_error_that_stopped_the_batch(self):
        settlement_id, _entries = self._create_settlement_4822()

        def answer(request):
            raise frappe.QueryDeadlockError("stubbed: the original error")

        self.payment_answers[settlement_id] = answer
        real, refused = frappe.log_error, []

        def log_error(*args, **kwargs):
            if kwargs.get("title") != "Settlement Batch Stopped":
                return real(*args, **kwargs)
            refused.append(kwargs)
            raise frappe.QueryTimeoutError("stubbed: the report")

        with patch.object(frappe, "log_error", log_error):
            with self.assertRaisesRegex(frappe.QueryDeadlockError, "the original error"):
                api.batch_process_recent_settlements(days=7)
        self.assertEqual(len(refused), 1, "premise: the report was refused")

    def test_a_real_deadlock_with_a_second_connection(self):
        settlement_id, entries = self._create_settlement_4822()
        site = frappe.local.site
        holds_entry, wants_booking = threading.Event(), threading.Event()
        other = {}

        def colleague():
            """Holds the Payment Entry, then wants the row the API call has just inserted."""
            try:
                frappe.init(site=site)
                frappe.connect()
                # The server ends the transaction that changed the fewest rows: that must be the API call.
                for number in range(400):
                    frappe.db.sql(
                        "INSERT INTO `tabToDo` (name, description) VALUES (%s, '4822')",
                        f"todo4822-{settlement_id}-{number}",
                    )
                frappe.db.sql("SELECT name FROM `tabPayment Entry` WHERE name = %s FOR UPDATE", entries[0])
                holds_entry.set()
                wants_booking.wait(_WAIT_4822)
                other["found"] = frappe.db.sql(
                    "SELECT name FROM `tabBank Transaction` WHERE reference_number = %s FOR UPDATE",
                    settlement_id,
                )
            except Exception as error:  # reported to the asserting thread
                other["error"] = repr(error)
            finally:
                holds_entry.set()
                frappe.db.rollback()
                frappe.destroy()

        thread = threading.Thread(target=colleague)
        thread.start()
        self.assertTrue(holds_entry.wait(_WAIT_4822))

        def booked(bank_transaction):
            wants_booking.set()  # the booking is there, uncommitted, and the notes come next
            return bank_transaction

        try:
            with self._after_booking_4822(booked), self.assertRaises(frappe.QueryDeadlockError):
                self._process_4822(settlement_id)
        finally:
            wants_booking.set()
            thread.join(_WAIT_4822)
        self.assertEqual(other, {"found": ()}, "the server rolled the booking back")
        frappe.db.rollback()
        self.assertEqual(self._booked_4822(settlement_id), [])
        self.assertEqual(self._process_4822(settlement_id)["linked_payment_entries"], 1)
        self._assert_booked_with_notes_4822(settlement_id, entries, with_note=entries)

    # --------------------------------------------------- missing notes and re-runs

    def test_a_failed_payments_list_is_an_error_and_changes_nothing(self):
        settlement_id, entries = self._create_settlement_4822()
        self.expectErrorLog("Settlement Notes Missing", "Settlement Bank Transaction Processing Error")
        self.payment_answers[settlement_id] = _status_4776(500)
        result = self._process_4822(settlement_id)
        self.assertEqual(result["status"], "error", result)
        self.assertIn("500", result["error"])
        self.assertEqual(self._booked_4822(settlement_id), [])

        # The same for a settlement that is booked and misses a note.
        with self._refused_update_4822(entries[0]):
            bank_transaction = self._process_4822(settlement_id)["bank_transaction"]
        self.payment_answers[settlement_id] = _status_4776(500)
        self.assertEqual(self._process_4822(settlement_id)["status"], "error")
        self._assert_booked_with_notes_4822(settlement_id, entries, with_note=[])

        for added in (1, 0):
            later = self._process_4822(settlement_id)
            self.assertEqual(
                (later["status"], later["linked_payment_entries"], later["unlinked_payments"]),
                ("already_processed", added, 0),
                later,
            )
            frappe.db.rollback()  # the notes do not depend on a commit by the caller
            self.assertEqual(
                self._assert_booked_with_notes_4822(settlement_id, entries, with_note=entries),
                bank_transaction,
            )

    def test_an_error_before_the_booking_keeps_what_the_mollie_client_wrote(self):
        """The client keeps its audit rows in this transaction; a failure of Mollie must not drop them."""
        settlement_id, _entries = self._create_settlement_4822()
        written = []

        def answer(request):
            written.append(frappe.get_doc({"doctype": "ToDo", "description": "4822"}).insert().name)
            return _status_4776(500)(request)

        self.expectErrorLog("Settlement Bank Transaction Processing Error")
        self.payment_answers[settlement_id] = answer
        self.assertEqual(self._process_4822(settlement_id)["status"], "error")
        self.assertTrue(written, "premise: something was written during the call")
        self.assertTrue(frappe.db.exists("ToDo", written[0]))

    def test_a_draft_payment_entry_gets_no_note_and_is_not_a_failure(self):
        settlement_id, drafts = self._create_settlement_4822(submit=False)
        result = self._process_4822(settlement_id)
        self.assertEqual(
            (result["status"], result["linked_payment_entries"], result["unlinked_payments"]), ("success", 0, 0)
        )
        self._assert_booked_with_notes_4822(settlement_id, drafts, with_note=[])

    def test_a_note_that_fails_again_does_not_lock_the_payment_entry_during_the_next_settlement(self):
        booked, (entry,) = self._create_settlement_4822()
        self.expectErrorLog("Settlement Notes Missing")
        with self._refused_update_4822(entry):
            self._process_4822(booked)
        following, _entries = self._create_settlement_4822()
        changed = []

        def answer(request):
            self._create_concurrent_change_4822(entry, {"clearance_date": today()})
            changed.append(entry)
            return 200, self._page_4822("payments", self.payments[following])

        self.payment_answers[following] = answer
        with self._refused_update_4822(entry) as fired:
            result = api.batch_process_recent_settlements(days=7)
        self.assertTrue(fired, "premise: the note failed again")
        self.assertEqual(changed, [entry], "a colleague could not change the entry in the meantime")
        self.assertEqual((result["already_processed"], result["processed"]), (1, 1), result)

    def test_one_payment_entry_that_cannot_be_updated_is_in_the_result(self):
        settlement_id, entries = self._create_settlement_4822(payment_count=3)
        failing = self.payments[settlement_id][1]["id"]
        self.expectErrorLog("Settlement Notes Missing")
        with self._refused_update_4822(entries[1]) as fired:
            result = api.batch_process_recent_settlements(days=7)
        self.assertTrue(fired, "premise: the fault was raised")
        self.assertEqual((result["processed"], result["errors"], result["unlinked_payments"]), (1, 0, 1), result)
        (detail,) = result["results"]
        self.assertEqual((detail["status"], detail["linked_payment_entries"]), ("success", 2), detail)
        self.assertEqual(len(detail["link_errors"]), 1)
        self.assertIn(failing, detail["link_errors"][0])
        self.assertIn("refused", detail["link_errors"][0])
        self._assert_booked_with_notes_4822(settlement_id, entries, with_note=[entries[0], entries[2]])
        (report,) = self._logged_4822("Settlement Notes Missing", settlement_id)
        self.assertIn("1 of 3 payments", report)
        self.assertIn(detail["link_errors"][0], report)
        self.assertNotIn(self.customer, report)

        result = api.batch_process_recent_settlements(days=7)
        self.assertEqual((result["already_processed"], result["unlinked_payments"]), (1, 0), result)
        self.assertEqual(result["results"][0]["linked_payment_entries"], 1)
        self.assertEqual(self._logged_4822("Settlement Notes Missing", settlement_id), [report])
        self._assert_booked_with_notes_4822(settlement_id, entries, with_note=entries)

    # ------------------------------------------------------- a colleague's change

    def test_a_change_made_during_the_calls_to_mollie_is_not_overwritten(self):
        """Another connection changes the Payment Entry after this one has started reading."""
        if frappe.db.sql("SHOW VARIABLES LIKE 'innodb_snapshot_isolation'"):
            # With this on, the server refuses the write (1020). CI's server does not have it on.
            before = frappe.db.sql("SELECT @@SESSION.innodb_snapshot_isolation")[0][0]
            frappe.db.sql("SET SESSION innodb_snapshot_isolation = OFF")
            self.addCleanup(frappe.db.sql, f"SET SESSION innodb_snapshot_isolation = {before}")
        changes = {
            # what the other connection writes, notes this call adds, notes there are in the end
            "cleared": ({"clearance_date": today()}, 1, 1),
            "cancelled": ({"docstatus": 2}, 0, 0),
            "remark": ({"remarks": "written by a colleague"}, 1, 1),
            "note of another run": ({"remarks": None}, 0, 1),
        }
        for name, (change, added, notes) in changes.items():
            with self.subTest(change=name):
                settlement_id, (entry,) = self._create_settlement_4822()
                change = {**change, "modified": "2031-01-01 00:00:00", "modified_by": "Guest"}

                status = "success"
                if name == "note of another run":
                    status = "already_processed"
                    self.expectErrorLog("Settlement Notes Missing")
                    with self._refused_update_4822(entry):
                        bank_transaction = self._process_4822(settlement_id)["bank_transaction"]
                    change["remarks"] = self._note_4822(settlement_id, bank_transaction)

                def answer(request, entry=entry, change=change, settlement_id=settlement_id):
                    frappe.db.get_value("Payment Entry", entry, "remarks")  # this transaction has started
                    self._create_concurrent_change_4822(entry, change)
                    return 200, self._page_4822("payments", self.payments[settlement_id])

                self.payment_answers[settlement_id] = answer
                result = self._process_4822(settlement_id)
                stored = frappe.db.get_value("Payment Entry", entry, list(change), as_dict=True)
                remarks = stored.pop("remarks", None)
                self.assertEqual(
                    {field: str(value) for field, value in stored.items()},
                    {field: str(value) for field, value in change.items() if field != "remarks"},
                )
                self.assertEqual((result["status"], result["linked_payment_entries"]), (status, added), result)
                self.assertEqual(result["link_errors"], [])
                if "remarks" in change:
                    self.assertTrue(remarks.startswith(change["remarks"]), remarks)
                self._assert_booked_with_notes_4822(settlement_id, [entry], with_note=[entry][:notes])

    def _create_concurrent_change_4822(self, entry, change):
        """Another user's change, committed. The entry is one of this test's own, so the harness deletes it."""
        site, out = frappe.local.site, {}

        def session():
            try:
                frappe.init(site=site)
                frappe.connect()
                frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 2")
                frappe.db.set_value("Payment Entry", entry, change, update_modified=False)
                frappe.db.commit()
            except Exception as error:  # reported to the asserting thread
                out["error"] = repr(error)
            finally:
                frappe.destroy()

        thread = threading.Thread(target=session)
        thread.start()
        thread.join(_WAIT_4822)
        self.assertEqual(out, {}, "the other connection could not commit its change")
