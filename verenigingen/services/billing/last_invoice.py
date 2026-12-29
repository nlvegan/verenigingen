# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""Open dues invoices that run past the last day of a membership (#4996).

When the end of a membership becomes known, or moves to an earlier day, an invoice for a period that runs past
it is replaced by one up to and including the last day. That is only done to an invoice nobody has touched. In
every other case it stays as it is, and staff get a task with the difference. A paid invoice stays: there is no
refund for a period that is paid for.

When the end moves to a LATER day nothing is done here: the next invoice bills the rest of the same period
(`last_period.whole_period`).
"""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import escape_html, flt, fmt_money, formatdate, getdate, today

from verenigingen.services.billing.invoice_generator import InvoiceGenerator
from verenigingen.services.billing.last_period import (
    amount_for_period,
    last_day_of_membership,
    last_start_of_a_period,
    part_of_period,
    whole_period,
)
from verenigingen.services.billing.member_lock import lock_member, refuse_old_data
from verenigingen.utils.transaction_errors import (
    NON_RESUMABLE_DB_ERRORS,
    atomic_status_transition,
    release_savepoint_if_present,
)
from verenigingen.verenigingen_payments.core.resilience.job_timeout import (
    exception_chain,
    reraise_if_job_timeout,
)


class _LeaveIt(Exception):
    """The invoice cannot be replaced; the message is the reason that staff read."""


def bill_only_up_to_the_last_day(member_name, noted_on=None) -> list:
    """Replace this member's open invoices that run past the last day. Answers what was done, as sentences,
    and writes them as comments on `noted_on`.

    A failure never stops the cancellation or approval that calls this. A lock error passes on as itself.
    """
    from verenigingen.services.termination.refund_task import add_task

    try:
        with _nothing_lost():
            done = _bill_only_up_to_the_last_day(member_name)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.log_error(
            title="Last invoice of a membership not checked",
            message=f"Member {member_name}: {e}\n{frappe.get_traceback()}",
        )
        done = [_("The open invoices could not be checked. Look for invoices that run past the last day.")]
        add_task(member_name, "Member", member_name, done[0], f"Last invoice: {member_name}")
    if noted_on:
        for sentence in done:
            noted_on.add_comment("Comment", sentence)
    return done


@contextmanager
def _nothing_lost():
    """Raise a deadlock that something below swallowed.

    A 1213 undoes everything of this request, also the approval itself. Code that logs it and carries on would
    leave an approval that is lost, with invoices made after it. The lost savepoint tells.
    """
    savepoint = "last_invoice_whole"
    frappe.db.savepoint(savepoint)
    failure = None
    try:
        yield
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        failure = e
    if not release_savepoint_if_present(savepoint):
        raise frappe.QueryDeadlockError(_("This was lost to another change at the same moment. Try again."))
    if failure:
        raise failure


def _bill_only_up_to_the_last_day(member_name) -> list:
    from verenigingen.services.termination.termination_integration import _open_invoice_rows

    lock_member(member_name)
    last_day = last_day_of_membership(member_name)
    customer = frappe.db.get_value("Member", member_name, "customer")
    if not last_day or not customer:
        return []
    past_the_end = {"custom_coverage_end_date": [">", last_day]}
    _refuse_old_invoices(customer, past_the_end)

    done = []
    rows = _open_invoice_rows(customer, past_the_end)
    # The latest first: its cancellation frees the days that the smaller invoice is checked against
    for row in sorted(rows, key=lambda row: getdate(row.custom_coverage_start_date), reverse=True):
        if row.dues_owner == member_name and not row.is_return:
            done.append(_handle(member_name, row, last_day))
    if done or last_day > getdate(today()):
        _tell_staff_about_mollie(member_name, last_day)
    return done


def _refuse_old_invoices(customer, past_the_end):
    """Billing, a payment or a batch may have changed them while this one waited for the member."""
    from verenigingen.services.termination.refund_task import rows_in_batches
    from verenigingen.services.termination.termination_integration import _open_invoice_rows

    refuse_old_data(
        "Sales Invoice",
        "customer",
        customer,
        "docstatus, status, grand_total, outstanding_amount, custom_coverage_end_date",
        "docstatus < 2 AND custom_coverage_end_date IS NOT NULL",
    )
    for row in _open_invoice_rows(customer, past_the_end):
        refuse_old_data(
            "Direct Debit Batch Invoice", "invoice", row.name, "parent, docstatus, status, result_code"
        )
        # A batch locks itself first and then its invoices, so this may not wait for it either
        for batch in rows_in_batches(row.name)[1]:
            refuse_old_data("Direct Debit Batch", "name", batch, "docstatus, status, modified")


def _handle(member_name, row, last_day) -> str:
    from verenigingen.services.termination.refund_task import rows_in_batches

    invoice = frappe.get_doc("Sales Invoice", row.name)
    schedule = _schedule_of(invoice, member_name)
    at_the_bank, draft_batches = rows_in_batches(invoice.name)
    try:
        if at_the_bank:
            raise _LeaveIt(
                _("it is in Direct Debit Batch {0}, and the bank may still collect it").format(at_the_bank)
            )
        _check_nobody_touched_it(row, member_name)
        with atomic_status_transition("last_invoice"):
            new_invoice = _replace(invoice, schedule, last_day, draft_batches)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        if not isinstance(e, _LeaveIt):
            frappe.log_error(
                title="Last invoice of a membership not replaced",
                message=f"Invoice {invoice.name}: {e}\n{frappe.get_traceback()}",
            )
        reason = _plain(e)
        _tell_staff_about_the_difference(member_name, invoice, schedule, last_day, reason, at_the_bank)
        return _("Invoice {0} stays, and staff have a task about it: {1}").format(invoice.name, reason)
    if not new_invoice:
        return _("Invoice {0} was cancelled: it begins after the last day, or in the free last days").format(
            invoice.name
        )
    return _("Invoice {0} was replaced by {1}, up to and including {2}").format(
        invoice.name, new_invoice.name, formatdate(last_day)
    )


def _schedule_of(invoice, member_name):
    """The first invoice of a member, made at the approval, names no dues schedule."""
    name = invoice.membership_dues_schedule_display or frappe.db.get_value(
        "Membership Dues Schedule", {"member": member_name, "is_template": 0}, order_by="creation desc"
    )
    return frappe.get_doc("Membership Dues Schedule", name) if name else None


def _check_nobody_touched_it(row, member_name):
    from verenigingen.services.termination.termination_integration import _reason_in_the_invoice

    # A draft is judged as if it were submitted: it may be replaced just as well.
    reason = _reason_in_the_invoice(frappe._dict(row, docstatus=1), member_name) or _payment_under_way(
        row.name, member_name
    )
    if reason:
        raise _LeaveIt(reason)


def _payment_under_way(invoice_name, member_name):
    if frappe.db.exists(
        "Ponto Payment Link",
        {"sales_invoice": invoice_name, "status": ["not in", ["Rejected", "Cancelled", "Expired", "Failed"]]},
    ):
        return _("a Ponto payment link was made for it")
    if frappe.db.get_value("Sales Invoice", invoice_name, "payment_id"):
        return _("a Mollie payment was started for it")
    if frappe.db.exists("SEPA Payment Retry", {"invoice": invoice_name, "status": ["!=", "Resolved"]}):
        return _("a failed direct debit of it is tried again")
    if frappe.db.exists(
        "Payment Request",
        {
            "reference_doctype": "Sales Invoice",
            "reference_name": invoice_name,
            "docstatus": 1,
            "status": ["not in", ["Paid", "Cancelled", "Failed"]],
        },
    ):
        return _("a payment request was sent for it")
    if frappe.db.exists(
        "Payment Plan", {"member": member_name, "status": ["in", ["Pending Approval", "Active", "Suspended"]]}
    ):
        return _("the member has a payment plan")
    return None


def _replace(invoice, schedule, last_day, draft_batches):
    """Cancel the invoice and make the one up to the last day. None when nothing is owed for this period."""
    if not schedule:
        raise _LeaveIt(_("no dues schedule was found for it"))
    start = getdate(invoice.custom_coverage_start_date)
    owed = start <= last_start_of_a_period(schedule)
    if owed:
        rate = _full_dues(invoice, schedule)
        if not part_of_period(schedule, start, last_day):
            raise _LeaveIt(_("it does not cover one whole period"))

    if invoice.docstatus == 0:
        frappe.delete_doc("Sales Invoice", invoice.name)
    else:
        invoice.cancel()
    new_invoice = _make_invoice(schedule, start, last_day, rate) if owed else None
    for batch in draft_batches:
        _change_row(batch, invoice.name, new_invoice)
    return new_invoice


def _full_dues(invoice, schedule):
    """The dues of the whole period: what this invoice asked, or what it says when it was itself for a part."""
    if invoice.custom_full_period_end:
        return flt(invoice.custom_full_period_dues)
    if (
        getdate(invoice.custom_coverage_end_date)
        != whole_period(schedule, invoice.custom_coverage_start_date).end
    ):
        raise _LeaveIt(_("it does not cover one whole period"))
    return flt(invoice.grand_total)


def _make_invoice(schedule, start, last_day, rate):
    generator = InvoiceGenerator(schedule)
    generator.dues_rate = rate
    result = generator.generate_invoice(start, last_day, frappe.get_doc("Member", schedule.member))
    if not result.success:
        # The generator turns every error into a result, but a lock error must arrive as itself
        for error in exception_chain(generator.error):
            if isinstance(error, NON_RESUMABLE_DB_ERRORS):
                raise error
        raise frappe.ValidationError(result.error_message)
    return result.data


def _change_row(batch_name, old_invoice, new_invoice):
    """Through the batch's own save, so that every check of a batch applies."""
    batch = frappe.get_doc("Direct Debit Batch", batch_name, for_update=True)
    if new_invoice:
        for row in batch.invoices:
            if row.invoice == old_invoice:
                row.invoice, row.amount = new_invoice.name, new_invoice.outstanding_amount
        message = _("Invoice {0} was replaced by {1}: the membership ends").format(
            old_invoice, new_invoice.name
        )
    else:
        batch.set("invoices", [row for row in batch.invoices if row.invoice != old_invoice])
        message = _("Invoice {0} was taken out: the membership ends").format(old_invoice)
    batch.add_to_batch_log(message)
    batch.save()
    # The save adds up the rows as they were in the database before it
    batch._calculate_totals_python()
    batch.db_set({"total_amount": batch.total_amount, "entry_count": batch.entry_count})


