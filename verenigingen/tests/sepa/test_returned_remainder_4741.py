"""A bank return reverses the debit that came back, and no other (#4741)."""

import frappe
from frappe.utils import flt

from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.tests.sepa.test_pain002_matches_generator_4002 import status_report_4002
from verenigingen.tests.support.invoice_payments import receive_against_invoice
from verenigingen.verenigingen_payments.api.sepa_reconciliation import (
    process_individual_return,
    process_sepa_return_file,
)
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
)


class TestReturnOfARemainder4741(SecondDebitBase4741):
    """The bank returns 15.00: only the invoice whose collected row was 15.00 is reopened."""

    def _return_4741(self, chain, amount=15.0):
        return process_individual_return(
            {
                "member_reference": frappe.db.get_value("Member", chain["member"].name, "member_id"),
                "amount": amount,
                "return_reason": "Insufficient funds",
                "return_code": "AM04",
            }
        )

    def _second_invoice_4741(self, chain, total, paid=0):
        invoice = self.factory.create_test_sales_invoice(
            customer=chain["invoice"].customer, member=chain["member"].name, grand_total=total, submit=True
        )
        if paid:
            self._pay_4741(invoice.name, paid)
        return invoice

    def _collected_remainder_4741(self, first_name):
        chain = self._chain_4741(first_name, paid=10)
        batch = self._another_batch_4741(chain, 15)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        return chain, batch

    def _outstanding_4741(self, invoice_name):
        return flt(frappe.db.get_value("Sales Invoice", invoice_name, "outstanding_amount"), 2)

    def test_alone(self):
        chain, batch = self._collected_remainder_4741("ReturnAlone")
        result = self._return_4741(chain)
        self.assertEqual((result["status"], result.get("invoice")), ("processed", chain["invoice"].name))
        self.assertEqual(self._invoice_state_4741(chain), ("Partly Paid", 15.0))
        self.assertEqual(self._row_4741(batch.name, chain).status, "Failed")

    def test_a_decoy_paid_outside_direct_debit(self):
        chain, _batch = self._collected_remainder_4741("ReturnDecoy")
        decoy = self._second_invoice_4741(chain, 15, paid=15)
        result = self._return_4741(chain)
        self.assertEqual((result["status"], result.get("invoice")), ("processed", chain["invoice"].name))
        self.assertEqual(self._outstanding_4741(decoy.name), 0.0)

    def test_a_decoy_collected_by_direct_debit_is_ambiguous(self):
        chain, _batch = self._collected_remainder_4741("ReturnTwo")
        decoy = self._second_invoice_4741(chain, 15)
        self.assertEqual(mark_invoices_as_paid(self._another_batch_4741(chain, 15, decoy.name).name), 1)
        self._assert_ambiguous_4741(chain, decoy)

    def test_a_decoy_while_the_remainder_is_not_marked_paid_yet(self):
        """The bank answers before staff mark the batch: the only booked 15.00 is the wrong one."""
        chain = self._chain_4741("ReturnEarly", paid=10)
        self._another_batch_4741(chain, 15)
        decoy = self._second_invoice_4741(chain, 15)
        self.assertEqual(mark_invoices_as_paid(self._another_batch_4741(chain, 15, decoy.name).name), 1)
        self._assert_ambiguous_4741(chain, decoy, remainder=15.0)

    def _assert_ambiguous_4741(self, chain, decoy, remainder=0.0):
        self.expectErrorLog("SEPA Return Ambiguous")
        self.assertEqual(self._return_4741(chain)["status"], "ambiguous")
        self.assertEqual(self._outstanding_4741(decoy.name), 0.0)
        self.assertEqual(self._outstanding_4741(chain["invoice"].name), remainder)

    def test_an_invoice_debited_for_another_amount_is_not_the_fallback(self):
        """Total 15.00, but its file asked 10.00: a returned 15.00 cannot be this one."""
        chain = self._chain_4741("ReturnOther")
        other = self._second_invoice_4741(chain, 15, paid=5)
        self.assertEqual(mark_invoices_as_paid(self._another_batch_4741(chain, 10, other.name).name), 1)
        self.expectErrorLog("SEPA Return Not Matched")
        self.assertEqual(self._return_4741(chain)["status"], "not_found")
        self.assertEqual(self._outstanding_4741(other.name), 0.0)
        self.assertTrue(
            frappe.db.exists("Error Log", {"method": "SEPA Return Not Matched", "error": ["like", "%15.0%"]})
        )

    def test_only_the_debit_that_came_back_is_reversed(self):
        """Two direct debits on one invoice, 10.00 and then 15.00. Either one can come back."""
        for returned in (10.0, 15.0):
            with self.subTest(returned=returned):
                chain = self._chain_4741(f"ReturnOneOf{int(returned)}")
                first = self._another_batch_4741(chain, 10)
                entry = receive_against_invoice(self, chain["invoice"].name, 10, "SEPA Direct Debit")[1]
                # Shortcut: mark-paid books the whole outstanding, so the 10.00 is stamped by hand.
                frappe.db.set_value("Payment Entry", entry.name, "reference_no", first.name)
                frappe.db.set_value(
                    "Direct Debit Batch Invoice", first.invoices[0].name, "status", "Successful"
                )
                second = self._another_batch_4741(chain, 15)
                self.assertEqual(mark_invoices_as_paid(second.name), 1)

                self.assertEqual(self._return_4741(chain, returned)["status"], "processed")
                self.assertEqual(self._booked_4741(first.name, chain), [] if returned == 10 else [10.0])
                self.assertEqual(self._booked_4741(second.name, chain), [] if returned == 15 else [15.0])
                self.assertEqual(self._invoice_state_4741(chain), ("Partly Paid", returned))
                statuses = [self._row_4741(b.name, chain).status for b in (first, second)]
                self.assertEqual(
                    statuses, ["Failed", "Successful"] if returned == 10 else ["Successful", "Failed"]
                )

    def test_the_same_return_twice_reverses_no_other_invoice(self):
        chain, _batch = self._collected_remainder_4741("ReturnTwice")
        self.assertEqual(self._return_4741(chain)["status"], "processed")
        other = self._second_invoice_4741(chain, 15)
        receive_against_invoice(self, other.name, 15, "SEPA Direct Debit")
        self.expectErrorLog("SEPA Return Not Matched")
        self.assertEqual(self._return_4741(chain)["status"], "not_found")
        self.assertEqual(self._outstanding_4741(other.name), 0.0)

    def test_a_transfer_after_staff_undid_the_batchs_entry_stands(self):
        """The batch's own entry is known, so another entry of 15.00 is not it."""
        for undo in (self._cancel_entry_4741, self._unreconcile_entry_4741):
            with self.subTest(undo=undo.__name__):
                chain, batch, transfer = self._collected_by_hand_instead_4741(
                    "ReturnHand", "reference_no", undo
                )
                self._assert_refused_4741(chain, 15.0, transfer)
                self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))
                self.assertEqual(self._row_4741(batch.name, chain).status, "Successful")

    def test_two_entries_that_can_be_the_returned_debit(self):
        chain = self._chain_4741("ReturnUnsure")
        batch = self._another_batch_4741(chain, 10)
        self._mark_collected_4741(batch)
        entries = [self._bank_made_entry_4741(chain, 10) for _ in range(2)]
        self._assert_refused_4741(chain, 10.0, *entries)

    def test_one_invoice_debited_twice_for_the_same_amount(self):
        """Each batch has its own entry, and the return does not say which debit came back."""
        chain = self._chain_4741("ReturnSame")
        entries = []
        for batch in [self._another_batch_4741(chain, 10) for _ in range(2)]:
            entry = self._bank_made_entry_4741(chain, 10)
            frappe.db.set_value("Payment Entry", entry.name, "custom_sepa_batch", batch.name)
            self._mark_collected_4741(batch)
            entries.append(entry)
        self._assert_refused_4741(chain, 10.0, *entries)

    def _assert_refused_4741(self, chain, amount, *entries):
        self.expectErrorLog("SEPA Return Ambiguous")
        since = frappe.utils.now()
        result = self._return_4741(chain, amount)
        self.assertEqual(result["status"], "ambiguous")
        (logged,) = frappe.get_all(
            "Error Log", {"method": "SEPA Return Ambiguous", "creation": [">=", since]}, pluck="error"
        )
        for entry in entries:
            self.assertIn(entry.name, result["action"])
            self.assertIn(entry.name, logged)
        self.assertEqual([self._docstatus_4741(entry.name) for entry in entries], [1] * len(entries))

    def test_an_xml_file_logs_only_what_was_not_accepted_by_its_end_to_end_id(self):
        self.expectErrorLog("SEPA Return Not Matched")
        since = frappe.utils.now()
        accepted, rejected = (f"INV-4741-{frappe.generate_hash(length=8)}" for _ in range(2))
        xml = status_report_4002(
            {"msg_id": "MSG-4741", "pmt_inf_id": "PMT-4741"}, rejected=[rejected], accepted=[accepted]
        )
        self.assertEqual(process_sepa_return_file(xml, "xml")["total_processed"], 2)
        (logged,) = frappe.get_all(
            "Error Log", {"method": "SEPA Return Not Matched", "creation": [">=", since]}, pluck="error"
        )
        self.assertIn(rejected, logged)
        self.assertIn("AM04", logged)
        self.assertIn("status RJCT", logged)
        self.assertIn("place this return by hand", logged)
        self.assertNotIn("None", logged)

    def test_a_pending_transaction_is_logged_but_not_as_a_return(self):
        self.expectErrorLog("SEPA Return Not Matched")
        since = frappe.utils.now()
        pending = f"INV-4741-{frappe.generate_hash(length=8)}"
        xml = status_report_4002({"msg_id": "MSG-4741", "pmt_inf_id": "PMT-4741"}, accepted=[pending])
        process_sepa_return_file(xml.replace("ACSP", "PDNG"), "xml")
        (logged,) = frappe.get_all(
            "Error Log", {"method": "SEPA Return Not Matched", "creation": [">=", since]}, pluck="error"
        )
        self.assertIn(pending, logged)
        self.assertIn("status PDNG", logged)
        self.assertNotIn("place this return by hand", logged)
        self.assertNotIn("SEPA return for", logged)
