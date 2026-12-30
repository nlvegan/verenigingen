"""#3730: every endpoint the Mollie debug page calls has its own Critical Operation Rule; the rest are gone.

The page exposed 35 whitelisted functions. 17 of those it calls resolved to `_generic_api_fallback`
(low, 100/h) by bare name, and 2 (`check_all_customers_for_new_payments`, `process_discovered_payments`)
were called by nothing: the discovery page talks to BulkPaymentChecker directly. The maintainer ruled
(2026-12-03): delete the uncalled endpoints, rule every called one, staff-only and rate-limited.

`debug_payment` is ruled by #1058 (PR #3749, unmerged when this was written), so it is exempt below.
"""

import re
from pathlib import Path
from unittest.mock import patch

import frappe

from verenigingen.patches.v2_2.add_mollie_debug_page_rules_3730 import execute
from verenigingen.setup.patch_fragments import install as install_patch_fragments
from verenigingen.templates.pages import mollie_payments_debug as page
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase, suspend_insert_capture
from verenigingen.utils.constants import Roles
from verenigingen.utils.security.rate_limit_engine import RateLimitEngine
from verenigingen.verenigingen_payments.mollie.utils import common_helpers

PAGE_3730 = "verenigingen.templates.pages.mollie_payments_debug."
FALLBACK_3730 = "_generic_api_fallback"
WEBHOOK_ENDPOINT_3730 = "run_webhook_processing"
OWNED_BY_1058_3730 = {"debug_payment"}
DELETED_3730 = ("check_all_customers_for_new_payments", "process_discovered_payments")
PAGES_DIR_3730 = Path(page.__file__).parent

# endpoint -> (security_level, calls, period). Single lookups mirror #1058's debug_payment (60/h);
# lists are heavier (30/h); the bulk read and every mutation are stricter.
RULES_3730 = {
    "debug_customer": ("high", 60, 3600),
    "debug_subscription": ("high", 60, 3600),
    "debug_mandate": ("high", 60, 3600),
    "debug_refund": ("high", 60, 3600),
    "debug_webhook_delivery": ("high", 60, 3600),
    "list_customers": ("high", 30, 3600),
    "search_customers_by_name": ("high", 30, 3600),
    "list_payments": ("high", 30, 3600),
    "list_chargebacks": ("high", 30, 3600),
    "fetch_recent_for_search": ("high", 50, 3600),
    "bulk_retrieve_all_member_payments": ("high", 10, 3600),
    "create_mandate": ("critical", 10, 3600),
    "admin_cancel_payment": ("critical", 10, 3600),
    "create_test_payment": ("critical", 10, 3600),
    "run_webhook_processing": ("critical", 10, 3600),
    "create_scheduled_subscription": ("critical", 10, 3600),
    "sync_membership_end_dates_from_mollie": ("critical", 5, 3600),
}
# Safe argument for the non-staff probe; none of these reaches Mollie because the access gate refuses first.
PROBE_ARGS_3730 = {
    "debug_customer": ("cst_x",),
    "debug_subscription": ("sub_x",),
    "debug_mandate": ("mdt_x",),
    "debug_refund": ("re_x",),
    "debug_webhook_delivery": ("tr_x",),
    "list_customers": (),
    "search_customers_by_name": ("x",),
    "list_payments": (),
    "list_chargebacks": (),
    "fetch_recent_for_search": (),
    "bulk_retrieve_all_member_payments": (),
    "create_mandate": ("cst_x", "N", "NL91ABNA0417164300"),
    "admin_cancel_payment": ("tr_x",),
    "create_test_payment": (1, "x"),
    "run_webhook_processing": ("tr_x",),
    "create_scheduled_subscription": ("cst_x", 1, 1, "months", "x"),
    "sync_membership_end_dates_from_mollie": (),
}


def _whitelisted_page_functions_3730():
    return {
        name
        for name, fn in vars(page).items()
        if callable(fn) and fn in frappe.whitelisted and getattr(fn, "__module__", "") == page.__name__
    }


def _called_by_page_3730():
    text = (PAGES_DIR_3730 / "mollie_payments_debug.html").read_text()
    text += (PAGES_DIR_3730 / "includes" / "mollie_dues_payment_processor.html").read_text()
    return set(re.findall(r"mollie_payments_debug\.(\w+)", text))


