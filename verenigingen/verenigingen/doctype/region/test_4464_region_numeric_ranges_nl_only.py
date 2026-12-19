"""Region numeric postal-code ranges match only numeric NL postcodes (#4464).

Sibling of #4280 (Chapter). Maintainer ruling 2026-12-17: numeric ranges match only
numeric NL postcodes, no string fallback. Before, Region's matcher compared
``int(code[:len(start)])``, so "1234XAB" (and "1234X", "1234A") matched "1000-1299".

Driven through the real entry points: ``Region.matches_postal_code`` on a saved
Region and the whitelisted ``find_region_by_postal_code``. Wildcard-range behaviour
settled by #3933 and the bare-prefix / ``3*`` semantics are controls.
"""

import frappe

from verenigingen.verenigingen.doctype.region.region import find_region_by_postal_code
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.doctype.region import test_region

# Region strips ALL spaces before matching ("12 34AB" -> "1234AB", valid), unlike Chapter; not changed here.
MALFORMED = ["1234XAB", "1234X", "1234A", "1234 XAB", "1234ABC", "12345", "12345AB", "1234-AB", "SW1A1AA"]
VALID_IN_1000_1299 = ["1234", "1234AB", "1234 AB", "1234  ab", "  1234ab ", "1000", "1299ZZ"]


class Test4464RegionNumericRangesNlOnly(EnhancedTestCase):
    # Reuse the Region fixture builder without inheriting (and re-running) TestRegion's tests
    get_unique_suffix = staticmethod(test_region.TestRegion.get_unique_suffix)
    _make_region = test_region.TestRegion._make_region

    def _region(self, patterns):
        return self._make_region(postal_code_patterns=patterns)

    def test_malformed_codes_do_not_match_a_numeric_range(self):
        region = self._region("1000-1299")
        for code in MALFORMED:
            with self.subTest(code=code):
                self.assertFalse(region.matches_postal_code(code))

    def test_malformed_codes_do_not_match_a_numeric_wildcard_range(self):
        region = self._region("10*-12*")
        for code in MALFORMED:
            with self.subTest(code=code):
                self.assertFalse(region.matches_postal_code(code))

    def test_find_region_by_postal_code_refuses_malformed(self):
        region = self._region("1000-1299")
        self.assertEqual(find_region_by_postal_code("1234 AB"), region.name)
        self.assertNotEqual(find_region_by_postal_code("1234XAB"), region.name)

    # ---- controls: each has a real row for the wrong behaviour to find ----
    def test_control_valid_nl_forms_still_match(self):
        for patterns in ("1000-1299", "10*-12*", "1*-2*"):
            region = self._region(patterns)
            for code in VALID_IN_1000_1299:
                with self.subTest(patterns=patterns, code=code):
                    self.assertTrue(region.matches_postal_code(code))

    def test_control_valid_codes_outside_range_do_not_match(self):
        region = self._region("1000-1299")
        for code in ("0999", "1300", "1300AB", "9999ZZ"):
            with self.subTest(code=code):
                self.assertFalse(region.matches_postal_code(code))

    def test_control_prefix_and_plain_wildcard_unchanged(self):
        # out of the ruling: bare pattern is a prefix, "3*" is a prefix (#3933 thread)
        self.assertTrue(self._region("2500").matches_postal_code("25001"))
        self.assertTrue(self._region("3*").matches_postal_code("3500AB"))
        self.assertFalse(self._region("3*").matches_postal_code("4000"))

    def test_control_leading_zero_codes_never_match_a_numeric_range(self):
        # NL postcodes have no leading zero: "0500" is not one, even inside "0500-0999"
        for patterns in ("0500-0999", "05*-09*"):
            region = self._region(patterns)
            for code in ("0500", "0500AB", "0999"):
                with self.subTest(patterns=patterns, code=code):
                    self.assertFalse(region.matches_postal_code(code))

    def test_short_codes_do_not_match_a_numeric_wildcard_range(self):
        self.assertFalse(self._region("10*-19*").matches_postal_code("12"))

    def test_control_non_numeric_bounds_still_never_match(self):
        # Region (unlike Chapter) never supported alphabetic ranges: int() refuses them
        # and the matcher degrades to False. Unchanged, and must not raise.
        region = self._region("AA00-AZ99")
        self.assertFalse(region.matches_postal_code("AB12"))

    def test_control_non_numeric_wildcard_range_keeps_string_comparison(self):
        # the #3933 non-digit-prefix path: bounds are not digits, so no NL rule applies
        region = self._region("A*-C*")
        self.assertTrue(region.matches_postal_code("B123"))
        self.assertFalse(region.matches_postal_code("D123"))
