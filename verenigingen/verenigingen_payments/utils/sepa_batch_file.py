"""A Direct Debit Batch that has a SEPA file is fixed: the bank may have that file (#4918, #4809).

The app does not know whether staff sent the file. So the batch keeps describing it, until somebody who may
process batches says that it was not sent (`take_file_back`).
"""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import cstr, flt, formatdate, get_datetime, getdate, today

from verenigingen.utils.status_transition_guard import AUTOMATED_BATCH_PROCESSING, in_server_context
from verenigingen.verenigingen_payments.utils.sepa_constants import (
    ROW_NOT_IN_FILE_CODE,
    SHORTFALL_BATCH_STATUS,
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
        SELECT name, docstatus, status, submitted_on, batch_log, {", ".join(NOT_SENT)}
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
    changes = _changes_to_the_file(before, after)
    if changes:
        _refuse(before.name, _("Not saved: {0}.").format(", ".join(changes)))


# What happened to the file, and what the bank answered. The app's own actions write these with ``db_set``.
HISTORY_FIELDS = ("status", "submitted_on", "sepa_payment_info_id", "sepa_generation_date")
ROW_HISTORY_FIELDS = ("status", "result_code", "result_message")


def refuse_a_changed_history(before, after) -> None:
    """The app writes what happened to a batch, and every save keeps it: of the form, the list, an import or
    the API. ``before`` is the stored batch, or None for a new one.
    """
    changes = _changed_history(before, after, HISTORY_FIELDS, {"status": _new_statuses(before)})
    old_rows = {row.name: row for row in (before.invoices if before else [])}
    for row in after.invoices:
        changes += [
            _("row {0}: {1}").format(row.idx, label)
            for label in _changed_row_history(old_rows.get(row.name), row)
        ]
    if changes:
        frappe.throw(
            _(
                "Batch {0} is not saved. This is written by the app itself: {1}. Reload the page, and use the "
                "buttons on the batch."
            ).format(after.name or "", ", ".join(changes))
        )


def refuse_a_changed_row_history(before, row) -> None:
    """For a row that is saved on its own."""
    changes = _changed_row_history(before, row)
    if changes:
        frappe.throw(
            _("Row {0} of batch {1} is not saved. This is written by the app itself: {2}.").format(
                row.idx, row.parent, ", ".join(changes)
            )
        )


def _changed_row_history(before, row) -> list[str]:
    return _changed_history(before, row, ROW_HISTORY_FIELDS, {"status": ("Pending",)})


def _new_statuses(before) -> tuple:
    """The monthly run saves a new batch that already says that it could not add every invoice."""
    if not before and in_server_context(AUTOMATED_BATCH_PROCESSING):
        return ("Draft", SHORTFALL_BATCH_STATUS)
    return ("Draft",)


def _changed_history(before, after, fieldnames, new_values) -> list[str]:
    """The labels that differ. Without ``before``, a field must be empty or have one of its ``new_values``."""
    changed = []
    for fieldname in fieldnames:
        df = after.meta.get_field(fieldname)
        value = _plain(df, after)
        if before:
            same = value == _plain(df, before)
        else:
            same = not value or value in new_values.get(fieldname, ())
        if not same:
            changed.append(_(df.label))
    return changed


def check_the_right_to_make_the_file(batch_name) -> None:
    """Asked for the stored batch, and before anything of it is read."""
    frappe.has_permission(BATCH, "write", doc=batch_name, throw=True)


def refuse_an_unsaved_batch() -> None:
    frappe.throw(_("Save the batch first. The SEPA file is made from the saved batch."))


def load_stored(batch) -> None:
    """Fill ``batch`` with what is stored now, locked. The file is made from that.

    Refused when ``batch`` would give another file: changes in the form that are not saved, or a save by
    somebody else after ``batch`` was read.
    """
    stored = frappe.get_doc(BATCH, batch.name, for_update=True)
    changes = _changes_to_the_file(stored, batch)
    if changes:
        frappe.throw(
            _(
                "The SEPA file is made from the saved batch, and batch {0} was saved with other values: {1}. "
                "Save the batch first, or reload the page."
            ).format(batch.name, ", ".join(changes))
        )
    batch.flags.for_update = True  # without it, this reads what was stored when the request began
    batch.load_from_db()
    batch.flags.for_update = False


def choose_collection_date(batch, collection_date) -> None:
    """The date that staff choose when they make the file. ``batch`` is stored and locked."""
    try:
        date = getdate(collection_date)
    except frappe.ValidationError:
        date = None
    if not date:
        frappe.throw(_("{0} is not a date.").format(collection_date))
    if date == getdate(batch.batch_date):
        return
    if batch.sepa_file_generated:
        _refuse(
            batch.name,
            _("Not changed: {0}.").format(_(batch.meta.get_label("batch_date"))),
            draft=batch.docstatus == 0,
        )
    refuse_a_date_in_the_past(batch, date)
    batch.db_set("batch_date", date)


def _changes_to_the_file(before, after) -> list[str]:
    changes = _changed_fields(before, after, FILE_FIELDS)
    old_rows = {row.name: row for row in before.invoices}
    for row in after.invoices:
        old = old_rows.pop(row.name, None)
        if old is None:
            changes.append(_("row {0} is new").format(row.idx))
            continue
        fields = [df.fieldname for df in row.meta.fields if df.fieldname in row.meta.get_valid_columns()]
        changes += [_("row {0}: {1}").format(old.idx, label) for label in _changed_fields(old, row, fields)]
    return changes + [_("row {0} was removed").format(row.idx) for row in old_rows.values()]


def refuse_if_draft_has_file(batch_name) -> None:
    stored = lock_batch(batch_name)
    if stored and stored.docstatus == 0 and stored.sepa_file_generated:
        _refuse(batch_name)


def refuse_if_batch_has_file(batch_name):
    """For a row that is saved or deleted on its own. Returns the locked batch."""
    stored = lock_batch(batch_name)
    if stored and stored.docstatus != 2 and stored.sepa_file_generated:
        _refuse(batch_name, draft=stored.docstatus == 0)
    return stored


def refuse_unless_draft_without_file(batch_name) -> None:
    """For an action that changes or removes rows."""
    stored = refuse_if_batch_has_file(batch_name)
    if stored and stored.docstatus != 0:
        frappe.throw(_("Batch {0} is not a draft, so its rows are not changed.").format(batch_name))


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


def refuse_a_date_in_the_past(batch, date=None) -> None:
    """For a batch without a file: the bank cannot collect on a day that is over."""
    date = date or batch.batch_date
    if date and getdate(date) < getdate(today()):
        frappe.throw(
            _(
                "Batch date {0} is in the past. A SEPA collection cannot be scheduled "
                "for a past date -- set the batch date to today or a future date."
            ).format(date)
            + (
                " "
                + _("Batch {0} is submitted: choose a later date when you make the file.").format(batch.name)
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
    if df.fieldtype == "Datetime":
        return get_datetime(value).replace(microsecond=0) if value else None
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


def _bank_used_the_file(batch_name) -> bool:
    """Also a cancelled payment: that is how a returned debit looks."""
    # A locking read, so that a row that another session has just booked counts too.
    answered = frappe.db.sql(
        """
        SELECT name FROM `tabDirect Debit Batch Invoice`
        WHERE parent = %s AND IFNULL(status, '') NOT IN ('', 'Pending')
          AND NOT (status = 'Failed' AND IFNULL(result_code, '') = %s)
        LIMIT 1 LOCK IN SHARE MODE
        """,
        (batch_name, ROW_NOT_IN_FILE_CODE),
    )
    return bool(
        answered
        or frappe.db.exists("Payment Entry", {"custom_sepa_batch": batch_name, "docstatus": ["!=", 0]})
        or frappe.db.exists("Payment Entry", {"reference_no": batch_name, "docstatus": ["!=", 0]})
        or frappe.db.exists("Bank Transaction", {"custom_sepa_batch": batch_name, "docstatus": ["!=", 2]})
    )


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
