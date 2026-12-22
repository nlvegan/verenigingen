"""#4598: lock errors in the billing services must not be logged-and-carried-on.

Two handlers fixed here, both driven through their real entry points with a driver-level fault
(``driver_lock_fault``, below ``frappe.db.sql``; no business method is mocked):

* ``process_invoice_chunk`` -> ``_safe_log_error``: the chunk's best-effort Error Log write. Rule #4329
  (maintainer, 2026-12-17): swallow a 1205 (only the failed statement is undone), re-raise a 1213 (the server
  rolled back the whole transaction; carrying on lets ``_commit_schedule_progress`` commit over it).
* ``comprehensive_dues_health_maintenance``: a single-operation scheduled job whose broad handler returned
  ``{"success": False}`` for a lock error. Rule #3002 / #4147: re-raise ``NON_RESUMABLE_DB_ERRORS``.

Ordinary errors (1064) keep today's handling in both, as controls.
"""

import MySQLdb

import frappe
from frappe.utils import today

from verenigingen.services.billing.bulk_invoice_generation_service import process_invoice_chunk
from verenigingen.services.billing.dues_schedule_health_manager import comprehensive_dues_health_maintenance
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

DEADLOCK = 1213
LOCK_TIMEOUT = 1205
ORDINARY = 1064
ERROR_LOG_INSERT = "`tabError Log`"
MISSING_SCHEDULE_4598 = "NO-SUCH-SCHEDULE-4598"


def _ordinary_fault_4598(**selectors):
    return driver_fault(
        ORDINARY, error_class=MySQLdb.ProgrammingError, message="injected ordinary error", **selectors
    )


class TestChunkErrorLogWrite4598(EnhancedTestCase):
    """A missing schedule is the chunk's real 'Load Error' branch, which writes through _safe_log_error."""

    def _run_chunk_4598(self):
        return process_invoice_chunk([MISSING_SCHEDULE_4598], 1, 1, today())

    def test_a_deadlock_on_the_error_log_write_propagates(self):
        with driver_fault(DEADLOCK, match=ERROR_LOG_INSERT, write_only=True) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                self._run_chunk_4598()
        self.assertTrue(fired, "the 1213 never fired: the Error Log write was not reached")

    def test_a_lock_timeout_on_the_error_log_write_is_swallowed(self):
        with driver_fault(LOCK_TIMEOUT, match=ERROR_LOG_INSERT, write_only=True) as fired:
            result = self._run_chunk_4598()
        self.assertTrue(fired, "the 1205 never fired: the Error Log write was not reached")
        self.assertEqual(len(result.errors), 1, "the chunk must still record the failed schedule")
        self.assertIn(MISSING_SCHEDULE_4598, result.errors[0])

    def test_an_ordinary_error_on_the_error_log_write_is_swallowed(self):
        with _ordinary_fault_4598(match=ERROR_LOG_INSERT, write_only=True) as fired:
            result = self._run_chunk_4598()
        self.assertTrue(fired, "the ordinary fault never fired: the Error Log write was not reached")
        self.assertEqual(len(result.errors), 1)

    def test_control_without_a_fault_logs_one_error_row(self):
        before = frappe.db.count("Error Log", {"method": ["like", "Chunk 1 Load Error%"]})
        result = self._run_chunk_4598()
        after = frappe.db.count("Error Log", {"method": ["like", "Chunk 1 Load Error%"]})
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(after - before, 1, "the real path writes exactly one Error Log row")


class TestHealthMaintenanceLockErrors4598(EnhancedTestCase):
    """The job's last step (find_all_stuck_schedules) reads Membership Dues Schedule; fault it there."""

    STEP_FRAMES = {"find_all_stuck_schedules"}
    STEP_TABLE = "`tabMembership Dues Schedule`"

    def test_a_deadlock_in_a_step_propagates(self):
        with driver_fault(DEADLOCK, frames=self.STEP_FRAMES, match=self.STEP_TABLE) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                comprehensive_dues_health_maintenance()
        self.assertTrue(fired, "the 1213 never fired: the stuck-schedule step was not reached")

    def test_a_lock_timeout_in_a_step_propagates(self):
        with driver_fault(LOCK_TIMEOUT, frames=self.STEP_FRAMES, match=self.STEP_TABLE) as fired:
            with self.assertRaises(frappe.QueryTimeoutError):
                comprehensive_dues_health_maintenance()
        self.assertTrue(fired, "the 1205 never fired: the stuck-schedule step was not reached")

    def test_an_ordinary_error_in_a_step_keeps_the_failure_dict(self):
        with _ordinary_fault_4598(frames=self.STEP_FRAMES, match=self.STEP_TABLE) as fired:
            result = comprehensive_dues_health_maintenance()
        self.assertTrue(fired, "the ordinary fault never fired: the stuck-schedule step was not reached")
        self.assertFalse(result["success"])
        self.assertIn("injected ordinary error", result["error"])
