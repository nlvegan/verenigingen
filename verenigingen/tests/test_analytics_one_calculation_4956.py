"""#4956: snapshots, the forecast, the alert rules and the goal for member growth counted members in their
own way, so they could show other numbers than the page Membership Analytics.

The figures cover the whole site. A test compares them with the page, and checks what its own members add.
Probe shortcut (declared): as in the tests of #4914, dates and statuses are set with ``db.set_value``.
"""

import calendar
import json
import re
from unittest.mock import patch

import frappe
from frappe.utils import add_days, add_months, add_years, flt, get_last_day, getdate, today

from verenigingen.tests.test_membership_analytics_figures_4914 import AnalyticsFigures4914
from verenigingen.utils.alert_manager import AlertManager
from verenigingen.verenigingen.doctype.membership_analytics_snapshot import (
    membership_analytics_snapshot as snapshots,
)
from verenigingen.verenigingen.page.membership_analytics import membership_analytics as analytics
from verenigingen.verenigingen.page.membership_analytics import predictive_analytics as forecast


class OneCalculation4956(AnalyticsFigures4914):
    def setUp(self):
        super().setUp()
        self.year = getdate().year
        self.long_ago = f"{self.year - 3}-03-10"
        self.chapter = self._chapter_4914()

    def _left_4956(self, on, status="Quit", since=None):
        """Left without a termination request, as after an import or a correction."""
        member = self._member_4914([self.chapter], member_since=since or self.long_ago)
        self._leave_4914(member, on=on)
        frappe.db.set_value("Member", member, {"status": status, "member_end_date": on})
        return member

    def _people_4956(self):
        """At the end of last year 9 members. This year 1 joined, 2 left and 1 died: now 7, 1 of them suspended."""
        for _ in range(5):
            self._member_4914([self.chapter], member_since=self.long_ago)
        self._member_4914([self.chapter], member_since=self.long_ago, status="Suspended")
        self._member_4914([self.chapter], member_since=f"{self.year}-01-01")
        for status in ("Quit", "Banned", "Deceased"):
            self._left_4956(f"{self.year}-01-01", status)
        for _ in range(2):
            self._left_4956(f"{self.year - 1}-06-01")
        self._left_4956(None)
        self._member_4914([self.chapter], member_since=f"{self.year}-01-01", status="Rejected")
        self._member_4914([self.chapter], member_since=None, status="Pending")

    def _snapshot_4956(self, snapshot_type, day):
        snapshot, period = frappe._dict(), snapshots.calculate_period(snapshot_type, getdate(day))
        for calculate in (
            snapshots.calculate_member_metrics,
            snapshots.calculate_financial_metrics,
            snapshots.calculate_segmentation_data,
            snapshots.calculate_cohort_data,
        ):
            calculate(snapshot, period)
        return snapshot

    def _members_in_parts_4956(self, snapshot):
        return {
            part: sum(row["member_count"] for row in json.loads(snapshot[part]))
            for part in ("by_chapter", "by_region", "by_payment_method", "by_age_group", "by_join_year")
        }


