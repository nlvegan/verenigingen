"""A Mollie payment whose amount differs from the Donation it pays for.

The money is booked at the amount Mollie received (Journal Entry, Bank Transaction, payment history).
The Donation is NOT marked paid, staff get one ToDo per payment naming the donation, both amounts and
the payment id, and the donor cannot pay the full amount again through the retry link.

Real flow: the unified webhook handler against real documents. Only the Mollie SDK boundary is faked
(the recording ``_FakePayment`` of the donation financial-chain suite); nothing reaches Mollie.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.payment import test_mollie_gap_donation_financial_chain as chain
from verenigingen.tests.support.recording_mollie_payment_service import (
    MOLLIE_PAYMENT_SERVICE_PATH,
    REDIRECT_URL,
    RecordingMolliePaymentService,
)
from verenigingen.utils.constants import Roles
from verenigingen.verenigingen_payments.mollie.utils.held_reversals import treasurer_users


class TestDonationPaidAmountDiffers(chain.TestMollieDonationFinancialChain):
    """Reuses the chain suite's fixtures (company, clearing/bank/income accounts, donor, donation of 25.00)."""

    def setUp(self):
        super().setUp()
        self.treasurer = self._treasurer_user_g32()

    def _treasurer_user_g32(self):
        email = f"treasurer.{frappe.generate_hash(length=8)}@example.org"
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "Treasurer",
                "user_type": "System User",
                "send_welcome_email": 0,
                "roles": [{"role": Roles.TREASURER}],
            }
        ).insert()
        self.track_test_record("User", user.name)
        return user.name

    def _pay_amount_g32(self, amount):
        self.fake_payment.amount = {"value": f"{amount:.2f}", "currency": "EUR"}
        result = self._run_webhook()
        self.assertEqual(result["status"], "success", f"Unexpected result: {result}")
        return result

    def _todos_g32(self):
        return frappe.get_all(
            "ToDo",
            filters={"description": ["like", f"%{self.payment_id}%"]},
            fields=["name", "description", "allocated_to", "reference_type", "reference_name"],
        )

    def _paid_flag_g32(self):
        return frappe.db.get_value("Donation", self.donation_name, "paid")

    def _assert_booked_at_g32(self, amount, result):
        je = frappe.get_doc("Journal Entry", result["journal_entry"])
        self.assertEqual(sum(a.debit_in_account_currency for a in je.accounts), amount)
        self.assertEqual(sum(a.credit_in_account_currency for a in je.accounts), amount)
        self.assertEqual(frappe.db.get_value("Bank Transaction", result["bank_transaction"], "deposit"), amount)
        history = [
            p
            for p in frappe.get_doc("Donation", self.donation_name).payments
            if p.mollie_payment_id == self.payment_id
        ]
        self.assertEqual([p.amount for p in history], [amount])

    def _assert_flagged_g32(self, received):
        todos = self._todos_g32()
        self.assertEqual(self._paid_flag_g32(), 0)
        self.assertEqual(
            sorted(t.allocated_to for t in todos),
            sorted(treasurer_users()),
            "exactly one ToDo per Treasurer for the payment",
        )
        self.assertIn(self.treasurer, [t.allocated_to for t in todos])
        for todo in todos:
            self.assertEqual((todo.reference_type, todo.reference_name), ("Donation", self.donation_name))
            for needle in (self.donation_name, f"{self.amount:.2f}", f"{received:.2f}", self.payment_id):
                self.assertIn(needle, todo.description)

    # ---- the three outcomes -------------------------------------------

    def test_less_than_the_donation_is_booked_as_received_and_not_marked_paid(self):
        result = self._pay_amount_g32(10.00)
        self._assert_booked_at_g32(10.00, result)
        self._assert_flagged_g32(10.00)

    def test_more_than_the_donation_is_booked_as_received_and_not_marked_paid(self):
        result = self._pay_amount_g32(40.00)
        self._assert_booked_at_g32(40.00, result)
        self._assert_flagged_g32(40.00)

    def test_the_exact_amount_marks_the_donation_paid_without_a_todo(self):
        self._pay_amount_g32(25.00)
        self.assertEqual(self._paid_flag_g32(), 1)
        self.assertEqual(self._todos_g32(), [])

    def test_one_cent_apart_counts_as_equal_two_cents_do_not(self):
        self._pay_amount_g32(25.01)
        self.assertEqual(self._paid_flag_g32(), 1)
        self.assertEqual(self._todos_g32(), [])
        frappe.db.set_value("Donation", self.donation_name, "paid", 0)
        for name in frappe.get_all("Donation Payment", filters={"parent": self.donation_name}, pluck="name"):
            frappe.delete_doc("Donation Payment", name, force=True)
        # a different payment id for the second probe, same donation
        new_payment_id = f"tr_{frappe.generate_hash(length=12)}"
        frappe.db.set_value("Donation", self.donation_name, "payment_id", new_payment_id)
        self.payment_id = new_payment_id
        self.fake_payment.id = new_payment_id
        self._pay_amount_g32(25.02)
        self.assertEqual(self._paid_flag_g32(), 0)
        self.assertEqual(len(self._todos_g32()), len(treasurer_users()))

    def test_half_a_euro_apart_is_a_difference(self):
        self._pay_amount_g32(24.50)
        self._assert_flagged_g32(24.50)

    # ---- redelivery -----------------------------------------------------

    def test_a_redelivered_webhook_makes_no_second_todo_and_still_does_not_mark_paid(self):
        self._pay_amount_g32(10.00)
        first = sorted(t.name for t in self._todos_g32())
        self._run_webhook()
        self.assertEqual(sorted(t.name for t in self._todos_g32()), first)
        self.assertEqual(self._paid_flag_g32(), 0)
        self.assertEqual(frappe.db.count("Journal Entry", {"cheque_no": self.payment_id, "docstatus": 1}), 1)

    def test_a_closed_todo_is_not_raised_again_by_a_late_redelivery(self):
        self._pay_amount_g32(10.00)
        for todo in self._todos_g32():
            frappe.db.set_value("ToDo", todo.name, "status", "Closed")
        self._run_webhook()
        self.assertEqual(len(self._todos_g32()), len(treasurer_users()))

    def test_staff_who_settled_the_donation_by_hand_keep_it_paid_on_redelivery(self):
        self._pay_amount_g32(10.00)
        frappe.db.set_value("Donation", self.donation_name, "paid", 1)
        self._run_webhook()
        self.assertEqual(self._paid_flag_g32(), 1)

    # ---- the retry link ----------------------------------------------------

    def _retry_g32(self):
        from verenigingen.services.donation.public_donation_service import get_public_donation_service

        email = frappe.db.get_value("Donor", self.donor, "donor_email")
        RecordingMolliePaymentService.reset()
        with patch(MOLLIE_PAYMENT_SERVICE_PATH, RecordingMolliePaymentService):
            try:
                outcome = get_public_donation_service().retry_payment_impl(self.donation_name, email)
            except frappe.ValidationError:
                outcome = None
        return outcome, bool(RecordingMolliePaymentService.reached)

    def test_retry_cannot_charge_the_full_amount_again_after_a_partial_payment(self):
        self.expectErrorLog("Payment Retry Error", "Payment retry error")
        self._pay_amount_g32(10.00)
        outcome, reached_payment = self._retry_g32()
        self.assertIsNone(outcome)
        self.assertFalse(reached_payment, "retry created a second payment for the full amount")

    def test_retry_still_works_for_an_unpaid_donation_with_no_payment_received(self):
        outcome, reached_payment = self._retry_g32()
        self.assertEqual(outcome, REDIRECT_URL)
        self.assertTrue(reached_payment)


# The inherited chain tests belong to their own module; only the tests above run here.
for _inherited in [n for n in dir(chain.TestMollieDonationFinancialChain) if n.startswith("test_")]:
    setattr(TestDonationPaidAmountDiffers, _inherited, None)
