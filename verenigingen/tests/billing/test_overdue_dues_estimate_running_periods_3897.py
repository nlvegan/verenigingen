"""
#3897: the two "members without a dues schedule" reports estimated overdue dues by a
calendar proration (days / 30 for Monthly, nothing at all for Quarterly, Semi-Annual
or Annual). This association bills RUNNING periods, one invoice = one full period at
dues_rate, so the estimate is missed running periods x dues_rate, from one shared
helper (billing_period_calculator.estimate_overdue_dues).

Probe shortcut, stated: the schedule's billing_frequency / dues_rate /
next_invoice_date are written with frappe.db.set_value, standing in for a schedule
that has gone unbilled for N periods (generating N real overdue invoices is not the
behaviour under test). The reports themselves are driven through their real code.
"""

import time
import unittest

import frappe
from frappe.utils import add_months, getdate, today

from verenigingen.services.billing.billing_period_calculator import (
    count_missed_running_periods,
    estimate_overdue_dues,
)
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.report.members_without_active_memberships import (
    members_without_active_memberships as active_report,
)
from verenigingen.verenigingen.report.members_without_dues_schedule import (
    members_without_dues_schedule as schedule_report,
)

RATE = 25.0
MONTHS = {"Monthly": 1, "Quarterly": 3, "Annual": 12}


class TestOverdueDuesEstimateRunningPeriods3897(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(auto_create_customer=True)
        mtype = self.create_test_membership_type(minimum_amount=5.0)
        membership = self.create_test_membership(
            member=self.member.name, membership_type=mtype.name, start_date=getdate(today())
        )
        membership.submit()
        self.schedule_name = frappe.db.get_value(
            "Membership Dues Schedule",
            {"member": self.member.name, "is_template": 0, "status": "Active"},
            "name",
        )
        self.assertTrue(self.schedule_name)

    def _anchor_for(self, frequency, periods):
        """Mid-month start of the first uncovered period, so exactly `periods` starts fall before today."""
        base = getdate(today()).replace(day=15)
        if base >= getdate(today()):
            base = add_months(base, -1)
        return add_months(base, -MONTHS[frequency] * (periods - 1))

    def _set_schedule(self, frequency, next_invoice_date):
        frappe.db.set_value(
            "Membership Dues Schedule",
            self.schedule_name,
            {
                "billing_frequency": frequency,
                "dues_rate": RATE,
                "next_invoice_date": next_invoice_date,
            },
        )

    def _schedule_report_figure(self):
        rows = [r for r in schedule_report.get_data({}) if r["member_id"] == self.member.name]
        self.assertEqual(len(rows), 1, "the member's row must be in the report")
        summary = schedule_report.get_report_summary(rows)
        return next(s["value"] for s in summary if s["label"] == "Estimated Overdue Amount")

    def _active_report_figure(self):
        rows = active_report.enhance_with_dues_schedule_info([{"member_id": self.member.name}])
        return active_report.get_dues_schedule_summary(rows)["estimated_overdue_amount"]

    def test_n_periods_overdue_is_n_times_rate_in_both_reports(self):
        for frequency in ("Monthly", "Quarterly", "Annual"):
            for periods in (1, 3):
                with self.subTest(frequency=frequency, periods=periods):
                    self._set_schedule(frequency, self._anchor_for(frequency, periods))
                    expected = periods * RATE
                    self.assertEqual(self._schedule_report_figure(), expected)
                    self.assertEqual(self._active_report_figure(), expected)

    def test_not_overdue_is_zero_in_both_reports(self):
        """Control: a schedule whose next invoice date is today or later owes nothing."""
        for frequency in ("Monthly", "Quarterly", "Annual"):
            with self.subTest(frequency=frequency):
                self._set_schedule(frequency, getdate(today()))
                self.assertEqual(self._active_report_figure(), 0)
                rows = [r for r in schedule_report.get_data({}) if r["member_id"] == self.member.name]
                for row in rows:
                    self.assertEqual(row["days_overdue"], 0)
                self.assertEqual(
                    estimate_overdue_dues(getdate(today()), frequency, RATE),
                    0,
                )



class TestCountMissedRunningPeriodsPure3897(unittest.TestCase):
    """Pure helper cases with a fixed as_of, so running vs calendar periods differ deterministically."""

    def _count(self, start, frequency, as_of, number=None, unit=None):
        return count_missed_running_periods(start, frequency, number, unit, as_of=as_of)

    def test_running_periods_not_calendar_periods(self):
        # Calendar counting would give 3 and 2 (it snaps to the 1st / Jan 1).
        self.assertEqual(self._count("2026-01-15", "Monthly", "2026-03-10"), 2)
        self.assertEqual(self._count("2025-11-15", "Annual", "2026-02-01"), 1)

    def test_month_end_anchor(self):
        self.assertEqual(self._count("2026-01-31", "Monthly", "2026-03-01"), 2)

    def test_other_frequencies(self):
        self.assertEqual(self._count("2026-01-15", "Quarterly", "2026-07-20"), 3)
        self.assertEqual(self._count("2026-01-15", "Semi-Annual", "2026-07-20"), 2)
        self.assertEqual(self._count("2026-01-01", "Weekly", "2026-01-23"), 4)
        self.assertEqual(self._count("2026-01-01", "Daily", "2026-01-11"), 10)
        self.assertEqual(self._count("2026-01-01", "Custom", "2026-06-01", 2, "Months"), 3)
        self.assertEqual(self._count("2026-01-01", "Custom", "2026-01-23", 10, "Days"), 3)
        self.assertEqual(self._count("2026-01-01", "Custom", "2026-02-20", 2, "Weeks"), 4)

    def test_not_overdue_is_zero(self):
        for as_of in ("2026-01-15", "2026-01-01"):
            self.assertEqual(self._count("2026-01-15", "Monthly", as_of), 0)
        self.assertEqual(self._count(None, "Monthly", "2026-01-01"), 0)

    def test_unknown_period_length_is_zero_not_monthly(self):
        for frequency, number, unit in (
            ("Custom", None, "Months"),
            ("Custom", 0, "Months"),
            ("Custom", 2, "Fortnights"),
            ("", None, None),
            (None, None, None),
            ("Fortnightly", None, None),
        ):
            with self.subTest(frequency=frequency, number=number, unit=unit):
                self.assertEqual(self._count("2025-01-15", frequency, "2026-06-01", number, unit), 0)
                self.assertEqual(estimate_overdue_dues("2025-01-15", frequency, RATE, number, unit), 0)

    def test_far_past_daily_is_exact_and_fast(self):
        started = time.monotonic()
        missed = self._count("2000-01-01", "Daily", "2026-12-06")
        self.assertLess(time.monotonic() - started, 0.05)
        self.assertEqual(missed, (getdate("2026-12-06") - getdate("2000-01-01")).days)

    def test_far_past_monthly_is_bounded(self):
        self.assertEqual(self._count("1900-01-01", "Monthly", "2026-12-06"), 1524)
