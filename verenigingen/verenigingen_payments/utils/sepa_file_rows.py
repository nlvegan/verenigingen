"""Does the SEPA file of a Direct Debit Batch ask the bank for this row? (#4900)

The status of a row does not say so: a row can be added, changed or set back to Pending after the file was
made. The stored file does. Mark as Processed asks ``check_rows_against_file``. The routes that book a bank
deposit ask ``rows_for_a_deposit``, which is stricter: staff did not look at the rows (#4939).
"""

from typing import NamedTuple

import frappe
from frappe import _
from frappe.utils import flt, getdate

from verenigingen.utils.secure_xml import parse_xml_safely
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_NOT_IN_FILE_CODE, row_left_out_of_file
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import (
    build_end_to_end_id,
    invoice_name_from_end_to_end_id,
)
from verenigingen.verenigingen_payments.utils.staff_text import staff_text

IN_FILE = "in the file"
NOT_IN_FILE = "not in the file"
# The row says that the file left it out, but the file does ask for it (#4838).
WRONGLY_MARKED = "marked as left out, but in the file"
# The file cannot be read. Staff can still book such a row with Mark as Processed, but no deposit does.
NOT_CHECKED = "not checked"
# The file cannot be read, and an earlier file left the row out. A later one may have asked for it.
DOUBTFUL = "left out once, not checked"


class DepositRows(NamedTuple):
    """What a bank deposit for a batch pays (#4939)."""

    rows: list  # the rows that the file asks for and that still say the same as the file
    left_out: list  # the rows that the file does not ask for
    amount: float  # what the file asks the bank for
    problem: str | None  # for staff: why no deposit may be booked with this batch by itself


class _Transaction(NamedTuple):
    end_to_end_id: str
    mandate_id: str
    amount: float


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


def rows_for_a_deposit(batch) -> DepositRows:
    """Which rows of ``batch`` a bank deposit pays: those that the stored file asks for (#4939).

    Whether their mandate is valid today does not matter, because the bank has already collected the money.
    When the file and the rows do not tell the same, it is not clear what a deposit paid: see ``problem``.
    """
    transactions = _transactions_in_file(batch)
    if not transactions:
        return DepositRows([], [], 0.0, _no_file_problem(batch))
    by_id = {transaction.end_to_end_id: transaction for transaction in transactions}
    rows, left_out, differences, seen = [], [], [], []
    for row in batch.invoices:
        asked = _transaction_of(row.invoice, by_id)
        if not asked:
            left_out.append(row)
            continue
        difference = _difference_with_file(row, asked, asked in seen)
        seen.append(asked)
        if difference:
            differences.append(f"{row.invoice}: {difference}")
        else:
            rows.append(row)
    for transaction in transactions:
        if transaction in seen:
            seen.remove(transaction)
        else:
            invoice = invoice_name_from_end_to_end_id(transaction.end_to_end_id) or transaction.end_to_end_id
            differences.append(
                f"{staff_text(invoice)}: " + _("the file asks for it, but the batch has no row for it.")
            )
    problem = None
    if differences:
        problem = _(
            "Nothing was booked for batch {0}, because it does not say the same as its SEPA file. {1} Compare "
            "the deposit with the SEPA file. Then book the payments by hand as Payment Entries, with {0} in "
            "the field 'SEPA Batch', and link the Bank Transaction to them."
        ).format(batch.name, " ".join(differences))
    amount = flt(sum(transaction.amount for transaction in transactions), 2)
    return DepositRows(rows, left_out, amount, problem)


def left_out_message(batch_name, claim) -> str:
    """For staff, about a deposit that is not the amount that the file asked for."""
    if not claim.left_out:
        return _(
            "The SEPA file of batch {0} asks the bank for {1}, and the deposit is another amount. Find out what "
            "the deposit paid, and book it by hand."
        ).format(batch_name, claim.amount)
    return _("The SEPA file of batch {0} asks the bank for {1}, and not for these invoices: {2}.").format(
        batch_name, claim.amount, ", ".join(row.invoice for row in claim.left_out)
    )


def stopped_mandates_message(batch_name, rows) -> str | None:
    """For staff, about booked rows whose mandate is not valid today, or None (#4939)."""
    valid = {
        mandate.mandate_id
        for mandate in frappe.get_all(
            "SEPA Mandate",
            {"mandate_id": ["in", [row.mandate_reference or "" for row in rows]], "status": "Active"},
            ["mandate_id", "expiry_date"],
        )
        if not mandate.expiry_date or getdate(mandate.expiry_date) >= getdate()
    }
    stopped = [row for row in rows if row.mandate_reference not in valid]
    if not stopped:
        return None
    return _(
        "Booked, because the SEPA file of batch {0} asked the bank for it, but the SEPA mandate is not valid "
        "any more: {1}. Check whether it had stopped before the collection: then the member can get the money "
        "back from the bank."
    ).format(
        batch_name,
        ", ".join(
            _("{0} (mandate {1})").format(r.invoice, staff_text(r.mandate_reference) or "-") for r in stopped
        ),
    )


