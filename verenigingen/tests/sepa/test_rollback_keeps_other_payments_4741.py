"""Rolling back a batch cancels what that batch collected, and nothing else (#4741)."""

import frappe

from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.tests.support.invoice_payments import receive_against_invoice
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
)
from verenigingen.verenigingen_payments.utils.sepa_rollback_manager import initiate_sepa_batch_rollback


class TestRollbackLeavesTheOtherBatch4741(SecondDebitBase4741):
    def _rollback_4741(self, batch_name):
        result = initiate_sepa_batch_rollback(batch_name, "technical_error", "full_batch")
        for table in ("Compensation_Transaction", "Rollback_Audit", "Rollback_Operation"):
            self.addCleanup(
                frappe.db.sql,
                f"DELETE FROM `tabSEPA_{table}` WHERE operation_id = %s",
                (result.get("operation_id"),),
            )
        return result

    def _docstatus_4741(self, entry_name):
        return frappe.db.get_value("Payment Entry", entry_name, "docstatus")

    def _bank_made_entry_4741(self, chain, amount):
        """As the bank matcher books it: the bank's own reference, no batch, only the mode of payment."""
        return receive_against_invoice(self, chain["invoice"].name, amount, "SEPA Direct Debit")[1]

    def test_the_collection_of_a_row_this_batch_never_sent_stands(self):
        stale, control, batch, _first = self._left_out_4741()
        other = self._another_batch_4741(stale, 15)
        self.assertEqual(mark_invoices_as_paid(other.name), 1)
        self._assert_other_collection_stands_4741(stale, control, batch)
        self.assertEqual(self._booked_4741(other.name, stale), [15.0])

    def test_nor_is_one_the_bank_matcher_booked_for_the_other_batch(self):
        stale, control, batch, _first = self._left_out_4741()
        other = self._another_batch_4741(stale, 15)
        entry = self._bank_made_entry_4741(stale, 15)
        self._mark_collected_4741(other)
        self._assert_other_collection_stands_4741(stale, control, batch)
        self.assertEqual(self._docstatus_4741(entry.name), 1)

    def _assert_other_collection_stands_4741(self, stale, control, batch):
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        result = self._rollback_4741(batch.name)
        self.assertIs(result["success"], True, result)
        self.assertEqual(self._invoice_state_4741(stale), ("Paid", 0.0))
        self.assertEqual(self._row_4741(batch.name, stale).status, "Failed")
        self.assertEqual(self._invoice_state_4741(control), ("Unpaid", 25.0))
        compensated = frappe.db.sql_list(
            "SELECT original_invoice FROM `tabSEPA_Compensation_Transaction` WHERE operation_id = %s",
            (result["operation_id"],),
        )
        self.assertEqual(set(compensated), {control["invoice"].name})

    def _mark_collected_4741(self, batch):
        """Shortcut: the row status the bank reconciliation needs before it books an entry."""
        frappe.db.set_value("Direct Debit Batch Invoice", batch.invoices[0].name, "status", "Successful")

    def test_an_entry_the_bank_matcher_made_for_this_batch_is_cancelled(self):
        chain = self._chain_4741("RollbackBank", paid=10)
        batch = self._another_batch_4741(chain, 15)
        entry = self._bank_made_entry_4741(chain, 15)
        self._mark_collected_4741(batch)
        self.assertIs(self._rollback_4741(batch.name)["success"], True)
        self.assertEqual(self._docstatus_4741(entry.name), 2)
        self.assertEqual(self._invoice_state_4741(chain), ("Partly Paid", 15.0))

    def test_an_entry_that_names_another_batch_stands(self):
        """The invoice was in both files; batch B collected it and is not the one rolled back."""
        chain = self._chain_4741("RollbackTwo", paid=10)
        batch, other = self._another_batch_4741(chain, 15), self._another_batch_4741(chain, 15)
        self.assertEqual(mark_invoices_as_paid(other.name), 1)
        self.assertIs(self._rollback_4741(batch.name)["success"], True)
        self.assertEqual(self._booked_4741(other.name, chain), [15.0])
        self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))

    def test_an_entry_that_can_belong_to_either_batch_is_left_for_staff(self):
        chain = self._chain_4741("RollbackDoubt", paid=10)
        batch, other = self._another_batch_4741(chain, 15), self._another_batch_4741(chain, 15)
        entry = self._bank_made_entry_4741(chain, 15)
        for b in (batch, other):
            self._mark_collected_4741(b)
        result = self._rollback_4741(batch.name)
        self.assertIs(result["success"], False)
        self.assertIn(entry.name, frappe.as_json(result["rollback_details"]["errors"]))
        self.assertEqual(self._docstatus_4741(entry.name), 1)
        self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))

    def test_a_transfer_the_bank_matcher_booked_as_direct_debit_stands(self):
        """The matcher gives the member's own transfer the same mode of payment as a direct debit."""
        chain = self._chain_4741("RollbackMode")
        entry = self._bank_made_entry_4741(chain, 10)
        batch = self._another_batch_4741(chain, 15)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertIs(self._rollback_4741(batch.name)["success"], True)
        self.assertEqual(self._docstatus_4741(entry.name), 1)
        self.assertEqual(self._invoice_state_4741(chain), ("Partly Paid", 15.0))

    def test_a_paid_invoice_keeps_its_status_when_the_member_paid_it(self):
        chain = self._chain_4741("RollbackPaid")
        batch = self._another_batch_4741(chain, 25)
        self._pay_4741(chain["invoice"].name, 25)
        self.assertIs(self._rollback_4741(batch.name)["success"], True)
        self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))
