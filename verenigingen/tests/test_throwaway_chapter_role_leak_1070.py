"""#1070: a @shared_fixture helper with a throwaway call site leaks that call site's row.

`EnhancedTestDataFactory.ensure_chapter_role` is `@shared_fixture` (right for the literal
names several modules share: "Chair", "Board Member"). `suspend_insert_capture` hides the
insert from the captured-insert drain on EVERY call, so a call whose name is unique per call
(`f"... {frappe.generate_hash(...)}"`, `f"... {chapter.name}"`) is never drained. The per-test
rollback normally still removes it, but a test whose body or tearDown COMMITS puts the row
beyond rollback's reach and it stays on the site for good.

Three layers:

* real flow: the real `TestChapterManagementService` (its tearDown commits) is run one test
  at a time and the Chapter Role names are compared before/after;
* the helper pair: the throwaway variant is drained after a commit, the shared one is not
  (the second is the control that the shared contract survived);
* a static guard over the tree: no `ensure_chapter_role` call with a per-call-unique name.
"""

import ast
import io
import os
import unittest

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


def _chapter_role_names_1070():
    return set(frappe.get_all("Chapter Role", pluck="name"))


def _create_commit_1070():
    """What a committing tearDown / code under test does; a named fixture helper, not a bare
    commit in a test body (order-dependence ratchet)."""
    frappe.db.commit()


def _run_1070(case):
    stream = io.StringIO()
    result = unittest.TextTestRunner(stream=stream, verbosity=0).run(case)
    return result, stream.getvalue()


class TestThrowawayChapterRoleIsDrained1070(unittest.TestCase):
    def test_real_call_site_leaves_no_chapter_role_behind(self):
        """Real flow: `_make_board_member` builds a per-chapter role, tearDown commits."""
        from verenigingen.tests.backend.unit.services.test_chapter_management_service import (
            TestChapterManagementService,
        )

        before = _chapter_role_names_1070()
        result, out = _run_1070(
            TestChapterManagementService("test_get_member_chapters_marks_board_membership")
        )
        self.assertTrue(result.wasSuccessful(), out)
        leaked = sorted(_chapter_role_names_1070() - before)
        self.assertEqual(leaked, [], "a throwaway Chapter Role outlived its test")

    def _probe(self, helper_name, role_name):
        class Probe(EnhancedTestCase):
            def test_build_then_commit(self):
                getattr(self.factory, helper_name)(role_name)
                _create_commit_1070()

        result, out = _run_1070(unittest.defaultTestLoader.loadTestsFromTestCase(Probe))
        self.assertTrue(result.wasSuccessful(), out)

    def test_throwaway_variant_is_drained_after_a_commit(self):
        role_name = f"Throwaway1070 {frappe.generate_hash(length=8)}"
        self._probe("ensure_throwaway_chapter_role", role_name)
        self.assertFalse(frappe.db.exists("Chapter Role", role_name))

    def test_shared_variant_still_survives_a_commit(self):
        """Control for the wrong fix 'drain everything': the shared contract must hold."""
        role_name = f"Shared1070 {frappe.generate_hash(length=8)}"
        self.addCleanup(
            lambda: frappe.delete_doc("Chapter Role", role_name, force=True, ignore_permissions=True)
        )
        self._probe("ensure_chapter_role", role_name)
        self.assertTrue(
            frappe.db.exists("Chapter Role", role_name),
            "ensure_chapter_role is the SHARED variant: its row must survive the drain",
        )

    def test_throwaway_variant_does_not_take_an_existing_shared_role(self):
        role_name = f"Existing1070 {frappe.generate_hash(length=8)}"
        frappe.get_doc({"doctype": "Chapter Role", "role_name": role_name}).insert()
        _create_commit_1070()
        self.addCleanup(
            lambda: frappe.delete_doc("Chapter Role", role_name, force=True, ignore_permissions=True)
        )
        self._probe("ensure_throwaway_chapter_role", role_name)
        self.assertTrue(frappe.db.exists("Chapter Role", role_name))


def _is_per_call_unique(node, assigned):
    """f-string name, `x or f-string`, or a Name assigned from one in the same function."""
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.BoolOp):
        return any(_is_per_call_unique(v, assigned) for v in node.values)
    if isinstance(node, ast.Name):
        return node.id in assigned
    return False


def _unique_name_callers_1070(tests_root, skip):
    found = []
    for dirpath, _dirs, files in os.walk(tests_root):
        for fname in files:
            path = os.path.join(dirpath, fname)
            if not fname.endswith(".py") or fname in skip:
                continue
            tree = ast.parse(open(path, encoding="utf-8").read())
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                assigned = {
                    t.id
                    for n in ast.walk(fn)
                    if isinstance(n, ast.Assign) and isinstance(n.value, (ast.JoinedStr, ast.BoolOp))
                    and _is_per_call_unique(n.value, set())
                    for t in n.targets
                    if isinstance(t, ast.Name)
                }
                for call in ast.walk(fn):
                    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
                        continue
                    if call.func.attr != "ensure_chapter_role" or not call.args:
                        continue
                    if _is_per_call_unique(call.args[0], assigned):
                        found.append(f"{os.path.relpath(path, tests_root)}:{call.lineno}")
    return sorted(set(found))


class TestNoSharedChapterRoleCallerUsesAPerCallName1070(unittest.TestCase):
    TESTS_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    # test_harness_leak_attribution probes the shared helper deliberately and deletes its rows.
    SKIP = {"test_harness_leak_attribution.py", "test_throwaway_chapter_role_leak_1070.py"}

    def test_the_real_tree_has_none(self):
        self.assertEqual(
            _unique_name_callers_1070(self.TESTS_ROOT, self.SKIP),
            [],
            "ensure_chapter_role is @shared_fixture (never drained); a per-call-unique name "
            "is throwaway -- use ensure_throwaway_chapter_role (#1070)",
        )

    def test_the_scan_sees_the_shape_it_guards(self):
        """Control: the scanner must flag each shape, or the test above is vacuous."""
        import tempfile

        src = (
            "def a(self):\n    self.factory.ensure_chapter_role(f'X {h}')\n"
            "def b(self, n=None):\n    self.factory.ensure_chapter_role(n or f'X {h}')\n"
            "def c(self):\n    name = f'X{h}'\n    self.factory.ensure_chapter_role(name)\n"
            "def d(self):\n    self.factory.ensure_chapter_role('Chair')\n"
        )
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "t.py"), "w").write(src)
            self.assertEqual(_unique_name_callers_1070(d, set()), ["t.py:2", "t.py:4", "t.py:7"])
