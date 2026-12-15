# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""Period Anchor Violations by Day (#930).

The rows are produced by the REAL guard: InvoiceGenerator.generate_invoice with
a coverage period that is not one full running period of the member's own cycle
(the same shapes TestInvoiceGeneratorPeriodAnchorGuard uses). Nothing is written
to Error Log by hand.
"""

from datetime import date
from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from verenigingen.services.billing.invoice_generator import InvoiceGenerator
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.report.period_anchor_violations_by_day.period_anchor_violations_by_day import (
    execute,
)

# Not the 1st, not 1 January, not a quarter start: a boundary-anchored fixture
# would pass whether the guard works or not.
ANCHOR = date(2024, 11, 15)


class TestPeriodAnchorViolationsByDay(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(first_name="Anchor", last_name="Report", birth_date="1985-05-15")
        self.link_member_to_customer(self.member)
        self.create_test_membership(
            member_name=self.member.name, membership_type_name="Regular Member", start_date=ANCHOR
        )
        schedule_name = frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": self.member.name, "status": "Active"},
            pluck="name",
            limit=1,
        )[0]
        self.schedule = frappe.get_doc("Membership Dues Schedule", schedule_name)
        self.schedule.billing_frequency = "Quarterly"
        self.member.reload()

    def _today_counts(self, filters=None):
        _cols, data, _msg, _chart = execute(filters or {})
        for row in data:
            if str(row["day"]) == today():
                return row["violations"], row["guard_failures"]
        return 0, 0

    def _generate(self, coverage_start, coverage_end):
        result = InvoiceGenerator(self.schedule).generate_invoice(
            coverage_start=coverage_start, coverage_end=coverage_end, member_doc=self.member
        )
        self.assertTrue(result.success, f"Invoice generation failed: {result.error_message}")

    def test_guard_violation_is_counted_for_today(self):
        self.expectErrorLog("Period Anchor Violation")
        before, _failures = self._today_counts()

        # calendar-quarter start, not the member's own cycle (the #884/#890 shape)
        self._generate(date(2025, 1, 1), date(2025, 3, 31))

        after, _failures = self._today_counts()
        self.assertEqual(after, before + 1)

    def test_correctly_anchored_period_adds_no_violation(self):
        before, failures_before = self._today_counts()

        self._generate(ANCHOR, date(2025, 2, 14))  # exactly one full Quarterly period

        self.assertEqual(self._today_counts(), (before, failures_before))

    def test_date_range_excludes_other_days(self):
        self.expectErrorLog("Period Anchor Violation")
        self._generate(date(2025, 1, 1), date(2025, 3, 31))

        past = {"from_date": add_days(today(), -10), "to_date": add_days(today(), -1)}
        self.assertEqual(self._today_counts(past), (0, 0))

    def test_other_error_log_titles_are_not_counted(self):
        before, _failures = self._today_counts()
        frappe.log_error(title="Period Anchor Violation lookalike", message="not the guard")
        frappe.log_error(title="Unrelated failure - Period Anchor Violation - x", message="not the guard")
        self.expectErrorLog("lookalike")
        self.expectErrorLog("Unrelated failure")
        # control: the near-miss rows really exist, so a too-broad match has something to find
        self.assertGreaterEqual(
            frappe.db.count(
                "Error Log",
                {"method": ["in", ["Period Anchor Violation lookalike", "Unrelated failure - Period Anchor Violation - x"]]},
            ),
            2,
        )

        self.assertEqual(self._today_counts()[0], before)

    def test_guard_internal_failure_is_counted_in_its_own_column(self):
        """Fault injected: CoverageCalculator lookup raises inside the guard (same
        injection as TestInvoiceGeneratorPeriodAnchorGuard). A falling violation
        count is only evidence while this column is zero."""
        self.expectErrorLog("Period Anchor Guard Failed")
        violations_before, failures_before = self._today_counts()

        with patch(
            "verenigingen.services.billing.coverage_calculator.CoverageCalculator."
            "get_latest_coverage_end_date",
            side_effect=RuntimeError("forced failure for test"),
        ):
            self._generate(ANCHOR, date(2025, 2, 14))

        self.assertEqual(self._today_counts(), (violations_before, failures_before + 1))

    def test_user_without_error_log_read_is_refused(self):
        user = self.create_test_user_with_roles("anchor.report.noperm@example.com", ["Verenigingen Member"])
        self.addCleanup(frappe.set_user, frappe.session.user)
        frappe.set_user(user.name if hasattr(user, "name") else user)
        with self.assertRaises(frappe.PermissionError):
            execute({})
