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

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils import bulk_queue_config
from verenigingen.utils.operation_result import OperationResult
from verenigingen.verenigingen.doctype.member import scheduler as member_scheduler

HISTORY_METHOD = "verenigingen.verenigingen.doctype.member.scheduler.refresh_all_member_financial_histories"
MONITOR_METHOD = "verenigingen.utils.bulk_queue_config.monitor_bulk_queue_health"
DIGEST_METHOD = (
    "verenigingen.verenigingen.doctype.critical_operation_rule.critical_operation_rule."
    "send_security_policy_change_digest"
)
HISTORY_BATCH_FAILED_TITLE = "Member history refresh: members failed"
EMAIL_FACTORY = "verenigingen.services.communication.email_service.get_email_service"
QUEUE_KEY = "security_policy_change_queue"


class TestScheduledJobsVisibleFailures4133(EnhancedTestCase):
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
        # control: the run really processes rows. A fresh site (CI) has no Member with a Customer, so
        # the test creates one instead of relying on whatever the site happens to hold.
        self.create_test_member()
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

    def _queue_policy_changes_4133(self, *names):
        """Queue one change per name, oldest first; returns the raw queue items in that order."""
        frappe.cache().delete_value(QUEUE_KEY)
        raws = []
        for name in names:
            raw = json.dumps(
                {
                    "operation_name": name,
                    "operation_type": "t",
                    "security_level": "critical",
                    "changed_by": "u",
                    "changed_at": "now",
                    "enabled_status": "Yes",
                }
            )
            frappe.cache().lpush(QUEUE_KEY, raw)
            raws.append(raw)
        self.addCleanup(frappe.cache().delete_value, QUEUE_KEY)
        return raws

    def _queue_contents_4133(self):
        """Raw items in the order the next run would pop them (oldest first)."""
        items = [i.decode() if isinstance(i, bytes) else i for i in frappe.cache().lrange(QUEUE_KEY, 0, -1)]
        return list(reversed(items))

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

    def test_digest_factory_exception_is_recorded_failed_with_the_cause(self):
        self._queue_policy_changes_4133("op4133")
        self._ensure_default_outgoing_account_4133()
        with patch(EMAIL_FACTORY, side_effect=RuntimeError("smtp down 4133")):
            log = self._run_scheduled_4133(DIGEST_METHOD)
        self.assertEqual(log.status, "Failed")
        self.assertIn("smtp down 4133", log.details)

    def test_digest_real_service_failures_are_recorded_failed_and_keep_the_queue(self):
        # EmailService.send_templated_email catches everything and returns a failed OperationResult,
        # so the real service (not the factory) must be what is faulted. Two real failure shapes.
        from verenigingen.services.communication.email_service import EmailService

        self._ensure_default_outgoing_account_4133()
        faults = {
            "template missing": patch.object(EmailService, "_get_template", return_value=None),
            "send raises": patch.object(
                EmailService, "_send_email_internal", side_effect=RuntimeError("smtp refused 4133")
            ),
        }
        for label, fault in faults.items():
            with self.subTest(label):
                raws = self._queue_policy_changes_4133("op-a-4133", "op-b-4133")
                with fault:
                    log = self._run_scheduled_4133(DIGEST_METHOD)
                self.assertEqual(log.status, "Failed")
                self.assertIn("Security policy digest not sent", log.details)
                # nothing lost, and still oldest first
                self.assertEqual(self._queue_contents_4133(), raws)

    def test_digest_that_sends_is_complete_and_drains_the_queue(self):
        # control: real queued changes reach the send, which succeeds
        self._queue_policy_changes_4133("op-a-4133", "op-b-4133")
        service = MagicMock()
        service.send_templated_email.return_value = OperationResult.ok({"queued": True})
        self._ensure_default_outgoing_account_4133()
        with patch(EMAIL_FACTORY, return_value=service):
            log = self._run_scheduled_4133(DIGEST_METHOD)
        self.assertEqual(log.status, "Complete")
        service.send_templated_email.assert_called_once()
        self.assertEqual(self._queue_contents_4133(), [])

    def test_digest_without_an_outgoing_account_is_complete_and_keeps_the_queue(self):
        # a configuration state, not a failure: no Failed row, but the changes stay queued
        raws = self._queue_policy_changes_4133("op-a-4133", "op-b-4133")
        frappe.db.set_value("Email Account", {"default_outgoing": 1}, "default_outgoing", 0)
        service = MagicMock()
        with patch(EMAIL_FACTORY, return_value=service):
            log = self._run_scheduled_4133(DIGEST_METHOD)
        self.assertEqual(log.status, "Complete")
        service.send_templated_email.assert_not_called()
        self.assertEqual(self._queue_contents_4133(), raws)

    def _config_service_stub_4133(self, **overrides):
        """Verenigingen Email Configuration boundary: everything permitted unless overridden."""
        stub = MagicMock()
        stub.is_email_enabled.return_value = True
        stub.is_notification_enabled.return_value = True
        stub.get_frappe_notification_for.return_value = None
        stub.check_cooldown.return_value = True
        stub.filter_recipients_by_preferences.side_effect = lambda recipients, **kw: recipients
        for name, value in overrides.items():
            getattr(stub, name).side_effect = None  # a set side_effect would win over return_value
            getattr(stub, name).return_value = value
        return stub

    def _run_digest_with_config_4133(self, config_stub):
        """The REAL EmailService, so the skip result is the one the service really returns."""
        from verenigingen.services.communication.email_service import EmailService

        self._ensure_default_outgoing_account_4133()
        with patch.object(EmailService, "_get_config_service", return_value=config_stub):
            return self._run_scheduled_4133(DIGEST_METHOD)

    def test_digest_skipped_for_transient_or_config_reasons_keeps_the_queue(self):
        # A skipped "success" delivered nothing: cooldown, email globally disabled, recipients opted out.
        cases = {
            "cooldown": self._config_service_stub_4133(check_cooldown=False),
            "email disabled": self._config_service_stub_4133(is_email_enabled=False),
            "opted out": self._config_service_stub_4133(filter_recipients_by_preferences=[]),
        }
        for label, stub in cases.items():
            with self.subTest(label):
                raws = self._queue_policy_changes_4133("op-a-4133", "op-b-4133")
                log = self._run_digest_with_config_4133(stub)
                self.assertEqual(log.status, "Complete")  # skipped, not failed
                self.assertEqual(self._queue_contents_4133(), raws)

    def test_digest_for_a_key_staff_disabled_keeps_the_queue_with_a_ttl(self):
        # Real Verenigingen Email Configuration row, no stub: a disabled row resolves to no recipients, so
        # the digest keeps its changes and the 24h TTL bounds them.
        from verenigingen.tests.payment.test_sepa_literal_recipients import _put_key_row

        raws = self._queue_policy_changes_4133("op-a-4133", "op-b-4133")
        self._ensure_default_outgoing_account_4133()
        self.addCleanup(frappe.clear_cache, doctype="Verenigingen Email Configuration")
        _put_key_row("security_policy_digest", "Role-Based", enabled=0, recipient_roles="System Manager")
        log = self._run_scheduled_4133(DIGEST_METHOD)
        self.assertEqual(log.status, "Complete")
        self.assertEqual(self._queue_contents_4133(), raws)
        self.assertGreater(frappe.cache().ttl(frappe.cache().make_key(QUEUE_KEY)), 0)

    def test_requeue_does_not_extend_the_producers_ttl(self):
        # an unconfigured site re-queues on every run; a fresh 24h each time would make the cap infinite
        self._queue_policy_changes_4133("op-a-4133")
        key = frappe.cache().make_key(QUEUE_KEY)
        frappe.cache().expire_key(QUEUE_KEY, 100)
        frappe.db.set_value("Email Account", {"default_outgoing": 1}, "default_outgoing", 0)
        self._run_scheduled_4133(DIGEST_METHOD)
        self.assertTrue(0 < frappe.cache().ttl(key) <= 100, frappe.cache().ttl(key))

    def test_requeued_digest_changes_get_a_ttl(self):
        # an unconfigured site must not grow the queue forever
        from verenigingen.verenigingen.doctype.critical_operation_rule.critical_operation_rule import (
            QUEUE_TTL_SECONDS,
        )

        self._queue_policy_changes_4133("op-a-4133")
        frappe.db.set_value("Email Account", {"default_outgoing": 1}, "default_outgoing", 0)
        self._run_scheduled_4133(DIGEST_METHOD)
        ttl = frappe.cache().ttl(frappe.cache().make_key(QUEUE_KEY))
        self.assertTrue(0 < ttl <= QUEUE_TTL_SECONDS, ttl)

    def test_digest_lock_errors_propagate_and_keep_the_queue(self):
        raws = self._queue_policy_changes_4133("op4133")
        self._ensure_default_outgoing_account_4133()
        from verenigingen.verenigingen.doctype.critical_operation_rule.critical_operation_rule import (
            send_security_policy_change_digest,
        )

        with patch(EMAIL_FACTORY, side_effect=frappe.QueryTimeoutError):
            with self.assertRaises(frappe.QueryTimeoutError):
                send_security_policy_change_digest()
        self.assertEqual(self._queue_contents_4133(), raws)


