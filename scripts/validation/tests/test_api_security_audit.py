#!/usr/bin/env python3
"""Tests for scripts/validation/api_security_audit.py (#1096, #4643).

ci.yml's api-security-audit used to match ``line.startswith('@frappe.whitelist')``,
which counted decorator-shaped text inside a string literal as an endpoint.
``_old_inline_decorator_lines`` reproduces that heuristic so the red is shown
against the real old logic, not a paraphrase.
"""
import contextlib
import importlib.util
import io
import os
import re
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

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

    def test_document_method_is_an_endpoint_named_by_its_class(self):
        source = "class D:\n    @frappe.whitelist()\n    def m(self):\n        pass\n"
        self.assertEqual([(e[0], e[2]) for e in audit.find_api_endpoints(source)], [("D.m", False)])

    def test_a_whitelist_that_is_not_frappes_is_not_an_endpoint(self):
        # Review nit: "any X.whitelist" and "whitelist anywhere" mutants survived.
        source = "@other.whitelist()\ndef o():\n    pass\n\n@cache_whitelist()\ndef w():\n    pass\n"
        self.assertEqual(self._names(source), [])


class TestUnreadableHighRiskFileFailsClosed(unittest.TestCase):
    """Review nit: the fail-closed claim had no test, and a NUL byte raised ValueError."""

    def _audit_tree(self, filename, payload):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / filename).write_bytes(payload)
            with mock.patch.object(audit, "SCAN_ROOTS", [root]):
                return [Path(p).name for p in audit.find_unprotected()[1]]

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
        with tempfile.TemporaryDirectory() as root:
            for rel in relpaths:
                f = Path(root) / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(self._UNPROTECTED)
            with mock.patch.object(audit, "SCAN_ROOTS", [root]):
                scanned = sorted(os.path.relpath(p, root) for p in audit.iter_audit_scan_files())
                flagged = sorted(os.path.relpath(k.split("::")[0], root) for k in audit.find_unprotected()[0])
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

    def test_dirs_named_tests_and_test_are_scanned(self):
        # #4643: they ship in the installed app, so /api/method resolves their dotted paths.
        rels = [
            os.path.join("pkg", "Tests", "nested", "c.py"),
            os.path.join("pkg", "test", "b.py"),
            os.path.join("tests", "a.py"),
        ]
        scanned, flagged = self._scan_scope_tree_3334(rels)
        self.assertEqual(scanned, rels)
        self.assertEqual(flagged, rels)

    def test_control_node_modules_and_pycache_are_skipped(self):
        kept = os.path.join("pkg", "d.py")
        skipped = [os.path.join("node_modules", "a.py"), os.path.join("pkg", "__pycache__", "b.py")]
        scanned, _flagged = self._scan_scope_tree_3334([*skipped, kept])
        self.assertEqual(scanned, [kept])


_FRAMEWORK_IMPORT = "from verenigingen.utils.security.api_security_framework import critical_api\n"
_WRITER = "def planted(name):\n    frappe.get_doc('Member', name).save()\n"


