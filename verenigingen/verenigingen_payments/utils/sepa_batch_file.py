"""A Direct Debit Batch that has a SEPA file is fixed: the bank may have that file (#4918, #4809).

The app does not know whether staff sent the file. So the batch keeps describing it, until somebody who may
process batches says that it was not sent (`take_file_back`).
"""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import cstr, flt, formatdate, getdate, today

from verenigingen.utils.status_transition_guard import flow_is_running, status_flow
from verenigingen.verenigingen_payments.utils.sepa_constants import (
    NON_LOCKING_BATCH_STATUSES,
    ROW_NOT_BOOKED_CODE,
    ROW_NOT_IN_FILE_CODE,
    ROW_RETURNED_CODE,
    batch_is_submitted,
)
from verenigingen.verenigingen_payments.utils.sepa_utilities import BatchLoggingUtilities

BATCH = "Direct Debit Batch"
BATCH_ROW = "Direct Debit Batch Invoice"
UPLOAD_LOG = "SEPA Batch Upload Log"

# What the file takes from the batch itself. Of a row, every field counts.
FILE_FIELDS = ("batch_date", "batch_type")

NOT_SENT = {
    "sepa_file_generated": 0,
    "sepa_file": None,
    "sepa_message_id": None,
    "sepa_payment_info_id": None,
    "sepa_generation_date": None,
}


def lock_batch(batch_name):
    """The batch as it is stored now, or None. What is read here stays true until the transaction ends."""
    rows = frappe.db.sql(
        f"""
        SELECT name, docstatus, status, batch_date, submitted_on, batch_log, {", ".join(NOT_SENT)}
        FROM `tabDirect Debit Batch` WHERE name = %s FOR UPDATE
        """,
        (batch_name,),
        as_dict=True,
    )
    return rows[0] if rows else None


def refuse_changes_to_the_file(before, after) -> None:
    """``before`` is the stored draft and ``after`` what a save would make of it."""
    if not (before and before.docstatus == 0 and before.sepa_file_generated):
        return
    changes = _changed_fields(before, after, FILE_FIELDS)
    old_rows = {row.name: row for row in before.invoices}
    for row in after.invoices:
        old = old_rows.pop(row.name, None)
        if old is None:
            changes.append(_("row {0} is new").format(row.idx))
            continue
        fields = [df.fieldname for df in row.meta.fields if df.fieldname in row.meta.get_valid_columns()]
        changes += [_("row {0}: {1}").format(old.idx, label) for label in _changed_fields(old, row, fields)]
    changes += [_("row {0} was removed").format(row.idx) for row in old_rows.values()]
    if changes:
        _refuse(before.name, _("Not saved: {0}.").format(", ".join(changes)))


def refuse_if_draft_has_file(batch_name) -> None:
    stored = lock_batch(batch_name)
    if stored and stored.docstatus == 0 and stored.sepa_file_generated:
        _refuse(batch_name)


def refuse_if_batch_has_file(batch_name) -> None:
    """For a row on its own. Frappe lets staff delete a row of a submitted batch."""
    stored = lock_batch(batch_name)
    if stored and stored.docstatus != 2 and stored.sepa_file_generated:
        _refuse(batch_name, draft=stored.docstatus == 0)


def _refuse(batch_name, what="", draft=True) -> None:
    frappe.throw(
        " ".join(
            filter(
                None,
                (
                    _(
                        "Batch {0} has a SEPA file, and the bank may have that file already. So its invoices, "
                        "amounts, mandates and collection date cannot be changed, and it cannot be discarded: "
                        "a member could be debited twice."
                    ).format(batch_name),
                    what,
                    what_staff_can_do(draft),
                ),
            )
        )
    )


def what_staff_can_do(draft=True) -> str:
    if not draft:
        return _(
            "If the file was not sent to the bank, a treasurer can choose 'The file was not sent to the bank' "
            "on the batch, cancel the batch and make a new one. If the file was sent, leave the batch as it is."
        )
    return _(
        "If the file was not sent to the bank, a treasurer can choose 'The file was not sent to the bank' on "
        "the batch. Then the batch can be changed, and it gets a new file. If the file was sent, leave the "
        "batch as it is and submit it."
    )


