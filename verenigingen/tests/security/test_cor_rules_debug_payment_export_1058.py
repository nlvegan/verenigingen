"""#1058: debug_payment and export_all_financial_data have their own Critical Operation Rule.

Both are whitelisted, security-decorated and authenticated, but no rule carried their name, so the
rate-limit engine resolved them to `_generic_api_fallback` (low, 100/h) instead of a chosen limit.
"""

from unittest.mock import patch

import frappe

from verenigingen.patches.v2_2.add_debug_payment_export_financial_data_rules_1058 import execute
from verenigingen.setup.patch_fragments import install as install_patch_fragments
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase, suspend_insert_capture
from verenigingen.utils.security.rate_limit_engine import RateLimitEngine

# endpoint path -> (security_level, calls, period)
ENDPOINTS_1058 = {
    "verenigingen.templates.pages.mollie_payments_debug.debug_payment": ("high", 60, 3600),
    "verenigingen.api.payment_dashboard.export_all_financial_data": ("medium", 20, 3600),
}
FALLBACK_1058 = "_generic_api_fallback"


class TestDebugPaymentExportRules1058(EnhancedTestCase):
    def _resolved(self, path):
        return RateLimitEngine()._get_cor_config(frappe.get_attr(path).__name__)

    def test_each_endpoint_is_whitelisted_and_resolves_to_its_own_rule(self):
        # The fixture is what fresh installs load; load it here so a site synced before this fixture
        # row existed is not mistaken for a missing row. Commit stubbed to keep the writes in rollback.
        # Mock justified: Infrastructure - the setup function commits; keep the writes in the rollback
        self.enterContext(patch("frappe.db.commit"))
        execute()
        fallback = frappe.db.get_value(
            "Critical Operation Rule",
            {"operation_name": FALLBACK_1058},
            ["rate_limit_calls", "security_level"],
            as_dict=True,
        )
        self.assertTrue(fallback, "control: the fallback row exists, so a miss would silently use it")
        for path, (level, calls, period) in ENDPOINTS_1058.items():
            with self.subTest(endpoint=path):
                self.assertIn(frappe.get_attr(path), frappe.whitelisted, "control: still a live endpoint")
                resolved = self._resolved(path)
                self.assertNotEqual(
                    (resolved.rate_limit_calls, resolved.security_level),
                    (fallback.rate_limit_calls, fallback.security_level),
                    "resolved the generic fallback",
                )
                self.assertEqual(
                    (resolved.security_level, resolved.rate_limit_calls, resolved.rate_limit_period_seconds),
                    (level, calls, period),
                )
                self.assertEqual(resolved.rate_limit_scope, "per_user")

    def test_the_patch_installs_a_missing_row_and_is_idempotent(self):
        # Mock justified: Infrastructure - the setup function commits; keep the writes in the rollback
        self.enterContext(patch("frappe.db.commit"))
        for path in ENDPOINTS_1058:
            frappe.db.delete("Critical Operation Rule", {"name": frappe.get_attr(path).__name__})
        for path in ENDPOINTS_1058:
            self.assertEqual(self._resolved(path).security_level, "low", "control: row gone -> fallback")
        # These are the real, shared rows: rebuild them inside suspend_insert_capture so the drain does not
        # delete the recreated rows at teardown and take them from every later class in the shard.
        with suspend_insert_capture():
            execute()
            execute()
        for path, (level, calls, _period) in ENDPOINTS_1058.items():
            name = frappe.get_attr(path).__name__
            self.assertEqual(frappe.db.count("Critical Operation Rule", {"operation_name": name}), 1)
            self.assertEqual(self._resolved(path).rate_limit_calls, calls)

    def test_zz_the_shared_rows_survive_this_module(self):
        # Control: a teardown drain that claimed the rebuilt rows would leave a later class without them.
        for path in ENDPOINTS_1058:
            name = frappe.get_attr(path).__name__
            self.assertTrue(frappe.db.exists("Critical Operation Rule", {"operation_name": name}))

    def test_the_patch_is_registered_as_a_fragment(self):
        install_patch_fragments()
        from frappe.modules.patch_handler import get_patches_from_app

        self.assertIn(
            "verenigingen.patches.v2_2.add_debug_payment_export_financial_data_rules_1058",
            get_patches_from_app("verenigingen"),
        )
