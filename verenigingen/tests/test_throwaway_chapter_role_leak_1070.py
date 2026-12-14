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
* a static guard over all of verenigingen/: every `ensure_chapter_role` name is a string literal
  (or allowlisted with a reason).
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


def _non_literal_callers_1070(root, allow):
    """Every `ensure_chapter_role(...)` call under `root` whose name is not a string literal.

    A literal is a shared name (same row for every caller). Anything else -- an f-string,
    concatenation, `.format`, `%`, a variable, an attribute, a keyword argument, a helper
    parameter -- may be unique per call, which is throwaway and belongs on
    `ensure_throwaway_chapter_role`. Flagging on "not a constant" rather than on a list of
    unique-name shapes means a new shape cannot slip past. Deliberate non-literal shared
    names are listed in `allow` as `{(relative path, unparsed argument): reason}`.
    """
    found = []
    for dirpath, _dirs, files in os.walk(root):
        for fname in files:
            path = os.path.join(dirpath, fname)
            if not fname.endswith(".py"):
                continue
            src = open(path, encoding="utf-8").read()
            if "ensure_chapter_role" not in src:
                continue
            rel = os.path.relpath(path, root)
            for call in ast.walk(ast.parse(src)):
                if not isinstance(call, ast.Call):
                    continue
                fn = call.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
                if name != "ensure_chapter_role":
                    continue
                arg = call.args[0] if call.args else None
                if arg is None:
                    arg = next((k.value for k in call.keywords if k.arg == "role_name"), None)
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    continue
                shown = ast.unparse(arg) if arg is not None else "<no name>"
                if (rel, shown) in allow:
                    continue
                found.append(f"{rel}:{call.lineno} ({shown})")
    return sorted(found)


class TestNoSharedChapterRoleCallerUsesAPerCallName1070(unittest.TestCase):
    ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    # Deliberate non-literal callers of the SHARED helper, each with the reason it is shared.
    ALLOW = {
        ("tests/test_harness_leak_attribution.py", "role_name"): (
            "probes the shared helper itself and deletes its own rows in addCleanup"
        ),
        ("tests/services/test_volunteer_assignment_service.py", "chapter_role_name"): (
            "loops over the literal tuple ('Secretary', 'Chair', 'Treasurer'): shared names"
        ),
    }

    def test_the_real_tree_has_none(self):
        self.assertEqual(
            _non_literal_callers_1070(self.ROOT, self.ALLOW),
            [],
            "ensure_chapter_role is @shared_fixture (never drained); a non-literal name may be "
            "per-call-unique, i.e. throwaway -- use ensure_throwaway_chapter_role, or allowlist "
            "it here with the reason it is shared (#1070)",
        )

    def test_the_allowlist_entries_are_still_needed(self):
        """Control: a stale allowlist entry would silently widen the guard."""
        unfiltered = _non_literal_callers_1070(self.ROOT, {})
        for rel, shown in self.ALLOW:
            self.assertTrue(
                any(h.startswith(rel + ":") and h.endswith(f"({shown})") for h in unfiltered),
                f"allowlist entry {(rel, shown)} matches no call any more",
            )

    SHAPES = {
        "fstring": "self.factory.ensure_chapter_role(f'X {h}')",
        "or_fstring": "self.factory.ensure_chapter_role(n or f'X {h}')",
        "concat": "self.factory.ensure_chapter_role('X' + h)",
        "format": "self.factory.ensure_chapter_role('X{}'.format(h))",
        "assigned_concat": "n = 'X' + frappe.generate_hash()\nself.factory.ensure_chapter_role(n)",
        "percent": "n = 'X%s' % h\nself.factory.ensure_chapter_role(n)",
        "self_attribute": "self.factory.ensure_chapter_role(self.n)",
        "keyword": "self.factory.ensure_chapter_role(role_name=f'X {h}')",
        "module_level": None,
        "helper_param": "self.factory.ensure_chapter_role(role_name)",
    }

    def _scan(self, body, module_level=False):
        import tempfile

        src = body if module_level else "def t(self):\n" + "".join(
            "    " + line + "\n" for line in body.split("\n")
        )
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "t.py"), "w") as fh:
                fh.write(src)
            return _non_literal_callers_1070(d, {})

    def test_the_scan_flags_each_shape_it_guards(self):
        """Controls: each unique-name shape (and the plain-literal negatives) really is judged."""
        for label, body in self.SHAPES.items():
            module_level = body is None
            body = body or "factory.ensure_chapter_role(f'X {h}')"
            self.assertEqual(len(self._scan(body, module_level)), 1, label)
        self.assertEqual(self._scan("self.factory.ensure_chapter_role('Chair')"), [])
        self.assertEqual(self._scan("self.factory.ensure_chapter_role(role_name='Chair')"), [])
        self.assertEqual(self._scan("self.factory.ensure_throwaway_chapter_role(f'X {h}')"), [])

    def test_the_allowlist_is_keyed_to_the_file_and_the_argument(self):
        import tempfile

        src = "def t(self):\n    self.factory.ensure_chapter_role(role_name)\n"
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "t.py"), "w") as fh:
                fh.write(src)
            self.assertEqual(_non_literal_callers_1070(d, {("t.py", "role_name"): "r"}), [])
            self.assertEqual(len(_non_literal_callers_1070(d, {("other.py", "role_name"): "r"})), 1)
