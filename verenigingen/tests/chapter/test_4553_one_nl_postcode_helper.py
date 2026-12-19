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


class Test4553OneNlPostcodeHelper(FrappeTestCase):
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
