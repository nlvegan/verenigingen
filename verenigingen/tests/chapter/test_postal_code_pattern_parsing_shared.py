"""Chapter and Region must split postal-code pattern text identically (#1172).

``PostalCodeValidator._parse_postal_codes`` (chapter) and
``region._parse_postal_code_patterns`` (region) were two copies of one
comma-split. Which chapter or region a member is matched to starts with this
split, so the two must not drift. They now delegate to one shared function.
The optimized_chapter_lookup parser is a different language (newline and ``#``
comments) and is deliberately NOT covered here.
"""

import unittest

from verenigingen.utils.postal_code_patterns import parse_comma_separated_postal_patterns
from verenigingen.verenigingen.doctype.chapter.validators.postal_code_validator import (
    PostalCodeValidator,
)
from verenigingen.verenigingen.doctype.region import region as region_module

# (input, expected). Includes the inputs where a careless rewrite would diverge.
CASES = [
    (None, []),
    ("", []),
    (" 1000 , ,2000,  3000 ", ["1000", "2000", "3000"]),
    ("1000-1099", ["1000-1099"]),
    ("1000-1099, 2500", ["1000-1099", "2500"]),
    ("3*, 1*-2*", ["3*", "1*-2*"]),
    ("1000,2000,", ["1000", "2000"]),
    (",1000", ["1000"]),
    (",,, ,", []),
    ("1000 2000", ["1000 2000"]),  # inner space kept; matchers strip it later
    ("1000-1999\n2500", ["1000-1999\n2500"]),  # newline is NOT a separator
    ("1000,# note", ["1000", "# note"]),  # '#' is NOT a comment here
]


class TestSharedPostalPatternParsing(unittest.TestCase):
    def test_chapter_and_region_parse_identically(self):
        validator = PostalCodeValidator()
        for text, expected in CASES:
            with self.subTest(text=text):
                self.assertEqual(validator._parse_postal_codes(text), expected)
                self.assertEqual(region_module._parse_postal_code_patterns(text), expected)
                self.assertEqual(parse_comma_separated_postal_patterns(text), expected)

    def test_both_callers_delegate_to_the_shared_parser(self):
        """Guards the consolidation itself: a local re-implementation fails this."""
        sentinel = ["__shared__"]
        original_chapter = PostalCodeValidator.__dict__["_parse_postal_codes"]
        import verenigingen.verenigingen.doctype.chapter.validators.postal_code_validator as chapter_module

        def fake(_text):
            return sentinel

        chapter_module.parse_comma_separated_postal_patterns = fake
        region_module.parse_comma_separated_postal_patterns = fake
        try:
            self.assertIs(PostalCodeValidator()._parse_postal_codes("1000"), sentinel)
            self.assertIs(region_module._parse_postal_code_patterns("1000"), sentinel)
        finally:
            chapter_module.parse_comma_separated_postal_patterns = parse_comma_separated_postal_patterns
            region_module.parse_comma_separated_postal_patterns = parse_comma_separated_postal_patterns
            assert PostalCodeValidator.__dict__["_parse_postal_codes"] is original_chapter
