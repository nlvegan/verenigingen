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

import json
from unittest.mock import patch

import frappe
from frappe.auth import HTTPRequest
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.harness_logger import get_harness_logger
from verenigingen.tests.support.webhook_service_user import ensure_webhook_service_user
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen_payments.doctype.mollie_settings.mollie_settings import MollieSettings
from verenigingen.verenigingen_payments.mollie.tests.fixtures.webhook_fixtures import sign_payload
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

    def _install_3903(self, remote_addr=PROXY, xff=None, body="{}", signature=None):
        headers = {"X-Forwarded-For": xff} if xff is not None else {}
        if signature:
            headers["X-Mollie-Signature"] = signature
        environ = EnvironBuilder(
            method="POST", path="/x", headers=headers, data=body.encode()
        ).get_environ()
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
            seen = set(frappe.get_all("Error Log", pluck="name"))
            pg._authenticate_and_parse_subscription_payload()
            # the refusal reason is in the Error Log, not in the caller's response
            limited = any(
                "Rate limit exceeded" in (row.error or "")
                for row in frappe.get_all("Error Log", fields=["name", "error"])
                if row.name not in seen
            )
            outcomes.append("limited" if limited else "passed")
        self.assertEqual(outcomes, ["passed"] * 3 + ["limited"] * 2)

    def test_control_distinct_clients_are_not_collapsed(self):
        """A single shared bucket (wrong fix) would limit the 4th distinct client."""
        get_webhook_rate_limiter().ip_limit = 3
        for n in range(4):
            self._install_3903(xff=f"203.0.113.{10 + n}")
            seen = set(frappe.get_all("Error Log", pluck="name"))
            pg._authenticate_and_parse_subscription_payload()
            self.assertFalse(
                [
                    row.name
                    for row in frappe.get_all("Error Log", fields=["name", "error"])
                    if row.name not in seen and "Rate limit exceeded" in (row.error or "")
                ]
            )

    def test_only_one_authenticate_mollie_webhook_is_defined(self):
        import verenigingen.utils.webhook_security as legacy
        import verenigingen.verenigingen_payments.utils.webhook_security as canonical_signature_module
        from verenigingen.verenigingen_payments.mollie.utils import webhook_security as strong

        self.assertTrue(callable(strong.authenticate_mollie_webhook))
        self.assertFalse(hasattr(legacy, "authenticate_mollie_webhook"))
        self.assertFalse(hasattr(canonical_signature_module, "authenticate_mollie_webhook"))


class TestWebhookOriginUsesTheTrustedClientIp(_Webhook3903Case):
    def _manager_3903(self, allowed):
        from verenigingen.verenigingen_payments.mollie.utils.security import WebhookSecurityManager

        mgr = object.__new__(WebhookSecurityManager)
        mgr.settings = {"allowed_ips": allowed}
        return mgr

    def test_spoofed_leftmost_xff_from_a_direct_client_is_refused(self):
        self._install_3903(remote_addr="192.0.2.50", xff="10.1.2.3")
        self.assertFalse(self._manager_3903(["10.0.0.0/8"]).validate_webhook_origin())

    def test_spoofed_leftmost_xff_behind_trusted_proxy_is_refused(self):
        self._install_3903(xff=f"10.1.2.3, {REAL_CLIENT}")
        self.assertFalse(self._manager_3903(["10.0.0.0/8"]).validate_webhook_origin())

    def test_control_real_allowed_client_behind_proxy_is_accepted(self):
        self._install_3903(xff=f"198.51.100.1, {REAL_CLIENT}")
        self.assertTrue(self._manager_3903([REAL_CLIENT]).validate_webhook_origin())

    def test_control_direct_allowed_client_is_accepted(self):
        self._install_3903(remote_addr="10.9.9.9")
        self.assertTrue(self._manager_3903(["10.0.0.0/8"]).validate_webhook_origin())


SECRET_3903 = "whsec_3903_refusal_channel_secret"
PING_3903 = json.dumps({"resource": "event", "type": "hook.ping"})


