"""The answer to an uploaded return file says what was done and what still needs work (#4789)."""

from unittest.mock import patch

import frappe
from frappe.handler import run_doc_method
from frappe.utils import flt
from rq.timeouts import JobTimeoutException

from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.tests.sepa.test_pain002_matches_generator_4002 import status_report_4002
from verenigingen.tests.sepa.test_partly_paid_direct_debit_4741 import XML_GENERATION_4741
from verenigingen.tests.support.invoice_payments import receive_against_invoice
from verenigingen.verenigingen_payments.api import sepa_reconciliation as recon
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
    process_batch,
)
from verenigingen.verenigingen_payments.services.batch_processing_service import batch_processing_service
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_NOT_IN_FILE_CODE, batch_is_submitted
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id

DONE_4789 = "The reversed returns are done. Do not upload the whole file again."
BY_HAND_4789 = "reverse the payment by hand"
MARK_FIRST_4789 = "mark the batch as processed first, and then upload these lines again"
OWN_PAYMENT_4789 = (
    "Then reverse only that debit's payment, never the member's own payment. If it has no payment here, or was "
    "already reversed, there is nothing to reverse."
)
MARK_BEFORE_4789 = (
    "look at the bank which debit came back. Mark its batch as processed first, if that was not done."
)
NOT_MARK_4789 = (
    "Do not mark a batch as processed if a returned debit in it was already reversed: that books it again."
)
LEDGER_AGAIN_4789 = "After an earlier upload with an error, the treasurer or an administrator must check the ledger."
NO_BUTTON_4789 = (
    'Not sure, or no button "Mark as Processed" (the batch must then be set to submitted)? Ask a system '
    "administrator."
)


