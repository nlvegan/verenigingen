"""Whitelisted document actions decide on, and write from, the STORED row.

The desk form calls a document's whitelisted method through ``frappe.handler.run_doc_method``,
which builds the document from the form's posted JSON: the values on ``self`` are what the form
said, not what is stored. An action that guards on a state, or persists fields, must first take
the stored row. Explicit method parameters are the only client input such an action keeps.

This is opt-in, one call at the top of the action. Buttons that deliberately test unsaved form
input (``test_connection`` and similar) do not call it.
"""

import frappe
from frappe import _


def reload_from_stored_row(doc, lock=True):
    """Replace every value on ``doc`` with the stored row, in place, and return ``doc``.

    In place, so the document the handler sends back to the form carries the stored state plus
    whatever the action then changed. A document that has no stored row (unsaved, nameless or
    deleted) is refused with ``DoesNotExistError``.

    ``lock`` takes a ``FOR UPDATE`` read: a second action on the same row waits for the first to
    commit and then reads its result, instead of deciding on the state it saw before. Pass
    ``lock=False`` for an action that calls an external service afterwards, so the row lock is not
    held for the length of the call. The handler's ``check_if_latest`` already compared the posted
    ``modified`` with the stored one when the request began; after this reload ``save()`` compares
    the stored value with itself, so what protects the row against a change in between is the lock
    (and, with ``lock=False``, nothing beyond that early check).
    """
    if not doc.name or doc.is_new():
        raise frappe.DoesNotExistError(_("{0} not found").format(_(doc.doctype)))
    previous = doc.flags.get("for_update")
    doc.flags.for_update = bool(lock)
    try:
        doc.load_from_db()
    finally:
        doc.flags.for_update = previous
    return doc