class TestSubscriptionRefusalChannels(_Webhook3903Case):
    """Accepted vs refused subscription webhook, compared on every response channel.

    A refusal must not reach the caller's ``message_log`` (it is serialised into
    ``_server_messages``) and must carry the same response shape whatever refused it.
    Probe shortcut: the webhook secret is patched at ``MollieSettings.get_webhook_secret``
    (the config seam); signature verification itself is real. The no-webhook-user case
    blanks only the READ of Verenigingen Payments Settings.webhook_user.
    """

    def _probe_channels_3903(self, label, *, signature, remote="198.51.100.20"):
        caller = frappe.session.user
        before_log = len(frappe.local.message_log or [])
        before_rows = set(frappe.get_all("Error Log", pluck="name"))
        self._install_3903(remote_addr=remote, body=PING_3903, signature=signature)
        frappe.local.response = frappe._dict()
        result = pg.mollie_subscription_webhook()
        rows = [
            r.method
            for r in frappe.get_all("Error Log", fields=["name", "method"])
            if r.name not in before_rows
        ]
        observed = {
            "case": label,
            "http_status": frappe.local.response.get("http_status_code", 200),
            "status": result.get("status"),
            "message": result.get("message"),
            "keys": sorted(result),
            "message_log_added": len(frappe.local.message_log or []) - before_log,
            "error_log_titles": sorted(rows),
        }
        get_harness_logger("refusal_channels_3903").warning("CHANNELS %s", json.dumps(observed))
        frappe.set_user(caller)  # the authenticator switched to the webhook user
        return observed

    @staticmethod
    def _webhook_user_unset_3903():
        """Make the webhook_user setting read as blank WITHOUT writing it.

        Mock justified: only the read is intercepted. Writing the real setting leaked:
        the code under test commits (Error Log / security event), so the blank survived
        the harness rollback and broke every later webhook test on the site.
        """
        real = frappe.db.get_single_value

        def read(doctype, field, *args, **kwargs):
            if (doctype, field) == ("Verenigingen Payments Settings", "webhook_user"):
                return ""
            return real(doctype, field, *args, **kwargs)

        return patch.object(frappe.db, "get_single_value", side_effect=read)

    def setUp(self):
        super().setUp()
        ensure_webhook_service_user()
        frappe.db.set_single_value("Mollie Settings", "test_mode", 0)
        frappe.clear_document_cache("Mollie Settings", "Mollie Settings")
        patcher = patch.object(MollieSettings, "get_webhook_secret", return_value=SECRET_3903)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.expectErrorLog("Webhook", "Mollie", "Security", "Rate Limit", "Service")

    def test_refusals_share_one_shape_and_reveal_nothing_to_the_caller(self):
        good = sign_payload(PING_3903, SECRET_3903)
        accepted = self._probe_channels_3903("accepted", signature=good)
        bad_signature = self._probe_channels_3903("bad_signature", signature=sign_payload(PING_3903, "wrong"))
        get_webhook_rate_limiter().ip_limit = 1
        self._probe_channels_3903("limiter_first_call", signature=good, remote="198.51.100.21")
        limited = self._probe_channels_3903("rate_limited", signature=good, remote="198.51.100.21")
        with self._webhook_user_unset_3903():
            no_user = self._probe_channels_3903("no_webhook_user", signature=good, remote="198.51.100.22")

        self.assertEqual(accepted["status"], "success", "control: a good signature is accepted")
        for refused in (bad_signature, limited, no_user):
            self.assertEqual(refused["status"], "error", refused)
            self.assertEqual(refused["message"], "Webhook authentication failed", refused)
            self.assertEqual(refused["http_status"], accepted["http_status"], refused)
            # the reason (limiter state, service-user config text) belongs in the Error Log only
            self.assertNotIn("details", refused["keys"], refused)
            self.assertEqual(refused["message_log_added"], 0, refused)
            self.assertTrue(refused["error_log_titles"], f"refusal left no Error Log row: {refused}")
        self.assertEqual(
            {tuple(o["keys"]) for o in (bad_signature, limited, no_user)},
            {tuple(bad_signature["keys"])},
            "refusals differ in response shape",
        )

    def test_a_repeated_bad_signature_is_recorded_identically_every_time(self):
        """The row count of a refusal must not depend on an open once-per-hour dedupe window.

        Two refusals for the same reason used to write 2 rows then 1, so a non-ASCII and a
        wrong ASCII signature (#1164) differed by call order alone. Same IP, same reason.
        """
        frappe.cache.delete_keys("mollie_signature_failed:")
        bad = sign_payload(PING_3903, "wrong")
        rows = [
            self._probe_channels_3903(f"bad_signature_{i}", signature=bad)["error_log_titles"]
            for i in range(3)
        ]
        self.assertTrue(rows[0], "control: a refusal writes at least one Error Log row")
        self.assertEqual(rows[1], rows[0])
        self.assertEqual(rows[2], rows[0])
