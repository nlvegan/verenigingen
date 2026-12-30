"""#4901: the Excel export of Membership Analytics held only the letters of the sheet names.

The files are opened again and compared with `get_dashboard_data`, which is what the page shows.
"""

import csv
from io import BytesIO, StringIO
from unittest.mock import patch
from zipfile import ZipFile

import frappe
from frappe.utils import add_months, flt, getdate, today
from frappe.utils.response import build_response
from openpyxl import load_workbook

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.page.membership_analytics import membership_analytics as analytics

SHEETS = ["Summary", "Growth Trend", "Segmentation", "Cohort Analysis"]
FORMULA_LIKE = ("=1+1", "+1+1", "-1+1", "@SUM(1)", "{=1+1}", "\t=1+1", "http://example.com")


class TestMembershipAnalyticsExport4901(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        saved = dict(frappe.local.response)
        self.addCleanup(lambda: (frappe.local.response.clear(), frappe.local.response.update(saved)))

    def _response_4901(self, export, *args, **kwargs):
        """What the browser receives: the real HTTP response that Frappe builds."""
        frappe.local.response.clear()
        export(*args, **kwargs)
        return build_response("json")

    def _workbook_4901(self, export, *args, **kwargs):
        return load_workbook(BytesIO(self._response_4901(export, *args, **kwargs).data))

    def _csv_rows_4901(self, export, *args, **kwargs):
        text = self._response_4901(export, *args, **kwargs).get_data(as_text=True)
        return list(csv.reader(StringIO(text)))

    def _rows_4901(self, sheet):
        """Rows without the empty cells at the end."""
        rows = []
        for row in sheet.iter_rows(values_only=True):
            row = list(row)
            while row and row[-1] is None:
                row.pop()
            rows.append(row)
        return rows

    def _table_4901(self, rows, title):
        """The rows below the headings of one table on the Segmentation sheet."""
        start = rows.index([title]) + 2
        end = next((i for i in range(start, len(rows)) if not rows[i]), len(rows))
        return rows[start:end]

    def _assert_rows_4901(self, found, expected):
        self.assertEqual(len(found), len(expected))
        for found_row, expected_row in zip(found, expected, strict=True):
            self.assertEqual(found_row[0], expected_row[0])
            self.assertEqual(len(found_row), len(expected_row))
            for value, figure in zip(found_row[1:], expected_row[1:], strict=True):
                self.assertNotIsInstance(value, str, found_row)
                self.assertAlmostEqual(value, float(figure), places=6, msg=str(found_row))

    def _members_4901(self):
        """A chapter with two volunteers and one other member; a member who left, and one outside it."""
        chapter = self.create_test_chapter(chapter_name=f"-T4901 {frappe.generate_hash(length=6)}")
        members = [
            self.create_test_member(
                first_name="Export", last_name=f"T{frappe.generate_hash(length=6)}", birth_date=birth_date
            )
            for birth_date in ("1990-01-01", "1950-01-01", "1960-01-01", "1970-01-01", "1980-01-01")
        ]
        joined = add_months(getdate(), -14)
        for member in members:
            frappe.db.set_value("Member", member.name, "member_since", joined)
        frappe.db.set_value("Member", members[3].name, {"status": "Quit", "member_end_date": today()})
        for member in members[:3]:
            chapter.append("members", {"member": member.name, "enabled": 1, "status": "Active"})
        chapter.save()
        for member in members[:2]:
            self.create_test_volunteer(member_name=member.name)
        return chapter

    def test_every_figure_in_the_workbook_is_the_figure_of_the_page(self):
        chapter = self._members_4901()
        this_year = getdate().year
        filters = {"chapter": chapter.name}
        for year, period, interval, period_name in (
            (this_year, "year", "monthly", "Month"),
            (this_year - 1, "year", "quarterly", "Quarter"),
            (this_year - 1, "quarter", "yearly", "Year"),
        ):
            with self.subTest(year=year, period=period, interval=interval):
                page = analytics.get_dashboard_data(year, period, cohort_interval=interval, filters=filters)
                book = self._workbook_4901(
                    analytics.export_dashboard_data,
                    year=str(year),
                    period=period,
                    format="excel",
                    cohort_interval=interval,
                    filters=frappe.as_json(filters),
                )
                self.assertEqual(book.sheetnames, SHEETS)
                sheets = {name: self._rows_4901(book[name]) for name in SHEETS}

                summary, revenue = page["summary"], page["current_year_revenue"]
                self.assertNotIn("error", revenue)
                self.assertEqual(
                    sheets["Summary"][:3],
                    [
                        ["Metric", "Value"],
                        ["Period", summary["period"]],
                        ["Filters", f"Chapter: {chapter.name}"],
                    ],
                )
                self._assert_rows_4901(
                    sheets["Summary"][3:],
                    [
                        ["Total Members", summary["total_members"]],
                        ["New Members", summary["new_members"]],
                        ["Lost Members", summary["lost_members"]],
                        ["Of Whom Deceased", summary["deceased_members"]],
                        ["Left Without a Date", summary["left_without_date"]],
                        ["Without a Start Date", summary["without_start_date"]],
                        ["Net Growth", summary["net_growth"]],
                        ["Growth Rate", summary["growth_rate"] / 100],
                        ["Current Year Revenue", flt(revenue["actual_revenue"], 2)],
                        ["Estimated for Uncovered Periods", flt(revenue["estimated_remaining"], 2)],
                        ["Projected Revenue (Next Year)", flt(summary["projected_revenue"], 2)],
                    ],
                )

                self.assertEqual(
                    sheets["Growth Trend"][0],
                    ["Period", "New Members", "Lost Members", "Of Whom Deceased", "Net Growth"],
                )
                self.assertEqual(len(sheets["Growth Trend"]), 1 + len(page["growth_trend"]))
                self.assertGreaterEqual(len(page["growth_trend"]), 12)
                self._assert_rows_4901(
                    sheets["Growth Trend"][1:],
                    [
                        [m["period"], m["new_members"], m["lost_members"], m["deceased_members"], m["net_growth"]]
                        for m in page["growth_trend"]
                    ],
                )

                segmentation = page["segmentation"]
                by_chapter = self._table_4901(sheets["Segmentation"], "By Chapter")
                self.assertIn(chapter.name, [row[0] for row in by_chapter])
                self._assert_rows_4901(
                    by_chapter,
                    [
                        [c["name"], c["total_members"], c["new_members"], flt(c["avg_fee"], 2)]
                        for c in segmentation["by_chapter"]
                    ],
                )
                by_age = self._table_4901(sheets["Segmentation"], "By Age Group")
                self.assertEqual(sum(row[1] for row in by_age), 3, "the filter of the page applies")
                self._assert_rows_4901(
                    by_age, [[a["name"], a["total_members"], flt(a["avg_fee"], 2)] for a in segmentation["by_age"]]
                )
                volunteers = self._table_4901(
                    sheets["Segmentation"], "Volunteer Participation by Chapter"
                )
                self.assertEqual(volunteers, [[chapter.name, 2, 1, 3]])

                cohorts = page["cohort_analysis"]
                longest = max(len(c["retention"]) for c in cohorts)
                self.assertEqual(
                    sheets["Cohort Analysis"][0],
                    ["Cohort", "Initial Count"] + [f"{period_name} {i}" for i in range(longest)],
                )
                self._assert_rows_4901(
                    sheets["Cohort Analysis"][1:],
                    [
                        [c["cohort"], c["initial"]] + [r["rate"] / 100 for r in c["retention"]]
                        for c in cohorts
                    ],
                )

    def _sample_4901(self, name="Utrecht"):
        return {
            "summary": {
                "total_members": 100,
                "new_members": 3,
                "lost_members": 8,
                "net_growth": -5,
                "growth_rate": -5.5,
                "projected_revenue": 50000.5,
                "period": "2026-01-01 to 2026-12-31",
            },
            "current_year_revenue": {"actual_revenue": 1234.5, "estimated_remaining": 60.49},
            "growth_trend": [
                {
                    "period": name,
                    "new_members": 3,
                    "lost_members": 8,
                    "deceased_members": 2,
                    "net_growth": -5,
                }
            ],
            "segmentation": {
                "by_chapter": [{"name": name, "total_members": 2, "new_members": 1, "avg_fee": 12.5}],
                "by_age": [{"name": "<15", "total_members": 2, "avg_fee": 12.5}],
                "volunteer_participation_by_chapter": [
                    {"chapter": name, "volunteers": 1, "non_volunteers": 1, "total_members": 2}
                ],
            },
            "cohort_analysis": [
                {"cohort": name, "initial": 3, "retention": [{"month": 0, "rate": 66.6666, "count": 2}]}
            ],
        }

    def test_numbers_percentages_and_headings_are_readable(self):
        book = self._workbook_4901(analytics.export_to_excel, self._sample_4901())
        summary = {row[0].value: row[1] for row in book["Summary"].iter_rows()}
        self.assertEqual(summary["Growth Rate"].number_format, "0.0%")
        self.assertEqual(summary["Projected Revenue (Next Year)"].number_format, "#,##0.00")
        self.assertEqual(summary["Total Members"].number_format, "General")
        self.assertEqual(book["Cohort Analysis"]["C2"].number_format, "0.0%")
        self.assertTrue(book["Summary"]["A1"].font.bold)
        self.assertFalse(book["Summary"]["A2"].font.bold)
        self.assertGreater(book["Summary"].column_dimensions["A"].width, len("Projected Revenue (Next Year)"))

    def test_the_file_has_every_chapter_not_only_the_ten_of_the_page(self):
        data = self._sample_4901()
        data["segmentation"]["by_chapter"] = [
            {"name": f"Chapter {i}", "total_members": 20 - i, "new_members": 0, "avg_fee": 10} for i in range(12)
        ]
        rows = self._rows_4901(self._workbook_4901(analytics.export_to_excel, data)["Segmentation"])
        self.assertEqual(
            [row[0] for row in self._table_4901(rows, "By Chapter")], [f"Chapter {i}" for i in range(12)]
        )

    def test_revenue_that_failed_is_not_shown_as_zero(self):
        data = self._sample_4901()
        data["current_year_revenue"] = analytics._get_error_response("no settings")
        rows = self._rows_4901(self._workbook_4901(analytics.export_to_excel, data)["Summary"])
        self.assertIn(["Current Year Revenue", "Error"], rows)
        self.assertIn(["Estimated for Uncovered Periods", "Error"], rows)

    def test_a_text_never_becomes_a_formula_or_a_link(self):
        for text in FORMULA_LIKE:
            with self.subTest(text=text):
                response = self._response_4901(analytics.export_to_excel, self._sample_4901(text))
                with ZipFile(BytesIO(response.data)) as archive:
                    for part in archive.namelist():
                        if part.startswith("xl/worksheets/"):
                            xml = archive.read(part).decode()
                            self.assertNotIn("<f>", xml, part)
                            self.assertNotIn("<f ", xml, part)
                            self.assertNotIn("<hyperlink", xml, part)
                book = load_workbook(BytesIO(response.data))
                self.assertEqual(book["Growth Trend"]["A2"].value, text)
                self.assertEqual(book["Cohort Analysis"]["A2"].value, text)
                self.assertEqual(self._table_4901(self._rows_4901(book["Segmentation"]), "By Chapter")[0][0], text)

    def test_the_csv_neutralises_text_but_not_negative_figures(self):
        rows = self._csv_rows_4901(analytics.export_to_csv, self._sample_4901("=1+1"))
        self.assertIn(["'=1+1", "3", "8", "2", "-5"], rows)
        self.assertIn(["Net Growth", "-5"], rows)
        self.assertIn(["Growth Rate", "-5.5%"], rows)
        self.assertIn(["Current Year Revenue", "1234.5"], rows)

    def test_the_browser_gets_a_file_with_the_right_name(self):
        name = f"membership_analytics_{today()}"
        response = self._response_4901(analytics.export_dashboard_data, format="excel")
        self.assertIn(f"{name}.xlsx", response.headers["Content-Disposition"])
        self.assertTrue(response.headers["Content-Disposition"].startswith("attachment"))
        self.assertTrue(response.data.startswith(b"PK"))
        response = self._response_4901(analytics.export_dashboard_data, format="csv")
        self.assertIn(f"{name}.csv", response.headers["Content-Disposition"])
        self.assertTrue(response.headers["Content-Disposition"].startswith("attachment"))
        self.assertEqual(response.mimetype, "text/csv")

    def test_without_data_the_file_has_headings(self):
        with (
            patch.object(analytics, "get_cohort_analysis", return_value=[]),
            patch.object(analytics, "get_growth_trend", return_value=[]),
        ):
            book = self._workbook_4901(analytics.export_dashboard_data, year=1900, format="excel")
        self.assertEqual(book.sheetnames, SHEETS)
        self.assertEqual(self._rows_4901(book["Cohort Analysis"]), [["Cohort", "Initial Count"]])
        self.assertEqual(
            self._rows_4901(book["Growth Trend"]),
            [["Period", "New Members", "Lost Members", "Of Whom Deceased", "Net Growth"]],
        )
        segmentation = self._rows_4901(book["Segmentation"])
        for title in ("By Chapter", "By Age Group", "Volunteer Participation by Chapter"):
            self.assertEqual(self._table_4901(segmentation, title), [])

    def test_pdf_is_refused_before_the_figures_are_collected(self):
        with patch.object(analytics, "get_dashboard_data") as collect:
            analytics.export_dashboard_data(format="pdf")
        collect.assert_not_called()
        # A page: the form post opens in a tab, where Frappe shows an exception as "Uncaught Exception".
        self.assertEqual(frappe.response["type"], "page")
        self.assertEqual(frappe.response["http_status_code"], 417)
        self.assertIn("PDF", frappe.local.message_title)
        self.assertIn("Excel or CSV", frappe.local.message)
        self.assertNotIn("filecontent", frappe.response)
