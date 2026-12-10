"""
Tier-1 unit tests for the pure helper functions in the Mollie payment webhook
handler and the webhook utilities module.

Covers:
  verenigingen/verenigingen_payments/mollie/api/payment_webhook.py
    - _validate_payment_amount()          (amount validation / range checks)

  verenigingen/verenigingen_payments/mollie/utils/webhook_utilities.py
    - standardized_webhook_response()

These are pure functions over plain data. Mollie payment objects are stood in
with SimpleNamespace stubs (the SDK boundary). _validate_payment_amount uses
frappe.throw for invalid input, so those branches are asserted via the real
frappe.ValidationError — no frappe internals are mocked.
"""

import unittest
from types import SimpleNamespace

import frappe

from verenigingen.verenigingen_payments.mollie.api.payment_webhook import (
    _validate_payment_amount,
)
from verenigingen.verenigingen_payments.mollie.utils.webhook_utilities import (
    standardized_webhook_response,
)


class TestValidatePaymentAmount(unittest.TestCase):
    """_validate_payment_amount — extraction + range validation."""

    def test_valid_dict_amount(self):
        payment = SimpleNamespace(id="tr_1", amount={"value": "12.34", "currency": "EUR"})
        self.assertEqual(_validate_payment_amount(payment), 12.34)

    def test_valid_object_amount(self):
        payment = SimpleNamespace(id="tr_1", amount=SimpleNamespace(value="9.99"))
        self.assertEqual(_validate_payment_amount(payment), 9.99)

    def test_none_payment_returns_zero(self):
        self.assertEqual(_validate_payment_amount(None), 0.0)

    def test_missing_amount_returns_zero(self):
        payment = SimpleNamespace(id="tr_1", amount=None)
        self.assertEqual(_validate_payment_amount(payment), 0.0)

    def test_zero_amount_raises(self):
        payment = SimpleNamespace(id="tr_1", amount={"value": "0.00", "currency": "EUR"})
        with self.assertRaises(frappe.ValidationError):
            _validate_payment_amount(payment)

    def test_negative_amount_raises(self):
        payment = SimpleNamespace(id="tr_1", amount={"value": "-5.00", "currency": "EUR"})
        with self.assertRaises(frappe.ValidationError):
            _validate_payment_amount(payment)

    def test_large_amount_processed(self):
        # > €100,000 is logged but still returned (not rejected)
        payment = SimpleNamespace(id="tr_big", amount={"value": "150000.00", "currency": "EUR"})
        self.assertEqual(_validate_payment_amount(payment), 150000.0)


class TestStandardizedWebhookResponse(unittest.TestCase):
    def test_basic_shape(self):
        resp = standardized_webhook_response("success", "done", payment_id="tr_1")
        self.assertEqual(resp["status"], "success")
        self.assertEqual(resp["message"], "done")
        self.assertEqual(resp["payment_id"], "tr_1")
        self.assertIn("timestamp", resp)


if __name__ == "__main__":
    unittest.main()
