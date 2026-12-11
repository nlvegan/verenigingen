#!/usr/bin/env python3
"""Unit tests for scripts/validation/guarded_assert_validator.py (#4202 ratchet).

Pure Python, no bench/site. Each case is a source snippet fed to scan_source_ga4202().
For each of the three shapes: a positive, the earlier-assert negative, the marker with a
reason (exempt), and the marker with an empty reason (a violation).
"""
import ast
import contextlib
import importlib.util
import io
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

_MOD_PATH = Path(__file__).resolve().parents[1] / "guarded_assert_validator.py"
_spec = importlib.util.spec_from_file_location("guarded_assert_validator", _MOD_PATH)
gav = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gav
_spec.loader.exec_module(gav)


def scan_source_ga4202(src: str):
    """(findings, bad_markers) for a snippet; refuses a snippet that does not parse,
    because a typo would satisfy every negative assertion for the wrong reason."""
    ast.parse(src)
    return gav.scan_source(src)


def _shapes_ga4202(src: str):
    findings, _bad = scan_source_ga4202(src)
    return [f.shape for f in findings]


SHAPE1 = """
import unittest

class T(unittest.TestCase):
    def test_a(self):
        rows = lookup()
        if rows:
            self.assertEqual(len(rows), 2)
"""

SHAPE2 = """
class T:
    def test_a(self):
        rows = lookup()
        if rows:
            self.assertEqual(len(rows), 2)
        else:
            print("skipping")
"""

SHAPE3 = """
class T:
    def test_a(self):
        try:
            self.assertEqual(compute(), 2)
        except Exception:
            pass
"""


class ShapeOneTests(unittest.TestCase):
    def test_positive(self):
        self.assertEqual(_shapes_ga4202(SHAPE1), [1])

    def test_qualname_and_line(self):
        findings, _ = scan_source_ga4202(SHAPE1)
        self.assertEqual(findings[0].qualname, "T.test_a")
        self.assertEqual(findings[0].lineno, 7)

    def test_earlier_assert_on_guarded_value_is_exempt(self):
        for early in (
            "self.assertTrue(rows)",
            "self.assertIsNotNone(rows)",
            "self.assertGreater(len(rows), 0)",
        ):
            src = SHAPE1.replace("        if rows:", f"        {early}\n        if rows:")
            with self.subTest(early=early):
                self.assertEqual(_shapes_ga4202(src), [])

    def test_earlier_assert_on_other_name_does_not_exempt(self):
        src = SHAPE1.replace("        if rows:", "        self.assertTrue(other)\n        if rows:")
        self.assertEqual(_shapes_ga4202(src), [1])

    def test_earlier_assert_inside_a_branch_does_not_exempt(self):
        src = SHAPE1.replace(
            "        if rows:",
            "        if flag():\n            self.assertTrue(rows)\n        if rows:",
        )
        self.assertEqual(_shapes_ga4202(src), [1])

    def test_assert_after_the_if_does_not_exempt(self):
        src = SHAPE1 + "        self.assertTrue(rows)\n"
        self.assertEqual(_shapes_ga4202(src), [1])

    def test_marker_with_reason_is_exempt(self):
        src = SHAPE1.replace("if rows:", "if rows:  # 4202-ok: optional seed row")
        self.assertEqual(scan_source_ga4202(src), ([], []))

    def test_marker_with_empty_reason_is_a_violation(self):
        for tail in ("# 4202-ok:", "# 4202-ok:   ", "# 4202-ok"):
            src = SHAPE1.replace("if rows:", f"if rows:  {tail}")
            with self.subTest(tail=tail):
                findings, bad = scan_source_ga4202(src)
                self.assertEqual(findings, [])
                self.assertEqual([b.lineno for b in bad], [7])

    def test_guard_forms(self):
        for guard in ("rows is not None", "rows.items", "rows and rows.items", "len(rows) > 0", "len(rows) >= 1"):
            src = SHAPE1.replace("if rows:", f"if {guard}:")
            with self.subTest(guard=guard):
                self.assertEqual(_shapes_ga4202(src), [1])

    def test_value_branch_comparison_is_not_a_presence_guard(self):
        for guard in ('rows == "Failed"', "rows.status == 'x'", "len(rows) == 2"):
            src = SHAPE1.replace("if rows:", f"if {guard}:")
            with self.subTest(guard=guard):
                self.assertEqual(_shapes_ga4202(src), [])

    def test_name_not_bound_from_a_call_is_not_flagged(self):
        src = SHAPE1.replace("rows = lookup()", "rows = [1, 2]")
        self.assertEqual(_shapes_ga4202(src), [])

    def test_if_without_asserts_is_not_flagged(self):
        src = SHAPE1.replace("self.assertEqual(len(rows), 2)", "cleanup(rows)")
        self.assertEqual(_shapes_ga4202(src), [])

    def test_non_test_function_is_not_flagged(self):
        self.assertEqual(_shapes_ga4202(SHAPE1.replace("test_a", "helper_a")), [])

    def test_else_that_asserts_is_not_flagged(self):
        src = SHAPE2.replace('print("skipping")', "self.fail('no rows')")
        self.assertEqual(_shapes_ga4202(src), [])


