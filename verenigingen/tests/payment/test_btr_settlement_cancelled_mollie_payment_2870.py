"""#2870: a Mollie settlement must not book a Receive Payment Entry under a Mollie payment id whose
forward Payment Entry staff cancelled (maintainer ruling 2026-12-02, option a: refuse and block;
extends #2406 / #2470 to ``process_mollie_settlement``).

Real documents throughout; the only stub is ``SettlementsClient``, the Mollie HTTP boundary. The
staff-cancelled entry is booked through the real Payment Entry service and cancelled with the real
``cancel()``. Probe shortcut: it stands in for the webhook's forward entry (same reference_no, same
Receive type), not a real webhook delivery.

Run:
    PYTHONPATH=<worktree> bench --site test_site_14 run-tests --app verenigingen \\
        --module verenigingen.tests.payment.test_btr_settlement_cancelled_mollie_payment_2870
"""

from decimal import Decimal
from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import flt, today

from verenigingen.tests.payment.test_bank_transaction_reconciliation import BTRBase
from verenigingen.tests.support import forward_refusal as refusal
from verenigingen.verenigingen_payments.services.payment import payment_entry_service
from verenigingen.verenigingen_payments.utils import bank_transaction_reconciliation as btr

SETTLEMENT_ID = "stl_2870"


class TestSettlementRefusesStaffCancelledMolliePayment(BTRBase):
    def setUp(self):
        super().setUp()
        self.payment_id = f"tr_2870_{frappe.generate_hash(length=8)}"
        self.control_id = f"tr_2870c_{frappe.generate_hash(length=8)}"

    def _book_forward_entry_and_staff_cancel(self, invoice_name):
        def book():
            return payment_entry_service.create_payment_entry_from_invoice(
                invoice_name=invoice_name,
                amount=Decimal("40.00"),
                posting_date=today(),
                reference_no=self.payment_id,
                reference_date=today(),
                mode_of_payment="Mollie",
                payment_type="Receive",
            )

        return refusal.book_then_staff_cancel(self, self.payment_id, book)

    def _settlement_payment_payload(self, payment_id, invoice):
        return {
            "id": payment_id,
            "metadata": {"invoice_id": invoice.name},
            "amount": {"value": f"{flt(invoice.grand_total):.2f}"},
        }

    def _run_settlement(self, payments):
        bt = self._make_bank_transaction(deposit=40.0 * len(payments) - 1.0, date=today())
        client = MagicMock()
        client.get_payments_for_settlement.return_value = payments
        settlement = {
            "id": SETTLEMENT_ID,
            "amount": {"value": f"{40.0 * len(payments) - 1.0:.2f}"},
            "periods": {"2026": {"12": {"costs": [{"amountNet": {"value": "1.00"}}]}}},
        }
        with patch.object(btr, "SettlementsClient", return_value=client):
            return self.mgr.process_mollie_settlement(
                frappe.get_doc("Bank Transaction", bt.name), SETTLEMENT_ID, settlement
            )

    def _live_entries(self, payment_id):
        return frappe.get_all(
            "Payment Entry",
            filters={"reference_no": payment_id, "payment_type": "Receive", "docstatus": 1},
            pluck="name",
        )

    def _settlement_journal_entries(self):
        return frappe.get_all(
            "Journal Entry", filters={"custom_mollie_settlement_id": SETTLEMENT_ID, "docstatus": 1}
        )

    def _status_of(self, result, payment_id):
        return [d["status"] for d in result["details"] if d["mollie_payment_id"] == payment_id]

    def test_a_payment_whose_forward_entry_staff_cancelled_is_not_booked_by_the_settlement(self):
        """The issue's observed case: the cancelled entry belongs to a DIFFERENT party."""
        forward = self._make_member_with_invoice(first_name="Fwd2870", grand_total=40.0)
        cancelled = self._book_forward_entry_and_staff_cancel(forward["invoice"].name)
        other = self._make_member_with_invoice(first_name="Stl2870", grand_total=40.0)

        result = self._run_settlement([self._settlement_payment_payload(self.payment_id, other["invoice"])])

        self.assertEqual(self._status_of(result, self.payment_id), ["refused_staff_cancelled"])
        refusal.assert_not_rebooked(self, self.payment_id, cancelled)
        refusal.assert_refused_once(self, self.payment_id, "40.00")
        self.assertFalse(result["fully_reconciled"])
        self.assertEqual(self._settlement_journal_entries(), [], "payout/fee leg booked over a refusal")

    def test_the_same_party_case_is_refused_with_the_same_status(self):
        same = self._make_member_with_invoice(first_name="Same2870", grand_total=40.0)
        cancelled = self._book_forward_entry_and_staff_cancel(same["invoice"].name)

        result = self._run_settlement([self._settlement_payment_payload(self.payment_id, same["invoice"])])

        self.assertEqual(self._status_of(result, self.payment_id), ["refused_staff_cancelled"])
        refusal.assert_not_rebooked(self, self.payment_id, cancelled)
        self.assertFalse(result["fully_reconciled"])

    def test_control_a_normal_payment_beside_the_refused_one_is_still_booked(self):
        forward = self._make_member_with_invoice(first_name="Fwd2870", grand_total=40.0)
        self._book_forward_entry_and_staff_cancel(forward["invoice"].name)
        other = self._make_member_with_invoice(first_name="Stl2870", grand_total=40.0)
        normal = self._make_member_with_invoice(first_name="Nrm2870", grand_total=40.0)

        result = self._run_settlement(
            [self._settlement_payment_payload(self.payment_id, other["invoice"]), self._settlement_payment_payload(self.control_id, normal["invoice"])]
        )

        self.assertEqual(self._status_of(result, self.control_id), ["success"])
        self.assertEqual(len(self._live_entries(self.control_id)), 1)
        self.assertEqual(self._live_entries(self.payment_id), [])
        self.assertEqual(result["unaccounted_count"], 1)
        self.assertFalse(result["fully_reconciled"])
        self.assertEqual(self._settlement_journal_entries(), [])

    def test_control_a_settlement_without_a_cancelled_payment_completes(self):
        normal = self._make_member_with_invoice(first_name="Nrm2870", grand_total=40.0)

        result = self._run_settlement([self._settlement_payment_payload(self.control_id, normal["invoice"])])

        self.assertEqual(self._status_of(result, self.control_id), ["success"])
        self.assertTrue(result["fully_reconciled"])
        refusal.assert_no_refusal(self, self.control_id)
