"""#4150: the other readers of Verenigingen Settings.company_name use the #4130 policy.

Policy (one canonical resolver, ``get_association_name``): Settings.company_name, then the
Company named by Settings.company (or the global default company), else "". Readers fixed:

* EmailService ``_get_default_context`` / ``_load_email_settings``: an unset field reads None
  (the attribute exists, so ``getattr(..., "")`` never applies its default).
* The two SEPA XML preview endpoints: ``creditor_name`` was None when unset, and read a different
  source than the export (Settings.company_name vs the Company). They now show what the export
  carries and refuse when it would have no creditor name.
* The shipped amendment/Mollie-sync templates printed a hard-coded "Verenigingen" (they read
  ``company_name``, a key no caller passes; EmailService supplies ``organization_name``).

Real EmailService, real preview endpoints, real shipped template text. Probe shortcuts, stated:
Settings.company_name / Settings.company / the global default company are written with
set_single_value / set_global_default (the real fields, no settings mock) and the "unset" state
is a deleted Singles row (what a never-filled field is); EnhancedTestCase rolls the writes back.
The templates are rendered from the tree's own fixture / html files through the real
default context (the site's Email Template rows are older than the branch under test).
"""

import json

import frappe

from verenigingen.services.communication.email_service import get_email_service
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.sepa_test_factory import SEPATestDataFactory
from verenigingen.utils.email_utils import get_association_name
from verenigingen.verenigingen_payments.api import sepa_batch_ui as ui, sepa_batch_ui_secure as secure
from verenigingen.verenigingen_payments.services.sepa_configuration_service import sepa_config_service

SETTINGS = "Verenigingen Settings"
SETTING_NAME = "Setting Association 4150"
TEMPLATE_NAMES = ("amendment_rejected", "amendment_approved", "mollie_sync_failed")
HTML_FILES = ("amendment_rejected.html", "mollie_sync_failed.html")


def _tree_path_4150(*parts):
    return frappe.get_app_path("verenigingen", *parts)


