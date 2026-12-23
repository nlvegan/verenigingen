"""MollieGateway.process_payment never takes a payment-method owner from request data.

The Mollie customer a charge is attached to comes from the server-side record the payment
belongs to (the Donation's own ``mollie_customer_id``), never from ``form_data``. The Mollie
client is stubbed at the SDK boundary (no network, no credentials); every assertion is on the
payload that WOULD be sent. The entry point is the whitelisted ``process_donation_payment``.

Shortcut, disclosed: the Donation's stored customer id is written with ``db.set_value`` in
place of the checkout flow that normally stores it.
"""

import frappe

from unittest.mock import patch

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_payment_gateways_coverage import (
    _bare_gateway,
    _CreatePayments,
    _StubClient,
    _StubPayment,
)
from verenigingen.verenigingen_payments.utils import payment_gateways as pg

OWN_CUSTOMER = "cst_ownRecord1"
FOREIGN_CUSTOMER = "cst_notThisDonors"


class TestMollieGatewayCustomerSource(EnhancedTestCase):
    def _donation_for_customer_source(self, *, own_customer=None):
        donation = self.create_test_donation_for_customer_source(amount=15.0, mode_of_payment="Mollie", paid=0)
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

    def test_first_payment_ignores_a_supplied_customer(self):
        donation = self._donation_for_customer_source(own_customer=OWN_CUSTOMER)
        _result, sent = self._post_customer_source_probe(
            donation,
            {"subscription_setup": True, "subscription_interval": "1 month", "customer_id": FOREIGN_CUSTOMER},
        )
        self.assertEqual(sent["customerId"], OWN_CUSTOMER)
        self.assertEqual(sent["metadata"]["customer_id"], OWN_CUSTOMER)
        self.assertEqual(sent["sequenceType"], "first")

    def test_first_payment_without_a_stored_customer_carries_no_customer(self):
        donation = self._donation_for_customer_source()
        _result, sent = self._post_customer_source_probe(
            donation,
            {"subscription_setup": True, "subscription_interval": "1 month", "customer_id": FOREIGN_CUSTOMER},
        )
        self.assertIsNotNone(sent, "the first payment itself is still created")
        self.assertNotIn("customerId", sent)
        self.assertNotIn("customer_id", sent["metadata"])
        self.assertNotIn(FOREIGN_CUSTOMER, repr(sent))

    def test_one_off_payment_is_unchanged(self):
        donation = self._donation_for_customer_source(own_customer=OWN_CUSTOMER)
        result, sent = self._post_customer_source_probe(donation, {"customer_id": FOREIGN_CUSTOMER})
        self.assertEqual(result["payment_result"]["status"], "redirect_required")
        self.assertNotIn("customerId", sent)
        self.assertNotIn("sequenceType", sent)
        self.assertEqual(sent["metadata"]["reference_docname"], donation.name)
