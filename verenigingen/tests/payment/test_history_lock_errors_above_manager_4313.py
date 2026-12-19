"""#4313: layers ABOVE MemberFinancialHistoryManager must not swallow the 1213/1205 it now re-raises (#4101).

Layers covered: FinancialHistoryBatchProcessor's two dispatch loops, its expense entry builder and
``schedule_financial_history_processing``; ``update_payment_history_for_invoice`` (RQ job); and the Mollie
webhook's ``_update_donor_record``.

Fault injection (stated): the error is raised at the MySQLdb cursor, BELOW frappe.db.sql and below every
swallowing layer on the real path, at the first statement issued while a named frame is on the stack. For
1213 the injector first executes a real ``ROLLBACK TO SAVEPOINT`` to a savepoint the test took after its
fixtures, which is what a deadlock does to the savepoints created after it (the processor's own savepoint
is gone, so its rollback hits 1305). A whole-transaction ROLLBACK would also take the fixtures with it.
1205 rolls back nothing. Every site has an ordinary-error control (code 1264) at the same frame.
"""

import re
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import frappe
import MySQLdb
import MySQLdb.cursors
from frappe.utils import now, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.financial_history_batch_processor import (
    FinancialHistoryBatchProcessor as BP,
    schedule_financial_history_processing,
)

LOCK_FAULTS_4313 = ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError))
ORDINARY_CODE_4313 = 1264
SAVEPOINT_4313 = "sp_4313_fixtures"
_WRITE_4313 = re.compile(r"^\s*(insert|update|delete|replace)\b", re.I)


@contextmanager
def driver_fault_in_frames_4313(frame_names, code, write_only=False, only_text=None):
    """Raise MariaDB ``code`` from the first statement issued under any of ``frame_names``.

    Yields (fired, seen): the statement that fired, and every statement executed while it ran."""
    fired, seen = [], []
    real = MySQLdb.cursors.BaseCursor.execute

    def execute(self, query, args=None):
        text = query.decode() if isinstance(query, bytes) else str(query)
        seen.append(f"{text} {args!r}")
        if not fired and "information_schema" not in text.lower() and (not write_only or _WRITE_4313.match(text)) and (only_text is None or only_text in text):
            frame = sys._getframe(1)
            while frame:
                if frame.f_code.co_name in frame_names:
                    fired.append(text[:160])
                    if code == 1213:
                        real(self, f"ROLLBACK TO SAVEPOINT {SAVEPOINT_4313}")
                    msg = {1213: "Deadlock found when trying to get lock", 1205: "Lock wait timeout exceeded"}
                    raise MySQLdb.OperationalError(code, msg.get(code, "Out of range value"))
                frame = frame.f_back
        return real(self, query, args)

    with patch.object(MySQLdb.cursors.BaseCursor, "execute", execute):
        yield fired, seen


