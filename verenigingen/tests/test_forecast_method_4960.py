"""#4960: the method of the forecast, the growth scenarios, the seasons and the scheduled snapshots.

Each figure is worked out by hand for a small group of members. The figures cover the whole site, so
``_group_4960`` takes the date of joining away from all other members: they are then in no figure. That,
and the dates of the group, are set without a commit (declared shortcut), so they end with the test.
"""

import json
from unittest.mock import patch

import frappe
import numpy as np
from freezegun import freeze_time

from verenigingen.tests.test_membership_analytics_figures_4914 import AnalyticsFigures4914
from verenigingen.verenigingen.doctype.membership_analytics_snapshot import (
    membership_analytics_snapshot as snapshots,
)
from verenigingen.verenigingen.page.membership_analytics import predictive_analytics as forecast

SNAPSHOT = "Membership Analytics Snapshot"
# The last complete month is May 2026. The 36 months before are June 2023 to May 2026.
DAY = "2026-06-15 12:00:00"
LONG_AGO = "2010-03-10"


class Method4960(AnalyticsFigures4914):
    def _group_4960(self, *people):
        """(joined, left or None, number) or (joined, status, number); nobody else has a date of joining."""
        names = []
        for joined, left, number in people:
            for _ in range(number):
                fields = {"member_since": joined}
                if left == "Rejected":
                    fields["status"] = left
                elif left:
                    fields.update({"status": "Quit", "member_end_date": left})
                names.append(self._member_4914(**fields))
        others = {"name": ["not in", names or [""]], "member_since": ["is", "set"]}
        frappe.db.set_value("Member", others, "member_since", None, update_modified=False)


class TestForecast4960(Method4960):
    def test_the_history_has_every_month_also_without_new_members(self):
        self._group_4960(
            (LONG_AGO, None, 4), ("2025-12-31", None, 2), (LONG_AGO, "2026-03-10", 1), ("2026-06-02", None, 1)
        )
        with freeze_time(DAY):
            trend = forecast.forecast_member_growth()["historical_trend"]
        self.assertEqual(
            list(zip(trend["months"], trend["values"])),
            [("Jun 2025", 5), ("Jul 2025", 5), ("Aug 2025", 5), ("Sep 2025", 5), ("Oct 2025", 5)]
            + [("Nov 2025", 5), ("Dec 2025", 7), ("Jan 2026", 7), ("Feb 2026", 7), ("Mar 2026", 6)]
            + [("Apr 2026", 6), ("May 2026", 6), ("Jun 2026 (today)", 7)],
        )

    def test_without_new_members_and_leavers_the_forecast_is_the_same_number(self):
        self._group_4960((LONG_AGO, None, 4))
        with freeze_time(DAY):
            result = forecast.forecast_member_growth(3)
        self.assertEqual(result["forecast"]["values"], [4, 4, 4])
        self.assertEqual(
            result["metrics"],
            {"current_members": 4, "forecast_members": 4, "expected_growth": 0, "growth_rate": 0.0},
        )

    def test_a_steady_line_goes_on_from_the_last_complete_month(self):
        """One more member a month: 40 at the end of May 2026, so 41 in June, 42 in July."""
        months = [f"{2023 + (5 + i) // 12}-{(5 + i) % 12 + 1:02d}-01" for i in range(36)]
        self._group_4960((LONG_AGO, None, 4), *[(month, None, 1) for month in months], ("2026-06-01", None, 9))
        with freeze_time(DAY):
            result = forecast.forecast_member_growth(3)
        # The nine of the month that is not over are members today, but do not bend the line.
        self.assertEqual(result["metrics"]["current_members"], 49)
        self.assertEqual(result["forecast"]["months"], ["July 2026", "August 2026", "September 2026"])
        self.assertEqual(result["forecast"]["values"], [42, 43, 44])

    def test_all_of_the_last_36_months_count_and_none_before(self):
        """40 joined in the 20th of the 36 months, so 4 members became 44. The curve through the last 24
        months, or through 48, is another one."""
        self._group_4960((LONG_AGO, None, 4), ("2025-01-01", None, 40))
        with freeze_time(DAY):
            values = forecast.forecast_member_growth(12)["forecast"]["values"]
        counts = [4] * 19 + [44] * 17  # June 2023 to December 2024, January 2025 to May 2026
        curve = np.polynomial.Polynomial.fit(range(1, 37), counts, 2)
        # July 2026 is month 38
        self.assertEqual(values, [round(curve(38 + i)) for i in range(12)])
        self.assertGreater(values[-1], 60)

    def test_a_steady_loss_goes_down(self):
        months = [f"{2023 + (5 + i) // 12}-{(5 + i) % 12 + 1:02d}-01" for i in range(36)]
        self._group_4960((LONG_AGO, None, 5), *[(LONG_AGO, month, 1) for month in months])
        with freeze_time(DAY):
            # 5 at the end of May, so 3 at the end of July; never below 0.
            self.assertEqual(forecast.forecast_member_growth(6)["forecast"]["values"], [3, 2, 1, 0, 0, 0])

    def test_with_less_than_12_complete_months_there_is_a_sentence_and_no_number(self):
        self._group_4960(("2025-07-01", None, 3))
        with freeze_time(DAY):
            result = forecast.forecast_member_growth()
            revenue = forecast.forecast_revenue()
        self.assertEqual(
            result, {"error": "There is no forecast: it needs 12 complete months with members, and there are 11."}
        )
        self.assertEqual(revenue, {"error": "There is no forecast of the revenue without one of the members."})

    def test_with_12_complete_months_there_is_a_forecast(self):
        self._group_4960(("2025-06-30", None, 3))
        with freeze_time(DAY):
            self.assertEqual(forecast.forecast_member_growth(1)["forecast"]["values"], [3])

    def test_without_members_there_is_a_sentence(self):
        self._group_4960()
        with freeze_time(DAY):
            self.assertIn("there are 0.", forecast.forecast_member_growth()["error"])


