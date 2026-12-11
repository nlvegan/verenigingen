"""
#4055: the weekly session cleanup caught every Exception, wrote it to frappe.logger() (a file nobody
reads) and returned a dict, so the scheduler recorded the run as Complete. A 1054 broke it on every
run (#4025) and nothing showed it.

The fault is injected at ONE seam: `frappe.db.sql` is wrapped so the cleanup's first SELECT reads
`tabSessions.creation`, a column that table does not have. The database then raises the real
1054, exactly as in #4025. Everything above that seam is real, including
`Scheduled Job Type.execute()` (the scheduler's own wrapper). `frappe.db.commit` is neutered so
the test transaction can roll back. Error Log is MyISAM (not rolled back), so rows are counted by
title before and after.
"""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now_datetime

from verenigingen.utils.session_cleanup_enhanced import (
    cleanup_corrupted_sessions,
    emergency_session_reset,
    scheduled_session_cleanup,
)

METHOD = "verenigingen.utils.session_cleanup_enhanced.scheduled_session_cleanup"
CLEANUP_TITLE = "Session cleanup failed"
EMERGENCY_TITLE = "Emergency session reset failed"


def _sql_reading_a_missing_column_4055(real_sql):
    def sql(query, *args, **kwargs):
        if "tabSessions" in query and "SELECT sid, user, lastupdate" in query:
            query = query.replace("SELECT sid, user, lastupdate", "SELECT sid, creation")
        return real_sql(query, *args, **kwargs)

    return sql


class TestSessionCleanupFailuresVisible(FrappeTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(frappe.db.rollback)
        frappe.db.sql(
            "INSERT INTO tabSessions (sid, user, sessiondata, lastupdate, status) "
            "VALUES ('T4055-bad', '', '{}', %s, 'Active')",
            now_datetime(),
        )

    def _error_logs_4055(self, title):
        return frappe.db.count("Error Log", {"method": title})

    def _broken_sql_4055(self):
        # (the wrapper calls through to the real database and rewrites one SELECT, so the DB itself raises the real 1054)
        # Mock justified: fault injection, call-through wrapper around the real frappe.db.sql
        return patch.object(frappe.db, "sql", _sql_reading_a_missing_column_4055(frappe.db.sql))

    def _sql_raising_on_sessions_4055(self, exc):
        # only tabSessions statements fail: log_error's own INSERT must still reach the database
        real_sql = frappe.db.sql

        def sql(query, *args, **kwargs):
            if "tabSessions" in query:
                raise exc
            return real_sql(query, *args, **kwargs)

        # Mock justified: fault injection; every statement not touching tabSessions runs for real
        return patch.object(frappe.db, "sql", sql)

    def _scheduled_log_status_4055(self):
        job = frappe.db.get_value("Scheduled Job Type", {"method": METHOD}, "name")
        self.assertTrue(job, "the weekly job must be registered as a Scheduled Job Type")
        # execute() commits after "Start" and rolls back on failure. With the commit neutered that
        # rollback would also erase the Start log row that "Failed" then updates, so the rollback
        # is neutered too (it is core's, not under test); addCleanup(rollback) still undoes it all.
        with patch.object(frappe.db, "commit"), patch.object(frappe.db, "rollback"):
            frappe.get_doc("Scheduled Job Type", job).execute()
        return frappe.db.get_value(
            "Scheduled Job Log",
            {"scheduled_job_type": job},
            ["status", "details"],
            order_by="creation desc",
            as_dict=True,
        )

    def test_scheduled_run_is_recorded_failed_with_the_cause(self):
        with self._broken_sql_4055():
            log = self._scheduled_log_status_4055()
        self.assertEqual(log.status, "Failed")
        self.assertIn("1054", log.details)
        self.assertIn("creation", log.details)

    def test_scheduled_run_that_works_is_complete_and_leaves_no_error_log(self):
        # control: the corrupted session inserted in setUp is a real row for the job to delete
        before = self._error_logs_4055(CLEANUP_TITLE)
        log = self._scheduled_log_status_4055()
        self.assertEqual(log.status, "Complete")
        self.assertEqual(self._error_logs_4055(CLEANUP_TITLE), before)
        self.assertEqual(frappe.db.sql("SELECT sid FROM tabSessions WHERE sid = 'T4055-bad'"), ())

    def test_cleanup_failure_writes_an_error_log_row_and_keeps_the_failure_dict(self):
        before = self._error_logs_4055(CLEANUP_TITLE)
        with self._broken_sql_4055(), patch.object(frappe.db, "commit"):
            result = cleanup_corrupted_sessions()
        self.assertFalse(result["success"])
        self.assertIn("creation", result["error"])
        self.assertEqual(self._error_logs_4055(CLEANUP_TITLE), before + 1)
        row = frappe.get_all(
            "Error Log", filters={"method": CLEANUP_TITLE}, fields=["error"], order_by="creation desc", limit=1
        )[0]
        self.assertIn("creation", row.error)  # the cause, not just a label

    def test_cleanup_success_writes_no_error_log_row(self):
        before = self._error_logs_4055(CLEANUP_TITLE)
        with patch.object(frappe.db, "commit"):
            result = cleanup_corrupted_sessions()
        self.assertTrue(result["success"])
        self.assertEqual(result["invalid_sessions_deleted"], 1)
        self.assertEqual(self._error_logs_4055(CLEANUP_TITLE), before)

    def test_lock_errors_propagate_and_are_not_logged_as_ordinary_failures(self):
        for exc in (frappe.QueryDeadlockError("1213"), frappe.QueryTimeoutError("1205")):
            before = self._error_logs_4055(CLEANUP_TITLE)
            with self._sql_raising_on_sessions_4055(exc):
                with self.assertRaises(type(exc)):
                    cleanup_corrupted_sessions()
                with self.assertRaises(type(exc)):
                    scheduled_session_cleanup()
            self.assertEqual(self._error_logs_4055(CLEANUP_TITLE), before)

    def test_emergency_reset_failure_is_logged_and_lock_errors_propagate(self):
        # same file, same swallow: it returned a dict and wrote only frappe.logger()
        before = self._error_logs_4055(EMERGENCY_TITLE)
        with self._sql_raising_on_sessions_4055(RuntimeError("boom 4055")):
            result = emergency_session_reset()
        self.assertFalse(result["success"])
        self.assertEqual(self._error_logs_4055(EMERGENCY_TITLE), before + 1)
        with self._sql_raising_on_sessions_4055(frappe.QueryDeadlockError("1213")):
            with self.assertRaises(frappe.QueryDeadlockError):
                emergency_session_reset()
        self.assertEqual(self._error_logs_4055(EMERGENCY_TITLE), before + 1)
