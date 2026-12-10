"""#4149: the payment-history job fired by a rolled-back submit must not record the draft.

``emit_invoice_submitted`` queues the job with ``enqueue_after_commit=True``. #4121's savepoint
rolls a failed dues submit back, but Frappe's savepoint rollback leaves the ``after_commit``
callback registered, so the next commit fires the job for an invoice that is a draft again.

FAULT INJECTION: ``fault_after_invoice_hook_registered_its_jobs`` lets the hook's real
``_emit_invoice_event`` register its jobs, then raises a 1213 (injected exception type only; the
transaction is not killed). The registered callbacks are then run as Frappe runs them
(``frappe.db.after_commit.run()``) against a recording queue, and each captured job is executed
in-process the way a worker would.
"""

from unittest.mock import patch

import frappe

from verenigingen.services.billing.invoice_generator import InvoiceGenerator
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.invoice_hook_seam_faults import fault_after_invoice_hook_registered_its_jobs

HISTORY_JOBS = ("handle_invoice_submitted", "handle_invoice_cancelled")


class _RecordingQueue:
    """Stands in for the RQ queue so the real ``after_commit`` callbacks run without Redis."""

    count = 0

    def __init__(self):
        self.jobs = []

    def enqueue_call(self, func, **kw):
        self.jobs.append(kw["kwargs"])


