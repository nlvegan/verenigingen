# Copyright (c) 2025, Verenigingen
# License: MIT

"""
Payment API endpoints.

Provides whitelisted methods for frontend payment integration.
"""

import frappe
from frappe.utils import flt

from verenigingen.utils.security.api_security_framework import OperationType, public_api
from verenigingen.verenigingen_payments.hooks.payment_hook import PaymentHook


def _resolve_reference_amount(reference_doctype: str, doc) -> float:
    """Server-derived payment amount for a reference document.

    A guest caller's own `amount` argument is never trusted for the actual
    gateway call (#1048): it would let an unauthenticated caller name an
    arbitrary sum, independent of what is actually owed on the resolved
    document -- e.g. paying EUR 0.01 against a reference the webhook
    completion logic later treats as fully settled just because a
    successful payment_id was logged against it. Returns 0 for anything
    unresolved, so callers fail closed (PaymentHook.initiate_payment's own
    amount validation rejects <= 0 with a generic message).
    """
    if reference_doctype == "Donation":
        return flt(getattr(doc, "amount", 0))
    if reference_doctype == "Sales Invoice":
        # #209/#856: a DRAFT Sales Invoice's outstanding_amount mirrors its
        # grand_total (never 0) -- it does NOT mean "nothing owed yet" --
        # so outstanding_amount alone cannot distinguish "draft, unsubmitted"
        # from "submitted and fully settled". Require docstatus == 1
        # (submitted) before trusting the balance at all. This is NOT used
        # as evidence a payment posted (#382) -- only that the invoice
        # itself is a real, finalized financial document.
        if getattr(doc, "docstatus", 0) != 1:
            return 0.0
        # #1066: once submitted, outstanding_amount <= 0 means settled (or
        # over-credited) -- nothing left to collect. The previous fallback
        # to grand_total here recharged the FULL original amount on an
        # already-paid invoice.
        outstanding = flt(getattr(doc, "outstanding_amount", 0))
        return outstanding if outstanding > 0 else 0.0
    if reference_doctype == "Payment Plan Payment":
        return flt(getattr(doc, "amount", 0))
    return 0.0


@frappe.whitelist(allow_guest=True)
@public_api(operation_type=OperationType.PUBLIC)
def get_payment_methods(context: str | None = None) -> dict:
    """
    Get available payment methods for the given context.

    Args:
        context: JSON string with context options:
            - recurring: bool - Only return methods supporting recurring
            - form_type: str - Form type (donation, membership, event)

    Returns:
        {
            "success": True,
            "methods": [
                {
                    "id": "mollie",
                    "label": "Online Payment",
                    "description": "...",
                    "supports_recurring": True,
                    "type": "redirect"
                },
                ...
            ]
        }
    """
    ctx = frappe.parse_json(context) if context else {}
    methods = PaymentHook.get_available_methods(ctx)

    return {"success": True, "methods": methods}


@frappe.whitelist(allow_guest=True)
@public_api(operation_type=OperationType.PUBLIC)
def get_payment_status(method: str, payment_id: str) -> dict:
    """
    Check payment status.

    Args:
        method: Payment method ID
        payment_id: Payment identifier from gateway

    Returns:
        {
            "status": "pending" | "paid" | "failed" | "expired",
            "data": {...}
        }
    """
    return PaymentHook.get_payment_status(method, payment_id)
