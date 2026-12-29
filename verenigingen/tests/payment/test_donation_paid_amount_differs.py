"""A Mollie payment whose amount differs from the Donation it pays for.

The money is booked at the amount Mollie received (Journal Entry, Bank Transaction, payment history).
The Donation is NOT marked paid, staff get one ToDo per payment naming the donation, both amounts and
the payment id, and the donor cannot pay the full amount again through the retry link.

Real flow: the unified webhook handler against real documents. Only the Mollie SDK boundary is faked
(the recording ``_FakePayment`` of the donation financial-chain suite); nothing reaches Mollie.
"""

from types import SimpleNamespace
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


HELD = "verenigingen.verenigingen_payments.mollie.utils.held_reversals"


class TestDonationPaidAmountDiffers(chain.TestMollieDonationFinancialChain):
    """Reuses the chain suite's fixtures (company, clearing/bank/income accounts, donor, donation of 25.00)."""

    def setUp(self):
        super().setUp()
        self.treasurer = self._treasurer_user_g32()

    def _treasurer_user_g32(self, role=Roles.TREASURER):
        email = f"treasurer.{frappe.generate_hash(length=8)}@example.org"
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "Treasurer",
                "user_type": "System User",
                "send_welcome_email": 0,
                "roles": [{"role": role}],
            }
        ).insert()
        self.track_test_record("User", user.name)
        return user.name

    def _mollie_boundary_g32(self):
        from contextlib import ExitStack

        stack = ExitStack()
        base = "verenigingen.verenigingen_payments.doctype.mollie_settings.mollie_settings.MollieSettings"
        stack.enter_context(patch(f"{base}.get_mollie_client", return_value=self.fake_sdk))
        stack.enter_context(patch(f"{base}.get_api_key", return_value="test_dummy_key_for_tests"))
        stack.enter_context(patch("mollie.api.client.Client", return_value=self.fake_sdk))
        stack.enter_context(self.set_user("Administrator"))
        return stack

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

    # ---- one ToDo set per PAYMENT, not per donation -------------------------

    def _switch_to_next_payment_g32(self):
        next_id = f"tr_{frappe.generate_hash(length=12)}"
        frappe.db.set_value("Donation", self.donation_name, "payment_id", next_id)
        self.payment_id = next_id
        self.fake_payment.id = next_id
        return next_id

    def test_two_differing_payments_on_one_donation_each_get_their_own_todos(self):
        first_id = self.payment_id
        self._pay_amount_g32(10.00)
        first = len(self._todos_g32())
        second_id = self._switch_to_next_payment_g32()
        self._pay_amount_g32(12.00)
        self.assertEqual(len(self._todos_g32()), first)
        self.assertNotEqual(first_id, second_id)
        both = frappe.get_all(
            "ToDo", filters={"reference_type": "Donation", "reference_name": self.donation_name}
        )
        self.assertEqual(len(both), 2 * first)

    # ---- reversals of a differing payment ---------------------------------

    def test_a_chargeback_of_a_differing_payment_is_booked_and_raises_no_second_todo(self):
        self._pay_amount_g32(10.00)
        todos = sorted(t.name for t in self._todos_g32())
        chargeback_id = f"chb_{frappe.generate_hash(length=10)}"
        self.fake_payment.chargebacks = chain._FakeChargebacksResource(
            [
                {
                    "id": chargeback_id,
                    "amount": {"value": "10.00", "currency": "EUR"},
                    "reason": {"code": "AC01", "description": "Account closed"},
                    "createdAt": "2025-04-20T09:00:00+00:00",
                    "reversedAt": None,
                }
            ]
        )
        self.fake_payment.amount_charged_back = {"value": "10.00", "currency": "EUR"}
        result = self._run_webhook()
        self.assertEqual(result["status"], "success", result)
        reversals = frappe.get_all(
            "Journal Entry",
            filters={"cheque_no": f"{self.payment_id}_chargeback_{chargeback_id}", "docstatus": 1},
            pluck="name",
        )
        self.assertEqual(len(reversals), 1)
        self.assertEqual(sorted(t.name for t in self._todos_g32()), todos)
        self.assertEqual(self._paid_flag_g32(), 0)

    def test_a_refund_of_a_differing_payment_is_booked_and_raises_no_second_todo(self):
        self._pay_amount_g32(10.00)
        todos = sorted(t.name for t in self._todos_g32())
        refund_id = f"re_{frappe.generate_hash(length=10)}"
        self.fake_payment.refunds = SimpleNamespace(
            list=lambda: {
                "_embedded": {
                    "refunds": [
                        {
                            "id": refund_id,
                            "status": "refunded",
                            "amount": {"value": "4.00", "currency": "EUR"},
                            "createdAt": "2025-04-22T09:00:00+00:00",
                        }
                    ]
                }
            }
        )
        result = self._run_webhook()
        self.assertEqual(result["status"], "success", result)
        refund_jes = frappe.get_all(
            "Journal Entry",
            filters={"cheque_no": f"{self.payment_id}_refund_{refund_id}", "docstatus": ["!=", 2]},
        )
        self.assertEqual(len(refund_jes), 1)
        self.assertEqual(sorted(t.name for t in self._todos_g32()), todos)
        self.assertEqual(self._paid_flag_g32(), 0)

    # ---- first payment of a recurring donation -----------------------------

    def test_a_differing_first_recurring_payment_is_flagged_with_the_subscription_charge(self):
        # The subscription already exists on the donation (the activation step then skips: its
        # Mollie call is not what is under test); the donation stays recurring, unpaid, flagged.
        frappe.db.set_value(
            "Donation",
            self.donation_name,
            {"mollie_subscription_id": "sub_g32", "status": "Recurring"},
        )
        self.fake_payment.metadata = {
            "donation": self.donation_name,
            "subscription_setup": "true",
            # Not the donation's own amount (25.00): Mollie charges what the metadata says.
            "subscription_amount": "12.50",
            "subscription_interval": "1 month",
        }
        result = self._pay_amount_g32(10.00)
        self._assert_booked_at_g32(10.00, result)
        self._assert_flagged_g32(10.00)
        self.assertEqual(frappe.db.get_value("Donation", self.donation_name, "status"), "Recurring")
        for todo in self._todos_g32():
            self.assertIn("1 month", todo.description)
            self.assertIn("charges EUR 12.50", todo.description)

    # ---- the donor history follows the donation ----------------------------

    def test_the_donor_history_row_is_not_paid_while_the_donation_is_not(self):
        self._pay_amount_g32(10.00)
        rows = frappe.get_all(
            "Donation History",
            filters={"parent": self.donor, "donation_reference": self.donation_name},
            fields=["paid", "donation_amount"],
        )
        self.assertEqual([(r.paid, r.donation_amount) for r in rows], [(0, 10.0)])

    def test_the_donor_history_row_is_paid_when_the_donation_is(self):
        self._pay_amount_g32(25.00)
        rows = frappe.get_all(
            "Donation History",
            filters={"parent": self.donor, "donation_reference": self.donation_name},
            pluck="paid",
        )
        self.assertEqual(rows, [1])

    # ---- half-finished booking, then redelivery ------------------------------

    def test_redelivery_after_a_booking_without_a_status_update_flags_once(self):
        self.fake_payment.amount = {"value": "10.00", "currency": "EUR"}
        with self._mollie_boundary_g32():
            payment_data = self.service._fetch_payment_from_mollie(self.payment_id)
            donation = frappe.get_doc("Donation", self.donation_name)
            self.assertTrue(self.service._create_donation_financial_entries(donation, payment_data))
        self.assertEqual(self._todos_g32(), [])
        result = self._run_webhook()
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(len(self._todos_g32()), len(treasurer_users()))
        self.assertEqual(self._paid_flag_g32(), 0)
        self.assertEqual(frappe.db.count("Journal Entry", {"cheque_no": self.payment_id, "docstatus": 1}), 1)

    # ---- an unreadable amount is never a paid donation ----------------------

    def test_a_payment_without_a_readable_amount_is_reported_and_never_marks_paid(self):
        self.expectErrorLog("Error updating donation status")
        donation = frappe.get_doc("Donation", self.donation_name)
        reason = self.service._update_donation_status(donation, {"id": self.payment_id, "metadata": {}})
        self.assertTrue(reason, "an unreadable amount must come back as a failure reason")
        self.assertEqual(self._paid_flag_g32(), 0)

    # ---- nobody to alert ----------------------------------------------------

    def test_with_no_treasurer_the_administrators_get_the_todo(self):
        admin = self._treasurer_user_g32(role=Roles.VERENIGINGEN_ADMIN)
        with patch(f"{HELD}.treasurer_users", return_value=[]):
            self._pay_amount_g32(10.00)
        recipients = {t.allocated_to for t in self._todos_g32()}
        self.assertIn(admin, recipients)
        self.assertNotIn(self.treasurer, recipients)
        self.assertNotIn("Administrator", recipients)

    def test_with_nobody_to_alert_one_error_log_row_per_payment_not_per_delivery(self):
        title = "Mollie donation payment differs from the donation: nobody to alert"
        self.addCleanup(
            frappe.db.delete, "Error Log", {"method": title, "error": ["like", f"%{self.payment_id}%"]}
        )
        self.expectErrorLog(title)
        with patch(f"{HELD}.treasurer_users", return_value=[]), patch(
            f"{HELD}._enabled_system_users_with_role", return_value=[]
        ):
            self._pay_amount_g32(10.00)
            self._run_webhook()
        rows = frappe.get_all(
            "Error Log", filters={"method": title, "error": ["like", f"%{self.payment_id}%"]}
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(self._todos_g32(), [])

    # ---- the retry link ----------------------------------------------------

    def _retry_g32(self):
        from verenigingen.services.donation.public_donation_service import get_public_donation_service

        email = frappe.db.get_value("Donor", self.donor, "donor_email")
        RecordingMolliePaymentService.reset()
        with patch(MOLLIE_PAYMENT_SERVICE_PATH, RecordingMolliePaymentService):
            try:
                outcome = get_public_donation_service().retry_payment_impl(self.donation_name, email)
            except frappe.ValidationError as refusal:
                outcome = None
                self.refusal_text_g32 = str(refusal)
        return outcome, bool(RecordingMolliePaymentService.reached)

    def test_retry_cannot_charge_the_full_amount_again_after_a_partial_payment(self):
        self.expectErrorLog("Payment Retry Error", "Payment retry error")
        self._pay_amount_g32(10.00)
        outcome, reached_payment = self._retry_g32()
        self.assertIsNone(outcome)
        self.assertFalse(reached_payment, "retry created a second payment for the full amount")
        self.assertIn("already received", self.refusal_text_g32)
        self.assertNotIn("try again", self.refusal_text_g32.lower())

    def test_retry_still_works_for_an_unpaid_donation_with_no_payment_received(self):
        outcome, reached_payment = self._retry_g32()
        self.assertEqual(outcome, REDIRECT_URL)
        self.assertTrue(reached_payment)


# The inherited chain tests belong to their own module; only the tests above run here.
for _inherited in [n for n in dir(chain.TestMollieDonationFinancialChain) if n.startswith("test_")]:
    setattr(TestDonationPaidAmountDiffers, _inherited, None)
