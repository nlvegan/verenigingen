"""Tests must not leave an INSTANCE attribute on `frappe.db` when they restore a patched method (#4232).

`commit`, `get_value`, `exists`, `set_value`, ... are CLASS attributes of `Database`. Restoring a
patched one with `frappe.db.commit = original` writes an instance attribute that outlives the test and
shadows the class for the rest of the process. For `commit` that silently disarms the SingletonSnapshot
commit detector (#2160): `_open_window` installs its counter only `if "commit" not in db.__dict__`.

Three layers:
* the named leak, run for real (the two plain-unittest mollie modules, then a SingletonSnapshot window);
* the shared `patch_db_attr` helper's contract;
* an AST ratchet over the test tree, with a control proving it can see the shape.
"""

import ast
import os
import unittest
import unittest.mock

import frappe
from frappe.database.database import Database
from frappe.tests.utils import FrappeTestCase

from verenigingen.tests.fixtures.singleton_backup import SingletonSnapshot
from verenigingen.tests.support.attr_patching import patch_db_attr, swap_db_attr

_MOLLIE_UNIT_MODULES = (
    "verenigingen.verenigingen_payments.mollie.tests.test_settlement_bank_transaction_processor_unit",
    "verenigingen.verenigingen_payments.mollie.tests.test_mollie_payment_orchestrator_flow_unit",
)

# Files that legitimately assign a db attribute. Each one restores correctly (had-own / delattr) or
# is a deliberate simulation of the polluted state; a new entry needs the same justification.
_ALLOWED = {
    "tests/support/attr_patching.py": "the shared helper itself (had-own / delattr restore)",
    "tests/utils/query_counter.py": "had-own / delattr restore (#4231)",
    "tests/integration/test_query_optimization_suite.py": "had-own / delattr restore (#4231)",
    "tests/member/test_member_performance_optimization.py": "deliberately simulates the polluted state, pops it",
    "tests/fixtures/singleton_backup.py": "installs the commit counter, pops it on close",
    "tests/test_db_attr_restore_4232.py": "this file: ratchet control sources",
}
_DB_NAMES = {"frappe.db", "frappe.local.db"}


def _db_attr_writes_4232(source):
    """Lines that write an attribute of frappe.db: `frappe.db.x = ...`, `setattr(frappe.db, ...)`,
    or `addCleanup(setattr, frappe.db, ...)`."""
    hits = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute) and ast.unparse(target.value) in _DB_NAMES:
                    hits.append(node.lineno)
        elif isinstance(node, ast.Call):
            args = node.args
            if ast.unparse(node.func) == "setattr" and args and ast.unparse(args[0]) in _DB_NAMES:
                hits.append(node.lineno)
            elif len(args) >= 2 and ast.unparse(args[0]) == "setattr" and ast.unparse(args[1]) in _DB_NAMES:
                hits.append(node.lineno)
    return hits


def _db_attr_scan_targets_4232():
    app_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for root, _dirs, files in os.walk(app_root):
        if "node_modules" in root or "/.git" in root:
            continue
        in_tests = f"{os.sep}tests{os.sep}" in root + os.sep or os.path.basename(root) == "tests"
        for name in files:
            if name.endswith(".py") and (in_tests or name.startswith("test_")):
                yield os.path.join(root, name)


def _run_unittest_module_4232(module_name):
    suite = unittest.defaultTestLoader.loadTestsFromName(module_name)
    result = unittest.TestResult()
    suite.run(result)
    return result


class TestNamedLeakRealFlow(FrappeTestCase):
    def setUp(self):
        self.before = set(frappe.local.db.__dict__)
        self.addCleanup(self._scrub)

    def _scrub(self):
        # Never let this test's own red run poison later tests in the process.
        for key in set(frappe.local.db.__dict__) - self.before:
            frappe.local.db.__dict__.pop(key, None)

    def test_the_mollie_unit_modules_leave_no_instance_attribute_on_frappe_db(self):
        for module_name in _MOLLIE_UNIT_MODULES:
            result = _run_unittest_module_4232(module_name)
            self.assertGreater(result.testsRun, 5, f"{module_name} ran nothing, so it proves nothing")
            self.assertEqual(result.errors + result.failures, [], module_name)
        leaked = sorted(set(frappe.local.db.__dict__) - self.before)
        self.assertEqual(leaked, [], "tests left instance attributes shadowing the Database class")

    def test_a_snapshot_window_still_counts_a_commit_after_the_settlement_tests(self):
        _run_unittest_module_4232(_MOLLIE_UNIT_MODULES[0])
        patcher = unittest.mock.patch.object(Database, "commit")
        self.addCleanup(patcher.stop)
        patcher.start()
        window = SingletonSnapshot("Ponto Settings")
        window.backup()
        getattr(frappe.local.db, "commit")()  # a stubbed commit; not a literal commit call
        self.assertEqual(window.commits, 1, "the commit detector was disarmed by a leaked attribute")
        with self.assertRaises(AssertionError):
            window.restore()


