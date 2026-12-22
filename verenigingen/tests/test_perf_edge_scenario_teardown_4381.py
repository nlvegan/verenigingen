"""#4381 follow-up: `TestPerformanceEdgeCases` must delete its scenario durably.

Its tearDownClass deleted the committed scenario (20 Members, their SEPA Mandates) without
committing, which only held while a later class cleanup committed. #4381 moved that commit
behind a rollback, so the deletes were undone and the rows, with the factory's sequential
IBANs, outlived the class; `_find_member_by_payment_details` then matched them in a later
class of the same shard (merge-group run 49978415834, shard 8).

The subject is the real class, driven through unittest with its own tests replaced by one
that stands for "the tests committed", so the run stays short.
"""

import unittest

import frappe

from verenigingen.tests.backend.performance import test_performance_edge_cases

SCENARIO_ROWS_4381 = {}
NOTE_TITLE_4381 = "ZZ 4381 perf probe untracked row"


def _create_committed_state_4381():
    """Stand for the perf tests' own commits: what the scenario built so far becomes durable."""
    frappe.db.commit()


class TestPerformanceScenarioTeardownIsDurable(unittest.TestCase):
    def setUp(self):
        SCENARIO_ROWS_4381.clear()
        self.addCleanup(SCENARIO_ROWS_4381.clear)
        self.addCleanup(self._cleanup_probe_notes_4381)

    @staticmethod
    def _cleanup_probe_notes_4381():
        frappe.db.rollback()
        frappe.db.delete("Note", {"title": NOTE_TITLE_4381})
        frappe.db.commit()

    def _run_perf_class_4381(self):
        class _PerfProbe4381(test_performance_edge_cases.TestPerformanceEdgeCases):
            def test_scenario_is_committed(inner):
                cls = type(inner)
                SCENARIO_ROWS_4381["members"] = [m.name for m in cls.baseline_data["members"]]
                SCENARIO_ROWS_4381["mandates"] = [m.name for m in cls.baseline_data["mandates"]]
                _create_committed_state_4381()
                # Written AFTER the commit and never tracked: it is what #4381 stopped the class
                # cleanups from making durable, so a teardown that commits without first
                # rolling back (the plausible wrong fix) must fail on it.
                frappe.get_doc({"doctype": "Note", "title": NOTE_TITLE_4381, "public": 0}).insert()

        perf_tests = dir(test_performance_edge_cases.TestPerformanceEdgeCases)
        for name in [n for n in perf_tests if n.startswith("test_")]:
            setattr(_PerfProbe4381, name, None)
        suite = unittest.TestLoader().loadTestsFromTestCase(_PerfProbe4381)
        result = unittest.TestResult()
        suite.run(result)
        self.assertEqual((result.errors, result.failures), ([], []))

    def _survivors_4381(self, doctype, key):
        # What a fresh connection would still see: drop this connection's uncommitted state.
        frappe.db.rollback()
        return frappe.db.count(doctype, {"name": ["in", SCENARIO_ROWS_4381[key]]})

    def test_the_class_scenario_does_not_outlive_the_class(self):
        self._run_perf_class_4381()
        self.assertTrue(SCENARIO_ROWS_4381["members"], "the probe saw no scenario members")
        self.assertTrue(SCENARIO_ROWS_4381["mandates"], "the probe saw no scenario mandates")
        self.assertEqual(self._survivors_4381("Member", "members"), 0)
        self.assertEqual(self._survivors_4381("SEPA Mandate", "mandates"), 0)

    def test_the_teardown_does_not_commit_untracked_rows(self):
        self._run_perf_class_4381()
        frappe.db.rollback()
        self.assertEqual(frappe.db.count("Note", {"title": NOTE_TITLE_4381}), 0)


from verenigingen.tests.fixtures.region_fixtures import ensure_test_region  # noqa: E402
from verenigingen.tests.integration import (  # noqa: E402
    test_document_reclassify_service,
    test_source_folder_backfill,
)

TABLES_RECLASSIFY_4381 = (
    "MijnRood Document Folder Mapping",
    "Region",
    "Organization Document",
    "Chapter",
)
TABLES_BACKFILL_4381 = ("Organization Document", "Region")


def _count_durable_rows_4381(doctypes):
    # Drop this connection's uncommitted state first: what is left is what a fresh one sees.
    frappe.db.rollback()
    return {dt: frappe.db.count(dt) for dt in doctypes}


def _create_shared_fixtures_4381():
    """Build the shared masters the driven classes build, BEFORE the `before` count (#4592).

    VereningingenTestCase.setUpClass calls `ensure_test_region()` (@shared_fixture: the first
    builder in a shard keeps `test-region` durable, by design). On a cold CI shard the probe
    was that first builder and the check read Region +1 as a leak. The class's own setUpClass
    commits it anyway (own_settings_company), so committing it here only moves it before
    the count. Region is the only shared master among the counted tables.

    Roll back first: the commit must persist only the region, never uncommitted state an
    earlier test left on this connection (that would be the #815 harm this module guards).
    """
    frappe.db.rollback()
    ensure_test_region()
    frappe.db.commit()


def _drive_real_class_4381(case_class):
    suite = unittest.TestLoader().loadTestsFromTestCase(case_class)
    result = unittest.TestResult()
    suite.run(result)
    return result


class TestClassScenarioTeardownsLeaveNothingBehind(unittest.TestCase):
    """Same harm as above for two more classes that relied on the old class-end commit."""

    def setUp(self):
        self.addCleanup(TestPerformanceScenarioTeardownIsDurable._cleanup_probe_notes_4381)

    def _assert_class_leaves_no_rows_4381(self, case_class, doctypes, allowed_extra=None):
        _create_shared_fixtures_4381()
        before = _count_durable_rows_4381(doctypes)

        class _Probe4381(case_class):
            # VereningingenTestCase.setUpClass builds one untracked class Chapter (#1342) named
            # by `getattr(cls, "_test_chapter_name", <fresh>)`. If the real class already ran in
            # this process (same shard), the probe would INHERIT its name, find it, build none,
            # and the Chapter +1 below would read 0. A name of its own makes that +1 hold (#4592).
            _test_chapter_name = f"Test Chapter {frappe.generate_hash(length=8)}"

            def test_zz_untracked_note_4381(inner):
                # Never tracked and never committed by the class: durable only if the
                # teardown commits without rolling back first (the plausible wrong fix).
                frappe.get_doc({"doctype": "Note", "title": NOTE_TITLE_4381, "public": 0}).insert()

        result = _drive_real_class_4381(_Probe4381)
        self.assertEqual((result.errors, result.failures), ([], []))
        self.assertGreater(result.testsRun, 0)
        expected = {dt: n + (allowed_extra or {}).get(dt, 0) for dt, n in before.items()}
        self.assertEqual(_count_durable_rows_4381(doctypes), expected)
        self.assertEqual(frappe.db.count("Note", {"title": NOTE_TITLE_4381}), 0)

    def test_reclassify_service_class_leaves_no_rows_or_settings_behind(self):
        self._assert_class_leaves_no_rows_4381(
            test_document_reclassify_service.TestReclassifyDocuments,
            TABLES_RECLASSIFY_4381,
            # One Chapter outlives the class on develop too (measured by the independent review
            # and again here): it is not one of the 5 the factory tracks, so it is not a
            # #4381 delta. Branch before this fix: +3.
            allowed_extra={"Chapter": 1},
        )

    def test_source_folder_backfill_class_leaves_no_rows_behind(self):
        self._assert_class_leaves_no_rows_4381(
            test_source_folder_backfill.TestSourceFolderBackfill, TABLES_BACKFILL_4381
        )
