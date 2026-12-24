"""The answer to an uploaded return file says what was done and what still needs work (#4789)."""

from unittest.mock import patch

import frappe
from frappe.utils import flt

from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.tests.sepa.test_pain002_matches_generator_4002 import status_report_4002
from verenigingen.tests.support.invoice_payments import receive_against_invoice
from verenigingen.verenigingen_payments.api import sepa_reconciliation as recon
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
)
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id

DONE_4789 = "The reversed returns are done. Do not upload the whole file again."
BY_HAND_4789 = "reverse the payment by hand"
MARK_FIRST_4789 = "mark the batch as processed first, and then upload these lines again"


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

    def _open_amount_4789(self, chain, invoice=None):
        name = invoice.name if invoice else chain["invoice"].name
        return flt(frappe.db.get_value("Sales Invoice", name, "outstanding_amount"), 2)

    def _stopped_after_the_reversal_4789(self, member_id):
        # Mock justified: fault injected after the payment was cancelled; no real input makes it raise.
        with patch.object(recon, "create_failed_payment_record", side_effect=RuntimeError("boom-4789")):
            return self._upload_4789((member_id, 15))

    def _logged_failure_4789(self, since):
        (logged,) = frappe.get_all(
            "Error Log", {"method": "SEPA Return Processing Failed", "creation": [">=", since]}, pluck="error"
        )
        return logged.split("Traceback")[0]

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

    def test_the_same_return_again_while_the_next_batch_is_open(self):
        """Without the doubt in the text, staff would reverse the debit of the next month."""
        self.expectErrorLog("SEPA Return Not Reversed")
        chain, member_id = self._collected_4789("UploadAgainOpen")
        self._upload_4789((member_id, 15))
        later = self._second_invoice_4741(chain, 15)
        batch = self._another_batch_4741(chain, 15, later.name)
        answer = self._upload_4789((member_id, 15))
        self.assertIn("Look at the bank which debit came back", answer["message"], answer)
        self.assertIn("unless that was done before", answer["message"])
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
        self.assertIn(f"line 2 ({member_id}). The other lines were handled.", answer["message"])
        self.assertIn("If the invoice is open, do not reverse it again", answer["message"])
        self.assertNotIn(DONE_4789, answer["message"])

        (entry,) = frappe.get_all(
            "Payment Entry", {"party": chain["invoice"].customer, "docstatus": 2}, pluck="name"
        )
        logged = self._logged_failure_4789(since)
        self.assertIn(f"Payment Entry {entry} was cancelled", logged)
        self.assertNotIn("NOT reversed", logged)

        # The comment on the member was never made, so the second upload may not say that all is done.
        again = self._upload_4789((member_id, 15))["message"]
        self.assertIn("check that the comment and the task for the follow-up are on the member", again)
        self.assertNotIn("it is done", again)
        self.assertFalse(
            frappe.db.exists(
                "Comment",
                {"reference_name": chain["member"].name, "content": ["like", "%SEPA Payment Failed%"]},
            )
        )

    def test_the_log_of_an_error_before_or_during_the_reversal(self):
        self.expectErrorLog("SEPA Return Processing Failed")
        _chain, member_id = self._collected_4789("UploadErrorLog")
        # Mocks justified: faults injected at two moments that no real input makes fail.
        for name, expected in (
            ("find_returned_debit", "was NOT reversed"),
            ("reverse_failed_sepa_payment", "may be reversed or not"),
        ):
            with self.subTest(name), patch.object(recon, name, side_effect=RuntimeError("boom-4789")):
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

    def test_a_long_list_is_cut_and_the_results_have_every_line(self):
        self.expectErrorLog("SEPA Return Not Matched")
        answer = self._upload_4789(*[(self._unknown_4789(), 99) for _ in range(25)])
        self.assertIn("line 21 (", answer["message"])
        self.assertNotIn("line 22 (", answer["message"])
        self.assertIn("and 5 more", answer["message"])
        self.assertIn("ask a system manager", answer["message"])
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
        self.assertIn("CSV file with the columns Member_ID, Amount, Return_Reason and Return_Code", message)
        self.assertTrue(self._upload_4789((member_id, 15))["success"])
        self.assertEqual(self._open_amount_4789(chain), 15.0)