def _tell_staff_about_the_difference(member_name, invoice, schedule, last_day, reason, batch):
    from verenigingen.services.termination.refund_task import add_task, task_exists, task_key

    # The part before the last slash is the key of the task that the termination makes, so it makes no second one
    key = f"{task_key(invoice.name, batch) if batch else f'Last invoice: {invoice.name}'} / {last_day}"
    if task_exists("Sales Invoice", invoice.name, key):
        return

    def money(amount):
        return fmt_money(flt(amount, 2), currency=invoice.currency)

    text = _(
        "The membership of {0} ({1}) ends on {2}. Invoice {3} of {4} is for {5} to {6}, and could not be replaced "
        "by one up to the last day: {7}."
    ).format(
        escape_html(frappe.db.get_value("Member", member_name, "full_name") or ""),
        member_name,
        formatdate(last_day),
        invoice.name,
        money(invoice.grand_total),
        formatdate(invoice.custom_coverage_start_date),
        formatdate(invoice.custom_coverage_end_date),
        escape_html(reason),
    )
    owed = _owed(invoice, schedule, last_day)
    if owed is not None:
        text += " " + _("The member owes {0} for this period, so {1} is too much.").format(
            money(owed), money(flt(invoice.grand_total) - owed)
        )
    text += " " + (
        _("Wait for the collection. If the money arrives, refund the difference.")
        if batch
        else _("Settle the difference by hand.")
    )
    add_task(member_name, "Sales Invoice", invoice.name, text, key)