class TestReturnUploadAnswer4789(SecondDebitBase4741):
    def _collected_4789(self, first_name):
        """A member with one collected direct debit of 15.00. Returns (chain, member number)."""
        chain = self._chain_4741(first_name, paid=10)
        self.assertEqual(mark_invoices_as_paid(self._another_batch_4741(chain, 15).name), 1)
        return chain, frappe.db.get_value("Member", chain["member"].name, "member_id")

    def _upload_4789(self, *rows):
        lines = ["Member_ID,Amount,Return_Reason,Return_Code"]
        lines += [f"{row[0]},{row[1]},Insufficient funds,AM04" if row else "" for row in rows]
        return recon.process_sepa_return_file("\n".join(lines) + "\n", "csv")

    def _unknown_4789(self):
        return f"NOBODY-{frappe.generate_hash(length=8)}"

    def _in_open_batch_4789(self, first_name):
        """A member whose debit of 15.00 is in a batch that is not marked yet. (chain, batch, number)."""
        chain = self._chain_4741(first_name, paid=10)
        batch = self._another_batch_4741(chain, 15)
        return chain, batch, frappe.db.get_value("Member", chain["member"].name, "member_id")

    def _open_batch_of_two_4789(self, first_name, booked=True):
        """One batch, not marked yet, with a debit of 15.00 and one of 21.00, which the bank matcher booked."""
        chain = self._chain_4741(first_name, paid=10)
        other = self._second_invoice_4741(chain, 21)
        batch = self._another_batch_4741(chain, 15, submit=False)
        row = batch.invoices[0].as_dict()
        fields = ("member", "member_name", "membership", "currency", "iban", "mandate_reference", "sequence_type")
        batch.append("invoices", {**{f: row[f] for f in fields}, "invoice": other.name, "amount": 21})
        batch.save()
        with patch(XML_GENERATION_4741):
            batch.submit()
        batch.db_set("sepa_file_generated", 1)
        entry = receive_against_invoice(self, other.name, 21, "SEPA Direct Debit")[1] if booked else None
        return chain, other, batch, entry, frappe.db.get_value("Member", chain["member"].name, "member_id")

    def _follow_ups_4789(self, chain):
        return frappe.db.count(
            "Comment", {"reference_name": chain["member"].name, "content": ["like", "%SEPA Payment Failed%"]}
        )

    def _open_amount_4789(self, chain, invoice=None):
        name = invoice.name if invoice else chain["invoice"].name
        return flt(frappe.db.get_value("Sales Invoice", name, "outstanding_amount"), 2)

    def _store_then_fail_4789(self, *args):
        """Since #4887 a line that fails is undone, unless a step of it stored its changes."""
        self.expectErrorLog("Savepoint rollback skipped")
        self._create_stored_rows_4887()
        raise RuntimeError("boom-4789")

    def _stopped_after_the_reversal_4789(self, member_id):
        # Mock justified: fault injected after the payment was cancelled; no real input makes it raise.
        with patch.object(recon, "create_failed_payment_record", side_effect=self._store_then_fail_4789):
            return self._upload_4789((member_id, 15))

    def _logged_failure_4789(self, since):
        (logged,) = frappe.get_all(
            "Error Log", {"method": "SEPA Return Processing Failed", "creation": [">=", since]}, pluck="error"
        )
        return logged.split("Traceback")[0]

    def _in_this_order_4789(self, message, *texts):
        for text in texts:
            self.assertIn(text, message)
        places = [message.index(text) for text in texts]
        self.assertEqual(places, sorted(places), message)

    def test_one_reversed_and_one_not_found(self):
        self.expectErrorLog("SEPA Return Not Matched")
        chain, member_id = self._collected_4789("UploadMixed")
        unknown = self._unknown_4789()
        answer = self._upload_4789((member_id, 15), (unknown, 99))
        self.assertEqual(self._open_amount_4789(chain), 15.0)
        self.assertFalse(answer["success"])
        self.assertIn(
            "Returns in the file: 2. Reversed: 1. Refused: 0. Not found: 1.", answer["message"], answer
        )
        self.assertIn(DONE_4789, answer["message"])
        self.assertIn(f"line 3 ({unknown})", answer["message"])
        self.assertIn(BY_HAND_4789, answer["message"])
        self.assertNotIn("line 2", answer["message"])

    def test_only_not_found_names_the_real_lines_of_the_file(self):
        self.expectErrorLog("SEPA Return Not Matched")
        first, second = self._unknown_4789(), self._unknown_4789()
        answer = self._upload_4789((first, 99), None, (second, 99))
        self.assertIn(
            "Returns in the file: 2. Reversed: 0. Refused: 0. Not found: 2.", answer["message"], answer
        )
        self.assertIn(f"line 2 ({first}), line 4 ({second})", answer["message"])
        self.assertNotIn(DONE_4789, answer["message"])

    def test_one_reversed_and_two_refused(self):
        self.expectErrorLog("SEPA Return Not Reversed")
        self.expectErrorLog("SEPA Return Ambiguous")
        chain, member_id = self._collected_4789("UploadRefused")
        # Paid by bank transfer, so there is no direct debit to reverse.
        self._second_invoice_4741(chain, 21, paid=21)
        for _ in range(2):
            twin = self._second_invoice_4741(chain, 33)
            receive_against_invoice(self, twin.name, 33, "SEPA Direct Debit")
        answer = self._upload_4789((member_id, 21), (member_id, 15), (member_id, 33))
        self.assertEqual(answer["status_counts"], {"not_reversed": 1, "processed": 1, "ambiguous": 1})
        self.assertEqual(self._open_amount_4789(chain), 15.0)
        self.assertIn(
            "Returns in the file: 3. Reversed: 1. Refused: 2. Not found: 0.", answer["message"], answer
        )
        self.assertIn(DONE_4789, answer["message"])
        self.assertIn(f"no direct debit payment to reverse: line 2 ({member_id}).", answer["message"])
        self.assertIn(f"not certain which payment came back: line 4 ({member_id}).", answer["message"])

    def test_every_return_that_staff_must_judge_warns_for_the_own_payment(self):
        for title in ("Ambiguous", "Not Matched"):
            self.expectErrorLog(f"SEPA Return {title}")
        chain, member_id = self._collected_4789("UploadJudge")
        for _ in range(2):
            twin = self._second_invoice_4741(chain, 33)
            receive_against_invoice(self, twin.name, 33, "SEPA Direct Debit")
        self.assertTrue(self._upload_4789((member_id, 15))["success"])
        rejected = self._xml_4789((f"INV-{self._unknown_4789()}", "RJCT"))
        answers = {
            "ambiguous": self._upload_4789((member_id, 33)),
            "already returned": self._upload_4789((member_id, 15)),
            "not found": self._upload_4789((self._unknown_4789(), 99)),
            "rejected": recon.process_sepa_return_file(rejected, "xml"),
        }
        for case, answer in answers.items():
            with self.subTest(case):
                by_hand = BY_HAND_4789[1:]  # one of the texts starts with a capital
                self._in_this_order_4789(
                    answer["message"], NOT_MARK_4789, MARK_BEFORE_4789, OWN_PAYMENT_4789, by_hand
                )

    def test_the_same_file_again_does_not_ask_to_reverse_it_again(self):
        self.expectErrorLog("SEPA Return Not Matched")
        _chain, member_id = self._collected_4789("UploadTwice")
        self.assertTrue(self._upload_4789((member_id, 15))["success"])
        again = self._upload_4789((member_id, 15))
        self.assertEqual(again["status_counts"], {"not_found": 1})
        self.assertIn("Reversed: 0. Refused: 0. Not found: 1.", again["message"], again)
        self.assertIn(f"already marked as returned: line 2 ({member_id}).", again["message"])
        self.assertIn("If it is the same return, do not reverse it again", again["message"])

    def test_a_different_return_of_the_same_amount_is_reversed_by_hand(self):
        self.expectErrorLog("SEPA Return Not Matched")
        chain, member_id = self._collected_4789("UploadNextMonth")
        self._upload_4789((member_id, 15))
        # A direct debit that no batch in the app knows.
        later = self._second_invoice_4741(chain, 15)
        entry = receive_against_invoice(self, later.name, 15, "SEPA Direct Debit")[1]
        message = self._upload_4789((member_id, 15))["message"]
        self.assertIn(f"If it is a different return, for example of the next month, {BY_HAND_4789}", message)
        self._cancel_entry_4741(entry.name)
        self.assertEqual(self._open_amount_4789(chain, later), 15.0)

    def test_a_return_before_its_batch_is_marked_as_processed(self):
        self.expectErrorLog("SEPA Return Not Reversed")
        chain = self._chain_4741("UploadEarly", paid=10)
        batch = self._another_batch_4741(chain, 15)
        member_id = frappe.db.get_value("Member", chain["member"].name, "member_id")
        early = self._upload_4789((member_id, 15))
        self.assertIn("Refused: 1.", early["message"], early)
        self.assertIn(
            f"not marked as processed yet: line 2 ({member_id}), {batch.name}.", early["message"], early
        )
        self.assertIn(MARK_FIRST_4789, early["message"])
        self.assertIn(NO_BUTTON_4789, early["message"])
        for misleading in ("before; if", "processed before", "no direct debit payment", BY_HAND_4789):
            self.assertNotIn(misleading, early["message"])

        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertEqual(self._open_amount_4789(chain), 0.0)
        self.assertTrue(self._upload_4789((member_id, 15))["success"])
        self.assertEqual(self._open_amount_4789(chain), 15.0)

    def test_a_batch_that_was_cancelled_cannot_be_marked_as_processed_first(self):
        self.expectErrorLog("SEPA Return Not Reversed")
        chain = self._chain_4741("UploadCancelled", paid=10)
        batch = self._another_batch_4741(chain, 15)
        frappe.get_doc("Direct Debit Batch", batch.name).cancel()
        member_id = frappe.db.get_value("Member", chain["member"].name, "member_id")
        message = self._upload_4789((member_id, 15))["message"]
        self.assertIn("If the invoice is open, there is nothing left to reverse", message)
        self.assertNotIn(MARK_FIRST_4789, message)

    def test_a_return_that_fits_a_collected_debit_and_an_open_batch(self):
        """Marking the open batch is right only if the bank returned that debit."""
        self.expectErrorLog("SEPA Return Ambiguous")
        chain, member_id = self._collected_4789("UploadTwoDebits")
        later = self._second_invoice_4741(chain, 15)
        batch = self._another_batch_4741(chain, 15, later.name)
        answer = self._upload_4789((member_id, 15))
        self.assertEqual(answer["status_counts"], {"ambiguous": 1})
        self.assertIn("Look at the bank which debit came back", answer["message"], answer)
        self.assertIn(f"line 2 ({member_id}), {batch.name}.", answer["message"])
        self.assertIn("If it is the debit in that batch", answer["message"])
        self.assertNotIn(MARK_FIRST_4789, answer["message"])

        # It is the debit in that batch: mark it, upload the line again, and do what that answer says.
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        again = self._upload_4789((member_id, 15))["message"]
        self.assertIn("not certain which payment came back: line 2 (", again)
        self._in_this_order_4789(again, MARK_BEFORE_4789, OWN_PAYMENT_4789, "Reverse the payment by hand")
        (entry,) = frappe.get_all("Payment Entry", {"reference_no": batch.name, "docstatus": 1}, pluck="name")
        self._cancel_entry_4741(entry)
        self.assertEqual(self._open_amount_4789(chain, later), 15.0)
        self.assertEqual(self._open_amount_4789(chain), 0.0)

    def test_the_other_debit_came_back_and_not_the_one_in_the_open_batch(self):
        self.expectErrorLog("SEPA Return Ambiguous")
        chain, member_id = self._collected_4789("UploadOtherDebit")
        (entry,) = frappe.get_all(
            "Payment Entry",
            {"party": chain["invoice"].customer, "docstatus": 1, "mode_of_payment": "SEPA Direct Debit"},
            pluck="name",
        )
        later = self._second_invoice_4741(chain, 15)
        batch = self._another_batch_4741(chain, 15, later.name)
        message = self._upload_4789((member_id, 15))["message"]
        self.assertIn("If it is another debit, reverse the payment by hand", message)
        self.assertIn(OWN_PAYMENT_4789, message)
        self._cancel_entry_4741(entry)
        # The debit in the open batch did not come back, so that batch is marked as always.
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertEqual(self._open_amount_4789(chain), 15.0)
        self.assertEqual(self._open_amount_4789(chain, later), 0.0)

    def test_a_rolled_back_batch_cannot_be_marked_and_is_not_offered(self):
        self.expectErrorLog("SEPA Return Not Reversed")
        self.expectErrorLog("SEPA Direct Debit Payment Error")
        chain, batch, member_id = self._in_open_batch_4789("UploadRolledBack")
        self._rollback_4741(batch.name)
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", batch.name, "status"), "Rolled Back")
        self.assertEqual(self._row_4741(batch.name, chain).status, "Pending")
        with self.assertRaises(frappe.ValidationError):
            mark_invoices_as_paid(batch.name)
        message = self._upload_4789((member_id, 15))["message"]
        self.assertNotIn(batch.name, message)
        self.assertIn("If the invoice is open, there is nothing left to reverse", message)
        self.assertEqual(self._open_amount_4789(chain), 15.0)

    def test_an_open_batch_for_another_amount_is_not_the_debit_that_came_back(self):
        """Marking it would book a payment that no return can undo."""
        self.expectErrorLog("SEPA Return Not Reversed")
        chain, cancelled, member_id = self._in_open_batch_4789("UploadOtherAmount")
        frappe.get_doc("Direct Debit Batch", cancelled.name).cancel()
        self._pay_4741(chain["invoice"].name, 5)
        batch = self._another_batch_4741(chain, 10)
        answer = self._upload_4789((member_id, 15))
        self.assertEqual(answer["status_counts"], {"not_reversed": 1})
        self.assertNotIn(batch.name, answer["message"])
        self.assertIn("If the invoice is open, there is nothing left to reverse", answer["message"])
        self.assertEqual(self._open_amount_4789(chain), 10.0)

    def test_an_invoice_that_the_member_paid_does_not_ask_to_mark_the_batch(self):
        self.expectErrorLog("SEPA Return Not Reversed")
        chain, batch, member_id = self._in_open_batch_4789("UploadTransfer")
        transfer = self._pay_4741(chain["invoice"].name, 15)
        message = self._upload_4789((member_id, 15))["message"]
        self.assertNotIn(batch.name, message)
        self.assertNotIn(MARK_FIRST_4789, message)
        self.assertIn(OWN_PAYMENT_4789, message)
        self.assertIn(MARK_BEFORE_4789, message)
        # Nothing to do, and nothing was done: the member paid, and the debit was never booked.
        self.assertEqual(self._docstatus_4741(transfer.name), 1)
        self.assertEqual(self._open_amount_4789(chain), 0.0)
        self.assertEqual(self._row_4741(batch.name, chain).status, "Pending")

    def test_a_debit_that_the_bank_matcher_booked_is_reversed_by_hand(self):
        self.expectErrorLog("SEPA Return Not Reversed")
        chain, batch, member_id = self._in_open_batch_4789("UploadMatcher")
        entry = self._bank_made_entry_4741(chain, 15)
        message = self._upload_4789((member_id, 15))["message"]
        self.assertNotIn(batch.name, message)
        self.assertIn(f"If it is paid, {BY_HAND_4789}", message)
        self.assertIn(MARK_BEFORE_4789, message)
        self._cancel_entry_4741(entry.name)
        self.assertEqual(self._open_amount_4789(chain), 15.0)

    def test_a_part_payment_after_the_batch_leaves_the_rest_to_mark_and_reverse(self):
        self.expectErrorLog("SEPA Return Not Reversed")
        self.expectErrorLog("SEPA Batch - Debited And Booked Amounts Differ")
        chain, batch, member_id = self._in_open_batch_4789("UploadPartLater")
        transfer = self._pay_4741(chain["invoice"].name, 5)
        message = self._upload_4789((member_id, 15))["message"]
        self.assertIn(f"{batch.name}.", message)
        self.assertIn(MARK_FIRST_4789, message)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertTrue(self._upload_4789((member_id, 15))["success"])
        self.assertEqual(self._open_amount_4789(chain), 10.0)
        self.assertEqual(self._docstatus_4741(transfer.name), 1)

    def test_a_batch_with_a_returned_debit_is_not_offered(self):
        """Marking it books the returned debit again (#4717). That line comes later in the same file."""
        self.expectErrorLog("SEPA Return Not Reversed")
        chain, other, batch, entry, member_id = self._open_batch_of_two_4789("UploadHalfBooked")
        batch_processing_service.record_collected_by_bank_reconciliation(batch.invoices[1], entry.name)
        answer = self._upload_4789((member_id, 15), (member_id, 21))
        self.assertEqual(answer["status_counts"], {"not_reversed": 1, "processed": 1})
        self.assertNotIn(batch.name, answer["message"])
        self.assertNotIn(MARK_FIRST_4789, answer["message"])
        self.assertIn(MARK_BEFORE_4789, answer["message"])
        self.assertEqual(self._open_amount_4789(chain), 15.0)
        self.assertEqual(self._open_amount_4789(chain, other), 21.0)

    def test_a_failed_row_that_did_not_come_back_does_not_stop_the_batch(self):
        """Here the row was left out of the file: marking skips it."""
        self.expectErrorLog("SEPA Return Not Reversed")
        chain, other, batch, _entry, member_id = self._open_batch_of_two_4789("UploadLeftOut", booked=False)
        # Shortcut: what the generator writes on a row that it leaves out.
        batch.invoices[1].db_set({"status": "Failed", "result_code": ROW_NOT_IN_FILE_CODE})
        message = self._upload_4789((member_id, 15))["message"]
        self.assertIn(f"not marked as processed yet: line 2 ({member_id}), {batch.name}.", message)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertTrue(self._upload_4789((member_id, 15))["success"])
        self.assertEqual(self._open_amount_4789(chain), 15.0)
        self.assertEqual(self._open_amount_4789(chain, other), 21.0)

    def test_the_collected_debits_of_a_batch_are_marked_before_the_returned_one_is_reversed(self):
        """Only the debit that the bank matcher booked came back. The other one was collected."""
        self.expectErrorLog("SEPA Return Not Reversed")
        self.expectErrorLog("SEPA Direct Debit Payment Error")
        chain, other, batch, entry, member_id = self._open_batch_of_two_4789("UploadCollected")
        message = self._upload_4789((member_id, 21))["message"]
        self.assertNotIn(batch.name, message)
        self._in_this_order_4789(message, NOT_MARK_4789, MARK_BEFORE_4789, OWN_PAYMENT_4789, BY_HAND_4789)
        self.assertIn(NO_BUTTON_4789, message)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self._cancel_entry_4741(entry.name)
        self.assertEqual(self._open_amount_4789(chain), 0.0)
        self.assertEqual(self._open_amount_4789(chain, other), 21.0)
        booked = frappe.get_all("Payment Entry", {"reference_no": batch.name, "docstatus": 1}, pluck="paid_amount")
        self.assertEqual(booked, [15.0])

    def test_a_batch_is_not_marked_after_a_returned_debit_of_it_was_reversed_by_hand(self):
        """The app cannot see that the reversed debit came back, so it still offers the batch."""
        self.expectErrorLog("SEPA Return Not Reversed")
        chain, other, batch, entry, member_id = self._open_batch_of_two_4789("UploadWrongOrder")
        self._cancel_entry_4741(entry.name)
        message = self._upload_4789((member_id, 15))["message"]
        self.assertIn(batch.name, message)
        self._in_this_order_4789(message, NOT_MARK_4789, MARK_FIRST_4789)
        # Staff stop there, and the books are right: neither debit is paid.
        self.assertEqual(self._open_amount_4789(chain), 15.0)
        self.assertEqual(self._open_amount_4789(chain, other), 21.0)

    def test_the_button_submit_to_bank_does_not_help_and_the_server_step_does(self):
        """What the text says about a batch without the button "Mark as Processed" (#1207)."""
        self.expectErrorLog("SEPA Return Not Reversed")
        statuses = ("Generated", "Partially Processed", "Failed", "Partially Failed", "Partially Collected")
        for status in statuses:
            with self.subTest(status):
                chain, batch, member_id = self._in_open_batch_4789(f"Upload{status.replace(' ', '')}")
                batch.db_set("status", status)  # shortcut: only the status matters for the button
                self.assertIn(batch.name, self._upload_4789((member_id, 15))["message"])
                with self.assertRaises(frappe.PermissionError):
                    run_doc_method("process_batch", docs=batch.reload().as_json())
                self.assertTrue(process_batch(batch.name))
                batch.reload()
                self.assertTrue(batch_is_submitted(batch))  # what the form asks before it shows the button
                self.assertEqual(mark_invoices_as_paid(batch.name), 1)
                self.assertTrue(self._upload_4789((member_id, 15))["success"])
                self.assertEqual(self._open_amount_4789(chain), 15.0)

    def test_a_batch_is_marked_before_a_payment_of_it_is_reversed_by_hand(self):
        """The other way around, marking would book the reversed payment again."""
        self.expectErrorLog("SEPA Return Not Reversed")
        self.expectErrorLog("SEPA Direct Debit Payment Error")
        chain, other, batch, entry, member_id = self._open_batch_of_two_4789("UploadOrder")
        message = self._upload_4789((member_id, 15), (member_id, 21))["message"]
        self.assertIn(f"not marked as processed yet: line 2 ({member_id}), {batch.name}.", message)
        self.assertIn(f"no direct debit payment to reverse: line 3 ({member_id}).", message)
        self.assertIn(MARK_BEFORE_4789, message)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertTrue(self._upload_4789((member_id, 15))["success"])
        self._cancel_entry_4741(entry.name)
        self.assertEqual(self._open_amount_4789(chain), 15.0)
        self.assertEqual(self._open_amount_4789(chain, other), 21.0)

    def test_the_same_return_again_while_the_next_batch_is_open(self):
        """Without the doubt in the text, staff would reverse the debit of the next month."""
        self.expectErrorLog("SEPA Return Not Reversed")
        chain, member_id = self._collected_4789("UploadAgainOpen")
        self._upload_4789((member_id, 15))
        later = self._second_invoice_4741(chain, 15)
        batch = self._another_batch_4741(chain, 15, later.name)
        answer = self._upload_4789((member_id, 15))
        self.assertIn("Look at the bank which debit came back", answer["message"], answer)
        self.assertIn("or was already reversed, there is nothing to reverse", answer["message"])
        self.assertNotIn(MARK_FIRST_4789, answer["message"])
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertTrue(self._upload_4789((member_id, 15))["success"])
        self.assertEqual(self._open_amount_4789(chain, later), 15.0)

    def test_a_wrong_amount_is_corrected_and_uploaded_again(self):
        self.expectErrorLog("SEPA Return Not Matched")
        chain, member_id = self._collected_4789("UploadTypo")
        message = self._upload_4789((member_id, 51))["message"]
        self.assertIn("Check the member number and the amount", message)
        self.assertNotIn("do not reverse it again", message)
        self.assertTrue(self._upload_4789((member_id, 15))["success"])
        self.assertEqual(self._open_amount_4789(chain), 15.0)

    def test_everything_reversed(self):
        _chain, member_id = self._collected_4789("UploadClean")
        answer = self._upload_4789((member_id, 15))
        self.assertTrue(answer["success"], answer)
        self.assertEqual(
            answer["message"],
            f"Returns in the file: 1. Reversed: 1. Refused: 0. Not found: 0. {DONE_4789}",
        )

    def test_an_error_after_the_reversal(self):
        self.expectErrorLog("SEPA Return Processing Failed")
        self.expectErrorLog("SEPA Return Not Matched")
        chain, member_id = self._collected_4789("UploadError")
        since = frappe.utils.now()
        answer = self._stopped_after_the_reversal_4789(member_id)
        self.assertEqual(answer["status_counts"], {"error": 1})
        self.assertEqual(self._open_amount_4789(chain), 15.0)
        self.assertIn("Reversed: 0. Refused: 0. Not found: 0. Stopped with an error: 1.", answer["message"])
        self.assertIn("Stopped with an error: 1. The other lines were handled.", answer["message"])
        self.assertIn("after the payment was cancelled", answer["message"])
        self.assertIn("Do not reverse them again", answer["message"])
        for wrong in (DONE_4789, "pload only these lines again", "by hand"):
            self.assertNotIn(wrong, answer["message"])

        (entry,) = frappe.get_all(
            "Payment Entry", {"party": chain["invoice"].customer, "docstatus": 2}, pluck="name"
        )
        logged = self._logged_failure_4789(since)
        self.assertIn(f"Payment Entry {entry} was cancelled, unless the whole upload failed afterwards", logged)
        self.assertNotIn("NOT reversed", logged)

        # The comment on the member was never made, so the second upload may not say that all is done.
        again = self._upload_4789((member_id, 15))["message"]
        self.assertIn("check that the comment and the task for the follow-up are on the member", again)
        self.assertNotIn("it is done", again)
        self.assertEqual(self._follow_ups_4789(chain), 0)

    def test_the_log_stays_true_when_the_whole_upload_fails_after_it(self):
        """The Error Log keeps its row when a lock error on a later line undoes the reversal."""
        chain, member_id = self._collected_4789("UploadUndone")
        since = frappe.utils.now()
        first = recon.find_returned_debit(chain["invoice"].customer, 15)
        # Mocks justified: a deadlock on the second line, after the first one was cancelled.
        stop_after_cancel = patch.object(
            recon, "create_failed_payment_record", side_effect=self._store_then_fail_4789
        )
        deadlock = patch.object(recon, "find_returned_debit", side_effect=[first, frappe.QueryDeadlockError])
        with stop_after_cancel, deadlock, self.assertErrorLog("SEPA Return Processing Failed"):
            with self.assertRaises(frappe.QueryDeadlockError):
                self._upload_4789((member_id, 15), (member_id, 15))
        self.assertIn("unless the whole upload failed afterwards", self._logged_failure_4789(since))

    def test_an_error_before_the_batch_is_marked_asks_for_the_line_again(self):
        """Reported as "do not reverse it again", the return was lost when the batch was marked later."""
        self.expectErrorLog("SEPA Return Processing Failed")
        self.expectErrorLog("SEPA Return Not Reversed")
        chain, batch, member_id = self._in_open_batch_4789("UploadErrorEarly")
        # Mock justified: no real input makes this query fail.
        with patch.object(recon, "find_returned_debit", side_effect=RuntimeError("boom-4789")):
            message = self._upload_4789((member_id, 15))["message"]
        self.assertIn(f"before a payment was cancelled: line 2 ({member_id}).", message)
        self.assertIn("upload only these lines again", message)
        self.assertNotIn("reverse", message)
        second = self._upload_4789((member_id, 15))["message"]
        self.assertIn(MARK_FIRST_4789, second)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertTrue(self._upload_4789((member_id, 15))["success"])
        self.assertEqual(self._open_amount_4789(chain), 15.0)
        self.assertEqual(self._follow_ups_4789(chain), 1)

    def _upload_with_a_failing_log_4789(self, member_id):
        real = frappe.log_error

        def fail_4789(*args, **kwargs):
            if kwargs.get("title") == "SEPA Return Not Reversed":
                raise RuntimeError("boom-4789")
            return real(*args, **kwargs)

        # Mock justified: the only step between finding the invoice and the answer.
        with patch.object(frappe, "log_error", side_effect=fail_4789):
            return self._upload_4789((member_id, 15))["message"]

    def test_an_error_names_the_batch_that_must_be_marked_first(self):
        self.expectErrorLog("SEPA Return Processing Failed")
        chain, batch, member_id = self._in_open_batch_4789("UploadErrorBatch")
        message = self._upload_with_a_failing_log_4789(member_id)
        self.assertIn(f"before a payment was cancelled: line 2 ({member_id}), {batch.name}.", message)
        self.assertIn("If a batch is named here, mark it as processed first", message)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertTrue(self._upload_4789((member_id, 15))["success"])
        self.assertEqual(self._open_amount_4789(chain), 15.0)

    def test_an_error_names_no_batch_when_it_can_be_the_same_return_again(self):
        """Marking the batch and uploading the line again would reverse the debit of the next month."""
        self.expectErrorLog("SEPA Return Processing Failed")
        chain, member_id = self._collected_4789("UploadErrorSame")
        self.assertTrue(self._upload_4789((member_id, 15))["success"])
        later = self._second_invoice_4741(chain, 15)
        batch = self._another_batch_4741(chain, 15, later.name)
        message = self._upload_with_a_failing_log_4789(member_id)
        self.assertIn(f"before a payment was cancelled: line 2 ({member_id}).", message)
        self.assertNotIn(batch.name, message)

    def test_an_error_during_the_reversal_says_to_look_first(self):
        self.expectErrorLog("SEPA Return Processing Failed")
        chain, member_id = self._collected_4789("UploadErrorDuring")
        real = recon.reverse_failed_sepa_payment

        def cancel_then_fail_4789(*args):
            real(*args)
            self._store_then_fail_4789()

        # Mocks justified: the same fault just before and just after the payment is cancelled.
        for fault, open_amount in ((self._store_then_fail_4789, 0.0), (cancel_then_fail_4789, 15.0)):
            with self.subTest(open_amount), patch.object(
                recon, "reverse_failed_sepa_payment", side_effect=fault
            ):
                message = self._upload_4789((member_id, 15))["message"]
                self.assertEqual(self._open_amount_4789(chain), open_amount)
                self.assertIn("while the payment was being cancelled", message)
                self.assertIn("Refused: 0. Not found: 0. Stopped with an error: 1.", message)
                self.assertIn("If the invoice is open, do not reverse it again", message)
                self.assertIn("If it is still paid, reverse the payment by hand", message)
                self.assertIn(MARK_BEFORE_4789, message)
                self.assertIn(OWN_PAYMENT_4789, message)

    def test_a_cancel_that_stopped_halfway_before_4887_asks_to_check_the_ledger(self):
        """The accounts were frozen, and the version before #4887 stored the half-finished cancellation."""
        self.expectErrorLog("SEPA Return Not Reversed")
        chain, member_id = self._collected_4789("UploadFrozen")
        (entry,) = frappe.get_all(
            "Payment Entry",
            {"party": chain["invoice"].customer, "docstatus": 1, "mode_of_payment": "SEPA Direct Debit"},
            ["name", "company", "posting_date"],
        )
        frappe.db.set_value("Company", entry.company, "accounts_frozen_till_date", entry.posting_date)
        try:
            with self.assertRaises(frappe.ValidationError):
                frappe.get_doc("Payment Entry", entry.name).cancel()
        finally:
            frappe.db.set_value("Company", entry.company, "accounts_frozen_till_date", None)
        self.assertEqual(self._docstatus_4741(entry.name), 2)
        self.assertEqual(self._open_amount_4789(chain), 15.0)
        self.assertTrue(frappe.db.exists("GL Entry", {"voucher_no": entry.name, "is_cancelled": 0}))
        answer = self._upload_4789((member_id, 15))
        self.assertEqual(answer["status_counts"], {"not_reversed": 1})
        self.assertIn(LEDGER_AGAIN_4789, answer["message"])

    def test_a_job_timeout_while_the_message_is_made_is_not_swallowed(self):
        _chain, member_id = self._collected_4789("UploadTimeout")
        # Mock justified: RQ raises this from a signal, at any moment.
        with patch.object(recon, "_return_file_message", side_effect=JobTimeoutException("boom-4789")):
            with self.assertRaises(JobTimeoutException):
                self._upload_4789((member_id, 15))

    def test_a_file_with_semicolons_is_told_to_use_commas(self):
        """Since #4720 such a file is refused as a whole, as an "error": no line was handled."""
        self.expectErrorLog("SEPA Return File Processing Failed")
        chain, member_id = self._collected_4789("UploadSemicolon")
        rows = f"Member_ID;Amount;Return_Reason;Return_Code\n{member_id};15.00;Insufficient funds;AM04\n"
        answer = recon.process_sepa_return_file(rows, "csv")
        self.assertNotIn("message", answer)
        self.assertIn("must be comma-separated", answer["error"])
        self.assertTrue(recon.process_sepa_return_file(rows.replace(";", ","), "csv")["success"])
        self.assertEqual(self._open_amount_4789(chain), 15.0)

    def test_lines_that_cannot_be_read_are_refused_next_to_a_reversed_one(self):
        """#4720 and #4770 refuse a line before anything is looked up; the counts include it."""
        chain, member_id = self._collected_4789("UploadUnreadable")
        answer = self._upload_4789((member_id, "15.000"), (member_id, 15), ("", 15))
        self.assertEqual(
            answer["status_counts"], {"invalid_amount": 1, "processed": 1, "missing_member": 1}, answer
        )
        self.assertFalse(answer["success"])
        self._in_this_order_4789(
            answer["message"],
            "Returns in the file: 3. Reversed: 1. Refused: 2. Not found: 0.",
            DONE_4789,
            "the amount could not be read: line 2:",
            "which member it belongs to: line 4:",
        )
        self.assertEqual([row["line"] for row in answer["processed_returns"]], [2, 3, 4])
        self.assertEqual(self._open_amount_4789(chain), 15.0)

    def test_the_log_of_an_error_before_or_during_the_reversal(self):
        self.expectErrorLog("SEPA Return Processing Failed")
        _chain, member_id = self._collected_4789("UploadErrorLog")
        # Mocks justified: faults injected at two moments that no real input makes fail.
        for name, fault, expected in (
            ("find_returned_debit", RuntimeError("boom-4789"), "was NOT reversed: boom-4789"),
            (
                "reverse_failed_sepa_payment",
                self._store_then_fail_4789,
                "and at their ledger entries, which can be left behind. It could not be undone, because",
            ),
        ):
            with self.subTest(name), patch.object(recon, name, side_effect=fault):
                since = frappe.utils.now()
                with self.assertErrorLog("SEPA Return Processing Failed"):
                    self._upload_4789((member_id, 15))
                self.assertIn(expected, self._logged_failure_4789(since))

    def test_a_message_that_cannot_be_made_does_not_hide_the_reversal(self):
        self.expectErrorLog("SEPA Return File Processing Failed")
        chain, member_id = self._collected_4789("UploadNoText")
        # Mock justified: stands for a broken translation.
        with patch.object(recon, "_return_file_message", side_effect=KeyError("boom-4789")):
            answer = self._upload_4789((member_id, 15))
        self.assertEqual(self._open_amount_4789(chain), 15.0)
        self.assertNotIn("error", answer)
        self.assertFalse(answer["success"])
        self.assertEqual(answer["status_counts"], {"processed": 1})
        self.assertIn("Lines in the file: 1. Reversed: 1. Not reversed: 0.", answer["message"])
        self.assertIn("Do not upload the whole file again.", answer["message"])

    def test_the_answer_has_no_internal_fields(self):
        self.expectErrorLog("SEPA Return Not Reversed")
        self.expectErrorLog("SEPA Return File Processing Failed")
        _chain, _batch, member_id = self._in_open_batch_4789("UploadInternal")
        # Mock justified: no real input makes this query fail.
        with patch.object(recon, "_batches_to_mark_first", side_effect=RuntimeError("boom-4789")):
            answer = self._upload_4789((member_id, 15), (member_id, 15))
        self.assertEqual(len(answer["processed_returns"]), 2)
        for result in answer["processed_returns"]:
            self.assertNotIn("invoices_to_mark", result)

    def test_a_long_list_is_cut_and_the_results_have_every_line(self):
        self.expectErrorLog("SEPA Return Not Matched")
        answer = self._upload_4789(*[(self._unknown_4789(), 99) for _ in range(25)])
        self.assertIn("line 21 (", answer["message"])
        self.assertNotIn("line 22 (", answer["message"])
        self.assertIn("and 5 more", answer["message"])
        self.assertIn("system administrator", answer["message"])
        self.assertEqual([r["line"] for r in answer["processed_returns"]], list(range(2, 27)))

    def test_a_file_without_returns(self):
        self.assertEqual(
            self._upload_4789().get("message"), "The file contains no returns. Nothing was changed."
        )

    def _xml_4789(self, *transactions):
        """A bank status report with one transaction per (EndToEndId, status)."""
        ids = {"msg_id": "MSG-4789", "pmt_inf_id": "PMT-4789"}
        xml = status_report_4002(ids, accepted=[e2e for e2e, _status in transactions])
        parts = xml.split("ACSP")
        return "".join(part + status for part, status in zip(parts, [t[1] for t in transactions] + [""]))

    def test_only_a_rejection_in_an_xml_file_asks_for_a_reversal(self):
        self.expectErrorLog("SEPA Return Not Matched")
        statuses = ("RJCT", "ACWC", " ACSP ", "ACTC", "PDNG", "RCVD", "PART", "")
        ids = [f"INV-4789-{frappe.generate_hash(length=8)}" for _ in statuses]
        since = frappe.utils.now()
        message = recon.process_sepa_return_file(self._xml_4789(*zip(ids, statuses)), "xml")["message"]
        self.assertIn("Returns in the file: 1. Reversed: 0. Refused: 0. Not found: 1.", message)
        self.assertIn(f"An XML file reverses nothing in this app: transaction 1 ({ids[0]}).", message)
        self.assertIn("Accepted by the bank, nothing to do: 3.", message)
        self.assertIn("The bank has not decided yet, nothing to do now: 2.", message)
        self.assertIn(
            f"not a rejection that this app knows: transaction 7 ({ids[6]}), transaction 8 ({ids[7]}).", message
        )
        for quiet in ids[1:6]:
            self.assertNotIn(quiet, message)
        logged = frappe.get_all(
            "Error Log", {"method": "SEPA Return Not Matched", "creation": [">=", since]}, pluck="error"
        )
        by_hand = [text for text in logged if "place this return by hand" in text]
        self.assertEqual(len(by_hand), 1)
        self.assertIn(ids[0], by_hand[0])
        self.assertEqual(len([text for text in logged if "Look at the bank" in text]), 2)

    def test_a_rejection_in_an_xml_file_is_reversed_by_the_csv_that_the_text_asks_for(self):
        self.expectErrorLog("SEPA Return Not Matched")
        chain, member_id = self._collected_4789("UploadXml")
        xml = self._xml_4789((build_end_to_end_id(chain["invoice"].name), "RJCT"))
        message = recon.process_sepa_return_file(xml, "xml")["message"]
        self.assertEqual(self._open_amount_4789(chain), 0.0)
        self.assertIn(
            "a CSV file, separated by commas, with the columns Member_ID, Amount (for example 15.00), "
            "Return_Reason and Return_Code",
            message,
        )
        self.assertTrue(self._upload_4789((member_id, "15.00"))["success"])
        self.assertEqual(self._open_amount_4789(chain), 15.0)
