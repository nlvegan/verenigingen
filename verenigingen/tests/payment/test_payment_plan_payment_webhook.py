# Copyright (c) 2026, Verenigingen
"""Webhook confirmation for payment-plan installment payments."""

import unittest
from types import SimpleNamespace

import frappe
from frappe.utils import today

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen_payments.mollie.utils.amount_helpers import paid_amount_in_eur


def _payment(payment_id, intent_name, status="paid", amount="40.00", currency="EUR"):
    """A minimal Mollie-payment-like dict as the router.fetch_payment would return.

    Mollie reports ``amount`` as {"value": "40.00", "currency": "EUR"} (a decimal STRING in
    major units, unlike Pay.nl's cents); pass ``amount=None`` for a payload without one."""
    return {
        "id": payment_id,
        "status": status,
        **({} if amount is None else {"amount": {"value": amount, "currency": currency}}),
        "metadata": {"reference_doctype": "Payment Plan Payment", "reference_docname": intent_name},
    }


class TestPaymentPlanPaymentWebhook(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.member = self._create_member()
        self.plan = self._create_plan(self.member.name)

    def _create_member(self):
        m = frappe.new_doc("Member")
        m.first_name = "Hook"
        m.last_name = "Member"
        m.email = f"hook-{frappe.generate_hash(length=6)}@example.com"
        m.member_since = today()
        m.save(ignore_permissions=True)
        self.track_doc("Member", m.name)
        return m

    def _create_plan(self, member_name):
        p = frappe.new_doc("Payment Plan")
        p.member = member_name
        p.plan_type = "Equal Installments"
        p.total_amount = 120.0
        p.number_of_installments = 3
        p.frequency = "Monthly"
        p.start_date = today()
        p.status = "Active"
        p.reason = "test"
        p.payment_method = "Bank Transfer"
        p.save(ignore_permissions=True)
        self.track_doc("Payment Plan", p.name)
        return p

    def _create_intent(self, installment_number=1, amount=40.0, payment_id="tr_hook1"):
        intent = frappe.get_doc(
            {
                "doctype": "Payment Plan Payment",
                "payment_plan": self.plan.name,
                "installment_number": installment_number,
                "amount": amount,
                "currency": "EUR",
                "member": self.member.name,
                "gateway": "Mollie",
                "status": "Pending",
                "payment_id": payment_id,
            }
        ).insert(ignore_permissions=True)
        self.track_doc("Payment Plan Payment", intent.name)
        return intent

    def test_paid_webhook_marks_installment_and_intent_paid(self):
        from verenigingen.verenigingen_payments.mollie.services.payment_plan_payment_handler import (
            handle_payment_plan_payment,
        )

        intent = self._create_intent()
        result = handle_payment_plan_payment("tr_hook1", _payment("tr_hook1", intent.name))
        self.assertEqual(result["status"], "success")

        intent.reload()
        self.assertEqual(intent.status, "Paid")
        self.assertEqual(intent.paid, 1)

        plan = frappe.get_doc("Payment Plan", self.plan.name)
        self.assertEqual(plan.installments[0].status, "Paid")
        self.assertEqual(plan.installments[0].payment_reference, "tr_hook1")

    def test_duplicate_paid_webhook_is_idempotent_noop(self):
        from verenigingen.verenigingen_payments.mollie.services.payment_plan_payment_handler import (
            handle_payment_plan_payment,
        )

        intent = self._create_intent()
        handle_payment_plan_payment("tr_hook1", _payment("tr_hook1", intent.name))
        # Second delivery must not raise and must not re-run process_payment.
        result = handle_payment_plan_payment("tr_hook1", _payment("tr_hook1", intent.name))
        self.assertEqual(result["status"], "skipped")
        plan = frappe.get_doc("Payment Plan", self.plan.name)
        # Still exactly one Paid installment (no double processing / no throw).
        self.assertEqual(plan.installments[0].status, "Paid")

    def test_second_intent_for_same_installment_is_skipped_not_double_processed(self):
        """Two intents for the SAME installment (member opened the pay page twice
        and both Mollie payments succeeded): the first finalizes normally, the
        second must be skipped (not throw "already paid" -> 500 -> Mollie retry
        loop), and the duplicate real charge is flagged via the intent's own
        status rather than silently dropped."""
        from verenigingen.verenigingen_payments.mollie.services.payment_plan_payment_handler import (
            handle_payment_plan_payment,
        )

        first_intent = self._create_intent(installment_number=1, payment_id="tr_hook_first")
        second_intent = self._create_intent(installment_number=1, payment_id="tr_hook_second")

        first_result = handle_payment_plan_payment(
            "tr_hook_first", _payment("tr_hook_first", first_intent.name)
        )
        self.assertEqual(first_result["status"], "success")
        plan = frappe.get_doc("Payment Plan", self.plan.name)
        self.assertEqual(plan.installments[0].status, "Paid")

        second_result = handle_payment_plan_payment(
            "tr_hook_second", _payment("tr_hook_second", second_intent.name)
        )
        self.assertEqual(second_result["status"], "skipped")

        # Installment is still Paid exactly once (no double processing / no throw).
        plan.reload()
        self.assertEqual(plan.installments[0].status, "Paid")

        # The second intent is marked Paid too, so it's not left dangling/re-tried,
        # while the log flags it for manual refund review.
        second_intent.reload()
        self.assertEqual(second_intent.status, "Paid")

    def test_failed_webhook_marks_intent_failed_installment_stays_payable(self):
        from verenigingen.verenigingen_payments.mollie.services.payment_plan_payment_handler import (
            handle_payment_plan_payment,
        )

        intent = self._create_intent()
        result = handle_payment_plan_payment("tr_hook1", _payment("tr_hook1", intent.name, status="failed"))
        self.assertEqual(result["status"], "skipped")
        intent.reload()
        self.assertEqual(intent.status, "Failed")
        plan = frappe.get_doc("Payment Plan", self.plan.name)
        self.assertEqual(plan.installments[0].status, "Pending")

    def test_dispatch_routes_plan_payment_before_donation_classification(self):
        from unittest.mock import Mock, patch

        from verenigingen.verenigingen_payments.mollie.services.webhook_wrapper_service_unified import (
            get_unified_webhook_service,
        )

        intent = self._create_intent(payment_id="tr_dispatch")
        fake = _payment("tr_dispatch", intent.name)

        with patch(
            "verenigingen.verenigingen_payments.mollie.services.payment_type_router.get_payment_router"
        ) as get_router:
            router = Mock()
            router.fetch_payment.return_value = fake
            # If classification were reached it would raise, proving we dispatched first.
            router.classify_payment.side_effect = AssertionError("should not classify plan payments")
            get_router.return_value = router

            svc = get_unified_webhook_service()
            result = svc.process_payment_webhook("tr_dispatch", {})

        self.assertEqual(result["status"], "success")
        frappe.get_doc("Payment Plan Payment", intent.name).reload()
        plan = frappe.get_doc("Payment Plan", self.plan.name)
        self.assertEqual(plan.installments[0].status, "Paid")

    # --- #3355: the Mollie caller passes what Mollie reports (refused as ING is, #3076). Driven
    # through the unified webhook dispatch with a stubbed Mollie client (router.fetch_payment).

    def _dispatch(self, payment):
        from unittest.mock import Mock, patch

        from verenigingen.verenigingen_payments.mollie.services.webhook_wrapper_service_unified import (
            get_unified_webhook_service,
        )

        with patch(
            "verenigingen.verenigingen_payments.mollie.services.payment_type_router.get_payment_router"
        ) as get_router:
            router = Mock()
            router.fetch_payment.return_value = payment
            get_router.return_value = router
            return get_unified_webhook_service().process_payment_webhook(payment["id"], {})

    def _assert_not_booked(self, intent):
        intent.reload()
        self.assertNotEqual(intent.status, "Paid")
        plan = frappe.get_doc("Payment Plan", self.plan.name)
        self.assertEqual(plan.installments[0].status, "Pending")

    def _mismatch_log_count(self):
        from verenigingen.verenigingen_payments.services.payment_plan_finalization import (
            MISMATCH_LOG_TITLE,
        )

        return frappe.db.count("Error Log", {"method": MISMATCH_LOG_TITLE})

    def test_paid_webhook_for_a_different_amount_is_refused_not_booked(self):
        intent = self._create_intent(payment_id="tr_mismatch")
        before = self._mismatch_log_count()
        reported = f"{intent.amount - 15:.2f}"
        self.assertNotEqual(float(reported), intent.amount)

        result = self._dispatch(_payment("tr_mismatch", intent.name, amount=reported))

        self.assertEqual(result["status"], "refused")
        self._assert_not_booked(intent)
        self.assertEqual(self._mismatch_log_count(), before + 1)

    def test_paid_webhook_for_a_higher_amount_is_refused_too(self):
        intent = self._create_intent(payment_id="tr_higher")
        result = self._dispatch(_payment("tr_higher", intent.name, amount=f"{intent.amount + 15:.2f}"))
        self.assertEqual(result["status"], "refused")
        self._assert_not_booked(intent)

    def test_paid_webhook_for_the_same_amount_still_books(self):
        intent = self._create_intent(payment_id="tr_equal")
        before = self._mismatch_log_count()

        result = self._dispatch(_payment("tr_equal", intent.name, amount=f"{intent.amount:.2f}"))

        self.assertEqual(result["status"], "success")
        intent.reload()
        self.assertEqual(intent.status, "Paid")
        self.assertEqual(self._mismatch_log_count(), before)

    def test_paid_webhook_without_an_amount_is_refused(self):
        """Same as the ING side: no usable amount is not a match."""
        intent = self._create_intent(payment_id="tr_noamount")
        result = self._dispatch(_payment("tr_noamount", intent.name, amount=None))
        self.assertEqual(result["status"], "refused")
        self._assert_not_booked(intent)

    def test_paid_webhook_in_another_currency_is_refused(self):
        """Same figure, other currency: 40.00 USD is not 40.00 EUR. (#3076's ING payload carries a
        currency but the ING side never reads it; the Mollie adapter does.)"""
        intent = self._create_intent(payment_id="tr_usd")
        result = self._dispatch(_payment("tr_usd", intent.name, amount=f"{intent.amount:.2f}", currency="USD"))
        self.assertEqual(result["status"], "refused")
        self._assert_not_booked(intent)

    def test_failed_webhook_needs_no_amount(self):
        """A non-paid status is recorded regardless of the amount; the check is for paid only."""
        intent = self._create_intent(payment_id="tr_failed_noamt")
        result = self._dispatch(_payment("tr_failed_noamt", intent.name, status="failed", amount=None))
        self.assertEqual(result["status"], "skipped")
        intent.reload()
        self.assertEqual(intent.status, "Failed")


class TestPaidAmountInEurReader(unittest.TestCase):
    """The shared "EUR amount or None" reader (#4051): dict and object amounts, same answer."""

    def test_eur_reads_in_both_amount_forms(self):
        self.assertEqual(paid_amount_in_eur({"amount": {"value": "40.00", "currency": "EUR"}}), 40.0)
        self.assertEqual(paid_amount_in_eur(SimpleNamespace(amount={"value": "40.00", "currency": "EUR"})), 40.0)
        self.assertEqual(paid_amount_in_eur(SimpleNamespace(amount=SimpleNamespace(value="40.00", currency="EUR"))), 40.0)

    def test_other_blank_or_missing_currency_is_none_in_both_forms(self):
        for currency in ("USD", "", None, "eur"):
            with self.subTest(currency=currency):
                self.assertIsNone(paid_amount_in_eur({"amount": {"value": "40.00", "currency": currency}}))
                self.assertIsNone(
                    paid_amount_in_eur(SimpleNamespace(amount=SimpleNamespace(value="40.00", currency=currency)))
                )
        self.assertIsNone(paid_amount_in_eur(SimpleNamespace(amount=None)))
