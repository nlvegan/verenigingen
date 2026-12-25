"""A bulk payment check, a SEPA mandate and a mandate import stop at a deadlock or a job timeout (#4897).

A deadlock (1213) undoes the whole transaction, so a run that goes on reports work that is gone. RQ raises
a job timeout only once, so a handler that keeps it lets the job run on without a time limit.

The errors are raised in the database driver, and followed up to the endpoint or the job. Mollie is a fake.
"""

from contextlib import ExitStack
from unittest.mock import patch

import frappe
from rq.timeouts import JobTimeoutException

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment import test_bulk_payment_checker as _bulk
from verenigingen.tests.payment import test_procurios_mandate_import as _procurios
from verenigingen.tests.support.procurios_import_stubs import _submit_import_doc_without_worker_2491
from verenigingen.tests.unit import test_audit_row_conflict_4846 as _audit
from verenigingen.tests.unit.test_termination_sweep_4846 import FAULTS_4846
from verenigingen.tests.utils.reminder_mail_state import ensure_outgoing_email_account
from verenigingen.verenigingen_payments.mollie.services.bulk_payment_checker import BulkPaymentChecker
from verenigingen.verenigingen_payments.page.mollie_bulk_payment_discovery import (
    mollie_bulk_payment_discovery as page,
)
from verenigingen.verenigingen_payments.services.sepa_mandate_lifecycle_service import (
    sepa_mandate_lifecycle_service as lifecycle,
)

TIMEOUT_4897 = FAULTS_4846["job timeout"]
DEADLOCK_4897 = FAULTS_4846["deadlock"]
ALARM_4897 = "Audit Logging Failure - CRITICAL"


class TestBulkPaymentCheck4897(_audit.AuditRowConflict4846Base):
    def setUp(self):
        super().setUp()
        self.customer_id = f"cst_{frappe.generate_hash(length=10)}"
        member = self.create_test_member(first_name="Bulk4897")
        frappe.db.set_value("Member", member.name, "mollie_customer_id", self.customer_id)
        self._create_committed_4846()

    def _discover_4897(self, fault, mollie_fails=True, **selector):
        """The real endpoint. Mollie answers with an error for one customer, or with no payments."""
        errors = {self.customer_id: RuntimeError(f"no answer for {self.customer_id}")} if mollie_fails else {}
        fake = _bulk._build_checker(_bulk._FakeSDKClient(raise_for=errors))
        selector = selector or {"match": _audit.API_ROW_4846}
        # Mock justified: the constructor builds a Mollie client, which needs a key and the network
        with (
            patch.object(BulkPaymentChecker, "__init__", lambda checker: checker.__dict__.update(vars(fake))),
            driver_fault(**fault, frames={"_log_bulk_operation_audit"}, **selector) as fired,
        ):
            try:
                return page.run_discovery(retrieval_mode="customer", max_members=100)
            finally:
                self.assertTrue(fired, "the fault never fired")

    def _count_4897(self, text):
        return frappe.db.count("Error Log", {"method": ["like", f"%{text}%"]})

    def test_a_deadlock_after_an_open_write_is_an_error_for_staff(self):
        """A customer that fails writes to the Error Log, so the run cannot tell what the deadlock undid."""
        with self.assertRaises(frappe.QueryDeadlockError):
            self._discover_4897(DEADLOCK_4897)
        # Error Log is a MyISAM table: a rollback does not touch it. A check writes nothing else.
        self.assertEqual(self._errors_4846(self.customer_id), 1)

    def test_a_deadlock_that_only_undid_the_audit_row_keeps_the_results(self):
        alarms = self._count_4897(ALARM_4897)
        result = self._discover_4897(DEADLOCK_4897, mollie_fails=False)
        self.assertTrue(result["success"], result)
        self.assertGreater(result["data"]["members_checked"], 0)
        self.assertEqual(self._count_4897(ALARM_4897), alarms + 1)

    def test_a_lock_wait_on_the_audit_row_keeps_the_results(self):
        alarms = self._count_4897(ALARM_4897)
        result = self._discover_4897({"code": 1205})
        self.assertTrue(result["success"], result)
        self.assertEqual(result["data"]["errors"], 1)
        self.assertEqual(self._count_4897(ALARM_4897), alarms + 1)
        self.assertGreater(self._errors_4846(self.customer_id), 0, "the work before it is kept")

    def test_a_lock_wait_after_the_audit_row_is_an_error(self):
        with self.assertRaises(frappe.QueryTimeoutError):
            self._discover_4897(
                {"code": 1205}, predicate=lambda text, args: "FROM `tabAPI Audit Log`" in text
            )

    def test_a_job_timeout_leaves_the_run(self):
        with self.assertRaises(JobTimeoutException):
            self._discover_4897(TIMEOUT_4897)

    def _process_4897(self, fault):
        """Processing of payments that were found. A ToDo stands in for the booking of a payment."""
        self.description = f"booking {frappe.generate_hash(length=8)}"

        def book(payment_id):
            frappe.get_doc({"doctype": "ToDo", "description": self.description}).insert()
            return {"payment_id": payment_id, "status": "success"}

        checker = _bulk._build_checker(_bulk._FakeSDKClient())
        checker.dues_processor.process_dues_payment = book
        with driver_fault(
            **fault, frames={"_log_bulk_operation_audit"}, match=_audit.API_ROW_4846
        ) as fired:
            try:
                return checker.process_discovered_payments(["tr_4897"])
            finally:
                self.assertTrue(fired, "the fault never fired")

    def _bookings_4897(self):
        return frappe.db.count("ToDo", {"description": self.description})

    def test_processed_payments_that_a_deadlock_undid_are_not_reported(self):
        with self.assertRaises(frappe.QueryDeadlockError):
            self._process_4897(DEADLOCK_4897)
        self.assertEqual(self._bookings_4897(), 0, "control: the deadlock undid the booking")

    def test_a_job_timeout_leaves_the_processing(self):
        with self.assertRaises(JobTimeoutException):
            self._process_4897(TIMEOUT_4897)

    def test_processed_payments_survive_a_lock_wait_on_the_audit_row(self):
        self.assertEqual(self._process_4897({"code": 1205})["processed"], 1)
        self.assertEqual(self._bookings_4897(), 1)


