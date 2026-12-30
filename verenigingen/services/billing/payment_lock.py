# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""No payment is booked on an invoice that is cancelled at the same moment (#4996).

ERPNext checks that the invoice is submitted, but at REPEATABLE READ that check reads the data of when the
transaction began. An invoice that was cancelled after that still looks submitted, and the money ended up on it
without a word. So the Payment Entry takes the lock on its invoices before it writes to the ledger, and looks again
at what is committed now. A cancellation takes the same lock first, so one of the two always sees the other.
"""

import frappe
from frappe import _

INVOICE = "Sales Invoice"


def refuse_a_cancelled_invoice(doc):
    """Payment Entry, before it is submitted, and when an amount is allocated later on.

    Raised as a deadlock: the routes that book payments by themselves try again then, and see the cancellation.
    """
    before = doc.get_doc_before_save()
    known = _invoices(before) if before and before.docstatus == 1 else set()
    # By name, as a Direct Debit Batch does: two of them then never wait for each other
    for name in sorted(_invoices(doc) - known):
        status = frappe.db.sql(f"SELECT docstatus FROM `tab{INVOICE}` WHERE name = %s FOR UPDATE", name)
        if not status or status[0][0] != 1:
            # As the server does at a real deadlock. Without it the next try would read the same old data, and a caller
            # that logs the error and goes on would keep the draft.
            frappe.db.rollback()
            raise frappe.QueryDeadlockError(
                _("Invoice {0} was just cancelled by somebody else. Try again.").format(name)
            )


def _invoices(doc):
    return {row.reference_name for row in doc.references if row.reference_doctype == INVOICE}
