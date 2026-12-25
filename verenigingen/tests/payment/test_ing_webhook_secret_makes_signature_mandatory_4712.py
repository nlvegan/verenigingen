"""A configured ING secret key makes the signature mandatory on all three ING webhooks (#4712).

Everything goes through Frappe's real dispatch as Guest with a real werkzeug Request and a real
HMAC. Only the Pay.nl address-list fetch is stubbed. The secret is a made-up value written with
``set_encrypted_password`` (as ``test_ing_ponto_webhook_response_minimal`` does) and removed on
cleanup; no stored secret is read.
"""

import hashlib
import hmac
import json
from unittest.mock import patch

import frappe

from verenigingen.tests.payment.test_ing_ponto_webhook_response_minimal import (
    ING,
    PAYNL_IP,
    SEC,
    _GuestWebhookCase,
)

WARNING_KEY = "ing_webhook_no_secret_warning"
WARNING_TITLE = "ING Checkout webhook accepted without a secret key"
UNLISTED_IP = "192.0.2.99"


class TestIngSecretMakesSignatureMandatory4712(_GuestWebhookCase):
    def setUp(self):
        super().setUp()
        self.expectErrorLog(WARNING_TITLE)
        self.secret = "s3cret-" + frappe.generate_hash(length=8)
        self._set_ing_secret(self.secret)
        self.addCleanup(self._set_ing_secret, None)
        patcher = patch(f"{SEC}.fetch_paynl_ip_addresses", return_value=[PAYNL_IP])  # Mock justified: Pay.nl HTTP
        patcher.start()
        self.addCleanup(patcher.stop)
        frappe.cache.delete_value(WARNING_KEY)
        self.addCleanup(frappe.cache.delete_value, WARNING_KEY)
        self.suffix = frappe.generate_hash(length=8)

    # -- one delivery per endpoint -------------------------------------------------------------

    def _order(self, kind):
        ident = f"{kind}-4712SIG-{self.suffix}"
        return ident, {"id": ident, "object": {"id": ident, "reference": "nope", "status": {"code": 100},
                                               "amount": {"value": 2500, "currency": "EUR"}}}

    def _known_debit(self, ident):
        from verenigingen.verenigingen_payments.doctype.ing_checkout_transaction.ing_checkout_transaction import (
            get_or_create_transaction,
        )

        get_or_create_transaction(transaction_id=ident, amount=1)

    def _deliver(self, kind, *, signature, ip):
        ident, payload = self._order(kind)
        if kind == "DD":
            self._known_debit(ident)
        handler = {"PAY": "handle_payment", "MD": "handle_mandate", "DD": "handle_direct_debit"}[kind]
        raw = json.dumps(payload).encode()
        headers = {}
        if signature == "valid":
            headers["X-Pay-Signature"] = hmac.new(self.secret.encode(), raw, hashlib.sha256).hexdigest()
        elif signature == "wrong":
            headers["X-Pay-Signature"] = "00" * 32
        result = self._post(f"{ING}.{handler}", raw=raw, headers=headers, ip=ip)
        return ident, result

    def _processed(self, kind, ident):
        """True when the delivery reached the business code (the user switch happened)."""
        if kind == "PAY":
            return bool(frappe.db.exists("ING Checkout Transaction", {"transaction_id": ident}))
        if kind == "DD":
            return frappe.db.get_value("ING Checkout Transaction", {"transaction_id": ident}, "status") != "Pending"
        return bool(frappe.db.exists("Webhook Processing Log", {"webhook_id": ident}))

    # -- refusals ------------------------------------------------------------------------------

    def test_a_missing_signature_from_a_listed_address_is_refused_like_a_wrong_one(self):
        for kind in ("PAY", "MD", "DD"):
            with self.subTest(kind=kind):
                ident, missing = self._deliver(kind, signature="none", ip=PAYNL_IP)
                self.assertFalse(self._processed(kind, ident), "nothing was processed")
                self.assertEqual(frappe.session.user, "Guest")
                _, wrong = self._deliver(kind, signature="wrong", ip=PAYNL_IP)
                self.assertEqual(missing[1], 401)
                self.assertEqual(missing, wrong, "body, status and message_log are those of a wrong signature")
                self.assertEqual(missing[2], [])

    # -- controls ------------------------------------------------------------------------------

    def test_control_a_valid_signature_is_processed_from_a_listed_and_from_an_unlisted_address(self):
        for kind in ("PAY", "MD", "DD"):
            for ip in (PAYNL_IP, UNLISTED_IP):
                with self.subTest(kind=kind, ip=ip):
                    ident, (body, status, _) = self._deliver(kind, signature="valid", ip=ip)
                    self.assertEqual((status, body), (200, {"status": "ok"}))
                    if kind != "MD":  # an unknown mandate id is acked without a row of its own
                        self.assertTrue(self._processed(kind, ident))

    def test_control_without_a_secret_a_listed_address_is_still_accepted(self):
        self._set_ing_secret(None)
        for kind in ("PAY", "DD"):
            with self.subTest(kind=kind):
                ident, (body, status, _) = self._deliver(kind, signature="none", ip=PAYNL_IP)
                self.assertEqual((status, body), (200, {"status": "ok"}))
                self.assertTrue(self._processed(kind, ident))

    def test_control_without_a_secret_an_unlisted_address_is_refused(self):
        self._set_ing_secret(None)
        for kind in ("PAY", "MD", "DD"):
            with self.subTest(kind=kind):
                ident, (body, status, _) = self._deliver(kind, signature="none", ip=UNLISTED_IP)
                self.assertEqual(status, 401)
                self.assertFalse(self._processed(kind, ident))

    def test_without_a_secret_the_warning_is_written_once_not_per_delivery(self):
        self._set_ing_secret(None)
        before = frappe.db.count("Error Log", {"method": WARNING_TITLE})
        for _ in range(3):
            self._deliver("PAY", signature="none", ip=PAYNL_IP)
        self.assertEqual(frappe.db.count("Error Log", {"method": WARNING_TITLE}) - before, 1)

    def test_with_a_secret_no_warning_is_written(self):
        before = frappe.db.count("Error Log", {"method": WARNING_TITLE})
        self._deliver("PAY", signature="valid", ip=PAYNL_IP)
        self.assertEqual(frappe.db.count("Error Log", {"method": WARNING_TITLE}), before)
