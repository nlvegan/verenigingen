"""#2004: the HIGH_JOB_QUEUE check records its own failure instead of `except: pass`.

Fault injection, stated: ``frappe.get_all`` is wrapped so that ONLY the ``"RQ Job"`` read
misbehaves (raises, or returns a chosen list); every other call, including the other
checks' counts, runs for real. ``test_real_queue_read_writes_no_row`` stubs nothing.

Error Log is MyISAM and not rolled back, so each test deletes the rows it caused.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.alert_manager import AlertManager, run_hourly_checks
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

# Literal on purpose: a typo in production code must not pass by sharing a constant.
JOB_QUEUE_FAILURE_TITLE = "Alert check failed: HIGH_JOB_QUEUE"
HOURLY_FAILURE_TITLE = "Hourly Alert Check Error"


class TestJobQueueCheckFailure2004(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._clear_rows()
        self.addCleanup(self._clear_rows)
        self.real_count = frappe.db.count
        self.real_get_all = frappe.get_all
        self.counted = []
        self.outer_rows_before = frappe.db.count(
            "Error Log", {"method": ("like", "%Error checking performance alerts%")}
        )

    @staticmethod
    def _clear_rows():
        # Error Log is MyISAM: the delete takes effect immediately, no commit needed
        frappe.db.delete("Error Log", {"method": JOB_QUEUE_FAILURE_TITLE})
        frappe.db.delete("Error Log", {"method": HOURLY_FAILURE_TITLE})

    def _rows(self):
        return frappe.get_all("Error Log", filters={"method": JOB_QUEUE_FAILURE_TITLE}, pluck="name")

    def _record_count(self, fail_on=None):
        """frappe.db.count wrapper: records the doctype, raises for `fail_on`, else the real count."""

        def count(doctype, *args, **kwargs):
            self.counted.append(doctype)
            if doctype == fail_on:
                raise RuntimeError(f"injected {doctype} count failure")
            return self.real_count(doctype, *args, **kwargs)

        return count

    def _get_all_with_rq_job(self, on_rq_job):
        """frappe.get_all wrapper: only the "RQ Job" read is replaced; everything else is real."""

        def get_all(doctype, *args, **kwargs):
            if doctype == "RQ Job":
                self.counted.append("RQ Job")
                return on_rq_job()
            return self.real_get_all(doctype, *args, **kwargs)

        return get_all

    def _raise(self, exc):
        def raiser():
            raise exc

        return raiser

    def _run(self, call, on_rq_job=None, count_fail_on=None):
        """Run `call`; `self.counted` records "RQ Job" reads and counted doctypes, in order.

        The business-process check (run AFTER the job-queue one) counts "Membership Dues
        Schedule", so an entry of that after "RQ Job" proves the cycle went on. With `on_rq_job=None` the
        queue read is NOT stubbed.
        """
        get_all = self._get_all_with_rq_job(on_rq_job) if on_rq_job else self.real_get_all
        count = self._record_count(count_fail_on)
        # Every other count/read is passed through to the real database.
        # Mock justified: fault injection on exactly one call (the "RQ Job" read in the job-queue check).
        with patch.object(frappe, "get_all", get_all):
            # Mock justified: call-through recorder; fails only when `count_fail_on` is given.
            with patch.object(frappe.db, "count", count):
                return call()

    def _cycle_continued(self):
        return "Membership Dues Schedule" in self.counted[self.counted.index("RQ Job") + 1 :]

    def _hourly_error_rows(self):
        return frappe.db.count("Error Log", {"method": HOURLY_FAILURE_TITLE})

    def test_failed_queue_read_writes_exactly_one_error_log_row_and_the_cycle_continues(self):
        result = self._run(run_hourly_checks, self._raise(RuntimeError("queue read broke")))

        rows = self._rows()
        self.assertEqual(len(rows), 1, "one Error Log row for the failed job-queue check")
        self.assertIn("queue read broke", frappe.db.get_value("Error Log", rows[0], "error"))
        self.assertTrue(self._cycle_continued(), "the check after it still ran")
        # the failure is recorded once, by the check itself, not again by the outer handler
        self.assertEqual(
            frappe.db.count("Error Log", {"method": ("like", "%Error checking performance alerts%")}),
            self.outer_rows_before,
        )
        self.assertTrue(result["success"])

    def test_empty_queue_read_writes_no_row(self):
        # control: the read succeeds (stubbed to an empty queue), below the alert threshold
        result = self._run(run_hourly_checks, lambda: [])

        self.assertEqual(self._rows(), [])
        self.assertTrue(self._cycle_continued())
        self.assertTrue(result["success"])

    def test_real_queue_read_writes_no_row(self):
        # control, stubs NOTHING in the queue read (#3755): on a real site "RQ Job" is a virtual
        # DocType with no table, so a raw frappe.db.count there raises 1146 and logged a row hourly
        result = self._run(run_hourly_checks)

        self.assertEqual(self._rows(), [])
        self.assertTrue(result["success"])

    def test_deadlock_is_not_swallowed_by_the_check(self):
        for exc_type in NON_RESUMABLE_DB_ERRORS:
            with self.subTest(exc_type=exc_type.__name__):
                with self.assertRaises(exc_type):
                    self._run(
                        AlertManager().check_performance_alerts, self._raise(exc_type("injected"))
                    )
                self.assertEqual(self._rows(), [], "re-raised, not logged-and-swallowed")

    def test_deadlock_propagates_out_of_run_hourly_checks(self):
        for exc_type in NON_RESUMABLE_DB_ERRORS:
            with self.subTest(exc_type=exc_type.__name__):
                with self.assertRaises(exc_type):
                    self._run(run_hourly_checks, self._raise(exc_type("injected")))

    def test_ordinary_error_in_the_cycle_is_still_logged_by_run_hourly_checks(self):
        before = self._hourly_error_rows()

        # the first check counts "Error Log"; an ordinary failure there reaches the cycle's handler
        result = self._run(run_hourly_checks, count_fail_on="Error Log")

        self.assertFalse(result["success"])
        self.assertEqual(self._hourly_error_rows(), before + 1)