@contextmanager
def advice_for_a_draft_with_a_file(batch):
    """A check that refuses a row says "remove it" or nothing at all. With a file, add what does help."""
    try:
        yield
    except frappe.ValidationError as refusal:
        if batch.sepa_file_generated and frappe.db.get_value(BATCH, batch.name, "docstatus") == 0:
            message = f"{str(refusal).rstrip('.')}. {what_staff_can_do_with_a_wrong_invoice(batch.name)}"
            refusal.args = (message,)  # the same exception: some carry more than a text
            frappe.clear_last_message()
            frappe.msgprint(message, indicator="red")
        raise


def warning_about_an_old_file() -> str:
    """Somebody can choose "not sent" by mistake. Then the bank collects the old file."""
    return _("If the old file was sent to the bank, do not send the new one: members could be debited twice.")


def refuse_a_date_in_the_past(batch) -> None:
    """For a batch without a file: the bank cannot collect on a day that is over."""
    if batch.batch_date and getdate(batch.batch_date) < getdate(today()):
        frappe.throw(
            _(
                "Batch date {0} is in the past. A SEPA collection cannot be scheduled "
                "for a past date -- set the batch date to today or a future date."
            ).format(batch.batch_date)
            + (
                " "
                + _("Batch {0} is submitted: cancel it and make a new batch.").format(batch.name)
                + " "
                + warning_about_an_old_file()
                if frappe.db.get_value(BATCH, batch.name, "docstatus") == 1
                else ""
            )
        )


def what_staff_can_do_with_a_wrong_invoice(batch_name) -> str:
    """The batch cannot be submitted like this, so do not advise that."""
    return _(
        "If the file was not sent to the bank, a treasurer can choose 'The file was not sent to the bank' on "
        "the batch. Then remove or fix these invoices and make a new file. If the file was sent, book the "
        "payments that the bank collected by hand, each with {0} in the field 'SEPA Batch' before it is "
        "submitted."
    ).format(batch_name)


def _changed_fields(old, new, fieldnames) -> list[str]:
    fields = [old.meta.get_field(fieldname) for fieldname in fieldnames]
    return [_(df.label) for df in fields if _plain(df, old) != _plain(df, new)]


def _plain(df, doc):
    """A form sends text for a number or a date, and empty text for a field that is not filled in."""
    value = doc.get(df.fieldname)
    if df.fieldtype == "Currency":
        return flt(value, 2)
    if df.fieldtype == "Date":
        return getdate(value) if value else None
    return cstr(value)


def refuse_if_file_is_final(stored, refusal: str) -> None:
    """Refuse when the file of the locked batch ``stored`` went to the bank; ``refusal`` says what is refused."""
    sent = _when_it_was_sent(stored)
    used = bool(stored.sepa_file_generated) and _bank_used_the_file(stored.name)
    if not (sent or used):
        return
    message = [sent] if sent else []
    if used:
        message.append(
            _(
                "The SEPA file of batch {0} was used by the bank: a payment, a return or a deposit is recorded "
                "for it."
            ).format(stored.name)
        )
    message += [
        refusal,
        _("An invoice that is not in the file can be collected in a new batch."),
    ]
    if not used and stored.docstatus == 1:
        message.append(
            _(
                "Only if the bank confirms that it did not use the file: cancel batch {0} and collect its "
                "invoices in a new batch."
            ).format(stored.name)
        )
    frappe.throw(" ".join(message))


def _when_it_was_sent(stored) -> str:
    if stored.submitted_on:
        return _("The SEPA file of batch {0} was submitted to the bank on {1}.").format(
            stored.name, formatdate(stored.submitted_on)
        )
    if stored.sepa_file_generated and batch_is_submitted(stored):
        return _("The SEPA file of batch {0} was submitted to the bank.").format(stored.name)
    return ""


