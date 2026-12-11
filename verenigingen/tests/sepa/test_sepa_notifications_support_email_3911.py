"""
#3911 (s1_utils-11 follow-up): SEPA cancellation notices use the ONE support-email resolver.

Before, both cancellation context builders read `settings.support_email` directly, and the
template defaulted to "support@example.com" when the key was absent. Now both call
`email_utils.get_support_contact_email(allow_placeholder=False)` and the template renders a
member-portal line (no mailto) when the address is empty.

Probe shortcut, stated per the brief: Verenigingen Settings.support_email and Company.email
are written with set_single_value / set_value (the real fields, no settings mock); the global
default company is set with set_global_default. All restored in tearDown. The mandate is a real
persisted row; the notice is built by the real manager methods. Only delivery is stubbed: the
single path at `send_sepa_email`, the batch path at `_send_email_batch` (its real template is
then rendered here with the captured context).
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.utils.sepa_notifications import SEPAMandateNotificationManager

SETTINGS = "Verenigingen Settings"
SEND_BOUNDARY = "verenigingen.services.communication.compatibility.send_sepa_email"
SETTING_ADDR = "sepa-support@setting-3911.example.org"
COMPANY_ADDR = "office@company-3911.example.org"
PORTAL_LINE = "contact us through your member portal"


class TestSepaNotificationsSupportEmail3911(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._orig_setting = frappe.db.get_single_value(SETTINGS, "support_email")
        self._orig_default_company = frappe.defaults.get_global_default("company")
        self.company = self._get_test_company()
        self._orig_company_email = frappe.db.get_value("Company", self.company, "email")
        frappe.defaults.set_global_default("company", self.company)
        self.member = self.create_test_member()
        self.mandate = self.create_test_sepa_mandate(member=self.member.name, status="Active")

    def tearDown(self):
        frappe.db.set_single_value(SETTINGS, "support_email", self._orig_setting or "", update_modified=False)
        frappe.db.set_value("Company", self.company, "email", self._orig_company_email, update_modified=False)
        if self._orig_default_company:
            frappe.defaults.set_global_default("company", self._orig_default_company)
        else:
            frappe.defaults.clear_default("company")
        frappe.clear_document_cache(SETTINGS, SETTINGS)
        super().tearDown()

    def _configure_3911(self, setting=None, company=None):
        frappe.db.set_single_value(SETTINGS, "support_email", setting or "", update_modified=False)
        frappe.db.set_value("Company", self.company, "email", company, update_modified=False)
        frappe.clear_document_cache(SETTINGS, SETTINGS)

    def _single_path_context_3911(self):
        manager = SEPAMandateNotificationManager()
        with patch(SEND_BOUNDARY) as send:
            manager.send_mandate_cancelled_notification(self.mandate, reason="because")
        send.assert_called_once()
        return send.call_args[1]["context"]

    def _batch_path_3911(self):
        """Return (context, rendered html) of the batch-built cancellation notice."""
        manager = SEPAMandateNotificationManager()
        with patch.object(manager, "_send_email_batch") as batch:
            manager.send_mandate_notifications_batch(
                [{"mandate": self.mandate, "notification_type": "cancelled", "extra_data": {}}]
            )
        batch.assert_called_once()
        email = batch.call_args[0][0][0]
        self.assertEqual(email["template"], "sepa_mandate_cancelled")
        html = frappe.render_template(manager._get_template("sepa_mandate_cancelled"), email["context"])
        return email["context"], html

    def test_setting_set_wins_on_both_paths(self):
        self._configure_3911(setting=SETTING_ADDR, company=COMPANY_ADDR)
        self.assertEqual(self._single_path_context_3911()["support_email"], SETTING_ADDR)
        context, html = self._batch_path_3911()
        self.assertEqual(context["support_email"], SETTING_ADDR)
        self.assertIn(f'mailto:{SETTING_ADDR}"', html)
        self.assertNotIn(COMPANY_ADDR, html)

    def test_empty_setting_falls_back_to_company_email(self):
        """Red before: the builders read the (empty) setting and showed support@example.com."""
        self._configure_3911(setting=None, company=COMPANY_ADDR)
        self.assertEqual(self._single_path_context_3911()["support_email"], COMPANY_ADDR)
        context, html = self._batch_path_3911()
        self.assertEqual(context["support_email"], COMPANY_ADDR)
        self.assertIn(f'mailto:{COMPANY_ADDR}"', html)
        self.assertNotIn("support@example.com", html)

    def test_both_empty_shows_no_address_and_no_placeholder(self):
        """Red before: the member was told to write to support@example.com."""
        self._configure_3911(setting=None, company=None)
        self.assertEqual(self._single_path_context_3911()["support_email"], "")
        context, html = self._batch_path_3911()
        self.assertEqual(context["support_email"], "")
        self.assertNotIn("example.com", html)
        self.assertNotIn("mailto:", html)
        self.assertIn(PORTAL_LINE, html)

    def test_control_template_still_renders_other_fields_when_empty(self):
        """Control: the empty branch must not drop the rest of the notice."""
        self._configure_3911(setting=None, company=None)
        context, html = self._batch_path_3911()
        self.assertIn(self.mandate.mandate_id, html)
        self.assertIn("Cancelled by member request", html)
