"""Fault-injection helpers for the non-resumable Payment Entry booking suites.

`test_mollie_unified_pe_non_resumable_4123` (Receive/Pay) and
`test_mollie_donation_pe_non_resumable_4155` (the donation webhook) each carried a copy of
the same three helpers; the duplicate-helper ratchet reported them. They live here once.

The two suites differ only in HOW they find the Payment Entry rows a booking left (4123 by
party and payment type, 4155 by reference_no), so ``assert_nothing_posted`` takes the rows
as an argument instead of looking them up.
"""

from contextlib import contextmanager
from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import PaymentEntry

from verenigingen.utils.transaction_errors import rollback_to_savepoint


def inject_payment_entry_fault(seam, error_class, message):
    """Patch the Payment Entry so the booking raises ``error_class(message)`` at ``seam``.

    ``before_posting`` fails the ``submit`` call; any other seam (``on_submit``) fails after
    the docstatus-1 row exists, which is the shape that strands a row without GL entries.
    """
    error = error_class(message)
    if seam == "before_posting":
        return patch.object(PaymentEntry, "submit", side_effect=error)
    return patch.object(PaymentEntry, "on_submit", side_effect=error)


@contextmanager
def owner_rolls_back():
    """Model the transaction owner a propagated lock error reaches: it rolls the unit of work back.

    A faked 1213/1205 cannot make the server do that, and the booking paths deliberately do
    not roll back on one (insert_and_submit_atomically leaves it to the owner). Without this a
    subtest's leftover row would be adopted by the next subtest as "already exists".
    """
    savepoint = f"np_lock_{frappe.generate_hash(length=8)}"
    frappe.db.savepoint(savepoint)
    try:
        yield
    finally:
        rollback_to_savepoint(savepoint)


def assert_nothing_posted(test_case, rows):
    """Assert none of ``rows`` (dicts with ``name``/``docstatus``) is submitted or has live GL entries."""
    test_case.assertEqual(
        [r for r in rows if r.docstatus == 1],
        [],
        "a submitted Payment Entry survived the failed booking",
    )
    names = [r.name for r in rows]
    test_case.assertEqual(
        frappe.db.count(
            "GL Entry",
            {"voucher_type": "Payment Entry", "voucher_no": ["in", names or [""]], "is_cancelled": 0},
        ),
        0,
        "the failed booking left live GL entries",
    )
