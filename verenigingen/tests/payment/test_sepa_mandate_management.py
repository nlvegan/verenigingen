"""
Real-integration tests for SEPA mandate management endpoints.

Covers verenigingen/verenigingen_payments/api/sepa_mandate_management.py
(previously 0% coverage):

    - periodic_sepa_mandate_child_table_sync (real diagnostics, no auto-fix)
    - detect_sepa_mandate_inconsistencies (real SQL inconsistency scan)

Everything runs against REAL Member / SEPA Mandate / Member SEPA Mandate Link
documents built by the test factory. Nothing is mocked - these endpoints have no
external boundary (no email/HTTP), so a true integration test is appropriate.

The endpoints are decorated @critical_api / @high_security_api / @standard_api and
some perform internal frappe.has_permission checks; the tests run as the default
Administrator user, which satisfies those gates.

Run:
    bench --site test_site_2 run-tests --app verenigingen \
        --module verenigingen.tests.payment.test_sepa_mandate_management
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.api import sepa_mandate_management as mgmt


class TestPeriodicSepaMandateSync(EnhancedTestCase):
    """periodic_sepa_mandate_child_table_sync delegates to the real diagnostics
    page and reports (does NOT auto-fix)."""

    def test_returns_structured_summary(self):
        result = mgmt.periodic_sepa_mandate_child_table_sync()
        self.assertTrue(result["success"], msg=result.get("error"))
        results = result["results"]
        # Structural keys present.
        for key in ("total_issues", "unique_members", "high_severity_issues", "issue_breakdown", "message"):
            self.assertIn(key, results)
        self.assertIsInstance(results["issue_breakdown"], dict)
        # Whether an alert goes out also depends on earlier runs (#4858): see
        # tests/sepa/test_mandate_checks_say_the_truth_4858.py. Without a serious issue it never does.
        self.assertIn("alert_sent", results)
        if not results["high_severity_issues"] + results["critical_issues"]:
            self.assertFalse(results["alert_sent"])

    def test_detects_missing_child_table_entry_as_high_severity(self):
        # Create a member with a mandate, then delete the auto-created child-table
        # link so the member has a mandate but no link -> the
        # "missing_child_table_entries" (high severity) diagnostic should fire.
        member = self.create_test_member(first_name="OrphanLink")
        self.create_test_sepa_mandate(member=member.name)
        # SEPA Mandate.after_insert auto-creates the child link; remove it at the
        # DB level to construct the "missing link" condition the diagnostic scans.
        frappe.db.delete("Member SEPA Mandate Link", {"parent": member.name})
        frappe.db.commit()

        result = mgmt.periodic_sepa_mandate_child_table_sync()
        self.assertTrue(result["success"])
        breakdown = result["results"]["issue_breakdown"]
        self.assertIn("missing_child_table_entries", breakdown)
        # missing_child_table_entries is classified high severity.
        self.assertEqual(breakdown["missing_child_table_entries"]["severity"], "high")
        # At least our member contributes to the count.
        self.assertGreaterEqual(breakdown["missing_child_table_entries"]["count"], 1)


class TestDetectSepaMandateInconsistencies(EnhancedTestCase):
    def test_returns_all_issue_categories(self):
        result = mgmt.detect_sepa_mandate_inconsistencies()
        self.assertTrue(result["success"], msg=result.get("error"))
        issues = result["issues"]
        for key in (
            "missing_child_table_entries",
            "orphaned_child_table_entries",
            "outdated_child_table_data",
            "multiple_current_mandates",
            "active_mandates_not_current",
        ):
            self.assertIn(key, issues)
            self.assertIsInstance(issues[key], list)
        # total_issues equals the sum of category lengths.
        self.assertEqual(
            result["total_issues"], sum(len(v) for v in issues.values())
        )

    def test_detects_missing_child_table_entry(self):
        member = self.create_test_member(first_name="DetectMissing")
        self.create_test_sepa_mandate(member=member.name)
        # SEPA Mandate.after_insert auto-creates a child link; delete it so the
        # member has a mandate but no link -> missing_child_table_entries.
        frappe.db.delete("Member SEPA Mandate Link", {"parent": member.name})
        frappe.db.commit()

        result = mgmt.detect_sepa_mandate_inconsistencies()
        missing = result["issues"]["missing_child_table_entries"]
        member_names = {row["name"] for row in missing}
        self.assertIn(member.name, member_names)

    def test_detects_multiple_current_mandates(self):
        member = self.create_test_member(first_name="MultiCurrent")
        # Two Active mandates for DIFFERENT purposes are normal (#584, #4813). Two for
        # the SAME purpose are the problem; save() refuses them, so activate the second
        # one in the database, like a row from before that rule.
        self.create_test_sepa_mandate(member=member.name)
        second = self.create_test_sepa_mandate(member=member.name, status="Draft")
        frappe.db.set_value("SEPA Mandate", second.name, {"status": "Active", "is_active": 1})
        member.reload()
        member.save()

        result = mgmt.detect_sepa_mandate_inconsistencies()
        multi = result["issues"]["multiple_current_mandates"]
        member_names = {row["member"] for row in multi}
        self.assertIn(member.name, member_names)