class TestPaymentHistoryJobRechecksDocstatus4149(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        # frappe.enqueue binds the queue when it REGISTERS the after_commit callback, so the
        # recording queue must be in place for the whole test, not only when callbacks run.
        self.queue = _RecordingQueue()
        patcher = patch("frappe.utils.background_jobs.get_queue", return_value=self.queue)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.member = self.create_test_member(first_name="Hist", last_name="Job4149", birth_date="1990-01-01")
        self.member.db_set(
            "email", f"hist4149.{frappe.generate_hash(length=8)}@example.invalid", update_modified=False
        )
        self.invoice = self.create_test_sales_invoice(self.member.name, status="Draft")
        schedule = frappe._dict(
            member=self.member.name, billing_frequency="Annual", dues_rate=100, name="SCHED-4149"
        )
        self.generator = InvoiceGenerator(schedule)

    def _fire_history_jobs(self):
        """Run the registered after_commit callbacks, then execute the history job(s) they queued."""
        frappe.db.after_commit.run()
        jobs = [j for j in self.queue.jobs if str(j["method"]).endswith(HISTORY_JOBS)]
        for job in jobs:
            frappe.call(job["method"], **job["kwargs"])
        return jobs

    def _history_rows_for_invoice_4149(self):
        return frappe.get_all(
            "Member Payment History",
            filters={"parent": self.member.name, "invoice": self.invoice.name},
            fields=["name"],
        )

    def _drain_history_queue(self):
        from verenigingen.utils.financial_history_batch_processor import FinancialHistoryBatchProcessor

        FinancialHistoryBatchProcessor.force_process_all()

    def test_control_submitted_invoice_gets_its_history_row_through_the_job(self):
        result = self.generator._submit_invoice(self.invoice)
        self.assertTrue(result.success)
        jobs = self._fire_history_jobs()
        self._drain_history_queue()
        self.assertTrue(jobs, "the submit must have registered the payment-history job")
        self.assertEqual(frappe.db.get_value("Sales Invoice", self.invoice.name, "docstatus"), 1)
        self.assertEqual(len(self._history_rows_for_invoice_4149()), 1)

    def test_rolled_back_submit_leaves_no_history_row_for_the_draft(self):
        hits = fault_after_invoice_hook_registered_its_jobs(
            self, lambda: frappe.QueryDeadlockError("(1213, 'Deadlock found')")
        )
        result = self.generator._submit_invoice(self.invoice)
        self.assertTrue(hits, "the fault must have fired after the hook registered its job")
        self.assertFalse(result.success)
        self.assertEqual(frappe.db.get_value("Sales Invoice", self.invoice.name, "docstatus"), 0)

        jobs = self._fire_history_jobs()
        self._drain_history_queue()

        self.assertTrue(jobs, "the stale callback must still fire (premise: the framework keeps it)")
        self.assertEqual(self._history_rows_for_invoice_4149(), [], "a draft invoice must not enter payment history")

    def test_rolled_back_submit_is_not_fooled_by_a_stale_document_cache(self):
        """The guard must be an uncached DB read, whatever Redis holds.

        MEASURED: in the real flow Frappe's ``clear_document_cache`` registers the Redis delete
        on ``after_commit``/``after_rollback``, so the commit that fires the job also clears the
        cached invoice and ``get_cached_value`` would read the draft too. This test therefore
        SEEDS a stale "submitted" copy after the callbacks ran (Redis is not rolled back with a
        savepoint) to pin the uncached read as a defence, not as a reproduced production path.
        """
        from frappe.model.document import get_document_cache_key

        name = self.invoice.name
        hits = fault_after_invoice_hook_registered_its_jobs(
            self, lambda: frappe.QueryDeadlockError("(1213, 'Deadlock found')")
        )
        frappe.db.savepoint("submit4149")
        with self.assertRaises(frappe.QueryDeadlockError):
            frappe.get_doc("Sales Invoice", name).submit()
        frappe.db.rollback(save_point="submit4149")
        self.assertTrue(hits)
        self.assertEqual(frappe.db.get_value("Sales Invoice", name, "docstatus"), 0)

        frappe.db.after_commit.run()
        stale = frappe.get_doc("Sales Invoice", name)
        stale.docstatus = 1
        key = get_document_cache_key("Sales Invoice", name)
        frappe.cache.set_value(key, stale, expires_in_sec=60)
        self.addCleanup(frappe.cache.delete_value, key)
        self.assertEqual(frappe.get_cached_value("Sales Invoice", name, "docstatus"), 1)

        self.assertTrue(self._fire_history_jobs(), "the stale job must fire")
        self._drain_history_queue()
        self.assertEqual(self._history_rows_for_invoice_4149(), [])

    def test_retry_job_for_a_missing_invoice_still_reaches_the_queue(self):
        from unittest.mock import patch as _patch

        from verenigingen.utils import financial_history_batch_processor as fhbp

        with _patch.object(fhbp, "queue_payment_update") as queued:
            self._run_retry_job_for("ACC-SINV-DOES-NOT-EXIST-4149")
        queued.assert_called_once()

    def test_rolled_back_cancel_keeps_the_history_row_of_the_still_submitted_invoice(self):
        self.assertTrue(self.generator._submit_invoice(self.invoice).success)
        self._fire_history_jobs()
        self._drain_history_queue()
        self.assertEqual(len(self._history_rows_for_invoice_4149()), 1, "precondition: the submitted invoice is in history")
        self.queue.jobs.clear()

        hits = fault_after_invoice_hook_registered_its_jobs(
            self, lambda: frappe.QueryDeadlockError("(1213, 'Deadlock found')"), event="invoice_cancelled"
        )
        frappe.db.savepoint("cancel4149")
        invoice = frappe.get_doc("Sales Invoice", self.invoice.name)
        with self.assertRaises(frappe.QueryDeadlockError):
            invoice.cancel()
        frappe.db.rollback(save_point="cancel4149")
        self.assertTrue(hits)
        self.assertEqual(frappe.db.get_value("Sales Invoice", self.invoice.name, "docstatus"), 1)

        jobs = self._fire_history_jobs()
        self._drain_history_queue()

        self.assertTrue([j for j in jobs if "cancelled" in j["method"]], "the stale cancel job must fire")
        self.assertEqual(len(self._history_rows_for_invoice_4149()), 1, "a cancel that was rolled back must not drop the row")

    def test_control_real_cancel_removes_the_history_row(self):
        self.assertTrue(self.generator._submit_invoice(self.invoice).success)
        self._fire_history_jobs()
        self._drain_history_queue()
        self.queue.jobs.clear()
        frappe.get_doc("Sales Invoice", self.invoice.name).cancel()
        jobs = self._fire_history_jobs()
        self._drain_history_queue()
        self.assertTrue([j for j in jobs if "cancelled" in j["method"]])
        self.assertEqual(self._history_rows_for_invoice_4149(), [])

    def _run_retry_job_for(self, invoice_name):
        from verenigingen.utils.background_jobs import retry_missing_invoice_payment_history

        retry_missing_invoice_payment_history(self.member.name, invoice_name)

    def _run_retry_job(self):
        self._run_retry_job_for(self.invoice.name)

    def test_retry_job_writes_no_row_for_a_draft_invoice(self):
        self.assertEqual(frappe.db.get_value("Sales Invoice", self.invoice.name, "docstatus"), 0)
        self._run_retry_job()
        self._drain_history_queue()
        self.assertEqual(self._history_rows_for_invoice_4149(), [], "payment history holds only submitted invoices")

    def test_control_retry_job_writes_the_row_for_a_submitted_invoice(self):
        self.assertTrue(self.generator._submit_invoice(self.invoice).success)
        self._run_retry_job()
        self._drain_history_queue()
        self.assertEqual(len(self._history_rows_for_invoice_4149()), 1)

    def test_cancel_job_still_removes_the_row_of_a_deleted_invoice(self):
        self.assertTrue(self.generator._submit_invoice(self.invoice).success)
        self._fire_history_jobs()
        self._drain_history_queue()
        self.assertEqual(len(self._history_rows_for_invoice_4149()), 1, "precondition: row exists")
        customer = self.invoice.customer
        name = self.invoice.name
        # The invoice row is gone (cancelled then deleted) while its history row remains.
        frappe.db.sql("delete from `tabSales Invoice` where name = %s", name)
        self.assertIsNone(frappe.db.get_value("Sales Invoice", name, "docstatus"))
        from verenigingen.events.subscribers import payment_history_subscriber as phs

        phs.handle_invoice_cancelled("invoice_cancelled", {"customer": customer, "invoice": name})
        self._drain_history_queue()
        self.assertEqual(self._history_rows_for_invoice_4149(), [], "a deleted invoice's row must still be removed")
