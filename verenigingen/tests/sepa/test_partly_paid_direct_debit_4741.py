"""Direct debit collects the REMAINDER of a partly paid invoice (#4741, #4725, #4718).

Maintainer ruling 2026-12-24: the remainder is collected, and the full amount is never debited
again. Every partly paid state here comes from a real submitted Payment Entry.
"""

from decimal import Decimal

import frappe
from frappe.utils import add_days, flt, getdate, today

from verenigingen.tests.payment.test_batch_one_row_per_invoice import TwoActiveMembershipsFixture
from verenigingen.tests.support.batcher_commit_release import ReleasesWhatTheBatcherCommitted
from verenigingen.verenigingen_payments.api import dd_batch_optimizer
from verenigingen.verenigingen_payments.services.payment import payment_entry_service
from verenigingen.verenigingen_payments.services.sepa_batch_processor import SEPABatchProcessor


class PartlyPaidBase4741(ReleasesWhatTheBatcherCommitted, TwoActiveMembershipsFixture):
    """A batchable member with one invoice of 25.00, of which any part can be paid by bank transfer."""

    def setUp(self):
        super().setUp()
        self.expectErrorLog("Fiscal Year Auto-Creation Error")

    def _chain_4741(self, first_name, paid=0, overdue=False):
        chain = self._build_chain(first_name)
        invoice = chain["invoice"]
        if overdue:
            # Backdated in the database: only the due date matters to ERPNext's Overdue rule.
            past = add_days(today(), -10)
            frappe.db.set_value("Sales Invoice", invoice.name, {"posting_date": past, "due_date": past})
            frappe.db.set_value("Payment Schedule", {"parent": invoice.name}, "due_date", past)
        if paid:
            self._pay_4741(invoice.name, paid)
        invoice.reload()
        return chain

    def _pay_4741(self, invoice_name, amount):
        entry = payment_entry_service.create_payment_entry_from_invoice(
            invoice_name=invoice_name,
            amount=Decimal(str(amount)),
            posting_date=getdate(today()),
            reference_no=f"BANK-{frappe.generate_hash(length=8)}",
            reference_date=getdate(today()),
            mode_of_payment="Bank Transfer",
        )
        self.assertEqual(entry.docstatus, 1)
        return entry

    def _invoice_state_4741(self, chain):
        status, outstanding = frappe.db.get_value(
            "Sales Invoice", chain["invoice"].name, ["status", "outstanding_amount"]
        )
        return status, flt(outstanding, 2)

    def _row_4741(self, batch_name, chain):
        return frappe.db.get_value(
            "Direct Debit Batch Invoice",
            {"parent": batch_name, "invoice": chain["invoice"].name},
            ["name", "amount", "status", "result_message"],
            as_dict=True,
        )

    def _usage_amounts_4741(self, chain):
        return frappe.get_all(
            "SEPA Mandate Usage", filters={"reference_name": chain["invoice"].name}, pluck="amount"
        )

    def _assert_row_and_usage_4741(self, batch_name, chain, amount):
        row = self._row_4741(batch_name, chain)
        self.assertIsNotNone(row, "the invoice is not in the batch")
        self.assertEqual(flt(row.amount, 2), amount)
        self.assertEqual([flt(a, 2) for a in self._usage_amounts_4741(chain)], [amount])

    def _monthly_batch_4741(self):
        batch = SEPABatchProcessor().create_dues_collection_batch(today(), verify_invoicing=False)
        self.assertIsNotNone(batch, "the monthly job made no batch")
        return batch

    def _optimizer_batches_4741(self):
        result = dd_batch_optimizer.create_optimal_batches(
            target_date=today(), config={"min_invoices_per_batch": 1}
        )
        self.assertIs(result["success"], True, result)
        return result["batch_names"]


class TestRowAmountIsTheOutstanding4725(PartlyPaidBase4741):
    """#4725: every path that creates a batch writes what is still owed, not the invoice total."""

    def test_monthly_job(self):
        part = self._chain_4741("PartMonthly", paid=10, overdue=True)
        full = self._chain_4741("FullMonthly", overdue=True)
        self.assertEqual(self._invoice_state_4741(part), ("Overdue", 15.0))
        batch = self._monthly_batch_4741()
        self._assert_row_and_usage_4741(batch.name, part, 15.0)
        self._assert_row_and_usage_4741(batch.name, full, 25.0)
        self.assertEqual(
            flt(frappe.db.get_value("Direct Debit Batch", batch.name, "total_amount"), 2),
            flt(sum(r.amount for r in batch.invoices), 2),
        )

    def test_monthly_job_when_the_bulk_lookup_fails(self):
        """The fallback writes its rows from the selection query itself."""
        part = self._chain_4741("PartFallback", paid=10, overdue=True)
        full = self._chain_4741("FullFallback", overdue=True)
        processor = SEPABatchProcessor()
        rows = [
            r
            for r in processor.get_existing_unpaid_sepa_invoices(today())
            if r["name"] in (part["invoice"].name, full["invoice"].name)
        ]
        batch = processor.create_batch_from_invoices(rows, today())
        processor._add_invoices_to_batch_fallback(batch, rows)
        self.assertEqual(
            {r.invoice: flt(r.amount, 2) for r in batch.invoices},
            {part["invoice"].name: 15.0, full["invoice"].name: 25.0},
        )

    def test_monthly_job_row_built_from_one_schedule(self):
        part = self._chain_4741("PartSchedule", paid=10, overdue=True)
        processor = SEPABatchProcessor()
        batch = processor.create_batch_document([], today())
        schedule = frappe.get_doc("Membership Dues Schedule", part["schedule"].name)
        processor.add_invoice_to_batch(batch, part["invoice"], schedule)
        self.assertEqual([flt(r.amount, 2) for r in batch.invoices], [15.0])
        self.assertEqual([flt(a, 2) for a in self._usage_amounts_4741(part)], [15.0])

    def test_optimizer(self):
        part = self._chain_4741("PartOptimizer", paid=10, overdue=True)
        full = self._chain_4741("FullOptimizer", overdue=True)
        names = self._optimizer_batches_4741()
        for chain, amount in ((part, 15.0), (full, 25.0)):
            batch_name = frappe.db.get_value(
                "Direct Debit Batch Invoice",
                {"invoice": chain["invoice"].name, "parent": ["in", names]},
                "parent",
            )
            self._assert_row_and_usage_4741(batch_name, chain, amount)
