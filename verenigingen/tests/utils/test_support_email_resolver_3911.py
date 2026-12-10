"""
#3911 (s1_utils-11): ONE support-email resolver.

Source order of email_utils.get_support_contact_email():
Verenigingen Settings.support_email, then Company.email of the global default
company, then the placeholder (or "" for portal pages, which hide the link).

Probe shortcut, stated per the brief: the settings value and Company.email are
written with set_single_value / set_value (the real fields, not mocks), and the
global default company is written with set_global_default. Everything is
restored in tearDown. The portal pages are driven through their real
get_context / set_no_member_context entry points.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.email_addresses import get_placeholder_email
from verenigingen.utils.email_utils import get_support_contact_email, validate_email_usage

SETTINGS = "Verenigingen Settings"
SETTING_ADDR = "dedicated-support@support-setting.example.org"
COMPANY_ADDR = "office@company-email.example.org"


class TestSupportEmailResolver3911(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._orig_setting = frappe.db.get_single_value(SETTINGS, "support_email")
        self._orig_default_company = frappe.defaults.get_global_default("company")
        self.company = self._get_test_company()
        self._orig_company_email = frappe.db.get_value("Company", self.company, "email")
        frappe.defaults.set_global_default("company", self.company)

    def tearDown(self):
        frappe.db.set_single_value(SETTINGS, "support_email", self._orig_setting or "", update_modified=False)
        frappe.db.set_value("Company", self.company, "email", self._orig_company_email, update_modified=False)
        if self._orig_default_company:
            frappe.defaults.set_global_default("company", self._orig_default_company)
        else:
            frappe.defaults.clear_default("company")
        frappe.clear_document_cache(SETTINGS, SETTINGS)
        super().tearDown()

    def _configure(self, setting=None, company=None):
        frappe.db.set_single_value(SETTINGS, "support_email", setting or "", update_modified=False)
        frappe.db.set_value("Company", self.company, "email", company, update_modified=False)
        frappe.clear_document_cache(SETTINGS, SETTINGS)

    def _orphan_user(self):
        email = f"orphan-{frappe.generate_hash()[:8]}@example.com"
        frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "Orphan",
                "send_welcome_email": 0,
                "roles": [{"role": "Verenigingen Member"}],
            }
        ).insert()
        return email

    # ---- the resolver ----------------------------------------------------

    def test_setting_wins_over_company_email(self):
        self._configure(setting=SETTING_ADDR, company=COMPANY_ADDR)
        self.assertEqual(get_support_contact_email(), SETTING_ADDR)

    def test_company_email_when_setting_empty(self):
        self._configure(setting=None, company=COMPANY_ADDR)
        self.assertEqual(get_support_contact_email(), COMPANY_ADDR)

    def test_whitespace_setting_is_unset(self):
        self._configure(setting="   ", company=COMPANY_ADDR)
        self.assertEqual(get_support_contact_email(), COMPANY_ADDR)

    def test_placeholder_or_empty_when_nothing_configured(self):
        self._configure(setting=None, company=None)
        self.assertEqual(get_support_contact_email(), get_placeholder_email("support"))
        self.assertEqual(get_support_contact_email(allow_placeholder=False), "")

    def test_validator_recognises_the_configured_support_address(self):
        self._configure(setting=SETTING_ADDR, company=COMPANY_ADDR)
        self.assertEqual(validate_email_usage(SETTING_ADDR)["email_type"], "production")

    # ---- every portal caller ----------------------------------------------

    def _portal_support_emails(self):
        from verenigingen.templates.pages import contact_request, member_portal
        from verenigingen.utils.member_portal_utils import set_no_member_context

        seen = {}
        with self.as_user(self._orphan_user()):
            for name, fn in (
                ("member_portal.get_context", member_portal.get_context),
                ("contact_request.get_context", contact_request.get_context),
                ("set_no_member_context", set_no_member_context),
            ):
                ctx = frappe._dict()
                fn(ctx)
                self.assertTrue(ctx.no_member_record, name)
                seen[name] = ctx.support_email
        return seen

    def test_portal_pages_show_the_setting(self):
        self._configure(setting=SETTING_ADDR, company=COMPANY_ADDR)
        for name, shown in self._portal_support_emails().items():
            self.assertEqual(shown, SETTING_ADDR, name)

    def test_portal_pages_fall_back_to_company_email(self):
        self._configure(setting=None, company=COMPANY_ADDR)
        for name, shown in self._portal_support_emails().items():
            self.assertEqual(shown, COMPANY_ADDR, name)

    def test_portal_pages_hide_the_link_when_nothing_is_configured(self):
        """Control: no placeholder address is shown to a real member."""
        self._configure(setting=None, company=None)
        for name, shown in self._portal_support_emails().items():
            self.assertFalse(shown, name)

    # ---- failure handling (fault injected by patching the DB reads) ---------

    def test_validator_does_not_call_the_placeholder_production(self):
        self._configure(setting=None, company=None)
        placeholder = get_placeholder_email("support")
        self.assertNotEqual(validate_email_usage(placeholder)["email_type"], "production")

    def test_failed_settings_read_renders_without_link_and_logs_once(self):
        """Fault injected: frappe.db.get_single_value raises for support_email only."""
        from verenigingen.utils.member_portal_utils import set_no_member_context

        self._configure(setting=SETTING_ADDR, company=None)
        real = frappe.db.get_single_value

        def flaky(doctype, field, *a, **kw):
            if (doctype, field) == (SETTINGS, "support_email"):
                raise frappe.DatabaseModificationError("boom-3911")
            return real(doctype, field, *a, **kw)

        self.expectErrorLog("Support email")
        with self.as_user(self._orphan_user()):
            with self.assertErrorLog("Support email: Verenigingen Settings read failed"):
                with patch.object(frappe.db, "get_single_value", side_effect=flaky):
                    ctx = frappe._dict()
                    set_no_member_context(ctx)
        self.assertTrue(ctx.no_member_record)
        self.assertFalse(ctx.support_email)

    def test_failed_company_read_logs_and_falls_through(self):
        self._configure(setting=None, company=COMPANY_ADDR)
        self.expectErrorLog("Support email")
        with self.assertErrorLog("Support email: Company email read failed"):
            with patch.object(
                frappe.defaults, "get_global_default", side_effect=frappe.DatabaseModificationError("boom-3911")
            ):
                self.assertEqual(get_support_contact_email(allow_placeholder=False), "")

    def test_deadlock_is_not_swallowed(self):
        self._configure(setting=None, company=None)
        with patch.object(frappe.db, "get_single_value", side_effect=frappe.QueryDeadlockError("d")):
            with self.assertRaises(frappe.QueryDeadlockError):
                get_support_contact_email()
