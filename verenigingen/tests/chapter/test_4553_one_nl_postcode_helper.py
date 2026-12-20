"""Chapter and Region read a numeric NL postcode through ONE public helper (#4553).

Region used to reach into ``PostalCodeValidator._NL_*`` (private) and also stripped
every space first, so "12 34AB" was a valid NL code for Region but not for Chapter.
For numeric range patterns (the part both matchers define identically) the same
pattern x input must now give the same answer in both.
"""

from frappe.tests.utils import FrappeTestCase

from verenigingen.utils import postal_code_patterns
from verenigingen.verenigingen.doctype.chapter.validators.postal_code_validator import (
    chapter_postal_codes_match,
)
from verenigingen.verenigingen.doctype.region.region import region_postal_code_matches

PATTERNS = ["1000-1299", "10*-12*", "1*-2*", "1000-1099"]
# "12 34AB" / "1 234" / "12 34": a space INSIDE the digits; NBSP/tab/double space BETWEEN digits and letters are valid
INPUTS = [
    "1234",
    "1234AB",
    "1234 ab",
    "1234  AB",
    "1234\u00a0AB",
    "1234\tAB",
    "  1234ab ",
    "12 34AB",
    "12 34",
    "1 234",
    "1234XAB",
    "1234A",
    "12345",
    "0999",
    "1300AB",
]


# Exact (1234), prefix (12*, 1234*) and N* patterns: an embedded space inside the digits must
# not be removed for these either (it was, by Region, and 1234 then matched "12 34AB").
# Bare-prefix patterns ("12", or "1234" against "1234XAB"/"12345") are EXCLUDED: Region treats
# a bare pattern as a prefix, Chapter as exact -- pre-existing, tracked by #3925, not changed here.
# A space inside the PATTERN itself ("1234 AB": Region strips it, Chapter keeps it) is a separate,
# pre-existing difference, left out of the grid and not changed here.
TEXT_PATTERNS = ["1234", "1234AB", "12*", "1234*", "1*", "5*"]
TEXT_INPUTS = [i for i in INPUTS if i not in ("1234XAB", "1234A", "12345")] + ["1 234", "123 4AB", "5 123"]


class Test4553OneNlPostcodeHelper(FrappeTestCase):
    def test_exact_prefix_and_wildcard_patterns_agree_on_every_cell(self):
        for pattern in TEXT_PATTERNS:
            for code in TEXT_INPUTS:
                with self.subTest(pattern=pattern, code=code):
                    self.assertEqual(
                        region_postal_code_matches(pattern, code),
                        chapter_postal_codes_match(pattern, code),
                    )

    def test_lowercase_pattern_matches_like_chapter(self):
        """Candidates are upper-cased, so Region must upper-case the pattern too."""
        for pattern, code in [("1234ab", "1234AB"), ("1234ab", "1234 ab"), ("b123", "B123"), ("12a*", "12A9")]:
            with self.subTest(pattern=pattern, code=code):
                self.assertTrue(chapter_postal_codes_match(pattern, code))
                self.assertTrue(region_postal_code_matches(pattern, code))
        self.assertFalse(region_postal_code_matches("1234ab", "1234AC"))

    def test_control_text_grid_has_hits_misses_and_the_embedded_space_cells_refuse(self):
        hits = [(p, c) for p in TEXT_PATTERNS for c in TEXT_INPUTS if chapter_postal_codes_match(p, c)]
        self.assertGreater(len(hits), 15)
        self.assertLess(len(hits), len(TEXT_PATTERNS) * len(TEXT_INPUTS) - 15)
        for pattern, code in [("1234", "12 34AB"), ("1234", "1 234"), ("1234*", "12 34"), ("12*", "1 234")]:
            self.assertFalse(region_postal_code_matches(pattern, code), (pattern, code))
        # between digits and letters it still matches (test_region normalises "1000 AB")
        self.assertTrue(region_postal_code_matches("1234", "1234 AB"))
        self.assertTrue(region_postal_code_matches("12*", "1234\u00a0AB"))

    def test_control_bare_prefix_vs_exact_difference_is_still_there_3925(self):
        """Out of scope (#3925): if this starts failing, the grid exclusion above should go."""
        self.assertTrue(region_postal_code_matches("12", "1234"))
        self.assertFalse(chapter_postal_codes_match("12", "1234"))

    def test_region_and_chapter_agree_on_every_cell(self):
        for pattern in PATTERNS:
            for code in INPUTS:
                with self.subTest(pattern=pattern, code=code):
                    self.assertEqual(
                        region_postal_code_matches(pattern, code),
                        chapter_postal_codes_match(pattern, code),
                    )

    def test_space_inside_the_digits_is_not_a_postcode_for_region(self):
        self.assertFalse(region_postal_code_matches("1000-1299", "12 34AB"))
        self.assertFalse(region_postal_code_matches("10*-12*", "12 34"))

    def test_nl_numeric_part(self):
        for code, expected in [
            ("1234", "1234"),
            ("1234AB", "1234"),
            (" 1234 ab ", "1234"),
            ("1234\u00a0AB", "1234"),
            ("1234  AB", "1234"),
        ]:
            with self.subTest(code=code):
                self.assertEqual(postal_code_patterns.nl_numeric_part(code), expected)
        for code in ["12 34AB", "1 234", "0999", "1234XAB", "1234A", "12345", "1234\nAB", "", "SW1A1AA"]:
            with self.subTest(code=code):
                self.assertIsNone(postal_code_patterns.nl_numeric_part(code))

    def test_control_the_grid_has_matches_and_non_matches(self):
        """A matcher that always says yes or no must not pass the agreement test."""
        hits = [(p, c) for p in PATTERNS for c in INPUTS if chapter_postal_codes_match(p, c)]
        self.assertGreater(len(hits), 20)
        self.assertLess(len(hits), len(PATTERNS) * len(INPUTS) - 20)
