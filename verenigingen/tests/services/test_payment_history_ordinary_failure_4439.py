"""#4439: an ORDINARY failure while rebuilding a member's payment history must not wipe the history.

``PaymentHistoryService.load_payment_history_batched`` empties ``member_doc.payment_history`` first and, on an
ordinary (non-lock) exception, returned ``OperationResult.fail`` with the table still empty.
``refresh_member_financial_history_optimized`` ignored that result, saved the member with no history rows, cached
"completed" for 30 minutes and returned ``completed``.

The fault is an ordinary driver error (1064) injected at MySQLdb's cursor on the invoice SELECT
(``_db_fault_4303``, the #4303 pattern); no business method is patched. The member's rows are checked on a
fresh read of ``Member Payment History``, not on the in-memory doc.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.services._db_fault_4303 import persistent_select_fault
from verenigingen.utils.background_jobs import refresh_member_financial_history_optimized

SERVICE_FRAMES = ("_fetch_invoices",)


class TestPaymentHistoryOrdinaryFailure4439(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(first_name="PayFail", last_name="Hist4439")
        self.link_member_to_customer(self.member)
        self.member.reload()
        self.invoice = self._submit_invoice_4439()
        # Seed the child table through the real path so a wipe is observable.
        self.assertTrue(self.member.load_payment_history())
        self.member.reload()
        self.rows_before = self._persisted_invoice_names_4439()
        self.assertTrue(self.rows_before, "fixture must give the member payment history rows")

    def _submit_invoice_4439(self):
        invoice = self.create_test_sales_invoice(
            self.member.name,
            naming_series=f"PF4439-{frappe.generate_hash(length=8).upper()}-.#####",
            status="Draft",
        )
        invoice.submit()
        self.track_doc("Sales Invoice", invoice.name)
        return invoice

    def _persisted_invoice_names_4439(self):
        return sorted(
            frappe.get_all(
                "Member Payment History", filters={"parent": self.member.name}, pluck="invoice"
            )
        )

    def _cache_key_4439(self):
        # Read BEFORE the call: a successful save moves ``modified`` and with it the key.
        return f"payment_history_optimized_{self.member.name}_{self.member.modified}"

    def _fault_4439(self):
        return persistent_select_fault(SERVICE_FRAMES, "Sales Invoice", code=1064)

    def test_failed_rebuild_keeps_persisted_history_and_reports_failure(self):
        self.expectErrorLog("payment history", "Payment History", "Failed to load")
        key = self._cache_key_4439()
        with self._fault_4439() as (fired, _after):
            result = refresh_member_financial_history_optimized(self.member)
        self.assertTrue(fired, "fault never reached the invoice query")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self._persisted_invoice_names_4439(), self.rows_before)
        self.assertIsNone(frappe.cache().get_value(key), "failure was cached as a result")

    def test_failed_rebuild_leaves_the_in_memory_table_intact(self):
        self.expectErrorLog("payment history", "Payment History", "Failed to load")
        with self._fault_4439():
            refresh_member_financial_history_optimized(self.member)
        self.assertEqual(sorted(r.invoice for r in self.member.payment_history), self.rows_before)

    def test_load_payment_history_fallback_does_not_save_an_emptied_table(self):
        # load_payment_history() falls back to the original loader on a failed result; that loader
        # saves the member, so it must find the history restored rather than emptied.
        self.expectErrorLog("payment history", "Payment History", "Failed to load")
        with self._fault_4439() as (fired, _after):
            self.member.load_payment_history()
        self.assertTrue(fired)
        self.assertEqual(self._persisted_invoice_names_4439(), self.rows_before)

    # -- control: a successful rebuild still saves and reports completed -------------------------

    def test_successful_rebuild_saves_new_rows_and_reports_completed(self):
        new_invoice = self._submit_invoice_4439()
        self.member.reload()
        key = self._cache_key_4439()
        result = refresh_member_financial_history_optimized(self.member)
        self.assertEqual(result["status"], "completed")
        self.assertIn(new_invoice.name, self._persisted_invoice_names_4439())
        self.assertGreater(len(self._persisted_invoice_names_4439()), len(self.rows_before))
        self.assertIsNotNone(frappe.cache().get_value(key))
