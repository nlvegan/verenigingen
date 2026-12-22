"""#3961: a hand-driven ``setUp()`` on a harness TestCase must not leak ``frappe.local.flags``.

``EnhancedTestCase.setUp`` sets ``skip_volunteer_account_creation`` (and the session-once markers
``_orphan_dynamic_link_cleanup_done`` / ``_test_fiscal_year_ensured``). Frappe restores the flags in
a CLASS cleanup, so a harness class run normally leaves them as found. A plain ``unittest.TestCase``
that calls ``probe.setUp()`` (or ``Probe(name).run(result)``) itself never reaches that cleanup, and
the flag stayed True for every later module in the shard: ``test_volunteer_user_leak_3427`` failed
about 3 of 5 merge groups on 2026-12-05 (symptom pinned by #3916).

Each leaker test below runs ONE real leaker test through the unittest loader, from a known start
state, and asserts the flags are back afterwards. A guard then fails any new hand-driven call.
"""

import ast
import re
import unittest
from pathlib import Path

import frappe

from verenigingen.tests.support.hand_driven_setup_flags import (
    restore_local_flags_on_cleanup,
    restoring_local_flags,
)

TESTS_DIR = Path(__file__).resolve().parent
HELPER_MODULE = "hand_driven_setup_flags"
# What EnhancedTestCase.setUp sets and never restores itself.
SETUP_FLAGS = ("skip_volunteer_account_creation", "_orphan_dynamic_link_cleanup_done", "_test_fiscal_year_ensured")


def _run_one_test(dotted):
    """Run a single test method through the loader, as a shard does, and return its result."""
    result = unittest.TestResult()
    unittest.defaultTestLoader.loadTestsFromName(dotted).run(result)
    return result


class TestRestoringLocalFlagsHelper(unittest.TestCase):
    def setUp(self):
        restore_local_flags_on_cleanup(self)  # the helper under test must not leak out of this class

    def test_a_key_the_window_added_is_removed(self):
        frappe.local.flags.pop("probe_3961_added", None)
        with restoring_local_flags():
            frappe.flags.probe_3961_added = True
        self.assertNotIn("probe_3961_added", frappe.local.flags)

    def test_a_key_the_window_changed_gets_its_old_value_back(self):
        frappe.flags.probe_3961_changed = "before"
        with restoring_local_flags():
            frappe.flags.probe_3961_changed = "during"
        self.assertEqual(frappe.flags.probe_3961_changed, "before")

    def test_a_nested_value_mutated_in_place_is_restored(self):
        # currently_saving is the real example: a list appended to, not rebound.
        frappe.flags.probe_3961_list = ["a"]
        with restoring_local_flags():
            frappe.flags.probe_3961_list.append("b")
        self.assertEqual(frappe.flags.probe_3961_list, ["a"])

    def test_it_restores_when_the_window_raises(self):
        frappe.local.flags.pop("probe_3961_added", None)
        with self.assertRaises(RuntimeError):
            with restoring_local_flags():
                frappe.flags.probe_3961_added = True
                raise RuntimeError("boom")
        self.assertNotIn("probe_3961_added", frappe.local.flags)

    def test_the_cleanup_form_restores_when_the_test_case_finishes(self):
        class _Inner(unittest.TestCase):
            def test_it(inner):
                restore_local_flags_on_cleanup(inner)
                frappe.flags.probe_3961_inner = True

        frappe.local.flags.pop("probe_3961_inner", None)
        result = unittest.TestResult()
        _Inner("test_it").run(result)
        self.assertEqual(result.errors + result.failures, [])
        self.assertNotIn("probe_3961_inner", frappe.local.flags)


class TestLeakersLeaveTheFlagsAsFound(unittest.TestCase):
    """Real leakers, driven for real. A start state with the keys ABSENT makes "present afterwards"
    the leak and nothing else."""

    LEAKERS = {
        "test_harness_leak_attribution.ItemGroupSurvivesTheTrackedDrainTest."
        "test_a_later_instance_still_finds_the_item_group_after_the_first_tears_down": "setUp()",
        "test_harness_leak_attribution.BoardApproverRoleSurvivesTheDrainTest."
        "test_a_stale_default_role_is_repaired_not_reused": "setUp()",
        "billing.test_membership_type_template_teardown_4056b.TestEnhancedFactoryMembershipTypeTemplate4056b."
        "test_template_of_an_enhanced_factory_type_does_not_outlive_its_test": ".run()",
    }

    def _leaked_by(self, name):
        restore_local_flags_on_cleanup(self)
        for key in SETUP_FLAGS:
            frappe.local.flags.pop(key, None)
        result = _run_one_test("verenigingen.tests." + name)
        self.assertEqual(result.errors + result.failures, [], "the leaker itself must still pass")
        self.assertEqual(result.testsRun, 1)
        return {k: frappe.local.flags[k] for k in SETUP_FLAGS if frappe.local.flags.get(k) is not None}

    def test_the_item_group_leaker(self):
        self.assertEqual(self._leaked_by(list(self.LEAKERS)[0]), {})

    def test_the_board_approver_leaker(self):
        self.assertEqual(self._leaked_by(list(self.LEAKERS)[1]), {})

    def test_the_direct_run_leaker(self):
        self.assertEqual(self._leaked_by(list(self.LEAKERS)[2]), {})