class TestSnapshots4956(OneCalculation4956):
    def test_a_snapshot_of_a_year_has_the_figures_of_the_page(self):
        years = {self.year: today(), self.year - 1: f"{self.year - 1}-12-31"}
        before = {year: self._snapshot_4956("Yearly", day) for year, day in years.items()}
        self._people_4956()
        # members, active, new, lost, net
        added = {self.year: (7, 6, 1, 3, -2), self.year - 1: (9, 8, 0, 2, -2)}
        for year, day in years.items():
            with self.subTest(year=year):
                snapshot = self._snapshot_4956("Yearly", day)
                names = ("total_members", "active_members", "new_members", "lost_members", "net_growth")
                self.assertEqual(tuple(snapshot[n] - before[year][n] for n in names), added[year])
                page = analytics.get_summary_metrics(year)
                for name in ("total_members", "new_members", "lost_members", "net_growth"):
                    self.assertEqual(snapshot[name], page[name], name)
                self.assertAlmostEqual(snapshot.growth_rate, page["growth_rate"])
                self.assertAlmostEqual(snapshot.projected_annual_revenue, page["projected_revenue"])
                self.assertAlmostEqual(snapshot.retention_rate, analytics.calculate_retention_rate(year))
                self.assertAlmostEqual(snapshot.churn_rate, 100 - snapshot.retention_rate)
        this_year, last_year = (self._snapshot_4956("Yearly", day) for day in years.values())
        self.assertAlmostEqual(this_year.growth_rate, this_year.net_growth / last_year.total_members * 100)

    def test_the_parts_of_a_snapshot_have_the_members_of_its_total(self):
        self._people_4956()
        no_birth_date = self._member_4914([self.chapter], member_since=self.long_ago)
        frappe.db.set_value("Member", no_birth_date, "birth_date", None)
        for snapshot_type, day in (
            ("Yearly", today()),
            ("Yearly", f"{self.year - 1}-12-31"),
            ("Daily", f"{self.year - 1}-05-31"),
        ):
            with self.subTest(type=snapshot_type, day=day):
                snapshot = self._snapshot_4956(snapshot_type, day)
                # A member of two chapters counts in both; the members of this test have one.
                parts = self._members_in_parts_4956(snapshot)
                self.assertEqual(set(parts.values()), {snapshot.total_members})
                self.assertIn("Unknown", {row["age_group"] for row in json.loads(snapshot.by_age_group)})

    def test_a_snapshot_of_a_day_in_the_past_counts_the_members_of_that_day(self):
        days = [f"{self.year - 1}-{day}" for day in ("05-31", "06-01")]
        before = [self._snapshot_4956("Daily", day) for day in days]
        self._people_4956()
        after = [self._snapshot_4956("Daily", day) for day in days]
        for name, expected in (("total_members", [11, 9]), ("lost_members", [0, 2]), ("new_members", [0, 0])):
            self.assertEqual([a[name] - b[name] for a, b in zip(after, before)], expected, name)
        for snapshot, count in zip(after, (11, 9)):
            rows = {row["chapter"]: row for row in json.loads(snapshot.by_chapter)}
            self.assertEqual(rows[self.chapter], {"chapter": self.chapter, "member_count": count, "new_members": 0})

    def test_new_members_of_a_chapter_are_those_of_the_period(self):
        for joined in (f"{self.year - 1}-04-30", f"{self.year - 1}-05-01", f"{self.year - 1}-05-31"):
            self._member_4914([self.chapter], member_since=joined)
        [row] = [
            row
            for row in json.loads(self._snapshot_4956("Monthly", f"{self.year - 1}-05-15").by_chapter)
            if row["chapter"] == self.chapter
        ]
        self.assertEqual((row["member_count"], row["new_members"]), (3, 2))

    def test_the_income_of_a_snapshot_is_that_of_its_members(self):
        membership_type = self.create_test_membership_type("Snapshot type").name
        earlier_type = self.create_test_membership_type("Earlier type").name
        for end in (None, f"{self.year}-01-01", f"{self.year - 1}-06-01"):
            member = self._member_4914([self.chapter], member_since=self.long_ago)
            for name, start in ((earlier_type, self.long_ago), (membership_type, add_days(self.long_ago, 9))):
                # Changed to another type: the earlier membership ended.
                frappe.db.set_value("Membership", {"member": member}, "status", "Cancelled")
                self.create_test_membership(
                    member,
                    name,
                    start_date=start,
                    skip_dues_schedule_creation=True,
                    sync_member_since=False,
                )
            if end:
                self._leave_4914(member, on=end)
            frappe.db.set_value("Member", member, {"dues_rate": 20, "member_since": self.long_ago})
        for day, count in ((today(), 1), (f"{self.year - 1}-12-31", 2), (f"{self.year - 1}-05-31", 3)):
            with self.subTest(day=day):
                snapshot = self._snapshot_4956("Daily", day)
                rows = json.loads(snapshot.by_membership_type)
                [row] = [row for row in rows if row["membership_type"] == membership_type]
                self.assertEqual((row["member_count"], row["revenue"]), (count, count * 20))
                self.assertNotIn(earlier_type, [row["membership_type"] for row in rows])
                self.assertAlmostEqual(snapshot.total_revenue, sum(flt(row["revenue"]) for row in rows))
                self.assertAlmostEqual(
                    snapshot.average_member_value,
                    snapshot.total_revenue / sum(row["member_count"] for row in rows),
                )

    def test_the_projected_revenue_is_that_of_the_page_for_the_year(self):
        with patch.object(snapshots, "calculate_projected_revenue", side_effect=lambda year: year * 10):
            for year in (self.year, self.year - 1):
                snapshot = self._snapshot_4956("Daily", f"{year}-01-01")
                self.assertEqual(snapshot.projected_annual_revenue, year * 10)

    def test_a_period_that_is_not_over_has_the_members_of_today(self):
        period = {"start_date": getdate(today()), "end_date": getdate(add_days(getdate(), 30))}

        def members():
            snapshot = frappe._dict()
            snapshots.calculate_member_metrics(snapshot, period)
            return snapshot.total_members

        before = members()
        self._left_4956(add_days(getdate(), 5), "Active")  # leaves later, is still a member
        for _ in range(2):
            self._member_4914(member_since=add_days(getdate(), 5))  # is not a member yet
        self.assertEqual(members() - before, 1)

    def test_the_cohorts_of_a_snapshot_are_those_of_the_page(self):
        month = getdate().replace(day=1)
        joined = add_months(month, -5)
        for end in (None, add_days(add_months(month, -3), 9), add_days(add_months(month, -1), 9)):
            self._left_4956(end, since=joined) if end else self._member_4914(member_since=joined)
        self._member_4914(member_since=add_months(month, -12))
        page = {row["cohort"]: row for row in analytics.get_cohort_analysis(cohort_interval="monthly")}
        for day, months in ((getdate(), 5), (add_months(month, -2), 3)):
            with self.subTest(day=day):
                cohorts = {
                    row["cohort"]: row for row in json.loads(self._snapshot_4956("Daily", day).cohort_data)
                }
                self.assertIn(joined.strftime("%Y-%m"), cohorts)
                self.assertLessEqual(len(cohorts), 12)
                self.assertNotIn(add_months(day.replace(day=1), -12).strftime("%Y-%m"), cohorts)
                self.assertLessEqual(max(cohorts), day.strftime("%Y-%m"))
                for name, row in cohorts.items():
                    figures = page[getdate(f"{name}-01").strftime("%b %Y")]
                    self.assertEqual(row["initial"], figures["initial"])
                    for step in figures["retention"][1:12]:
                        if f"month_{step['month']}" in row:
                            found = row[f"month_{step['month']}"]
                            self.assertEqual(found["count"], step["count"], (name, step))
                            self.assertAlmostEqual(found["percentage"], step["rate"])
                mine = cohorts[joined.strftime("%Y-%m")]
                self.assertEqual([k for k in mine if k.startswith("month_")], [f"month_{i}" for i in range(1, months + 1)])

    def test_a_snapshot_from_before_the_first_member_is_empty(self):
        snapshot = self._snapshot_4956("Daily", "1801-01-01")
        for name in ("total_members", "growth_rate", "retention_rate", "churn_rate", "average_member_value"):
            self.assertEqual(snapshot[name], 0, name)
        self.assertEqual(json.loads(snapshot.cohort_data), [])

    def test_a_snapshot_has_the_age_of_its_day_and_names_a_missing_payment_method(self):
        day = f"{self.year - 1}-05-31"

        def figures():
            snapshot = self._snapshot_4956("Daily", day)
            ages, methods = json.loads(snapshot.by_age_group), json.loads(snapshot.by_payment_method)
            return (
                {row["age_group"]: row["member_count"] for row in ages}.get("Under 25", 0),
                {row["payment_method"]: row["member_count"] for row in methods}.get("Not Set", 0),
            )

        before = figures()
        turned_25 = f"{self.year - 26}-06-15"  # two weeks after the day
        self._member_4914(birth_date=turned_25, member_since=self.long_ago, payment_method=None)
        self.assertEqual([a - b for a, b in zip(figures(), before)], [1, 1])

    def test_a_new_snapshot_says_that_it_has_the_new_calculation(self):
        name = snapshots.create_snapshot("Daily", "1990-05-05")
        self.assertEqual(frappe.db.get_value("Membership Analytics Snapshot", name, "counted_from_dates"), 1)
        meta = frappe.get_meta("Membership Analytics Snapshot").get_field("counted_from_dates")
        # An existing row gets the default of the new column: not marked.
        self.assertFalse(int(meta.default or 0))
        self.assertTrue(meta.in_list_view and meta.in_standard_filter and meta.read_only)


