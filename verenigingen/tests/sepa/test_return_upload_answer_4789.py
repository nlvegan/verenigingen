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

DONE_4789 = "The reversed returns are done. Do not upload the whole file again."
BY_HAND_4789 = "if not, reverse it by hand"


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

    def _open_amount_4789(self, chain):
        return flt(frappe.db.get_value("Sales Invoice", chain["invoice"].name, "outstanding_amount"), 2)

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
        self.assertIn(f"no direct debit payment that can be reversed: line 2 ({member_id}).", answer["message"])
        self.assertIn(f"not certain which payment came back: line 4 ({member_id}).", answer["message"])

    def test_the_same_file_again_does_not_ask_to_reverse_it_by_hand(self):
        self.expectErrorLog("SEPA Return Not Matched")
        _chain, member_id = self._collected_4789("UploadTwice")
        self.assertTrue(self._upload_4789((member_id, 15))["success"])
        again = self._upload_4789((member_id, 15))
        self.assertEqual(again["status_counts"], {"not_found": 1})
        self.assertIn("Reversed: 0. Refused: 0. Not found: 1.", again["message"], again)
        self.assertIn(f"already marked as returned: line 2 ({member_id}).", again["message"])
        self.assertIn("do not reverse it again", again["message"])
        self.assertNotIn(BY_HAND_4789, again["message"])

    def test_everything_reversed(self):
        _chain, member_id = self._collected_4789("UploadClean")
        answer = self._upload_4789((member_id, 15))
        self.assertTrue(answer["success"], answer)
        self.assertEqual(
            answer["message"],
            f"Returns in the file: 1. Reversed: 1. Refused: 0. Not found: 0. {DONE_4789}",
        )

    def test_an_error_after_the_reversal_does_not_say_that_nothing_happened(self):
        self.expectErrorLog("SEPA Return Processing Failed")
        chain, member_id = self._collected_4789("UploadError")
        # Mock justified: fault injected after the payment was cancelled; no real input makes it raise.
        with patch.object(recon, "create_failed_payment_record", side_effect=RuntimeError("boom-4789")):
            answer = self._upload_4789((member_id, 15))
        self.assertEqual(answer["status_counts"], {"error": 1})
        self.assertEqual(self._open_amount_4789(chain), 15.0)
        self.assertIn("Stopped with an error: 1.", answer["message"], answer)
        self.assertIn(f"line 2 ({member_id})", answer["message"])
        self.assertIn("may already be reversed", answer["message"])

    def test_a_file_without_returns(self):
        self.assertEqual(
            self._upload_4789().get("message"), "The file contains no returns. Nothing was changed."
        )

    def test_an_xml_file_counts_only_what_the_bank_refused_as_a_return(self):
        self.expectErrorLog("SEPA Return Not Matched")
        rejected, accepted, pending = (f"INV-4789-{frappe.generate_hash(length=8)}" for _ in range(3))
        xml = status_report_4002(
            {"msg_id": "MSG-4789", "pmt_inf_id": "PMT-4789"}, rejected=[rejected], accepted=[accepted, pending]
        )
        head, tail = xml.rsplit("ACSP", 1)
        message = recon.process_sepa_return_file(f"{head}PDNG{tail}", "xml").get("message", "")
        self.assertIn("Returns in the file: 1. Reversed: 0. Refused: 0. Not found: 1.", message)
        self.assertIn(f"transaction 1 ({rejected})", message)
        self.assertIn("Accepted by the bank, nothing to do: 1.", message)
        self.assertIn("The bank has not decided yet, nothing to do now: 1.", message)
        self.assertNotIn(accepted, message)
        self.assertNotIn(pending, message)