class TestScenarios4960(Method4960):
    def _scenarios_4960(self):
        with freeze_time(DAY):
            return forecast.calculate_growth_scenarios()

    def _in_a_year_4960(self, result):
        return {
            key: (scenario["growth_rate"], scenario["projections"]["year_1"]["members"])
            for key, scenario in result["scenarios"].items()
        }

    def test_growth_compares_twelve_complete_months_with_the_twelve_before(self):
        self._group_4960(
            (LONG_AGO, None, 7),
            ("2024-05-31", None, 1),  # too early
            ("2024-06-01", None, 3),
            ("2025-05-31", None, 1),
            ("2025-06-01", None, 4),
            ("2026-05-31", None, 1),
            ("2026-06-01", None, 3),  # this month is not over
            ("2025-08-01", "Rejected", 1),
        )
        result = self._scenarios_4960()
        # 5 against 4 new members is 25%; 20 members now.
        self.assertEqual(result["current_state"]["growth_rate"], 25)
        self.assertEqual(
            self._in_a_year_4960(result),
            {
                "conservative": (12.5, 22),
                "moderate": (25, 25),
                "optimistic": (37.5, 27),
                "aggressive": (50, 30),
            },
        )

    def test_with_fewer_new_members_the_optimistic_scenario_is_still_the_better_one(self):
        self._group_4960((LONG_AGO, None, 13), ("2024-06-01", None, 4), ("2025-06-01", None, 3))
        # 3 against 4 new members is -25%; 20 members now.
        self.assertEqual(
            self._in_a_year_4960(self._scenarios_4960()),
            {
                "conservative": (-37.5, 12),
                "moderate": (-25, 15),
                "optimistic": (-12.5, 17),
                "aggressive": (0, 20),
            },
        )

    def test_nobody_new_in_the_last_year_is_not_less_than_no_members(self):
        self._group_4960((LONG_AGO, None, 6), ("2024-06-01", None, 4))
        scenarios = self._scenarios_4960()["scenarios"]
        self.assertEqual(
            [s["projections"]["year_3"]["members"] for s in scenarios.values()], [0, 0, 1, 10]
        )
        self.assertEqual(scenarios["conservative"]["growth_rate"], -100)

    def test_with_less_than_24_complete_months_there_is_a_sentence_and_no_percentage(self):
        self._group_4960(("2024-07-01", None, 4), ("2025-07-01", None, 8))
        result = self._scenarios_4960()
        self.assertEqual(
            result["error"], "There are no scenarios: they need 24 complete months with members, and there are 23."
        )
        self.assertNotIn("scenarios", result)
        self.assertEqual((result["current_state"]["members"], result["current_state"]["growth_rate"]), (12, None))
        with freeze_time(DAY):
            self.assertNotIn("Growth", [r["category"] for r in forecast.generate_recommendations()])

    def test_without_new_members_to_compare_with_there_is_a_sentence_and_no_percentage(self):
        self._group_4960((LONG_AGO, None, 4), ("2025-07-01", None, 8))
        result = self._scenarios_4960()
        self.assertEqual(
            result["error"], "There are no scenarios: nobody joined in the year before the last 12 complete months."
        )
        self.assertNotIn("scenarios", result)


