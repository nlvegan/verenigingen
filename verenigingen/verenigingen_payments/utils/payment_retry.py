import json
from datetime import timedelta

import frappe
from frappe import _
from frappe.utils import add_days, flt, formatdate, getdate, now_datetime, strip_html, today
from rq.timeouts import BaseTimeoutException

from verenigingen.utils.constants import Roles, is_terminated_member_status
from verenigingen.utils.notification_helpers import resolve_admin_recipients
from verenigingen.utils.operation_result import OperationResult
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    SecurityLevel,
    api_security_framework,
    critical_api,
    high_security_api,
)
from verenigingen.utils.security.authorization_engine import get_authorization_engine
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, rollback_to_savepoint
from verenigingen.utils.validation.iban_validator import derive_bic_from_iban
from verenigingen.verenigingen_payments.core.resilience.job_timeout import (
    exception_chain,
    reraise_if_job_timeout,
)
from verenigingen.verenigingen_payments.services.batch_processing_service import batch_processing_service
from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config
from verenigingen.verenigingen_payments.utils.mandate_candidates import unambiguous_active_mandate
from verenigingen.verenigingen_payments.utils.sepa_constants import (
    batch_status_locks_invoices,
    row_left_out_of_file,
    row_returned_by_bank,
    stranded_batch_exclusion,
)


