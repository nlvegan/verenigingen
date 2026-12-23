"""Book a refund Payment Entry straight through ``create_unified_payment_entry`` (#4469).

``create_refund_payment_entry`` was a convenience wrapper around this call with no
production caller (its only entry, ``RefundHandler``, was never wired in), so it was
deleted. Several tests used it as the driver for the "Pay" branch of
``create_unified_payment_entry`` -- which IS live, through the webhook wrapper's
forward-linked reversal. This helper keeps those tests on that branch, with the same
reference key (``{payment}_refund_{refund}``) and description the wrapper produced.

It passes NO ``forward_payment_entry``: the tests that use it exercise the
idempotency, date and audit-remark behaviour of the writer, not the account
resolution the forward Payment Entry governs (#4353).
"""

from typing import Any, Optional

from verenigingen.verenigingen_payments.mollie.utils.unified_payment_entry_creator import (
    create_unified_payment_entry,
)


def book_refund_pe_4469(
    donation_doc,
    mollie_payment_id: str,
    refund_id: str,
    refund_amount: float,
    refund_date: Optional[str] = None,
) -> Optional[Any]:
    return create_unified_payment_entry(
        donation_doc=donation_doc,
        mollie_payment_id=mollie_payment_id,
        amount=refund_amount,
        payment_type="Pay",
        reference_suffix=f"_refund_{refund_id}",
        refund_date=refund_date,
        description=f"Refund {refund_id} of €{refund_amount:.2f}",
    )