def _owed(invoice, schedule, last_day):
    """What this invoice should have asked; None when that cannot be said."""
    start = getdate(invoice.custom_coverage_start_date)
    if not schedule:
        return None
    if start > last_start_of_a_period(schedule):
        return 0
    if not part_of_period(schedule, start, last_day):
        return None
    try:
        return amount_for_period(schedule, start, last_day, _full_dues(invoice, schedule))
    except _LeaveIt:
        return None


def _tell_staff_about_mollie(member_name, last_day):
    """Mollie collects a subscription by itself, always in full, until the termination is executed."""
    from verenigingen.services.termination.refund_task import add_task, task_exists

    if not frappe.db.get_value("Member", member_name, "mollie_subscription_id"):
        return
    key = f"Mollie check: {member_name} / {last_day}"
    if task_exists("Member", member_name, key):
        return
    text = _(
        "The membership of {0} ({1}) ends on {2}, and the member pays by a Mollie subscription. Mollie collects "
        "the full dues, also for the last period, of which the member only owes the days up to and including "
        "that day. What is too much stays on the account of the member, or on a Bank Transaction. Refund it."
    ).format(
        escape_html(frappe.db.get_value("Member", member_name, "full_name") or ""),
        member_name,
        formatdate(last_day),
    )
    add_task(member_name, "Member", member_name, text, key)


def _plain(error, limit=200):
    from verenigingen.services.termination.termination_integration import _plain as plain

    return plain(error, limit)