class PaymentRetryManager:
    """Manages automated retry logic for failed SEPA payments"""

    def __init__(self):
        self.settings = frappe.get_single("Verenigingen Settings")
        self.retry_config = self.get_retry_config()

    def get_retry_config(self):
        """Get retry configuration from settings or use defaults"""
        return {
            "max_retries": getattr(self.settings, "sepa_max_retries", 3),
            "retry_intervals": [3, 7, 14],  # Days between retries
            "skip_weekends": True,
            "skip_holidays": True,
            "retry_time": "10:00:00",  # Best time for SEPA processing
            "escalate_after": 2,  # Escalate after X failures
        }

    @frappe.whitelist()
    @critical_api(operation_type=OperationType.FINANCIAL)
    def schedule_retry(self, failed_invoice, reason_code=None, reason_message=None):
        """Schedule a retry for a failed payment"""
        return self._schedule_retry(failed_invoice, reason_code, reason_message)

    def _schedule_retry(self, failed_invoice, reason_code=None, reason_message=None):
        # Undecorated body: api.payment_dashboard.retry_failed_payment calls this so one manual
        # retry is one audit row and one rate-limit bucket (#2280).

        # The callers authorize before reaching here (a retry is also scheduled on behalf of
        # the invoice's own member, who holds no write access to SEPA Payment Retry, #2596),
        # so the record writes below skip the doc-level permission check.

        # Only a submitted invoice with something still owing can be retried (#2596 review)
        docstatus, outstanding = frappe.db.get_value(
            "Sales Invoice", failed_invoice, ["docstatus", "outstanding_amount"]
        ) or (None, 0)
        if docstatus != 1 or flt(outstanding) <= 0:
            return {"scheduled": False, "message": _("This invoice has no outstanding amount to retry")}

        # Get or create retry record
        retry_record = self.get_or_create_retry_record(failed_invoice)

        # Already escalated: staff were told once; do not escalate (and mail them) again
        if retry_record.status == "Escalated":
            return {"scheduled": False, "message": _("This payment has been escalated for manual review")}

        if retry_record.retry_count >= self.retry_config["max_retries"]:
            self.escalate_payment_failure(retry_record)
            return {"scheduled": False, "message": _("Maximum retry attempts reached. Payment escalated.")}

        # Calculate next retry date
        next_retry_date = self.calculate_next_retry_date(retry_record)

        # Update retry record
        retry_record.retry_count += 1
        retry_record.next_retry_date = next_retry_date
        retry_record.last_failure_reason = reason_code or "Unknown"
        retry_record.last_failure_message = reason_message or "Payment failed"
        retry_record.status = "Scheduled"

        # Add to retry log
        retry_record.append(
            "retry_log",
            {
                "attempt_date": now_datetime(),
                "reason_code": reason_code,
                "reason_message": reason_message,
                "scheduled_retry": next_retry_date,
            },
        )

        retry_record.save(ignore_permissions=True)

        # Create scheduled job
        self.create_retry_job(retry_record)

        # Send notification about scheduled retry
        from verenigingen.verenigingen_payments.utils.sepa_notifications import SEPAMandateNotificationManager

        notification_manager = SEPAMandateNotificationManager()
        notification_manager.send_payment_retry_notification(retry_record)

        return {
            "scheduled": True,
            "next_retry": next_retry_date,
            "attempt_number": retry_record.retry_count,
            "message": _("Payment retry scheduled for {0}").format(next_retry_date),
        }

    def get_or_create_retry_record(self, invoice_name):
        """Get existing retry record or create new one"""
        existing = frappe.db.exists("SEPA Payment Retry", {"invoice": invoice_name})

        if existing:
            return frappe.get_doc("SEPA Payment Retry", existing)

        # Create new retry record
        invoice = frappe.get_doc("Sales Invoice", invoice_name)

        # Find member through Customer link (Sales Invoice -> Customer -> Member)
        member = frappe.db.get_value("Member", {"customer": invoice.customer}, "name")

        # Find active membership for the member (if any)
        membership = None
        if member:
            membership = frappe.db.get_value(
                "Membership", {"member": member, "status": "Active"}, "name", order_by="start_date desc"
            )

        retry_doc = frappe.new_doc("SEPA Payment Retry")
        retry_doc.invoice = invoice_name
        retry_doc.membership = membership  # Can be None if no active membership
        retry_doc.member = member  # Can be None if not linked to a member
        retry_doc.original_amount = invoice.outstanding_amount
        retry_doc.retry_count = 0
        retry_doc.status = "Pending"
        retry_doc.insert(ignore_permissions=True)

        return retry_doc

    def calculate_next_retry_date(self, retry_record):
        """Calculate next retry date based on retry count and configuration"""

        # Get interval for this retry attempt
        interval_index = min(retry_record.retry_count, len(self.retry_config["retry_intervals"]) - 1)
        days_to_add = self.retry_config["retry_intervals"][interval_index]

        # Start from today
        next_date = add_days(today(), days_to_add)

        # Skip weekends if configured
        if self.retry_config["skip_weekends"]:
            next_date = self.get_next_business_day(next_date)

        # Skip holidays if configured
        if self.retry_config["skip_holidays"]:
            next_date = self.skip_holidays(next_date)

        return next_date

    def get_next_business_day(self, date):
        """Get next business day (Mon-Fri)"""
        date_obj = getdate(date)

        # 5 = Saturday, 6 = Sunday
        while date_obj.weekday() >= 5:
            date_obj = date_obj + timedelta(days=1)

        return date_obj

    def skip_holidays(self, date):
        """Skip holidays based on holiday list"""
        holiday_list = getattr(self.settings, "holiday_list", None)

        if not holiday_list:
            return date

        holidays = frappe.get_all(
            "Holiday",
            filters={"parent": holiday_list, "holiday_date": [">=", date]},
            fields=["holiday_date"],
            order_by="holiday_date",
        )

        holiday_dates = [h.holiday_date for h in holidays]

        date_obj = getdate(date)
        while date_obj in holiday_dates:
            date_obj = date_obj + timedelta(days=1)
            # Also check if new date is weekend
            date_obj = self.get_next_business_day(date_obj)

        return date_obj

    def create_retry_job(self, retry_record):
        """Create scheduled job for payment retry"""
        # Use frappe.enqueue instead of Scheduled Job Type which has a different schema
        # This is simpler and doesn't require custom fields on core DocTypes
        retry_record.status = "Scheduled"
        retry_record.save(ignore_permissions=True)

        try:
            frappe.enqueue(
                "verenigingen.verenigingen_payments.utils.payment_retry.execute_payment_retry",
                retry_record=retry_record.name,
                queue="default",
                now=False,
                enqueue_after_commit=True,
            )
        except Exception:
            frappe.log_error("Payment retry enqueue failed", f"Retry record: {retry_record.name}")
            retry_record.status = "Pending"
            retry_record.save(ignore_permissions=True)
            return {"job_scheduled": False, "retry_record": retry_record.name}

        return {"job_scheduled": True, "retry_record": retry_record.name}

    def escalate_payment_failure(self, retry_record):
        """Escalate payment failure after max retries"""
        # schedule_retry re-enters here for every failure after exhaustion; the member is
        # told once per exhausted payment, so remember whether this record already was (#3103).
        already_escalated = retry_record.status == "Escalated"
        retry_record.status = "Escalated"
        retry_record.escalated_on = now_datetime()
        retry_record.save(ignore_permissions=True)

        # Send notification to administrators
        self.send_escalation_notification(retry_record)

        if not already_escalated:
            self.send_member_exhaustion_notification(retry_record)

        # Audit trail. The membership is nullable on the record (only an Active
        # membership is stored), so a lapsed member's escalation is noted on the
        # retry record itself instead of raising after the status was already set (#2590).
        comment = (
            f"Payment retry failed after {retry_record.retry_count} attempts. Escalated for manual review."
        )
        if retry_record.membership:
            membership = frappe.get_doc("Membership", retry_record.membership)
            membership.add_comment("Comment", comment)
            membership.save(ignore_permissions=True)
        else:
            retry_record.add_comment("Comment", comment)

    def send_member_exhaustion_notification(self, retry_record):
        """Tell the member their payment failed for good (maintainer ruling on #3103: members
        are mailed on retry exhaustion only, never on an individual failure).

        A failed member mail must not undo the escalation, so it is logged, not raised.
        """
        if not retry_record.member:
            return
        try:
            member = frappe.get_doc("Member", retry_record.member)
            # A collection submitted before the termination can still bounce after it (#4648)
            if not member.email or is_terminated_member_status(member.status):
                return
            from verenigingen.services.communication.email_service import get_email_service

            result = get_email_service().send_templated_email(
                template_name="payment_failure_final",
                recipients=[member.email],
                context={
                    "member": member,
                    "failure_count": retry_record.retry_count,
                    "payment_status": "failed",
                    "amount": flt(retry_record.original_amount),
                    "next_payment_date": member.next_payment_date,
                    "company": get_mollie_config().get_default_company(),
                },
                reference_doctype="Member",
                reference_name=member.name,
                notification_key="payment_failure_final",
            )
            if not result.success:
                frappe.log_error(
                    title="Payment failure member notification",
                    message=f"Member {member.name}, invoice {retry_record.invoice}: {result.error_message}",
                )
        except NON_RESUMABLE_DB_ERRORS:
            # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception:
            frappe.log_error(
                title="Payment failure member notification",
                message=f"Member {retry_record.member}, invoice {retry_record.invoice}\n{frappe.get_traceback()}",
            )

    def send_escalation_notification(self, retry_record):
        """Send notification about escalated payment failure"""
        # `member` is nullable on the record (a Customer without a linked Member), and
        # escalation is the step that must still reach staff then (#2590).
        member = frappe.get_doc("Member", retry_record.member) if retry_record.member else None
        if member:
            subject_name = member.full_name
            reference_doctype, reference_name = "Member", member.name
            who = f"Member: {member.full_name} (ID: {member.name})."
        else:
            customer = frappe.db.get_value("Sales Invoice", retry_record.invoice, "customer")
            subject_name = customer or retry_record.invoice
            reference_doctype, reference_name = "Sales Invoice", retry_record.invoice
            who = f"No member is linked to this invoice (Customer: {customer}, Invoice: {retry_record.invoice})."

        # The payment_failure_final key's own recipients come first (Verenigingen Email
        # Configuration), then enabled Verenigingen Staff; Administrator is never one (#2036).
        recipients = resolve_admin_recipients(
            notification_key="payment_failure_final",
            default_roles=[Roles.VERENIGINGEN_STAFF],
            exclude_users=("Administrator",),
            key_first=True,
        )
        if not recipients:
            frappe.log_error(
                title="Payment retry escalation recipients",
                message=f"Escalation for {reference_doctype} {reference_name} was not sent: no recipient is configured "
                "for payment_failure_final and no enabled user holds the Verenigingen Staff role.",
            )

        if recipients:
            # MIGRATED: Use unified EmailService with payment notification template
            from verenigingen.services.communication.email_service import get_email_service

            email_service = get_email_service()

            context = {
                "member_name": Roles.VERENIGINGEN_STAFF,
                "notification_message": f"Payment collection has failed after {retry_record.retry_count} attempts for {subject_name}.",
                "payment_reference": retry_record.invoice,
                "amount": f"€{retry_record.original_amount}",
                "payment_date": str(frappe.utils.today()),
                "payment_method": "Failed Payment Retry",
                "action_required": f"{who} Last Failure Reason: {retry_record.last_failure_reason}. Total Attempts: {retry_record.retry_count}.",
                "next_steps": "Please review and take manual action to resolve the payment failure.",
                "company": get_mollie_config().get_default_company(),
            }

            email_service.send_templated_email(
                template_name="payment_notification",
                recipients=recipients,
                context=context,
                subject_override=f"Payment Failure Escalation - {subject_name}",
                reference_doctype=reference_doctype,
                reference_name=reference_name,
                priority="high",
                notification_key="payment_failure_final",
            )