class _Base4313(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        saved = dict(BP._last_processed)
        self.addCleanup(self._restore_clock_4313, saved)
        BP.reset_queues()
        self.addCleanup(BP.reset_queues)
        BP._last_processed["payments"] = now()
        BP._last_processed["expenses"] = now()

    @staticmethod
    def _restore_clock_4313(saved):
        BP._last_processed.clear()
        BP._last_processed.update(saved)

    def _member_4313(self, tag):
        member = self.create_test_member(
            first_name=f"Lock{tag}", last_name="Four313", email=f"lock4313.{tag.lower()}@example.com"
        )
        if not member.customer:
            customer = frappe.new_doc("Customer")
            customer.customer_name = f"Lock{tag} Four313"
            customer.customer_type = "Individual"
            customer.member = member.name
            customer.save()
            member.customer = customer.name
            member.save()
        return member

    def _fixtures_done_4313(self):
        """Take the savepoint the 1213 injector rolls back to; call after every fixture is written."""
        frappe.db.savepoint(SAVEPOINT_4313)


class TestBatchLoopsReraise4313(_Base4313):
    def _two_payment_members_4313(self):
        first, second = self._member_4313("Aaa"), self._member_4313("Bbb")
        for member in (first, second):
            BP._payment_queue[member.name]["INV-4313-NONE"] = {
                "operation": "add_update",
                "timestamp": now(),
                "data": {},
            }
        self._fixtures_done_4313()
        return first, second

    def test_payment_loop_propagates_a_lock_error_and_stops(self):
        for code, exc in LOCK_FAULTS_4313:
            with self.subTest(code=code):
                first, second = self._two_payment_members_4313()
                with driver_fault_in_frames_4313({"add_or_update_entry"}, code) as (fired, seen):
                    with self.assertRaises(exc):
                        BP._process_payment_batches()
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")
                self.assertFalse(
                    any(second.name in s for s in seen),
                    "the loop went on to the next member after a non-resumable error",
                )
                BP.reset_queues()

    def test_payment_loop_control_ordinary_error_is_logged_and_the_loop_continues(self):
        self.expectErrorLog("Financial History Batch Error")
        first, second = self._two_payment_members_4313()
        with self.assertErrorLog("Financial History Batch Error"), driver_fault_in_frames_4313(
            {"_process_member_payment_batch"}, ORDINARY_CODE_4313
        ) as (fired, seen):
            BP._process_payment_batches()
        self.assertTrue(fired)
        self.assertTrue(
            any(second.name in s for s in seen), "the second member was never reached: control has no teeth"
        )

    def _expense_op_4313(self, member, name, operation="remove"):
        BP._expense_queue[member.name][name] = {"operation": operation, "timestamp": now(), "data": {}}

    def test_expense_loop_propagates_a_lock_error_at_the_write(self):
        """Probe shortcut: a volunteer_expenses row is appended directly so the real remove path writes."""
        for code, exc in LOCK_FAULTS_4313:
            with self.subTest(code=code):
                member = self._member_4313("Exp")
                member.append("volunteer_expenses", {"expense_claim": "EXP-4313-GONE"})
                member.flags.ignore_links = True
                member.save()
                self._expense_op_4313(member, "EXP-4313-GONE")
                self._fixtures_done_4313()
                with driver_fault_in_frames_4313({"remove_entry"}, code, write_only=True) as (fired, _):
                    with self.assertRaises(exc):
                        BP._process_expense_batches()
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")
                BP.reset_queues()

    def test_expense_loop_control_ordinary_error_is_logged(self):
        self.expectErrorLog("Financial History Batch Error")
        member = self._member_4313("ExpC")
        self._expense_op_4313(member, "EXP-4313-GONE")
        self._fixtures_done_4313()
        with self.assertErrorLog("Financial History Batch Error"), driver_fault_in_frames_4313(
            {"_process_member_expense_batch"}, ORDINARY_CODE_4313
        ) as (fired, _):
            BP._process_expense_batches()
        self.assertTrue(fired)

    def test_expense_builder_propagates_a_lock_error_from_its_reads(self):
        """The builder's own ``except Exception: return None`` turned a 1213 into 'no entry'."""
        for code, exc in LOCK_FAULTS_4313:
            with self.subTest(code=code):
                member = self._member_4313("ExpB")
                self._expense_op_4313(member, "EXP-4313-NOPE", "add_update")
                self._fixtures_done_4313()
                with driver_fault_in_frames_4313({"build_expense_entry"}, code, only_text="tabExpense Claim") as (fired, _):
                    with self.assertRaises(exc):
                        BP._process_expense_batches()
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")
                BP.reset_queues()

    def test_expense_builder_control_ordinary_error_still_means_no_entry(self):
        member = self._member_4313("ExpBC")
        self._expense_op_4313(member, "EXP-4313-NOPE", "add_update")
        self._fixtures_done_4313()
        with driver_fault_in_frames_4313({"build_expense_entry"}, ORDINARY_CODE_4313, only_text="tabExpense Claim") as (fired, _):
            BP._process_expense_batches()  # must not raise
        self.assertTrue(fired)

    def test_scheduled_drain_propagates_a_lock_error(self):
        for code, exc in LOCK_FAULTS_4313:
            with self.subTest(code=code):
                member = self._member_4313("Sch")
                BP._payment_queue[member.name]["INV-4313-NONE"] = {
                    "operation": "add_update",
                    "timestamp": now(),
                    "data": {},
                }
                self._fixtures_done_4313()
                with driver_fault_in_frames_4313({"add_or_update_entry"}, code) as (fired, _):
                    with self.assertRaises(exc):
                        schedule_financial_history_processing()
                self.assertTrue(fired)
                BP.reset_queues()


class TestPaymentHistoryJobReraises4313(_Base4313):
    def _invoice_4313(self):
        member = self._member_4313("Job")
        invoice = self.create_test_sales_invoice(
            customer=member.customer, is_membership_invoice=1, posting_date=today()
        )
        if invoice.docstatus == 0:
            invoice.submit()
        self._fixtures_done_4313()
        return member, invoice

    def test_job_propagates_a_lock_error(self):
        from verenigingen.api.membership_application_review import update_payment_history_for_invoice

        for code, exc in LOCK_FAULTS_4313:
            with self.subTest(code=code):
                member, invoice = self._invoice_4313()
                with driver_fault_in_frames_4313({"add_or_update_entry"}, code) as (fired, _):
                    with self.assertRaises(exc):
                        update_payment_history_for_invoice(member.name, invoice.name)
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")

    def test_job_control_ordinary_error_is_logged_not_raised(self):
        from verenigingen.api.membership_application_review import update_payment_history_for_invoice

        self.expectErrorLog("Payment History Update Error")
        member, invoice = self._invoice_4313()
        with driver_fault_in_frames_4313({"update_payment_history_for_invoice"}, ORDINARY_CODE_4313) as (
            fired,
            _,
        ):
            update_payment_history_for_invoice(member.name, invoice.name)
        self.assertTrue(fired)
        self.assertTrue(
            frappe.get_all("Error Log", filters={"method": "Payment History Update Error"}, limit=1),
            "the ordinary error was not recorded",
        )


class TestWebhookDonorRecordReraises4313(_Base4313):
    def _call_4313(self):
        from verenigingen.verenigingen_payments.mollie.services.webhook_wrapper_service_unified import (
            UnifiedWebhookWrapperService,
        )

        donor = self.create_test_donor(donor_name="Lock4313 Donor")
        donation = self.create_test_donation(donor=donor.name)
        self._fixtures_done_4313()
        payment = {"id": "tr_4313", "metadata": {}, "amount": {"value": "10.00", "currency": "EUR"}}
        return lambda: UnifiedWebhookWrapperService()._update_donor_record(
            SimpleNamespace(donor=donor.name, name=donation.name, amount=10, donation_date=None), payment
        )

    def test_lock_error_propagates(self):
        for code, exc in LOCK_FAULTS_4313:
            with self.subTest(code=code):
                call = self._call_4313()
                with driver_fault_in_frames_4313({"add_or_update_entry"}, code) as (fired, _):
                    with self.assertRaises(exc):
                        call()
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")

    def test_control_ordinary_error_returns_false(self):
        call = self._call_4313()
        # At the donor layer's own first read, so the manager (which swallows ordinary errors itself)
        # cannot absorb it: only this layer's handler decides what happens.
        with driver_fault_in_frames_4313({"_update_donor_record"}, ORDINARY_CODE_4313) as (fired, _):
            self.assertIs(call(), False)
        self.assertTrue(fired)
