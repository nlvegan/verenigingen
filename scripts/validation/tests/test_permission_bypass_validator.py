#!/usr/bin/env python3
"""Unit tests for issue #1076: permission_bypass_validator.py's `get_all_python_files()`
(the `--all` full-scan entry point) hardcoded a single `base_path='verenigingen'`
default, so `scripts/` -- a real importable package with permission-bypass usages
of its own -- was never covered by a full scan. Same class as #1069's fix to the
sibling API security validators.

Pure-Python (no bench/site needed). Run with:  python -m pytest this_file.py
or plain:  python scripts/validation/tests/test_permission_bypass_validator.py
"""
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "security" / "permission_bypass_validator.py"
_spec = importlib.util.spec_from_file_location("permission_bypass_validator_1076", _SCRIPT)
pbv = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = pbv
_spec.loader.exec_module(pbv)


class GetAllPythonFilesTest(unittest.TestCase):
    def _tree(self, d):
        root = Path(d)
        (root / "verenigingen").mkdir()
        (root / "scripts").mkdir()
        (root / "verenigingen" / "a.py").write_text("x = 1\n")
        (root / "scripts" / "b.py").write_text("y = 2\n")
        return root

    def test_default_scans_both_roots(self):
        with tempfile.TemporaryDirectory() as d:
            root = self._tree(d)
            import os

            old_cwd = os.getcwd()
            os.chdir(root)
            try:
                files = pbv.get_all_python_files()
            finally:
                os.chdir(old_cwd)
            rels = {str(Path(f)) for f in files}
            self.assertIn(str(Path("verenigingen/a.py")), rels)
            self.assertIn(
                str(Path("scripts/b.py")),
                rels,
                "the default scan must cover scripts/ too, not just verenigingen/",
            )

    def test_a_single_string_argument_still_works(self):
        """Backward compatibility: any external caller passing the old
        single-root positional string must keep working exactly as before."""
        with tempfile.TemporaryDirectory() as d:
            root = self._tree(d)
            import os

            old_cwd = os.getcwd()
            os.chdir(root)
            try:
                files = pbv.get_all_python_files("verenigingen")
            finally:
                os.chdir(old_cwd)
            rels = {str(Path(f)) for f in files}
            self.assertIn(str(Path("verenigingen/a.py")), rels)
            self.assertNotIn(str(Path("scripts/b.py")), rels)


