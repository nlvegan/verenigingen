"""#521: reconcile flows must populate Bank Transaction.payment_entries (ERPNext's own
allocation ledger), additively beside the app's ``custom_bank_transaction`` Link.

Every test drives the REAL ``create_reconciliation`` flow (no ``db.set_value`` shortcut; the
one injected fault, a Payment Entry that stays draft, is named in its own docstring); expected amounts are read back from the booked Payment Entries,
never hardcoded.
"""

from unittest import mock

import frappe
from frappe.utils import flt, today

from verenigingen.tests.payment.test_bank_transaction_reconciliation import BTRBase


class TestBankTransactionPaymentEntriesChild521(BTRBase):
    def _reconcile_521(self, bt, match_type, reference):
        match = {"type": match_type, "reference": reference, "confidence": 1.0, "match_reason": "t521"}
        return self.mgr.create_reconciliation(self._txn_dict(bt), match)

    def _child_rows_521(self, bt):
        return frappe.get_all(
            "Bank Transaction Payments",
            filters={"parent": bt.name},
            fields=["payment_document", "payment_entry", "allocated_amount"],
            order_by="idx asc",
        )

    def _submitted_pes_521(self, bt):
        return frappe.get_all(
            "Payment Entry",
            filters={"custom_bank_transaction": bt.name, "docstatus": 1},
            fields=["name", "received_amount"],
            order_by="creation asc",
        )

    def test_invoice_branch_allocates_the_deposit(self):
        it = self._make_member_with_invoice(first_name="T521Inv", grand_total=40.0)
        bt = self._make_bank_transaction(deposit=40.0, reference_number="REF-521-INV", date=today())
        self.assertTrue(self._reconcile_521(bt, "invoice", it["invoice"].name))
        bt.reload()
        pes = self._submitted_pes_521(bt)
        self.assertEqual(len(pes), 1, "additive: custom_bank_transaction must still be set")
        rows = self._child_rows_521(bt)
        self.assertEqual([(r.payment_document, r.payment_entry) for r in rows], [("Payment Entry", pes[0].name)])
        self.assertEqual(flt(bt.allocated_amount), flt(pes[0].received_amount))
        self.assertEqual(flt(bt.allocated_amount), 40.0)
        self.assertEqual(flt(bt.unallocated_amount), 0.0)

    def test_partial_deposit_allocates_the_cash_not_the_invoice_total(self):
        it = self._make_member_with_invoice(first_name="T521Part", grand_total=40.0)
        bt = self._make_bank_transaction(deposit=25.0, reference_number="REF-521-PART", date=today())
        self.assertTrue(self._reconcile_521(bt, "invoice", it["invoice"].name))
        bt.reload()
        self.assertEqual(flt(bt.allocated_amount), 25.0)
        self.assertNotEqual(flt(bt.allocated_amount), flt(it["invoice"].grand_total))

    def test_batch_books_one_row_per_payment_entry_with_its_own_amount(self):
        first = self._make_member_with_invoice(first_name="T521B1", grand_total=30.0)
        second = self._make_member_with_invoice(first_name="T521B2", grand_total=20.0)
        batch = self._make_batch([first, second])
        bt = self._make_bank_transaction(deposit=50.0, date=today())
        self.assertTrue(self._reconcile_521(bt, "batch", batch.name))
        bt.reload()
        pes = {p.name: flt(p.received_amount) for p in self._submitted_pes_521(bt)}
        self.assertEqual(len(pes), 2)
        rows = self._child_rows_521(bt)
        self.assertEqual({r.payment_entry: flt(r.allocated_amount) for r in rows}, pes)
        self.assertEqual(sorted(pes.values()), [20.0, 30.0], "each row carries ITS amount, not the deposit")
        self.assertEqual(flt(bt.allocated_amount), 50.0)
        self.assertEqual(flt(bt.unallocated_amount), 0.0)

    def test_batch_shortfall_persists_the_booked_part_and_shows_the_gap(self):
        ok_it = self._make_member_with_invoice(first_name="T521S1", grand_total=30.0)
        failed_it = self._make_member_with_invoice(first_name="T521S2", grand_total=20.0)
        batch = self._make_batch([ok_it, failed_it], row_status=["Successful", "Failed"])
        bt = self._make_bank_transaction(deposit=50.0, date=today())
        self.assertFalse(self._reconcile_521(bt, "batch", batch.name))
        bt.reload()
        self.assertEqual(bt.custom_processing_status, "Reconciliation Failed")
        self.assertEqual(flt(bt.allocated_amount), 30.0)
        self.assertEqual(flt(bt.unallocated_amount), 20.0)

    def test_cancelling_the_payment_entry_removes_the_row_and_keeps_the_app_link(self):
        it = self._make_member_with_invoice(first_name="T521Can", grand_total=40.0)
        bt = self._make_bank_transaction(deposit=40.0, reference_number="REF-521-CAN", date=today())
        self.assertTrue(self._reconcile_521(bt, "invoice", it["invoice"].name))
        pe_name = self._submitted_pes_521(bt)[0].name
        frappe.get_doc("Payment Entry", pe_name).cancel()
        bt.reload()
        self.assertEqual(self._child_rows_521(bt), [])
        self.assertEqual(flt(bt.allocated_amount), 0.0)
        self.assertEqual(frappe.db.get_value("Payment Entry", pe_name, "custom_bank_transaction"), bt.name)

    def test_allocating_the_same_payment_entry_twice_adds_one_row(self):
        it = self._make_member_with_invoice(first_name="T521Dup", grand_total=40.0)
        bt = self._make_bank_transaction(deposit=40.0, reference_number="REF-521-DUP", date=today())
        self.assertTrue(self._reconcile_521(bt, "invoice", it["invoice"].name))
        bt.reload()
        pe_name = self._submitted_pes_521(bt)[0].name
        self.mgr._ensure_deposit_allocated(bt, pe_name, 40.0, payment_document="Payment Entry")
        self.assertEqual(len([r for r in bt.payment_entries if r.payment_entry == pe_name]), 1)

    def test_overbooked_batch_appends_no_rows_and_submits_unreconciled(self):
        """Booked 50 against a deposit of 40: the entries are on the ledger but allocating them
        would give unallocated -10, which ERPNext reads as Reconciled when staff submit the
        draft. No rows, so the submitted transaction stays Unreconciled with the full 40."""
        first = self._make_member_with_invoice(first_name="T521O1", grand_total=30.0)
        second = self._make_member_with_invoice(first_name="T521O2", grand_total=20.0)
        batch = self._make_batch([first, second])
        bt = self._make_bank_transaction(deposit=40.0, date=today())
        self.assertFalse(self._reconcile_521(bt, "batch", batch.name))
        self.assertEqual(len(self._submitted_pes_521(bt)), 2, "control: both entries were booked")
        bt.reload()
        self.assertEqual(self._child_rows_521(bt), [])
        self.assertEqual(flt(bt.unallocated_amount), 40.0)
        bt.submit()
        bt.reload()
        self.assertEqual(bt.status, "Unreconciled")
        self.assertEqual(flt(bt.unallocated_amount), 40.0)

    def test_a_draft_payment_entry_is_not_allocated(self):
        """INJECTED FAULT: the service result is forced back to docstatus 0 in memory, standing
        in for the submit-permission fallback (allow_draft_on_permission_failure). The guard
        under test is that a draft is on no ledger and so gets no child row."""
        from verenigingen.verenigingen_payments.services.payment import payment_entry_service

        it = self._make_member_with_invoice(first_name="T521Drf", grand_total=30.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(deposit=30.0, date=today())
        real = payment_entry_service.create_payment_entry_from_invoice

        def as_draft(*args, **kwargs):
            payment_entry = real(*args, **kwargs)
            payment_entry.docstatus = 0
            return payment_entry

        with mock.patch.object(payment_entry_service, "create_payment_entry_from_invoice", as_draft):
            self._reconcile_521(bt, "batch", batch.name)
        self.assertEqual(len(self._submitted_pes_521(bt)), 1, "control: a real entry was booked")
        bt.reload()
        self.assertEqual(self._child_rows_521(bt), [])
