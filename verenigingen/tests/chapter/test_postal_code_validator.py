"""
Unit tests for the chapter ``PostalCodeValidator``
(``verenigingen/verenigingen/doctype/chapter/validators/postal_code_validator.py``).

The validator is almost entirely pure logic: it parses comma-separated postal-code
pattern strings, validates each pattern (simple / range / wildcard / wildcard-range),
tests whether a concrete postal code matches a set of patterns, and produces
summaries / coverage estimates / optimization suggestions. These tests drive that
logic directly with plain inputs (no DB rows required), pinning the matching rules
and edge cases so a regression in the pattern engine would be caught.
"""

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.doctype.chapter.validators.postal_code_validator import (
    PostalCodeValidator,
)


class TestPostalCodeValidator(VereningingenTestCase):
    """Drive PostalCodeValidator's pure pattern logic directly."""

    def setUp(self):
        super().setUp()
        # No chapter doc needed; default country NL.
        self.v = PostalCodeValidator()

    # ------------------------------------------------------- parse / empty input

    def test_empty_string_is_valid_no_patterns(self):
        result = self.v.validate_postal_codes("")
        self.assertTrue(result.is_valid)
        self.assertEqual(result.errors, [])

    def test_parse_strips_and_drops_blanks(self):
        parsed = self.v._parse_postal_codes(" 1000 , ,2000,  3000 ")
        self.assertEqual(parsed, ["1000", "2000", "3000"])

    # ----------------------------------------------------------- simple patterns

    def test_valid_simple_nl_codes(self):
        result = self.v.validate_postal_codes("1000,2500,9999")
        self.assertTrue(result.is_valid, result.errors)
        self.assertEqual(self.v.context["valid_patterns"], ["1000", "2500", "9999"])
        self.assertEqual(self.v.context["invalid_patterns"], [])

    def test_invalid_simple_nl_code_rejected(self):
        # NL pattern is ^[1-9][0-9]{3}$ -> leading zero and 3-digit codes invalid
        result = self.v.validate_postal_codes("0999,123")
        self.assertFalse(result.is_valid)
        self.assertEqual(len(result.errors), 2)
        self.assertIn("0999", self.v.context["invalid_patterns"])
        self.assertIn("123", self.v.context["invalid_patterns"])

    def test_country_without_pattern_falls_back_to_alphanumeric(self):
        # Unknown country -> no regex -> alphanumeric fallback in _validate_simple_postal_code
        v = PostalCodeValidator(default_country="ZZ")
        ok = v.validate_single_pattern("ABC123")
        self.assertTrue(ok.is_valid, ok.errors)
        bad = v.validate_single_pattern("AB-12")  # not a range (has '-'? -> treated as range) so use space
        # '12 34' contains a space -> alphanumeric check fails
        bad2 = v.validate_single_pattern("12 34")
        self.assertFalse(bad2.is_valid)

    # ------------------------------------------------------------ range patterns

    def test_valid_range_pattern(self):
        result = self.v.validate_single_pattern("1000-1099")
        self.assertTrue(result.is_valid, result.errors)

    def test_range_start_greater_than_end_rejected(self):
        result = self.v.validate_single_pattern("2000-1000")
        self.assertFalse(result.is_valid)
        self.assertTrue(any("cannot be greater" in e for e in result.errors))

    def test_range_with_invalid_endpoint_rejected(self):
        result = self.v.validate_single_pattern("1000-123")  # 123 invalid NL code
        self.assertFalse(result.is_valid)
        self.assertTrue(any("Invalid end of range" in e for e in result.errors))

    # --------------------------------------------------------- wildcard patterns

    def test_valid_wildcard_pattern(self):
        result = self.v.validate_single_pattern("10*")
        self.assertTrue(result.is_valid, result.errors)

    def test_wildcard_must_be_at_end(self):
        result = self.v.validate_single_pattern("1*0")
        self.assertFalse(result.is_valid)
        self.assertTrue(any("must be at the end" in e for e in result.errors))

    def test_multiple_wildcards_rejected(self):
        result = self.v.validate_single_pattern("1**")
        self.assertFalse(result.is_valid)
        self.assertTrue(any("Multiple wildcards" in e for e in result.errors))

    def test_wildcard_without_base_rejected(self):
        result = self.v.validate_single_pattern("*")
        self.assertFalse(result.is_valid)
        self.assertTrue(any("must have a base" in e for e in result.errors))

    def test_short_wildcard_base_warns(self):
        result = self.v.validate_single_pattern("1*")
        self.assertTrue(result.is_valid)
        self.assertTrue(any("very short" in w for w in result.warnings))

    # ----------------------------------------------------- wildcard-range patterns

    def test_valid_wildcard_range(self):
        result = self.v.validate_single_pattern("10*-50*")
        self.assertTrue(result.is_valid, result.errors)

    def test_wildcard_range_mismatched_base_length_rejected(self):
        result = self.v.validate_single_pattern("10*-500*")
        self.assertFalse(result.is_valid)
        self.assertTrue(any("same length" in e for e in result.errors))

    def test_wildcard_range_start_gt_end_rejected(self):
        result = self.v.validate_single_pattern("50*-10*")
        self.assertFalse(result.is_valid)
        self.assertTrue(any("cannot be greater" in e for e in result.errors))

    # ----------------------------------------------------------- max patterns cap

    def test_exceeding_max_patterns_rejected(self):
        v = PostalCodeValidator()
        v.max_patterns = 3
        result = v.validate_postal_codes("1000,2000,3000,4000")
        self.assertFalse(result.is_valid)
        self.assertTrue(any("Maximum" in e for e in result.errors))

    # ==================================================== test_postal_code_match

    def test_match_simple_exact(self):
        self.assertTrue(self.v.test_postal_code_match("1234", ["1234"]))
        self.assertFalse(self.v.test_postal_code_match("1234", ["1235"]))

    # #3934: any run of whitespace (double space, tab, NBSP) between the digits and
    # the letters of a full NL code must give the same candidates as one space.
    _WHITESPACE_VARIANTS = ("1234 AB", "1234  AB", "1234\tAB", "1234\u00a0AB", "1234 \u00a0\t AB", "1234AB")

    def test_match_full_code_with_any_whitespace_run_3934(self):
        for code in self._WHITESPACE_VARIANTS:
            for pattern in ("1234", "1000-1234", "1234AB", "12*", "1*-2*"):
                with self.subTest(code=code, pattern=pattern):
                    self.assertTrue(self.v.test_postal_code_match(code, [pattern]))

    def test_match_6533_double_space_against_issue_range_3934(self):
        self.assertTrue(self.v.test_postal_code_match("6533  DW", ["6000-6533"]))

    def test_control_whitespace_variants_still_miss_other_patterns_3934(self):
        for code in self._WHITESPACE_VARIANTS:
            for pattern in ("1235", "1000-1233", "1235-1300", "1234XX", "13*"):
                with self.subTest(code=code, pattern=pattern):
                    self.assertFalse(self.v.test_postal_code_match(code, [pattern]))

    # Not whitespace between digits and letters: must get NO derived candidates, so the
    # separator class cannot be widened to ".*" or "[^A-Z0-9]*" unnoticed.
    _NOT_A_WHITESPACE_RUN = ("1234-AB", "1234XAB", "12 34AB", "1234\nAB", "1234\r\nAB")

    def test_control_non_whitespace_separator_gets_no_derived_candidates_3934(self):
        for code in self._NOT_A_WHITESPACE_RUN:
            with self.subTest(code=code):
                self.assertEqual(self.v._postal_code_candidates(code), [code.upper()])
                self.assertFalse(self.v.test_postal_code_match(code, ["1234"]))
                self.assertFalse(self.v.test_postal_code_match(code, ["1234-1234"]))

    def test_candidates_of_whitespace_variants_equal_single_space_3934(self):
        # [0] is the input as given (differs by design); the derived forms must agree.
        expected = self.v._postal_code_candidates("1234 AB")[1:]
        self.assertEqual(expected, ["1234AB", "1234"])
        for code in self._WHITESPACE_VARIANTS:
            with self.subTest(code=code):
                self.assertEqual(self.v._postal_code_candidates(code)[1:], expected)

    def test_match_empty_inputs_return_false(self):
        self.assertFalse(self.v.test_postal_code_match("", ["1234"]))
        self.assertFalse(self.v.test_postal_code_match("1234", []))

    def test_match_numeric_range(self):
        self.assertTrue(self.v.test_postal_code_match("1050", ["1000-1099"]))
        self.assertFalse(self.v.test_postal_code_match("1100", ["1000-1099"]))
        # boundaries inclusive
        self.assertTrue(self.v.test_postal_code_match("1000", ["1000-1099"]))
        self.assertTrue(self.v.test_postal_code_match("1099", ["1000-1099"]))

    def test_match_wildcard(self):
        self.assertTrue(self.v.test_postal_code_match("1099", ["10*"]))
        self.assertFalse(self.v.test_postal_code_match("2099", ["10*"]))

    def test_match_wildcard_range(self):
        # 1*-3* covers prefixes 1..3 of length 1
        self.assertTrue(self.v.test_postal_code_match("2500", ["1*-3*"]))
        self.assertFalse(self.v.test_postal_code_match("4500", ["1*-3*"]))

    def test_match_wildcard_range_prefix_too_short_returns_false(self):
        # base length 2 but code shorter than 2 chars
        self.assertFalse(self.v.test_postal_code_match("1", ["10*-50*"]))

    def test_match_first_of_multiple_patterns_short_circuits(self):
        self.assertTrue(self.v.test_postal_code_match("9999", ["1000", "9*"]))

    def test_match_range_alphanumeric_string_comparison(self):
        # non-digit endpoints fall to string comparison branch
        self.assertTrue(self.v.test_postal_code_match("AB12", ["AA00-AZ99"]))

    def test_match_malformed_range_returns_false(self):
        # split on '-' producing != 2 parts is not reachable via _matches (guards),
        # but a value error inside _matches_range yields False
        self.assertFalse(self.v._matches_range("1234", "not-a-real-range-xx"))

    # ============================================================ get_pattern_summary

    def test_pattern_summary_counts_types(self):
        summary = self.v.get_pattern_summary("1234,1000-1099,10*,1*-3*")
        self.assertEqual(summary["total_patterns"], 4)
        self.assertEqual(summary["pattern_types"]["simple"], 1)
        self.assertEqual(summary["pattern_types"]["wildcard"], 1)
        # both range and wildcard-range counted under "range"
        self.assertEqual(summary["pattern_types"]["range"], 2)
        self.assertIn("coverage_estimate", summary)

    def test_pattern_summary_empty(self):
        summary = self.v.get_pattern_summary("")
        self.assertEqual(summary["total_patterns"], 0)
        self.assertEqual(summary["valid_patterns"], [])

    def test_pattern_summary_separates_invalid(self):
        summary = self.v.get_pattern_summary("1234,123")
        self.assertEqual(summary["valid_patterns"], ["1234"])
        self.assertEqual(summary["invalid_patterns"], ["123"])

    # ============================================================ coverage estimate

    def test_coverage_estimate_numeric_range(self):
        cov = self.v._estimate_coverage(["1000-1099"])
        self.assertEqual(cov["range"], 100)  # 1099-1000+1

    def test_coverage_estimate_wildcard(self):
        cov = self.v._estimate_coverage(["10*"])
        # base "10" len 2 -> 10 ** (4-2) = 100
        self.assertEqual(cov["wildcard"], 100)

    def test_coverage_estimate_exact(self):
        cov = self.v._estimate_coverage(["1234"])
        self.assertEqual(cov["exact"], 1)

    def test_coverage_estimate_wildcard_range_numeric(self):
        cov = self.v._estimate_coverage(["1*-3*"])
        # bases 1..3 => 3 bases, codes_per_base = 10 ** (4-1) = 1000 -> 3000
        self.assertEqual(cov["range"], 3000)

    # ============================================================ optimizations

    def test_suggest_optimizations_finds_consecutive_run(self):
        suggestions = self.v.suggest_optimizations("1000,1001,1002,2000")
        self.assertEqual(len(suggestions), 1)
        self.assertIn("1000-1002", suggestions[0])

    def test_suggest_optimizations_ignores_short_runs(self):
        # only 2 consecutive -> below the 3+ threshold
        suggestions = self.v.suggest_optimizations("1000,1001,3000")
        self.assertEqual(suggestions, [])

    def test_suggest_optimizations_empty(self):
        self.assertEqual(self.v.suggest_optimizations(""), [])


