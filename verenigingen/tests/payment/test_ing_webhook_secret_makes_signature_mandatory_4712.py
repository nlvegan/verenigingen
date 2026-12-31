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
WARNING_TITLE = "ING Checkout Webhook accepted without a secret key"
UNREADABLE_TITLE = "ING Checkout Webhook secret key cannot be read"
UNLISTED_IP = "192.0.2.99"
UNREADABLE_KEY = "webhook_error_log_once:" + hashlib.sha256(
    f"{UNREADABLE_TITLE}|secret_unreadable".encode()
).hexdigest()  # the key log_error_once derives, so the once-per-window row can be asserted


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
        for key in (WARNING_KEY, UNREADABLE_KEY):
            frappe.cache.delete_value(key)
            self.addCleanup(frappe.cache.delete_value, key)
        self.addCleanup(frappe.cache.delete_keys, "ing_signature_failed:")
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
        elif signature == "empty":
            headers["X-Pay-Signature"] = ""
        elif signature == "blank":
            headers["X-Pay-Signature"] = "   "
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

    def test_an_empty_or_blank_signature_from_a_listed_address_is_refused_like_a_wrong_one(self):
        for kind in ("PAY", "MD", "DD"):
            for mode in ("empty", "blank"):
                with self.subTest(kind=kind, mode=mode):
                    ident, refused = self._deliver(kind, signature=mode, ip=PAYNL_IP)
                    self.assertFalse(self._processed(kind, ident))
                    _, wrong = self._deliver(kind, signature="wrong", ip=PAYNL_IP)
                    self.assertEqual(refused, wrong)
                    self.assertEqual(refused[1], 401)

    def test_verify_refuses_an_empty_string_signature_from_a_listed_address(self):
        """The handler turns an empty header into None; the check itself must refuse "" too."""
        from verenigingen.verenigingen_payments.ing_checkout.utils import webhook_security as ws

        with patch(f"{SEC}.get_request_ip", return_value=PAYNL_IP):  # Mock justified: request plumbing
            for signature in ("", "   ", None):
                with self.subTest(signature=signature), self.assertRaises(ws.INGCheckoutWebhookError):
                    ws.verify_ing_checkout_webhook(b"{}", signature)

    # -- a secret that cannot be read is not "no secret" -----------------------------------------

    def _corrupt_stored_secret(self):
        """A REAL undecryptable value of our own in __Auth (restored by the cleanup in setUp)."""
        frappe.db.sql(
            "update `__Auth` set password=%s where doctype=%s and name=%s and fieldname=%s",
            ("not-a-valid-token", "Verenigingen Payments Settings", "Verenigingen Payments Settings",
             "ing_checkout_webhook_secret"),
        )

    def _assert_all_endpoints_answer_503_and_process_nothing(self):
        before_rows = frappe.db.count("Error Log", {"method": UNREADABLE_TITLE})
        for kind in ("PAY", "MD", "DD"):
            for _ in range(2):
                with self.subTest(kind=kind):
                    ident, (body, status, messages) = self._deliver(kind, signature="none", ip=PAYNL_IP)
                    self.assertEqual((status, body, messages), (503, {"status": "error"}, []))
                    self.assertFalse(self._processed(kind, ident))
                    self.assertEqual(frappe.session.user, "Guest")
        self.assertEqual(
            frappe.db.count("Error Log", {"method": UNREADABLE_TITLE}) - before_rows, 1, "one row per window"
        )
        self.assertEqual(frappe.db.count("Error Log", {"method": WARNING_TITLE}), self._warnings_before)

    def test_a_stored_secret_that_cannot_be_decrypted_is_refused_with_a_503_not_accepted_on_the_address(self):
        self.expectErrorLog(UNREADABLE_TITLE)
        self._warnings_before = frappe.db.count("Error Log", {"method": WARNING_TITLE})
        frappe.cache.delete_value(UNREADABLE_KEY)
        self._corrupt_stored_secret()
        self._assert_all_endpoints_answer_503_and_process_nothing()

    def test_a_failing_settings_read_is_refused_with_a_503_not_accepted_on_the_address(self):
        """Fault injection: the settings read raises (the real failure modes need a broken database)."""
        self.expectErrorLog(UNREADABLE_TITLE)
        self._warnings_before = frappe.db.count("Error Log", {"method": WARNING_TITLE})
        frappe.cache.delete_value(UNREADABLE_KEY)
        with patch(f"{SEC}.get_payments_settings", side_effect=RuntimeError("boom")):  # Mock justified: fault
            self._assert_all_endpoints_answer_503_and_process_nothing()

    def test_the_unreadable_value_is_not_written_to_the_error_log(self):
        self.expectErrorLog(UNREADABLE_TITLE)
        frappe.cache.delete_value(UNREADABLE_KEY)
        self._corrupt_stored_secret()
        self._deliver("PAY", signature="none", ip=PAYNL_IP)
        text = frappe.db.get_value("Error Log", {"method": UNREADABLE_TITLE}, "error")
        self.assertTrue(text)
        self.assertNotIn("not-a-valid-token", text)
        self.assertNotIn(self.secret, text)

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
