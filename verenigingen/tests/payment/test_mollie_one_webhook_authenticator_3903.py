"""
#3903 (slice: Mollie webhook authentication): ONE authenticator, ONE client-IP rule.

* The whitelisted ``mollie_subscription_webhook`` authenticated through a weaker
  same-named ``authenticate_mollie_webhook`` (no rate limit, no webhook-user context).
  It must go through the same authenticator as the payment webhook.
* ``WebhookSecurityManager`` resolved the client IP from the LEFTMOST X-Forwarded-For
  entry (client controlled). It must use the trusted-proxy ``get_client_ip``.

Requests are REAL werkzeug requests, run through Frappe's own ``set_request_ip``; the
real limiter is used. Probe shortcut: ``ip_limit`` is lowered on the real limiter
instance so the test needs 3 calls rather than the production number.
"""

import frappe
from frappe.auth import HTTPRequest
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen_payments.utils import payment_gateways as pg
from verenigingen.verenigingen_payments.utils.webhook_rate_limiter import (
    get_webhook_rate_limiter,
    reset_rate_limiter,
)

PROXY = "127.0.0.1"
REAL_CLIENT = "203.0.113.77"


class _Webhook3903Case(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        reset_rate_limiter()
        self.addCleanup(reset_rate_limiter)
        self._saved = {
            k: getattr(frappe.local, k, None) for k in ("request", "request_ip", "form_dict")
        }
        self.addCleanup(self._restore_3903_state)
        frappe.local.form_dict = frappe._dict({})
        self.expectErrorLog("Security", "Webhook", "Mollie", "Rate Limit")

    def _restore_3903_state(self):
        for k, v in self._saved.items():
            setattr(frappe.local, k, v)

    def _install_3903(self, remote_addr=PROXY, xff=None):
        headers = {"X-Forwarded-For": xff} if xff is not None else {}
        environ = EnvironBuilder(method="POST", path="/x", headers=headers, data=b"{}").get_environ()
        environ["REMOTE_ADDR"] = remote_addr
        frappe.local.request = Request(environ)
        HTTPRequest.__new__(HTTPRequest).set_request_ip()


class TestSubscriptionWebhookUsesTheStrongAuthenticator(_Webhook3903Case):
    def test_subscription_webhook_is_rate_limited_per_trusted_client(self):
        get_webhook_rate_limiter().ip_limit = 3
        outcomes = []
        for n in range(5):
            # leftmost XFF varies (attacker input); trusted client is constant
            self._install_3903(xff=f"198.51.100.{n}, {REAL_CLIENT}")
            _parsed, error = pg._authenticate_and_parse_subscription_payload()
            limited = "Rate limit exceeded" in str((error or {}).get("details", error))
            outcomes.append("limited" if limited else "passed")
        self.assertEqual(outcomes, ["passed"] * 3 + ["limited"] * 2)

    def test_control_distinct_clients_are_not_collapsed(self):
        """A single shared bucket (wrong fix) would limit the 4th distinct client."""
        get_webhook_rate_limiter().ip_limit = 3
        for n in range(4):
            self._install_3903(xff=f"203.0.113.{10 + n}")
            _parsed, error = pg._authenticate_and_parse_subscription_payload()
            self.assertNotIn("Rate limit exceeded", str(error))

    def test_only_one_authenticate_mollie_webhook_is_defined(self):
        import verenigingen.utils.webhook_security as legacy
        import verenigingen.verenigingen_payments.utils.webhook_security as canonical_signature_module
        from verenigingen.verenigingen_payments.mollie.utils import webhook_security as strong

        self.assertTrue(callable(strong.authenticate_mollie_webhook))
        self.assertFalse(hasattr(legacy, "authenticate_mollie_webhook"))
        self.assertFalse(hasattr(canonical_signature_module, "authenticate_mollie_webhook"))


class TestWebhookOriginUsesTheTrustedClientIp(_Webhook3903Case):
    def _manager(self, allowed):
        from verenigingen.verenigingen_payments.mollie.utils.security import WebhookSecurityManager

        mgr = object.__new__(WebhookSecurityManager)
        mgr.settings = {"allowed_ips": allowed}
        return mgr

    def test_spoofed_leftmost_xff_from_a_direct_client_is_refused(self):
        self._install_3903(remote_addr="192.0.2.50", xff="10.1.2.3")
        self.assertFalse(self._manager(["10.0.0.0/8"]).validate_webhook_origin())

    def test_spoofed_leftmost_xff_behind_trusted_proxy_is_refused(self):
        self._install_3903(xff=f"10.1.2.3, {REAL_CLIENT}")
        self.assertFalse(self._manager(["10.0.0.0/8"]).validate_webhook_origin())

    def test_control_real_allowed_client_behind_proxy_is_accepted(self):
        self._install_3903(xff=f"198.51.100.1, {REAL_CLIENT}")
        self.assertTrue(self._manager([REAL_CLIENT]).validate_webhook_origin())

    def test_control_direct_allowed_client_is_accepted(self):
        self._install_3903(remote_addr="10.9.9.9")
        self.assertTrue(self._manager(["10.0.0.0/8"]).validate_webhook_origin())