class ShapeTwoTests(unittest.TestCase):
    def test_positive_print_else(self):
        self.assertEqual(_shapes_ga4202(SHAPE2), [2])

    def test_pass_continue_and_logger_else(self):
        for body in ("pass", "log.info('x')", "frappe.logger().info('x')", "get_harness_logger('x').warning('y')"):
            src = SHAPE2.replace('print("skipping")', body)
            with self.subTest(body=body):
                self.assertEqual(_shapes_ga4202(src), [2])

    def test_continue_else_inside_loop(self):
        src = """
class T:
    def test_a(self):
        for n in names():
            doc = load(n)
            if doc:
                self.assertTrue(doc.ok)
            else:
                continue
"""
        self.assertEqual(_shapes_ga4202(src), [2])

    def test_skiptest_else_is_not_benign(self):
        src = SHAPE2.replace('print("skipping")', "self.skipTest('no rows')")
        self.assertEqual(_shapes_ga4202(src), [])

    def test_earlier_assert_is_exempt(self):
        src = SHAPE2.replace("        if rows:", "        self.assertIsNotNone(rows)\n        if rows:")
        self.assertEqual(_shapes_ga4202(src), [])

    def test_marker_with_reason_is_exempt(self):
        src = SHAPE2.replace("if rows:", "if rows:  # 4202-ok: seed is optional by design")
        self.assertEqual(scan_source_ga4202(src), ([], []))

    def test_marker_with_empty_reason_is_a_violation(self):
        src = SHAPE2.replace("if rows:", "if rows:  # 4202-ok:")
        findings, bad = scan_source_ga4202(src)
        self.assertEqual(findings, [])
        self.assertEqual([b.lineno for b in bad], [5])


class ShapeThreeTests(unittest.TestCase):
    def test_positive_except_exception_pass(self):
        self.assertEqual(_shapes_ga4202(SHAPE3), [3])

    def test_bare_except_and_print(self):
        for handler in ("except:\n            pass", "except Exception as e:\n            print(e)"):
            src = SHAPE3.replace("except Exception:\n            pass", handler)
            with self.subTest(handler=handler):
                self.assertEqual(_shapes_ga4202(src), [3])

    def test_handler_that_reraises_is_not_flagged(self):
        src = SHAPE3.replace("pass", "raise")
        self.assertEqual(_shapes_ga4202(src), [])

    def test_narrow_exception_is_not_flagged(self):
        self.assertEqual(_shapes_ga4202(SHAPE3.replace("except Exception:", "except KeyError:")), [])

    def test_try_without_asserts_is_not_flagged(self):
        self.assertEqual(_shapes_ga4202(SHAPE3.replace("self.assertEqual(compute(), 2)", "compute()")), [])

    def test_tuple_handler_containing_exception_counts(self):
        src = SHAPE3.replace("except Exception:", "except (ValueError, Exception):")
        self.assertEqual(_shapes_ga4202(src), [3])

    def test_except_assertionerror_pass_is_flagged(self):
        # the handler that names exactly the exception the asserts raise
        for exc in ("AssertionError", "(KeyError, AssertionError)"):
            src = SHAPE3.replace("except Exception:", f"except {exc}:")
            with self.subTest(exc=exc):
                self.assertEqual(_shapes_ga4202(src), [3])

    def test_marker_with_reason_is_exempt(self):
        src = SHAPE3.replace("try:", "try:  # 4202-ok: best-effort probe")
        self.assertEqual(scan_source_ga4202(src), ([], []))

    def test_marker_with_empty_reason_is_a_violation(self):
        src = SHAPE3.replace("try:", "try:  # 4202-ok:")
        findings, bad = scan_source_ga4202(src)
        self.assertEqual(findings, [])
        self.assertEqual([b.lineno for b in bad], [4])