def _invoice_in_open_batch(invoice_name):
    """Return True if the invoice sits in a batch that could still collect it.

    Mirrors the exclusion the monthly flow applies in
    ``SEPAMandateService.get_sepa_invoices_with_mandates``. Used as the
    double-charge guard in ``execute_payment_retry``.

    "Could still collect" is narrower than "not cancelled", and the difference is
    the whole point. A batch whose submit failed stays behind as a committed draft,
    and under a plain ``docstatus != 2`` test it holds its invoices hostage from
    every future attempt -- the daily sweep, the enqueued job and the desk button
    alike -- permanently. Measured on veg11: 8 such drafts, no SEPA file, over two
    months old.

    ``before_submit`` refuses a batch whose ``batch_date`` is before today, so a
    DRAFT dated in the past can never be submitted through the real path and can
    never charge anyone. Those, and only those, stop blocking.

    Deliberately still blocking:

    * anything submitted (``docstatus = 1``) -- it is collecting;
    * a draft dated today or later -- the monthly flow leaves exactly these while
      ``auto_submit_sepa_batches`` is 0, which is the default, and a human submits
      them later. Letting a retry through here would open the double-charge window
      this guard exists to close;
    * a draft that already generated a SEPA file, whatever its date -- the file may
      have been downloaded and taken to the bank by hand, and nothing in this system
      would know.

    ``today`` is the SITE's calendar day, passed as a parameter rather than left to
    the database's ``CURDATE()``: the two name different days for hours of every day
    and ``before_submit`` judges on the site's (#628).
    """
    return bool(_open_batch_of_invoice(invoice_name))


def _open_batch_of_invoice(invoice_name, other_than=""):
    """The batch meant by ``_invoice_in_open_batch`` (name, batch_description), or None."""
    batches = frappe.db.sql(
        """
        SELECT ddb.name, ddb.batch_description
        FROM `tabDirect Debit Batch Invoice` ddi
        JOIN `tabDirect Debit Batch` ddb ON ddi.parent = ddb.name
        WHERE ddi.invoice = %(invoice)s
          AND ddb.name != %(other_than)s
          AND ddb.docstatus != 2
          AND {stranded}
        ORDER BY ddb.docstatus DESC, ddb.name
        LIMIT 1
        """.format(
            stranded=stranded_batch_exclusion("ddb")
        ),
        {"invoice": invoice_name, "other_than": other_than, "today": getdate(today())},
        as_dict=True,
    )
    return batches[0] if batches else None


def batches_that_may_also_collect(invoice_name, payment_entry_name) -> list:
    """The batches that may still collect an invoice which this payment settled in full (#4997).

    ``_open_batch_of_invoice`` does not fit: it gives one batch, and it leaves out a cancelled batch, and a
    draft with only a message number once its date has passed. A batch whose own booking is this payment, or
    that was booked in full before, collects nothing more.
    """
    rows = frappe.get_all(
        "Direct Debit Batch Invoice",
        filters={"invoice": invoice_name},
        fields=["name", "parent", "invoice", "amount", "status", "result_code"],
        order_by="parent",
    )
    batches = []
    for row in rows:
        if row_left_out_of_file(row.status, row.result_code) or row_returned_by_bank(
            row.status, row.result_code
        ):
            continue
        batch = frappe.db.get_value(
            "Direct Debit Batch",
            row.parent,
            [
                "name",
                "docstatus",
                "status",
                "sepa_file_generated",
                "sepa_file",
                "sepa_message_id",
                "submitted_on",
            ],
            as_dict=True,
        )
        if not batch:
            continue
        # Cancelling a batch or rolling it back does not take its file back from the bank.
        collecting = batch.docstatus == 1 and batch_status_locks_invoices(batch.status, batch.docstatus)
        if not collecting and not _may_be_at_the_bank(batch):
            continue
        booked_by, certain = batch_processing_service.payment_entries_that_collected(row)
        if certain and payment_entry_name in booked_by:
            continue
        if batch_processing_service.row_is_booked_in_full(row):
            continue
        batches.append(batch.name)
    return batches


# Cap for one daily sweep. See the comment at the query for why an unbounded
# get_all on a 300s queue is the wrong shape for a path that moves money.
DAILY_RETRY_SWEEP_LIMIT = 200


