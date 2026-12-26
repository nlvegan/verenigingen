"""#4969: parts of the page Membership Analytics left members out without saying so, and counted other people
than the card "Active & suspended members".

Probe shortcut (declared): as in the tests of #4914, dates and statuses are set with ``db.set_value``.
"""

import json
import re
from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate

from verenigingen.services.member.utils.member_age_service import calculate_plausible_age
from verenigingen.tests.test_analytics_one_calculation_4956 import OneCalculation4956
from verenigingen.verenigingen.page.membership_analytics import membership_analytics as analytics


class TestEverybodyCounts4969(OneCalculation4956):
    def setUp(self):
        super().setUp()
        self.filters = {"chapter": self.chapter}

    def _person_4969(self, chapters=None, types=(), **fields):
        chapters = [self.chapter] if chapters is None else chapters
        member = self._member_4914(chapters)
        for membership_type in types:
            self.create_test_membership(
                member, membership_type, skip_dues_schedule_creation=True, sync_member_since=False
            )
            # One active membership is the rule of the form; old data can have two.
            frappe.db.set_value("Membership", {"member": member}, "status", "Expired")
        frappe.db.set_value("Membership", {"member": member}, "status", "Active")
        frappe.db.set_value("Member", member, {"member_since": self.long_ago, "status": "Active", **fields})
        return member

    def _odd_people_4969(self):
        """Six members now, eight at the end of last year, and people who are no member on either day."""
        year = self.year
        self._person_4969()
        self._person_4969(birth_date=None)
        self._person_4969(birth_date="1700-01-01")
        self._person_4969(birth_date=add_days(getdate(), 2))
        self._person_4969(member_since="1951-05-05")
        self._person_4969(status="Suspended")
        self._left_4956(f"{year}-01-01")
        self._left_4956(f"{year}-01-01", "Deceased")
        self._left_4956(f"{year}-01-01", since=f"{year}-01-01")
        self._person_4969(status="Pending")
        self._person_4969(status="Expired")
        self._person_4969(member_since=add_days(getdate(), 1))
        self._person_4969(member_end_date=f"{year}-01-01", status="Suspended", member_since=f"{year}-01-01")

    def _parts_4969(self, year, filters):
        data = analytics.get_dashboard_data(year, filters=filters)
        parts = {
            name: sum(row["total_members"] for row in data["segmentation"][name])
            for name in ("by_chapter", "by_age", "by_join_year")
        }
        parts["types"] = sum(row["count"] for row in data["membership_breakdown"])
        lines = data["segmentation"]["chapter_growth_over_time"]["time_series"].values()
        parts["growth"] = sum(line[-1]["member_count"] for line in lines)
        volunteers = data["segmentation"]["volunteer_participation_by_chapter"]
        parts["volunteers"] = sum(row["total_members"] for row in volunteers)
        return data, parts

    def test_every_part_has_the_members_of_the_card(self):
        self._odd_people_4969()
        elsewhere = self._person_4969(chapters=[self._chapter_4914("Elsewhere")])
        self._leave_4914(elsewhere, on=f"{self.year}-01-01")
        for year, members, left_since in ((self.year, 6, 0), (self.year - 1, 8, 2)):
            with self.subTest(year=year):
                data, parts = self._parts_4969(year, self.filters)
                self.assertEqual(data["summary"]["total_members"], members)
                self.assertEqual(parts.pop("volunteers"), members - left_since)
                self.assertEqual(parts, dict.fromkeys(parts, members))
                ages = {row["name"]: row["total_members"] for row in data["segmentation"]["by_age"]}
                self.assertEqual(ages["Unknown"], 3)
                notes = data["segmentation"]["notes"]
                self.assertEqual(set(notes), {"volunteer_participation_by_chapter"} if left_since else set())
                if left_since:
                    [note] = notes.values()
                    self.assertTrue(note.startswith("Not in this part: 2 who"), note)

    def test_the_whole_site_adds_up_too_with_the_double_counts_named(self):
        """Without a filter there are members without a chapter, and members of two chapters."""

        def difference(year):
            data, parts = self._parts_4969(year, {})
            return {name: count - data["summary"]["total_members"] for name, count in parts.items()}, data

        years = {self.year: 0, self.year - 1: 2}
        before = {year: difference(year)[0] for year in years}
        self._odd_people_4969()
        other = self._chapter_4914("Other")
        self._person_4969(chapters=[])
        types = [self.create_test_membership_type(name).name for name in ("One", "Two")]
        self._person_4969(chapters=[self.chapter, other], types=types)
        twice = ("by_chapter", "growth", "volunteers", "types")
        for year, left_since in years.items():
            with self.subTest(year=year):
                after, data = difference(year)
                added = {name: after[name] - before[year][name] for name in after}
                expected = {name: int(name in twice) for name in after}
                expected["volunteers"] -= left_since
                self.assertEqual(added, expected)
                self.assertEqual((after["by_age"], after["by_join_year"]), (0, 0))
                self._check_differences_4969(data, after)

    def _check_differences_4969(self, data, differences):
        """What a note says about the sum is what the page shows: its bars, compared with the card."""
        notes = data["segmentation"]["notes"]
        for part, name in (
            ("by_chapter", "by_chapter"),
            ("chapter_growth_over_time", "growth"),
            ("volunteer_participation_by_chapter", "volunteers"),
            ("membership_breakdown", "types"),
        ):
            said = re.findall(r"Added up, this is (\d+) (more|fewer) than the card", notes.get(part, ""))
            more = differences[name]
            self.assertEqual(said, [(str(abs(more)), "more" if more > 0 else "fewer")] if more else [], part)

    def test_a_part_with_two_reasons_gives_the_difference_that_you_see(self):
        """Who left makes the sum of the volunteers lower, who has more chapters makes it higher."""
        others = [self._chapter_4914(f"Other {number}") for number in range(4)]
        year = self.year - 1
        for _ in range(2):
            self._left_4956(f"{self.year}-01-01")
        self._person_4969()
        counted_twice = "A member of more than one chapter counts in each."
        # Before: one member, two who left. Then members of two, two and three chapters.
        for chapters, card, bars, reason in (
            ([], 3, 1, False),
            (others[:1], 4, 3, True),
            (others[:1], 5, 5, True),
            (others[:2], 6, 8, True),
        ):
            if chapters:
                self._person_4969(chapters=[self.chapter, *chapters])
            with self.subTest(card=card):
                names = self._site_members_4969()
                with patch.object(analytics, "build_filter_conditions", return_value=names):
                    data, parts = self._parts_4969(year, {})
                self.assertEqual((data["summary"]["total_members"], parts["volunteers"]), (card, bars))
                self._check_differences_4969(data, {name: count - card for name, count in parts.items()})
                note = data["segmentation"]["notes"]["volunteer_participation_by_chapter"]
                self.assertIn("Not in this part: 2 who left since.", note)
                self.assertEqual(counted_twice in note, reason)

    def _site_members_4969(self):
        """Only the members of this test, whatever is on the site: all of them are in its chapter"""
        return " AND EXISTS (SELECT 1 FROM `tabChapter Member` own WHERE own.member = m.name AND own.parent = %s)", [
            self.chapter
        ]

    def test_a_member_without_a_type_is_a_group_without_an_amount(self):
        membership_type = self.create_test_membership_type().name
        self._person_4969(types=[membership_type], dues_rate=20)
        self._person_4969(dues_rate=30)
        rows = {
            row["membership_type"]: (row["count"], row["revenue"])
            for row in analytics.get_membership_breakdown(self.year, self.filters)
        }
        self.assertEqual(rows, {membership_type: (1, 20), "No Membership Type": (1, None)})
        # Control: chosen by type, nobody is without one.
        rows = analytics.get_membership_breakdown(self.year, {"membership_type": membership_type})
        self.assertEqual([row["membership_type"] for row in rows], [membership_type])

    def test_a_snapshot_has_everybody_too(self):
        for day in (str(getdate()), f"{self.year - 1}-12-31"):
            with self.subTest(day=day):
                before = self._snapshot_4956("Yearly", day)
                self._odd_people_4969()
                for since in range(1960, 1975):
                    self._person_4969(member_since=f"{since}-02-02")
                after = self._snapshot_4956("Yearly", day)

                def added(part, label):
                    old, new = (
                        {row[label]: row["member_count"] for row in json.loads(snapshot[part])}
                        for snapshot in (before, after)
                    )
                    return {name: count - old.get(name, 0) for name, count in new.items()}

                members = after.total_members - before.total_members
                self.assertEqual(added("by_age_group", "age_group")["Unknown"], 3)
                self.assertEqual(sum(added("by_join_year", "join_year").values()), members)
                self.assertIn("Earlier", added("by_join_year", "join_year"))
                self.assertEqual(added("by_membership_type", "membership_type")["No Membership Type"], members)
                for part, count in self._members_in_parts_4956(after).items():
                    self.assertEqual(count, after.total_members, part)

    def test_an_age_that_cannot_be_right_is_unknown(self):
        day = getdate("2026-06-15")
        for birth_date, age in (
            (None, None),
            ("2026-06-16", None),
            ("2026-06-15", 0),
            ("1906-06-15", 120),
            ("1905-06-16", 120),
            ("1905-06-15", None),
        ):
            with self.subTest(birth_date=birth_date):
                self.assertEqual(calculate_plausible_age(birth_date and getdate(birth_date), day), age)

    def test_the_age_filter_does_not_guess_either(self):
        self._odd_people_4969()
        found = {
            band: analytics.get_summary_metrics(self.year, filters={**self.filters, "age_group": band})[
                "total_members"
            ]
            for band in analytics.AGE_FILTER_BANDS
        }
        self.assertEqual((found["Under 20"], found["65+"], sum(found.values())), (0, 0, 3))

    def test_older_join_years_are_one_row_with_the_average_of_its_members(self):
        for number, since in enumerate(range(1990, 2000)):
            self._person_4969(member_since=f"{since}-02-02", dues_rate=number)
        _conditions = analytics.build_filter_conditions(self.filters)

        def rows():
            return analytics.get_join_year_segmentation(self.year, *_conditions)

        self.assertEqual([row["name"] for row in rows()], list(range(1999, 1989, -1)))
        # One member: a group of one shows no average, that is the amount of one person.
        self._person_4969(member_since="1980-02-02", dues_rate=40)
        [*_, earlier] = rows()
        self.assertEqual(
            (earlier["name"], earlier["total_members"], earlier["avg_fee"], earlier["avg_tenure_days"]),
            ("Earlier", 1, None, None),
        )
        for _ in range(2):
            self._person_4969(member_since="1970-02-02", dues_rate=10)
        [*recent, earlier] = rows()
        self.assertEqual(len(recent), 10)
        self.assertEqual((earlier["name"], earlier["total_members"], earlier["avg_fee"]), ("Earlier", 3, 20))
        days = [(getdate() - getdate(day)).days for day in ("1980-02-02", "1970-02-02", "1970-02-02")]
        self.assertAlmostEqual(float(earlier["avg_tenure_days"]), sum(days) / 3, places=3)

    def test_one_member_of_unknown_age_shows_no_amount(self):
        def unknown():
            rows = analytics.get_segmentation_data(self.year, filters=self.filters)["by_age"]
            [row] = [row for row in rows if row["name"] == "Unknown"]
            return row["total_members"], row["avg_fee"]

        self._person_4969(birth_date=None, dues_rate=40)
        self.assertEqual(unknown(), (1, None))
        self._person_4969(birth_date="1700-01-01", dues_rate=20)
        self.assertEqual(unknown(), (2, 30))
        # Born today is an age: 0.
        self._person_4969(birth_date=getdate())
        self.assertEqual(unknown(), (2, 30))

    def test_members_without_a_start_date_are_named(self):
        for status in ("Active", "Suspended", "Pending", "Quit"):
            self._person_4969(status=status, member_since=None)
        summary = analytics.get_summary_metrics(self.year, filters=self.filters)
        self.assertEqual((summary["total_members"], summary["without_start_date"]), (0, 2))

    def test_the_file_has_the_same_groups_and_notes(self):
        self._odd_people_4969()
        self._person_4969(member_since=None)
        data = analytics.get_dashboard_data(self.year - 1, filters=self.filters)
        self.assertIn(["Without a Start Date", 1], analytics.prepare_summary_sheet(data))
        rows = [row for row in analytics.prepare_segmentation_sheet(data) if row]
        [unknown] = [row for row in rows if row[0] == "Unknown"]
        self.assertEqual(unknown[1], 3)
        self.assertTrue(rows[-1][0].startswith("Volunteer Participation by Chapter: Not in this part: 2 who"), rows[-1])
        self.assertEqual(rows[-2], ["Notes"])
        # One member of unknown age has no amount; a 0 would look like a real one.
        data["segmentation"]["by_age"] = [{"name": "Unknown", "total_members": 1, "avg_fee": None}]
        self.assertIn(["Unknown", 1, None], analytics.prepare_segmentation_sheet(data))
