"""#672 -- address matching reports the canonical age bucket, from the site clock.

The matchers used to bucket in SQL (`Minor`/`Adult`/`Senior` on the DB's CURDATE()),
a vocabulary and a clock the age owner (`member_age_service.get_age_group`) does not
share. Members here are real rows at one real address; the matchers are called as
production calls them. The only injected fault is the site clock in the boundary
test (patching `frappe.utils.data.now_datetime`), because the DB's own CURDATE()
cannot be moved.
"""

from datetime import datetime, time
from unittest.mock import patch

import frappe
from frappe.utils import add_days, add_years, getdate, today

from verenigingen.services.member.core.member_address_service import member_address_service
from verenigingen.services.member.utils.member_age_service import get_age_group
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.address_matching.optimized_matcher import OptimizedAddressMatcher
from verenigingen.utils.address_matching.simple_optimized_matcher import SimpleOptimizedAddressMatcher

CANONICAL_BUCKETS = {"Minor", "Young Adult", "Adult", "Middle-aged", "Senior"}


class TestAddressMatchingCanonicalAge(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        unique = frappe.generate_hash(length=8)
        self.address = frappe.get_doc(
            {
                "doctype": "Address",
                "address_title": f"Age Test {unique}",
                "address_line1": f"Leeftijdstraat {unique}",
                "city": "Amsterdam",
                "pincode": "1012 NX",
                "country": "Netherlands",
                "address_type": "Personal",
            }
        )
        self.address.insert()
        self.viewer = self._member_here("Viewer", add_years(getdate(today()), -40))

    def _member_here(self, first_name, birth_date):
        member = self.create_test_member(
            first_name=first_name, last_name=f"A{frappe.generate_hash(length=5)}", birth_date=str(birth_date)
        )
        member.reload()
        member.primary_address = self.address.name
        member.save(ignore_version=True)
        member_address_service.update_member_address_fields(member)
        member.reload()
        return member

    def _site_clock(self, site_date):
        """Fault injection: the site clock reads `site_date` (noon), the DB's CURDATE() does not."""
        return patch("frappe.utils.data.now_datetime", return_value=datetime.combine(site_date, time(12)))

    def _every_lookup(self, member):
        """Each lookup path of both matchers, as {label: rows}."""
        line, city = member.normalized_address_line, member.normalized_city
        return {
            "simple/fingerprint": SimpleOptimizedAddressMatcher.get_other_members_at_address_simple(member),
            "simple/join": SimpleOptimizedAddressMatcher._join_lookup_simple(member),
            "optimized/public": OptimizedAddressMatcher.get_other_members_at_address_optimized(member),
            "optimized/fingerprint": OptimizedAddressMatcher._fingerprint_lookup(
                member.address_fingerprint, member.name
            ),
            "optimized/normalized": OptimizedAddressMatcher._normalized_lookup(line, city, member.name),
            "optimized/join": OptimizedAddressMatcher._join_lookup(self.address.address_line1, "Amsterdam", member.name),
        }

    def test_every_lookup_emits_the_canonical_bucket_name(self):
        other = self._member_here("Young", add_years(getdate(today()), -20))
        for label, rows in self._every_lookup(self.viewer).items():
            with self.subTest(path=label):
                row = next(r for r in rows if r["name"] == other.name)
                self.assertEqual(row["age_group"], get_age_group(other.birth_date))
                self.assertEqual(row["age_group"], "Young Adult")
                self.assertIn(row["age_group"], CANONICAL_BUCKETS)

    def test_bucket_follows_the_site_clock_not_the_db_clock(self):
        """Born exactly 18 years before the SITE date, which is tomorrow by the DB's clock.

        CURDATE() says 17 -> 'Minor'; the site clock says 18 -> 'Young Adult'.
        """
        site_date = add_days(getdate(today()), 1)
        other = self._member_here("Boundary", add_years(site_date, -18))
        with self._site_clock(site_date):
            results = self._every_lookup(self.viewer)
        for label, rows in results.items():
            with self.subTest(path=label):
                row = next(r for r in rows if r["name"] == other.name)
                self.assertEqual(row["age_group"], "Young Adult")

    def test_control_the_day_before_the_birthday_is_still_minor(self):
        site_date = add_days(getdate(today()), 1)
        other = self._member_here("Almost", add_days(add_years(site_date, -18), 1))
        with self._site_clock(site_date):
            results = self._every_lookup(self.viewer)
        for label, rows in results.items():
            with self.subTest(path=label):
                row = next(r for r in rows if r["name"] == other.name)
                self.assertEqual(row["age_group"], "Minor")

    def test_the_enriched_response_carries_the_canonical_bucket_and_matching_age_text(self):
        other = self._member_here("Senior", add_years(getdate(today()), -70))
        result = member_address_service.get_colocated_members(self.viewer)
        row = next(r for r in result.data if r["name"] == other.name)
        self.assertEqual(row["age_group"], "Senior")
        self.assertEqual(row["age_text"], "70 years old")

    def test_bucketing_adds_no_query_per_member(self):
        for i, age in enumerate((20, 35, 55, 70)):
            self._member_here(f"Many{i}", add_years(getdate(today()), -age))
        with self.assertQueryCount(1):
            rows = OptimizedAddressMatcher._fingerprint_lookup(
                self.viewer.address_fingerprint, self.viewer.name
            )
        self.assertEqual(len(rows), 4)
        self.assertEqual(
            {r["age_group"] for r in rows}, {"Young Adult", "Adult", "Middle-aged", "Senior"}
        )


class TestRelationshipInferenceUsesWholeYears(VereningingenTestCase):
    def test_fifteen_calendar_years_apart_is_sibling_not_parent(self):
        """1960-01-01 -> 1975-12-28 is 15 whole years but 5840 days (5840 // 365 == 16)."""
        older = {"full_name": "Jan Jansen", "birth_date": "1960-01-01"}
        younger = {"full_name": "Piet Jansen", "birth_date": "1975-12-28"}
        service = member_address_service
        self.assertEqual(service.guess_relationship(older, younger), "Sibling")
        self.assertEqual(service.guess_relationship(younger, older), "Sibling")

    def test_sixteen_calendar_years_apart_is_parent_child_even_though_365_25_says_fifteen(self):
        """1897-01-01 -> 1913-01-01 is 5843 days: days / 365.25 floors to 15, calendar years are 16."""
        older = {"full_name": "Jan Jansen", "birth_date": "1897-01-01"}
        younger = {"full_name": "Piet Jansen", "birth_date": "1913-01-01"}
        self.assertEqual(member_address_service.guess_relationship(older, younger), "Parent/Child")

    def test_control_sixteen_whole_years_apart_is_parent_child(self):
        older = {"full_name": "Jan Jansen", "birth_date": "1960-01-01"}
        younger = {"full_name": "Piet Jansen", "birth_date": "1976-01-01"}
        self.assertEqual(member_address_service.guess_relationship(older, younger), "Parent/Child")
