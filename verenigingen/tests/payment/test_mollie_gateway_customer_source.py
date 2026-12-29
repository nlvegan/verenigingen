"""MollieGateway.process_payment never takes a payment-method owner from request data.

The Mollie customer a charge is attached to comes from the server-side record the payment
belongs to (the Donation's own ``mollie_customer_id``), never from ``form_data``. The Mollie
client is stubbed at the SDK boundary (no network, no credentials); every assertion is on the
payload that WOULD be sent. The entry point is the whitelisted ``process_donation_payment``.

Shortcut, disclosed: the Donation's stored customer id is written with ``db.set_value`` in
place of the checkout flow that normally stores it.
"""

from types import SimpleNamespace
from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_payment_gateways_coverage import (
    _bare_gateway,
    _CreatePayments,
    _StubClient,
    _StubPayment,
)
from verenigingen.verenigingen_payments.mollie.services.complete_payment_service import (
    CompletePaymentService,
)
from verenigingen.verenigingen_payments.utils import payment_gateways as pg

OWN_CUSTOMER = "cst_ownRecord1"
FOREIGN_CUSTOMER = "cst_notThisDonors"


class TestMollieGatewayCustomerSource(EnhancedTestCase):
    def _donation_for_customer_source(self, *, own_customer=None):
        donation = self.create_test_donation(amount=15.0, mode_of_payment="Mollie", paid=0)
        if own_customer:
            frappe.db.set_value("Donation", donation.name, "mollie_customer_id", own_customer)
        return donation

    def _post_customer_source_probe(self, donation, form_data):
        """Drive the real whitelisted endpoint with the gateway's SDK client stubbed."""
        gw = _bare_gateway(client=_StubClient(payments=_CreatePayments(created=_StubPayment(id="tr_src"))))
        with patch.object(pg.PaymentGatewayFactory, "get_gateway", return_value=gw):
            result = pg.process_donation_payment(
                donation_id=donation.name, payment_method="Mollie", form_data=form_data
            )
        return result, gw.client.payments.last_create_data

    def test_recurring_request_with_a_supplied_customer_creates_no_payment(self):
        donation = self._donation_for_customer_source()
        result, sent = self._post_customer_source_probe(donation, {"recurring_payment": True, "customer_id": FOREIGN_CUSTOMER})
        self.assertIsNone(sent, "no Mollie payment may be created from a request-supplied customer")
        self.assertEqual(result["payment_result"]["status"], "error")

    def test_recurring_request_never_reaches_mollie_even_for_the_donations_own_customer(self):
        donation = self._donation_for_customer_source(own_customer=OWN_CUSTOMER)
        result, sent = self._post_customer_source_probe(donation, {"recurring_payment": True, "customer_id": OWN_CUSTOMER})
        self.assertIsNone(sent)
        self.assertEqual(result["payment_result"]["status"], "error")

    def test_subscription_setup_request_is_refused_with_a_clear_message(self):
        donation = self._donation_for_customer_source(own_customer=OWN_CUSTOMER)
        result, sent = self._post_customer_source_probe(
            donation,
            {"subscription_setup": True, "subscription_interval": "1 month", "customer_id": FOREIGN_CUSTOMER},
        )
        payment_result = result["payment_result"]
        self.assertIsNone(sent, "no Mollie payment may be created for a subscription setup")
        self.assertEqual(payment_result["status"], "error")
        self.assertIn("Subscriptions cannot be set up", payment_result["message"])
        self.assertNotIn("Payment setup failed", payment_result["message"], "a refusal, not a crash")

    def test_subscription_setup_refusal_leaves_the_donation_untouched(self):
        donation = self._donation_for_customer_source()
        before = frappe.db.get_value("Donation", donation.name, "payment_id")
        _result, sent = self._post_customer_source_probe(
            donation, {"subscription_setup": "true", "subscription_interval": "1 month"}
        )
        self.assertIsNone(sent)
        self.assertEqual(frappe.db.get_value("Donation", donation.name, "payment_id"), before)

    def test_one_off_payment_is_unchanged(self):
        donation = self._donation_for_customer_source(own_customer=OWN_CUSTOMER)
        result, sent = self._post_customer_source_probe(donation, {"customer_id": FOREIGN_CUSTOMER})
        self.assertEqual(result["payment_result"]["status"], "redirect_required")
        self.assertNotIn("customerId", sent)
        self.assertNotIn("sequenceType", sent)
        self.assertEqual(sent["metadata"]["reference_docname"], donation.name)


class TestFirstPaymentCarriesTheSubscriptionCurrency(EnhancedTestCase):
    """The webhook builds the subscription from the first payment's metadata, amount AND currency.
    ``CompletePaymentService`` is the only flow that writes that metadata."""

    def test_the_metadata_names_the_currency_of_the_first_payment(self):
        sent = []

        class _Client:
            def create_customer(self, data):
                return SimpleNamespace(id="cst_currencyProbe")

            def create_payment(self, data):
                sent.append(data)
                return SimpleNamespace(
                    id="tr_currencyProbe", checkout_url="https://mollie.example/checkout", amount=data["amount"]
                )

            def get_webhook_url(self):
                return "https://example.com/webhook"

        service = object.__new__(CompletePaymentService)
        service.client = _Client()
        donation = self.create_test_donation(amount=15.0, mode_of_payment="Mollie", paid=0)
        # The donation currency is whatever the app says; make it differ from the usual EUR so a
        # hard-coded "EUR" in the payment or in the metadata cannot pass.
        with patch(
            "verenigingen.verenigingen_payments.mollie.services.complete_payment_service.get_mollie_currency",
            return_value="USD",
        ):
            service.create_recurring_donation_payment(
                donation,
                {
                    "amount": 15.0,
                    "currency": "USD",
                    "return_url": f"{frappe.utils.get_url()}/return",
                    "donor_email": f"currency-{frappe.generate_hash(length=8)}@example.com",
                    "donor_name": "Currency Probe",
                    "subscription_interval": "1 month",
                },
            )
        self.assertEqual(sent[0]["amount"]["currency"], "USD")  # control: the payment itself
        self.assertEqual(sent[0]["metadata"].get("subscription_currency"), "USD")