def _defer_retry_for_undeterminable_sequence_type(retry_doc, invoice_name, mandate_name):
    """Skip this retry run without guessing a SeqTp, but do not give the retry up (#2716).

    This is a failure on OUR side (the sequence-type lookup), not a failed collection
    attempt by the member, so it is NOT charged to the member's retry budget: `retry_count`
    is left alone and the record is never escalated for it (ruling, 2026-11-18). The record
    stays Scheduled and is pushed out on the normal schedule via `calculate_next_retry_date`,
    which is keyed on `retry_count`. Because the count is deliberately unchanged, a deferral
    waits `retry_intervals[min(retry_count, last)]`, the same wait the schedule applies after
    an attempt at this stage, so a persistent failure re-runs every few days, not daily.
    `last_retry_date` = today keeps it from re-running (and re-logging) within today.
    """
    from verenigingen.verenigingen_payments.utils.sepa_utilities import BatchLoggingUtilities

    BatchLoggingUtilities.record_undeterminable_sequence_type(None, invoice_name, mandate_name)
    retry_doc.last_retry_date = today()
    retry_doc.next_retry_date = PaymentRetryManager().calculate_next_retry_date(retry_doc)
    retry_doc.add_comment(
        "Comment",
        f"The SEPA sequence type (FRST/RCUR) of mandate {mandate_name} could not be determined for "
        f"invoice {invoice_name}; no batch was created. Not counted as a retry attempt; "
        f"next try {retry_doc.next_retry_date}. See the Error Log.",
    )
    retry_doc.status = "Scheduled"
    retry_doc.save()


# How a batch made by a retry is recognised later: nothing else links the two.
RETRY_BATCH_DESCRIPTION_PREFIX = "Retry payment for "


def _error_text(error):
    return strip_html(str(error)) or type(error).__name__


def _interruption_in(error):
    """The lock error or job timeout behind this error, or None.

    Several steps of the submit raise a ValidationError of their own for it, such as the file generation.
    """
    interruptions = (*NON_RESUMABLE_DB_ERRORS, BaseTimeoutException)
    return next((e for e in exception_chain(error) if isinstance(e, interruptions)), None)


def _made_by_a_retry(batch):
    return (batch.batch_description or "").startswith(RETRY_BATCH_DESCRIPTION_PREFIX)


def _may_be_at_the_bank(batch):
    """True when a SEPA file was ever made for this batch.

    A message id without a file counts as a file, as everywhere else (#4741).
    """
    return bool(
        batch.sepa_file_generated
        or batch.sepa_file
        or batch.sepa_message_id
        or batch.submitted_on
        or frappe.db.exists("SEPA Batch Upload Log", {"batch_name": batch.name})
    )


def _batch_is_as_the_retry_left_it(batch, retry_doc):
    """True when this batch was made by this retry, never submitted, has no file, and nobody touched it.

    Both documents must have been read with a lock.
    """
    return bool(
        retry_doc.status == "Retried"
        and batch.docstatus == 0
        and not _may_be_at_the_bank(batch)
        and _made_by_a_retry(batch)
        and [row.invoice for row in batch.invoices] == [retry_doc.invoice]
        and retry_doc.last_retry_date
        and getdate(batch.batch_date) == getdate(retry_doc.last_retry_date)
        and batch.modified == batch.creation
    )


def _lock_batch_and_retry(batch_name, retry_name):
    """Both documents, read with a lock. The batch is None when it no longer exists."""
    # First the lock: an ordinary read would fix a snapshot from before a submit it then waits for.
    batch = None
    if frappe.db.get_value("Direct Debit Batch", batch_name, "name", for_update=True):
        batch = frappe.get_doc("Direct Debit Batch", batch_name, for_update=True)
    return batch, frappe.get_doc("SEPA Payment Retry", retry_name, for_update=True)


def _cancel_unsubmitted_batch(batch):
    batch.discard()
    batch.db_set("status", "Cancelled")


def _reopen_unsubmitted_retry(retry_name, batch_name, reason):
    """Undo the fence of a retry whose batch was never submitted (#4732). Returns whether it did.

    The batch is discarded in the same transaction. A person who is submitting it holds its row lock, so
    this waits and then sees a submitted batch; one who comes later finds a cancelled batch. So the
    invoice is never free while the batch can still be submitted.

    The caller must start a new transaction first and commit afterwards.
    """
    batch, retry_doc = _lock_batch_and_retry(batch_name, retry_name)
    if not batch or not _batch_is_as_the_retry_left_it(batch, retry_doc):
        return False

    _cancel_unsubmitted_batch(batch)

    message = _(
        "The retry of {0} was interrupted and nothing was collected. Its Direct Debit Batch {1} was never "
        "submitted and is now cancelled. The next daily run tries again, or use Retry Now. Reason: {2}"
    ).format(formatdate(retry_doc.last_retry_date), batch.name, reason)
    retry_doc.status = "Scheduled"
    retry_doc.last_retry_date = None
    # Interrupted retries go last in the daily run, in the order of this date.
    retry_doc.next_retry_date = today()
    retry_doc.last_error = message
    retry_doc.save()
    retry_doc.add_comment("Comment", message)
    return True


def _settle_interrupted_retry(retry_name, batch_name, error):
    """Record what a lock error or a job timeout after the fence left behind (#4732).

    Never raises for a failure of its own: the caller raises the original error, and the daily run repairs
    a record that could not be settled here.
    """
    try:
        # A deadlock already undid everything since the fence; after a lock timeout or a job timeout a
        # half-done submit is still open.
        frappe.db.rollback()
        if not _reopen_unsubmitted_retry(retry_name, batch_name, _error_text(error)):
            _batch, retry_doc = _lock_batch_and_retry(batch_name, retry_name)
            if retry_doc.status == "Retried" and not _taken_over_by_another_run(batch_name, retry_doc):
                retry_doc.status = "Error"
                retry_doc.last_error = _retry_error_result(batch_name, error).error_message
                retry_doc.save()
        frappe.db.commit()
    except Exception as settle_error:  # non-resumable-ok: the caller raises the original
        frappe.db.rollback()
        reraise_if_job_timeout(settle_error)
        frappe.log_error(
            title="Interrupted payment retry not settled",
            message=f"SEPA Payment Retry {retry_name}, batch {batch_name}\n{frappe.get_traceback()}",
        )


