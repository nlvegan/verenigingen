# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""A task for staff when somebody leaves while the bank may still collect their dues.

Decision of the user (2026-12-28): the row stays in the batch, and staff get a task to refund the member if
needed. How much to refund is for staff to decide, so it is not calculated here.
"""

import re

import frappe
from frappe import _
from frappe.utils import date_diff, escape_html, flt, fmt_money, formatdate, today

from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, rollback_to_savepoint
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout
from verenigingen.verenigingen_payments.services.batch_processing_service import batch_processing_service
from verenigingen.verenigingen_payments.utils.sepa_constants import (
    COLLECTED_ROW_STATUSES,
    batch_status_locks_invoices,
    row_left_out_of_file,
    row_returned_by_bank,
)

# "Mark as Processed" can be used before the bank has collected, and a collection date on a weekend or a holiday
# (Christmas or Easter with a weekend) is collected on the next business day. Only after this many days does a
# booking show that the money really came in. One task too many does no harm.
DAYS_THE_BANK_MAY_BE_LATER = 5


def create_refund_tasks_safe(member_name) -> dict:
    """One task per dues invoice of this member that the bank may still collect.

    ``{"created": [row, ...], "errors": [text, ...]}``. A failure is logged and never stops the termination;
    a lock error passes on.
    """
    result = {"created": [], "errors": []}
    try:
        rows = dues_the_bank_may_collect(member_name)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        result["errors"].append(_log_failure(member_name, _("all invoices"), e))
        return result

    for row in rows:
        savepoint = "termination_refund_task"
        frappe.db.savepoint(savepoint)
        try:
            if _create_task(member_name, row):
                result["created"].append(row)
            frappe.db.release_savepoint(savepoint)
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            rollback_to_savepoint(savepoint)
            reraise_if_job_timeout(e)
            result["errors"].append(_log_failure(member_name, row.invoice, e))
    return result


def task_action(row) -> str:
    """What the termination says about a task it made."""
    return f"Made a task for staff about invoice {row.invoice} in Direct Debit Batch {row.batch}"


def _log_failure(member_name, invoice, error) -> str:
    frappe.log_error(
        title="Termination: refund task not created",
        message=f"Member {member_name}, invoice {invoice}: {error}\n{frappe.get_traceback()}",
    )
    return _(
        "No task was made about the direct debit of {0}. Look for this member in the open batches."
    ).format(invoice)


def dues_the_bank_may_collect(member_name) -> list:
    """(invoice, batch, amount, currency, batch_date) of this member's dues that are with the bank."""
    from verenigingen.services.termination.termination_integration import _set_dues_owners

    # Three lookups, each by an index; one query with OR over the tables reads every batch row ever made. The
    # batch row knows whose dues it collects when the invoice is on the customer of another member.
    invoices = set(frappe.get_all("Sales Invoice", {"member": member_name}, pluck="name"))
    invoices.update(frappe.get_all("Direct Debit Batch Invoice", {"member": member_name}, pluck="invoice"))
    customer = frappe.db.get_value("Member", member_name, "customer")
    if customer:
        invoices.update(frappe.get_all("Sales Invoice", {"customer": customer}, pluck="name"))
    rows = _batch_rows(invoices)
    _set_dues_owners(rows)
    return [
        row
        for row in rows
        if (row.membership_dues_schedule_display or row.custom_coverage_start_date)
        and row.dues_owner == member_name
        and _bank_may_collect(row)
    ]


def batch_the_bank_may_collect(invoice_name) -> str | None:
    """The batch that holds this invoice and may still collect it, or None."""
    rows = _batch_rows([invoice_name])
    return next(
        (row.batch for row in rows if not _batch_was_undone(row) and _bank_may_collect(row)),
        None,
    )


def rows_in_batches(invoice_name) -> tuple:
    """(batch the bank may collect it with, or None; names of the draft batches without a file that hold it)."""
    rows = _batch_rows([invoice_name])
    at_the_bank = next((row.batch for row in rows if _bank_may_collect(row)), None)
    drafts = [row.batch for row in rows if row.batch_docstatus == 0 and not _file_may_be_at_the_bank(row)]
    return at_the_bank, drafts


def _batch_rows(invoices) -> list:
    if not invoices:
        return []
    return frappe.db.sql(
        """
        SELECT row.name, row.parent, row.invoice, row.amount, row.currency, row.status, row.result_code,
            ddb.name AS batch, ddb.batch_date, ddb.docstatus AS batch_docstatus, ddb.status AS batch_status,
            ddb.sepa_file_generated, ddb.sepa_file, ddb.sepa_message_id, ddb.submitted_on,
            si.member, si.membership_dues_schedule_display, si.custom_coverage_start_date
        FROM `tabDirect Debit Batch Invoice` row
        JOIN `tabDirect Debit Batch` ddb ON ddb.name = row.parent
        JOIN `tabSales Invoice` si ON si.name = row.invoice
        WHERE row.invoice IN %(invoices)s
        ORDER BY ddb.batch_date, row.invoice
        """,
        {"invoices": tuple(invoices)},
        as_dict=True,
    )


