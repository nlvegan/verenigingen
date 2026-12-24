"""Direct debit collects the REMAINDER of a partly paid invoice (#4741, #4725, #4718).

Maintainer ruling 2026-12-24: the remainder is collected, and the full amount is never debited
again. Every partly paid state here comes from a real submitted Payment Entry.
"""

from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.utils import add_days, flt, getdate, today

from verenigingen.tests.payment.test_batch_one_row_per_invoice import TwoActiveMembershipsFixture
from verenigingen.tests.support.batcher_commit_release import ReleasesWhatTheBatcherCommitted
from verenigingen.verenigingen_payments.api import dd_batch_optimizer
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
)
from verenigingen.verenigingen_payments.services.batch_processing_service import BatchProcessingService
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

    def _submitted_batch_4741(self, *chains):
        """A batch of these invoices as the optimizer makes it, submitted with its file marked present."""
        (name,) = self._optimizer_batches_4741()
        batch = frappe.get_doc("Direct Debit Batch", name)
        self.assertEqual({r.invoice for r in batch.invoices}, {c["invoice"].name for c in chains})
        batch.sepa_file_generated = 1
        batch.save()
        batch.submit()
        return batch

    def _booked_4741(self, batch_name, chain):
        """What Payment Entries of this batch allocated to the invoice."""
        entries = frappe.get_all(
            "Payment Entry", filters={"reference_no": batch_name, "docstatus": 1}, pluck="name"
        )
        rows = frappe.get_all(
            "Payment Entry Reference",
            filters={"parent": ["in", entries or [""]], "reference_name": chain["invoice"].name},
            pluck="allocated_amount",
        )
        return [flt(a, 2) for a in rows]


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


class TestMarkedAsPaidReportsADifference4718(PartlyPaidBase4741):
    """#4718: the file asked for the row amount, the books get the live outstanding. The booking stays
    as it was; the difference is told to whoever marks the batch and stays readable on the batch."""

    LOG_TITLE = "SEPA Batch - Debited And Booked Amounts Differ"

    def setUp(self):
        super().setUp()
        self._since_4718 = frappe.utils.now()
        frappe.clear_messages()

    def _reports_4718(self, batch_name, chain):
        """Every place staff can read about this invoice: on screen, batch log, row, Error Log."""
        invoice = chain["invoice"].name
        batch_log = frappe.db.get_value("Direct Debit Batch", batch_name, "batch_log") or ""
        return {
            "screen": [m["message"] for m in frappe.get_message_log() if invoice in m["message"]],
            "batch_log": [line for line in batch_log.splitlines() if invoice in line],
            "row": self._row_4741(batch_name, chain).result_message,
            "error_log": [
                e
                for e in frappe.get_all(
                    "Error Log",
                    filters={"method": self.LOG_TITLE, "creation": [">=", self._since_4718]},
                    pluck="error",
                )
                if invoice in e
            ],
        }

    def _assert_reported_4718(self, batch_name, chain, *amounts):
        reports = self._reports_4718(batch_name, chain)
        for place in ("screen", "batch_log", "error_log"):
            self.assertEqual(len(reports[place]), 1, f"{place}: {reports[place]}")
            for amount in amounts:
                self.assertIn(amount, reports[place][0], place)
        for amount in amounts:
            self.assertIn(amount, reports["row"])

    def test_a_payment_after_the_batch_was_submitted(self):
        self.expectErrorLog(self.LOG_TITLE)
        chain, control = self._chain_4741("DiffLess"), self._chain_4741("DiffControl")
        batch = self._submitted_batch_4741(chain, control)
        self._pay_4741(chain["invoice"].name, 5)

        self.assertEqual(mark_invoices_as_paid(batch.name), 2)

        # Booked as before: the live outstanding, and the row is collected.
        self.assertEqual(self._booked_4741(batch.name, chain), [20.0])
        self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))
        self.assertEqual(self._row_4741(batch.name, chain).status, "Successful")
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", batch.name, "status"), "Processed")
        self._assert_reported_4718(batch.name, chain, "25.00", "20.00", "5.00")

        # Control: the untouched invoice of the same batch is not mentioned anywhere.
        quiet = self._reports_4718(batch.name, control)
        self.assertEqual((quiet["screen"], quiet["batch_log"], quiet["error_log"]), ([], [], []))
        self.assertRegex(quiet["row"], r"^Payment entry \S+ created$")

    def test_a_second_click_does_not_report_again(self):
        self.expectErrorLog(self.LOG_TITLE)
        chain = self._chain_4741("DiffTwice")
        batch = self._submitted_batch_4741(chain)
        self._pay_4741(chain["invoice"].name, 5)
        mark_invoices_as_paid(batch.name)
        mark_invoices_as_paid(batch.name)
        self._assert_reported_4718(batch.name, chain, "25.00", "20.00")

    def test_a_payment_that_was_cancelled_after_the_batch_was_made(self):
        """The other direction: more is booked than the bank was asked for."""
        self.expectErrorLog(self.LOG_TITLE)
        chain = self._chain_4741("DiffMore", overdue=True)
        entry = self._pay_4741(chain["invoice"].name, 10)
        batch = self._submitted_batch_4741(chain)
        self.assertEqual(flt(batch.invoices[0].amount, 2), 15.0)
        frappe.get_doc("Payment Entry", entry.name).cancel()

        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertEqual(self._booked_4741(batch.name, chain), [25.0])
        self._assert_reported_4718(batch.name, chain, "15.00", "25.00", "10.00")

    def test_an_invoice_paid_in_full_after_the_batch_was_submitted(self):
        """Nothing can be booked (as before), so the whole debit is the difference."""
        self.expectErrorLog(self.LOG_TITLE, "SEPA Direct Debit Payment Error")
        chain = self._chain_4741("DiffAll")
        batch = self._submitted_batch_4741(chain)
        self._pay_4741(chain["invoice"].name, 25)

        self.assertEqual(mark_invoices_as_paid(batch.name), 0)
        self.assertEqual(self._booked_4741(batch.name, chain), [])
        self.assertEqual(self._row_4741(batch.name, chain).status, "Failed")
        self._assert_reported_4718(batch.name, chain, "25.00", "0.00")

    def test_an_ordinary_booking_failure_is_not_called_a_difference(self):
        self.expectErrorLog("SEPA Direct Debit Payment Error")
        chain = self._chain_4741("DiffNone")
        batch = self._submitted_batch_4741(chain)
        # Mock justified: injects a booking failure while the amounts agree.
        with patch.object(
            BatchProcessingService, "_create_payment_entry_for_invoice", side_effect=ValueError("probe")
        ):
            self.assertEqual(mark_invoices_as_paid(batch.name), 0)
        reports = self._reports_4718(batch.name, chain)
        self.assertEqual(
            reports, {"screen": [], "batch_log": [], "error_log": [], "row": "Error: probe"}
        )