class NoScanRootsFoundTest(unittest.TestCase):
    """#1078's fail-open regression, applied here: `--all` finding NEITHER
    scan root must hard-fail, not silently report the same "0 issues" success
    a genuinely clean full scan would."""

    def test_all_flag_exits_non_zero_when_neither_root_exists(self):
        with tempfile.TemporaryDirectory() as d:
            proc = subprocess.run(
                [sys.executable, str(_SCRIPT), "--all"],
                cwd=d,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(
                0,
                proc.returncode,
                f"a run that finds no scan root must exit non-zero. "
                f"Output:\n{proc.stdout}{proc.stderr}",
            )


class JustificationWindowAndVariablePassthroughTest(unittest.TestCase):
    """#971: (B) a justification 7 lines above a bypass counted as absent (window
    of 5); (A) `save(ignore_permissions=<variable>)` was never detected."""

    def _scan_bypass(self, source):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "services" / "svc971.py"
            path.parent.mkdir()
            path.write_text(source)
            return pbv.find_permission_bypasses(str(path))

    def test_justification_seven_lines_above_counts(self):
        src = "# Security: reviewed, caller is trusted\n" + "x = 1\n" * 6 + "doc.flags.ignore_permissions = True\n"
        (finding,) = self._scan_bypass(src)
        self.assertEqual(8, finding.line_number)
        self.assertTrue(finding.has_justification)

    def test_justification_far_outside_window_does_not_count(self):
        gap = 12  # clearly beyond the 10-line window; docstring scan is not involved
        src = "# Security: reviewed\n" + "x = 1\n" * gap + "doc.save(ignore_permissions=True)\n"
        (finding,) = self._scan_bypass(src)
        self.assertFalse(finding.has_justification)

    def test_justification_exactly_ten_lines_above_counts(self):
        src = "# Security: reviewed\n" + "x = 1\n" * 9 + "doc.save(ignore_permissions=True)\n"
        (finding,) = self._scan_bypass(src)
        self.assertEqual(11, finding.line_number)  # comment on line 1 = 10 lines above
        self.assertTrue(finding.has_justification)

    def test_justification_eleven_lines_above_does_not_count(self):
        src = "# Security: reviewed\n" + "x = 1\n" * 10 + "doc.save(ignore_permissions=True)\n"
        (finding,) = self._scan_bypass(src)
        self.assertEqual(12, finding.line_number)  # comment on line 1 = 11 lines above
        self.assertFalse(finding.has_justification)

    def test_literal_true_without_justification_still_flagged(self):
        (finding,) = self._scan_bypass("doc.save(ignore_permissions=True)\n")
        self.assertFalse(finding.has_justification)
        self.assertEqual(pbv.RiskLevel.HIGH, finding.risk_level)

    def test_variable_passthrough_is_detected(self):
        (finding,) = self._scan_bypass("def f(ignore_permissions=False):\n    doc.save(ignore_permissions=ignore_permissions)\n")
        self.assertEqual(2, finding.line_number)
        self.assertFalse(finding.has_justification)

    def test_call_result_passthrough_is_detected_and_can_be_justified(self):
        src = "# Security: True only inside an authorised follow-on\ndoc.insert(ignore_permissions=helper())\n"
        (finding,) = self._scan_bypass(src)
        self.assertTrue(finding.has_justification)

    def test_multiline_call_reports_the_keyword_line(self):
        (finding,) = self._scan_bypass("doc.save(\n    ignore_permissions=flag,\n)\n")
        self.assertEqual(2, finding.line_number)

    def test_literal_false_none_and_defaults_are_not_findings(self):
        src = (
            "def f(ignore_permissions=False):\n"
            "    doc.save(ignore_permissions=False)\n"
            "    doc.insert(ignore_permissions=None)\n"
            "    if ignore_permissions == flag:\n        pass\n"
        )
        self.assertEqual([], self._scan_bypass(src))

    def test_literal_true_is_reported_once(self):
        self.assertEqual(1, len(self._scan_bypass("doc.save(ignore_permissions=True)\n")))


class UnpackedDictBypassTest(unittest.TestCase):
    """#3532: `f(**{"ignore_permissions": True})` and `kw = {...}; f(**kw)` have no
    `ignore_permissions=` keyword, so neither the regex nor the keyword AST pass saw them.

    Scope under test: a dict literal / `dict(...)` in the call, or a local name bound to
    one (same or enclosing scope), or a name given the key by subscript assignment."""

    def _scan_unpacked_3532(self, source):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "services" / "svc3532.py"
            path.parent.mkdir()
            path.write_text(source)
            return pbv.find_permission_bypasses(str(path))

    def test_inline_dict_literal_unpack_is_detected(self):
        (finding,) = self._scan_unpacked_3532('doc.save(**{"ignore_permissions": True})\n')
        self.assertEqual(1, finding.line_number)
        self.assertFalse(finding.has_justification)

    def test_local_name_bound_to_dict_literal_is_detected_at_the_call(self):
        src = 'def f(doc):\n    kw = {"ignore_permissions": True}\n    doc.insert(**kw)\n'
        (finding,) = self._scan_unpacked_3532(src)
        self.assertEqual(3, finding.line_number)

    def test_name_bound_to_dict_call_is_detected(self):
        src = 'def f(doc):\n    kw = dict(ignore_permissions=True)\n    doc.insert(**kw)\n'
        self.assertIn(3, [x.line_number for x in self._scan_unpacked_3532(src)])

    def test_inline_dict_call_unpack_is_detected(self):
        (finding,) = self._scan_unpacked_3532("doc.save(**dict(ignore_permissions=True))\n")
        self.assertEqual(1, finding.line_number)

    def test_subscript_assignment_is_detected(self):
        src = 'def f(doc):\n    kw = {}\n    kw["ignore_permissions"] = True\n    doc.save(**kw)\n'
        (finding,) = self._scan_unpacked_3532(src)
        self.assertEqual(4, finding.line_number)

    def test_module_level_name_used_inside_function_is_detected(self):
        src = 'KW = {"ignore_permissions": True}\n\n\ndef f(doc):\n    doc.save(**KW)\n'
        (finding,) = self._scan_unpacked_3532(src)
        self.assertEqual(5, finding.line_number)

    def test_non_constant_value_is_detected_like_the_keyword_form(self):
        src = 'def f(doc, flag):\n    doc.save(**{"ignore_permissions": flag})\n'
        (finding,) = self._scan_unpacked_3532(src)
        self.assertEqual(2, finding.line_number)

    def test_justification_comment_covers_an_unpacked_bypass(self):
        src = '# Security: caller is authorised above\ndoc.save(**{"ignore_permissions": True})\n'
        (finding,) = self._scan_unpacked_3532(src)
        self.assertTrue(finding.has_justification)

    def test_false_and_none_dict_values_are_not_findings(self):
        src = (
            "def f(doc):\n"
            '    doc.save(**{"ignore_permissions": False})\n'
            '    kw = {"ignore_permissions": None}\n'
            "    doc.insert(**kw)\n"
            '    doc.insert(**dict(ignore_permissions=False))\n'
        )
        self.assertEqual([], self._scan_unpacked_3532(src))

    def test_control_unrelated_kwargs_dict_is_not_a_finding(self):
        """The bypass dict exists in the file, so a detector that flags any `**name`
        (or any name in the file) would fire on the innocent call."""
        src = (
            "def f(doc):\n"
            '    bad = {"ignore_permissions": True}\n'
            '    ok = {"ignore_version": True}\n'
            "    doc.insert(**ok)\n"
        )
        findings = self._scan_unpacked_3532(src)
        self.assertNotIn(4, [x.line_number for x in findings])

    def test_name_bound_in_a_sibling_function_does_not_leak(self):
        src = (
            "def a(doc):\n"
            '    kw = {"ignore_permissions": True}\n'
            "    return kw\n"
            "\n"
            "def b(doc, kw):\n"
            "    doc.save(**kw)\n"
        )
        self.assertNotIn(6, [x.line_number for x in self._scan_unpacked_3532(src)])

    def test_unpacked_dict_reported_once(self):
        findings = self._scan_unpacked_3532('doc.save(**{"ignore_permissions": True})\n')
        self.assertEqual(1, len(findings))


class StringLiteralBypassTest(unittest.TestCase):
    """A bypass named inside a string literal (docstring, code template) is not executed."""

    def _scan_str(self, source):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "services" / "str_literal.py"
            path.parent.mkdir()
            path.write_text(source)
            return pbv.find_permission_bypasses(str(path))

    def test_triple_quoted_template_is_not_a_finding(self):
        src = 'T = """\n    doc.save(ignore_permissions=True)\n"""\n'
        self.assertEqual([], self._scan_str(src))

    def test_docstring_and_single_line_string_are_not_findings(self):
        src = 'def f():\n    """Never call doc.save(ignore_permissions=True) here."""\n    x = "doc.save(ignore_permissions=True)"\n'
        self.assertEqual([], self._scan_str(src))

    def test_control_same_text_as_real_code_is_a_finding(self):
        src = 'T = """x"""\ndoc.save(ignore_permissions=True)\n'
        (finding,) = self._scan_str(src)
        self.assertEqual(2, finding.line_number)

    def test_control_code_after_a_string_on_the_same_line_is_a_finding(self):
        src = 'x = "a"; doc.save(ignore_permissions=True)\n'
        self.assertEqual(1, len(self._scan_str(src)))

    def test_control_real_bypass_inside_fstring_call_after_template_is_found(self):
        src = 'T = """\nignore_permissions=True\n"""\ndoc.insert(ignore_permissions=True)\n'
        (finding,) = self._scan_str(src)
        self.assertEqual(4, finding.line_number)

    def _scan_api_str(self, source):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "verenigingen" / "api" / "str_then_real.py"
            path.parent.mkdir(parents=True)
            path.write_text(source)
            return pbv.find_permission_bypasses(str(path))

    def test_real_bypass_after_a_string_mention_on_the_same_line_is_high(self):
        src = 'msg = "pass ignore_permissions=True"; doc.save(ignore_permissions=True)\n'
        (finding,) = self._scan_api_str(src)
        self.assertEqual(pbv.RiskLevel.HIGH, finding.risk_level)
        self.assertFalse(finding.has_justification)

    def test_real_bypass_after_adjacent_concatenated_string_is_high(self):
        src = 's = "a" "ignore_permissions=True"; doc.insert(ignore_permissions=True)\n'
        (finding,) = self._scan_api_str(src)
        self.assertEqual(pbv.RiskLevel.HIGH, finding.risk_level)

    def test_variable_bypass_on_a_line_that_also_names_the_text_in_a_string(self):
        # the only regex match is inside the string, so only the variable-line
        # guard keeps this real (caller-controlled) bypass reported
        src = 'flag = True\ndoc.save(ignore_permissions=flag, note="ignore_permissions=True")\n'
        (finding,) = self._scan_api_str(src)
        self.assertEqual(2, finding.line_number)

    def test_unparseable_file_keeps_the_text_scan(self):
        self.assertEqual(1, len(self._scan_str("def f(:\n    doc.save(ignore_permissions=True)\n")))


class ScriptsWhitelistedEndpointTierTest(unittest.TestCase):
    """#3388: scripts/ paths match no HIGH pattern, so a bypass inside a
    @frappe.whitelist() function there was MEDIUM (comment-only; exit 1 needs HIGH).
    A bare scripts/ module is not HTTP-dispatchable; HIGH is a conservative tier
    because a verenigingen/ wrapper can expose such a function."""

    WHITELISTED = "@frappe.whitelist()\ndef ep():\n    doc.save(ignore_permissions=True)\n"
    PLAIN = "def helper():\n    doc.save(ignore_permissions=True)\n"

    def _scan_3388(self, rel, source):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / rel
            path.parent.mkdir(parents=True)
            path.write_text(source)
            return pbv.find_permission_bypasses(str(path))

    def test_whitelisted_endpoint_under_scripts_is_high_and_exits_1(self):
        (finding,) = self._scan_3388("scripts/ops/ep.py", self.WHITELISTED)
        self.assertEqual(pbv.RiskLevel.HIGH, finding.risk_level)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "scripts" / "ops" / "ep.py"
            path.parent.mkdir(parents=True)
            path.write_text(self.WHITELISTED)
            proc = subprocess.run([sys.executable, str(_SCRIPT), str(path)], capture_output=True, text=True)
        self.assertEqual(1, proc.returncode, proc.stdout)

    def test_called_bare_and_stacked_forms_are_detected(self):
        for src in (
            "@frappe.whitelist(allow_guest=True)\ndef ep():\n    doc.save(ignore_permissions=True)\n",
            "from frappe import whitelist\n@whitelist()\ndef ep():\n    doc.save(ignore_permissions=True)\n",
            "@frappe.whitelist()\n@critical_api()\ndef ep():\n    doc.save(ignore_permissions=True)\n",
        ):
            (finding,) = self._scan_3388("scripts/ops/ep.py", src)
            self.assertEqual(pbv.RiskLevel.HIGH, finding.risk_level, src)

    def test_justified_whitelisted_endpoint_passes(self):
        src = "@frappe.whitelist()\ndef ep():\n    # Security: admin-only\n    doc.save(ignore_permissions=True)\n"
        (finding,) = self._scan_3388("scripts/ops/ep.py", src)
        self.assertTrue(finding.has_justification)

    def test_control_scripts_file_without_whitelist_stays_medium(self):
        (finding,) = self._scan_3388("scripts/ops/helper.py", self.PLAIN)
        self.assertEqual(pbv.RiskLevel.MEDIUM, finding.risk_level)

    def test_control_whitelist_only_in_a_comment_or_string_stays_medium(self):
        src = '# @frappe.whitelist()\nX = "@frappe.whitelist()"\n' + self.PLAIN
        (finding,) = self._scan_3388("scripts/ops/helper.py", src)
        self.assertEqual(pbv.RiskLevel.MEDIUM, finding.risk_level)

    def test_control_whitelisted_endpoint_in_a_test_path_stays_low(self):
        (finding,) = self._scan_3388("scripts/testing/test_ep.py", self.WHITELISTED)
        self.assertEqual(pbv.RiskLevel.LOW, finding.risk_level)

    def test_control_non_scripts_unclassified_path_is_unchanged(self):
        (finding,) = self._scan_3388("tools/ep.py", self.WHITELISTED)
        self.assertEqual(pbv.RiskLevel.MEDIUM, finding.risk_level)

    def test_unparseable_scripts_file_with_whitelist_text_is_still_high(self):
        (finding,) = self._scan_3388(
            "scripts/ops/ep.py", "@frappe.whitelist()\ndef ep(:\n    doc.save(ignore_permissions=True)\n"
        )
        self.assertEqual(pbv.RiskLevel.HIGH, finding.risk_level)

    def test_the_real_scripts_tree_has_no_unjustified_high(self):
        root = Path(__file__).resolve().parents[3]
        bad = [
            f"{f.file_path}:{f.line_number}"
            for p in (root / "scripts").rglob("*.py")
            for f in pbv.find_permission_bypasses(str(p))
            if f.risk_level == pbv.RiskLevel.HIGH and not f.has_justification
        ]
        self.assertEqual([], bad)


if __name__ == "__main__":
    unittest.main()
