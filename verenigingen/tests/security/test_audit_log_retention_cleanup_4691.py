"""Retention cleanup of the audit tables works in bounded, committed batches (#4691).

The job used to delete every expired row of a severity in one transaction, INFO first. A backlog too
large for the queue timeout was rolled back whole and retried from zero every day, and the severities
after it were never reached.

The rows here carry timestamps from 1990, so they are the oldest on any site and are deleted first.
"""

import json
from unittest.mock import patch

import frappe
import MySQLdb
from frappe.utils import add_days, add_to_date, get_datetime, today
from rq.timeouts import JobTimeoutException

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.security import audit_logging
from verenigingen.utils.security.audit_logging import cleanup_old_audit_logs

API = "API Audit Log"
SEPA = "SEPA Audit Log"

# Written out, not read from RETENTION_POLICIES: a changed period or mapping must fail here.
RETENTION_DAYS = {"info": 30, "warning": 90, "error": 365, "critical": 2555}
SEPA_STATUS = {
    "info": "Compliant",
    "warning": "Exception",
    "error": "Failed",
    "critical": "Pending Review",
}


class TestAuditLogRetentionCleanup4691(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.log_names = []
        self.summaries_before = set(self._summary_names())

    def tearDown(self):
        # The job commits, so its traces outlive the rollback; hand them to the tracked drain.
        for name in self._summary_names():
            if name not in self.summaries_before:
                self.track_doc(API, name)
        super().tearDown()
        # After the drain, which itself leaves a Deleted Document of every row it deletes.
        for name in frappe.get_all(
            "Deleted Document", filters={"deleted_name": ["in", self.log_names]}, pluck="name"
        ):
            self._cleanup_document_with_retry({"doctype": "Deleted Document", "name": name})

    def _summary_names(self):
        return frappe.get_all(
            API,
            filters={"event_type": "configuration_change", "details": ["like", "%audit_log_cleanup%"]},
            pluck="name",
        )

    def _new_summary(self, severity):
        """The details of the one summary row this test's run wrote for ``severity``."""
        found = []
        for name in set(self._summary_names()) - self.summaries_before:
            details = json.loads(frappe.db.get_value(API, name, "details"))
            if details["severity"] == severity:
                found.append(details)
        self.assertEqual(len(found), 1, found)
        return found[0]

    def _expired_log(self, doctype, severity, timestamp):
        name = f"ret4691-{frappe.generate_hash(length=10)}"
        values = {"event_id": name, "timestamp": timestamp, "details": "{}"}
        if doctype == API:
            values.update(event_type="data_export", severity=severity)
        else:
            values.update(
                process_type="Batch Generation", action="ret4691", compliance_status=SEPA_STATUS[severity]
            )
        frappe.get_doc({"doctype": doctype, **values}).insert()
        self.track_doc(doctype, name)
        self.log_names.append(name)
        return name

    def _backlog(self, count, doctype=API, severity="info"):
        """``count`` long-expired rows, oldest first."""
        start = get_datetime("1990-01-01 00:00:00")
        return [
            self._expired_log(doctype, severity, add_to_date(start, minutes=minute))
            for minute in range(count)
        ]

    def _surviving(self, names, doctype=API):
        rows = frappe.get_all(doctype, filters={"name": ["in", names]}, pluck="name")
        return [name for name in names if name in rows]

    def test_each_severity_keeps_its_retention_boundary(self):
        expired, kept = [], []
        for severity, days in RETENTION_DAYS.items():
            cutoff = get_datetime(add_days(today(), -days))
            for doctype in (API, SEPA):
                expired.append(
                    (doctype, self._expired_log(doctype, severity, add_to_date(cutoff, seconds=-1)))
                )
                kept.append((doctype, self._expired_log(doctype, severity, cutoff)))

        cleanup_old_audit_logs()

        for doctype, name in expired:
            self.assertFalse(frappe.db.exists(doctype, name), f"{doctype} {name} is past retention")
            self.assertTrue(
                frappe.db.exists("Deleted Document", {"deleted_doctype": doctype, "deleted_name": name}),
                "the deletion of an audit row must keep leaving a Deleted Document",
            )
        for doctype, name in kept:
            self.assertTrue(frappe.db.exists(doctype, name), f"{doctype} {name} is still within retention")

    def test_a_job_timeout_loses_only_the_batch_in_flight(self):
        names = self._backlog(5)
        real_delete = frappe.delete_doc

        def time_out_on_the_fourth(doctype, name, *args, **kwargs):
            if name == names[3]:
                raise JobTimeoutException("Task exceeded maximum timeout value (300 seconds)")
            return real_delete(doctype, name, *args, **kwargs)

        with (
            patch.object(audit_logging, "CLEANUP_BATCH_SIZE", 2),
            patch.object(frappe, "delete_doc", time_out_on_the_fourth),
            self.assertRaises(JobTimeoutException),
        ):
            cleanup_old_audit_logs()
        frappe.db.rollback()  # what execute_job does with a failed job

        self.assertEqual(self._surviving(names), names[2:], "the first batch was committed, the second was not")
        summary = self._new_summary("info")
        self.assertGreaterEqual(summary["api_deleted_count"], 2)
        self.assertFalse(summary["complete"])

        cleanup_old_audit_logs()
        self.assertEqual(self._surviving(names), [], "the next run resumes")

    def test_a_large_info_backlog_does_not_starve_later_severities(self):
        info = self._backlog(30)
        critical = self._backlog(1, severity="critical") + self._backlog(1, SEPA, "critical")
        ticks = iter(range(10_000))

        # The clock advances one second per look, so the run gets ten batches of two rows at most.
        with (
            patch.object(audit_logging, "CLEANUP_BATCH_SIZE", 2),
            patch.object(audit_logging, "CLEANUP_BUDGET_SECONDS", 11),
            patch.object(audit_logging, "_monotonic", lambda: next(ticks)),
        ):
            cleanup_old_audit_logs()

        self.assertEqual(self._surviving(critical), [])
        self.assertEqual(self._surviving(critical, SEPA), [])
        left = self._surviving(info)
        self.assertTrue(left, "the budget must have stopped the run, or this test shows nothing")
        self.assertLess(len(left), len(info))
        self.assertFalse(self._new_summary("info")["complete"])

    def test_a_severity_the_run_never_reached_is_recorded_with_nothing_deleted(self):
        critical = self._backlog(1, severity="critical")
        ticks = iter(range(10_000))

        # Time for one batch, which goes to the first severity.
        with (
            patch.object(audit_logging, "CLEANUP_BUDGET_SECONDS", 2),
            patch.object(audit_logging, "_monotonic", lambda: next(ticks)),
        ):
            cleanup_old_audit_logs()

        self.assertEqual(self._surviving(critical), critical)
        summary = self._new_summary("critical")
        self.assertEqual(summary["total_deleted"], 0)
        self.assertEqual(summary["failed_count"], 0)
        self.assertFalse(summary["complete"])

    def test_deadlock_and_lock_timeout_propagate(self):
        for code, raised in ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError)):
            with self.subTest(code=code):
                names = self._backlog(3)
                with (
                    patch.object(audit_logging, "CLEANUP_BATCH_SIZE", 2),
                    driver_fault(
                        code,
                        predicate=lambda text, args, name=names[2]: name in f"{text} {args}"
                        and text.lower().startswith("delete from `tabapi audit"),
                        rollback_sql="ROLLBACK",
                    ) as fired,
                ):
                    with self.assertRaises(raised):
                        cleanup_old_audit_logs()
                self.assertTrue(fired, "the fault never fired")
                self.assertEqual(self._surviving(names), names[2:])

    def test_a_row_that_cannot_be_deleted_is_reported_and_does_not_block_the_rest(self):
        self.expectErrorLog("injected failure 4691")
        names = self._backlog(5)
        with (
            patch.object(audit_logging, "CLEANUP_BATCH_SIZE", 2),
            driver_fault(
                1146,
                # The Deleted Document is written AFTER the row is deleted, so only a rollback of
                # this one row keeps it from disappearing without a trace.
                predicate=lambda text, args: text.lower().startswith("insert into `tabdeleted document`")
                and names[0] in f"{text} {args}",
                persistent=True,
                error_class=MySQLdb.ProgrammingError,
                message="injected failure 4691",
            ) as fired,
            self.assertErrorLog("injected failure 4691"),
        ):
            cleanup_old_audit_logs()

        self.assertTrue(fired, "the fault never fired")
        self.assertEqual(self._surviving(names), names[:1])
        self.assertFalse(
            frappe.db.exists("Deleted Document", {"deleted_name": names[0]}),
            "a row that is still there must not be recorded as deleted",
        )
        summary = self._new_summary("info")
        self.assertEqual(summary["failed_count"], 1)
        self.assertGreaterEqual(summary["api_deleted_count"], 4)
        self.assertFalse(summary["complete"])

    def test_a_table_that_cannot_be_read_is_reported_and_the_other_is_still_cleaned(self):
        self.expectErrorLog("injected failure 4691")
        # WARNING, because the INFO batches before it commit these rows; the failure rolls back.
        api_name = self._backlog(1, severity="warning")
        sepa_name = self._backlog(1, SEPA, "warning")
        with (
            driver_fault(
                1146,
                predicate=lambda text, args: text.lower().startswith("select")
                and "from `tabsepa audit log`" in text.lower()
                and "Exception" in f"{text} {args}",
                persistent=True,
                error_class=MySQLdb.ProgrammingError,
                message="injected failure 4691",
            ) as fired,
            self.assertErrorLog("injected failure 4691"),
        ):
            cleanup_old_audit_logs()

        self.assertTrue(fired, "the fault never fired")
        self.assertEqual(self._surviving(api_name), [])
        self.assertEqual(self._surviving(sepa_name, SEPA), sepa_name)
        self.assertFalse(self._new_summary("warning")["complete"])

    def test_the_summary_counts_each_table_separately(self):
        self._backlog(3, SEPA, "critical")
        self._backlog(1, severity="critical")
        expired = {"timestamp": ["<", add_days(today(), -RETENTION_DAYS["critical"])]}
        sepa_expired = frappe.db.count(SEPA, {**expired, "compliance_status": SEPA_STATUS["critical"]})
        api_expired = frappe.db.count(API, {**expired, "severity": "critical"})
        self.assertNotEqual(sepa_expired, api_expired, "equal counts could not tell the tables apart")

        cleanup_old_audit_logs()

        summary = self._new_summary("critical")
        self.assertEqual(summary["sepa_deleted_count"], sepa_expired)
        self.assertEqual(summary["api_deleted_count"], api_expired)
        self.assertTrue(summary["complete"])

    def test_a_batch_that_fails_outside_a_row_is_undone_not_committed_by_the_next_backlog(self):
        self.expectErrorLog("injected failure 4691")
        # WARNING, because the INFO batches before it commit these rows.
        names = self._backlog(2, severity="warning")
        first_deleted = []

        def savepoint_after_the_first_delete(text, args):
            if text.lower().startswith("delete from `tabapi audit") and names[0] in f"{text} {args}":
                first_deleted.append(True)
            return bool(first_deleted) and text.lower().startswith("savepoint audit_log_cleanup")

        with (
            driver_fault(
                1146,
                predicate=savepoint_after_the_first_delete,
                error_class=MySQLdb.ProgrammingError,
                message="injected failure 4691",
            ) as fired,
            self.assertErrorLog("injected failure 4691"),
        ):
            cleanup_old_audit_logs()

        self.assertTrue(fired, "the fault never fired")
        self.assertEqual(self._surviving(names), names, "an uncounted delete must not be committed")
        summary = self._new_summary("warning")
        self.assertEqual(summary["api_deleted_count"], 0)
        self.assertFalse(summary["complete"])