class TestSeasonsAndChurn4960(Method4960):
    def test_every_calendar_month_counts_the_same(self):
        self._group_4960(
            (LONG_AGO, None, 1),
            ("2023-05-31", None, 5),  # too early
            ("2024-07-01", None, 2),
            ("2025-03-31", None, 1),
            ("2026-01-05", None, 3),
            ("2026-06-10", None, 7),  # this month is not over
        )
        with freeze_time(DAY):
            seasons = forecast.detect_seasonal_patterns()
        # 6 people in 12 calendar months is 0.5 on average: 3 in January is 6 times that.
        months = "January February March April May June July August September October November December"
        expected = {**dict.fromkeys(months.split(), 0.0), "January": 6.0, "March": 2.0, "July": 4.0}
        self.assertEqual(list(seasons["seasonal_indices"].items()), list(expected.items()))
        self.assertEqual([s["month"] for s in seasons["peak_seasons"]], ["January", "July", "March"])

    def test_with_fourteen_months_no_calendar_month_counts_twice(self):
        self._group_4960(("2025-04-01", None, 5), ("2026-04-01", None, 1), ("2026-01-01", None, 1))
        with freeze_time(DAY):
            indices = forecast.detect_seasonal_patterns()["seasonal_indices"]
        self.assertEqual({m: i for m, i in indices.items() if i}, {"January": 6.0, "April": 6.0})
        self.assertEqual(len(indices), 12)

    def test_without_a_year_of_new_members_there_is_a_sentence(self):
        for people in (("2025-07-01", None, 3), (LONG_AGO, None, 3)):
            with self.subTest(joined=people[0]):
                self._group_4960(people)
                with freeze_time(DAY):
                    result = forecast.detect_seasonal_patterns()
                self.assertEqual(list(result), ["error"])

    def test_two_percentage_points_less_churn(self):
        for churn, members, points, saved in (
            (10.1, 500, "from 10.1% to 8.1%", "about 10 more members"),
            (25, 40, "from 25.0% to 23.0%", "less than 1 more member "),
        ):
            with self.subTest(churn=churn):
                with patch.object(forecast, "calculate_current_churn_rate", return_value=churn):
                    with patch.object(forecast, "count_members", return_value=members):
                        [text] = [
                            r["impact"] for r in forecast.generate_recommendations() if r["category"] == "Retention"
                        ]
                self.assertIn("two percentage points", text)
                self.assertIn(points, text)
                self.assertIn(saved, text)


