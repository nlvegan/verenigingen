# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt

"""
#3385: background.service@verenigingen.local holds the Verenigingen Webhook User role (setup
creates it with that role only) but #1680's is_webhook_user() only knew the webhook-user@ address,
so a password or API key set for it later gave a session with the webhook role. It is the account
Verenigingen Settings.creation_user usually names and is impersonated IN-PROCESS by
secure_user_context_with_validation / background_service_context, which must keep working.

Drives Frappe's own LoginManager / auth hooks in-process (no HTTP), like the #1680 tests. The
REAL account is used (its address is the literal under test); credentials it gains are stripped
again in tearDown, and the account is deleted only if this test created it.
"""

import frappe
from frappe.utils.password import update_password

from verenigingen.setup import webhook_user_setup as w
from verenigingen.tests.utils.base import VereningingenTestCase

WEBHOOK_ROLE = "Verenigingen Webhook User"
SERVICE_3385 = "background.service@verenigingen.local"
WEBHOOK_LOOKALIKE_3385 = "webhook-user-33851@bs-3385.example.invalid"
OTHER_SERVICE_3385 = "background.service@bs-3385.example.invalid"
PASSWORD_3385 = "Zq9!set-later-3385"


class TestBackgroundServiceUserCannotAuthenticate3385(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self._original_user_3385 = frappe.session.user
        self._created_3385 = []
        self._created_service_3385 = False
        if not frappe.db.exists("User", SERVICE_3385):
            from verenigingen.setup import create_background_service_user

            create_background_service_user()
            self._created_service_3385 = True
        self.assertIn(WEBHOOK_ROLE, frappe.get_roles(SERVICE_3385), "precondition: holds the role")

    def tearDown(self):
        frappe.set_user(self._original_user_3385)
        frappe.db.rollback()
        if self._created_service_3385:
            self._created_3385.append(SERVICE_3385)
        else:
            from verenigingen.setup.public_document_creator_setup import lock_public_creator_credentials

            lock_public_creator_credentials(SERVICE_3385)
        for email in self._created_3385:
            if frappe.db.exists("User", email):
                for contact in frappe.get_all("Contact", filters={"user": email}, pluck="name"):
                    frappe.delete_doc("Contact", contact, force=True, ignore_permissions=True)
                frappe.delete_doc("User", email, force=True, ignore_permissions=True)
        frappe.db.commit()
        super().tearDown()

    # ---- fixtures ------------------------------------------------------------------

    def _make_user_3385(self, email, roles=(), password=PASSWORD_3385):
        self._created_3385.append(email)
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "Control",
                "user_type": "Website User",
                "enabled": 1,
                "send_welcome_email": 0,
                "roles": [{"role": r} for r in roles],
            }
        ).insert(ignore_permissions=True)
        if password:
            update_password(user.name, password)
        return user.name

    @staticmethod
    def _auth_rows_3385(user):
        return frappe.db.sql("select fieldname from __Auth where doctype='User' and name=%s", user)

    @staticmethod
    def _password_login_3385(user, password):
        """Real LoginManager authenticate + the on_login trigger, no HTTP request."""
        from frappe.auth import LoginManager

        manager = LoginManager.__new__(LoginManager)
        manager.user = manager.info = manager.full_name = manager.user_type = None
        previous_ip = getattr(frappe.local, "request_ip", None)
        frappe.local.request_ip = "127.0.0.1"
        try:
            manager.authenticate(user=user, pwd=password)
            manager.run_trigger("on_login")
        finally:
            frappe.local.request_ip = previous_ip
        return manager.user

    def _api_key_auth_3385(self, user):
        from frappe.auth import validate_api_key_secret, validate_auth_via_hooks
        from frappe.core.doctype.user.user import generate_keys

        secret = generate_keys(user)["api_secret"]
        key = frappe.db.get_value("User", user, "api_key")
        previous_manager = getattr(frappe.local, "login_manager", None)
        frappe.local.login_manager = frappe._dict(user="Guest")
        try:
            validate_api_key_secret(key, secret)
            self.assertEqual(frappe.session.user, user, "control: the key authenticated")
            validate_auth_via_hooks()
        finally:
            frappe.local.login_manager = previous_manager
            frappe.set_user(self._original_user_3385)

    def _refusal_channels_3385(self, user, password):
        frappe.local.response.pop("message", None)
        before = frappe.db.count("Activity Log", {"operation": "Login", "status": "Failed"})
        log_before = frappe.db.count("Error Log")
        msgs_before = len(frappe.local.message_log)
        with self.assertRaises(frappe.AuthenticationError) as raised:
            self._password_login_3385(user, password)
        return (
            type(raised.exception).__name__,
            frappe.local.response.get("message"),
            frappe.db.count("Activity Log", {"operation": "Login", "status": "Failed"}) - before,
            frappe.db.count("Error Log") - log_before,
            len(frappe.local.message_log) - msgs_before,
        )

    # ---- every way in is refused, with a control that is let through -----------------

    def test_a_password_set_later_cannot_log_the_background_service_user_in(self):
        control = self._make_user_3385("control-login-3385@example.invalid")
        self.assertEqual(self._password_login_3385(control, PASSWORD_3385), control)

        update_password(SERVICE_3385, PASSWORD_3385)
        frappe.clear_cache()
        with self.assertRaises(frappe.AuthenticationError):
            self._password_login_3385(SERVICE_3385, PASSWORD_3385)
        self.assertEqual(self._auth_rows_3385(SERVICE_3385), (), "the late password is stripped")

    def test_an_api_key_cannot_authenticate_the_background_service_user(self):
        control = self._make_user_3385("control-key-3385@example.invalid")
        self._api_key_auth_3385(control)
        frappe.clear_cache()
        with self.assertRaises(frappe.AuthenticationError):
            self._api_key_auth_3385(SERVICE_3385)

    def test_an_existing_session_of_the_background_service_user_is_refused(self):
        from frappe.auth import validate_auth_via_hooks

        control = self._make_user_3385("control-session-3385@example.invalid")
        frappe.clear_cache()
        try:
            frappe.set_user(control)
            validate_auth_via_hooks()
            frappe.set_user(SERVICE_3385)
            with self.assertRaises(frappe.AuthenticationError):
                validate_auth_via_hooks()
        finally:
            frappe.set_user(self._original_user_3385)

    def test_the_refusal_is_the_same_as_a_wrong_password_and_as_the_webhook_users(self):
        """Compared on every channel: exception, response message, failed-login Activity Log
        rows, Error Log rows and message_log growth."""
        update_password(SERVICE_3385, PASSWORD_3385)
        webhook = self._make_user_3385(WEBHOOK_LOOKALIKE_3385, roles=[WEBHOOK_ROLE])
        control = self._make_user_3385("control-oracle-3385@example.invalid")
        frappe.clear_cache()

        wrong = self._refusal_channels_3385(control, "not-the-password")
        refused = self._refusal_channels_3385(SERVICE_3385, PASSWORD_3385)
        webhook_refused = self._refusal_channels_3385(webhook, PASSWORD_3385)

        self.assertEqual(wrong[:3], ("AuthenticationError", "Invalid login credentials", 1))
        self.assertEqual(refused, wrong)
        self.assertEqual(webhook_refused, wrong)

    # ---- a site set up before the fix converges on migrate -----------------------------

    def test_hardening_strips_credentials_the_background_service_user_already_has(self):
        from frappe.core.doctype.user.user import generate_keys

        update_password(SERVICE_3385, PASSWORD_3385)
        generate_keys(SERVICE_3385)
        frappe.db.set_value("User", SERVICE_3385, "reset_password_key", "legacy-reset-key")
        self.assertTrue(frappe.db.get_value("User", SERVICE_3385, "api_key"), "precondition")

        w.harden_webhook_user()

        self.assertEqual(self._auth_rows_3385(SERVICE_3385), ())
        self.assertFalse(frappe.db.get_value("User", SERVICE_3385, "api_key"))
        self.assertFalse(frappe.db.get_value("User", SERVICE_3385, "reset_password_key"))
        self.assertEqual(frappe.db.get_value("User", SERVICE_3385, "enabled"), 1)
        self.assertIn(WEBHOOK_ROLE, frappe.get_roles(SERVICE_3385))

    # ---- controls: look-alikes are untouched --------------------------------------------

    def test_a_look_alike_service_address_holding_the_role_can_still_log_in(self):
        staff = self._make_user_3385(OTHER_SERVICE_3385, roles=[WEBHOOK_ROLE])
        self.assertEqual(self._password_login_3385(staff, PASSWORD_3385), staff)
        w.harden_webhook_user()
        self.assertTrue(self._auth_rows_3385(staff), "hardening leaves it alone")

    def test_the_service_address_is_matched_whole_not_as_a_prefix(self):
        """The literal is anchored: a longer address starting with it, holding the role, is staff."""
        longer = self._make_user_3385(SERVICE_3385 + ".example.invalid", roles=[WEBHOOK_ROLE])
        self.assertFalse(w.is_webhook_user(longer))
        self.assertEqual(self._password_login_3385(longer, PASSWORD_3385), longer)
        self.assertTrue(w.is_webhook_user(SERVICE_3385))

    # ---- what must keep working: in-process impersonation --------------------------------

    def test_in_process_impersonation_still_works(self):
        from verenigingen.utils.secure_operations import secure_user_context_with_validation
        from verenigingen.utils.secure_service_account import background_service_context

        w.harden_webhook_user()
        frappe.clear_cache()
        caller = self._make_user_3385("control-impersonation-3385@example.invalid", password=None)
        frappe.set_user(caller)
        with secure_user_context_with_validation(SERVICE_3385, "3385 impersonation"):
            self.assertEqual(frappe.session.user, SERVICE_3385)
        self.assertEqual(frappe.session.user, caller)
        with background_service_context("3385 impersonation"):
            self.assertEqual(frappe.session.user, SERVICE_3385)
        self.assertEqual(frappe.session.user, caller)
