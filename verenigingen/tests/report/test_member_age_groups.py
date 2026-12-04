"""Real-integration tests for the *Member Age Groups* query report
(``verenigingen/verenigingen/report/member_age_groups/``).

This is a Query Report whose ``.py`` exposes ``execute(filters)`` building a
two-column (age group / count) bucket distribution over active Members. The
report was at 0% coverage. These tests seed real Members with known ``age``
values (and a NULL-age member) and assert the bucket boundaries, the Unknown
bucket and the active-status filtering, calling ``execute`` directly.
"""

from datetime import datetime, time
from unittest.mock import patch

import frappe
from frappe.utils import add_days, add_years, getdate, today

from verenigingen.tests.utils.base import VereningingenTestCase


# `modified` of member_age_groups.json on origin/develop, before #672 changed the file.
OLD_REPORT_JSON_MODIFIED = "2025-08-13 21:40:14.868738"


class _ViaQueryReportRun:
    """`report.execute({})` stand-in that goes through the path users hit.

    A Query Report's `.py` is never called by frappe.desk.query_report.run (it runs the
    JSON `query`), so calling `execute` directly proved nothing about what users see (#672).
    """

    @staticmethod
    def execute(filters=None):
        from frappe.desk.query_report import run

        result = run("Member Age Groups", filters or {})
        columns = [{"fieldname": c} if isinstance(c, str) else c for c in result["columns"]]
        return columns, result["result"]


report = _ViaQueryReportRun


