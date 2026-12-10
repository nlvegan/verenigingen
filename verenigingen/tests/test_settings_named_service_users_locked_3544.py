# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt

"""
#3544: whichever users the settings name as the webhook user
(Verenigingen Payments Settings.webhook_user) and as the creation / background service user
(Verenigingen Settings.creation_user) can never log in, whatever their address. #1680 / #3385
only locked the fixed `webhook-user[-N]@` and `background.service@verenigingen.local` addresses.

Drives Frappe's own LoginManager / auth hooks in-process (no HTTP), like the #1680 tests.
"""

import frappe
from frappe.utils.password import update_password

from verenigingen.setup import webhook_user_setup as w
from verenigingen.tests.utils.base import VereningingenTestCase

PAYMENTS = "Verenigingen Payments Settings"
MAIN = "Verenigingen Settings"
PASSWORD_3544 = "Zq9!control-pass-3544"
NAMED_WEBHOOK_3544 = "gateway-bot-35441@named-3544.example.invalid"
NAMED_CREATION_3544 = "intake-bot-35442@named-3544.example.invalid"
NORMAL_3544 = "normal-35443@named-3544.example.invalid"


class TestSettingsNamedServiceUsersLocked3544(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self._original_user_3544 = frappe.session.user
        self._orig_webhook_3544 = frappe.db.get_single_value(PAYMENTS, "webhook_user")
        self._orig_creation_3544 = frappe.db.get_single_value(MAIN, "creation_user")
        self._created_3544 = []

    def tearDown(self):
        frappe.set_user(self._original_user_3544)
        frappe.db.rollback()
        for email in self._created_3544:
            if frappe.db.exists("User", email):
                for contact in frappe.get_all("Contact", filters={"user": email}, pluck="name"):
                    frappe.delete_doc("Contact", contact, force=True, ignore_permissions=True)
                frappe.delete_doc("User", email, force=True, ignore_permissions=True)
        frappe.db.set_single_value(PAYMENTS, "webhook_user", self._orig_webhook_3544)
        frappe.db.set_single_value(MAIN, "creation_user", self._orig_creation_3544)
        frappe.db.commit()
        super().tearDown()

    def _make_user_3544(self, email, password=PASSWORD_3544, roles=()):
        self._created_3544.append(email)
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
    def _login_3544(user, password=PASSWORD_3544):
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

    def _name_3544(self, webhook=None, creation=None):
        frappe.db.set_single_value(PAYMENTS, "webhook_user", webhook)
        frappe.db.set_single_value(MAIN, "creation_user", creation)
        frappe.clear_cache()

    def test_the_user_named_as_webhook_user_cannot_log_in_at_any_address(self):
        control = self._make_user_3544(NORMAL_3544)
        named = self._make_user_3544(NAMED_WEBHOOK_3544)
        self._name_3544(webhook=named)
        self.assertEqual(self._login_3544(control), control, "control: a normal user logs in")
        with self.assertRaises(frappe.AuthenticationError):
            self._login_3544(named)

    def test_the_user_named_as_creation_user_cannot_log_in_at_any_address(self):
        control = self._make_user_3544(NORMAL_3544)
        named = self._make_user_3544(NAMED_CREATION_3544)
        self._name_3544(creation=named)
        self.assertEqual(self._login_3544(control), control)
        with self.assertRaises(frappe.AuthenticationError):
            self._login_3544(named)

    def test_a_named_user_is_refused_on_every_request_and_loses_its_credential(self):
        named = self._make_user_3544(NAMED_WEBHOOK_3544)
        self._name_3544(webhook=named)
        frappe.set_user(named)
        with self.assertRaises(frappe.AuthenticationError):
            w.refuse_webhook_user_authentication()
        frappe.set_user(self._original_user_3544)
        with self.assertRaises(frappe.AuthenticationError):
            self._login_3544(named)
        rows = frappe.db.sql("select 1 from __Auth where doctype='User' and name=%s", named)
        self.assertEqual(rows, (), "the refused login also strips the stored password")

    def test_hardening_strips_the_credentials_of_a_named_user(self):
        named = self._make_user_3544(NAMED_CREATION_3544)
        control = self._make_user_3544(NORMAL_3544)
        self._name_3544(creation=named)
        w.harden_webhook_user()
        sql = "select 1 from __Auth where doctype='User' and name=%s"
        self.assertEqual(frappe.db.sql(sql, named), ())
        self.assertTrue(frappe.db.sql(sql, control), "control: an unnamed user keeps its password")

    def test_a_user_named_in_neither_setting_still_logs_in(self):
        named = self._make_user_3544(NAMED_WEBHOOK_3544)
        other = self._make_user_3544(NORMAL_3544)
        self._name_3544(webhook=named)
        self.assertEqual(self._login_3544(other), other)

    def test_the_fixed_addresses_stay_locked_without_any_setting(self):
        from verenigingen.setup import create_background_service_user

        service = "background.service@verenigingen.local"
        created = not frappe.db.exists("User", service)
        if created:
            create_background_service_user()
            self._created_3544.append(service)
        self._name_3544()
        update_password(service, PASSWORD_3544)
        with self.assertRaises(frappe.AuthenticationError):
            self._login_3544(service)

    def test_an_empty_or_dangling_setting_breaks_nobody(self):
        control = self._make_user_3544(NORMAL_3544)
        self._name_3544()
        self.assertEqual(self._login_3544(control), control)
        self._name_3544(webhook="ghost-3544@named-3544.example.invalid", creation="ghost2-3544@x.invalid")
        self.assertEqual(self._login_3544(control), control)
        self.assertFalse(w.is_webhook_user(""))
        self.assertFalse(w.is_webhook_user(None))

    def test_administrator_and_guest_are_never_locked_even_if_named(self):
        self._name_3544(webhook="Guest", creation="Administrator")
        self.assertFalse(w.is_webhook_user("Administrator"))
        self.assertFalse(w.is_webhook_user("Guest"))

    # ---- a human admin is never locked by being named ----------------------------------

    def _settings_doc_3544(self, doctype, **values):
        doc = frappe.get_doc(doctype)
        doc.update(values)
        return doc

    def test_saving_a_system_manager_as_creation_user_is_refused(self):
        admin = self._make_user_3544(NAMED_CREATION_3544, roles=["System Manager"])
        with self.assertRaises(frappe.ValidationError) as ctx:
            self._settings_doc_3544(MAIN, creation_user=admin).validate_creation_user()
        self.assertIn("System Manager", str(ctx.exception))

    def test_saving_a_system_manager_as_webhook_user_is_refused(self):
        admin = self._make_user_3544(NAMED_WEBHOOK_3544, roles=["System Manager", w.WEBHOOK_PROFILE])
        with self.assertRaises(frappe.ValidationError):
            self._settings_doc_3544(PAYMENTS, webhook_user=admin)._validate_webhook_user()

    def test_a_non_admin_service_user_still_saves_as_either_setting(self):
        creation = self._make_user_3544(NAMED_CREATION_3544)
        webhook = self._make_user_3544(NAMED_WEBHOOK_3544, roles=[w.WEBHOOK_PROFILE])
        self._settings_doc_3544(MAIN, creation_user=creation).validate_creation_user()
        self._settings_doc_3544(PAYMENTS, webhook_user=webhook)._validate_webhook_user()

    def test_administrator_can_still_be_the_creation_user(self):
        self._settings_doc_3544(MAIN, creation_user="Administrator").validate_creation_user()

    def test_a_pre_existing_system_manager_row_is_not_locked(self):
        admin = self._make_user_3544(NAMED_CREATION_3544, roles=["System Manager"])
        self._name_3544(webhook=admin, creation=admin)  # saved before the validation existed
        self.assertFalse(w.is_webhook_user(admin))
        self.assertEqual(self._login_3544(admin), admin)
        w.harden_webhook_user()
        rows = frappe.db.sql("select 1 from __Auth where doctype='User' and name=%s", admin)
        self.assertTrue(rows, "harden leaves the admin's password alone")

    def test_install_default_creation_user_is_never_a_system_manager_session_user(self):
        """create_default_verenigingen_settings seeds creation_user from the session user; the #3544
        validation refuses a System Manager there, so a human-admin session must fall back to
        Administrator or the install silently fails to create Settings (CI: test_setup_install_path)."""
        from verenigingen.setup import _install_creation_user

        manager = self._make_user_3544(NAMED_WEBHOOK_3544, roles=("System Manager",))
        plain = self._make_user_3544(NORMAL_3544)
        frappe.set_user(manager)
        self.assertEqual(_install_creation_user(), "Administrator")
        frappe.set_user(plain)
        self.assertEqual(_install_creation_user(), plain, "control: a non-admin session user is kept")

    @staticmethod
    def _cleanup_legacy_row_3544(user):
        frappe.db.delete("Has Role", {"parent": user, "parenttype": "User", "role": "System Manager"})
        frappe.db.commit()

    def test_a_develop_seeded_user_keeps_the_admin_role_after_one_seed(self):
        """A site seeded before this change has the user on the Verenigingen Administrator PROFILE
        (VA role + System Manager). ONE seed call must leave it without System Manager but WITH the
        Verenigingen Administrator role: the seed's own profile save re-runs the profile sync and
        strips direct roles, so the grant has to follow that save (a second seed used to repair it)."""
        from verenigingen.tests.setup import _seed_verenigingen_test_system_user

        if not frappe.db.exists("Role Profile", "Verenigingen Administrator"):
            self.skipTest("Verenigingen Administrator role profile not installed on this site")
        seeded = "verenigingen-test-system@example.invalid"
        _seed_verenigingen_test_system_user()
        # Rows only (db_insert): a User.save() would re-run the profile sync. Restores develop's state.
        frappe.db.delete("User Role Profile", {"parent": seeded})
        frappe.get_doc(
            {
                "doctype": "User Role Profile",
                "parent": seeded,
                "parenttype": "User",
                "parentfield": "role_profiles",
                "role_profile": "Verenigingen Administrator",
            }
        ).db_insert()
        for role in ("System Manager", "Verenigingen Administrator"):
            if not frappe.db.exists("Has Role", {"parent": seeded, "parenttype": "User", "role": role}):
                frappe.get_doc(
                    {
                        "doctype": "Has Role",
                        "parent": seeded,
                        "parenttype": "User",
                        "parentfield": "roles",
                        "role": role,
                    }
                ).db_insert()
        self.addCleanup(_seed_verenigingen_test_system_user)
        self.addCleanup(self._cleanup_legacy_row_3544, seeded)
        frappe.clear_cache(user=seeded)
        self.assertTrue(w.holds_system_manager(seeded), "precondition: develop-seeded state reproduced")

        _seed_verenigingen_test_system_user()
        frappe.clear_cache(user=seeded)

        roles = frappe.get_roles(seeded)
        self.assertNotIn("System Manager", roles)
        self.assertIn("Verenigingen Administrator", roles)

    def test_the_seeded_test_system_user_is_not_a_system_manager_and_is_a_valid_creation_user(self):
        """The harness seeds `verenigingen-test-system@example.invalid` as Settings.creation_user.
        It used to hold System Manager (direct role AND via the Verenigingen Administrator role
        profile), so on a fresh CI site the Settings create failed with "holds the System Manager
        role" (run 48379629686). The reused-user path is the one a warm site takes, so the user is
        first given back the legacy role, as a pre-#3544 site had it."""
        from verenigingen.tests.setup import _seed_verenigingen_test_system_user

        seeded = "verenigingen-test-system@example.invalid"
        _seed_verenigingen_test_system_user()
        # db_insert: the row only, as a pre-#3544 site held it, without a User.save() re-running
        # the role-profile sync that would strip it.
        frappe.get_doc(
            {
                "doctype": "Has Role",
                "parent": seeded,
                "parenttype": "User",
                "parentfield": "roles",
                "role": "System Manager",
            }
        ).db_insert()
        # A seed regression must not leave the committed legacy row behind to poison the site.
        self.addCleanup(self._cleanup_legacy_row_3544, seeded)
        self.assertTrue(w.holds_system_manager(seeded), "precondition: legacy state reproduced")

        _seed_verenigingen_test_system_user()

        self.assertFalse(w.holds_system_manager(seeded))
        if frappe.db.exists("Role", "Verenigingen Administrator"):
            # Control: dropping System Manager must not take the app's own admin role with it;
            # the application cohort reads Volunteer Interest Category as this user.
            self.assertIn("Verenigingen Administrator", frappe.get_roles(seeded))
        self.assertEqual(frappe.db.get_single_value(MAIN, "creation_user"), seeded)
        self._settings_doc_3544(MAIN, creation_user=seeded).validate_creation_user()