def _taken_over_by_another_run(batch_name, retry_doc):
    """True when the daily run cancelled the batch of this slow process and made a new one (#4732)."""
    newer = _open_batch_of_invoice(retry_doc.invoice, other_than=batch_name)
    return bool(newer and _made_by_a_retry(newer))


def _report_stopped_retry(retry_name, batch_name, held_by):
    """Tell staff what to do with a stopped retry that cannot be tried again (#4732).

    It becomes "Error" when its own batch collected nothing. When a file was made, the member may have been
    debited: then only "Last Error" is written, once.
    """
    batch, retry_doc = _lock_batch_and_retry(batch_name, retry_name)
    if not batch or batch.docstatus != 0 or retry_doc.status != "Retried":
        return

    retry_date = formatdate(retry_doc.last_retry_date)
    if _may_be_at_the_bank(batch):
        message = _(
            "The retry of {0} was interrupted. Its Direct Debit Batch {1} is a draft, but a SEPA file was made "
            "for it, so it may already be at the bank. Check that with the bank first, and do not collect "
            "this invoice again before that."
        ).format(retry_date, batch.name)
        if retry_doc.last_error == message:
            return
    else:
        message = _stopped_without_collecting(batch, retry_doc, retry_date, held_by)
        retry_doc.status = "Error"
    retry_doc.last_error = message
    retry_doc.save()
    retry_doc.add_comment("Comment", message)


def _stopped_without_collecting(batch, retry_doc, retry_date, held_by):
    """The message for staff. Cancels the draft when another batch holds the invoice and nobody changed it."""
    if not held_by:
        return _(
            "The retry of {0} was interrupted and nothing was collected. Its Direct Debit Batch {1} is still a "
            "draft and was changed afterwards. Submit that batch or discard it. If its date has passed, change its "
            "date first. After discarding it, set the status of this retry to Scheduled to try again."
        ).format(retry_date, batch.name)
    if not _batch_is_as_the_retry_left_it(batch, retry_doc):
        return _(
            "The retry of {0} was interrupted and its Direct Debit Batch {1} was never submitted. The invoice is "
            "in Direct Debit Batch {2}, which may collect it. Discard {1}, and check {2} before collecting again."
        ).format(retry_date, batch.name, held_by)
    _cancel_unsubmitted_batch(batch)
    return _(
        "The retry of {0} was interrupted. Its Direct Debit Batch {1} was never submitted and is now cancelled. "
        "The invoice is in Direct Debit Batch {2}, which may collect it. Check {2} before collecting again."
    ).format(retry_date, batch.name, held_by)


def _repair_stopped_retry(row):
    """Returns whether the retry was reopened. Every step is a new transaction, so it sees the latest rows."""
    frappe.db.commit()
    held_by = _open_batch_of_invoice(row.invoice, other_than=row.batch)
    frappe.db.commit()
    reopened = not held_by and _reopen_unsubmitted_retry(
        row.name, row.batch, _("the process stopped halfway")
    )
    if not reopened:
        _report_stopped_retry(row.name, row.batch, held_by.name if held_by else None)
    frappe.db.commit()
    return reopened


def _repair_retries_that_stopped_halfway():
    """Repair the retries of an earlier day whose process died between the fence and the submit (#4732).

    Only from an earlier day: a retry of today may still be running. One whose invoice has been paid is left
    alone. The draft is recognised by its creation, as staff can change its date; a retry with a submitted
    batch of its own did not stop. Returns how many were reopened and how many failed.
    """
    stranded = frappe.db.sql(
        """
        SELECT retry.name, retry.invoice, ddb.name AS batch
        FROM `tabSEPA Payment Retry` retry
        JOIN `tabSales Invoice` si ON si.name = retry.invoice
        JOIN `tabDirect Debit Batch Invoice` ddi ON ddi.invoice = retry.invoice
        JOIN `tabDirect Debit Batch` ddb ON ddb.name = ddi.parent
        WHERE retry.status = 'Retried'
          AND retry.last_retry_date < %(today)s
          AND si.docstatus = 1 AND si.outstanding_amount > 0
          AND ddb.docstatus = 0
          AND ddb.creation >= retry.last_retry_date
          AND ddb.batch_description LIKE %(description)s
          AND NOT EXISTS (
            SELECT 1
            FROM `tabDirect Debit Batch Invoice` own_row
            JOIN `tabDirect Debit Batch` own ON own.name = own_row.parent
            WHERE own_row.invoice = retry.invoice
              AND own.docstatus = 1
              AND own.creation >= retry.last_retry_date
              AND own.batch_description LIKE %(description)s
          )
        ORDER BY
          (IFNULL(ddb.sepa_file_generated, 0) = 1 OR IFNULL(ddb.sepa_message_id, '') != ''),
          retry.last_retry_date, retry.name
        LIMIT %(limit)s
        """,
        {
            "today": getdate(today()),
            "description": f"{RETRY_BATCH_DESCRIPTION_PREFIX}%",
            "limit": DAILY_RETRY_SWEEP_LIMIT,
        },
        as_dict=True,
    )
    reopened = errors = 0
    for row in stranded:
        try:
            reopened += _repair_stopped_retry(row)
        except Exception as e:  # non-resumable-ok: one record per transaction, and it is rolled back here
            frappe.db.rollback()
            reraise_if_job_timeout(e)
            errors += 1
            frappe.log_error(
                title=f"Stopped payment retry not repaired: {row.name}",
                message=frappe.get_traceback(with_context=True),
            )
    return reopened, errors


