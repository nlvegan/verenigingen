"""
#4133: three whole-job scheduled handlers caught every Exception, wrote only frappe.logger() (a file
nobody reads) and returned a dict the scheduler ignores, so the Scheduled Job Log said Complete.

Each fault is injected at ONE seam and everything above it is real, including
`Scheduled Job Type.execute()` (the scheduler's own wrapper):

* member history refresh: `frappe.get_all("Member", ...)` is wrapped to ask for a column that table does
  not have, so the database raises a real 1054 (the #4025 shape).
* bulk queue monitor: `get_queue_status` raises (Redis unreachable is not reproducible on demand).
* security digest: the EmailService factory raises (the outgoing-mail boundary, as in
  test_staff_recipients_2095). A default outgoing Email Account is created in the test transaction
  when the site has none (CI), so the digest does not skip itself.

`frappe.db.commit` and `rollback` are neutered around execute() (as in #4055's test) so the test
transaction can be undone; addCleanup(rollback) undoes everything.
"""

import json
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.utils import bulk_queue_config
from verenigingen.verenigingen.doctype.member import scheduler as member_scheduler

HISTORY_METHOD = "verenigingen.verenigingen.doctype.member.scheduler.refresh_all_member_financial_histories"
MONITOR_METHOD = "verenigingen.utils.bulk_queue_config.monitor_bulk_queue_health"
DIGEST_METHOD = (
    "verenigingen.verenigingen.doctype.critical_operation_rule.critical_operation_rule."
    "send_security_policy_change_digest"
)
EMAIL_FACTORY = "verenigingen.services.communication.email_service.get_email_service"
QUEUE_KEY = "security_policy_change_queue"