class TestScheduledSnapshots4960(Method4960):
    def _run_4960(self, day):
        with patch.object(snapshots, "today", return_value=day), patch.object(frappe.db, "commit"):
            snapshots.create_scheduled_snapshots()

    def _made_4960(self):
        rows = frappe.get_all(
            SNAPSHOT,
            filters={"snapshot_date": ["between", ["1995-01-01", "1997-12-31"]]},
            fields=["snapshot_type", "snapshot_date", "period"],
        )
        return sorted((row.snapshot_type, str(row.snapshot_date), row.period) for row in rows)

    # 8 February 1996 was a Thursday.
    ENDED = [
        ("Daily", "1996-02-06", "1996-02-06"),
        ("Daily", "1996-02-07", "1996-02-07"),
        ("Monthly", "1996-01-31", "January 1996"),
        ("Quarterly", "1995-12-31", "Q4 1995"),
        ("Weekly", "1996-02-04", "Week 1996-05"),
        ("Yearly", "1995-12-31", "1995"),
    ]

    def test_each_type_is_of_the_period_that_has_ended_and_dated_on_its_last_day(self):
        self._run_4960("1996-02-08")
        self.assertEqual(self._made_4960(), self.ENDED)

    def test_the_first_day_of_a_period_makes_the_one_that_ended_the_day_before(self):
        self._run_4960("1996-01-01")  # a Monday
        last_day = {row[:2] for row in self._made_4960()}
        self.assertEqual(
            last_day,
            {(name, "1995-12-31") for name in ("Daily", "Weekly", "Monthly", "Quarterly", "Yearly")}
            | {("Daily", "1995-12-30")},
        )

    def test_the_last_day_of_a_period_is_not_over(self):
        self._run_4960("1996-03-31")  # a Sunday, the end of a week, a month and a quarter
        self.assertEqual(
            {row[0]: row[1] for row in self._made_4960()},
            {
                "Daily": "1996-03-30",
                "Weekly": "1996-03-24",
                "Monthly": "1996-02-29",
                "Quarterly": "1995-12-31",
                "Yearly": "1995-12-31",
            },
        )

    def test_a_second_run_and_a_later_run_make_no_second_one(self):
        self._run_4960("1996-02-08")
        self._run_4960("1996-02-08")
        self.assertEqual(self._made_4960(), self.ENDED)
        # The job did not run on the 9th: both days are there after the 10th.
        self._run_4960("1996-02-10")
        days = [("Daily", "1996-02-08", "1996-02-08"), ("Daily", "1996-02-09", "1996-02-09")]
        self.assertEqual(self._made_4960(), sorted(self.ENDED + days))

    def test_a_snapshot_of_the_old_way_stays_and_does_not_stop_the_new_one(self):
        old = frappe.get_doc(
            {"doctype": SNAPSHOT, "snapshot_type": "Monthly", "snapshot_date": "1996-01-01", "total_members": 77}
        ).insert()
        self._run_4960("1996-02-08")
        self.assertEqual(old.reload().total_members, 77)
        monthly = [row for row in self._made_4960() if row[0] == "Monthly"]
        self.assertEqual(monthly, [("Monthly", "1996-01-01", None), ("Monthly", "1996-01-31", "January 1996")])

    def test_the_figures_are_those_of_the_whole_period(self):
        self._group_4960(
            ("1990-01-01", None, 10),
            ("1996-01-01", None, 2),
            ("1996-01-31", None, 1),
            ("1996-02-01", None, 4),
            ("1990-01-01", "1996-01-31", 5),
        )
        self._run_4960("1996-02-08")
        month = frappe.get_doc(SNAPSHOT, {"snapshot_type": "Monthly", "snapshot_date": "1996-01-31"})
        # 15 at the start, 3 joined and 5 left: 13 at the end.
        self.assertEqual(
            (month.total_members, month.new_members, month.lost_members, month.net_growth), (13, 3, 5, -2)
        )
        self.assertAlmostEqual(month.growth_rate, -2 / 15 * 100, 3)
        self.assertAlmostEqual(month.churn_rate, 5 / 15 * 100, 3)
        self.assertEqual(json.loads(month.by_age_group)[0]["member_count"], 13)

    def test_an_error_in_one_type_is_logged_and_the_others_are_made(self):
        create = snapshots.create_snapshot

        def fail_for_the_month(snapshot_type, day):
            if snapshot_type == "Monthly":
                raise RuntimeError("the month is broken")
            return create(snapshot_type, day)

        title = "Analytics snapshot not made: Monthly 1996-01-31"
        with patch.object(snapshots, "create_snapshot", side_effect=fail_for_the_month):
            # The job commits each type; without a commit in the test a rollback would undo those before.
            with patch.object(frappe.db, "rollback") as rollback:
                self._run_4960("1996-02-08")
        rollback.assert_called_once_with()
        self.assertEqual(self._made_4960(), [row for row in self.ENDED if row[0] != "Monthly"])
        errors = frappe.get_all("Error Log", filters={"method": title}, pluck="error")
        self.assertEqual(len(errors), 1)
        self.assertIn("the month is broken", errors[0])

        # The next run makes the one that is missing.
        self._run_4960("1996-02-08")
        self.assertEqual(self._made_4960(), self.ENDED)
