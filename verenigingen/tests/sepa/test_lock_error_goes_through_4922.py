"""What is written along with a Payment Entry lets a lock error and a job timeout through (#4922).

A deadlock undoes the Payment Entry as well. A step that logs the error and goes on makes the booking of a
deposit continue with half of its invoices, and report success.
"""

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from rq.timeouts import JobTimeoutException

from verenigingen.services.communication import compatibility, email_configuration_service
from verenigingen.services.communication.email_service import EmailService
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils import background_jobs
from verenigingen.utils.cache_invalidation import CacheInvalidationManager
from verenigingen.utils.security.audit_logging import AuditEventType, SEPAAuditLogger
from verenigingen.verenigingen_payments.services.batch_processing_service import batch_processing_service
from verenigingen.verenigingen_payments.utils import payment_notifications
from verenigingen.verenigingen_payments.utils.bank_transaction_reconciliation import (
    PaymentReconciliationManager,
)

JOBS_4922 = background_jobs.BackgroundJobManager
CACHE_4922 = CacheInvalidationManager


class TestLockErrorGoesThrough4922(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.payment_4922 = frappe._dict(
            doctype="Payment Entry", name="PAY-4922", party_type="Customer", party="CUST-4922", paid_amount=25
        )

    def _assert_goes_through_4922(self, steps):
        """``steps``: (where the error comes from, the function that has the handler)."""
        errors = (frappe.QueryDeadlockError("4922"), frappe.QueryTimeoutError("4922"), JobTimeoutException("4922"))
        for number, ((owner, name), call) in enumerate(steps):
            for error in errors:
                with self.subTest(step=number, source=name, error=type(error).__name__):
                    source = patch.object(owner, name, side_effect=self._once_4922(error, getattr(owner, name)))
                    with source, self.assertRaises(type(error)):
                        call()

    @staticmethod
    def _once_4922(error, real):
        """Raise only the first time: the handler can use the same function to log the error."""
        errors = [error]

        def once(*args, **kwargs):
            if errors:
                raise errors.pop()
            return real(*args, **kwargs)

        return once

    def test_the_audit_log(self):
        log = SEPAAuditLogger()
        kind = next(iter(log.ALERT_THRESHOLDS))
        event = {
            "event_type": "api_call_success",
            "event_id": "4922",
            "timestamp": frappe.utils.now(),
            "severity": "info",
            "user": None,
            "ip_address": None,
            "user_agent": None,
            "session_id": None,
            "referer": None,
            "details": {},
            "sensitive_data": 0,
        }
        threshold = {"count": 1, "window_minutes": 1}
        self._assert_goes_through_4922(
            [
                ((frappe, "get_roles"), lambda: log.log_event("api_call_success", "info", user="Administrator")),
                ((log, "_log_to_file"), lambda: log.log_event("api_call_success", "info", check_alerts=False)),
                ((log, "_is_sepa_event"), lambda: log._store_audit_event(event)),
                ((frappe, "new_doc"), lambda: log._store_sepa_audit_event(event)),
                ((frappe, "new_doc"), lambda: log._store_api_audit_event(event)),
                ((frappe.db, "count"), lambda: log._count_recent_events("api_call_success", 1)),
                (
                    (log, "_count_recent_events"),
                    lambda: log._check_alert_conditions({**event, "event_type": kind.value}),
                ),
                ((log, "log_event"), lambda: log._trigger_security_alert("api_call_success", 1, threshold)),
                (
                    (EmailService, "send_simple_email"),
                    lambda: self._notify_4922(log),
                ),
            ]
        )
        self.assertIn(AuditEventType(kind.value), log.ALERT_THRESHOLDS)
        # Writing to a file has no lock error of the database.
        once = self._once_4922(JobTimeoutException("4922"), log.logger.info)
        with patch.object(log.logger, "info", side_effect=once), self.assertRaises(JobTimeoutException):
            log._log_to_file(event)

    @staticmethod
    def _notify_4922(log):
        with patch(
            "verenigingen.utils.security.audit_logging.resolve_admin_recipients", return_value=["a@example.com"]
        ):
            log._send_security_notification("4922", "api_call_success", 1)

    def test_the_jobs_that_a_payment_starts(self):
        doc = self.payment_4922
        self._assert_goes_through_4922(
            [
                (
                    (background_jobs, "enqueue_payment_history_drain_for_customers"),
                    lambda: background_jobs.queue_member_payment_history_update_handler(doc),
                ),
                (
                    (JOBS_4922, "queue_expense_event_processing"),
                    lambda: background_jobs.queue_expense_event_processing_handler(doc),
                ),
                (
                    (JOBS_4922, "queue_donor_auto_creation"),
                    lambda: background_jobs.queue_donor_auto_creation_handler(doc),
                ),
                ((JOBS_4922, "_enqueue_tracked_job"), lambda: JOBS_4922.queue_expense_event_processing("E", "e")),
                ((JOBS_4922, "_enqueue_tracked_job"), lambda: JOBS_4922.queue_donor_auto_creation("P")),
            ]
        )

    def test_the_mail_and_the_caches(self):
        doc, mail = self.payment_4922, EmailService()
        send = lambda: mail._send_email_internal(["a@example.com"], "4922", "4922")  # noqa: E731
        template = lambda: mail.send_templated_email("4922", ["a@example.com"], {})  # noqa: E731
        self._assert_goes_through_4922(
            [
                ((frappe.db, "get_value"), lambda: payment_notifications.on_payment_submit(doc, None)),
                ((compatibility, "get_email_service"), lambda: compatibility.send_sepa_email("a@example.com", "4922")),
                ((mail, "_has_active_email_account"), send),
                ((mail, "_get_template"), template),
                ((frappe, "get_doc"), lambda: mail._create_communication_record(["a@example.com"], "4922", "4922")),
                ((mail, "_get_config_service"), lambda: mail._record_cooldown("4922", ["a@example.com"])),
                ((email_configuration_service, "get_email_configuration_service"), mail._get_config_service),
                ((frappe.db, "exists"), lambda: mail._get_template("4922")),
                ((frappe, "get_single"), mail._get_default_context),
                ((frappe, "get_single"), mail._load_email_settings),
                ((frappe, "get_all"), mail._has_active_email_account),
                (
                    (CACHE_4922, "_invalidate_direct_caches"),
                    lambda: CACHE_4922.invalidate_on_document_change(doc, "on_submit"),
                ),
                (
                    (CACHE_4922, "_invalidate_member_cache"),
                    lambda: CACHE_4922._invalidate_direct_caches(doc, ["member_data"]),
                ),
                (
                    (CACHE_4922, "_invalidate_related_member_caches"),
                    lambda: CACHE_4922._invalidate_related_caches(doc, ["member_data"]),
                ),
                ((CACHE_4922, "_get_affected_members"), lambda: CACHE_4922._invalidate_financial_caches(doc)),
                ((frappe, "get_value"), lambda: CACHE_4922._invalidate_sepa_cache("M")),
                ((frappe, "get_all"), lambda: CACHE_4922._get_affected_members(doc)),
            ]
        )

    def test_the_comments_of_the_daily_job(self):
        job, line = PaymentReconciliationManager(), SimpleNamespace(name="BT-4922", add_comment=None)
        self._assert_goes_through_4922(
            [
                ((job, "_near_miss_already_recorded"), lambda: job._comment_hold_once("BT-4922", "4922")),
                ((line, "add_comment"), lambda: job._add_comment_without_failing(line, "4922")),
                ((frappe, "get_doc"), lambda: job._mark_transaction_unreconciled({"name": "BT-4922"}, "4922")),
            ]
        )

    def test_mark_as_processed(self):
        """One row fails with a lock error: that is not a verdict on the row, and the batch is not half booked."""
        row = frappe._dict(status="Pending", invoice="INV-4922", name="ROW-4922", amount=25)
        batch = frappe._dict(name="BATCH-4922", docstatus=1, status="Submitted", sepa_file_generated=1, invoices=[row])
        module = "verenigingen.verenigingen_payments.services.batch_processing_service"
        with patch(f"{module}.check_rows_against_file", return_value={"ROW-4922": "in file"}), patch.object(
            batch_processing_service, "refuse_if_rolled_back"
        ), patch.object(batch_processing_service, "_set_invoice_status_after_submit") as verdict:
            self._assert_goes_through_4922(
                [((frappe, "get_doc"), lambda: batch_processing_service.mark_batch_invoices_as_paid(batch))]
            )
        verdict.assert_not_called()
        self._assert_goes_through_4922(
            [((frappe.db, "get_value"), lambda: batch_processing_service._mark_mandate_usage_collected("I"))]
        )
