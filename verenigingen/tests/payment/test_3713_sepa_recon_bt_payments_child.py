"""#3713: the two SEPA reconciliation writers must populate ERPNext's Bank Transaction
Payments child (``payment_entries``), as #521 does for the Mollie/invoice writer, so that
``allocated_amount`` / ``unallocated_amount`` on the Bank Transaction are real.

Real flows, real rows: a real member/invoice/Direct Debit Batch/Bank Transaction, driven through
``_process_sepa_transaction_conservative_internal`` (full-batch writer) and the whitelisted
``manual_sepa_reconciliation`` (manual writer). Nothing is injected, except the over-booking
fixture which sets ``Direct Debit Batch.total_amount`` directly (``db.set_value``) to let a
batch whose rows total MORE than the bank credit pass the ``received == expected`` gate.
"""

import json
from unittest.mock import patch

import frappe
from frappe.utils import flt, today

from verenigingen.tests.payment.test_sepa_reconciliation import ReconBase
from verenigingen.tests.support.non_resumable_errors import deadlock
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.api import sepa_reconciliation as recon


class TestSepaWritersPopulateBankTransactionPayments3713(ReconBase):
    def _batch_and_bt(self, prefix, amounts, deposit=None, batch_total=None):
        self.expectErrorLog("Fiscal Year")
        items = [
            self._make_member_with_invoice(first_name=f"{prefix}{i}", grand_total=amount)
            for i, amount in enumerate(amounts)
        ]
        batch = self._make_batch(items)
        if batch_total is not None:
            frappe.db.set_value("Direct Debit Batch", batch.name, "total_amount", batch_total)
            batch.reload()
        bt = self._make_bank_transaction(
            deposit=batch.total_amount if deposit is None else deposit,
            date=today(),
            description="SEPA DD batch",
        )
        return items, batch, bt

    def _bt_state(self, bt):
        return frappe.db.get_value(
            "Bank Transaction",
            bt.name,
            ["allocated_amount", "unallocated_amount", "custom_processing_status"],
            as_dict=True,
        )

    def _child_rows(self, bt):
        return frappe.get_all(
            "Bank Transaction Payments",
            filters={"parent": bt.name},
            fields=["payment_document", "payment_entry", "allocated_amount"],
        )

    # -- full-batch writer ----------------------------------------------------------------

    def test_full_batch_reconcile_allocates_each_payment_entry(self):
        items, batch, bt = self._batch_and_bt("F3713", [25.0, 30.0])
        result = recon._process_sepa_transaction_conservative_internal(bt.name, batch.name)

        self.assertTrue(result["success"], msg=result)
        pe_names = sorted(d["payment_entry"] for d in result["processing_result"]["details"])
        self.assertEqual(len(pe_names), 2)
        rows = self._child_rows(bt)
        self.assertEqual(sorted(r.payment_entry for r in rows), pe_names)
        self.assertTrue(all(r.payment_document == "Payment Entry" for r in rows))
        for r in rows:
            self.assertEqual(
                flt(r.allocated_amount),
                flt(frappe.db.get_value("Payment Entry", r.payment_entry, "received_amount")),
                "each row carries the Payment Entry's own amount, not the deposit",
            )
        state = self._bt_state(bt)
        self.assertEqual(flt(state.allocated_amount), flt(batch.total_amount))
        self.assertEqual(flt(state.unallocated_amount), 0)
        self.assertEqual(state.custom_processing_status, "Fully Reconciled")

    def test_control_an_over_booked_batch_gets_no_child_rows(self):
        # rows total 55 but the credit (and batch total) is 40: allocating would drive
        # unallocated_amount negative, so #521's rule is NO rows at all.
        items, batch, bt = self._batch_and_bt("O3713", [25.0, 30.0], batch_total=40.0)
        self.assertEqual(flt(bt.deposit), 40.0)
        result = recon._process_sepa_transaction_conservative_internal(bt.name, batch.name)

        self.assertTrue(result["success"], msg=result)
        self.assertEqual(len(result["processing_result"]["details"]), 2, "premise: both PEs were booked")
        self.assertEqual(self._child_rows(bt), [])
        self.assertEqual(flt(self._bt_state(bt).allocated_amount), 0)

    # -- manual writer --------------------------------------------------------------------

    def _manual_payload(self, items, amounts=None):
        return json.dumps(
            [
                {
                    "reconcile": True,
                    "member": it["member"].name,
                    "invoice": it["invoice"].name,
                    "amount": flt(it["invoice"].grand_total) if amounts is None else amounts[i],
                }
                for i, it in enumerate(items)
            ]
        )

    def test_manual_reconcile_allocates_each_payment_entry(self):
        items, batch, bt = self._batch_and_bt("M3713", [25.0, 30.0])
        result = recon.manual_sepa_reconciliation(bt.name, self._manual_payload(items))

        self.assertTrue(result["success"], msg=result)
        pe_names = sorted(r["payment_entry"] for r in result["reconciled_items"])
        rows = self._child_rows(bt)
        self.assertEqual(sorted(r.payment_entry for r in rows), pe_names)
        state = self._bt_state(bt)
        self.assertEqual(flt(state.allocated_amount), 55.0)
        self.assertEqual(flt(state.unallocated_amount), 0)

    def test_manual_partial_reconcile_allocates_only_the_selected_amount(self):
        # the plausible wrong fix allocates the whole deposit (55) for the one PE (25)
        items, batch, bt = self._batch_and_bt("P3713", [25.0, 30.0])
        result = recon.manual_sepa_reconciliation(bt.name, self._manual_payload(items[:1]))

        self.assertTrue(result["success"], msg=result)
        state = self._bt_state(bt)
        self.assertEqual(flt(state.allocated_amount), 25.0)
        self.assertEqual(flt(state.unallocated_amount), 30.0)

    def test_control_a_manual_over_booking_gets_no_child_rows(self):
        items, batch, bt = self._batch_and_bt("X3713", [25.0, 30.0], deposit=40.0)
        result = recon.manual_sepa_reconciliation(bt.name, self._manual_payload(items))

        self.assertTrue(result["success"], msg=result)
        self.assertEqual(len(result["reconciled_items"]), 2, "premise: both PEs were booked")
        self.assertEqual(self._child_rows(bt), [])

    # -- a refused save must not leave a status change behind ----------------------------------

    def test_a_submitted_bank_transaction_keeps_its_status_when_the_save_is_refused(self):
        # Every importer produces SUBMITTED Bank Transactions (#4003). The save of such a row is
        # refused ("Not allowed to change SEPA Batch after submission", pre-existing #4369), but
        # ERPNext's before_update_after_submit has by then db_set status='Reconciled'. The
        # refused save must take that, and the child rows, back with it.
        self.expectErrorLog("Fiscal Year")
        items = [self._make_member_with_invoice(first_name="S3713", grand_total=25.0)]
        batch = self._make_batch(items)
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(), description="SEPA DD", submit=True)
        before = self._bt_state(bt)
        status_before = frappe.db.get_value("Bank Transaction", bt.name, "status")
        self.assertEqual(status_before, "Unreconciled", "premise: a submitted, unallocated deposit")

        recon._process_sepa_transaction_conservative_internal(bt.name, batch.name)

        self.assertEqual(frappe.db.get_value("Bank Transaction", bt.name, "status"), status_before)
        self.assertEqual(self._child_rows(bt), [])
        self.assertEqual(flt(self._bt_state(bt).allocated_amount), flt(before.allocated_amount))

    # -- rows already on the Bank Transaction count toward the over-booking guard ------------

    def test_control_a_second_manual_reconcile_that_would_over_book_adds_no_row(self):
        items, batch, bt = self._batch_and_bt("R3713", [25.0, 30.0], deposit=40.0)
        first = recon.manual_sepa_reconciliation(bt.name, self._manual_payload(items[:1]))
        self.assertTrue(first["success"], msg=first)
        self.assertEqual(len(self._child_rows(bt)), 1, "premise: the first 25 fits the deposit of 40")

        second = recon.manual_sepa_reconciliation(bt.name, self._manual_payload(items[1:]))

        self.assertTrue(second["success"], msg=second)
        self.assertEqual(len(second["reconciled_items"]), 1, "premise: the 30 Payment Entry was booked")
        self.assertEqual(len(self._child_rows(bt)), 1, "25 + 30 > 40: the second entry gets no row")
        self.assertEqual(flt(self._bt_state(bt).allocated_amount), 25.0)

    # -- 1213/1205 raised while linking must propagate, not be swallowed -------------------
    # These pin the call-site ENCLOSURE (the helper sits inside the NON_RESUMABLE re-raise), not the
    # allocation behaviour. FAULT INJECTION: the linking helper is patched to raise a real deadlock error, because
    # a genuine 1213 cannot be provoked on one connection. The assertion is on the endpoint.

    def test_a_deadlock_while_linking_propagates_from_the_full_batch_writer(self):
        items, batch, bt = self._batch_and_bt("D3713", [25.0])
        with patch.object(recon, "_link_payment_entries_to_bank_transaction", side_effect=deadlock()):
            with self.assertRaises(NON_RESUMABLE_DB_ERRORS):
                recon._process_sepa_transaction_conservative_internal(bt.name, batch.name)

    def test_a_deadlock_while_linking_propagates_from_the_manual_writer(self):
        items, batch, bt = self._batch_and_bt("E3713", [25.0])
        with patch.object(recon, "_link_payment_entries_to_bank_transaction", side_effect=deadlock()):
            with self.assertRaises(NON_RESUMABLE_DB_ERRORS):
                recon.manual_sepa_reconciliation(bt.name, self._manual_payload(items))