class TestMollieDebugPageRules3730(EnhancedTestCase):
    def _resolved(self, name):
        return RateLimitEngine()._get_cor_config(PAGE_3730 + name)

    def test_the_uncalled_endpoints_are_deleted_and_every_remaining_one_is_called(self):
        for name in DELETED_3730:
            self.assertFalse(hasattr(page, name), f"{name} still exists")
        self.assertTrue(hasattr(page, "list_customers"), "control: the live page endpoints still exist")
        uncalled = _whitelisted_page_functions_3730() - _called_by_page_3730()
        self.assertEqual(uncalled, set(), "whitelisted endpoints that nothing on the page calls")

    def test_every_whitelisted_endpoint_has_its_own_rule(self):
        fallback = frappe.db.get_value(
            "Critical Operation Rule",
            {"operation_name": FALLBACK_3730},
            ["rate_limit_calls", "security_level"],
            as_dict=True,
        )
        self.assertTrue(fallback, "control: the fallback row exists, so a miss would silently use it")
        # Mock justified: Infrastructure - the patch commits what it installs; keep it inside the test rollback
        with patch("frappe.db.commit"):
            execute()
        for name in sorted(_whitelisted_page_functions_3730() - OWNED_BY_1058_3730):
            with self.subTest(endpoint=name):
                row = frappe.db.get_value(
                    "Critical Operation Rule", {"operation_name": name, "enabled": 1}, "name"
                )
                self.assertTrue(row, f"{name} resolves to the generic fallback")

    def test_each_rule_has_the_chosen_level_limit_and_the_debug_page_roles(self):
        # Mock justified: Infrastructure - the patch commits what it installs; keep it inside the test rollback
        with patch("frappe.db.commit"):
            execute()
        with patch.object(common_helpers, "user_has_any_role", return_value=False) as probe:
            page.has_mollie_debug_access()
        page_roles = set(probe.call_args.args[0]) - {"Administrator"}
        self.assertIn(Roles.TREASURER, page_roles, "control: the gate's roles were captured")
        for name, (level, calls, period) in RULES_3730.items():
            with self.subTest(endpoint=name):
                resolved = self._resolved(name)
                self.assertEqual(
                    (resolved.security_level, resolved.rate_limit_calls, resolved.rate_limit_period_seconds),
                    (level, calls, period),
                )
                self.assertEqual(resolved.rate_limit_scope, "per_user")
                roles = set(
                    (frappe.db.get_value("Critical Operation Rule", name, "required_roles") or "").split("\n")
                )
                if name == "create_scheduled_subscription":
                    self.assertEqual(roles, {Roles.VERENIGINGEN_ADMIN}, "endpoint is admin-only")
                elif name == "bulk_retrieve_all_member_payments":
                    # the payment processing page has an endpoint of the same name, so one rule for both
                    self.assertEqual(roles, page_roles | {Roles.VERENIGINGEN_STAFF})
                else:
                    self.assertEqual(roles, page_roles)

    def test_the_limit_is_enforced_and_the_next_call_is_refused(self):
        # Mock justified: Infrastructure - the patch commits what it installs; keep it inside the test rollback
        with patch("frappe.db.commit"):
            execute()
        engine = RateLimitEngine()
        for name, (_level, calls, _period) in RULES_3730.items():
            with self.subTest(endpoint=name):
                key = PAGE_3730 + name
                first = engine.check_rate_limit(key, force_check=True)
                cache_key = engine._build_cache_key(key, "per_user", first.limit_type)
                self.addCleanup(frappe.cache.delete, cache_key)
                self.assertEqual(first.max_calls, calls)
                for _ in range(calls - 1):
                    self.assertTrue(engine.check_rate_limit(key, force_check=True).allowed)
                refused = engine.check_rate_limit(key, force_check=True)
                self.assertFalse(refused.allowed, f"call {calls + 1} was allowed")
                self.assertEqual(refused.current_count, calls + 1)

    def test_a_non_staff_caller_is_refused_before_anything_reaches_mollie(self):
        # Mock justified: external service - the Mollie SDK must never be reached by a refused caller
        with patch("mollie.api.client.Client") as sdk, patch(
            "verenigingen.verenigingen_payments.api.balance_transaction_processing."
            "fetch_recent_transactions_for_search"
        ) as recent:
            # Chapter Board Member clears the security decorator (it is granted HIGH there) but is not in
            # has_mollie_debug_access, so the page's own gate is what refuses. The decorator's refusal
            # reads "do not have permission for this operation"; the page gate's is a bare "Access denied".
            with self.as_role("Verenigingen Chapter Board Member"):
                for name, args in PROBE_ARGS_3730.items():
                    with self.subTest(endpoint=name):
                        try:
                            result = str(getattr(page, name)(*args))
                        except Exception as exc:
                            result = str(exc)
                        # create_mandate re-wraps its own gate's throw into a generic failure message
                        refused = "Access denied" in result or "Failed to create mandate" in result
                        self.assertTrue(refused, f"{name} did not refuse: {result[:80]}")
                        self.assertNotIn("permission for this operation", result, f"{name}: decorator refused")
            sdk.assert_not_called()
            recent.assert_not_called()

    def test_the_patch_installs_missing_rows_is_idempotent_and_never_overwrites(self):
        # Mock justified: Infrastructure - the patch commits what it installs; keep it inside the test rollback
        with patch("frappe.db.commit"):
            execute()
            tuned = "list_customers"
            frappe.db.set_value("Critical Operation Rule", tuned, "rate_limit_calls", 7)
            for name in RULES_3730:
                if name != tuned:
                    frappe.db.delete("Critical Operation Rule", {"name": name})
            for name in RULES_3730:
                if name != tuned:
                    self.assertEqual(self._resolved(name).security_level, "low", "control: row gone")
            # These are the real, shared rows: rebuild them inside suspend_insert_capture so the drain does
            # not delete them at teardown and take them from every later class in the shard.
            with suspend_insert_capture():
                execute()
                execute()
        for name, (level, calls, _period) in RULES_3730.items():
            self.assertEqual(frappe.db.count("Critical Operation Rule", {"operation_name": name}), 1)
            self.assertEqual(self._resolved(name).security_level, level)
            self.assertEqual(self._resolved(name).rate_limit_calls, 7 if name == tuned else calls)

    def test_a_page_rule_gates_the_page_endpoint(self):
        """The page's webhook endpoint was once named `test_webhook_processing`, the bare name of
        unified_payment_api's endpoint too, so its critical rule bound both (the census,
        test_critical_rules_match_a_function_2306, caught it). The unified endpoint was deleted in #4354,
        so the name is held by no one; the page endpoint keeps its own rule, named for a function that
        exists once.
        """
        from verenigingen.utils.security.api_security_framework import APISecurityFramework

        # Mock justified: Infrastructure - the patch commits what it installs; keep it inside the test rollback
        with patch("frappe.db.commit"):
            execute()
        framework = APISecurityFramework()
        page_fn = getattr(page, WEBHOOK_ENDPOINT_3730)
        frappe.cache.delete_value(f"critical_op_check:{page_fn.__module__}.{page_fn.__name__}")
        page_info = framework.check_critical_operation_integration(page_fn)
        self.assertEqual(page_info.get("operation_name"), WEBHOOK_ENDPOINT_3730)
        self.assertEqual(page_info["config"]["security_level"], "critical")
        # Control: a real whitelisted endpoint that no rule names must NOT bind one, so an
        # always-critical lookup cannot pass the assertions above.
        from verenigingen.verenigingen_payments.mollie.api import unified_payment_api

        other = unified_payment_api.get_client_info
        self.assertFalse(frappe.db.exists("Critical Operation Rule", other.__name__))
        frappe.cache.delete_value(f"critical_op_check:{other.__module__}.{other.__name__}")
        other_info = framework.check_critical_operation_integration(other)
        self.assertFalse(other_info["is_critical"], f"unruled endpoint bound a rule: {other_info}")
        self.assertEqual(
            self._resolved(f"{other.__module__}.{other.__name__}").security_level,
            frappe.db.get_value("Critical Operation Rule", FALLBACK_3730, "security_level"),
            "an unruled endpoint's rate limit must stay on the fallback",
        )

    def test_zz_the_shared_rows_survive_this_module(self):
        for name in RULES_3730:
            self.assertTrue(frappe.db.exists("Critical Operation Rule", {"operation_name": name}))

    def test_the_patch_is_registered_as_a_fragment(self):
        install_patch_fragments()
        from frappe.modules.patch_handler import get_patches_from_app

        self.assertIn(
            "verenigingen.patches.v2_2.add_mollie_debug_page_rules_3730",
            get_patches_from_app("verenigingen"),
        )
