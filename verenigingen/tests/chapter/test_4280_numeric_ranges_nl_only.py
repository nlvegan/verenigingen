"""Numeric postal-code ranges match only numeric NL postcodes (#4280).

Maintainer ruling 2026-12-17: no string-comparison fallback. Before, the raw input
was always tried first and ``_matches_range`` / ``_matches_wildcard_range`` fell back
to string comparison, so malformed or non-NL codes matched numeric ranges by chance
("12 34AB" in "1000-1234" because "1000" <= "12 34AB" <= "1234" as strings).

Driven through the real validator, the shared ``chapter_postal_codes_match`` helper
and the real caller (OptimizedChapterLookup, which Chapter lookups delegate to).
No database rows are involved; the lookup's mapping is built by its real parser.
Boundaries stay inclusive, as before. A 4-digit Belgian code cannot be told from a
Dutch one by the string alone, so it is NOT asserted to be refused here.
"""

import time

from verenigingen.services.chapter.optimized_chapter_lookup import OptimizedChapterLookup
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.doctype.chapter.validators.postal_code_validator import (
    PostalCodeValidator,
    chapter_postal_codes_match,
)

# Inputs that reach a numeric range today only through the raw string.
MALFORMED_OR_FOREIGN = ["12 34AB", "1234XAB", "B-1234", "SW1A 1AA", "1234 A", "12345", "123", "1234-AB"]


def _lookup_with(pattern_text):
    lookup = OptimizedChapterLookup()
    lookup._chapter_management_enabled = 1
    mapping = {}
    for pattern in lookup._parse_postal_code_patterns(pattern_text):
        key = pattern.strip().replace(" ", "").upper()
        mapping.setdefault(key, []).append({"name": "CH-4280", "region": None, "pattern": pattern})
    lookup._chapter_postal_mapping = mapping
    lookup._last_cache_update = time.time()
    return lookup


class Test4280NumericRangesNlOnly(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.v = PostalCodeValidator()

    def _hit(self, code, pattern):
        return self.v.test_postal_code_match(code, [pattern])

    def test_malformed_codes_do_not_match_a_numeric_range(self):
        # "12 34AB" and "1234XAB" string-compare inside 1000-1299; the rest between "1000" and "9999"
        for code in MALFORMED_OR_FOREIGN:
            for pattern in ("1000-1299", "1000-9999"):
                with self.subTest(code=code, pattern=pattern):
                    self.assertFalse(self._hit(code, pattern))

    def test_malformed_codes_do_not_match_a_numeric_wildcard_range(self):
        for code in ("12 34AB", "1234XAB", "12345"):
            with self.subTest(code=code):
                self.assertFalse(self._hit(code, "10*-19*"))

    def test_shared_helper_and_real_caller_agree(self):
        for code in ("12 34AB", "1234XAB"):
            with self.subTest(code=code):
                self.assertFalse(chapter_postal_codes_match("1000-1299", code))
                self.assertEqual(_lookup_with("1000-1299").find_chapters_for_postal_code(code), [])

    # ---- controls: each has a real row for the wrong behaviour to find ----
    def test_control_valid_nl_forms_still_match_inside_a_range(self):
        for code in ("1234", "1234AB", "1234 AB", "1234  ab", "  1234ab "):
            with self.subTest(code=code):
                self.assertTrue(self._hit(code, "1000-1299"))
                self.assertTrue(self._hit(code, "10*-19*"))
                self.assertTrue(chapter_postal_codes_match("1000-1299", code))
                found = _lookup_with("1000-1299").find_chapters_for_postal_code(code)
                self.assertEqual([c["name"] for c in found], ["CH-4280"])

    def test_control_valid_nl_codes_outside_a_range_do_not_match(self):
        for code in ("0999", "1300", "1300AB", "9999ZZ"):
            with self.subTest(code=code):
                self.assertFalse(self._hit(code, "1000-1299"))
                self.assertFalse(self._hit(code, "10*-12*"))

    def test_control_range_boundaries_are_inclusive(self):
        for code in ("1000", "1000AA", "1299", "1299ZZ"):
            with self.subTest(code=code):
                self.assertTrue(self._hit(code, "1000-1299"))
        for code in ("0999", "1300"):
            self.assertFalse(self._hit(code, "1000-1299"))

    def test_control_non_range_patterns_are_unchanged(self):
        self.assertTrue(self._hit("1234AB", "1234"))
        self.assertTrue(self._hit("1234 AB", "1234AB"))
        self.assertTrue(self._hit("1234AB", "12*"))
        self.assertFalse(self._hit("1334AB", "12*"))
        # plain wildcards are out of this ruling and keep their behaviour
        self.assertTrue(self._hit("12 34AB", "12*"))

    def test_control_non_numeric_bounds_keep_string_comparison(self):
        self.assertTrue(self._hit("AB12", "AA00-AZ99"))
        self.assertFalse(self._hit("BB12", "AA00-AZ99"))

    def test_leading_zero_and_three_digit_codes_never_match_a_numeric_range(self):
        for code in ("0123", "123"):
            for pattern in ("0-9999", "100-1299"):
                with self.subTest(code=code, pattern=pattern):
                    self.assertFalse(self._hit(code, pattern))

    def test_trailing_newline_is_not_a_numeric_part(self):
        self.assertFalse(self.v._matches_range("1234\n", "1000-1299"))
        self.assertFalse(self.v._matches_wildcard_range("1234\n", "10*-19*"))
        self.assertTrue(self.v._matches_range("1234", "1000-1299"))
