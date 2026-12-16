"""`get_webhook_credentials_manual` is gated at CRITICAL, not HIGH (#2774, maintainer ruling).

It was `high_security_api(operation_type=ADMIN)`: the HIGH tier admits Verenigingen Staff, so the
ADMIN label gated nothing. It now uses `critical_api(operation_type=ADMIN)`.

Dispatch is real (frappe.handler.execute_cmd, werkzeug POST, in_test off, developer_mode pinned to 0 so
the framework's refusal text is the one CI sees; test_site_6 runs developer_mode=1). The staff user
holds the Verenigingen Staff profile, which clears HIGH, so the tier check is the only thing that can
refuse; the message must be the framework's own. The admin (Verenigingen Administrator + System Manager,
through the real User.role_profiles save path) is the control. Probe shortcut: none.
"""

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.utils.base import VereningingenTestCase

CMD = "verenigingen.setup.webhook_user_setup.get_webhook_credentials_manual"
REFUSAL = "Access denied. You do not have permission for this operation."


class TestWebhookCredentialsIsCritical2774(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        suffix = frappe.generate_hash(length=6)
        self.staff = self._profiled_user_2774(f"stf-2774-{suffix}@example.org", "Verenigingen Staff")
        self.admin = self._profiled_user_2774(
            f"adm-2774-{suffix}@example.org", "Verenigingen Administrator", ["System Manager"]
        )
        self._saved_dev_mode = frappe.conf.get("developer_mode")
        frappe.conf["developer_mode"] = 0

    def tearDown(self):
        if self._saved_dev_mode is None:
            frappe.conf.pop("developer_mode", None)
        else:
            frappe.conf["developer_mode"] = self._saved_dev_mode
        super().tearDown()

    def _profiled_user_2774(self, email, profile, extra_roles=()):
        user = self.create_test_user(email, roles=list(extra_roles))
        user.append("role_profiles", {"role_profile": profile})
        user.save()
        return email

    def _dispatch_2774(self, user):
        env = EnvironBuilder(path=f"/api/method/{CMD}", data={}, method="POST").get_environ()
        original, in_test = frappe.session.user, frappe.flags.in_test
        frappe.set_user(user)
        frappe.flags.in_test = False  # Mock justified: Infrastructure
        # Mock justified: Infrastructure - the request context the web server sets before execute_cmd;
        # dispatch, the security wrapper and the endpoint body are real.
        frappe.local.request = Request(env)
        frappe.local.form_dict = frappe._dict()  # Mock justified: Infrastructure
        # Mock justified: Infrastructure - request-local response and log reset, as the server does
        frappe.local.response = frappe._dict()
        frappe.local.message_log = []  # Mock justified: Infrastructure
        try:
            try:
                frappe.handler.execute_cmd(CMD)
                return ("ok", "")
            except Exception as exc:
                return (type(exc).__name__, str(exc))
        finally:
            # Mock justified: Infrastructure - restore the test-mode flag turned off for dispatch
            frappe.flags.in_test = in_test
            frappe.set_user(original)

    def test_staff_clears_high_but_is_refused_by_the_critical_tier(self):
        kind, message = self._dispatch_2774(self.staff)
        self.assertEqual((kind, message), ("PermissionError", REFUSAL))

    def test_admin_is_allowed_through_the_tier(self):
        kind, message = self._dispatch_2774(self.admin)
        self.assertNotEqual(message, REFUSAL, "the admin was refused by the tier gate")
        self.assertNotEqual(kind, "PermissionError")
