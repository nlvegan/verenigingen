"""#4914: chapter growth stopped after 60 months, the filters skipped most figures, new members were
counted in two ways, and the trend for a quarter or a month was empty.

The figures cover the whole site. A test therefore compares a figure before and after it builds its
own members, or it filters on a chapter that only that test uses.

Probe shortcut (declared): members, chapters, memberships, invoices and payments are real documents.
Only the dates, the status and the links that the figures read are set with ``db.set_value``.
"""

import re
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

import frappe
from frappe.utils import add_days, add_months, add_years, flt, get_last_day, getdate, today
from openpyxl import load_workbook

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.sepa_test_company import ensure_default_gl_bank_account, get_eur_test_company
from verenigingen.verenigingen.page.membership_analytics import membership_analytics as analytics


class AnalyticsFigures4914(EnhancedTestCase):
    def _chapter_4914(self, label="Chapter"):
        return self.create_test_chapter(chapter_name=f"{label} T4914 {frappe.generate_hash(length=6)}").name

    def _member_4914(self, chapters=(), birth_date="1980-01-01", **fields):
        member = self.create_test_member(
            first_name="Figure", last_name=f"T{frappe.generate_hash(length=8)}", birth_date=str(birth_date)
        )
        for chapter in chapters:
            self._chapter_row_4914(chapter, member.name)
        frappe.db.set_value("Member", member.name, {"status": "Active", "member_since": today(), **fields})
        return member.name

    def _chapter_row_4914(self, chapter, member, enabled=1, status="Active"):
        row = frappe.get_doc(
            {
                "doctype": "Chapter Member",
                "parent": chapter,
                "parenttype": "Chapter",
                "parentfield": "members",
                "member": member,
                "enabled": enabled,
                "status": status,
            }
        )
        row.db_insert()
        return row.name

    def _leave_4914(self, member, on=None):
        """What an executed termination leaves behind (termination_integration)."""
        frappe.db.set_value("Member", member, {"status": "Quit", "member_end_date": on or today()})
        frappe.db.set_value(
            "Chapter Member", {"member": member, "enabled": 1}, {"enabled": 0, "status": "Inactive"}
        )
        frappe.db.set_value("Membership", {"member": member, "status": "Active"}, "status", "Cancelled")