def _bank_used_the_file(batch_name, also_when_booking_failed=True) -> bool:
    """Also a cancelled payment: that is how a returned debit looks."""
    no_answer = [ROW_NOT_IN_FILE_CODE] + ([] if also_when_booking_failed else [ROW_NOT_BOOKED_CODE])
    # A locking read, so that a row that another session has just booked counts too.
    answered = frappe.db.sql(
        """
        SELECT name FROM `tabDirect Debit Batch Invoice`
        WHERE parent = %s AND IFNULL(status, '') NOT IN ('', 'Pending')
          AND NOT (status = 'Failed' AND IFNULL(result_code, '') IN %s)
        LIMIT 1 LOCK IN SHARE MODE
        """,
        (batch_name, no_answer),
    )
    return bool(
        answered
        or frappe.db.exists("Payment Entry", {"custom_sepa_batch": batch_name, "docstatus": ["!=", 0]})
        or frappe.db.exists("Payment Entry", {"reference_no": batch_name, "docstatus": ["!=", 0]})
        or frappe.db.exists("Bank Transaction", {"custom_sepa_batch": batch_name, "docstatus": ["!=", 2]})
    )


def _not_collected_flow(batch_name) -> str:
    return f"direct_debit_not_collected:{batch_name}"


def refuse_cancel_while_the_bank_may_collect(batch_name) -> None:
    """A cancelled batch lets its invoices go, so a second file could ask for them too (#4836).

    For every route: the form, the list, the API and other code. Only `cancel_batch_not_collected` gets past
    it. A Rolled Back batch holds no invoices any more, so cancelling it frees nothing.
    """
    stored = lock_batch(batch_name)
    if (
        not stored
        or not (stored.sepa_file_generated or stored.submitted_on)
        or stored.status in NON_LOCKING_BATCH_STATUSES
    ):
        return
    if _bank_used_the_file(batch_name, also_when_booking_failed=False):
        frappe.throw(
            _(
                "Batch {0} cannot be cancelled: a payment, a return or a deposit is recorded for it, so the bank "
                "used its SEPA file. Did the bank return a debit? Then process the return on this batch. After "
                "that, the invoice can go in a new batch."
            ).format(batch_name)
            + _what_to_do_with_a_failed_booking(batch_name)
        )
    if not flow_is_running(_not_collected_flow(batch_name)):
        frappe.throw(
            _(
                "Batch {0} is not cancelled: it has a SEPA file, and the bank may collect it. After a cancel, its "
                "invoices can go in a new batch, and members could be debited twice. Was the file withdrawn or "
                "refused at the bank? Then a treasurer can open the batch, choose Cancel and confirm that the "
                "bank will not collect it."
            ).format(batch_name)
            + _other_ways_than_cancelling(stored)
        )


def _what_to_do_with_a_failed_booking(batch_name) -> str:
    """The form says the same: `advise_after_failed_booking` and the button "Mark as Processed"."""

    def has_row(code):
        failed = {"parent": batch_name, "status": "Failed", "result_code": code}
        return frappe.db.exists("Direct Debit Batch Invoice", failed)

    if not has_row(ROW_NOT_BOOKED_CODE):
        return ""
    if has_row(ROW_RETURNED_CODE):  # marking as paid would book the returned row again (#4717)
        return " " + _(
            "Payments of this batch could not be booked, and the bank returned another debit. Did the bank "
            "collect the payments that could not be booked? Then book each of them by hand, with this batch in "
            "the field 'SEPA Batch' of the Payment Entry."
        )
    return " " + _(
        "Payments of this batch could not be booked; see the invoice rows. Did the bank collect them? Then "
        "solve the reason, and a treasurer can choose 'Mark as Processed' again."
    )


def _other_ways_than_cancelling(stored) -> str:
    advice = _what_to_do_with_a_failed_booking(stored.name)
    if advice or stored.submitted_on:
        return advice
    return " " + _(
        "Was the file not sent at all? Then a treasurer can choose 'The file was not sent to the bank' first. "
        "After that, the batch can be cancelled."
    )


def refuse_unknown_statuses(before, batch) -> None:
    """The status of the batch and its rows is exactly one of the options, whatever the way in (#4836).

    MariaDB reads "cancelled" and "Cancelled " as "Cancelled", and Python does not. So such a status passes
    the checks here and still frees the invoices. Frappe checks the options after the hooks, removes the
    spaces first, and checks nothing during an import.

    An empty status is refused too, except in what is new: that gets the default.
    """
    old_rows = {row.name: row for row in before.invoices} if before else {}
    _refuse_unknown_status(before, batch, batch.name)
    for row in batch.invoices or []:
        refuse_unknown_row_status(old_rows.get(row.name), row)