def _retry_error_result(batch_name, error):
    """Say what an unexpectedly failed retry left behind, read back from the database (#4659).

    The failure can come before the batch exists, inside its submit (the fence already committed the
    draft), or after a commit inside the submit, when the batch stays submitted.
    """
    reason = _error_text(error)
    # Locked, so that it sees a submit by a person that was committed after this transaction's snapshot.
    batch = (
        frappe.db.get_value(
            "Direct Debit Batch",
            batch_name,
            ["name", "docstatus", "sepa_file_generated", "sepa_file", "sepa_message_id", "submitted_on"],
            as_dict=True,
            for_update=True,
        )
        if batch_name
        else None
    )
    if not batch:
        message = _("The retry failed and no Direct Debit Batch was created. Reason: {0}").format(reason)
        return OperationResult.fail(message, error_code="RETRY_ERROR_NO_BATCH")
    if batch.docstatus == 0:
        message = _(
            "The retry failed: Direct Debit Batch {0} was created but not submitted, and is left as a draft. "
            "Reason: {1}"
        ).format(batch_name, reason)
        return OperationResult.fail(message, error_code="RETRY_ERROR_DRAFT_BATCH", batch=batch_name)
    if batch.docstatus == 2 and not _may_be_at_the_bank(batch):
        message = _(
            "The retry failed and nothing was collected: Direct Debit Batch {0} was cancelled before it was "
            "submitted. To try again, set the status of this retry to Scheduled; it then runs from tomorrow. "
            "Reason: {1}"
        ).format(batch_name, reason)
        return OperationResult.fail(message, error_code="RETRY_ERROR_BATCH_CANCELLED", batch=batch_name)
    message = _(
        "An error occurred, but Direct Debit Batch {0} is no longer a draft and may be collected. "
        "Check that batch before retrying. Reason: {1}"
    ).format(batch_name, reason)
    return OperationResult.fail(message, error_code="RETRY_ERROR_BATCH_SUBMITTED", batch=batch_name)


def _admits_staff_profile(**_ignored) -> bool:
    """Tier bypass for ``execute_payment_retry`` only: the Staff Role Profile (ruling on #4742).

    The profile and not the role, because a bare role never clears CRITICAL. It names the caller;
    write access to the record is checked in the endpoint, for every caller.
    """
    profiles = get_authorization_engine().get_user_role_profiles(frappe.session.user, raise_on_error=True)
    return Roles.VERENIGINGEN_STAFF in profiles


