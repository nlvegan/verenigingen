"""The optimized chapter lookup must match postal codes exactly as Chapter does (#3925).

It carried a private matcher (spaces stripped, prefix match) so a pattern "12"
matched "1234AB" there but not through PostalCodeValidator, and a range upper
bound disagreed too. Same pattern x input must now give the same answer in both.
"""

import time

from verenigingen.services.chapter.optimized_chapter_lookup import OptimizedChapterLookup
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.doctype.chapter.validators.postal_code_validator import (
    chapter_postal_codes_match,
)

PATTERNS = ["12", "12*", "1000-1099", "1000-1999", "1234AB", "1234 AB", "1*-2*", "9999"]
INPUTS = ["1234AB", "1234 ab", "1099AB", "1100AB", "1012", "12", "2500", "9999", "0000XX"]


def _mapping(rows):
    """The structure _build_postal_mapping produces, built via the real parser."""
    lookup = OptimizedChapterLookup()
    mapping = {}
    for name, text in rows:
        for pattern in lookup._parse_postal_code_patterns(text):
            key = pattern.strip().replace(" ", "").upper()
            mapping.setdefault(key, []).append({"name": name, "region": None, "pattern": pattern})
    return mapping


class Test3925OneMatcher(EnhancedTestCase):
    def _lookup(self, rows=None):
        lookup = OptimizedChapterLookup()
        lookup._chapter_management_enabled = 1
        lookup._chapter_postal_mapping = _mapping(rows if rows is not None else self._grid_rows())
        lookup._last_cache_update = time.time()
        return lookup

    @staticmethod
    def _grid_rows():
        return [(f"CH-{i}", pattern) for i, pattern in enumerate(PATTERNS)]

    def test_lookup_agrees_with_chapter_matcher_on_every_cell(self):
        lookup = self._lookup()
        for code in INPUTS:
            found = {c["name"] for c in lookup.find_chapters_for_postal_code(code)}
            expected = {f"CH-{i}" for i, p in enumerate(PATTERNS) if chapter_postal_codes_match(p, code)}
            self.assertEqual(found, expected, f"input {code!r}")

    def test_control_the_agreement_grid_has_matches_and_non_matches(self):
        """Guards the grid itself: an always-empty or always-full answer must not pass."""
        hits = [(p, c) for p in PATTERNS for c in INPUTS if chapter_postal_codes_match(p, c)]
        self.assertGreater(len(hits), 5)
        self.assertLess(len(hits), len(PATTERNS) * len(INPUTS) - 5)
        # the cell the old private matcher got wrong
        self.assertFalse(chapter_postal_codes_match("12", "1234AB"))
        self.assertTrue(chapter_postal_codes_match("1000-1099", "1099AB"))

    def test_bare_prefix_no_longer_matches(self):
        lookup = self._lookup([("CH-X", "12")])
        self.assertEqual(lookup.find_chapters_for_postal_code("1234AB"), [])

    def test_private_matcher_is_gone(self):
        self.assertFalse(hasattr(OptimizedChapterLookup, "_test_postal_code_match"))

    def test_mapping_is_still_cached_between_lookups(self):
        lookup = OptimizedChapterLookup()
        lookup._chapter_management_enabled = 1
        first = lookup.get_chapter_postal_mapping()
        self.assertIs(lookup.get_chapter_postal_mapping(), first)
        lookup.invalidate_cache()
        self.assertIsNone(lookup._chapter_postal_mapping)
        lookup._chapter_management_enabled = 1
        self.assertIsNot(lookup.get_chapter_postal_mapping(), first)

    def test_newline_and_comment_patterns_still_parse(self):
        lookup = self._lookup([("CH-N", "# note\n1000-1099\n2000")])
        self.assertEqual([c["name"] for c in lookup.find_chapters_for_postal_code("1099AB")], ["CH-N"])
        self.assertEqual([c["name"] for c in lookup.find_chapters_for_postal_code("2000")], ["CH-N"])