class TestNewMembersAndTrend4914(AnalyticsFigures4914):
    def _period_4914(self, period):
        this_day = getdate()
        if period == "year":
            return this_day.replace(month=1, day=1), this_day.replace(month=12, day=31)
        if period == "quarter":
            start = this_day.replace(month=(this_day.month - 1) // 3 * 3 + 1, day=1)
            return start, getdate(get_last_day(add_months(start, 2)))
        return this_day.replace(day=1), getdate(get_last_day(this_day))

    def test_card_trend_and_chapter_count_the_same_new_members(self):
        chapter = self._chapter_4914()
        filters = {"chapter": chapter}
        for period in ("year", "quarter", "month"):
            start, end = self._period_4914(period)
            for joined in (start, end, add_days(start, -1), add_days(end, 1)):
                self._member_4914([chapter], member_since=joined)
            self._member_4914([chapter], member_since=start, status="Rejected")
            gone = self._member_4914([chapter], member_since=start)
            self._leave_4914(gone, on=end)
        for period in ("year", "quarter", "month"):
            with self.subTest(period=period):
                data = analytics.get_dashboard_data(getdate().year, period, filters=filters)
                start, end = self._period_4914(period)
                in_chapter = frappe.get_all(
                    "Chapter Member", filters={"parent": chapter}, pluck="member", distinct=True
                )
                period_filter = ["between", [start, end]]
                new = frappe.db.count(
                    "Member",
                    {"name": ["in", in_chapter], "member_since": period_filter, "status": ["!=", "Rejected"]},
                )
                lost = frappe.db.count(
                    "Member", {"name": ["in", in_chapter], "member_end_date": period_filter, "status": "Quit"}
                )
                self.assertGreaterEqual(new, 3)
                self.assertGreaterEqual(lost, 1)
                self.assertEqual(data["summary"]["new_members"], new)
                self.assertEqual(data["summary"]["lost_members"], lost)
                self.assertEqual(sum(p["new_members"] for p in data["growth_trend"]), new)
                self.assertEqual(sum(p["lost_members"] for p in data["growth_trend"]), lost)
                self.assertEqual(sum(p["net_growth"] for p in data["growth_trend"]), new - lost)
                if period == "year":
                    [row] = data["segmentation"]["by_chapter"]
                    self.assertEqual((row["name"], row["new_members"]), (chapter, new))

    def test_a_rejected_application_is_no_new_member_in_the_trend(self):
        def trend():
            return sum(p["new_members"] for p in analytics.get_growth_trend(getdate().year))

        before = trend()
        self._member_4914(status="Rejected")
        self.assertEqual(trend(), before)
        self._member_4914()
        self.assertEqual(trend(), before + 1, "control: a member does count")

    def test_a_rejected_application_does_not_move_the_insight_about_chapters(self):
        year = 1931  # nobody else joined then
        busy, quiet = self._chapter_4914("Busy"), self._chapter_4914("Quiet")
        for chapter in (busy, quiet):
            self._member_4914([chapter], member_since=f"{year}-05-01")
        for _ in range(4):
            self._member_4914([busy], member_since=f"{year}-05-01", status="Rejected")
        self.assertNotIn("growing", str(analytics.get_top_insights(year)))
        for _ in range(4):
            self._member_4914([busy], member_since=f"{year}-05-01")
        self.assertIn(f"Chapter {busy} growing 67% faster than average", str(analytics.get_top_insights(year)))

    def test_a_month_has_days_and_a_quarter_has_weeks_from_monday(self):
        chapter = self._chapter_4914()
        year = getdate().year
        start, end = self._period_4914("month")
        self._member_4914([chapter], member_since=add_days(start, 9))
        days = analytics.get_growth_trend(year, "month", {"chapter": chapter})
        self.assertEqual(len(days), end.day)
        self.assertEqual([d["period"] for d in days[:2]], [f"1 {start:%b}", f"2 {start:%b}"])
        self.assertEqual([i for i, d in enumerate(days, 1) if d["new_members"]], [10])

        start, end = self._period_4914("quarter")
        monday = next(start + timedelta(days=i) for i in range(1, 8) if (start + timedelta(days=i)).weekday() == 0)
        chapter = self._chapter_4914()
        for joined in (start, add_days(monday, -1), monday, add_days(monday, 6), end):
            self._member_4914([chapter], member_since=joined)
        weeks = analytics.get_growth_trend(year, "quarter", {"chapter": chapter})
        self.assertEqual([w["new_members"] for w in weeks], [2, 2, *[0] * (len(weeks) - 3), 1])
        self.assertIn(len(weeks), (14, 15))
        self.assertTrue(weeks[-1]["period"].endswith(f"{end.day} {end:%b}"), weeks[-1])
        self.assertEqual(weeks[1]["period"].split(" ")[0].split("-")[0], str(monday.day))

    def test_the_label_of_a_week_names_its_first_and_last_day(self):
        self.assertEqual(analytics._week_label(getdate("2026-10-05"), getdate("2026-10-11")), "5-11 Oct")
        self.assertEqual(analytics._week_label(getdate("2026-10-26"), getdate("2026-11-01")), "26 Oct-1 Nov")
        self.assertEqual(analytics._week_label(getdate("2026-11-30"), getdate("2026-11-30")), "30 Nov")

    def test_the_goal_for_member_growth_leaves_out_a_rejected_application(self):
        chapter = self._chapter_4914()
        goal = frappe.new_doc("Membership Goal")
        goal.update({"start_date": today(), "end_date": today(), "chapter": chapter})
        self._member_4914([chapter])
        self._member_4914([chapter], status="Rejected")
        self.assertEqual(goal.calculate_member_growth(), 1)


class TestChapterGrowth4914(AnalyticsFigures4914):
    def _growth_4914(self, chapter, year=None, **filters):
        year = year or getdate().year
        growth = analytics.get_segmentation_data(year, filters=filters)["chapter_growth_over_time"]
        return [(getdate(p["date"]), p["member_count"]) for p in growth["time_series"].get(chapter, [])]

    def _count_on_4914(self, points, day):
        """The figure of the last point on or before the day."""
        return [count for date, count in points if date <= getdate(day)][-1]

    def test_the_line_of_an_old_chapter_reaches_today(self):
        chapter = self._chapter_4914()
        for months in (100, 70, 20):
            self._member_4914([chapter], member_since=add_months(getdate(), -months))
        self._member_4914([chapter])
        points = self._growth_4914(chapter)
        self.assertEqual(points[-1], (getdate(), 4))
        self.assertEqual(points[0][1], 1)
        self.assertLessEqual(len(points), 61)
        self.assertEqual(points, sorted(set(points)))
        self.assertEqual(self._count_on_4914(points, add_months(getdate(), -60)), 2)
        self.assertEqual(self._count_on_4914(points, add_months(getdate(), -1)), 3)

    def test_a_past_year_ends_on_its_last_day(self):
        chapter = self._chapter_4914()
        last_year = getdate().year - 1
        self._member_4914([chapter], member_since=f"{last_year - 9}-02-03")
        self._member_4914([chapter], member_since=f"{last_year}-12-31")
        self._member_4914([chapter])
        self.assertEqual(self._growth_4914(chapter, last_year)[-1], (getdate(f"{last_year}-12-31"), 2))

    def test_someone_who_joins_later_is_not_counted_yet(self):
        chapter = self._chapter_4914()
        self._member_4914([chapter])
        self._member_4914([chapter], member_since=add_days(getdate(), 1))
        self.assertEqual(self._growth_4914(chapter), [(getdate(), 1)])

    def test_the_points_are_at_most_sixty_and_end_on_the_last_day(self):
        for start, end, first, second, number in (
            ("2026-10-15", "2026-12-25", "2026-10-31", "2026-11-30", 3),
            ("2021-12-31", "2026-11-30", "2021-12-31", "2022-01-31", 60),
            ("2021-11-30", "2026-11-30", "2021-12-31", "2022-03-31", 21),
            ("2026-12-25", "2026-12-25", "2026-12-25", None, 1),
            ("1900-01-01", "2026-12-31", "1901-12-31", "1903-12-31", 64),
        ):
            with self.subTest(start=start, end=end):
                points = analytics._growth_dates(getdate(start), getdate(end))
                if number > 60:
                    self.assertLessEqual(len(points), 60)
                else:
                    self.assertEqual(len(points), number)
                    self.assertEqual(str(points[0]), first)
                    if second:
                        self.assertEqual(str(points[1]), second)
                self.assertEqual(str(points[-1]), end)

    def test_a_young_chapter_starts_later_than_an_old_one(self):
        old, young = self._chapter_4914("Old"), self._chapter_4914("Young")
        self._member_4914([old], member_since=add_months(getdate(), -30))
        joined = add_months(getdate(), -5)
        self._member_4914([young], member_since=joined)
        points = self._growth_4914(young)
        self.assertGreaterEqual(points[0][0], joined)
        self.assertEqual({count for _, count in points}, {1})
        self.assertGreater(len(self._growth_4914(old)), len(points))

    def test_a_suspended_member_with_an_end_date_counts_until_that_day(self):
        chapter = self._chapter_4914()
        self._member_4914([chapter], member_since=add_months(getdate(), -30))
        self._member_4914(
            [chapter],
            member_since=add_months(getdate(), -30),
            member_end_date=add_months(getdate(), -10),
            status="Suspended",
        )
        points = self._growth_4914(chapter)
        self.assertEqual((points[0][1], points[-1][1]), (2, 1))

    def test_a_member_counts_once_in_each_chapter(self):
        one, other = self._chapter_4914("One"), self._chapter_4914("Other")
        member = self._member_4914([one, one, other])
        self.create_test_volunteer(member_name=member)
        for chapter in (one, other):
            with self.subTest(chapter=chapter):
                self.assertEqual(self._growth_4914(chapter)[-1][1], 1)
                data = analytics.get_segmentation_data(getdate().year)
                [row] = [r for r in data["by_chapter"] if r["name"] == chapter]
                self.assertEqual((row["total_members"], row["new_members"]), (1, 1))
                [row] = [r for r in data["volunteer_participation_by_chapter"] if r["chapter"] == chapter]
                self.assertEqual((row["volunteers"], row["non_volunteers"], row["total_members"]), (1, 0, 1))

    def test_a_chosen_chapter_shows_only_that_chapter(self):
        one, other = self._chapter_4914("One"), self._chapter_4914("Other")
        self._member_4914([one, other])
        data = analytics.get_segmentation_data(getdate().year, filters={"chapter": one})
        self.assertEqual([r["name"] for r in data["by_chapter"]], [one])
        self.assertEqual([r["chapter"] for r in data["volunteer_participation_by_chapter"]], [one])
        self.assertEqual(data["chapter_growth_over_time"]["chapters"], [one])
        self.assertEqual(list(data["chapter_growth_over_time"]["time_series"]), [one])


class TestFilters4914(AnalyticsFigures4914):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = get_eur_test_company()
        cls.bank = ensure_default_gl_bank_account(cls.company)
        cls.receivable = frappe.db.get_value("Company", cls.company, "default_receivable_account")

    def _dashboard_4914(self, filters, year=None, **kwargs):
        settings = frappe.get_single("Verenigingen Payments Settings")
        settings.dues_keywords = "contributie"
        settings.dues_income_account = None
        with patch.object(analytics, "get_payments_settings", return_value=settings):
            data = analytics.get_dashboard_data(year or getdate().year, filters=filters, **kwargs)
        self.assertNotIn("error", data["current_year_revenue"])
        return data

    def _figures_4914(self, filters):
        """Every figure of the page as a number, for these filters."""
        data = self._dashboard_4914(filters, cohort_interval="yearly", compare_previous=True)
        summary, revenue, segments = data["summary"], data["current_year_revenue"], data["segmentation"]
        year = getdate().year
        cohorts = {c["cohort"]: c for c in data["cohort_analysis"]}
        at_risk = re.search(r"'(\d+) members at risk", str(data["insights"]))
        return {
            "members": summary["total_members"],
            "new": summary["new_members"],
            "lost": summary["lost_members"],
            "net growth": summary["net_growth"],
            "projected revenue": summary["projected_revenue"],
            "previous members": data["previous_period"]["total_members"],
            "previous new": data["previous_period"]["new_members"],
            "revenue": revenue["actual_revenue"],
            "invoiced": revenue["breakdown"]["invoiced_amount"],
            "direct payments": revenue["breakdown"]["direct_payments"],
            "outstanding": revenue["outstanding_invoices"],
            "estimate": revenue["estimated_remaining"],
            "trend new": sum(p["new_members"] for p in data["growth_trend"]),
            "trend lost": sum(p["lost_members"] for p in data["growth_trend"]),
            "revenue by type": sum(r["revenue"] for r in data["revenue_projection"]),
            "revenue by type members": sum(r["member_count"] for r in data["revenue_projection"]),
            "breakdown": sum(r["count"] for r in data["membership_breakdown"]),
            "breakdown revenue": sum(r["revenue"] for r in data["membership_breakdown"]),
            "at risk": int(at_risk[1]) if at_risk else 0,
            "by chapter": sum(r["total_members"] for r in segments["by_chapter"]),
            "by chapter new": sum(r["new_members"] for r in segments["by_chapter"]),
            "chapter growth": sum(
                points[-1]["member_count"]
                for points in segments["chapter_growth_over_time"]["time_series"].values()
            ),
            "by age": sum(r["total_members"] for r in segments["by_age"]),
            "volunteers": sum(r["volunteers"] for r in segments["volunteer_participation_by_chapter"]),
            "others": sum(r["non_volunteers"] for r in segments["volunteer_participation_by_chapter"]),
            "cohort this year": cohorts.get(str(year), {}).get("initial", 0),
            "cohort last year": cohorts.get(str(year - 1), {}).get("initial", 0),
            "cohort last year stayed": sum(
                r["count"] for r in cohorts.get(str(year - 1), {}).get("retention", [])
            ),
        }

    def _group_4914(self, pincode, birth_date, dues):
        """One who stays (and pays), two new, one who left, one who came and left, one rejected."""
        chapter = self._chapter_4914()
        membership_type = self.create_test_membership_type(minimum_amount=15).name
        address = frappe.get_doc(
            {
                "doctype": "Address",
                "address_title": f"T4914 {frappe.generate_hash(length=6)}",
                "address_type": "Personal",
                "address_line1": "Teststraat 1",
                "city": "Teststad",
                "country": "Netherlands",
                "pincode": pincode,
            }
        ).insert()
        last_year = f"{getdate().year - 1}-03-10"

        def person(since, status="Active", member=True, **membership):
            name = self._member_4914([chapter], birth_date=birth_date)
            if member:
                self.create_test_membership(name, membership_type, **membership)
            frappe.db.set_value(
                "Member",
                name,
                {"primary_address": address.name, "member_since": since, "status": status, "dues_rate": dues},
            )
            return name

        stays = person(last_year)
        for _ in range(2):
            person(today(), skip_dues_schedule_creation=True)
        self._leave_4914(person(last_year, skip_dues_schedule_creation=True))
        self._leave_4914(person(today(), skip_dues_schedule_creation=True))
        person(today(), status="Rejected", member=False)

        self.create_test_volunteer(member_name=stays)
        schedule = frappe.db.get_value("Membership Dues Schedule", {"member": stays, "is_template": 0})
        self.assertTrue(schedule, "control: the member needs a dues schedule")
        frappe.db.set_value(
            "Membership Dues Schedule", schedule, {"billing_frequency": "Annual", "status": "Active"}
        )
        invoice = self.create_test_sales_invoice(
            stays, company=self.company, grand_total=dues / 2, is_membership_invoice=1
        )
        if invoice.docstatus == 0:
            invoice.submit()
        frappe.db.set_value(
            "Sales Invoice",
            invoice.name,
            {"member": stays, "membership_dues_schedule_display": schedule, "custom_coverage_end_date": None},
        )
        payment = frappe.get_doc(
            {
                "doctype": "Payment Entry",
                "payment_type": "Receive",
                "company": self.company,
                "posting_date": today(),
                "party_type": "Customer",
                "party": frappe.db.get_value("Member", stays, "customer"),
                "paid_from": self.receivable,
                "paid_to": self.bank,
                "paid_amount": dues / 4,
                "received_amount": dues / 4,
                "reference_no": f"T4914-{frappe.generate_hash(length=8)}",
                "reference_date": today(),
                "remarks": "Contributie zonder factuur",
                "custom_remarks": 1,
            }
        )
        payment.insert()
        payment.submit()
        frappe.db.delete("Member Payment History", {"parent": stays})
        frappe.get_doc(
            {
                "doctype": "Member Payment History",
                "parent": stays,
                "parenttype": "Member",
                "parentfield": "payment_history",
                "payment_date": add_days(getdate(), -120),
            }
        ).db_insert()
        return {"chapter": chapter, "membership_type": membership_type, "stays": stays}

    def _expected_4914(self, dues):
        year_start, year_end = getdate(f"{getdate().year}-01-01"), getdate(f"{getdate().year}-12-31")
        days = (year_end - year_start).days
        return {
            "members": 3,
            "new": 3,
            "lost": 2,
            "net growth": 1,
            "projected revenue": dues,
            "previous members": 1,
            "previous new": 2,
            "revenue": dues * 0.75,
            "invoiced": dues / 2,
            "direct payments": dues / 4,
            "outstanding": dues / 2,
            "estimate": dues * days / (days + 1) - dues / 4,
            "trend new": 3,
            "trend lost": 2,
            "revenue by type": dues / 2,
            "revenue by type members": 1,
            "breakdown": 3,
            "breakdown revenue": dues * 3,
            "at risk": 1,
            "by chapter": 3,
            "by chapter new": 3,
            "chapter growth": 3,
            "by age": 3,
            "volunteers": 1,
            "others": 2,
            "cohort this year": 3,
            "cohort last year": 2,
            # At the end of last year both were there; the one who left is gone at the end of this year.
            "cohort last year stayed": 3,
        }

    def test_every_filter_works_on_every_figure(self):
        age_filters = [{"age_group": "35-44"}, {"age_group": "65+"}]
        region_filters = [{"region": "Groningen"}, {"region": "Noord-Holland"}]
        before = {str(f): self._figures_4914(f) for f in ({}, *age_filters, *region_filters)}
        groups = [
            self._group_4914("9711 AA", add_years(getdate(), -40), 400),
            self._group_4914("1011 AA", add_years(getdate(), -70), 80),
        ]
        for number, dues in enumerate((400, 80)):
            expected = self._expected_4914(dues)
            for filters in (
                {"chapter": groups[number]["chapter"]},
                {"membership_type": groups[number]["membership_type"]},
                age_filters[number],
                region_filters[number],
            ):
                after = self._figures_4914(filters)
                start = before.get(str(filters), {})
                for figure, value in expected.items():
                    with self.subTest(filter=next(iter(filters)), dues=dues, figure=figure):
                        self.assertAlmostEqual(flt(after[figure] - start.get(figure, 0)), value, places=2)
        # Control: without a filter both groups count.
        after = self._figures_4914({})
        for figure in expected:
            with self.subTest(filter=None, figure=figure):
                both = self._expected_4914(400)[figure] + self._expected_4914(80)[figure]
                self.assertAlmostEqual(flt(after[figure] - before["{}"][figure]), both, places=2)
        # Two filters together: a member must match both.
        both = self._figures_4914({"chapter": groups[0]["chapter"], "age_group": "65+"})
        self.assertEqual({k: v for k, v in both.items() if v}, {})
        self.assertEqual(
            self._figures_4914({"chapter": groups[0]["chapter"], "region": "Groningen"}),
            self._figures_4914({"chapter": groups[0]["chapter"]}),
        )

    def test_growth_rate_and_retention_follow_the_filter(self):
        chapter = self._chapter_4914()
        last_year = f"{getdate().year - 1}-03-10"
        for _ in range(3):  # outside the chapter
            self._leave_4914(self._member_4914(member_since=last_year))
            self._member_4914(member_since=last_year)
        for _ in range(4):
            self._member_4914([chapter], member_since=last_year)
        self._member_4914([chapter])
        self._leave_4914(self._member_4914([chapter], member_since=last_year))
        for _ in range(2):
            self._member_4914([chapter])
        filters = {"chapter": chapter}
        self.assertEqual(analytics.get_summary_metrics(getdate().year, "year", filters)["growth_rate"], 50)
        self.assertEqual(analytics.calculate_retention_rate(getdate().year, filters), 75)

    def test_the_insight_about_retention_follows_the_filter(self):
        chapter = self._chapter_4914()
        year = getdate().year
        for left in (f"{year - 1}-06-01", f"{year}-01-01"):  # outside the chapter
            self._member_4914(member_since=f"{year - 3}-03-10")
            self._leave_4914(self._member_4914(member_since=f"{year - 3}-03-10"), on=left)
        for _ in range(4):
            self._member_4914([chapter], member_since=f"{year - 3}-03-10")
        self._leave_4914(
            self._member_4914([chapter], member_since=f"{year - 3}-03-10"), on=f"{year - 1}-06-01"
        )
        insights = str(analytics.get_top_insights(year, {"chapter": chapter}))
        self.assertIn("retention improved by 25.0%", insights)

    def test_one_chosen_chapter_is_not_compared_with_others(self):
        chapter, other = self._chapter_4914(), self._chapter_4914("Other")
        self._member_4914([chapter, other])
        for _ in range(3):
            self._member_4914([chapter])
        self.assertNotIn("growing", str(analytics.get_top_insights(getdate().year, {"chapter": chapter})))

    def test_who_leaves_on_the_first_day_was_there_at_the_end_of_the_period_before(self):
        chapter = self._chapter_4914()
        year = getdate().year
        gone = self._member_4914([chapter], member_since=f"{year - 2}-11-05")
        self._leave_4914(gone, on=f"{year - 1}-01-01")
        for interval, counts in (("yearly", [1, 0]), ("quarterly", [1, 0]), ("monthly", [1, 1, 0])):
            with self.subTest(interval=interval):
                [cohort] = analytics.get_cohort_analysis(cohort_interval=interval, filters={"chapter": chapter})
                self.assertEqual([r["count"] for r in cohort["retention"]][: len(counts)], counts)

    def test_a_member_without_an_active_membership_has_no_type(self):
        membership_type = self.create_test_membership_type().name
        member = self._member_4914()
        self.create_test_membership(member, membership_type, skip_dues_schedule_creation=True)
        filters = {"membership_type": membership_type}
        self.assertEqual(analytics.get_summary_metrics(getdate().year, filters=filters)["total_members"], 1)
        frappe.db.set_value("Membership", {"member": member}, "status", "Cancelled")
        self.assertEqual(analytics.get_summary_metrics(getdate().year, filters=filters)["total_members"], 0)

    def test_every_cohort_interval_follows_the_filter(self):
        chapter = self._chapter_4914()
        self._member_4914([chapter])
        for interval in ("monthly", "quarterly", "yearly"):
            with self.subTest(interval=interval):
                [cohort] = analytics.get_cohort_analysis(cohort_interval=interval, filters={"chapter": chapter})
                self.assertEqual(cohort["initial"], 1)
                self.assertEqual([r["count"] for r in cohort["retention"]], [1])

    def test_a_chapter_and_a_type_keep_the_members_who_left(self):
        """Leaving disables the chapter row and cancels the membership; moving to another chapter does not count."""
        old, last = self._chapter_4914("Old"), self._chapter_4914("Last")
        types = [self.create_test_membership_type(name).name for name in ("Old type", "Last type")]
        gone = self._member_4914([last])
        self._chapter_row_4914(old, gone, enabled=0)
        for membership_type, start in zip(types, (add_days(getdate(), -400), add_days(getdate(), -30)), strict=True):
            self.create_test_membership(
                gone, membership_type, start_date=start, skip_dues_schedule_creation=True, sync_member_since=False
            )
            frappe.db.set_value("Membership", {"member": gone, "status": "Active"}, "status", "Cancelled")
        self._leave_4914(gone)
        year = getdate().year
        for name, value, lost in (
            ("chapter", old, 0),
            ("chapter", last, 1),
            ("membership_type", types[0], 0),
            ("membership_type", types[1], 1),
        ):
            with self.subTest(filter=name, lost=lost):
                self.assertEqual(analytics.get_summary_metrics(year, filters={name: value})["lost_members"], lost)

        # Back again, in another chapter and with another type: the old ones no longer count.
        new_chapter, new_type = self._chapter_4914("New"), self.create_test_membership_type("New type").name
        self._chapter_row_4914(new_chapter, gone)
        self.create_test_membership(gone, new_type, skip_dues_schedule_creation=True)
        frappe.db.set_value("Member", gone, {"status": "Active", "member_end_date": None, "member_since": today()})
        for name, value, total in (
            ("chapter", last, 0),
            ("chapter", new_chapter, 1),
            ("membership_type", types[1], 0),
            ("membership_type", new_type, 1),
        ):
            with self.subTest(rejoined=name, total=total):
                summary = analytics.get_summary_metrics(year, filters={name: value})
                self.assertEqual((summary["total_members"], summary["lost_members"]), (total, 0))

    def test_goals_do_not_follow_the_filters(self):
        goals = [{"name": "one goal"}]
        with patch.object(analytics, "get_goals_progress", return_value=goals) as progress:
            data = self._dashboard_4914({"chapter": self._chapter_4914()})
        progress.assert_called_once_with(getdate().year)
        self.assertEqual(data["goals"], goals)

    def test_the_file_names_the_filters_and_has_the_figures_of_the_page(self):
        chapter = self._chapter_4914()
        self._member_4914([chapter])
        saved = dict(frappe.local.response)
        self.addCleanup(lambda: (frappe.local.response.clear(), frappe.local.response.update(saved)))
        for filters, text in (
            ({"chapter": chapter, "age_group": "35-44", "payment_method": "PayPal"}, f"Chapter: {chapter}, Age Group: 35-44"),
            ({}, None),
        ):
            with self.subTest(filters=filters):
                analytics.export_dashboard_data(period="quarter", filters=frappe.as_json(filters))
                book = load_workbook(BytesIO(frappe.response["filecontent"]))
                summary = {row[0]: row[1] for row in book["Summary"].iter_rows(values_only=True)}
                self.assertEqual(summary.get("Filters"), text)
                page = self._dashboard_4914(filters, period="quarter")
                self.assertEqual(summary["New Members"], page["summary"]["new_members"])
                trend = list(book["Growth Trend"].iter_rows(min_row=2, values_only=True))
                self.assertEqual(
                    trend,
                    [
                        (p["period"], p["new_members"], p["lost_members"], p["net_growth"])
                        for p in page["growth_trend"]
                    ],
                )
                self.assertEqual(sum(row[1] for row in trend), summary["New Members"])