# critical_api plus the Staff exception; every other CRITICAL protection still applies to Staff.
@frappe.whitelist()
@api_security_framework(
    security_level=SecurityLevel.CRITICAL,
    operation_type=OperationType.FINANCIAL,
    audit_level="detailed",
    alternative_admission=_admits_staff_profile,
)
def execute_payment_retry(retry_record=None):
    """Execute a scheduled payment retry and report what was done.

    Returns an OperationResult that succeeds only when a batch was submitted; every other outcome
    is a failure with its own `error_code` (#4659). The daily sweep and the queued job ignore it.
    """
    if not retry_record:
        return

    retry_doc = frappe.get_doc("SEPA Payment Retry", retry_record)
    retry_doc.check_permission("write")

    # A member who has quit, died or been banned is not collected from, however the retry got
    # scheduled (#4648). Only a retry that could still collect is rewritten: Pending (waiting to be
    # scheduled), Scheduled (the sweep takes it) and Error (can be re-armed). Retried, Failed,
    # Escalated and Resolved are finished and keep their status.
    if is_terminated_member_status(frappe.db.get_value("Member", retry_doc.member, "status")):
        if retry_doc.status not in ("Pending", "Scheduled", "Error"):
            return OperationResult.fail(
                _("Not retried: the member is terminated. This retry is {0} and was left as it is.").format(
                    _(retry_doc.status)
                ),
                error_code="RETRY_MEMBER_TERMINATED",
            )
        retry_doc.status = "Failed"
        retry_doc.last_error = None  # it can still promise another try (#4732)
        retry_doc.add_comment(
            "Comment", "Member is terminated; the retry was not collected and no batch was created."
        )
        retry_doc.save()
        return OperationResult.fail(
            _("Not retried: the member is terminated. The retry is now marked Failed."),
            error_code="RETRY_MEMBER_TERMINATED",
        )

    # The sweep selects Scheduled records only, but a form opened earlier still offers "Retry Now"
    # after the record was resolved or escalated, and that must not collect.
    if retry_doc.status != "Scheduled":
        return OperationResult.fail(
            _("Nothing was done: only a scheduled retry can be carried out. Its status is {0}.").format(
                _(retry_doc.status)
            ),
            error_code="RETRY_NOT_SCHEDULED",
        )

    # Not yet due. The guard is one-sided on purpose: a retry must never run
    # BEFORE its scheduled date, but an OVERDUE one must still run. The daily
    # sweep selects next_retry_date <= today so that a date the scheduler missed
    # (an outage, a timezone day-roll) is picked up on the next run; an equality
    # test here would silently drop exactly the records the sweep exists to
    # rescue, which is #622 narrowed rather than fixed.
    if getdate(retry_doc.next_retry_date) > getdate(today()):
        return OperationResult.fail(
            _("Nothing was done: this retry is not due until {0}.").format(
                formatdate(retry_doc.next_retry_date)
            ),
            error_code="RETRY_NOT_DUE",
        )

    # Check if already processed today
    if retry_doc.last_retry_date and getdate(retry_doc.last_retry_date) == getdate(today()):
        return OperationResult.fail(
            _("Nothing was done: this retry was already processed today. Its status is {0}.").format(
                _(retry_doc.status)
            ),
            error_code="RETRY_ALREADY_PROCESSED_TODAY",
        )

    batch = None
    fenced = False
    try:
        # Get invoice and create new direct debit batch
        invoice = frappe.get_doc("Sales Invoice", retry_doc.invoice)
        membership = frappe.get_doc("Membership", retry_doc.membership)
        member = frappe.get_doc("Member", retry_doc.member)

        # The member's single Active MEMBERSHIP mandate. This retries a membership
        # invoice -- the Membership document is loaded two lines above -- and the
        # mandate chosen here supplies the `iban` that is debited by the batch this
        # function SUBMITS, so it must not be a guess.
        #
        # It was `member.get_active_sepa_mandates()[0]`: `order_by="creation desc"`
        # with no purpose filter, taking the first row. A member may legitimately
        # hold an Active membership mandate and an Active donation mandate at once
        # (#584), so for that member this debited whichever account was registered
        # most recently (#605). `unambiguous_active_mandate` filters by purpose and
        # REFUSES rather than orders when a choice remains.
        choice = unambiguous_active_mandate(member.name, "Payment retry mandate resolution")
        if not choice:
            retry_doc.status = "Failed"
            retry_doc.last_error = None  # it can still promise another try (#4732)
            # A refusal is not "none found". Collapsing the two is how #581 billed a
            # member a third period: an operator reading "no mandate" creates one,
            # which makes the ambiguity worse rather than resolving it.
            retry_doc.add_comment(
                "Comment",
                "Member has more than one Active SEPA mandate for memberships; "
                "cancel all but one before this retry can be collected."
                if choice.is_ambiguous
                else "No active SEPA mandate found",
            )
            retry_doc.save()
            if choice.is_ambiguous:
                return OperationResult.fail(
                    _(
                        "Not retried: the member has more than one active SEPA mandate for memberships. "
                        "Cancel all but one. The retry is now marked Failed."
                    ),
                    error_code="RETRY_AMBIGUOUS_MANDATE",
                )
            return OperationResult.fail(
                _(
                    "Not retried: the member has no active SEPA mandate for memberships. "
                    "The retry is now marked Failed."
                ),
                error_code="RETRY_NO_MANDATE",
            )

        mandate = frappe.get_doc("SEPA Mandate", choice.mandate["name"])

        # IDEMPOTENCY GUARD: refuse to create a second Direct Debit Batch for an
        # invoice that is already in a live (non-cancelled) batch. This submitted
        # path MOVES MONEY, so a redelivered RQ job, a manual re-run, or a crash
        # between batch.submit() and the last_retry_date save below could
        # otherwise debit the member twice. Mirrors the exclusion the monthly
        # batch flow applies in SEPAMandateService.get_sepa_invoices_with_mandates
        # (Direct Debit Batch Invoice -> Direct Debit Batch, via the shared
        # stranded_batch_exclusion predicate).
        if _invoice_in_open_batch(invoice.name):
            retry_doc.last_retry_date = today()
            retry_doc.status = "Failed"
            retry_doc.last_error = None
            retry_doc.add_comment(
                "Comment",
                "Invoice already present in an open Direct Debit Batch; "
                "skipped retry to avoid a double charge.",
            )
            retry_doc.save()
            return OperationResult.fail(
                _(
                    "Not retried: the invoice is already in an open Direct Debit Batch, and retrying could "
                    "charge the member twice. The retry is now marked Failed."
                ),
                error_code="RETRY_INVOICE_IN_OPEN_BATCH",
            )

        # Derive the SEPA sequence type from the mandate's collection history
        # instead of hardcoding RCUR: a retry of an invoice whose mandate has
        # never had a successfully Collected usage (or was renewed since) must be
        # FRST, not RCUR. Reuse the shared helper used by the batch processor.
        from verenigingen.verenigingen_payments.doctype.sepa_mandate_usage.sepa_mandate_usage import (
            get_mandate_sequence_type,
        )

        sequence_info = get_mandate_sequence_type(mandate.name, invoice.name)
        if sequence_info.get("error"):
            _defer_retry_for_undeterminable_sequence_type(retry_doc, invoice.name, mandate.name)
            return OperationResult.fail(
                _(
                    "Not retried: the SEPA sequence type of the mandate could not be determined. "
                    "The retry is postponed to {0}; see the Error Log."
                ).format(formatdate(retry_doc.next_retry_date)),
                error_code="RETRY_DEFERRED",
            )
        sequence_type = sequence_info["sequence_type"]

        # Create single invoice batch for retry
        batch = frappe.new_doc("Direct Debit Batch")
        batch.batch_date = today()
        batch.batch_type = "CORE"  # SEPA scheme
        batch.sequence_type = sequence_type  # SeqTp derived from mandate usage
        batch.batch_description = (
            f"{RETRY_BATCH_DESCRIPTION_PREFIX}{member.full_name} - Attempt {retry_doc.retry_count}"
        )

        # Add invoice to batch
        batch.append(
            "invoices",
            {
                "invoice": invoice.name,
                "membership": membership.name,
                "member": member.name,
                "member_name": member.full_name,
                "amount": invoice.outstanding_amount,
                "currency": invoice.currency,
                "iban": mandate.iban,
                "bic": mandate.bic or derive_bic_from_iban(mandate.iban),
                "mandate_reference": mandate.mandate_id,
                "mandate_sign_date": mandate.sign_date,
                "sequence_type": sequence_type,
            },
        )

        batch.insert()

        # Fence concurrent runs BEFORE submit: record the terminal retry state and
        # commit so that a redelivered/duplicate job sees last_retry_date == today
        # (guarded out above) and the just-created batch is visible to the
        # open-batch check. Submit only after the fence is durably in place.
        retry_doc.last_retry_date = today()
        retry_doc.status = "Retried"
        retry_doc.last_error = None
        retry_doc.save()
        fenced = True  # before the commit: a timeout can arrive just after it
        frappe.db.commit()

        # Scope the undo to the submit. Rolling the whole transaction back here
        # would also discard what the caller had not committed yet.
        frappe.db.savepoint("retry_submit")
        batch.submit()

        # Safety net: if code in the submit ever hides a deadlock, the submit is undone (#4732), so ask the
        # database. Then commit: what follows, such as the audit row of this function, can no longer undo it.
        if frappe.db.get_value("Direct Debit Batch", batch.name, "docstatus") != 1:
            raise frappe.QueryDeadlockError(_("the database undid the submit of the batch"))
        frappe.db.commit()

        # Log the retry
        frappe.logger().info(f"Payment retry executed for invoice {invoice.name}")

    except NON_RESUMABLE_DB_ERRORS as e:
        # Not a verdict on this record, so let it propagate (#481, #561). Before the fence nothing is
        # stored: the record stays Scheduled and a later run picks it up. After the fence it is stored as
        # Retried, so that has to be put right first (#4732).
        if fenced:
            _settle_interrupted_retry(retry_doc.name, batch.name, e)
        raise
    except Exception as e:
        # The same for a job timeout, and for either of them inside another error.
        interruption = _interruption_in(e)
        if interruption:
            if fenced:
                _settle_interrupted_retry(retry_doc.name, batch.name, interruption)
            raise interruption
        # Undo only what submit() got through. The batch it created stays behind as
        # a draft dated today; it stops blocking the invoice once that date passes,
        # because _invoice_in_open_batch ignores a fileless draft whose batch_date is
        # in the past. That is why this handler no longer deletes anything, and why
        # it needs no ignore_permissions bypass.
        # rollback_to_savepoint, not a raw frappe.db.rollback: ROLLBACK TO SAVEPOINT
        # raises 1305 when the savepoint is gone -- a 1213 deadlock discards the whole
        # transaction's savepoints, and any nested commit clears the stack -- and a raise
        # from inside an `except` REPLACES the error being handled. The batch's own
        # generation path is exactly the kind of helper that can commit internally (#561).
        rollback_to_savepoint("retry_submit")
        frappe.log_error(f"Payment retry failed: {str(e)}", "Payment Retry Error")
        retry_doc.status = "Error"
        result = _retry_error_result(batch.name if batch else None, e)
        retry_doc.last_error = result.error_message
        retry_doc.save()
        return result

    # Outside the `try`: once the batch is submitted, a failure to report it must not mark it Error.
    message = _("Payment retried: Direct Debit Batch {0} was created and submitted.").format(batch.name)
    has_file = bool(batch.sepa_file_generated)
    if not has_file:
        # DirectDebitBatch.on_submit leaves the file to a CRITICAL profile when Staff submits (#1224).
        message += " " + _(
            "The SEPA file was not generated, so nothing is collected yet. "
            "Ask someone who may generate SEPA files to do that in the batch."
        )
    return OperationResult.ok({"batch": batch.name, "sepa_file_generated": has_file}, message=message)