class TestForecast4956(OneCalculation4956):
    def _joined_each_month_4956(self, months=14):
        for back in range(months):
            self._member_4914([self.chapter], member_since=add_months(getdate().replace(day=1), -back))

    def test_the_history_of_the_forecast_is_the_number_of_members(self):
        self._joined_each_month_4956()
        self._people_4956()
        this_month = getdate().replace(day=1)
        self._left_4956(add_months(this_month, -2))
        self._left_4956(add_days(getdate(), 1), "Active")  # leaves tomorrow, is still a member
        result = forecast.forecast_member_growth(3)
        card = analytics.get_summary_metrics(self.year)["total_members"]
        self.assertEqual(result["metrics"]["current_members"], card)
        self.assertEqual(result["historical_trend"]["values"][-1], card)
        ends = [getdate(get_last_day(add_months(this_month, -back))) for back in range(11, 0, -1)]
        self.assertEqual(
            result["historical_trend"]["values"][:-1],
            [self._snapshot_4956("Daily", day).total_members for day in ends],
        )
        metrics = result["metrics"]
        self.assertEqual(metrics["expected_growth"], metrics["forecast_members"] - card)

    def test_people_who_left_make_the_forecast_lower(self):
        self._joined_each_month_4956()
        before = forecast.forecast_member_growth(6)["metrics"]["forecast_members"]
        month = getdate().replace(day=1)
        for back in range(12):
            self._left_4956(add_months(month, -back))
        after = forecast.forecast_member_growth(6)["metrics"]["forecast_members"]
        self.assertLess(after, before)

    def test_the_present_state_in_the_forecast_is_that_of_the_page(self):
        before = forecast.calculate_growth_scenarios()["current_state"]["members"]
        self._people_4956()
        now = forecast.calculate_growth_scenarios()["current_state"]["members"]
        self.assertEqual(now - before, 7)
        self.assertEqual(now, analytics.get_summary_metrics(self.year)["total_members"])

    def test_who_left_in_the_last_twelve_months_are_the_churn(self):
        start = add_months(getdate(), -12)
        for _ in range(3):
            self._member_4914(member_since=self.long_ago)
        at_start = self._snapshot_4956("Daily", add_days(start, -1)).total_members
        before = forecast.calculate_current_churn_rate()
        self._left_4956(start)  # the first day that counts
        self._left_4956(add_days(start, -1))  # was gone at the start
        self._left_4956(today(), since=add_days(getdate(), -30))  # not there at the start
        after = forecast.calculate_current_churn_rate()
        lost = round(before * at_start / 100)
        self.assertAlmostEqual(after, (lost + 1) / (at_start + 1) * 100)

    def test_the_income_per_member_is_that_of_the_members(self):
        self._joined_each_month_4956(12)
        membership_type = self.create_test_membership_type("Forecast type").name
        member = self._member_4914(member_since=self.long_ago)
        self.create_test_membership(
            member, membership_type, start_date=self.long_ago, skip_dues_schedule_creation=True
        )
        frappe.db.set_value("Member", member, {"dues_rate": 48, "member_since": self.long_ago})
        snapshot = self._snapshot_4956("Daily", today())
        self.assertGreater(snapshot.average_member_value, 0)
        self.assertAlmostEqual(
            forecast.forecast_revenue(3)["avg_member_value"], snapshot.average_member_value, 2
        )
        self.assertAlmostEqual(
            forecast.calculate_growth_scenarios()["current_state"]["annual_revenue"], snapshot.total_revenue, 2
        )

    def test_the_season_and_the_growth_use_the_new_members_of_three_years(self):
        def months():
            return {row.period: row.new_members for row in self._new_by_month_4956()}

        before = months()
        first = add_years(getdate(), -3)
        for joined in (first, add_days(first, -1), today(), add_days(getdate(), 1)):
            self._member_4914(member_since=joined)
        self._member_4914(member_since=first, status="Rejected")
        after = months()
        added = {month: n - before.get(month, 0) for month, n in after.items() if n != before.get(month, 0)}
        self.assertEqual(added, {first.strftime("%Y-%m"): 1, getdate().strftime("%Y-%m"): 1})

        # In order of time November comes first, in the list of months January.
        for joined in (f"{self.year - 1}-11-15", f"{self.year}-01-01"):
            self._member_4914(member_since=joined)
        after = months()
        counts = {}
        for month, count in sorted(after.items()):
            counts.setdefault(int(month[-2:]), []).append(count)
        average = sum(after.values()) / len(after)
        expected = {
            calendar.month_name[month]: round(sum(n) / len(n) / average, 2) for month, n in sorted(counts.items())
        }
        self.assertEqual(list(forecast.detect_seasonal_patterns()["seasonal_indices"].items()), list(expected.items()))

        years = {}
        for month, count in sorted(after.items()):
            years[month[:4]] = years.get(month[:4], 0) + count
        totals = list(years.values())
        rates = [(now - last) / last * 100 for last, now in zip(totals, totals[1:])]
        self.assertAlmostEqual(forecast.calculate_historical_growth_rate(), sum(rates) / len(rates))

    def _new_by_month_4956(self):
        """The new members of the last three years as the page counts them."""
        first = add_years(getdate(), -3)
        return frappe.db.sql(
            f"""SELECT DATE_FORMAT(m.member_since, '%%Y-%%m') as period, COUNT(*) as new_members
            FROM `tabMember` m WHERE {analytics.NEW_MEMBER_SQL} GROUP BY period""",
            [first, getdate()],
            as_dict=True,
        )

    def test_the_forecast_looks_back_three_years(self):
        for back in range(20, 32):
            self._member_4914(member_since=add_months(getdate().replace(day=1), -back))
        self.assertNotIn("error", forecast.forecast_member_growth(1))

    def test_the_forecast_opens_with_the_number_of_months_as_text(self):
        """That is how the browser sends it."""
        self._joined_each_month_4956(12)
        result = frappe.call(forecast.get_predictive_analytics, months_ahead="6")
        self.assertEqual(len(result["member_growth_forecast"]["forecast"]["values"]), 6)

    def test_the_number_of_months_is_from_1_to_36(self):
        self._joined_each_month_4956(12)
        for months in (1, "36"):
            result = frappe.call(forecast.get_predictive_analytics, months_ahead=months)
            self.assertEqual(len(result["member_growth_forecast"]["forecast"]["values"]), int(months))
        for months in (0, -1, 37, "0", "37", "100000", "", "six", "1.5"):
            with self.subTest(months=months):
                with self.assertRaisesRegex(frappe.ValidationError, "must be from 1 to 36"):
                    frappe.call(forecast.get_predictive_analytics, months_ahead=months)


