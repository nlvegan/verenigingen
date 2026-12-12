"""
Tests for the legacy helper functions in payment_webhook.py.

Target: verenigingen/verenigingen_payments/mollie/api/payment_webhook.py

These functions are largely pure logic operating on Mollie payment objects /
dicts; they are tested directly with SimpleNamespace payment doubles. The
amount-validation function (_validate_payment_amount) raises frappe.throw for
invalid amounts, which is real business behaviour we assert on.
"""

import unittest
from types import SimpleNamespace

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.verenigingen_payments.mollie.api import payment_webhook as pw


def _payment(**kwargs):
    defaults = dict(
        id="tr_test",
        status="paid",
        amount={"value": "25.00", "currency": "EUR"},
        method="ideal",
        customer_id=None,
        mandate_id=None,
        subscription_id=None,
        created_at=None,
        paid_at=None,
        description=None,
        metadata={},
        sequence_type=None,
    )
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


class TestValidatePaymentAmount(FrappeTestCase):
    def test_valid_dict_amount(self):
        self.assertEqual(pw._validate_payment_amount(_payment(amount={"value": "42.00"})), 42.0)

    def test_valid_object_amount(self):
        amt = SimpleNamespace(value="13.37")
        self.assertEqual(pw._validate_payment_amount(_payment(amount=amt)), 13.37)

    def test_none_payment_returns_zero(self):
        self.assertEqual(pw._validate_payment_amount(None), 0.0)

    def test_missing_amount_returns_zero(self):
        p = _payment(amount=None)
        self.assertEqual(pw._validate_payment_amount(p), 0.0)

    def test_zero_amount_raises(self):
        with self.assertRaises(frappe.ValidationError):
            pw._validate_payment_amount(_payment(amount={"value": "0.00"}))

    def test_negative_amount_raises(self):
        with self.assertRaises(frappe.ValidationError):
            pw._validate_payment_amount(_payment(amount={"value": "-5.00"}))

    def test_unknown_amount_format_returns_zero(self):
        p = _payment(amount=object())
        self.assertEqual(pw._validate_payment_amount(p), 0.0)

    def test_large_amount_still_processed(self):
        # Over MAX_REASONABLE_AMOUNT logs a warning but still returns the value.
        self.assertEqual(pw._validate_payment_amount(_payment(amount={"value": "250000.00"})), 250000.0)


if __name__ == "__main__":
    unittest.main()
