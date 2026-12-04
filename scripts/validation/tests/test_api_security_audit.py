#!/usr/bin/env python3
"""Tests for scripts/validation/api_security_audit.py (#1096).

ci.yml's api-security-audit used to match ``line.startswith('@frappe.whitelist')``,
which counted decorator-shaped text inside a string literal as an endpoint.
``_old_inline_decorator_lines`` reproduces that heuristic so the red is shown
against the real old logic, not a paraphrase.
"""
import importlib.util
import os
import sys
import textwrap
import unittest
from pathlib import Path

_MOD_PATH = Path(__file__).resolve().parents[1] / "api_security_audit.py"
_spec = importlib.util.spec_from_file_location("api_security_audit", _MOD_PATH)
audit = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = audit
_spec.loader.exec_module(audit)

_CI = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "ci.yml"

# optimize_payment_dashboard.py shape: the decorator text lives in a string used
# to rewrite another file.
_REWRITER_SOURCE = textwrap.dedent(
    '''
    content = content.replace(
        "@frappe.whitelist()\\ndef get_dashboard_data(",
        """@cache_with_ttl(ttl=300)
    @handle_api_errors
    @frappe.whitelist()
    def get_dashboard_data("""
    )
    '''
)


def _old_inline_decorator_lines(source):
    """The heuristic ci.yml used before #1096."""
    return [i + 1 for i, line in enumerate(source.split("\n")) if line.strip().startswith("@frappe.whitelist")]


class TestStringLiteralIsNotAnEndpoint(unittest.TestCase):
    def test_old_heuristic_flags_the_rewriter_shape(self):
        # Red evidence: the old logic does produce a finding here.
        self.assertTrue(_old_inline_decorator_lines(_REWRITER_SOURCE))

    def test_ast_audit_finds_no_endpoint_in_the_rewriter_shape(self):
        self.assertEqual(audit.find_api_endpoints(_REWRITER_SOURCE), [])

    def test_docstring_and_comment_mentions_are_not_endpoints(self):
        source = textwrap.dedent(
            '''
            def helper():
                """Usage:

                @frappe.whitelist()
                def example(): ...
                """
                # @frappe.whitelist()
            '''
        )
        self.assertEqual(audit.find_api_endpoints(source), [])


class TestRealEndpointsAreStillFound(unittest.TestCase):
    def _names(self, source):
        return [e[0] for e in audit.find_api_endpoints(textwrap.dedent(source))]

    def test_plain_decorator(self):
        self.assertEqual(self._names("@frappe.whitelist()\ndef a():\n    pass\n"), ["a"])

    def test_allow_guest_decorator(self):
        self.assertEqual(self._names("@frappe.whitelist(allow_guest=True)\ndef g():\n    pass\n"), ["g"])

    def test_bare_attribute_decorator(self):
        self.assertEqual(self._names("@frappe.whitelist\ndef b():\n    pass\n"), ["b"])

    def test_async_function(self):
        self.assertEqual(self._names("@frappe.whitelist()\nasync def c():\n    pass\n"), ["c"])

    def test_stacked_under_another_decorator_is_found_and_unprotected(self):
        found = audit.find_api_endpoints("@some_wrapper\n@frappe.whitelist()\ndef s():\n    pass\n")
        self.assertEqual([(e[0], e[2]) for e in found], [("s", False)])

    def test_security_decorator_stacked_either_side_marks_protected(self):
        above = "@critical_api()\n@frappe.whitelist()\ndef p():\n    pass\n"
        below = "@frappe.whitelist()\n@critical_api()\ndef q():\n    pass\n"
        self.assertEqual([e[2] for e in audit.find_api_endpoints(above)], [True])
        self.assertEqual([e[2] for e in audit.find_api_endpoints(below)], [True])

    def test_security_text_in_a_string_does_not_protect(self):
        source = '@frappe.whitelist()\ndef r():\n    return "@critical_api"\n'
        self.assertEqual([e[2] for e in audit.find_api_endpoints(source)], [False])

    def test_method_with_self_is_flagged_as_method(self):
        source = "class D:\n    @frappe.whitelist()\n    def m(self):\n        pass\n"
        self.assertEqual([e[3] for e in audit.find_api_endpoints(source)], [True])

    def test_a_whitelist_that_is_not_frappes_is_not_an_endpoint(self):
        # Review nit: "any X.whitelist" and "whitelist anywhere" mutants survived.
        source = "@other.whitelist()\ndef o():\n    pass\n\n@cache_whitelist()\ndef w():\n    pass\n"
        self.assertEqual(self._names(source), [])