class RatchetTests(unittest.TestCase):
    def test_new_findings_only_counts_growth(self):
        counts = Counter({"a::T.f": 2, "b::T.g": 1})
        self.assertEqual(gav.new_findings(counts, {"a::T.f": 2, "b::T.g": 3}), {})
        self.assertEqual(gav.new_findings(counts, {"a::T.f": 1}), {"a::T.f": 2, "b::T.g": 1})

    def test_main_fails_on_new_site_passes_on_baselined_and_flags_empty_marker(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "test_x.py").write_text(SHAPE1)
            base = root / "baseline.txt"
            self.assertEqual(self._run_main_ga4202(["--baseline", str(base), str(root)]), 1)
            self.assertEqual(self._run_main_ga4202(["--baseline", str(base), "--update-baseline", "--root", str(root)]), 0)
            self.assertEqual(self._run_main_ga4202(["--baseline", str(base), str(root)]), 0)
            (root / "test_x.py").write_text(SHAPE1 + SHAPE1.replace("class T", "class U"))
            self.assertEqual(self._run_main_ga4202(["--baseline", str(base), str(root)]), 1)
            (root / "test_x.py").write_text(SHAPE1.replace("if rows:", "if rows:  # 4202-ok:"))
            self.assertEqual(self._run_main_ga4202(["--baseline", str(base), str(root)]), 1)

    @staticmethod
    def _run_main_ga4202(argv):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return gav.main(["guarded_assert_validator.py", *argv])


class GuardSubjectTests(unittest.TestCase):
    """S2: the proving assert must cover the guard expression, not just its root name."""

    def _with_early(self, early, guard):
        return SHAPE1.replace("        if rows:", f"        {early}\n        if {guard}:")

    def test_assert_on_root_does_not_prove_an_attribute_guard(self):
        src = self._with_early("self.assertIsNotNone(rows)", "rows.success")
        self.assertEqual(_shapes_ga4202(src), [1])

    def test_assert_on_the_same_attribute_chain_proves_it(self):
        for early in ("self.assertTrue(rows.success)", "self.assertIsNotNone(rows.success)", "assert rows.success"):
            with self.subTest(early=early):
                self.assertEqual(_shapes_ga4202(self._with_early(early, "rows.success")), [])

    def test_assert_on_a_different_attribute_does_not_prove(self):
        src = self._with_early("self.assertTrue(rows.other)", "rows.success")
        self.assertEqual(_shapes_ga4202(src), [1])

    def test_root_assert_proves_a_len_guard_on_the_same_value(self):
        self.assertEqual(_shapes_ga4202(self._with_early("self.assertTrue(rows)", "len(rows) > 0")), [])

    def test_every_conjunct_must_be_proven(self):
        src = self._with_early("self.assertTrue(rows)", "rows and rows.items")
        self.assertEqual(_shapes_ga4202(src), [1])

    def test_assertnotequal_is_not_a_presence_proof(self):
        src = self._with_early("self.assertNotEqual(rows, 0)", "rows")
        self.assertEqual(_shapes_ga4202(src), [1])