def refuse_unknown_row_status(before, row) -> None:
    """The code says what the file or the bank did, and a row can let its invoice go by it."""
    _refuse_unknown_status(before, row, row.parent)
    if row.result_code and row.result_code != (before and before.result_code):
        frappe.throw(
            _(
                "Batch {0}, row {1}: the result code cannot be set by hand. The app sets it, together with the "
                "status."
            ).format(row.parent, row.idx)
        )


def _refuse_unknown_status(before, doc, batch_name) -> None:
    field = doc.meta.get_field("status")
    if not doc.status:
        if not before:
            doc.status = field.default
        elif before.status:
            frappe.throw(
                _("Batch {0}: the status of a batch or its rows cannot be empty.").format(batch_name)
            )
        return
    if doc.status not in field.options.split("\n"):
        frappe.throw(
            _("Batch {0}: '{1}' is not a status that a batch or its rows can have.").format(
                batch_name, doc.status
            )
        )


def refuse_a_status_that_frees_the_invoices(before, after) -> None:
    """`status` can change after a submit. Only cancelling and rolling back set these two, with ``db_set``."""
    if after.status not in NON_LOCKING_BATCH_STATUSES:
        return
    if not before:
        frappe.throw(_("A new batch cannot start with the status {0}.").format(_(after.status)))
    if before.status != after.status:
        frappe.throw(
            _("The status of batch {0} cannot be changed to {1} by hand.").format(after.name, _(after.status))
        )


def cancel_batch_not_collected(batch_name) -> None:
    """Somebody confirmed that the bank will not collect the file: it was withdrawn or refused there."""
    stored = lock_batch(batch_name)
    if not stored or stored.docstatus != 1:
        frappe.throw(_("Batch {0} is not submitted, so it cannot be cancelled.").format(batch_name))
    batch = frappe.get_doc(BATCH, batch_name)
    batch.batch_log = stored.batch_log
    if stored.sepa_file_generated or stored.submitted_on:
        BatchLoggingUtilities.add_to_document_batch_log(
            batch,
            _(
                "{0} confirmed that the bank will not collect the SEPA file with message number {1}: it was "
                "withdrawn or refused there."
            ).format(frappe.session.user, stored.sepa_message_id or "-"),
        )
    with status_flow(_not_collected_flow(batch_name)):
        batch.cancel()


def take_file_back(batch_name) -> None:
    """Somebody confirmed that the file was not sent. The batch is then as if it never had one.

    Written with ``db_set``: a save can be refused for a reason that staff can only solve after this.
    A row that the file left out keeps its mark, because another batch may have taken its invoice.
    """
    stored = lock_batch(batch_name)
    if not stored or stored.docstatus == 2 or not stored.sepa_file_generated:
        frappe.throw(_("Batch {0} is cancelled or has no SEPA file.").format(batch_name))
    refuse_if_file_is_final(stored, _("So it cannot be marked as not sent."))

    batch = frappe.get_doc(BATCH, batch_name)
    batch.batch_log = stored.batch_log
    BatchLoggingUtilities.add_to_document_batch_log(
        batch,
        _(
            "{0} confirmed that the SEPA file with message number {1} was not sent to the bank. Was this a "
            "mistake? Then make the file again, do not send the new file, and submit and book the batch."
        ).format(frappe.session.user, stored.sepa_message_id),
    )
    status = "Draft" if stored.status == "Generated" else stored.status
    batch.db_set({**NOT_SENT, "status": status, "batch_log": batch.batch_log})
    _move_files_to_the_upload_log(batch_name)


def _move_files_to_the_upload_log(batch_name) -> None:
    """Off the batch, so that nobody sends an old file. Kept, in case it was sent after all."""
    log = frappe.db.get_value(UPLOAD_LOG, {"batch_name": batch_name}, order_by="creation desc")
    for name in frappe.get_all(
        "File",
        filters={
            "attached_to_doctype": BATCH,
            "attached_to_name": batch_name,
            "file_name": ["like", f"sepa-{batch_name}%.xml"],
        },
        pluck="name",
    ):
        frappe.db.set_value(
            "File",
            name,
            {
                "attached_to_doctype": UPLOAD_LOG if log else None,
                "attached_to_name": log,
                "attached_to_field": None,
            },
        )
