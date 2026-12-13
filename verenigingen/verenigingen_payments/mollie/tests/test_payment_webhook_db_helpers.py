"""
DB-integration tests (Tier-2) for the database-backed helpers still left in
mollie/api/payment_webhook.py, exercised against the real database via the Enhanced
Test Factory with NO mocks of the logic under test.

The donation-writing cluster (get_appropriate_cost_center, update_donation_with_mollie_data,
update_donation_payment_history, create_payment_entry_for_donation) had no non-test caller and
was deleted in #4167. Live equivalents: cost_center_resolver (test_cost_center_resolver.py),
PaymentEntryFactory (test_payment_entry_factory_db.py) and the unified webhook service.

Targets:
- check_payment_processing_status_by_id  (idempotency status probe)
- _validate_webhook_signature            (HMAC validation, PermissionError path)
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.mollie.api.payment_webhook import (
    _validate_webhook_signature,
    check_payment_processing_status_by_id,
)
from verenigingen.verenigingen_payments.mollie.tests.fixtures.webhook_fixtures import (
    install_fake_request,
    mollie_settings_override,
    sign_payload,
)


class TestCheckPaymentProcessingStatusById(EnhancedTestCase):
    def test_no_donation_for_id_reports_incomplete(self):
        status = check_payment_processing_status_by_id("tr_does_not_exist_999")
        self.assertFalse(status["all_complete"])
        self.assertIn("No donation found", status["message"])


class TestValidateWebhookSignaturePaymentWebhook(EnhancedTestCase):
    """payment_webhook._validate_webhook_signature — strict HMAC path that REQUIRES
    a signature header (distinct from the lenient verify_mollie_webhook_signature)."""

    PAYLOAD = '{"id":"tr_pw_sig_1","status":"paid"}'
    SECRET = "whsec_payment_webhook_sig"

    def test_valid_signature_passes(self):
        with mollie_settings_override(test_mode=True, webhook_secret=self.SECRET):
            sig = sign_payload(self.PAYLOAD, self.SECRET)
            with install_fake_request(self.PAYLOAD, sig):
                # Should not raise.
                _validate_webhook_signature()

    def test_missing_signature_header_raises_permission_error(self):
        with mollie_settings_override(test_mode=True, webhook_secret=self.SECRET):
            with install_fake_request(self.PAYLOAD, None):
                with self.assertRaises(frappe.PermissionError):
                    _validate_webhook_signature()

    def test_invalid_signature_raises_permission_error(self):
        with mollie_settings_override(test_mode=True, webhook_secret=self.SECRET):
            with install_fake_request(self.PAYLOAD, "sha256=deadbeef"):
                with self.assertRaises(frappe.PermissionError):
                    _validate_webhook_signature()
