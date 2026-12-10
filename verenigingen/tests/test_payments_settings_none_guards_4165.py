"""
#4165: callers of get_payments_settings() must survive a None result.

After #4146 the getter returns None on an ordinary read failure (and writes an Error Log
row). These tests are FAULT INJECTION at the caller's import seam: each one patches
``get_payments_settings`` on the CALLER's module to return None, because provoking a real
read failure of a Single would need a broken DB. Everything downstream of the seam is the
real caller code. Controls run the same caller with a real (in-memory-edited) settings
document and assert the pre-fix behaviour is unchanged.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

SETTINGS_DOCTYPE = "Verenigingen Payments Settings"
UNAVAILABLE = "Payments settings could not be read"


def _real_payments_settings_4165(**overrides):
    """The real Single, with in-memory (never saved) overrides."""
    doc = frappe.get_single(SETTINGS_DOCTYPE)
    for key, value in overrides.items():
        setattr(doc, key, value)
    return doc


class TestPaymentsSettingsNoneGuards4165(EnhancedTestCase):
    def _assert_refuses_4165(self, fn, *args, **kwargs):
        with self.assertRaises(frappe.ValidationError) as ctx:
            fn(*args, **kwargs)
        self.assertIn(UNAVAILABLE, str(ctx.exception))

    # --- Ponto payment link doctype -------------------------------------------------
    def test_ponto_link_defaults_refuse_when_settings_unreadable(self):
        from verenigingen.verenigingen_payments.doctype.ponto_payment_link import ponto_payment_link as mod

        link = frappe.new_doc("Ponto Payment Link")
        with patch.object(mod, "get_payments_settings", return_value=None):
            self._assert_refuses_4165(link.set_defaults_from_settings)
        self.assertFalse(link.creditor_iban)

    def test_ponto_link_defaults_control_fills_creditor_from_real_settings(self):
        from verenigingen.verenigingen_payments.doctype.ponto_payment_link import ponto_payment_link as mod

        settings = _real_payments_settings_4165(
            company_account_holder="Control Holder 4165", company_iban="nl91 abna 0417 1643 00"
        )
        link = frappe.new_doc("Ponto Payment Link")
        with patch.object(mod, "get_payments_settings", return_value=settings):
            link.set_defaults_from_settings()
        self.assertEqual(link.creditor_name, "Control Holder 4165")
        self.assertEqual(link.creditor_iban, "NL91ABNA0417164300")

    # --- Ponto debug page -------------------------------------------------------------
    def test_ponto_debug_create_link_refuses_when_settings_unreadable(self):
        from verenigingen.templates.pages import ponto_api_debug as mod

        with patch.object(mod, "get_payments_settings", return_value=None), patch.object(
            mod, "has_ponto_debug_access", return_value=True
        ):
            result = mod.create_payment_link(amount=10, description="x")
        self.assertFalse(result.get("success"))
        self.assertIn(UNAVAILABLE, result.get("error", ""))

    def test_ponto_debug_context_shows_blank_creditor_not_unconfigured(self):
        from verenigingen.templates.pages import ponto_api_debug as mod

        context = frappe._dict()
        with patch.object(mod, "get_payments_settings", return_value=None), patch.object(
            mod, "has_ponto_debug_access", return_value=True
        ):
            mod.get_context(context)
        self.assertEqual(context.default_creditor_name, "")
        self.assertEqual(context.default_creditor_iban, "")
        # the AttributeError used to land in the broad except, which swaps the real Ponto
        # Settings for an empty dict (only the payments settings were unreadable)
        self.assertEqual(context.ponto_settings.get("doctype"), "Ponto Settings")

    # --- Mollie reconciliation -------------------------------------------------------
    def test_mollie_dues_keywords_refuse_and_do_not_cache(self):
        from verenigingen.services.payment import mollie_reconciliation_service as mod

        service = mod.MollieReconciliationService()
        with patch.object(mod, "get_payments_settings", return_value=None):
            self._assert_refuses_4165(lambda: service.dues_keywords)
        self.assertIsNone(service._dues_keywords)

    def test_mollie_dues_keywords_control_reads_real_settings(self):
        from verenigingen.services.payment import mollie_reconciliation_service as mod

        service = mod.MollieReconciliationService()
        settings = _real_payments_settings_4165(dues_keywords="Alpha4165, Beta4165")
        with patch.object(mod, "get_payments_settings", return_value=settings):
            self.assertEqual(service.dues_keywords, ["alpha4165", "beta4165"])

    # --- Membership analytics ---------------------------------------------------------
    def test_revenue_reports_unavailable_instead_of_attribute_error(self):
        from verenigingen.verenigingen.page.membership_analytics import membership_analytics as mod

        with patch.object(mod, "get_payments_settings", return_value=None):
            result = mod.get_current_year_revenue(2026)
        self.assertIn(UNAVAILABLE, result.get("error", ""))
        self.assertEqual(result["actual_revenue"], 0)

    def test_revenue_control_with_real_settings_has_no_error(self):
        from verenigingen.verenigingen.page.membership_analytics import membership_analytics as mod

        settings = _real_payments_settings_4165(dues_keywords="contributie")
        with patch.object(mod, "get_payments_settings", return_value=settings):
            result = mod.get_current_year_revenue(2026)
        self.assertNotIn("error", result)

    # --- Batch scheduler ---------------------------------------------------------------
    def test_toggle_auto_batch_creation_refuses_when_settings_unreadable(self):
        from verenigingen.verenigingen_payments.api import dd_batch_scheduler as mod

        with patch.object(mod, "get_payments_settings", return_value=None):
            with self.assertRaises(frappe.ValidationError) as ctx:
                mod.toggle_auto_batch_creation(1)
        # the broad handler used to replace this with a generic "Failed to toggle" text
        self.assertIn(UNAVAILABLE, str(ctx.exception))

    def test_manual_batch_run_still_reports_created_batches_without_settings_stamp(self):
        """Batches are committed by then: a failed last-run stamp must not turn into
        success=False. Patches the surrounding collaborators (fault injection); the
        second settings read (the stamp) is the one that returns None."""
        from verenigingen.verenigingen_payments.api import dd_batch_scheduler as mod

        real = _real_payments_settings_4165()
        reads = iter([real, None])
        notified = []
        with patch.object(mod, "get_payments_settings", side_effect=lambda: next(reads)), patch.object(
            mod, "should_skip_batch_creation", return_value=False
        ), patch.object(mod, "is_bank_holiday", return_value=False), patch.object(
            mod, "get_scheduler_config", return_value={}
        ), patch.object(
            mod, "create_optimal_batches", return_value={"success": True, "batches_created": 0}
        ), patch.object(
            mod, "send_batch_creation_notification", side_effect=notified.append
        ):
            result = mod.run_batch_creation_now()
        self.assertTrue(result.get("success"), result)
        self.assertTrue(result.get("stamp_skipped"), result)
        self.assertEqual(len(notified), 1)

    # --- SEPA money paths --------------------------------------------------------------
    def test_sepa_creditor_refuses_instead_of_empty_creditor(self):
        from verenigingen.verenigingen_payments.utils import sepa_xml_enhanced_generator as mod

        with patch.object(mod, "get_payments_settings", return_value=None):
            self._assert_refuses_4165(mod.create_sepa_creditor_from_settings)

    def test_sepa_creditor_control_uses_real_settings(self):
        from verenigingen.verenigingen_payments.utils import sepa_xml_enhanced_generator as mod

        settings = _real_payments_settings_4165(
            company_account_holder="Control Creditor 4165",
            company_iban="NL91ABNA0417164300",
            creditor_id="NL00ZZZ123456780000",
        )
        with patch.object(mod, "get_payments_settings", return_value=settings):
            creditor = mod.create_sepa_creditor_from_settings()
        self.assertEqual(creditor.name, "Control Creditor 4165")
        self.assertEqual(creditor.iban, "NL91ABNA0417164300")
