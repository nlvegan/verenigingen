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

from unittest import mock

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
        batch.db_set("sepa_file_generated", 1)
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
        return result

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

    def test_the_row_of_the_cancelled_payment_entry_is_marked_not_the_newest_row(self):
        """The same invoice sits in two batches (re-presented), the NEWER row by creation in a
        batch the Payment Entry does not belong to. The return must mark the older batch's row,
        the one the cancelled PE collected (`reference_no`), and leave the newer one alone.

        PROBE SHORTCUT (declared): the newer batch is built by the factory for another invoice
        and its row is then re-pointed at this invoice with set_value, because the create path
        refuses an invoice already in a batch."""
        newer = self._factory4005.create_test_direct_debit_batch(
            batch_date=_next_weekday(add_days(today(), 9)), invoice_count=1
        )
        newer_row = newer.invoices[0]
        frappe.db.set_value(
            "Direct Debit Batch Invoice",
            newer_row.name,
            {"invoice": self.returned4005.invoice, "status": "Successful"},
        )
        pe_batch = frappe.db.get_value(
            "Payment Entry",
            {"reference_no": self.batch4005.name, "party": frappe.db.get_value(
                "Sales Invoice", self.returned4005.invoice, "customer")},
            "reference_no",
        )
        self.assertEqual(pe_batch, self.batch4005.name, "fixture: the PE points at the older batch")
        self.assertGreater(
            frappe.db.get_value("Direct Debit Batch Invoice", newer_row.name, "creation"),
            frappe.db.get_value("Direct Debit Batch Invoice", self.returned4005.name, "creation"),
        )

        self._return4005(self.returned4005)

        self.assertEqual(self._row4005(self.returned4005).status, "Failed")
        self.assertEqual(self._row4005(newer_row).status, "Successful")

    def test_a_failed_row_update_is_reported_and_leaves_the_rows_as_they_were(self):
        """Fault injected at SEPAMandateUsage.mark_as_returned (after the row write): the whole
        record rolls back to its savepoint, the reversal stands, and the result tells staff."""
        from verenigingen.verenigingen_payments.doctype.sepa_mandate_usage.sepa_mandate_usage import (
            SEPAMandateUsage,
        )

        self.expectErrorLog("SEPA Return Batch Row Update Failed")
        # Mock justified: fault injection at the boundary to reach the failure branch.
        with mock.patch.object(SEPAMandateUsage, "mark_as_returned", side_effect=RuntimeError("boom")):
            result = self._return4005(self.returned4005)

        self.assertTrue(result.get("row_update_failed"), result)
        self.assertIn("SEPA Return Batch Row Update Failed", result["action"])
        self.assertEqual(self._row4005(self.returned4005).status, "Successful")
        self.assertEqual(self._usage4005(self.returned4005).status, "Collected")
        self.assertEqual(
            frappe.db.get_value("Sales Invoice", self.returned4005.invoice, "outstanding_amount"),
            frappe.db.get_value("Sales Invoice", self.returned4005.invoice, "grand_total"),
            "the reversal itself must stand",
        )

    def test_a_file_with_a_failed_row_update_is_not_reported_as_a_success(self):
        """The file-level answer (what the reconciliation dashboard shows) must not say every
        return was applied when a row's batch/usage update failed (#4005): same rule as
        dunning_failed. Real file in, real flow; the fault is injected at mark_as_returned."""
        from verenigingen.verenigingen_payments.api import sepa_reconciliation as recon
        from verenigingen.verenigingen_payments.doctype.sepa_mandate_usage.sepa_mandate_usage import (
            SEPAMandateUsage,
        )

        row = self.returned4005
        member_id = frappe.db.get_value("Member", row.member, "member_id")
        grand_total = frappe.db.get_value("Sales Invoice", row.invoice, "grand_total")
        csv_file = (
            "Member_ID,Amount,Return_Reason,Return_Code\n"
            f"{member_id},{float(grand_total)},Insufficient funds,AM04\n"
        )
        self.expectErrorLog("SEPA Return Batch Row Update Failed")
        # Mock justified: fault injection at the boundary to reach the failure branch.
        with mock.patch.object(SEPAMandateUsage, "mark_as_returned", side_effect=RuntimeError("boom")):
            result = recon.process_sepa_return_file(csv_file, file_type="csv")

        self.assertEqual(result["status_counts"], {"processed": 1}, result)
        self.assertEqual(result["row_update_failed"], 1, result)
        self.assertIs(result["success"], False, result)
        self.assertIn("SEPA Return Batch Row Update Failed", result.get("message", ""), result)

    def test_both_rows_returned_leaves_the_batch_partially_processed_with_no_successful_row(self):
        """PINS CURRENT BEHAVIOUR for the predicate slice: refresh_batch_status_from_rows skips a
        batch that is already Partially Processed, so returning the second row does not move the
        batch to Failed. The batch status cannot be trusted to say "nothing collected"; read the
        rows (row_returned_by_bank)."""
        from verenigingen.verenigingen_payments.utils.sepa_constants import row_returned_by_bank

        self._return4005(self.returned4005)
        self._return4005(self.kept4005)

        self.assertEqual(
            frappe.db.get_value("Direct Debit Batch", self.batch4005.name, "status"),
            "Partially Processed",
        )
        self.assertEqual(
            frappe.db.count(
                "Direct Debit Batch Invoice", {"parent": self.batch4005.name, "status": "Successful"}
            ),
            0,
        )
        for row in (self.returned4005, self.kept4005):
            current = self._row4005(row)
            self.assertTrue(row_returned_by_bank(current.status, current.result_code))

    def test_a_processed_one_row_batch_goes_failed_when_its_only_row_is_returned(self):
        """The case the docstring DOES promise: a Processed batch losing its last collected row."""
        single = self._factory4005.create_test_direct_debit_batch(
            batch_date=_next_weekday(add_days(today(), 10)), invoice_count=1
        )
        self._collect_and_return_single4005(single)
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", single.name, "status"), "Failed")

    def _collect_and_return_single4005(self, single):
        from verenigingen.verenigingen_payments.services.batch_processing_service import (
            batch_processing_service,
        )

        single.db_set("sepa_file_generated", 1)
        single.save()
        single.submit()
        self.assertEqual(batch_processing_service.mark_batch_invoices_as_paid(single), 1)
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", single.name, "status"), "Processed")
        self._return4005(single.invoices[0])
