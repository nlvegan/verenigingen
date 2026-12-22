"""#4383: two invoices of one member must each get their own payment-history job.

``_emit_invoice_event`` used a per-MEMBER ``job_id`` with a per-INVOICE payload. Under real RQ
(rq 2.6.1, measured on test_site_21, 2026-12-15) two ``enqueue_call`` with one ``job_id`` keep the
LAST kwargs only, so the first invoice's update never ran. A queue spy that counts pushes (as in
#3695's control test) cannot see that, so ``_RqLikeQueue`` reproduces the job-hash semantics: one
slot per ``job_id``, last kwargs win. It also keeps this test away from the bench's real workers.

The flow is real (factory invoices, the real ``emit_invoice_*`` hooks, the real ``after_commit``
callbacks); only the queue is replaced. Surviving jobs are then executed the way a worker would.
"""

from unittest.mock import patch

import frappe

from verenigingen.events import invoice_events as ie
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.financial_history_batch_processor import FinancialHistoryBatchProcessor


class _RqLikeQueue:
    """``enqueue_call`` models the measured rq job hash: ONE slot per job_id, last kwargs win."""

    count = 0

    def __init__(self):
        self.job_hash = {}

    def enqueue_call(self, func, **kw):
        self.job_hash[kw["job_id"]] = kw["kwargs"]


class TestPaymentHistoryJobPerInvoice4383(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        FinancialHistoryBatchProcessor._payment_queue.clear()
        self.queue = _RqLikeQueue()
        patcher = patch("frappe.utils.background_jobs.get_queue", return_value=self.queue)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(FinancialHistoryBatchProcessor._payment_queue.clear)
        self.member = self.create_test_member(first_name="Per", last_name="Inv4383", birth_date="1990-01-01")
        self.member.db_set(
            "email", f"perinv4383.{frappe.generate_hash(length=8)}@example.invalid", update_modified=False
        )

    def _submit_invoice_4383(self):
        invoice = self.create_test_sales_invoice(self.member.name)
        invoice.submit()
        return invoice

    def _surviving_payloads(self):
        """What a worker would run: the payload left in each job hash after the commit."""
        frappe.db.after_commit.run()
        return [
            (kw["method"].rsplit(".", 1)[-1], kw["kwargs"]["event_data"]["invoice"])
            for kw in self.queue.job_hash.values()
            if kw["method"].endswith(
                ("handle_invoice_submitted", "handle_invoice_updated", "handle_invoice_cancelled")
            )
        ]

    def test_two_invoices_of_one_member_both_survive_in_the_job_hash(self):
        first = self._submit_invoice_4383()
        second = self._submit_invoice_4383()
        self.assertNotEqual(first.name, second.name)

        surviving = self._surviving_payloads()

        self.assertIn(("handle_invoice_submitted", first.name), surviving)
        self.assertIn(("handle_invoice_submitted", second.name), surviving)

    def test_both_invoices_reach_payment_history_when_the_surviving_jobs_run(self):
        first = self._submit_invoice_4383()
        second = self._submit_invoice_4383()
        self._surviving_payloads()
        for kw in list(self.queue.job_hash.values()):
            if kw["method"].endswith("handle_invoice_submitted"):
                frappe.call(kw["method"], **kw["kwargs"])
        FinancialHistoryBatchProcessor.force_process_all()

        rows = {
            r.invoice
            for r in frappe.get_all(
                "Member Payment History",
                filters={"parent": self.member.name, "parenttype": "Member"},
                fields=["invoice"],
            )
        }
        self.assertIn(first.name, rows)
        self.assertIn(second.name, rows)

    def test_submitted_and_updated_emits_for_one_invoice_do_not_share_a_job(self):
        invoice = self._submit_invoice_4383()
        ie.emit_invoice_updated_after_submit(frappe.get_doc("Sales Invoice", invoice.name))

        surviving = self._surviving_payloads()

        self.assertIn(("handle_invoice_submitted", invoice.name), surviving)
        self.assertIn(("handle_invoice_updated", invoice.name), surviving)

    def test_control_same_event_for_the_same_invoice_stays_one_job(self):
        # Slot-semantics control: the id for one event+invoice is stable, so a repeat lands in
        # the SAME rq job hash slot. It does not test deduplicate=True (within one transaction
        # rq pushes the id twice and the idempotent handler runs twice; review of #4383).
        invoice = self._submit_invoice_4383()
        doc = frappe.get_doc("Sales Invoice", invoice.name)
        ie.emit_invoice_updated_after_submit(doc)
        ie.emit_invoice_updated_after_submit(doc)

        frappe.db.after_commit.run()
        updated = [k for k, v in self.queue.job_hash.items() if v["method"].endswith("handle_invoice_updated")]

        self.assertEqual(len(updated), 1, "a repeated emit of the same event+invoice must map to one job id")
        self.assertEqual(self.queue.job_hash[updated[0]]["kwargs"]["event_data"]["invoice"], invoice.name)
