"""#4303: the payment-history REFRESH callers must not swallow 1213/1205 raised by PaymentHistoryService.

#3984 made ``load_payment_history_batched`` re-raise, but the layers above it still caught
``Exception``: ``PaymentMixin._load_payment_history_batched`` ("Don't raise"), ``Member.load_payment_history``
(fell back to the original loader), ``refresh_payment_entry`` and
``refresh_member_financial_history_optimized``. Under a persistent lock error ``load_payment_history()``
returned True and saved the member with ``payment_history`` emptied.

The fault is injected at MySQLdb's cursor (``fixtures/driver_lock_fault.py``), below every Python layer; nothing is mocked.
"""

import frappe

from verenigingen.tests.fixtures.driver_lock_fault import persistent_select_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.background_jobs import (
    execute_member_payment_history_update_sync,
    refresh_member_financial_history_optimized,
)

LOCK_CODES = {1213: frappe.QueryDeadlockError, 1205: frappe.QueryTimeoutError}
SERVICE_FRAMES = ("_fetch_invoices",)


class TestPaymentHistoryLockErrors4303(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(first_name="PayLock", last_name="Hist4303")
        self.link_member_to_customer(self.member)
        self.member.reload()
        invoice = self.create_test_sales_invoice(
            self.member.name,
            naming_series=f"PL4303-{frappe.generate_hash(length=8).upper()}-.#####",
            status="Draft",
        )
        invoice.submit()
        self.track_doc("Sales Invoice", invoice.name)
        self.invoice = invoice
        # Seed the child table through the real path so a wipe is observable.
        self.assertTrue(self.member.load_payment_history())
        self.member.reload()
        self.rows_before = len(self.member.payment_history)
        self.assertGreater(self.rows_before, 0, "fixture must give the member payment history rows")

    def _fault(self, code):
        return persistent_select_fault(SERVICE_FRAMES, "Sales Invoice", code)

    def _persisted_rows(self):
        return frappe.db.count("Member Payment History", {"parent": self.member.name})

    def _assert_lock_propagates(self, code, call):
        error = LOCK_CODES[code]
        with self._fault(code) as fired:
            with self.assertRaises(error):
                call()
        self.assertTrue(fired, "fault never reached the invoice query")
        self.assertEqual(fired.after, [], "work was repeated on the broken transaction (fallback ran)")

    # -- the fix: every refresh entry point propagates, with no fallback ---------------------------

    def test_load_payment_history_propagates_and_does_not_fall_back_or_wipe(self):
        for code in LOCK_CODES:
            with self.subTest(code=code):
                self._assert_lock_propagates(code, self.member.load_payment_history)
                self.assertEqual(self._persisted_rows(), self.rows_before)

    def test_refresh_payment_entry_propagates(self):
        # The incremental path (#4438) reads the invoice inside its entry builder; a lock error there must
        # reach the caller and must not start the full-refresh fallback on the broken transaction.
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        pe = get_payment_entry("Sales Invoice", self.invoice.name)
        pe.reference_no = f"PL4303-{frappe.generate_hash(length=6)}"
        pe.reference_date = frappe.utils.today()
        pe.save()
        pe.submit()
        self.track_doc("Payment Entry", pe.name)
        for code in LOCK_CODES:
            with self.subTest(code=code):
                with persistent_select_fault(("build_invoice_entry",), "Sales Invoice", code) as fired:
                    with self.assertRaises(LOCK_CODES[code]):
                        self.member.refresh_payment_entry(pe.name)
                self.assertTrue(fired, "fault never reached the incremental invoice read")
                self.assertEqual(fired.after, [], "work was repeated on the broken transaction (fallback ran)")
                self.assertEqual(self._persisted_rows(), self.rows_before)

    def test_refresh_member_financial_history_optimized_propagates(self):
        for code in LOCK_CODES:
            with self.subTest(code=code):
                self._assert_lock_propagates(
                    code, lambda: refresh_member_financial_history_optimized(self.member)
                )

    def test_mixin_batched_loader_propagates(self):
        for code in LOCK_CODES:
            with self.subTest(code=code):
                self._assert_lock_propagates(code, self.member._load_payment_history_batched)

    def test_sync_fallback_job_propagates(self):
        for code in LOCK_CODES:
            with self.subTest(code=code):
                self._assert_lock_propagates(
                    code, lambda: execute_member_payment_history_update_sync(self.member.name)
                )

    def test_a_real_rollback_with_1213_still_propagates_without_further_work(self):
        # 1213 makes the server roll the whole transaction back; simulate it with a real ROLLBACK.
        with persistent_select_fault(SERVICE_FRAMES, "Sales Invoice", 1213, rollback_sql="ROLLBACK") as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                self.member.load_payment_history()
        self.assertTrue(fired)
        self.assertEqual(fired.after, [])

    # -- controls: an ordinary error keeps today's handling (log, fall back, carry on) ----------------

    def test_ordinary_error_keeps_the_carry_on_contract(self):
        self.expectErrorLog("Payment History", "payment history")
        with self._fault(1064) as fired:
            result = self.member.load_payment_history()
        self.assertTrue(fired, "fault never reached the invoice query")
        self.assertTrue(result)

    def test_ordinary_error_in_refresh_returns_a_failed_or_completed_result_not_a_raise(self):
        self.expectErrorLog("Payment History", "payment history")
        with self._fault(1064) as fired:
            result = refresh_member_financial_history_optimized(self.member)
        self.assertTrue(fired)
        self.assertIn(result["status"], ("failed", "completed"))

    def test_ordinary_error_while_saving_keeps_the_failed_result_and_fallback_contract(self):
        # An ordinary exception (not a lock error) escaping the SAVE must still reach the broad handlers
        # (refresh -> "failed", load_payment_history -> fallback -> False): it is what makes a blanket
        # re-raise of ``Exception`` in those handlers fail here.
        self.expectErrorLog("payment history", "Payment History", "Member Payment History")
        with persistent_select_fault(("check_if_latest",), "Member", 1064) as fired:
            refreshed = refresh_member_financial_history_optimized(self.member)
            loaded = self.member.load_payment_history()
        self.assertTrue(fired, "fault never reached the save's timestamp check")
        self.assertEqual(refreshed["status"], "failed")
        self.assertFalse(loaded)
