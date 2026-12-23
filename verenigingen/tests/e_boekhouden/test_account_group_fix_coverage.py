"""
Coverage sweep for eboekhouden_account_group_fix.py (DEPRECATED wrapper module)

Target: verenigingen/e_boekhouden/utils/eboekhouden_account_group_fix.py

This module is a deprecated backward-compatibility shim. Its whitelisted endpoints
remain active (@frappe.whitelist) and simply delegate to the new service layer
(account_organization_service / account_diagnostics_service) after logging a
deprecation warning. A regression here would be a wrapper that stops delegating to
the right service function (or one of the "no longer needed" stubs silently starting
to do work).

Testable surface (REAL DB diagnostics, no eBoekhouden HTTP):
- check_tax_accounts          -> AccountDiagnosticsService.check_tax_accounts
- check_problem_accounts      -> AccountDiagnosticsService.find_misplaced_accounts
- find_suitable_schulden_number -> deprecated stub, returns {"success": False, ...}
- analyze_account_hierarchy   -> deprecated stub, returns set()

Run with:
    bench --site test_site_1 run-tests --app verenigingen \
        --module verenigingen.tests.e_boekhouden.test_account_group_fix_coverage
"""

from verenigingen.e_boekhouden.utils import eboekhouden_account_group_fix as shim
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestDeprecatedDiagnosticWrappers(EnhancedTestCase):
    """The read-only wrappers delegate to the diagnostics service."""

    def test_check_tax_accounts_delegates(self):
        from verenigingen.e_boekhouden.services.account_diagnostics_service import (
            check_tax_accounts as service_fn,
        )

        with self.assertNoErrorLog():
            wrapped = shim.check_tax_accounts()
            direct = service_fn()
        self.assertEqual(type(wrapped), type(direct))
        if isinstance(wrapped, dict):
            self.assertEqual(set(wrapped.keys()), set(direct.keys()))

    def test_check_problem_accounts_delegates_to_find_misplaced(self):
        from verenigingen.e_boekhouden.services.account_diagnostics_service import (
            find_misplaced_accounts as service_fn,
        )

        with self.assertNoErrorLog():
            wrapped = shim.check_problem_accounts()
            direct = service_fn()
        self.assertEqual(type(wrapped), type(direct))
        if isinstance(wrapped, dict):
            self.assertEqual(set(wrapped.keys()), set(direct.keys()))


class TestDeprecatedStubs(EnhancedTestCase):
    """The "no longer needed" stubs return their deprecation sentinel without acting."""

    def test_find_suitable_schulden_number_is_inert_failure(self):
        with self.assertNoErrorLog():
            result = shim.find_suitable_schulden_number()
        self.assertFalse(result["success"])
        self.assertIn("deprecated", result["error"].lower())

    def test_analyze_account_hierarchy_returns_empty_set(self):
        # Non-whitelisted legacy stub: always an empty set, ignoring its argument.
        with self.assertNoErrorLog():
            result = shim.analyze_account_hierarchy({"anything": "ignored"})
        self.assertEqual(result, set())