class TestMemberHistoryBatchFailures4133(VereningingenTestCase):
    """process_member_history_batch swallowed every per-member error and returned success True.

    Fault seam: `frappe.get_all("Member", ...)` (the job's member listing) is wrapped to return
    chosen rows. A row naming a Member that does not exist makes the REAL `frappe.get_doc` raise
    DoesNotExist, so the per-member failure is genuine; the good member is a real factory Member
    refreshed for real. Everything above the listing is real, including `Scheduled Job Type.execute()`.
    """

    def setUp(self):
        super().setUp()
        self.addCleanup(frappe.db.rollback)
        self.good = self.create_test_member(
            first_name="Batch4133",
            last_name="Good",
            email="batch4133.good@test.invalid",
            status="Active",
        )
        self.good_row = frappe._dict(
            name=self.good.name,
            full_name="Batch4133 Good",
            customer=frappe.db.get_value("Member", self.good.name, "customer"),
        )
        self.assertTrue(self.good_row.customer)
        self.ghosts = [
            frappe._dict(name=f"NO-SUCH-MEMBER-4133-{i}", full_name=f"Ghost {i}", customer="X")
            for i in (1, 2, 3)
        ]
        self.error_log_before = self._history_error_logs_4133()

    def _history_error_logs_4133(self):
        return set(
            frappe.get_all(
                "Error Log", filters={"method": HISTORY_BATCH_FAILED_TITLE}, pluck="name"
            )
        )

    def _new_error_logs_4133(self):
        names = self._history_error_logs_4133() - self.error_log_before
        # Error Log is MyISAM: the rollback does not remove these, so delete them ourselves
        for name in names:
            self.addCleanup(frappe.delete_doc, "Error Log", name, force=True)
        return [frappe.get_doc("Error Log", n) for n in names]

    def _run_job_listing_4133(self, rows):
        real_get_all = frappe.get_all

        def get_all(doctype, *args, **kwargs):
            if doctype == "Member" and "fields" in kwargs and "customer" in str(kwargs.get("filters")):
                return rows
            return real_get_all(doctype, *args, **kwargs)

        frappe.db.set_single_value("Verenigingen Settings", "last_member_history_refresh", None)
        # Mock justified: the member listing is the only seam; get_doc/refresh run for real
        with patch.object(frappe, "get_all", get_all):
            job = frappe.db.get_value("Scheduled Job Type", {"method": HISTORY_METHOD}, "name")
            with patch.object(frappe.db, "commit"), patch.object(frappe.db, "rollback"):
                frappe.get_doc("Scheduled Job Type", job).execute()
        return frappe.db.get_value(
            "Scheduled Job Log",
            {"scheduled_job_type": job},
            ["status", "details"],
            order_by="creation desc",
            as_dict=True,
        )

    def test_every_member_failing_is_recorded_failed_and_names_the_members(self):
        log = self._run_job_listing_4133(self.ghosts)
        self.assertEqual(log.status, "Failed")
        for ghost in self.ghosts:
            self.assertIn(ghost.name, log.details)
        rows = self._new_error_logs_4133()
        self.assertEqual(len(rows), 1)
        for ghost in self.ghosts:
            self.assertIn(ghost.name, rows[0].error)

    def test_some_members_failing_is_complete_still_processes_the_rest_and_logs_once(self):
        rows = [self.ghosts[0], self.good_row, self.ghosts[1], self.ghosts[2]]
        log = self._run_job_listing_4133(rows)
        self.assertEqual(log.status, "Complete")
        logs = self._new_error_logs_4133()
        self.assertEqual(len(logs), 1, "one aggregated row per batch, not one per failed member")
        for ghost in self.ghosts:
            self.assertIn(ghost.name, logs[0].error)
        self.assertNotIn(self.good.name, logs[0].error)

    def test_partial_failure_result_counts_both_and_processes_members_after_a_failure(self):
        result = member_scheduler.process_member_history_batch([self.ghosts[0], self.good_row])
        self.assertTrue(result["success"])
        self.assertEqual(result["processed"], 1)
        self.assertEqual(result["errors"], 1)
        self.assertEqual(result["total"], 2)
        self._new_error_logs_4133()

    def test_a_member_refresh_reporting_failure_counts_as_failed(self):
        # refresh_financial_history can fail by RETURN value as well as by raising
        from verenigingen.verenigingen.doctype.member.member import Member

        failure = {"success": False, "message": "refresh refused 4133"}
        with patch.object(Member, "refresh_financial_history", return_value=failure):
            with self.assertRaises(RuntimeError) as ctx:
                member_scheduler.process_member_history_batch([self.good_row])
        self.assertIn(self.good.name, str(ctx.exception))
        self._new_error_logs_4133()

    def test_lock_errors_propagate_out_of_the_batch(self):
        real_get_doc = frappe.get_doc

        def get_doc(*args, **kwargs):
            if args and args[0] == "Member":
                raise frappe.QueryDeadlockError("1213 4133")
            return real_get_doc(*args, **kwargs)

        # Mock justified: fault injection for a lock error; nothing else is faked
        with patch.object(frappe, "get_doc", get_doc):
            with self.assertRaises(frappe.QueryDeadlockError):
                member_scheduler.process_member_history_batch([self.good_row, self.ghosts[0]])
        self.assertEqual(self._new_error_logs_4133(), [], "a lock error is not logged-and-swallowed")

    def test_clean_run_is_complete_with_no_error_log_row(self):
        log = self._run_job_listing_4133([self.good_row])
        self.assertEqual(log.status, "Complete")
        self.assertEqual(self._new_error_logs_4133(), [])
