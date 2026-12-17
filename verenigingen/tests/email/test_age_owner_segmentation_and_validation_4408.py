"""#4408 -- email segmentation age_range and the optimizer's birth-date guard use the age owner on the SITE clock.

Both computed age in SQL on MariaDB's CURDATE() (segmentation also with days/365.25, #657), so a
member whose birthday is today by the site clock was bucketed one year low.

Fault injection (declared): the site clock is moved relative to the DB clock by patching
``frappe.utils.data.now_datetime`` (the DB's own CURDATE() cannot be moved). Members are real rows
from create_test_member; expected ages are derived from the owner, ``calculate_member_age``, read
under the same patched clock, never hardcoded.
"""

from datetime import datetime, time
from unittest.mock import patch

import frappe
from frappe.utils import add_days, add_years, getdate

from verenigingen.email.advanced_segmentation import AdvancedSegmentationManager
from verenigingen.services.member.utils.member_age_service import calculate_member_age
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.member_performance_optimizer import member_optimizer


def _db_curdate_4408():
    return getdate(frappe.db.sql("SELECT CURDATE()")[0][0])


class TestAgeOwnerSegmentationAndValidation4408(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.db_date = _db_curdate_4408()
        self.manager = AdvancedSegmentationManager()

    def _clock_4408(self, offset_days):
        self.site_date = add_days(self.db_date, offset_days)
        return patch(
            "frappe.utils.data.now_datetime", return_value=datetime.combine(self.site_date, time(12))
        )

    def _aged_member_4408(self, tag, years, delta_days=0):
        """Active opted-in member who is `years` old on self.site_date (+delta_days on the birth date)."""
        member = self.create_test_member(
            first_name="Age4408",
            last_name=f"{tag}{frappe.generate_hash(length=6)}",
            email=f"{tag}.{frappe.generate_hash(length=6)}4408@example.com",
            birth_date=str(add_days(add_years(self.site_date, -years), delta_days)),
            status="Active",
            accepts_optional_communications=1,
        )
        return member

    def _segment_4408(self, segment_id):
        result = self.manager.get_segment_recipients(segment_id)
        self.assertTrue(result.get("success"), result.get("error"))
        return {r["email"]: r for r in result["recipients"]}

    # --- segmentation: site clock one day AHEAD of the DB clock ---

    def test_senior_segment_includes_a_55th_birthday_today_by_the_site_clock(self):
        with self._clock_4408(1):
            member = self._aged_member_4408("s55", 55)  # 55 on the site date, 54 by the DB's CURDATE()
            self.assertEqual(calculate_member_age(member.birth_date), 55)
            recipients = self._segment_4408("senior_members")
        self.assertIn(member.email, recipients)

    def test_control_senior_segment_excludes_the_day_before_the_55th_birthday(self):
        with self._clock_4408(1):
            member = self._aged_member_4408("s54", 55, delta_days=1)
            self.assertEqual(calculate_member_age(member.birth_date), 54)
            recipients = self._segment_4408("senior_members")
        self.assertNotIn(member.email, recipients)

    def test_young_segment_excludes_a_35th_birthday_today_by_the_site_clock(self):
        with self._clock_4408(1):
            turned_35 = self._aged_member_4408("y35", 35)
            still_34 = self._aged_member_4408("y34", 35, delta_days=1)
            recipients = self._segment_4408("young_members")
        self.assertNotIn(turned_35.email, recipients)
        self.assertIn(still_34.email, recipients)

    def test_recipient_age_column_is_the_owners_age_on_the_site_clock(self):
        with self._clock_4408(1):
            birthday = self._aged_member_4408("c60", 60)  # DB formula: floor(days/365.25) dips to 59
            other = self._aged_member_4408("c61", 61, delta_days=-100)
            recipients = self._segment_4408("senior_members")
            for member in (birthday, other):
                self.assertEqual(
                    recipients[member.email]["age"], calculate_member_age(member.birth_date), member.email
                )
        self.assertEqual(recipients[birthday.email]["age"], 60)

    # --- optimizer guard: "Birth date cannot be in the future" ---

    def _validate_birth_4408(self, birth_date):
        return member_optimizer._validate_member_data_bulk({"birth_date": str(birth_date)})

    def test_guard_refuses_a_birth_date_after_the_site_date_even_if_not_after_the_db_date(self):
        with self._clock_4408(-1):  # site is a day BEHIND the DB: the DB date is "tomorrow" to the site
            result = self._validate_birth_4408(self.db_date)
        self.assertFalse(result["valid"])
        self.assertEqual(result["error"], "Birth date cannot be in the future")

    def test_guard_refuses_a_birth_date_a_month_ahead(self):
        with self._clock_4408(0):
            result = self._validate_birth_4408(add_days(self.site_date, 30))
        self.assertFalse(result["valid"])

    def test_control_guard_accepts_the_site_date_itself_when_the_site_is_ahead_of_the_db(self):
        with self._clock_4408(1):
            result = self._validate_birth_4408(self.site_date)  # born today by the site clock; DB date is yesterday
        self.assertTrue(result["valid"], result)

    def test_control_guard_accepts_an_ordinary_past_birth_date(self):
        with self._clock_4408(0):
            self.assertTrue(self._validate_birth_4408(add_years(self.site_date, -30))["valid"])

    def test_guard_refuses_a_future_datetime_string(self):
        with self._clock_4408(0):
            result = self._validate_birth_4408("2999-01-01 00:00:00")
        self.assertFalse(result["valid"])
        self.assertEqual(result["error"], "Birth date cannot be in the future")

    def test_guard_refuses_an_unparseable_birth_date_instead_of_passing_it(self):
        with self._clock_4408(0):
            result = self._validate_birth_4408("not-a-date")
        self.assertFalse(result["valid"])
        self.assertEqual(result["error"], "Birth date is not a valid date")

    def test_control_guard_accepts_a_past_datetime_string(self):
        with self._clock_4408(0):
            past = f"{add_years(self.site_date, -30)} 00:00:00"
            self.assertTrue(self._validate_birth_4408(past)["valid"])

    def test_control_guard_accepts_a_missing_birth_date(self):
        for empty in (None, ""):
            with self.subTest(empty=empty):
                self.assertTrue(member_optimizer._validate_member_data_bulk({"birth_date": empty})["valid"])

    # --- get_segment_suggestions: the young_members COUNT must agree with the recipient list ---

    def test_suggestion_young_count_agrees_with_the_recipient_list_at_the_35th_birthday(self):
        """Real flow: get_segment_suggestions for a chapter holding exactly two members.

        Site clock one day ahead of the DB clock: one member turns 35 today (not young by the owner),
        one is still 34. The suggestion must say 1 young member, as the recipient list does.
        """
        chapter = self.create_test_chapter(chapter_name=f"Sug Chapter 4408 {frappe.generate_hash(length=6)}")
        with self._clock_4408(1):
            turned_35 = self._aged_member_4408("g35", 35)
            still_34 = self._aged_member_4408("g34", 35, delta_days=1)
            for member in (turned_35, still_34):
                chapter.append("members", {"member": member.name, "enabled": 1})
            chapter.save()
            listed = self.manager.get_segment_recipients("young_members", chapter_name=chapter.name)
            suggestions = self.manager.get_segment_suggestions(chapter.name)
        self.assertEqual({r["email"] for r in listed["recipients"]}, {still_34.email})
        young = [x for x in suggestions["suggestions"] if x["segment_id"] == "young_members"]
        self.assertEqual(len(young), 1, suggestions)
        self.assertTrue(young[0]["reason"].startswith("1 young members"), young[0]["reason"])
