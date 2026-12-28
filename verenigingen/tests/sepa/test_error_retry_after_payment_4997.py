"""A retry with status Error, when its invoice is paid in full (#4997).

It becomes Resolved, unless a direct debit batch may still collect the invoice as well: then it stays Error
and staff are told. The payments and the batches are real, with a real SEPA file. Stated shortcut: the retry
is written with status Error directly; test_retry_stuck_after_lock_error_4732 shows how it gets there.
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.sepa.test_partly_paid_direct_debit_4741 import XML_GENERATION_4741
from verenigingen.tests.sepa.test_row_must_be_in_file_4900 import ROW_4900, RowInFileBase4900
from verenigingen.verenigingen_payments.api.sepa_reconciliation import reconcile_full_sepa_batch
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
)
from verenigingen.verenigingen_payments.utils.bank_transaction_reconciliation import (
    PaymentReconciliationManager,
)
from verenigingen.verenigingen_payments.utils.payment_notifications import check_and_resolve_payment_retries
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_RETURNED_CODE

OLD_ERROR = "An error occurred, but the batch is no longer a draft."


class TestErrorRetryAfterPayment4997(RowInFileBase4900):
    def _retry_4997(self, chain, status="Error"):
        retry = frappe.new_doc("SEPA Payment Retry")
        retry.update(
            {
                "invoice": chain["invoice"].name,
                "member": chain["member"].name,
                "membership": chain["membership"].name,
                "original_amount": 25,
                "status": status,
                "retry_count": 1,
                "last_error": OLD_ERROR,
            }
        )
        retry.insert()
        return retry

    def _assert_resolved_4997(self, retry):
        retry.reload()
        self.assertEqual((retry.status, retry.last_error), ("Resolved", OLD_ERROR))
        self.assertEqual([row.reason_code for row in retry.retry_log], ["SUCCESS"])

    def _assert_staff_told_4997(self, retry, entry, batch):
        retry.reload()
        self.assertEqual((retry.status, retry.retry_log), ("Error", []))
        first, *added = retry.last_error.splitlines()
        self.assertEqual((first, len(added)), (OLD_ERROR, 1), retry.last_error)
        for text in (entry.name, batch, frappe.format(entry.posting_date, "Date"), "bank", "refund"):
            self.assertIn(text, added[0])

    def _submitted_with_file_4997(self, first_name):
        chain, batch = self._with_file_4900(first_name)
        self._submit_4900(batch)
        return chain, batch

    @staticmethod
    def _roll_back_4997(batch):
        """Stated shortcut: the status is written directly, as sepa_rollback_manager does."""
        frappe.db.set_value("Direct Debit Batch", batch, "status", "Rolled Back")

    # ------------------------------------------------------------------ nothing holds the invoice

    def test_paid_in_full_without_a_batch_is_resolved_and_a_part_payment_changes_nothing(self):
        chain = self._chain_4741("ErrNoBatch")
        retry = self._retry_4997(chain)
        self._pay_4741(chain["invoice"].name, 10)
        retry.reload()
        self.assertEqual((retry.status, retry.last_error, retry.retry_log), ("Error", OLD_ERROR, []))
        self._pay_4741(chain["invoice"].name, 15)
        self._assert_resolved_4997(retry)

    def test_a_draft_without_a_file_does_not_hold_the_invoice(self):
        chain, _batch = self._batch_4900("ErrDraft")
        retry = self._retry_4997(chain)
        self._pay_4741(chain["invoice"].name, 25)
        self._assert_resolved_4997(retry)

    def test_a_cancelled_batch_without_a_file_does_not_hold_the_invoice(self):
        chain, batch = self._batch_4900("ErrCancelled")
        with patch(XML_GENERATION_4741):
            self._submit_4900(batch)
        frappe.get_doc("Direct Debit Batch", batch).cancel()
        retry = self._retry_4997(chain)
        self._pay_4741(chain["invoice"].name, 25)
        self._assert_resolved_4997(retry)

    def test_a_rolled_back_batch_without_a_file_does_not_hold_the_invoice(self):
        chain, batch = self._batch_4900("ErrRolledNoFile")
        with patch(XML_GENERATION_4741):
            self._submit_4900(batch)
        self._roll_back_4997(batch)
        retry = self._retry_4997(chain)
        self._pay_4741(chain["invoice"].name, 25)
        self._assert_resolved_4997(retry)

    def test_a_row_that_the_file_left_out_does_not_hold_the_invoice(self):
        left_out, asked, batch = self._left_out_4900(submitted=True)
        retries = [self._retry_4997(chain) for chain in (left_out, asked)]
        self._pay_4741(left_out["invoice"].name, 25)
        self._assert_resolved_4997(retries[0])
        # Control: the other row of the same batch is in the file.
        entry = self._pay_4741(asked["invoice"].name, 25)
        self._assert_staff_told_4997(retries[1], entry, batch)

    def test_a_row_that_the_bank_returned_does_not_hold_the_invoice(self):
        """Stated shortcut: the return is written on the row, as record_returned_collection does."""
        chain, batch = self._submitted_with_file_4997("ErrReturned")
        frappe.db.set_value(
            ROW_4900,
            self._row_4741(batch, chain).name,
            {"status": "Failed", "result_code": ROW_RETURNED_CODE},
        )
        retry = self._retry_4997(chain)
        self._pay_4741(chain["invoice"].name, 25)
        self._assert_resolved_4997(retry)

    # ------------------------------------------------------------------ the batch itself collected it

    def test_the_booking_of_the_batch_itself_resolves_the_retry(self):
        chain, batch = self._submitted_with_file_4997("ErrOwnBooking")
        retry = self._retry_4997(chain)
        self.assertEqual(mark_invoices_as_paid(batch), 1)
        self.assertEqual(self._booked_4741(batch, chain), [25.0])
        self._assert_resolved_4997(retry)

    def test_the_booking_of_the_batch_after_a_part_payment_resolves_the_retry(self):
        """The batch books only the 15.00 that is still owed; that difference is reported by the booking."""
        self.expectErrorLog("SEPA Batch - Debited And Booked Amounts Differ")
        chain, batch = self._submitted_with_file_4997("ErrOwnRest")
        retry = self._retry_4997(chain)
        self._pay_4741(chain["invoice"].name, 10)
        self.assertEqual(mark_invoices_as_paid(batch), 1)
        self.assertEqual(self._booked_4741(batch, chain), [15.0])
        self._assert_resolved_4997(retry)

    def test_the_deposit_of_the_batch_at_the_bank_resolves_the_retry(self):
        """The two routes that book a batch from the bank statement."""
        matcher = PaymentReconciliationManager()
        for route in ("page", "matcher"):
            with self.subTest(route=route):
                chain, batch = self._submitted_with_file_4997(f"ErrDeposit{route}")
                retry = self._retry_4997(chain)
                line = self._deposit_4900(batch)
                if route == "page":
                    reconcile_full_sepa_batch(line, frappe.get_doc("Direct Debit Batch", batch))
                else:
                    # Stated shortcut: the matcher books collected rows only (see its F2).
                    frappe.db.set_value(ROW_4900, self._row_4741(batch, chain).name, "status", "Successful")
                    matcher.create_payment_entries_from_batch(line, batch)
                self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))
                self._assert_resolved_4997(retry)

    # ------------------------------------------------------------------ the batch may collect it as well

    def test_paid_otherwise_while_a_submitted_batch_holds_the_invoice(self):
        chain, batch = self._submitted_with_file_4997("ErrSubmitted")
        retry = self._retry_4997(chain)
        entry = self._pay_4741(chain["invoice"].name, 25)
        self._assert_staff_told_4997(retry, entry, batch)
        # The same payment a second time adds nothing.
        check_and_resolve_payment_retries(entry, chain["member"].name)
        self._assert_staff_told_4997(retry, entry, batch)

    def test_a_submitted_batch_without_a_file_holds_the_invoice(self):
        chain, batch = self._batch_4900("ErrNoFileYet")
        with patch(XML_GENERATION_4741):
            self._submit_4900(batch)
        retry = self._retry_4997(chain)
        entry = self._pay_4741(chain["invoice"].name, 25)
        self._assert_staff_told_4997(retry, entry, batch)

    def test_a_draft_with_a_file_holds_the_invoice_also_after_its_date(self):
        """With only a message number the batch counts as one with a file, as everywhere else (#4741)."""
        for only_number in (False, True):
            with self.subTest(only_number=only_number):
                chain, batch = self._with_file_4900(f"ErrDraftFile{int(only_number)}")
                values = {"batch_date": add_days(today(), -3)}
                if only_number:
                    values.update({"sepa_file_generated": 0, "sepa_file": None})
                frappe.db.set_value("Direct Debit Batch", batch, values)
                self.assertTrue(frappe.db.get_value("Direct Debit Batch", batch, "sepa_message_id"))
                retry = self._retry_4997(chain)
                entry = self._pay_4741(chain["invoice"].name, 25)
                self._assert_staff_told_4997(retry, entry, batch)

    def test_a_batch_with_a_file_holds_the_invoice_also_after_it_was_cancelled_or_rolled_back(self):
        """Cancelling it in the app does not take the file back from the bank."""
        ways = {
            "cancelled": lambda batch: frappe.get_doc("Direct Debit Batch", batch).cancel(),
            "rolled back": self._roll_back_4997,
        }
        for number, (way, undo) in enumerate(ways.items()):
            with self.subTest(way=way):
                chain, batch = self._submitted_with_file_4997(f"ErrUndone{number}")
                undo(batch)
                retry = self._retry_4997(chain)
                entry = self._pay_4741(chain["invoice"].name, 25)
                self._assert_staff_told_4997(retry, entry, batch)

    # ------------------------------------------------------------------ unchanged

    def test_the_other_open_statuses_are_resolved_as_before(self):
        chain, _batch = self._submitted_with_file_4997("ErrOthers")
        retries = [self._retry_4997(chain, status) for status in ("Scheduled", "Pending", "Failed")]
        done = self._retry_4997(chain, "Escalated")
        self._pay_4741(chain["invoice"].name, 25)
        for retry in retries:
            self._assert_resolved_4997(retry)
        done.reload()
        self.assertEqual((done.status, done.last_error), ("Escalated", OLD_ERROR))

    def test_a_lock_error_while_the_batches_are_read_passes_on(self):
        chain, _batch = self._submitted_with_file_4997("ErrLock")
        self._retry_4997(chain)
        with driver_fault(1205, frames={"batches_that_may_also_collect"}, match="Direct Debit Batch") as fired:
            with self.assertRaises(frappe.QueryTimeoutError):
                self._pay_4741(chain["invoice"].name, 25)
        self.assertTrue(fired)
