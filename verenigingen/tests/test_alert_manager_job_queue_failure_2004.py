"""#2004: the HIGH_JOB_QUEUE check records its own failure instead of `except: pass`.

Fault injection, stated: ``frappe.db.count`` is wrapped so that ONLY the ``"RQ Job"`` call
misbehaves (raises, or returns a chosen number); every other call, including the other
checks' counts, runs for real. (On a real site ``RQ Job`` is a virtual DocType with no
table, so the count fails with 1146 without any injection; the injection makes the
result independent of that.)

Error Log is MyISAM and not rolled back, so each test deletes the rows it caused.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.alert_manager import AlertManager, run_hourly_checks
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

# Literal on purpose: a typo in production code must not pass by sharing a constant.
JOB_QUEUE_FAILURE_TITLE = "Alert check failed: HIGH_JOB_QUEUE"


class TestJobQueueCheckFailure2004(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._clear_rows()
        self.addCleanup(self._clear_rows)
        self.real_count = frappe.db.count
        self.counted = []
        self.outer_rows_before = frappe.db.count(
            "Error Log", {"method": ("like", "%Error checking performance alerts%")}
        )

    @staticmethod
    def _clear_rows():
        # Error Log is MyISAM: the delete takes effect immediately, no commit needed
        frappe.db.delete("Error Log", {"method": JOB_QUEUE_FAILURE_TITLE})

    def _rows(self):
        return frappe.get_all("Error Log", filters={"method": JOB_QUEUE_FAILURE_TITLE}, pluck="name")

    def _count_with_rq_job(self, on_rq_job):
        def count(doctype, *args, **kwargs):
            self.counted.append(doctype)
            if doctype == "RQ Job":
                return on_rq_job()
            return self.real_count(doctype, *args, **kwargs)

        return count

    def _raise(self, exc):
        def raiser():
            raise exc

        return raiser

    def _run_cycle(self, count):
        """run_hourly_checks; `self.counted` records which doctypes the checks counted, in order.

        The business-process check (run AFTER the job-queue one) counts "Member" first, so a
        "Member" count after "RQ Job" proves the cycle went on.
        """
        # Every other count is passed through to the real database.
        # Mock justified: fault injection on exactly one call (frappe.db.count of "RQ Job").
        with patch.object(frappe.db, "count", count):
            return run_hourly_checks()

    def _cycle_continued(self):
        return "Member" in self.counted[self.counted.index("RQ Job") + 1 :]

    def test_failed_queue_read_writes_exactly_one_error_log_row_and_the_cycle_continues(self):
        count = self._count_with_rq_job(self._raise(RuntimeError("queue read broke")))

        result = self._run_cycle(count)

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

    def test_successful_queue_read_writes_no_row(self):
        # control: a REAL queued-jobs number above the alert threshold, so the success
        # branch is exercised; send_alert is not what is under test
        count = self._count_with_rq_job(lambda: 0)

        result = self._run_cycle(count)

        self.assertEqual(self._rows(), [])
        self.assertTrue(self._cycle_continued())
        self.assertTrue(result["success"])

    def test_deadlock_is_not_swallowed_by_the_check(self):
        for exc_type in NON_RESUMABLE_DB_ERRORS:
            with self.subTest(exc_type=exc_type.__name__):
                count = self._count_with_rq_job(self._raise(exc_type("injected")))
                manager = AlertManager()
                # Mock justified: fault injection on exactly one call (frappe.db.count of "RQ Job").
                with patch.object(frappe.db, "count", count):
                    with self.assertRaises(exc_type):
                        manager.check_performance_alerts()
                self.assertEqual(self._rows(), [], "re-raised, not logged-and-swallowed")