class TestAlertsAndGoals4956(OneCalculation4956):
    def _metric_4956(self, metric, frequency="Daily"):
        rule = frappe.new_doc("Analytics Alert Rule")
        rule.update({"metric": metric, "check_frequency": frequency})
        return rule.get_metric_value()

    def test_an_alert_rule_counts_the_members_of_the_page(self):
        before = self._metric_4956("Total Members")
        self._people_4956()
        self.assertEqual(self._metric_4956("Total Members") - before, 7)
        self.assertEqual(
            self._metric_4956("Total Members"), analytics.get_summary_metrics(self.year)["total_members"]
        )

    def test_an_alert_rule_counts_new_members_from_its_first_day(self):
        frequencies = {"Hourly": 1, "Daily": 1, "Weekly": 7, "Monthly": 30}
        before = {name: self._metric_4956("New Members", name) for name in frequencies}
        for days in (0, 1, 6, 7, 29, 30, -1):
            self._member_4914(member_since=add_days(getdate(), -days))
        self._member_4914(status="Rejected")
        added = {name: self._metric_4956("New Members", name) - before[name] for name in frequencies}
        self.assertEqual(added, {"Hourly": 2, "Daily": 2, "Weekly": 4, "Monthly": 6})

    def test_an_alert_rule_has_the_growth_and_churn_of_its_period(self):
        for _ in range(3):
            self._member_4914(member_since=self.long_ago)
        start = add_days(getdate(), -30)
        self._left_4956(start)
        self._left_4956(add_days(start, -1))  # left before the period
        self._member_4914(member_since=start)
        self._member_4914(member_since=start)
        expected = snapshots.growth_figures(start, getdate())
        self.assertAlmostEqual(self._metric_4956("Growth Rate"), expected["growth_rate"])
        at_start = self._snapshot_4956("Daily", add_days(start, -1)).total_members
        lost = analytics._count_members(
            f"{analytics.LOST_MEMBER_SQL} AND m.member_since < %s", [start, getdate(), start], None
        )
        self.assertGreaterEqual(lost, 1)
        self.assertAlmostEqual(self._metric_4956("Churn Rate"), lost / at_start * 100)

    def test_the_goal_for_member_growth_counts_who_left_without_a_request(self):
        goal = frappe.new_doc("Membership Goal")
        goal.update({"start_date": f"{self.year}-01-01", "end_date": f"{self.year}-12-31"})
        goal.update({"applies_to_all_chapters": 1})
        before = goal.calculate_member_growth()
        self._people_4956()
        self.assertEqual(goal.calculate_member_growth() - before, -2)
        self.assertEqual(goal.calculate_member_growth(), analytics.get_summary_metrics(self.year)["net_growth"])
        goal.update({"applies_to_all_chapters": 0, "chapter": self.chapter})
        self.assertEqual(goal.calculate_member_growth(), -2)
        self.assertEqual(
            analytics.get_summary_metrics(self.year, filters={"chapter": self.chapter})["net_growth"], -2
        )

    def test_the_mail_about_many_leavers_counts_who_left_since_yesterday(self):
        manager = AlertManager()
        manager.alert_thresholds["member_churn_daily"] = 0

        def leavers():
            with patch.object(manager, "send_alert") as send:
                manager.check_business_process_alerts()
            sent = [call.kwargs for call in send.call_args_list if call.kwargs["alert_type"] == "HIGH_MEMBER_CHURN"]
            return sent[0]["details"]["member_changes"] if sent else 0

        before = leavers()
        self._left_4956(today())
        self._left_4956(add_days(getdate(), -1), "Banned")
        self._left_4956(today(), "Deceased")
        # Left long ago; only the record was saved today.
        self._left_4956(f"{self.year - 2}-01-01")
        self.assertEqual(leavers() - before, 3)

    def test_the_daily_mail_counts_who_joined_yesterday(self):
        manager = AlertManager()

        def in_mail():
            with patch.object(manager, "_email_alert_recipients") as send:
                manager.generate_daily_report()
            return int(re.search(r"New Members[^:]*: (\d+)", send.call_args.kwargs["body"])[1])

        before = in_mail()
        yesterday = add_days(getdate(), -1)
        for joined in (yesterday, today(), add_days(getdate(), -2)):
            self._member_4914(member_since=joined)
        self._member_4914(member_since=yesterday, status="Rejected")
        self.assertEqual(in_mail() - before, 1)