class TestPlantedEndpointsFailTheAudit(unittest.TestCase):
    """#4643: run_audit() end to end over a small tree; the exit code is what CI sees."""

    def _run_planted(self, rel, source, baseline=""):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "verenigingen" / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source)
            baseline_file = Path(root) / "baseline.txt"
            baseline_file.write_text(baseline)
            cwd = os.getcwd()
            os.chdir(root)
            try:
                with mock.patch.object(audit, "BASELINE", str(baseline_file)):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        code = audit.run_audit()
            finally:
                os.chdir(cwd)
        return code, out.getvalue()

    def _assert_planted_fails(self, rel, source, key="planted"):
        code, out = self._run_planted(rel, source)
        self.assertEqual(code, 1, out)
        self.assertIn(f"verenigingen/{rel}::{key} ", out)

    def test_bare_writer_fails_wherever_the_file_is(self):
        source = "import frappe\n\n@frappe.whitelist(methods=['POST'])\n" + _WRITER
        for rel in ("payment_g1.py", "member_actions_g1.py", "www/page_g1.py", "tests/helper_g1.py"):
            with self.subTest(rel=rel):
                self._assert_planted_fails(rel, source)

    def test_whitelist_is_found_under_any_name(self):
        for label, source in {
            "imported alias": "import frappe\nfrom frappe import whitelist as wl\n\n@wl()\n",
            "imported name": "import frappe\nfrom frappe import whitelist\n\n@whitelist()\n",
            "module alias": "import frappe as fr\n\n@fr.whitelist()\n",
            "star import": "from frappe import *\n\n@whitelist()\n",
            "assigned": "import frappe\nexpose = frappe.whitelist(methods=['POST'])\n\n@expose\n",
            "re-exported frappe": "from verenigingen.compat import frappe\n\n@frappe.whitelist()\n",
            "one of two bindings": (
                "import frappe\ntry:\n    from frappe import whitelist as wl\n"
                "except ImportError:\n    wl = None\n\n@wl()\n"
            ),
        }.items():
            with self.subTest(label):
                self._assert_planted_fails("member_actions_g1.py", source + _WRITER)

    def test_document_method_fails(self):
        source = "import frappe\n\nclass Doc:\n    @frappe.whitelist()\n    def planted(self):\n        self.save()\n"
        self._assert_planted_fails("member_actions_g1.py", source, key="Doc.planted")

    def test_lookalike_decorators_are_not_protection(self):
        local = "def {0}(f):\n    return f\n\n@frappe.whitelist()\n@{0}\n"
        for label, source in {
            "require_role_noop": local.format("require_role_noop"),
            "standard_api_fake": local.format("standard_api_fake"),
            "local standard_api": local.format("standard_api"),
            "from another module": "from verenigingen.other import critical_api\n\n@frappe.whitelist()\n@critical_api()\n",
            "attribute of an object": "@frappe.whitelist()\n@tools.critical_api()\n",
            "name only in an argument": "@frappe.whitelist()\n@log_as('@critical_api')\n",
            "rebound after the import": _FRAMEWORK_IMPORT + local.format("critical_api"),
            "star import may define it": "from verenigingen.other import *\n\n@frappe.whitelist()\n@critical_api()\n",
            "marker that checks nothing": (
                "from verenigingen.utils.security.audit_logging import _development_only\n\n"
                "@frappe.whitelist()\n@_development_only\n"
            ),
        }.items():
            with self.subTest(label):
                self._assert_planted_fails("member_actions_g1.py", "import frappe\n" + source + _WRITER)

    def test_control_real_security_decorators_pass(self):
        for label, source in {
            "imported": _FRAMEWORK_IMPORT + "\n@frappe.whitelist()\n@critical_api()\n",
            "bare": _FRAMEWORK_IMPORT + "\n@frappe.whitelist()\n@critical_api\n",
            "import alias": (
                "from verenigingen.utils.security.api_security_framework import critical_api as guard\n\n"
                "@guard()\n@frappe.whitelist()\n"
            ),
            "module alias": (
                "from verenigingen.utils.security import api_security_framework as sec\n\n"
                "@frappe.whitelist()\n@sec.critical_api()\n"
            ),
            "full path": (
                "import verenigingen.utils.security.api_security_framework\n\n@frappe.whitelist()\n"
                "@verenigingen.utils.security.api_security_framework.critical_api()\n"
            ),
            "assigned": _FRAMEWORK_IMPORT + "guard = critical_api()\n\n@frappe.whitelist()\n@guard\n",
            "relative import": (
                "from .utils.security.api_security_framework import critical_api\n\n"
                "@frappe.whitelist()\n@critical_api()\n"
            ),
        }.items():
            with self.subTest(label):
                code, out = self._run_planted("payment_g1.py", "import frappe\n" + source + _WRITER)
                self.assertEqual(code, 0, out)

    def test_only_a_function_local_probe_of_a_test_is_exempt(self):
        source = "import frappe\n\ndef outer():\n    @frappe.whitelist()\n    def planted():\n        pass\n"
        self.assertEqual(self._run_planted("tests/test_g1.py", source)[0], 0)
        self._assert_planted_fails("member_actions_g1.py", source, key="outer.planted")

    def test_baseline_covers_exactly_its_own_key_and_count(self):
        source = "import frappe\n\n@frappe.whitelist()\n" + _WRITER
        key = "verenigingen/member_actions_g1.py::planted"
        self.assertEqual(self._run_planted("member_actions_g1.py", source, f"# c\n\n{key}::1\n")[0], 0)
        other = "verenigingen/member_actions_g1.py::other::1\n"
        self.assertEqual(self._run_planted("member_actions_g1.py", source, other)[0], 1)
        twice = source + "\n@frappe.whitelist()\n" + _WRITER
        self.assertEqual(self._run_planted("member_actions_g1.py", twice, f"{key}::1\n")[0], 1)

    def test_stale_baseline_entry_passes_and_is_reported(self):
        # The sync step of the CI job owns the shrink; here it must not block an unrelated PR.
        code, out = self._run_planted("member_actions_g1.py", "x = 1\n", "verenigingen/gone.py::f::1\n")
        self.assertEqual(code, 0, out)
        self.assertIn("1 baseline entries no longer match", out)

    def test_update_baseline_round_trips_and_refuses_an_unreadable_tree(self):
        with tempfile.TemporaryDirectory() as root:
            tree = Path(root) / "app"
            tree.mkdir()
            (tree / "a.py").write_text("@frappe.whitelist()\n" + _WRITER)
            baseline_file = Path(root) / "baseline.txt"
            with mock.patch.multiple(audit, BASELINE=str(baseline_file), SCAN_ROOTS=[str(tree)]):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(audit.run_update_baseline(), 0)
                    written = baseline_file.read_text()
                    self.assertEqual(audit.load_audit_baseline(), audit.find_unprotected()[0])
                    (tree / "b.py").write_text("def (:\n")
                    self.assertEqual(audit.run_update_baseline(), 1)
        self.assertIn("UNREVIEWED, NOT APPROVED", written)
        self.assertIn("::planted::1\n", written)


class TestWholeTreeAndWorkflow(unittest.TestCase):
    def test_every_security_decorator_exists_where_the_audit_says(self):
        # A renamed or moved decorator must not leave a trusted name behind.
        root = Path(__file__).resolve().parents[3]
        for dotted in audit.SECURITY_DECORATORS:
            module, _dot, name = dotted.rpartition(".")
            source = (root / (module.replace(".", "/") + ".py")).read_text()
            self.assertRegex(source, rf"(?m)^def {name}\(", dotted)

    def test_baseline_holds_no_high_risk_path(self):
        # Those files had zero tolerance before the baseline existed (#4643); they keep it.
        self.assertEqual([k for k in audit.load_audit_baseline() if audit._is_high_risk(k)], [])

    def test_ci_job_keeps_the_ratchet_steps_after_the_audit(self):
        job = _CI.read_text().split("\n  api-security-audit:\n")[1]
        job = re.split(r"\n  [a-z-]+:\n", job)[0]
        order = ["api_security_audit.py audit", "baseline_shrink_gate.py", "baseline_growth_gate.py"]
        positions = [job.index(step) for step in order]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("fetch-depth: 0", job)
        self.assertIn("--base-sha {0}", job)
        self.assertNotIn("continue-on-error", job)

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