class TestCompanyNameResolver4150(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._orig_name = frappe.db.get_single_value(SETTINGS, "company_name")
        self._orig_company = frappe.db.get_single_value(SETTINGS, "company")
        self._orig_default_company = frappe.defaults.get_global_default("company")
        self.company = self._get_test_company()
        self.company_display_name = frappe.db.get_value("Company", self.company, "company_name")

    def tearDown(self):
        # No Singles delete here: EnhancedTestCase.tearDown rolls the test's writes back (#1276).
        if self._orig_name is not None:
            frappe.db.set_single_value(SETTINGS, "company_name", self._orig_name, update_modified=False)
        frappe.db.set_single_value(SETTINGS, "company", self._orig_company or "", update_modified=False)
        if self._orig_default_company:
            frappe.defaults.set_global_default("company", self._orig_default_company)
        else:
            frappe.defaults.clear_default("company")
        frappe.clear_document_cache(SETTINGS, SETTINGS)
        super().tearDown()

    def _configure_4150(self, name=None, settings_company=None, default_company=None):
        """`name` falsy: leave the field with NO Singles row (get_single gives None, the #4150 shape)."""
        frappe.db.delete("Singles", {"doctype": SETTINGS, "field": "company_name"})
        if name:
            frappe.db.set_single_value(SETTINGS, "company_name", name, update_modified=False)
        frappe.db.set_single_value(SETTINGS, "company", settings_company or "", update_modified=False)
        if default_company:
            frappe.defaults.set_global_default("company", default_company)
        else:
            frappe.defaults.clear_default("company")
        frappe.clear_document_cache(SETTINGS, SETTINGS)

    def _email_names_4150(self):
        service = get_email_service()
        return {
            "default_context": service._get_default_context()["organization_name"],
            "email_settings": service._load_email_settings()["organization_name"],
        }

    def _previews_4150(self, batch_name):
        return {
            "preview_sepa_xml": lambda: ui.preview_sepa_xml(batch_name),
            "preview_sepa_xml_secure": lambda: secure.preview_sepa_xml_secure(batch_name),
        }

    def _batch_4150(self):
        factory = SEPATestDataFactory(seed=4150, use_faker=True)
        return factory.create_test_direct_debit_batch(invoice_count=1)

    def _shipped_templates_4150(self):
        """{label: html} for every shipped template that carried the literal default."""
        with open(_tree_path_4150("fixtures", "email_template.json")) as f:
            fixtures = {row["name"]: row["response_html"] for row in json.load(f)}
        templates = {f"fixture:{name}": fixtures[name] for name in TEMPLATE_NAMES}
        for filename in HTML_FILES:
            with open(_tree_path_4150("templates", "emails", filename)) as f:
                templates[f"html:{filename}"] = f.read()
        return templates

    def _render_shipped_4150(self):
        context = {
            "member_name": "Pat",
            "amendment_id": "AMEND-4150",
            "amendment_type": "Amount",
            "rejection_reason": "why",
            "error_message": "boom",
            "amendment_link": "http://x",
            "timestamp": "now",
            "current_year": 2026,
            **get_email_service()._get_default_context(),
        }
        return {
            label: frappe.render_template(html, context)
            for label, html in self._shipped_templates_4150().items()
        }

    # --- the resolver and EmailService -------------------------------------------------

    def test_unset_name_falls_back_to_the_company_in_emailservice(self):
        """Red before: both read None (the attribute exists, so getattr's "" default never applies)."""
        self._configure_4150(name=None, settings_company=self.company)
        for label, value in self._email_names_4150().items():
            self.assertEqual(value, self.company_display_name, label)

    def test_unset_name_uses_the_global_default_company(self):
        self._configure_4150(name=None, settings_company=None, default_company=self.company)
        for label, value in self._email_names_4150().items():
            self.assertEqual(value, self.company_display_name, label)

    def test_no_name_anywhere_is_an_empty_string_not_none(self):
        """Red before: None, which `{{ organization_name|e }}` prints as "None"."""
        self._configure_4150()
        self.assertEqual(self._email_names_4150(), {"default_context": "", "email_settings": ""})
        self.assertEqual(get_association_name(), "")

    def test_control_the_setting_wins_over_the_company_name(self):
        self._configure_4150(name=SETTING_NAME, settings_company=self.company)
        self.assertNotEqual(SETTING_NAME, self.company_display_name)
        for label, value in self._email_names_4150().items():
            self.assertEqual(value, SETTING_NAME, label)
        self.assertEqual(get_association_name(), SETTING_NAME)

    # --- the shipped templates ---------------------------------------------------------

    def test_shipped_templates_name_the_association_not_a_literal(self):
        """Red before: they read `company_name` (never passed) and printed the literal "Verenigingen"."""
        self._configure_4150(name=None, settings_company=self.company)
        for label, html in self._render_shipped_4150().items():
            self.assertIn(self.company_display_name, html, label)
            self.assertNotIn("Verenigingen", html, label)
            self.assertNotIn("None", html, label)

    def test_shipped_templates_drop_the_name_when_none_is_configured(self):
        self._configure_4150()
        for label, html in self._render_shipped_4150().items():
            self.assertNotIn("Verenigingen", html, label)
            self.assertNotIn("None", html, label)

    def test_control_shipped_templates_print_the_setting_name(self):
        self._configure_4150(name=SETTING_NAME, settings_company=self.company)
        for label, html in self._render_shipped_4150().items():
            self.assertIn(SETTING_NAME, html, label)
            self.assertNotIn(self.company_display_name, html, label)

    # --- the SEPA XML previews: what the export carries ---------------------------------

    def _export_creditor_4150(self):
        """The creditor name the real export builds, by its own two calls."""
        from verenigingen.verenigingen_payments.services.sepa_xml_adapter import _sanitize_sepa_name

        settings = sepa_config_service.get_sepa_settings(force_refresh=True)
        return _sanitize_sepa_name(settings["organization_name"], "creditorName")

    def test_previews_show_the_creditor_the_export_carries(self):
        """Red before: the preview read Settings.company_name, the export reads the Company."""
        batch = self._batch_4150()
        self._configure_4150(name=SETTING_NAME, settings_company=self.company)
        self.addCleanup(setattr, sepa_config_service, "_settings_cache", None)
        exported = self._export_creditor_4150()
        self.assertNotEqual(exported, SETTING_NAME)  # control: the two sources really differ
        self.assertTrue(exported)
        for endpoint, call in self._previews_4150(batch.name).items():
            self.assertEqual(call()["payment_info"]["creditor_name"], exported, endpoint)

    def test_previews_refuse_when_the_export_would_have_no_creditor(self):
        """No Settings.company: the export has no Company to name; a Settings.company_name must not paper over it."""
        batch = self._batch_4150()
        self._configure_4150(name=SETTING_NAME, settings_company=None)
        self.addCleanup(setattr, sepa_config_service, "_settings_cache", None)
        for endpoint, call in self._previews_4150(batch.name).items():
            with self.assertRaises(frappe.ValidationError, msg=endpoint) as ctx:
                call()
            self.assertIn("creditor name", str(ctx.exception).lower(), endpoint)

    # --- escaping ----------------------------------------------------------------------

    def test_markup_in_the_name_is_escaped_exactly_once(self):
        """`|e` escapes the typed name once: dropping it prints raw markup, doubling it prints &amp;amp;."""
        self._configure_4150(name="Vegan & Co <b>", settings_company=self.company)
        for label, html in self._render_shipped_4150().items():
            self.assertIn("Vegan &amp; Co &lt;b&gt;", html, label)
            self.assertNotIn("<b>", html, label)
            self.assertNotIn("&amp;amp;", html, label)