def _no_file_problem(batch) -> str:
    problem = _(
        "Nothing was booked for batch {0}: its SEPA file is missing or could not be read, so it is not known "
        "which invoices the deposit pays. Look in the file that went to the bank. If it asks for all invoices "
        "of the batch, use Mark as Processed, and link the Bank Transaction to the Payment Entries by hand. "
        "If not, book the payments by hand as Payment Entries, with {0} in the field 'SEPA Batch'."
    ).format(batch.name)
    left_out_once = [row.invoice for row in batch.invoices if row.result_code == ROW_NOT_IN_FILE_CODE]
    if left_out_once:
        problem += " " + _("An earlier file left out: {0}.").format(", ".join(left_out_once))
    return problem


def _difference_with_file(row, asked, asked_twice) -> str | None:
    """For staff: what this row says differently from the file, or whose it is not. None when it is right."""
    if asked_twice:
        return _("the batch has more than one row for it.")
    if row_left_out_of_file(row.status, row.result_code):
        return _("its row says that it is not in the SEPA file, but the file asks the bank for it.")
    if (row.mandate_reference or "").strip() != asked.mandate_id:
        return _("the row has mandate {0}, and the file has mandate {1}.").format(
            staff_text(row.mandate_reference) or "-", staff_text(asked.mandate_id) or "-"
        )
    if flt(row.amount, 2) != asked.amount:
        return _("the row has the amount {0}, and the file has {1}.").format(flt(row.amount, 2), asked.amount)
    customer = frappe.db.get_value("Member", row.member, "customer")
    invoice_customer = frappe.db.get_value("Sales Invoice", row.invoice, "customer")
    # A member without a customer, or an invoice that is gone, is refused later, with its own text.
    if customer and invoice_customer and customer != invoice_customer:
        return _("it is not an invoice of member {0}, who is on the row.").format(row.member)
    owner = frappe.db.get_value("SEPA Mandate", {"mandate_id": asked.mandate_id}, "member")
    if owner and owner != row.member:
        return _("mandate {0} is not of member {1}, who is on the row.").format(
            staff_text(asked.mandate_id), row.member
        )
    return None


def _file_asks_for(invoice, ids) -> bool:
    return any(not ids.isdisjoint(names) for names in _ids_over_time(invoice))


def _transaction_of(invoice, by_id) -> _Transaction | None:
    for names in _ids_over_time(invoice):
        for name in names & by_id.keys():
            return by_id[name]
    return None


def _ids_over_time(invoice):
    """The ids of this invoice, then those of the numbers that an amended invoice had before, as long as the
    customer is the same."""
    seen = set()
    while invoice not in seen:
        yield _ids_of(invoice)
        seen.add(invoice)
        customer, earlier = _customer_and_earlier_invoice(invoice)
        if not earlier or _customer_and_earlier_invoice(earlier)[0] != customer:
            return
        invoice = earlier


def _customer_and_earlier_invoice(invoice) -> tuple:
    return frappe.db.get_value("Sales Invoice", invoice, ["customer", "amended_from"]) or (None, None)


def _ids_of(invoice) -> set:
    """The EndToEndIds that the app has given to this invoice: today's, and those of files before #4002.

    The bare name was used when it already starts with INV-.
    """
    return {build_end_to_end_id(invoice), f"E2E-{invoice}", invoice}


def _ids_in_file(batch) -> set | None:
    """The EndToEndIds in the batch's current file, or None when that file cannot be read."""
    root = _file_of_batch(batch)
    return None if root is None else _texts(root, "EndToEndId") or None


def _transactions_in_file(batch) -> list[_Transaction]:
    """What the batch's current file asks the bank for. Empty when that cannot be read."""
    root = _file_of_batch(batch)
    if root is None:
        return []
    found = []
    for element in root.iter():
        if element.tag.rpartition("}")[2] != "DrctDbtTxInf":
            continue
        end_to_end_id, mandate_id, amount = (
            next(iter(_texts(element, tag)), "") for tag in ("EndToEndId", "MndtId", "InstdAmt")
        )
        found.append(_Transaction(end_to_end_id, mandate_id, flt(amount, 2)))
    return found


def _file_of_batch(batch):
    """The root of the batch's current file, or None when that file cannot be read.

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
    return root


def _texts(root, tag) -> set:
    return {(element.text or "").strip() for element in root.iter() if element.tag.rpartition("}")[2] == tag}
