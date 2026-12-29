"""#3734: the three allow_guest SEPA Zabbix endpoints had no token check.

Dispatched AS GUEST through frappe.handler.execute_cmd with a real werkzeug Request, so
the whitelist, @public_api and the real ``is_valid_request`` all run (no patching of the
auth). The refusal is compared with the sibling endpoint's
(``monitoring.zabbix_integration.get_metrics_for_zabbix``) on every channel: exception
type, message, message_log and Error Log rows.

Usage:
    PYTHONPATH=<worktree> bench --site test_site_5 run-tests --app verenigingen \
        --module verenigingen.tests.sepa.test_sepa_zabbix_guest_auth_3734
"""

import itertools
from contextlib import contextmanager

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.mollie_client_test_isolation import mollie_refuses_the_key

BASE = "verenigingen.verenigingen_payments.utils.sepa_zabbix_enhanced."
SEPA_CMDS = (
    BASE + "get_sepa_zabbix_metrics",
    BASE + "get_sepa_zabbix_discovery",
    BASE + "get_enhanced_metrics_for_zabbix",
)
SIBLING_CMD = "verenigingen.monitoring.zabbix_integration.get_metrics_for_zabbix"
TOKEN = "zabbix-token-3734"
_ip = itertools.count(1)


@contextmanager
def _site_conf_3734(**values):
    # Mock justified: execution-context assignment (frappe.conf) for site config keys that
    # production reads from site_config.json; restored in the finally.
    missing = object()
    previous = {k: frappe.conf.get(k, missing) for k in values}
    frappe.conf.update(values)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is missing:
                frappe.conf.pop(key, None)
            else:
                frappe.conf[key] = value


class TestSepaZabbixGuestAuth3734(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(frappe.set_user, "Administrator")

    def _dispatch_3734(self, cmd, token=None, user="Guest"):
        """Dispatch ``cmd`` as ``user`` (default Guest); returns every channel the caller can see."""
        headers = {"X-Zabbix-Token": token} if token else {}
        env = EnvironBuilder(
            path=f"/api/method/{cmd}",
            method="GET",
            headers=headers,
            environ_overrides={"REMOTE_ADDR": f"10.34.{next(_ip) % 250}.{(next(_ip) % 250) + 1}"},
        ).get_environ()
        original_user = frappe.session.user
        frappe.set_user(user)
        frappe.local.request = Request(env)
        frappe.local.form_dict = frappe._dict()
        frappe.local.response = frappe._dict()
        frappe.local.message_log = []
        errors_before = frappe.db.count("Error Log")
        result, exc = None, None
        try:
            with _site_conf_3734(zabbix_api_token=TOKEN, zabbix_allowed_ips=[], zabbix_allow_guest=False):
                result = frappe.handler.execute_cmd(cmd)
        except Exception as e:
            exc = e
        finally:
            seen = {
                "result": result,
                "exc_type": type(exc).__name__ if exc else None,
                "exc_msg": str(exc) if exc else None,
                "message_log": list(frappe.local.message_log or []),
                "error_logs": frappe.db.count("Error Log") - errors_before,
            }
            frappe.set_user(original_user)
        return seen

    def test_guest_without_token_is_refused_like_the_sibling(self):
        sibling = self._dispatch_3734(SIBLING_CMD)
        self.assertEqual(sibling["exc_type"], "PermissionError")
        self.assertEqual(sibling["exc_msg"], "Unauthorized monitoring request")
        for cmd in SEPA_CMDS:
            with self.subTest(cmd=cmd):
                self.assertEqual(self._dispatch_3734(cmd), sibling)

    def test_guest_with_wrong_token_is_refused_like_the_sibling(self):
        sibling = self._dispatch_3734(SIBLING_CMD, token="wrong-token")
        self.assertEqual(sibling["exc_type"], "PermissionError")
        for cmd in SEPA_CMDS:
            with self.subTest(cmd=cmd):
                self.assertEqual(self._dispatch_3734(cmd, token="wrong-token"), sibling)

    def test_valid_token_still_gets_metrics(self):
        """Control: a poller presenting the configured token is served."""
        mollie_refuses_the_key(self)  # the enhanced metrics read the Mollie balance
        metrics = self._dispatch_3734(SEPA_CMDS[0], token=TOKEN)
        self.assertIsNone(metrics["exc_type"], metrics)
        self.assertEqual(metrics["result"]["status"], "success")
        self.assertIn("sepa.batch.count.total", metrics["result"]["metrics"])

        discovery = self._dispatch_3734(SEPA_CMDS[1], token=TOKEN)
        self.assertIsNone(discovery["exc_type"], discovery)
        self.assertIn("data", discovery["result"])

        # The sibling's get_metrics_for_zabbix (scripts/monitoring) swallows a pre-existing
        # `get_value(..., "SUM(amount)")` error and returns its fallback metrics; not this issue.
        self.expectErrorLog("SQL functions are not allowed as strings")
        enhanced = self._dispatch_3734(SEPA_CMDS[2], token=TOKEN)
        self.assertIsNone(enhanced["exc_type"], enhanced)
        self.assertEqual(enhanced["result"]["status"], "success")
        self.assertTrue(enhanced["result"].get("enhanced"))
        self.assertIn("sepa.batch.count.total", enhanced["result"]["metrics"])

    # ---- #3743: a logged-in session needs a staff role, not just a login ----------

    def _user_3734(self, email, roles):
        user = self.create_test_user(email, roles=roles)
        return user.name if hasattr(user, "name") else email

    def test_member_session_is_refused_identically_to_guest(self):
        member = self._user_3734("zabbix-member-3734@example.com", ["Verenigingen Member"])
        self.assertNotIn("System Manager", frappe.get_roles(member))
        for cmd in (SIBLING_CMD,) + SEPA_CMDS:
            with self.subTest(cmd=cmd):
                guest = self._dispatch_3734(cmd)
                as_member = self._dispatch_3734(cmd, user=member)
                self.assertEqual(guest["exc_type"], "PermissionError")
                self.assertEqual(as_member, guest)

    def test_member_session_with_an_unrelated_role_is_refused(self):
        """Plausible wrong fix: 'has any role' instead of 'has a staff role'."""
        other = self._user_3734("zabbix-other-3734@example.com", ["Verenigingen Member", "Website Manager"])
        for cmd in SEPA_CMDS:
            with self.subTest(cmd=cmd):
                self.assertEqual(self._dispatch_3734(cmd, user=other)["exc_type"], "PermissionError")

    def test_staff_session_still_gets_metrics(self):
        """Control. Probe shortcut: the staff role is assigned directly, not via a staff Team."""
        mollie_refuses_the_key(self)  # the enhanced metrics read the Mollie balance
        staff = self._user_3734("zabbix-staff-3734@example.com", ["Verenigingen Staff"])
        for cmd in SEPA_CMDS:
            with self.subTest(cmd=cmd):
                self.expectErrorLog("SQL functions are not allowed as strings")
                seen = self._dispatch_3734(cmd, user=staff)
                self.assertIsNone(seen["exc_type"], seen)