class SurvivingMutantTests(unittest.TestCase):
    """S3: tests aimed at three mutants the first review showed surviving."""

    def test_m1_name_bound_from_a_call_only_after_the_if_is_not_flagged(self):
        src = SHAPE1.replace("        rows = lookup()\n", "").replace(
            "            self.assertEqual(len(rows), 2)\n",
            "            self.assertEqual(len(rows), 2)\n        rows = lookup()\n",
        )
        self.assertLess(src.index("if rows"), src.index("rows = lookup()"))
        self.assertEqual(_shapes_ga4202(src), [])

    def test_m3_comparison_against_other_constants_is_not_a_presence_guard(self):
        for guard in ("len(rows) > 5", "len(rows) >= 2", "len(rows) > 1", "len(rows) < 3", "rows > 0.5"):
            src = SHAPE1.replace("if rows:", f"if {guard}:")
            with self.subTest(guard=guard):
                self.assertEqual(_shapes_ga4202(src), [])

    def test_m4_arbitrary_bare_call_in_else_is_not_benign(self):
        for body in ("abort_test()", "cleanup(rows)", "raise_failure('x')"):
            src = SHAPE2.replace('print("skipping")', body)
            with self.subTest(body=body):
                self.assertEqual(_shapes_ga4202(src), [])

    def test_m4_control_bare_log_named_call_is_benign(self):
        src = SHAPE2.replace('print("skipping")', "log_skip('x')")
        self.assertEqual(_shapes_ga4202(src), [2])


class MultiLineGuardMarkerTests(unittest.TestCase):
    SRC = SHAPE1.replace(
        "        if rows:\n", "        if (rows and\n                rows.items):{tail}\n"
    )

    def test_marker_on_a_continuation_line_exempts(self):
        src = self.SRC.replace("{tail}", "  # 4202-ok: items optional by design")
        self.assertEqual(scan_source_ga4202(src), ([], []))

    def test_empty_marker_on_a_continuation_line_is_a_violation(self):
        findings, bad = scan_source_ga4202(self.SRC.replace("{tail}", "  # 4202-ok:"))
        self.assertEqual((findings, [b.lineno for b in bad]), ([], [8]))

    def test_unmarked_multiline_guard_is_flagged_at_the_if_line(self):
        findings, _ = scan_source_ga4202(self.SRC.replace("{tail}", ""))
        self.assertEqual([(f.lineno, f.shape) for f in findings], [(7, 1)])


class GrowthAndMarkerGateTests(unittest.TestCase):
    """S4/S5: per-key growth and new-marker checks used by CI."""

    def test_new_key_fails_even_when_the_total_shrinks(self):
        base = {"a::T.f": 3}
        head = {"b::T.g": 1}
        self.assertEqual(len(gav.growth_problems(base, head)), 1)

    def test_raised_count_fails_and_equal_or_lower_passes(self):
        self.assertEqual(len(gav.growth_problems({"a::T.f": 1}, {"a::T.f": 2})), 1)
        self.assertEqual(gav.growth_problems({"a::T.f": 2}, {"a::T.f": 2}), [])
        self.assertEqual(gav.growth_problems({"a::T.f": 2}, {"a::T.f": 1}), [])

    def _diff(self, added):
        return (
            "--- a/verenigingen/tests/test_x.py\n+++ b/verenigingen/tests/test_x.py\n"
            "@@ -1,2 +1,3 @@\n ctx\n" + "".join(f"+{line}\n" for line in added)
        )

    def test_added_marker_with_a_real_reason_passes(self):
        diff = self._diff(["        if rows:  # 4202-ok: rows are optional seed data"])
        self.assertEqual(gav.added_marker_problems(diff), [])

    def test_added_marker_with_a_trivial_reason_fails(self):
        for reason in ("-", "n/a", "todo", "x", "..."):
            diff = self._diff([f"        if rows:  # 4202-ok: {reason}"])
            with self.subTest(reason=reason):
                self.assertEqual(len(gav.added_marker_problems(diff)), 1)

    def test_removed_marker_and_other_files_are_ignored(self):
        diff = self._diff([]).replace(" ctx\n", "-        if rows:  # 4202-ok: -\n ctx\n")
        self.assertEqual(gav.added_marker_problems(diff), [])
        other = self._diff(["x  # 4202-ok: -"]).replace("verenigingen/tests/", "docs/")
        self.assertEqual(gav.added_marker_problems(other), [])


if __name__ == "__main__":
    unittest.main()