class TestMandateTimeout4897(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.expectErrorLog("")
        ensure_outgoing_email_account(self)
        self.member = self.create_test_member(first_name="Mandate4897")
        self.mandate = self.create_test_sepa_mandate(member_name=self.member.name)

    def _assert_timeout_leaves_4897(self, frame, call):
        with driver_fault(**TIMEOUT_4897, frames={frame}) as fired:
            with self.assertRaises(JobTimeoutException):
                call()
        self.assertTrue(fired, "the fault never fired")

    def test_each_status_change(self):
        for old, new in (("Draft", "Active"), ("Active", "Expired"), ("Active", "Cancelled")):
            with self.subTest(new):
                self.mandate.status = new
                self._assert_timeout_leaves_4897(
                    "_update_member_mandate_status",
                    lambda: lifecycle.handle_status_transition(self.mandate, old),
                )

    def test_a_cancellation(self):
        for frame in ("_update_member_mandate_status", "send_mandate_cancelled_notification"):
            with self.subTest(frame):
                self.mandate.status = "Active"
                self._assert_timeout_leaves_4897(
                    frame, lambda: lifecycle.process_mandate_cancellation(self.mandate, "test")
                )

    def test_a_save_that_expires_the_mandate(self):
        mandate = frappe.get_doc("SEPA Mandate", self.mandate.name)
        self.assertEqual(mandate.status, "Active", "control")
        mandate.expiry_date = frappe.utils.add_days(frappe.utils.today(), -1)
        self._assert_timeout_leaves_4897("_handle_expiration", mandate.save)


class TestMandateImport4897(_audit.AuditRowConflict4846Base):
    """The background job that makes active mandates, with two rows in one batch."""

    def setUp(self):
        super().setUp()
        self.token = frappe.generate_hash(length=6).upper()
        rows = []
        for n in (1, 2):
            debtor = f"P{self.token}{n}"
            _procurios._create_member_with_procurios_id(self, debtor)
            rows.append(_procurios._base_row(Mandaatnummer=f"M{self.token}{n}", **{"Debiteur ID": debtor}))
        self.doc = _procurios._create_import_doc(_procurios._create_csv_attach(rows))
        _submit_import_doc_without_worker_2491(self.doc)
        self._create_committed_4846()

    def _import_4897(self, status, mandates, *faults):
        """Run the job with these driver errors; the status staff read, and the mandates that exist."""
        with ExitStack() as stack:
            fired = [stack.enter_context(driver_fault(**fault)) for fault in faults]
            _procurios.process_import_background(self.doc.name, test_mode=False)
        self.assertTrue(all(fired), "a fault never fired")
        self.doc.reload()
        made = frappe.db.count("SEPA Mandate", {"mandate_id": ["like", f"M{self.token}%"]})
        self.assertEqual((self.doc.import_status, made), (status, mandates), self.doc.error_log)

    def _status_write_4897(self, fault, status):
        return {**fault, "frames": {"_update_status"}, "write_only": True, "match": status}

    def test_a_row_that_reaches_the_time_limit_stops_the_import(self):
        self._import_4897("Failed", 0, {**TIMEOUT_4897, "frames": {"_handle_activation"}})
        self.assertIn("maximum timeout", self.doc.error_log)
        # The row loop would add its own error: a mandate row is not a dict, so row.get() fails
        self.assertNotIn("AttributeError", self.doc.error_log)

    def test_a_time_limit_in_the_progress_display_stops_the_import(self):
        # The rows before it are complete, and are kept
        self._import_4897("Failed", 2, {**TIMEOUT_4897, "frames": {"_update_progress"}})

    def test_mandates_that_a_deadlock_in_the_progress_display_undid_are_not_reported(self):
        self._import_4897("Failed", 0, {**DEADLOCK_4897, "frames": {"_update_progress"}})

    def test_another_error_in_the_progress_display_does_not_stop_the_import(self):
        for code in (1064, 1205):
            progress = {"code": code, "frames": {"_update_progress"}}
            for fault in (progress, self._status_write_4897({"code": code}, "In Progress")):
                with self.subTest(code, frames=fault["frames"]):
                    self._import_4897("Completed", 2, fault)

    def test_the_time_limit_or_a_deadlock_at_the_start_stops_the_import(self):
        for fault in (TIMEOUT_4897, DEADLOCK_4897):
            with self.subTest(fault["message"] if "message" in fault else fault["code"]):
                self._import_4897("Failed", 0, self._status_write_4897(fault, "In Progress"))

    def test_a_failed_import_is_not_left_in_progress(self):
        row = {**TIMEOUT_4897, "frames": {"_handle_activation"}}
        for fault in (TIMEOUT_4897, DEADLOCK_4897):
            with self.subTest(fault["code"]):
                self._import_4897("Failed", 0, row, self._status_write_4897(fault, "Failed"))
