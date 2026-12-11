# Copyright (c) 2026, Verenigingen
# License: MIT

"""
#2569: the public donation form must not let a donor-supplied URL become the payer's redirect
destination. ``success_url`` / ``cancel_url`` used to be guest-supplied and ended up in the
gateway's form_data as ``redirect_url`` / ``cancel_url``; no gateway reads them today, but the
first one that did would have made a guest-chosen URL the payer's destination.

(This was the second half of ``test_initiate_payment_ownership.py``. The first half drove the
guest ``hooks.api.initiate_payment`` endpoint, deleted in #2237; this test goes through
``public_donation_service`` and never touched that endpoint, so it stays.)

The gateway boundary is stubbed, so a leaked URL would be visible in the stub's recorded calls.
"""

from unittest.mock import patch

import frappe
from frappe.utils import today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.gateway_stub import stub_redirect_gateway as _stub_gateway

_GATEWAY_FACTORY_PATH = (
    "verenigingen.verenigingen_payments.utils.payment_gateways.PaymentGatewayFactory.get_gateway"
)
_EVIL_URL = "https://evil.example/phish"


class TestPublicDonationFormCannotChooseTheRedirectDestination(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        patcher = patch(
            "verenigingen.verenigingen_payments.hooks.payment_hook.PaymentHook._get_mollie_config",
            return_value={"available": True, "subscriptions_enabled": True, "test_mode": True},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _owned_donation(self, donor_email, amount=20.0):
        donor = self.create_test_donor(donor_email=donor_email)
        doc = frappe.get_doc(
            {
                "doctype": "Donation",
                "donor": donor.name,
                "donation_date": today(),
                "amount": amount,
                "mode_of_payment": "Mollie",
                "status": "One-time",
                "donation_purpose_type": "General",
                "paid": 0,
            }
        )
        doc.insert()
        return doc

    def test_the_public_donation_form_cannot_inject_urls(self):
        """The writer: public_donation_service filled redirect_urls from the donor form."""
        from verenigingen.services.donation.public_donation_service import get_public_donation_service

        donor_email = f"owner-{frappe.generate_hash()[:8]}@example.com"
        donation = self._owned_donation(donor_email)
        form_data = frappe._dict(
            {
                "payment_method": "Mollie",
                "donor_email": donor_email,
                "donor_name": "Someone",
                "success_url": _EVIL_URL,
                "cancel_url": _EVIL_URL + "/cancel",
            }
        )
        gateway = _stub_gateway()
        with patch(_GATEWAY_FACTORY_PATH, return_value=gateway):
            get_public_donation_service().process_payment_method(donation, form_data)

        # Control: the gateway WAS reached, so the absence below is not a skipped call.
        gateway.process_payment.assert_called_once()
        self.assertNotIn("evil.example", repr(gateway.mock_calls))