class TestUnreadableHighRiskFileFailsClosed(unittest.TestCase):
    """Review nit: the fail-closed claim had no test, and a NUL byte raised ValueError."""

    def _audit_tree(self, filename, payload):
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as root:
            (Path(root) / filename).write_bytes(payload)
            with mock.patch.object(audit, "SCAN_ROOTS", [root]):
                return [Path(p).name for p, _name in audit.find_unprotected_high_risk()]

    def test_unparseable_high_risk_file_is_reported(self):
        self.assertEqual(self._audit_tree("payment_x.py", b"def (:\n"), ["payment_x.py"])

    def test_nul_byte_high_risk_file_is_reported_not_a_crash(self):
        self.assertEqual(self._audit_tree("payment_y.py", b"x = 1\x00\n"), ["payment_y.py"])

    def test_control_parseable_protected_file_is_not_reported(self):
        src = b"@critical_api()\n@frappe.whitelist()\ndef p():\n    pass\n"
        self.assertEqual(self._audit_tree("payment_z.py", src), [])


class TestScanScopeIsPathComponentsNotSubstrings(unittest.TestCase):
    """#3334: the walk skipped every __init__.py and any path containing 'test'."""

    _UNPROTECTED = "@frappe.whitelist()\ndef exposed():\n    pass\n"

    def _scan_scope_tree_3334(self, relpaths):
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as root:
            for rel in relpaths:
                f = Path(root) / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(self._UNPROTECTED)
            with mock.patch.object(audit, "SCAN_ROOTS", [root]):
                scanned = sorted(os.path.relpath(p, root) for p in audit.iter_audit_scan_files())
                flagged = sorted(os.path.relpath(p, root) for p, _n in audit.find_unprotected_high_risk())
        return scanned, flagged

    def test_package_init_is_scanned_and_flagged(self):
        rel = os.path.join("payment_pkg", "__init__.py")
        scanned, flagged = self._scan_scope_tree_3334([rel])
        self.assertEqual(scanned, [rel])
        self.assertEqual(flagged, [rel])

    def test_dir_named_testing_is_scanned_and_flagged(self):
        rel = os.path.join("testing", "payment_tools.py")
        scanned, flagged = self._scan_scope_tree_3334([rel])
        self.assertEqual(scanned, [rel])
        self.assertEqual(flagged, [rel])

    def test_other_test_substring_dirs_are_scanned(self):
        rels = [os.path.join(d, "x.py") for d in ("latest", "contest", "attestation")]
        scanned, _flagged = self._scan_scope_tree_3334(rels)
        self.assertEqual(scanned, sorted(rels))

    def test_control_dirs_named_tests_and_test_are_still_skipped(self):
        skipped = [
            os.path.join("tests", "payment_a.py"),
            os.path.join("pkg", "test", "payment_b.py"),
            os.path.join("pkg", "Tests", "nested", "payment_c.py"),
        ]
        kept = os.path.join("pkg", "payment_d.py")
        scanned, flagged = self._scan_scope_tree_3334(skipped + [kept])
        self.assertEqual(scanned, [kept])
        self.assertEqual(flagged, [kept])


class TestWholeTreeAndWorkflow(unittest.TestCase):
    def test_tree_has_no_unprotected_high_risk_endpoint_and_no_baseline_needed(self):
        import os

        root = Path(__file__).resolve().parents[3]
        cwd = os.getcwd()
        os.chdir(root)
        try:
            self.assertEqual(audit.find_unprotected_high_risk(), [])
        finally:
            os.chdir(cwd)

    def test_known_false_positive_file_is_not_an_endpoint_source(self):
        # Control with a real row: the file that motivated #1096 still contains the
        # decorator text, and the old heuristic still fires on it.
        path = Path(__file__).resolve().parents[2] / "optimization" / "optimize_payment_dashboard.py"
        source = path.read_text()
        self.assertTrue(_old_inline_decorator_lines(source))
        self.assertEqual(audit.find_api_endpoints(source), [])

    def test_ci_yml_uses_the_script_and_not_the_line_heuristic(self):
        text = _CI.read_text()
        self.assertIn("scripts/validation/api_security_audit.py audit", text)
        self.assertIn("scripts/validation/api_security_audit.py report", text)
        self.assertNotIn("startswith('@frappe.whitelist')", text)
        self.assertNotIn("KNOWN_FALSE_POSITIVES", text)


if __name__ == "__main__":
    unittest.main()