def execute_scheduled_payment_retries():
    """Daily scheduler entry: execute every payment retry that is due.

    Frappe runs a ``scheduler_events`` entry with NO arguments --
    ``ScheduledJobType.execute`` does ``frappe.get_attr(self.method)()`` -- so
    ``execute_payment_retry`` cannot be registered directly: its ``retry_record``
    would be None and it would return on its first line. That is why no scheduled
    retry ever ran (#622). This sweep is the entry point; it supplies the record.

    ``create_retry_job`` cannot stand in for it. It enqueues the retry
    immediately, but ``calculate_next_retry_date`` puts ``next_retry_date`` at
    least ``retry_intervals[0]`` = 3 days out, so that job always lands before
    the record is due and is filtered out by the guard in
    ``execute_payment_retry``. Without this sweep the only path that reaches the
    body is a human pressing "Retry Payment Now" on each record.
    """
    reopened, errors = _repair_retries_that_stopped_halfway()

    due = frappe.get_all(
        "SEPA Payment Retry",
        filters={
            "status": "Scheduled",
            # getdate()/today() are site-timezone; the machine clock can name a
            # different calendar day (#628).
            "next_retry_date": ["<=", getdate(today())],
        },
        fields=["name", "last_error"],
        order_by="next_retry_date asc, creation asc",
        # frappe.get_all forces limit_page_length=0 (unlimited) when it is not given,
        # despite its own docstring. A Daily scheduler entry runs on the `default`
        # queue, whose timeout is 300s (`long` gets 1500s) -- and each record here
        # inserts, saves, commits, submits and generates a SEPA XML file. An
        # unbounded first run over an accumulated backlog would be killed mid-loop by
        # RQ, stranding the in-flight record's batch. The sweep is idempotent day to
        # day, so a cap costs only latency: what it does not reach today it reaches
        # tomorrow, oldest first.
        limit_page_length=DAILY_RETRY_SWEEP_LIMIT,
    )
    if len(due) == DAILY_RETRY_SWEEP_LIMIT:
        # Say so rather than silently truncating -- a capped run must not read as
        # "everything was collected".
        print(
            f"execute_scheduled_payment_retries: hit the {DAILY_RETRY_SWEEP_LIMIT}-record "
            "cap; the remainder is picked up by the next daily run."
        )

    # A lock error stops this run, so one that was interrupted before must not come before the others (#4732).
    due.sort(key=lambda retry: bool(retry.last_error))
    for name in [retry.name for retry in due]:
        try:
            execute_payment_retry(retry_record=name)
            # Make each record atomic: an outcome other than a submitted batch (which
            # is committed already) is still open here, and the next record's rollback
            # would undo it.
            frappe.db.commit()
        except NON_RESUMABLE_DB_ERRORS:
            # The transaction is gone; every remaining record would fail the same way.
            # Stop, rather than log a near-identical traceback per record and report a
            # sweep that "completed" (#481).
            raise
        except Exception as e:
            # The time limit is for the whole sweep and is signalled only once: going on would end in a
            # killed worker.
            reraise_if_job_timeout(e)
            # Isolate the record. This path moves money one record at a time, and
            # a single bad row -- deleted between the query and the call, or a
            # save conflict -- must not strand the rest of the day's retries.
            # The traceback goes in `message`: log_error treats a non-traceback
            # message AS the traceback, so passing anything else discards the
            # real one.
            errors += 1
            # Safe to roll back the whole transaction here only because each record
            # commits on success above.
            frappe.db.rollback()
            frappe.log_error(
                title=f"Scheduled payment retry failed: {name}",
                message=frappe.get_traceback(with_context=True),
            )

    return {"due": len(due), "errors": errors, "reopened": reopened}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.REPORTING)
def check_payment_retry_status(invoice: str):
    """Check if an invoice has retry scheduled"""
    retry = frappe.db.exists("SEPA Payment Retry", {"invoice": invoice})

    if not retry:
        return {"has_retry": False}

    retry_doc = frappe.get_doc("SEPA Payment Retry", retry)

    return {
        "has_retry": True,
        "retry_count": retry_doc.retry_count,
        "next_retry": retry_doc.next_retry_date,
        "status": retry_doc.status,
        "max_retries_reached": retry_doc.retry_count >= 3,
    }
