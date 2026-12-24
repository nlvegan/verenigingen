"""Rolling back a batch cancels what that batch collected, and nothing else (#4741)."""

import frappe

from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
)


class TestRollbackLeavesTheOtherBatch4741(SecondDebitBase4741):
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
        self.assertEqual(self._compensated_4741(result), {control["invoice"].name})

    def _compensated_4741(self, result):
        return set(
            frappe.db.sql_list(
                "SELECT original_invoice FROM `tabSEPA_Compensation_Transaction` WHERE operation_id = %s",
                (result["operation_id"],),
            )
        )

    def test_a_partial_rollback_skips_the_row_this_batch_never_sent(self):
        stale, control, batch, _first = self._left_out_4741()
        other = self._another_batch_4741(stale, 15)
        self.assertEqual(mark_invoices_as_paid(other.name), 1)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        names = [chain["invoice"].name for chain in (stale, control)]

        # Only the row that was never sent: nothing to roll back.
        refused = self._rollback_4741(batch.name, "partial_batch", names[0])
        self.assertIs(refused["success"], False)
        self.assertIn("must be specified", refused["error"])

        result = self._rollback_4741(batch.name, "partial_batch", ",".join(names))
        self.assertIs(result["success"], True, result)
        self.assertEqual(result["affected_invoices_count"], 1)
        self.assertEqual(self._compensated_4741(result), {names[1]})
        self.assertEqual(self._booked_4741(other.name, stale), [15.0])
        self.assertEqual(self._invoice_state_4741(control), ("Unpaid", 25.0))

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
        batch = self._another_batch_4741(chain, 15)
        with self._before_1222_4741():
            other = self._another_batch_4741(chain, 15)
        self.assertEqual(mark_invoices_as_paid(other.name), 1)
        self.assertIs(self._rollback_4741(batch.name)["success"], True)
        self.assertEqual(self._booked_4741(other.name, chain), [15.0])
        self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))

    def test_an_entry_that_can_belong_to_either_batch_is_left_for_staff(self):
        chain = self._chain_4741("RollbackDoubt", paid=10)
        batch = self._another_batch_4741(chain, 15)
        with self._before_1222_4741():
            other = self._another_batch_4741(chain, 15)
        entry = self._bank_made_entry_4741(chain, 15)
        for b in (batch, other):
            self._mark_collected_4741(b)
        self._assert_left_for_staff_4741(chain, batch, entry, ("Paid", 0.0))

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

    def test_a_transfer_after_staff_undid_the_batchs_entry_stands(self):
        """The batch's own entry is known, so another entry of 15.00 is not it."""
        for naming_field, undo in (
            ("reference_no", self._cancel_entry_4741),
            ("custom_sepa_batch", self._cancel_entry_4741),
            ("reference_no", self._unreconcile_entry_4741),
            ("custom_sepa_batch", self._unreconcile_entry_4741),
        ):
            with self.subTest(naming_field=naming_field, undo=undo.__name__):
                chain, batch, transfer = self._collected_by_hand_instead_4741(
                    "RollbackHand", naming_field, undo
                )
                self._assert_left_for_staff_4741(chain, batch, transfer, ("Paid", 0.0))

    def test_an_entry_that_staff_took_off_the_invoice_is_reported(self):
        """No transfer followed: the batch's money is still booked, as a credit of the customer."""
        chain = self._chain_4741("RollbackLoose", paid=10)
        batch = self._another_batch_4741(chain, 15)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        entry = frappe.get_last_doc("Payment Entry", {"reference_no": batch.name})
        self._unreconcile_entry_4741(entry.name)
        self._assert_left_for_staff_4741(chain, batch, entry, ("Partly Paid", 15.0))

    def test_an_entry_taken_off_a_row_that_is_not_collected_is_reported(self):
        """Booked by the bank reconciliation on a row that had failed (#2798), then taken off."""
        chain = self._chain_4741("RollbackLooseFailed", paid=10)
        batch = self._another_batch_4741(chain, 15)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        entry = frappe.get_last_doc("Payment Entry", {"reference_no": batch.name})
        self._unreconcile_entry_4741(entry.name)
        frappe.db.set_value(
            "Direct Debit Batch Invoice",
            batch.invoices[0].name,
            {"status": "Failed", "result_code": "RJCT"},
        )
        self._assert_left_for_staff_4741(chain, batch, entry, ("Partly Paid", 15.0))

    def test_an_entry_moved_to_an_invoice_of_another_batch_is_reported(self):
        """The entry pays an invoice that batch B collects; it is still the money of batch A."""
        chain = self._chain_4741("RollbackMoved", paid=10)
        batch = self._another_batch_4741(chain, 15)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        entry = frappe.get_last_doc("Payment Entry", {"reference_no": batch.name})
        self._unreconcile_entry_4741(entry.name)
        target = self.factory.create_test_sales_invoice(
            customer=chain["invoice"].customer, member=chain["member"].name, grand_total=15, submit=True
        )
        self._another_batch_4741(chain, 15, target.name)
        self._reconcile_entry_4741(entry.name, target.name)
        self._assert_left_for_staff_4741(chain, batch, entry, ("Partly Paid", 15.0))

    def _reconcile_entry_4741(self, entry_name, invoice_name):
        """ERPNext's Payment Reconciliation tool: the free entry goes to this invoice."""
        entry = frappe.get_doc("Payment Entry", entry_name)
        tool = frappe.new_doc("Payment Reconciliation")
        tool.update(
            {
                "company": entry.company,
                "party_type": entry.party_type,
                "party": entry.party,
                "receivable_payable_account": entry.paid_from,
            }
        )
        tool.get_unreconciled_entries()
        invoices = [i.as_dict() for i in tool.invoices if i.invoice_number == invoice_name]
        payments = [p.as_dict() for p in tool.payments if p.reference_name == entry_name]
        self.assertEqual((len(invoices), len(payments)), (1, 1))
        tool.allocate_entries({"invoices": invoices, "payments": payments})
        tool.reconcile()
        self.assertTrue(
            frappe.db.exists("Payment Entry Reference", {"parent": entry_name, "reference_name": invoice_name})
        )

    def test_an_entry_of_another_amount_is_left_for_staff(self):
        chain = self._chain_4741("RollbackAmount")
        entry = self._bank_made_entry_4741(chain, 10)
        batch = self._another_batch_4741(chain, 15)
        self._mark_collected_4741(batch)
        self._assert_left_for_staff_4741(chain, batch, entry, ("Partly Paid", 15.0))

    def _assert_left_for_staff_4741(self, chain, batch, entry, invoice_state):
        result = self._rollback_4741(batch.name)
        self.assertIs(result["success"], False)
        self.assertIn(entry.name, frappe.as_json(result["rollback_details"]["errors"]))
        self.assertEqual(self._docstatus_4741(entry.name), 1)
        self.assertEqual(self._invoice_state_4741(chain), invoice_state)

    def test_an_entry_that_names_the_batch_only_in_its_own_field(self):
        """As SEPA reconciliation books it. Both batches collected the invoice, so only the name tells."""
        chain = self._chain_4741("RollbackField", paid=10)
        batch = self._another_batch_4741(chain, 15)
        with self._before_1222_4741():
            other = self._another_batch_4741(chain, 15)
        entry = self._bank_made_entry_4741(chain, 15)
        frappe.db.set_value("Payment Entry", entry.name, "custom_sepa_batch", batch.name)
        for b in (batch, other):
            self._mark_collected_4741(b)
        self.assertIs(self._rollback_4741(other.name)["success"], True)
        self.assertEqual(self._docstatus_4741(entry.name), 1)
        self.assertIs(self._rollback_4741(batch.name)["success"], True)
        self.assertEqual(self._docstatus_4741(entry.name), 2)