class TestScheduledJobsVisibleFailures4133(FrappeTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(frappe.db.rollback)

    def _run_scheduled_4133(self, method):
        """Run the job as the scheduler does and return its newest Scheduled Job Log row."""
        job = frappe.db.get_value("Scheduled Job Type", {"method": method}, "name")
        self.assertTrue(job, f"{method} must be registered as a Scheduled Job Type")
        with patch.object(frappe.db, "commit"), patch.object(frappe.db, "rollback"):
            frappe.get_doc("Scheduled Job Type", job).execute()
        return frappe.db.get_value(
            "Scheduled Job Log",
            {"scheduled_job_type": job},
            ["status", "details"],
            order_by="creation desc",
            as_dict=True,
        )

    # ------------------------------------------------------------------ member history refresh

    def _force_history_run_4133(self):
        frappe.db.set_single_value("Verenigingen Settings", "last_member_history_refresh", None)

    def _get_all_reading_a_missing_column_4133(self):
        real_get_all = frappe.get_all

        def get_all(doctype, *args, **kwargs):
            if doctype == "Member" and "fields" in kwargs:
                kwargs["fields"] = [f.replace("full_name", "no_such_column_4133") for f in kwargs["fields"]]
            return real_get_all(doctype, *args, **kwargs)

        # Mock justified: call-through wrapper; the database itself raises the real 1054
        return patch.object(frappe, "get_all", get_all)

    def test_history_refresh_failure_is_recorded_failed_with_the_cause(self):
        self._force_history_run_4133()
        with self._get_all_reading_a_missing_column_4133():
            log = self._run_scheduled_4133(HISTORY_METHOD)
        self.assertEqual(log.status, "Failed")
        self.assertIn("no_such_column_4133", log.details)

    def test_history_refresh_that_works_is_complete(self):
        # control: the site has Members with a Customer, so the run really processes rows
        self._force_history_run_4133()
        self.assertTrue(frappe.db.exists("Member", {"customer": ["is", "set"], "docstatus": ["!=", 2]}))
        log = self._run_scheduled_4133(HISTORY_METHOD)
        self.assertEqual(log.status, "Complete")

    def test_history_refresh_lock_errors_propagate(self):
        self._force_history_run_4133()
        real_get_all = frappe.get_all

        def get_all(doctype, *args, **kwargs):
            if doctype == "Member":
                raise frappe.QueryDeadlockError("1213 4133")
            return real_get_all(doctype, *args, **kwargs)

        # Mock justified: fault injection; every other get_all runs for real
        with patch.object(frappe, "get_all", get_all):
            with self.assertRaises(frappe.QueryDeadlockError):
                member_scheduler.refresh_all_member_financial_histories()

    # ------------------------------------------------------------------ bulk queue monitor

    def test_bulk_queue_monitor_failure_is_recorded_failed_with_the_cause(self):
        with patch.object(bulk_queue_config, "get_queue_status", side_effect=RuntimeError("redis gone 4133")):
            log = self._run_scheduled_4133(MONITOR_METHOD)
        self.assertEqual(log.status, "Failed")
        self.assertIn("redis gone 4133", log.details)

    def test_bulk_queue_monitor_that_works_is_complete(self):
        log = self._run_scheduled_4133(MONITOR_METHOD)
        self.assertEqual(log.status, "Complete")

    def test_bulk_queue_monitor_still_returns_its_result_when_called_directly(self):
        result = bulk_queue_config.monitor_bulk_queue_health()
        self.assertTrue(result["success"])
        self.assertIn("alerts", result)

    # ------------------------------------------------------------------ security policy digest

    def _queue_a_policy_change_4133(self):
        change = {
            "operation_name": "op4133",
            "operation_type": "t",
            "security_level": "critical",
            "changed_by": "u",
            "changed_at": "now",
            "enabled_status": "Yes",
        }
        frappe.cache().delete_value(QUEUE_KEY)
        frappe.cache().lpush(QUEUE_KEY, json.dumps(change))
        self.addCleanup(frappe.cache().delete_value, QUEUE_KEY)

    def _ensure_default_outgoing_account_4133(self):
        """The digest skips itself without one; a created account is rolled back with the test."""
        if frappe.db.exists("Email Account", {"enable_outgoing": 1, "default_outgoing": 1}):
            return
        account = frappe.get_doc(
            {
                "doctype": "Email Account",
                "email_account_name": "Digest 4133 Outgoing",
                "email_id": "digest-4133@example.com",
                "enable_outgoing": 1,
                "default_outgoing": 1,
                "smtp_server": "localhost",
                "smtp_port": 25,
                "login_id_is_different": 0,
            }
        )
        account.flags.ignore_validate = True
        account.flags.ignore_mandatory = True
        account.insert()

    def test_digest_send_failure_is_recorded_failed_with_the_cause(self):
        self._queue_a_policy_change_4133()
        self._ensure_default_outgoing_account_4133()
        with patch(EMAIL_FACTORY, side_effect=RuntimeError("smtp down 4133")):
            log = self._run_scheduled_4133(DIGEST_METHOD)
        self.assertEqual(log.status, "Failed")
        self.assertIn("smtp down 4133", log.details)

    def test_digest_that_sends_is_complete(self):
        # control: a real queued change reaches the send, which succeeds
        self._queue_a_policy_change_4133()
        service = MagicMock()
        self._ensure_default_outgoing_account_4133()
        with patch(EMAIL_FACTORY, return_value=service):
            log = self._run_scheduled_4133(DIGEST_METHOD)
        self.assertEqual(log.status, "Complete")
        service.send_templated_email.assert_called_once()

    def test_digest_lock_errors_propagate(self):
        self._queue_a_policy_change_4133()
        self._ensure_default_outgoing_account_4133()
        with patch(EMAIL_FACTORY, side_effect=frappe.QueryTimeoutError):
            from verenigingen.verenigingen.doctype.critical_operation_rule.critical_operation_rule import (
                send_security_policy_change_digest,
            )

            with self.assertRaises(frappe.QueryTimeoutError):
                send_security_policy_change_digest()
