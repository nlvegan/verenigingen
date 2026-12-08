"""#4005 (slice: return marks row + usage): a bank return must leave the batch row and the
mandate usage row telling the truth.

Every state is produced through the REAL flow: a batch is submitted and collected by
`mark_batch_invoices_as_paid` (Payment Entry, row Successful, usage Collected), then the
bank return goes through `process_individual_return` -> `reverse_failed_sepa_payment`.
The only direct write is declared: the Pending SEPA Mandate Usage row is created with
`create_mandate_usage_record` (the real creator) because the test factory's batches carry none.

NOT covered here, on purpose: the invoice staying locked by the open-batch predicates
(payment_retry, monthly query, picker). That is the later predicate slice; this slice only
leaves the row carrying the marker it will read.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_sepa_batch_ui import _next_weekday


class TestReturnMarksRowAndUsage4005(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        from verenigingen.tests.fixtures.sepa_test_factory import SEPATestDataFactory
        from verenigingen.tests.support.sepa_test_company import get_eur_test_company

        get_eur_test_company()
        self.expectErrorLog("Fiscal Year Auto-Creation Error")
        self._factory4005 = SEPATestDataFactory(seed=4005, use_faker=True)
        self.batch4005 = self._collected_two_row_batch4005()
        self.returned4005, self.kept4005 = self.batch4005.invoices

    def _collected_two_row_batch4005(self):
        from verenigingen.verenigingen_payments.doctype.sepa_mandate_usage.sepa_mandate_usage import (
            create_mandate_usage_record,
        )
        from verenigingen.verenigingen_payments.services.batch_processing_service import (
            batch_processing_service,
        )

        batch = self._factory4005.create_test_direct_debit_batch(
            batch_date=_next_weekday(add_days(today(), 5)), invoice_count=2
        )
        for row in batch.invoices:
            mandate = frappe.db.get_value("SEPA Mandate", {"mandate_id": row.mandate_reference}, "name")
            create_mandate_usage_record(mandate, "Sales Invoice", row.invoice, row.amount, "FRST")
        batch.sepa_file_generated = 1
        batch.save()
        batch.submit()
        self.assertEqual(batch_processing_service.mark_batch_invoices_as_paid(batch), 2)
        return frappe.get_doc("Direct Debit Batch", batch.name)

    def _mandate4005(self, row):
        return frappe.db.get_value("SEPA Mandate", {"mandate_id": row.mandate_reference}, "name")

    def _usage4005(self, row):
        return frappe.db.get_value(
            "SEPA Mandate Usage",
            {"reference_name": row.invoice},
            ["status", "failure_reason"],
            as_dict=True,
        )

    def _row4005(self, row):
        return frappe.db.get_value(
            "Direct Debit Batch Invoice",
            row.name,
            ["status", "result_code", "result_message"],
            as_dict=True,
        )

    def _return4005(self, row, code="AM04"):
        from verenigingen.verenigingen_payments.api import sepa_reconciliation as recon

        member_id = frappe.db.get_value("Member", row.member, "member_id")
        grand_total = frappe.db.get_value("Sales Invoice", row.invoice, "grand_total")
        result = recon.process_individual_return(
            {
                "member_reference": member_id,
                "amount": float(grand_total),
                "return_reason": "Insufficient funds",
                "return_code": code,
            }
        )
        self.assertEqual(result["status"], "processed", result)
        self.assertEqual(result["invoice"], row.invoice)

    def test_fixture_is_the_collected_state_before_the_return(self):
        """Control: both rows Successful, both usages Collected, batch Processed, and the
        mandate's next sequence is RCUR. Without this the post-return asserts prove nothing."""
        from verenigingen.verenigingen_payments.doctype.sepa_mandate_usage.sepa_mandate_usage import (
            get_mandate_sequence_type,
        )

        for row in (self.returned4005, self.kept4005):
            self.assertEqual(self._row4005(row).status, "Successful")
            self.assertEqual(self._usage4005(row).status, "Collected")
        self.assertEqual(self.batch4005.status, "Processed")
        seq = get_mandate_sequence_type(self._mandate4005(self.returned4005), "SOME-OTHER-INVOICE")
        self.assertEqual(seq["sequence_type"], "RCUR")

    def test_return_marks_the_row_failed_with_the_return_marker(self):
        from verenigingen.verenigingen_payments.utils.sepa_constants import (
            ROW_NOT_IN_FILE_CODE,
            ROW_RETURNED_CODE,
        )

        self._return4005(self.returned4005, code="AM04")
        row = self._row4005(self.returned4005)
        self.assertEqual(row.status, "Failed")
        self.assertEqual(row.result_code, ROW_RETURNED_CODE)
        self.assertNotEqual(ROW_RETURNED_CODE, ROW_NOT_IN_FILE_CODE)
        self.assertIn("AM04", row.result_message)

    def test_return_leaves_the_other_row_and_its_usage_alone(self):
        self._return4005(self.returned4005)
        self.assertEqual(self._row4005(self.kept4005).status, "Successful")
        self.assertEqual(self._usage4005(self.kept4005).status, "Collected")

    def test_return_marks_the_usage_returned_and_the_next_presentation_is_frst(self):
        from verenigingen.verenigingen_payments.doctype.sepa_mandate_usage.sepa_mandate_usage import (
            get_mandate_sequence_type,
        )

        mandate = self._mandate4005(self.returned4005)
        self._return4005(self.returned4005, code="AM04")
        usage = self._usage4005(self.returned4005)
        self.assertEqual(usage.status, "Returned")
        self.assertIn("Insufficient funds", usage.failure_reason)
        seq = get_mandate_sequence_type(mandate, "SOME-OTHER-INVOICE")
        self.assertEqual(seq["sequence_type"], "FRST", seq)

    def test_return_recomputes_the_batch_status_from_its_rows(self):
        self._return4005(self.returned4005)
        # one of two rows still collected -> not Processed any more, not Failed either
        self.assertEqual(
            frappe.db.get_value("Direct Debit Batch", self.batch4005.name, "status"),
            "Partially Processed",
        )

    def test_a_second_return_of_the_same_invoice_changes_nothing_more(self):
        self._return4005(self.returned4005)
        before = (self._row4005(self.returned4005), self._usage4005(self.returned4005))
        from verenigingen.verenigingen_payments.api import sepa_reconciliation as recon

        # The PE is cancelled and the invoice Unpaid, so a repeat finds no candidate: nothing moves.
        recon.process_individual_return(
            {
                "member_reference": frappe.db.get_value("Member", self.returned4005.member, "member_id"),
                "amount": float(frappe.db.get_value("Sales Invoice", self.returned4005.invoice, "grand_total")),
                "return_reason": "again",
                "return_code": "AM04",
            }
        )
        self.assertEqual(before, (self._row4005(self.returned4005), self._usage4005(self.returned4005)))