if __name__ == "__main__":
    frappe.init(site="test_site_2")
    frappe.connect()
    import unittest

    unittest.main()


class TestPostalCodeValidatorFullCode(VereningingenTestCase):
    """#3918: callers pass the full NL code ("1099AB"); patterns are 4 digits."""

    def setUp(self):
        super().setUp()
        self.v = PostalCodeValidator()

    def _match(self, code, pattern):
        return self.v.test_postal_code_match(code, [pattern])

    def test_full_code_on_range_upper_bound(self):
        self.assertTrue(self._match("1099AB", "1000-1099"))
        self.assertTrue(self._match("1000AA", "1000-1099"))

    def test_full_code_outside_range(self):
        self.assertFalse(self._match("1100AB", "1000-1099"))
        self.assertFalse(self._match("0999AB", "1000-1099"))

    def test_full_code_wildcard(self):
        self.assertTrue(self._match("1050AB", "10*"))
        self.assertFalse(self._match("1150AB", "10*"))

    def test_full_code_with_space_and_lowercase(self):
        self.assertTrue(self._match("3500 AB", "3*"))
        self.assertTrue(self._match("3500 ab", "3500-3500"))
        self.assertFalse(self._match("4500 AB", "3*"))

    def test_full_code_wildcard_range(self):
        self.assertTrue(self._match("9999ZZ", "1*-9*"))
        self.assertTrue(self._match("1000AA", "1*-9*"))
        self.assertFalse(self._match("1000AA", "2*-9*"))

    def test_full_code_plain_patterns(self):
        self.assertTrue(self._match("1234AB", "1234"))
        self.assertFalse(self._match("1235AB", "1234"))
        # an exact full-code pattern still matches, with or without the space
        self.assertTrue(self._match("1234 AB", "1234AB"))
        self.assertFalse(self._match("1234 AC", "1234AB"))

    def test_four_digit_input_unchanged(self):
        self.assertTrue(self._match("1099", "1000-1099"))
        self.assertFalse(self._match("1100", "1000-1099"))

    def test_malformed_and_non_nl_codes_do_not_match_and_do_not_raise(self):
        for code in ("10", "ABCDEF", "1099A", "109AB", "0999AB", "1099 A B", "SW1A 1AA"):
            self.assertFalse(self._match(code, "1000-1099"), code)
        self.assertTrue(self._match("SW1A 1AA", "SW1A 1AA"))
