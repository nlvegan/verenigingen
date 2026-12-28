"""#4730: no webhook user while the setup wizard is still pending.

The account's Role Profile carries roles with desk access, so Frappe makes it a System User. On the
next migrate ``InstalledApplications.update_versions()`` takes any System User besides Administrator
as proof that Frappe's own setup is done, and the wizard then drops its country / currency page.

Each test runs in one transaction that is rolled back; the setup code commits, so
``frappe.db.commit`` is a no-op here (Mock justified: that commit is the only thing that would
make the deliberate delete permanent).
"""

import contextlib
import io
from unittest import mock

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.setup import _install_webhook_user
from verenigingen.setup import webhook_user_setup as webhook_mod

SETTINGS = "Verenigingen Payments Settings"
WIZARD_HOOK = "verenigingen.setup.webhook_user_setup.ensure_webhook_user_after_wizard"


class TestWebhookUserWaitsForTheSetupWizard(FrappeTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(frappe.db, "commit")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(frappe.db.rollback)
        self.addCleanup(frappe.clear_cache)
        # A fresh install has no webhook user; the test site may already carry one.
        frappe.db.set_single_value(SETTINGS, "webhook_user", None)
        frappe.db.set_single_value(SETTINGS, "disable_webhook_user_autosetup", 0)
        self.email = webhook_mod.generate_webhook_user_email()
        frappe.db.delete("Has Role", {"parent": self.email})
        frappe.db.delete("User", {"name": self.email})
        frappe.clear_cache()

    def _fresh_site_state_4730(self, *, wizard_done, company):
        # Mock justified: a test site always has companies, and removing them all is not an option.
        for patcher in (
            mock.patch.object(frappe, "is_setup_complete", return_value=wizard_done),
            mock.patch("verenigingen.setup._resolve_install_company", return_value=company),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _quietly_4730(self, fn, *args):
        with contextlib.redirect_stdout(io.StringIO()):
            return fn(*args)

    def _configured_webhook_user_4730(self):
        return frappe.db.get_single_value(SETTINGS, "webhook_user")

    def test_the_account_is_a_system_user(self):
        # The premise. If this ever fails the account no longer trips Frappe's check, and the
        # deferral below can go.
        self._fresh_site_state_4730(wizard_done=True, company="Any Company")
        self._quietly_4730(webhook_mod.ensure_webhook_user)
        self.assertEqual(frappe.db.get_value("User", self.email, "user_type"), "System User")

    def test_nothing_is_created_while_the_wizard_is_pending(self):
        self._fresh_site_state_4730(wizard_done=False, company=None)
        errors = frappe.db.count("Error Log")
        result = self._quietly_4730(webhook_mod.ensure_webhook_user)
        self.assertFalse(frappe.db.exists("User", self.email))
        self.assertFalse(self._configured_webhook_user_4730())
        self.assertTrue(result.get("deferred"), result)
        # Waiting is the expected state of a fresh site, not a failure to report.
        self.assertEqual(frappe.db.count("Error Log"), errors)

    def test_the_install_step_waits_too(self):
        self._fresh_site_state_4730(wizard_done=False, company=None)
        self._quietly_4730(_install_webhook_user)
        self.assertFalse(frappe.db.exists("User", self.email))

    def test_finishing_the_wizard_creates_and_configures_the_user(self):
        self._fresh_site_state_4730(wizard_done=True, company="Any Company")
        self.assertIn(WIZARD_HOOK, frappe.get_hooks("setup_wizard_success", app_name="verenigingen"))
        self._quietly_4730(frappe.get_attr(WIZARD_HOOK), {"country": "Netherlands"})
        self.assertEqual(self._configured_webhook_user_4730(), self.email)
        self.assertEqual(frappe.db.get_value("User", self.email, "enabled"), 1)
        self.assertIn(webhook_mod.WEBHOOK_PROFILE, frappe.get_roles(self.email))

    def test_a_company_without_the_wizard_is_enough(self):
        # A site set up without the wizard (scripted, restored, CI) must still converge.
        self._fresh_site_state_4730(wizard_done=False, company="Any Company")
        self._quietly_4730(webhook_mod.ensure_webhook_user)
        self.assertEqual(self._configured_webhook_user_4730(), self.email)

    def test_the_wizard_without_a_company_is_enough(self):
        self._fresh_site_state_4730(wizard_done=True, company=None)
        self._quietly_4730(webhook_mod.ensure_webhook_user)
        self.assertEqual(self._configured_webhook_user_4730(), self.email)

    def test_an_existing_account_keeps_converging_while_the_wizard_is_pending(self):
        # Sites installed before #4730 already hold the account: re-enabling it must still work.
        self._fresh_site_state_4730(wizard_done=True, company="Any Company")
        self._quietly_4730(webhook_mod.ensure_webhook_user)
        frappe.db.set_value("User", self.email, "enabled", 0)
        self._fresh_site_state_4730(wizard_done=False, company=None)
        # Mock justified: re-enabling writes an Error Log row, which the rollback cannot undo (MyISAM).
        with mock.patch.object(frappe, "log_error"):
            result = self._quietly_4730(webhook_mod.ensure_webhook_user)
        self.assertFalse(result.get("deferred"), result)
        self.assertEqual(frappe.db.get_value("User", self.email, "enabled"), 1)
