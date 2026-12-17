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