class TestPatchDbAttrHelper(FrappeTestCase):
    def test_removes_the_instance_attribute_when_there_was_none(self):
        self.assertNotIn("get_value", frappe.db.__dict__)
        # Mock justified: the subject under test is the swap/restore helper itself; the stub is a sentinel for the restore check, no production code runs against it
        with patch_db_attr("get_value", lambda *a, **k: "stub"):
            self.assertEqual(frappe.db.get_value("User", "y"), "stub")
        self.assertNotIn("get_value", frappe.db.__dict__)
        self.assertIs(frappe.db.get_value.__func__, Database.get_value)

    def test_restores_a_preexisting_instance_attribute(self):
        mine = lambda *a, **k: "mine"  # noqa: E731
        # Mock justified: the subject under test is the swap/restore helper itself; the stub is a sentinel for the restore check, no production code runs against it
        outer_restore = swap_db_attr("exists", mine)  # puts a pre-existing instance override in place
        self.addCleanup(outer_restore)
        # Mock justified: the subject under test is the swap/restore helper itself; the stub is a sentinel for the restore check, no production code runs against it
        with patch_db_attr("exists", lambda *a, **k: "stub"):
            self.assertEqual(frappe.db.exists("User"), "stub")
        self.assertIs(frappe.db.__dict__["exists"], mine)
        outer_restore()
        self.assertNotIn("exists", frappe.db.__dict__)

    def test_restores_when_the_body_raises(self):
        with self.assertRaises(RuntimeError):
            # Mock justified: the subject under test is the swap/restore helper itself; the stub is a sentinel for the restore check, no production code runs against it
            with patch_db_attr("set_value", lambda *a, **k: None):
                raise RuntimeError("boom")
        self.assertNotIn("set_value", frappe.db.__dict__)

    def test_swap_db_attr_returns_a_restorer_for_addcleanup(self):
        restore = swap_db_attr("get_single_value", lambda *a, **k: "stub")
        self.assertEqual(frappe.db.get_single_value("System Settings", "y"), "stub")
        restore()
        self.assertNotIn("get_single_value", frappe.db.__dict__)


class TestNoReassignmentRestoresInTests(FrappeTestCase):
    def test_control_the_scan_sees_each_shape(self):
        shapes = (
            "frappe.db.commit = orig",
            "frappe.local.db.rollback = orig",
            "setattr(frappe.db, 'get_value', real)",
            "self.addCleanup(setattr, frappe.db, 'get_value', real)",
        )
        for src in shapes:
            self.assertEqual(_db_attr_writes_4232(src), [1], src)
        for src in ("frappe.db.get_value('X')", "mock.patch.object(frappe.db, 'commit')", "x.db.y = 1"):
            self.assertEqual(_db_attr_writes_4232(src), [], src)

    def test_no_test_assigns_a_frappe_db_attribute_outside_the_allowlist(self):
        offenders = []
        scanned = 0
        for path in _db_attr_scan_targets_4232():
            rel = os.path.relpath(path, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            with open(path, encoding="utf-8") as handle:
                source = handle.read()
            if "frappe.db" not in source and "frappe.local.db" not in source:
                continue
            scanned += 1
            if rel in _ALLOWED:
                continue
            try:
                lines = _db_attr_writes_4232(source)
            except SyntaxError:
                continue
            offenders.extend(f"{rel}:{line}" for line in lines)
        self.assertGreater(scanned, 100, "the scan found no test files")
        self.assertEqual(offenders, [], "restore via patch_db_attr (tests/support/attr_patching.py)")