class TestMemberAgeGroupsReport(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        # Sync the Report record exactly as `bench migrate` does (no force): a JSON whose
        # `modified` was not bumped is skipped here, so a stale site cannot be masked.
        self._migrate_sync_report()

    def _report_json_path(self):
        return frappe.get_app_path(
            "verenigingen", "verenigingen", "report", "member_age_groups", "member_age_groups.json"
        )

    def _migrate_sync_report(self):
        from frappe.modules.import_file import import_file_by_path

        return import_file_by_path(self._report_json_path(), force=False)

    def test_migrate_switches_a_stale_query_report_row_to_a_script_report(self):
        # The state of every site that ran the old release: Query Report with the old JSON's
        # `modified` (what origin/develop's member_age_groups.json carries) (#672). Without a bumped `modified` in the
        # JSON, migrate's non-forced import skips the file and the row never switches.
        frappe.db.set_value(
            "Report",
            "Member Age Groups",
            {
                "report_type": "Query Report",
                "query": "SELECT 1 AS age_group, 1 AS count",  # stands in for the old query text
                "modified": OLD_REPORT_JSON_MODIFIED,
            },
            update_modified=False,
        )

        self.assertTrue(self._migrate_sync_report(), "migrate's import skipped the changed Report JSON")

        report_type, query = frappe.db.get_value("Report", "Member Age Groups", ["report_type", "query"])
        self.assertEqual(report_type, "Script Report")
        self.assertFalse(query)

    def _member_with_age(self, age, status="Active"):
        member = self.create_test_member(
            first_name="Age",
            last_name=f"M{frappe.generate_hash(length=4)}",
            email=f"age.{frappe.generate_hash(length=6)}@test.invalid",
            status=status,
        )
        # The report buckets from birth_date (#672). Born `age` whole years and 30 days
        # ago, so the age is stable whichever side of a birthday today falls on.
        # Probe shortcut: set_value stands in for the member's real birth date and the
        # stored Member.age is set to the same value (the stale case is its own test).
        birth_date = add_days(add_years(getdate(today()), -age), -30)
        frappe.db.set_value(
            "Member", member.name, {"birth_date": birth_date, "age": age}, update_modified=False
        )
        frappe.db.set_value("Member", member.name, "status", status, update_modified=False)
        return member

    def _counts_by_group(self, data):
        return {row["age_group"]: row["count"] for row in data}

    def test_columns_structure(self):
        with self.assertNoErrorLog():
            columns, data = report.execute({})
        self.assertEqual(len(columns), 2)
        self.assertEqual(columns[0]["fieldname"], "age_group")
        self.assertEqual(columns[1]["fieldname"], "count")
        self.assertIsInstance(data, list)

    def test_execute_none_filters(self):
        with self.assertNoErrorLog():
            columns, data = report.execute(None)
        self.assertEqual(len(columns), 2)

    def test_buckets_each_age_band(self):
        # One member in each of several distinct bands.
        self._member_with_age(15)  # Under 18
        self._member_with_age(20)  # 18-22
        self._member_with_age(30)  # 28-32
        self._member_with_age(70)  # 68+

        with self.assertNoErrorLog():
            _columns, data = report.execute({})
        counts = self._counts_by_group(data)
        for band in ("Under 18", "18-22", "28-32", "68+"):
            self.assertIn(band, counts, f"expected an {band} bucket")
            self.assertGreaterEqual(counts[band], 1)

    def test_the_report_is_a_script_report_so_the_py_is_what_runs(self):
        self.assertEqual(frappe.db.get_value("Report", "Member Age Groups", "report_type"), "Script Report")
        self.assertFalse(frappe.db.get_value("Report", "Member Age Groups", "query"))

    def test_pending_members_are_counted_like_the_query_report_did(self):
        before = self._counts_by_group(report.execute({})[1])
        self._member_with_age(30, status="Pending")
        after = self._counts_by_group(report.execute({})[1])
        self.assertEqual(after.get("28-32", 0), before.get("28-32", 0) + 1)

    def test_the_dashboard_chart_reads_the_columns_this_report_returns(self):
        """The chart has use_report_chart=1: the client plots query_report.run's rows, with the
        x/y fields named in the Report's `json` chart config (there is no server chart path)."""
        import json

        self.assertEqual(
            frappe.db.get_value("Dashboard Chart", "Member Age Distribution (5-Year Groups)", "report_name"),
            "Member Age Groups",
        )
        chart_config = json.loads(frappe.db.get_value("Report", "Member Age Groups", "json"))["chart"]["data"]
        self._member_with_age(30)
        columns, data = report.execute({})
        fieldnames = {c["fieldname"] for c in columns}
        self.assertLessEqual({chart_config["x"], chart_config["y"]}, fieldnames)
        self.assertIn("28-32", {row[chart_config["x"]] for row in data})

    def test_a_member_with_no_birth_date_is_unknown(self):
        # Member.age is a non-nullable Int, so the old column-based report put a
        # member with no birth date in 'Under 18' (age 0). From birth_date it is Unknown.
        member = self._member_with_age(40)
        frappe.db.set_value("Member", member.name, {"birth_date": None, "age": 0}, update_modified=False)
        before = self._counts_by_group(report.execute({})[1])
        frappe.db.set_value("Member", member.name, {"birth_date": None, "age": 40}, update_modified=False)
        after = self._counts_by_group(report.execute({})[1])
        self.assertGreaterEqual(after.get("Unknown", 0), 1)
        self.assertEqual(after.get("38-42", 0), before.get("38-42", 0), "stored age 40 must not bucket it")

    def test_buckets_from_birth_date_not_the_stale_stored_age(self):
        """Born 30 years ago but Member.age still says 15 (refreshed only on save; #658)."""
        before = self._counts_by_group(report.execute({})[1])
        member = self._member_with_age(30)
        frappe.db.set_value("Member", member.name, "age", 15, update_modified=False)
        after = self._counts_by_group(report.execute({})[1])
        self.assertEqual(after.get("28-32", 0), before.get("28-32", 0) + 1)
        self.assertEqual(after.get("Under 18", 0), before.get("Under 18", 0))

    def test_buckets_follow_the_site_clock_at_a_boundary(self):
        """Born exactly 18 years before the site date, which is tomorrow by the DB clock."""
        site_date = add_days(getdate(today()), 1)
        member = self._member_with_age(30)
        frappe.db.set_value(
            "Member", member.name, "birth_date", add_years(site_date, -18), update_modified=False
        )
        with patch(
            "frappe.utils.data.now_datetime", return_value=datetime.combine(site_date, time(12))
        ):
            on_site_clock = self._counts_by_group(report.execute({})[1])
        on_real_clock = self._counts_by_group(report.execute({})[1])
        self.assertEqual(on_site_clock.get("18-22", 0), on_real_clock.get("18-22", 0) + 1)
        self.assertEqual(on_site_clock.get("Under 18", 0), on_real_clock.get("Under 18", 0) - 1)

    def test_inactive_member_is_excluded(self):
        # A Quit member must not be counted (report filters on active status only).
        inactive = self._member_with_age(25, status="Quit")
        with self.assertNoErrorLog():
            _columns, data = report.execute({})
        # The total of all buckets should not include the inactive member; assert
        # by re-running after flipping the same member active and observing growth.
        before_total = sum(r["count"] for r in data)
        frappe.db.set_value("Member", inactive.name, "status", "Active", update_modified=False)
        _columns, data2 = report.execute({})
        after_total = sum(r["count"] for r in data2)
        self.assertEqual(after_total, before_total + 1)

    def test_ordering_is_by_age_band(self):
        self._member_with_age(15)  # Under 18 -> sort key 1
        self._member_with_age(70)  # 68+ -> sort key 12
        with self.assertNoErrorLog():
            _columns, data = report.execute({})
        groups = [r["age_group"] for r in data]
        if "Under 18" in groups and "68+" in groups:
            self.assertLess(groups.index("Under 18"), groups.index("68+"))