# Cheap pre-filter, a superset of what hand_driven_calls finds (it also matches comments and docstrings).
PRE_FILTER = re.compile(r"(?<!self)(?<!cls)(?<!super\(\))\.(setUp|setUpClass)\(")


def hand_driven_calls(source):
    """``(line, text)`` of every ``<x>.setUp()`` / ``.setUpClass()`` on something that is
    neither ``self``/``cls`` nor ``super()``: a harness TestCase driven by hand."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr not in ("setUp", "setUpClass"):
            continue
        target = node.func.value
        if isinstance(target, ast.Name) and target.id in ("self", "cls"):
            continue
        if isinstance(target, ast.Call) and ast.unparse(target.func) == "super":
            continue
        found.append((node.lineno, ast.unparse(node)))
    return found


# Files with a hand-driven setUp that do NOT need the helper, and why. Measured 2026-12-15 by running
# each module in one process and diffing frappe.local.flags (issue #3961 thread).
NOT_NEEDED = {
    "test_enhanced_test_factory_drain.py": "inside an EnhancedTestCase run normally: its class cleanup restores the flags",
    "test_singleton_snapshot_no_commit_2160.py": "FrappeTestCase class (class cleanup restores); stand-in is not a harness class",
    "test_dues_schedule_cleanup_reports_failures.py": "FrappeTestCase class; and it drives setUpClass, so Frappe's snapshot exists",
    "services/test_chapter_permission_service_integration.py": "called from its own setUpClass; class cleanup restores",
    "e_boekhouden/test_rest_migration_payments.py": "VereningingenTestCase probes: leaves only frappe-internal caches, not setUp's flags",
    "chapter/test_chapter_assignment_leak_3483.py": "drives a VereningingenTestCase setUpClass: leaves only frappe-internal caches (link_fields, currently_saving...), not setUp's flags",
    "utils/hybrid_report_tester.py": "bench-execute dev utility, never runs inside a test process",
    # Measured 2026-12-21 (PR #4327 round 2): module run through the loader from a state with the
    # setUp flags absent left none of them set (only frappe-internal caches); the same probe on
    # 4056b with the helper made a no-op showed all three, so the probe can see a leak.
    "test_shared_fiscal_year_helpers_4038.py": "the setUp call is inside a probe SUBCLASS's own setUp, run via "
    "TextTestRunner(TestSuite), which runs the class lifecycle: Frappe's class cleanup restores the flags",
}


class TestNoNewUnrestoredHandDrivenSetUp(unittest.TestCase):
    def test_the_scan_sees_a_hand_driven_call_and_ignores_the_lifecycle_ones(self):
        source = (
            "class T(Base):\n"
            "    def setUp(self):\n"
            "        super().setUp()\n"
            "        self.setUp\n"
            "    def test_a(self):\n"
            "        probe = Case('x')\n"
            "        probe.setUp()\n"
            "        Other.setUpClass()\n"
            "        cls.setUpClass()\n"
        )
        self.assertEqual([text for _line, text in hand_driven_calls(source)], ["probe.setUp()", "Other.setUpClass()"])

    def test_every_file_that_hand_drives_a_setup_uses_the_helper_or_says_why_not(self):
        offenders = []
        for path in sorted(TESTS_DIR.rglob("*.py")):
            rel = path.relative_to(TESTS_DIR).as_posix()
            if rel == Path(__file__).name:
                continue
            source = path.read_text()
            if not PRE_FILTER.search(source):  # parsing all ~2000 files is slow; most never hand-drive
                continue
            calls = hand_driven_calls(source)
            if calls and HELPER_MODULE not in source and rel not in NOT_NEEDED:
                offenders.append(f"{rel}:{calls[0][0]} {calls[0][1]}")
        self.assertEqual(
            offenders,
            [],
            "hand-driven setUp() on a harness TestCase outside its class lifecycle: wrap it in "
            "restoring_local_flags() / restore_local_flags_on_cleanup(self) "
            "(verenigingen/tests/support/hand_driven_setup_flags.py), or add the file to NOT_NEEDED with the "
            "measured reason",
        )

    def test_the_allowlist_names_files_that_still_exist(self):
        # Control: an allowlist entry for a deleted/renamed file would silently exempt a new one.
        missing = [rel for rel in NOT_NEEDED if not (TESTS_DIR / rel).exists()]
        self.assertEqual(missing, [])
