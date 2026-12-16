"""#3832 -- membership analytics age bands come from the age owner, on the SITE clock.

The analytics snapshot and the analytics page's age filter bucketed in SQL on the
database's CURDATE(), so a member whose birthday is today by the site clock (but
tomorrow by the DB clock) landed one band low. Same class as #672.

Fault injection (declared): the site clock is moved one day ahead of the DB clock by
patching ``frappe.utils.data.now_datetime`` (the DB's own CURDATE() cannot be moved).
Members are real rows from create_test_member. The expected band is derived from the
owner, ``member_age_service.calculate_member_age``, read under the same patched clock,
never hardcoded. Counts are read as before/after deltas so ambient members cannot
move the result.
"""

import json
from datetime import datetime, time
from unittest.mock import patch

import frappe
from frappe.utils import add_days, add_years, getdate

from verenigingen.services.member.utils.member_age_service import calculate_member_age
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.doctype.membership_analytics_snapshot.membership_analytics_snapshot import (
    calculate_segmentation_data,
)
from verenigingen.verenigingen.page.membership_analytics.membership_analytics import (
    build_filter_conditions,
)


def _db_curdate_3832():
    return getdate(frappe.db.sql("SELECT CURDATE()")[0][0])


class TestMembershipAnalyticsAgeOwner3832(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        # One day ahead of the DB clock: the late-UTC window, made permanent.
        self.site_date = add_days(_db_curdate_3832(), 1)

    def _site_clock_3832(self):
        return patch(
            "frappe.utils.data.now_datetime", return_value=datetime.combine(self.site_date, time(12))
        )

    def _member_aged(self, years, delta_days=0):
        """A real Active member who is `years` old on the SITE date (+delta_days on the birth date)."""
        return self.create_test_member(
            first_name="AgeOwner",
            last_name=f"A{frappe.generate_hash(length=6)}",
            birth_date=str(add_days(add_years(self.site_date, -years), delta_days)),
            status="Active",
        )

    def _snapshot_counts(self):
        snapshot = frappe._dict()
        with self._site_clock_3832():
            calculate_segmentation_data(snapshot, {"start_date": self.site_date, "end_date": self.site_date})
        return {row["age_group"]: row["member_count"] for row in json.loads(snapshot.by_age_group)}

    def _filter_names(self, age_group):
        with self._site_clock_3832():
            conditions, params = build_filter_conditions({"age_group": age_group})
        rows = frappe.db.sql(
            f"SELECT m.name FROM `tabMember` m WHERE m.birth_date IS NOT NULL {conditions}", tuple(params)
        )
        return {r[0] for r in rows}

    def test_snapshot_buckets_a_birthday_today_by_the_site_clock_3832(self):
        before = self._snapshot_counts()
        member = self._member_aged(25)  # 25 on the site date, still 24 by the DB's CURDATE()
        with self._site_clock_3832():
            self.assertEqual(calculate_member_age(member.birth_date), 25, "owner: birthday is today")
        after = self._snapshot_counts()
        self.assertEqual(after.get("25-34", 0) - before.get("25-34", 0), 1)
        self.assertEqual(after.get("Under 25", 0) - before.get("Under 25", 0), 0)

    def test_control_snapshot_day_before_the_birthday_is_still_under_25(self):
        before = self._snapshot_counts()
        member = self._member_aged(25, delta_days=1)  # turns 25 tomorrow by the site clock
        with self._site_clock_3832():
            self.assertEqual(calculate_member_age(member.birth_date), 24)
        after = self._snapshot_counts()
        self.assertEqual(after.get("Under 25", 0) - before.get("Under 25", 0), 1)
        self.assertEqual(after.get("25-34", 0) - before.get("25-34", 0), 0)

    def test_page_age_filter_follows_the_site_clock_3832(self):
        member = self._member_aged(20)  # 20 on the site date, 19 by the DB clock
        with self._site_clock_3832():
            self.assertEqual(calculate_member_age(member.birth_date), 20)
        self.assertIn(member.name, self._filter_names("20-25"))
        self.assertNotIn(member.name, self._filter_names("Under 20"))

    def test_control_page_age_filter_day_before_the_birthday(self):
        member = self._member_aged(20, delta_days=1)  # still 19 on the site date
        with self._site_clock_3832():
            self.assertEqual(calculate_member_age(member.birth_date), 19)
        self.assertIn(member.name, self._filter_names("Under 20"))
        self.assertNotIn(member.name, self._filter_names("20-25"))
