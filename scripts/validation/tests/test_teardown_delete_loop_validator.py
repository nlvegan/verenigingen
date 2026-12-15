#!/usr/bin/env python3
"""Unit tests for scripts/validation/teardown_delete_loop_validator.py (#1276). Stdlib only.

    python -m unittest discover -s scripts/validation/tests -p 'test_teardown_delete_loop_validator.py' -v
"""
import importlib.util
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

_MOD_PATH = Path(__file__).resolve().parents[1] / "teardown_delete_loop_validator.py"
_spec = importlib.util.spec_from_file_location("teardown_delete_loop_validator", _MOD_PATH)
tdl = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = tdl
_spec.loader.exec_module(tdl)

A_LOOP = """
class TestA(EnhancedTestCase):
    def tearDown(self):
        frappe.delete_doc("Member", "M-1", force=True)
        frappe.delete_doc("Member", "M-2", force=True)
        super().tearDown()
"""
B_LOOP = """
class TestB(VereningingenTestCase):
    @classmethod
    def tearDownClass(cls):
        frappe.delete_doc("Chapter", cls.chapter, force=True)
        super().tearDownClass()
"""


def _tree_1276(files):
    d = tempfile.TemporaryDirectory()
    for rel, src in files.items():
        p = Path(d.name) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src)
    return d


def _scan_1276(src, name="test_x.py"):
    with _tree_1276({name: src}) as d:
        return tdl.find_findings(Path(d))


def _main_on_tree_1276(files, baseline_text):
    """Run main() against a temp tree and a baseline file; return (exit code, stdout)."""
    with _tree_1276(files) as d:
        base = Path(d) / "baseline.txt"
        base.write_text(baseline_text)
        old = (tdl.SCAN_ROOT, sys.argv)
        tdl.SCAN_ROOT = Path(d)
        sys.argv = ["x", "--baseline", str(base)]
        out = io.StringIO()
        try:
            orig = tdl.find_findings
            tdl.find_findings = lambda unscannable=None: orig(Path(d), unscannable)
            with redirect_stdout(out):
                code = tdl.main()
        finally:
            tdl.find_findings = orig
            tdl.SCAN_ROOT, sys.argv = old
        return code, out.getvalue()


class ShapeDetection(unittest.TestCase):
    def test_shape_a_delete_before_super_is_found_per_call(self):
        found = _scan_1276(A_LOOP)
        self.assertEqual([(f.shape, f.callee, f.ordinal) for f in found], [("A", "delete_doc", 1), ("A", "delete_doc", 2)])

    def test_shape_a_delete_after_super_is_not_a_finding(self):
        # control: after super().tearDown() the rollback has already run, so the delete is real
        src = A_LOOP.replace("""        frappe.delete_doc("Member", "M-1", force=True)
        frappe.delete_doc("Member", "M-2", force=True)
        super().tearDown()""", """        super().tearDown()
        frappe.delete_doc("Member", "M-1", force=True)""")
        self.assertEqual(_scan_1276(src), [])

    def test_shape_a_commit_between_delete_and_super_makes_it_durable(self):
        src = A_LOOP.replace("        super().tearDown()", "        frappe.db.commit()\n        super().tearDown()")
        self.assertEqual(_scan_1276(src), [])

    def test_shape_b_uncommitted_delete_in_teardownclass_is_found(self):
        found = _scan_1276(B_LOOP)
        self.assertEqual([(f.shape, f.class_name, f.method) for f in found], [("B", "TestB", "tearDownClass")])

    def test_shape_b_commit_in_teardownclass_is_not_a_finding(self):
        src = B_LOOP.replace("        super().tearDownClass()", "        frappe.db.commit()\n        super().tearDownClass()")
        self.assertEqual(_scan_1276(src), [])

    def test_shape_b_commit_in_own_helper_is_not_a_finding(self):
        src = B_LOOP.replace("        super().tearDownClass()", "        cls._flush()\n        super().tearDownClass()") + (
            "    @staticmethod\n    def _flush():\n        frappe.db.commit()\n"
        )
        self.assertEqual(_scan_1276(src), [])

    def test_helper_that_does_not_commit_is_not_credited(self):
        # control for the helper rule: a same-named-shape helper WITHOUT a commit must still be flagged
        src = B_LOOP.replace("        super().tearDownClass()", "        cls._flush()\n        super().tearDownClass()") + (
            "    @staticmethod\n    def _flush():\n        pass\n"
        )
        self.assertEqual(len(_scan_1276(src)), 1)

    def test_class_outside_the_harness_is_ignored(self):
        self.assertEqual(_scan_1276(A_LOOP.replace("EnhancedTestCase", "unittest.TestCase")), [])

    def test_transitive_harness_root_is_followed(self):
        src = "class Mid(EnhancedTestCase):\n    pass\n" + A_LOOP.replace("(EnhancedTestCase)", "(Mid)")
        self.assertEqual(len(_scan_1276(src)), 2)


class RatchetBehaviour(unittest.TestCase):
    def _baseline_keys_1276(self, src):
        return "\n".join(f.key() + "  # teardown-delete-loop" for f in _scan_1276(src)) + "\n"

    def test_new_occurrence_fails(self):
        code, out = _main_on_tree_1276({"test_x.py": A_LOOP}, "# empty baseline\n")
        self.assertEqual(code, 1)
        self.assertIn("NEW teardown delete loop", out)

    def test_baselined_findings_pass(self):
        code, _ = _main_on_tree_1276({"test_x.py": A_LOOP}, self._baseline_keys_1276(A_LOOP))
        self.assertEqual(code, 0)

    def test_growth_inside_an_already_baselined_class_fails(self):
        grown = A_LOOP.replace("        super().tearDown()", '        frappe.delete_doc("Member", "M-3", force=True)\n        super().tearDown()')
        code, _ = _main_on_tree_1276({"test_x.py": grown}, self._baseline_keys_1276(A_LOOP))
        self.assertEqual(code, 1)

    def test_fixing_one_shrinks_without_failing_and_leaves_the_rest_baselined(self):
        fixed = A_LOOP.replace('        frappe.delete_doc("Member", "M-2", force=True)\n', "")
        before = self._baseline_keys_1276(A_LOOP)
        code, _ = _main_on_tree_1276({"test_x.py": fixed}, before)
        self.assertEqual(code, 0)
        self.assertEqual(len(_scan_1276(fixed)), 1)
        self.assertTrue(set(l.split("  #")[0] for l in self._baseline_keys_1276(fixed).splitlines()) < set(l.split("  #")[0] for l in before.splitlines()))

    def test_unparseable_file_fails_closed(self):
        code, _ = _main_on_tree_1276({"test_x.py": "def (:\n"}, "")
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