def _batch_was_undone(row) -> bool:
    return not batch_status_locks_invoices(row.batch_status, row.batch_docstatus)


def _file_may_be_at_the_bank(row) -> bool:
    """True when a SEPA file was ever made for the batch. A message number or an upload counts as a file."""
    return bool(
        row.sepa_file_generated
        or row.sepa_file
        or row.sepa_message_id
        or row.submitted_on
        or frappe.db.exists("SEPA Batch Upload Log", {"batch_name": row.batch})
    )


def _bank_may_collect(row) -> bool:
    if row_left_out_of_file(row.status, row.result_code) or row_returned_by_bank(row.status, row.result_code):
        return False
    # Cancelling a batch or rolling it back in the app does not take its file back from the bank.
    collecting = row.batch_docstatus == 1 and not _batch_was_undone(row)
    if not collecting and not _file_may_be_at_the_bank(row):
        return False
    long_ago = date_diff(today(), row.batch_date) > DAYS_THE_BANK_MAY_BE_LATER
    return not (long_ago and _booked_for_this_batch(row))


def _booked_for_this_batch(row) -> bool:
    """The row says so, or a payment names this batch. A payment that names no batch, or another one, says
    nothing about this file."""
    return row.status in COLLECTED_ROW_STATUSES or bool(
        batch_processing_service.payment_entries_that_collected(row)[0]
    )


def _create_task(member_name, row) -> bool:
    """False when this invoice already has the task for this batch, also when staff closed it."""
    key = task_key(row.invoice, row.batch)
    if task_exists("Sales Invoice", row.invoice, key):
        return False

    full_name = frappe.db.get_value("Member", member_name, "full_name") or ""
    text = _(
        "The membership of {0} ({1}) has ended, but invoice {2} of {3} is in Direct Debit Batch {4}, with "
        "collection date {5}. The bank may still collect it. Wait for the collection. If the money arrives, "
        "refund what the member does not owe. If the debit fails or is returned, there is nothing to do."
    ).format(
        escape_html(full_name),
        member_name,
        row.invoice,
        fmt_money(flt(row.amount, 2), currency=row.currency or "EUR"),
        row.batch,
        formatdate(row.batch_date),
    )
    if _batch_was_undone(row):
        text += " " + _(
            "The batch was cancelled or rolled back in the app, but its file may already be at the bank."
        )
    add_task(member_name, "Sales Invoice", row.invoice, text, key)
    return True


def task_key(invoice, batch) -> str:
    return f"Refund check: {invoice} / {batch}"


def add_task(member_name, reference_type, reference_name, text, key):
    """One ToDo for each treasurer about this document; `text` is HTML."""
    recipients = _recipients(member_name)
    if len(recipients) > 1:
        text += " " + _("{0} people have this task: agree who does it, so that nobody refunds twice.").format(
            len(recipients)
        )
    for user in recipients:
        # Security: a system-made task from the names above; whoever ends the membership may lack ToDo rights
        task = frappe.get_doc(
            {
                "doctype": "ToDo",
                "description": f"{text}\n{key}",
                "priority": "High",
                "status": "Open",
                "allocated_to": user,
                "reference_type": reference_type,
                "reference_name": reference_name,
            }
        )
        # Security: a task that the system makes for staff; who ends the membership may not be allowed to make ToDos
        task.insert(ignore_permissions=True)
        # An owner can read their own ToDo, but a national board member may not read invoices.
        task.db_set("owner", "Administrator", update_modified=False)


def task_exists(reference_type, reference_name, key) -> bool:
    # The editor wraps the text in HTML, so the key is searched in it, up to the end of the batch name.
    pattern = re.compile(re.escape(key) + r"(?![\w-])")
    descriptions = frappe.get_all(
        "ToDo",
        filters={"reference_type": reference_type, "reference_name": reference_name},
        pluck="description",
    )
    return any(pattern.search(description or "") for description in descriptions)


def _recipients(member_name) -> list:
    """The treasurers, else the administrators of the association; never the member who leaves."""
    from verenigingen.services.termination.termination_integration import _staff_alert_recipients
    from verenigingen.verenigingen_payments.mollie.utils.held_reversals import treasurer_users

    leaving = frappe.db.get_value("Member", member_name, "user")
    treasurers = [user for user in treasurer_users() if user != leaving]
    return treasurers or _staff_alert_recipients(leaving) or ["Administrator"]
