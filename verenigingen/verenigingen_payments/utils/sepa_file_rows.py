"""Does the SEPA file of a Direct Debit Batch ask the bank for this row? (#4900)

The status of a row does not say so: a row can be added, changed or set back to Pending after the file was
made. The stored file does. Every route that books a batch row asks ``check_rows_against_file``.
"""

import frappe
from frappe import _

from verenigingen.utils.secure_xml import parse_xml_safely
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_NOT_IN_FILE_CODE, row_left_out_of_file
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id

IN_FILE = "in the file"
NOT_IN_FILE = "not in the file"
# The row says that the file left it out, but the file does ask for it (#4838).
WRONGLY_MARKED = "marked as left out, but in the file"
# The file cannot be read. Such a row stays bookable: older batches must stay processable.
NOT_CHECKED = "not checked"
# The file cannot be read, and an earlier file left the row out. A later one may have asked for it.
DOUBTFUL = "left out once, not checked"


def check_rows_against_file(batch, rows) -> dict:
    """{row name: one of the values above}. ``rows`` need name, invoice, status and result_code."""
    ids = _ids_in_file(batch)
    return {row.name: _check_row(row, ids) for row in rows}


def _check_row(row, ids) -> str:
    left_out = row_left_out_of_file(row.status, row.result_code)
    if ids is None:
        if left_out:
            return NOT_IN_FILE
        return DOUBTFUL if row.result_code == ROW_NOT_IN_FILE_CODE else NOT_CHECKED
    if not _file_asks_for(row.invoice, ids):
        return NOT_IN_FILE
    return WRONGLY_MARKED if left_out else IN_FILE


def why_not_booked(batch_name, invoice, verdict) -> str:
    """For staff, about a row that is not booked because of the file."""
    if verdict == NOT_IN_FILE:
        reason = _("Invoice {0} was not booked: the SEPA file of batch {1} does not ask the bank for it.")
    elif verdict == WRONGLY_MARKED:
        reason = _(
            "Invoice {0} was not booked: its row in batch {1} says that it is not in the SEPA file, but the "
            "SEPA file does ask the bank for it. Do not collect it in another batch. If the bank collected "
            "it, book the payment by hand, with {1} in the field 'SEPA Batch'."
        )
    else:
        reason = _(
            "Invoice {0} was not booked: an earlier SEPA file of batch {1} left it out, and the current file "
            "could not be read. Look in the file that went to the bank. If it asks for this invoice, book "
            "the payment by hand, with {1} in the field 'SEPA Batch'. If not, do not put it in a new batch, "
            "which would be refused: ask the member to pay by bank transfer."
        )
    return reason.format(invoice, batch_name)


def not_checked_message(batch_name, invoices) -> str:
    """For staff, about rows that are booked although the file cannot be read."""
    return _(
        "The SEPA file of batch {0} could not be read, so it was not checked that the file asks the bank for "
        "these invoices. They are booked: {1}. Compare them with the file that went to the bank."
    ).format(batch_name, ", ".join(invoices))


def _file_asks_for(invoice, ids) -> bool:
    """Also under the numbers that an amended invoice had before, as long as the customer is the same."""
    seen = set()
    while invoice not in seen:
        if not ids.isdisjoint(_ids_of(invoice)):
            return True
        seen.add(invoice)
        customer, earlier = _customer_and_earlier_invoice(invoice)
        if not earlier or _customer_and_earlier_invoice(earlier)[0] != customer:
            return False
        invoice = earlier
    return False


def _customer_and_earlier_invoice(invoice) -> tuple:
    return frappe.db.get_value("Sales Invoice", invoice, ["customer", "amended_from"]) or (None, None)


def _ids_of(invoice) -> set:
    """The EndToEndIds that the app has given to this invoice: today's, and those of files before #4002.

    The bare name was used when it already starts with INV-.
    """
    return {build_end_to_end_id(invoice), f"E2E-{invoice}", invoice}


def _ids_in_file(batch) -> set | None:
    """The EndToEndIds in the batch's current file, or None when that file cannot be read.

    ``sepa_file`` can be changed on a draft, so the message id must be the batch's own.
    """
    if not batch.sepa_file:
        return None
    try:
        file_name = frappe.db.get_value("File", {"file_url": batch.sepa_file})
        if not file_name:
            return None
        content = frappe.get_doc("File", file_name).get_content()
        root = parse_xml_safely(content, source_description=f"SEPA file of batch {batch.name}")
    except NON_RESUMABLE_DB_ERRORS:
        raise
    # Not silent: the caller tells staff which invoices were not checked.
    except Exception as e:  # swallow-ok: outcome returned to the caller
        reraise_if_job_timeout(e)
        return None
    if batch.sepa_message_id not in _texts(root, "MsgId"):
        return None
    return _texts(root, "EndToEndId") or None


def _texts(root, tag) -> set:
    return {(element.text or "").strip() for element in root.iter() if element.tag.rpartition("}")[2] == tag}
