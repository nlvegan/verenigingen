# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""
ING Checkout Payment API Endpoints

Whitelisted methods for initiating payments and checking status.
"""

from decimal import ROUND_HALF_UP, Decimal

import frappe
from frappe import _
from frappe.utils import get_url

from verenigingen.utils.member_utils import get_current_user_member_name, member_solely_holds_customer
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api, standard_api
from verenigingen.utils.security.guest_return_tokens import generate_guest_return_token
from verenigingen.verenigingen_payments.ing_checkout.api.mandate import _is_staff, _refuse_mandate_access
from verenigingen.verenigingen_payments.ing_checkout.client import PayNLError, get_client
from verenigingen.verenigingen_payments.utils import charge_amount

# Namespace of the return token minted into the ING return URL and checked by
# templates/pages/payment_success.py (#2038); distinct from "payment_success" (Mollie).
ING_RETURN_TOKEN_PURPOSE = "ing_checkout_return"

# Payment Method IDs
PAYMENT_METHOD_IDEAL = 10
PAYMENT_METHOD_BANCONTACT = 436
PAYMENT_METHOD_CREDITCARD = 706

# Name that no reference document carries, used to run the same lookups for an unknown order id
# as for a known one (#1328); the result is always discarded.
_NO_SUCH_REFERENCE = "-"


def _caller_owns_reference(reference_doctype, reference_name) -> bool:
    """Whether the calling member owns the reference document (#2814, ruling #1101).

    Only these reference doctypes have an owner rule; any other is refused to non-staff (fail
    closed). A missing document and someone else's document both answer False after the same
    lookups, so a caller cannot tell them apart (#1328).
    """
    if not isinstance(reference_doctype, str) or not isinstance(reference_name, str):
        return False
    current_member = get_current_user_member_name()
    # Looked up for every doctype so a Member- or Payment Plan Payment-referenced order costs the
    # same queries as an invoice-referenced (or unknown) one (#1328).
    member_customer = frappe.db.get_value("Member", current_member, "customer") if current_member else None
    sole_customer_holder = member_solely_holds_customer(current_member, member_customer)
    if reference_doctype == "Member":
        owner = frappe.db.get_value("Member", reference_name, "name")
        mine = current_member
    elif reference_doctype == "Payment Plan Payment":
        owner = frappe.db.get_value("Payment Plan Payment", reference_name, "member")
        mine = current_member
    elif reference_doctype == "Sales Invoice":
        # Same customer rule as mandate.py. A blank-member invoice is claimed through its Customer
        # alone, which is refused when another Member shares that Customer (#2493).
        invoice = frappe.db.get_value("Sales Invoice", reference_name, ["customer", "member"], as_dict=True)
        if invoice and invoice.member:
            # A member-set invoice belongs to that Member alone, whatever Customer they share.
            owner, mine = invoice.member, current_member
        else:
            owner = invoice.customer if invoice else None
            mine = member_customer if sole_customer_holder else None
    else:
        return False
    return bool(owner and mine and owner == mine)


def _require_reference_access(reference_doctype, reference_name) -> None:
    """Refuse unless the caller is staff or owns the reference document (#2814)."""
    if not _is_staff() and not _caller_owns_reference(reference_doctype, reference_name):
        _refuse_mandate_access()


def _require_order_access(transaction_id) -> None:
    """Refuse unless the caller is staff or owns the document the Pay.nl order was made for.

    An unknown order id runs the same lookups as a known one against a placeholder reference and
    is refused the same way (#1328).
    """
    if _is_staff():
        return
    order = None
    if isinstance(transaction_id, str):
        order = frappe.db.get_value(
            "ING Checkout Transaction",
            {"transaction_id": transaction_id},
            ["reference_doctype", "reference_name"],
            as_dict=True,
        )
    owns = _caller_owns_reference(
        order.reference_doctype if order else "Sales Invoice",
        order.reference_name if order else _NO_SUCH_REFERENCE,
    )
    if not (order and owns):
        _refuse_mandate_access()


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def test_connection() -> dict:
    """
    Test the Pay.nl API connection.

    Returns:
        dict with success status and message
    """
    try:
        client = get_client()
        result = client.test_connection()
        return result
    except Exception as e:
        return {
            "success": False,
            "message": str(e),
        }


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def create_ideal_payment(
    reference_doctype: str,
    reference_name: str,
    amount: float,
    description: str,
) -> dict:
    """
    Create an iDEAL payment for a document.

    Args:
        reference_doctype: DocType to link payment to (e.g., "Sales Invoice")
        reference_name: Document name
        amount: Amount in EUR (e.g., 25.00)
        description: Payment description (shown on bank statement, max 30 chars)

    Returns:
        dict with:
            - success: bool
            - transaction_id: Pay.nl order ID
            - redirect_url: URL to redirect user for payment
            - message: Status message

    Example:
        result = create_ideal_payment(
            reference_doctype="Sales Invoice",
            reference_name="INV-2025-001",
            amount=25.00,
            description="Membership fee 2025"
        )
        # Redirect user to result["redirect_url"]

    Note:
        There is deliberately no return_url parameter (#2568): any caller clearing the HIGH
        tier could otherwise pick where Pay.nl sends the payer back. The return URL is the
        admin-set `default_return_url` or our own /payment_success page (as #2513 did for Mollie).

        This is a thin whitelisted wrapper around `create_ideal_order`, which
        holds the actual order-creation logic and is also called directly by
        trusted internal callers (e.g. other payment gateways) that don't go
        through the whitelist/request layer.
    """
    _require_reference_access(reference_doctype, reference_name)
    try:
        # Validate inputs
        if not reference_doctype or not reference_name:
            frappe.throw(_("Reference document is required"))
        if not amount or amount <= 0:
            frappe.throw(_("Amount must be greater than 0"))
    except Exception as e:
        frappe.log_error(
            title="ING Checkout Payment Error",
            message=f"Unexpected error creating iDEAL payment: {str(e)}",
        )
        return {
            "success": False,
            "message": _("An unexpected error occurred"),
        }

    result = create_ideal_order(reference_doctype, reference_name, amount, description)
    if result.get("success"):
        # Pay.nl has the order: a later error must not undo our record of it (#4846)
        frappe.db.commit()
    return result


def create_ideal_order(
    reference_doctype: str,
    reference_name: str,
    amount: float,
    description: str = None,
    return_url: str = None,
) -> dict:
    """
    Core iDEAL order creation, without the whitelist/security decorators.

    Builds the Pay.nl order, creates the `ING Checkout Transaction` tracking
    record, and returns the same shape as `create_ideal_payment`. Callers are
    trusted to have already authorized the request (e.g. a payment gateway
    acting on behalf of an authenticated flow) - the reference-document
    existence check and read-permission check below still run regardless,
    since they are cheap and reference-document specific.

    Args:
        reference_doctype: DocType to link payment to (e.g., "Sales Invoice")
        reference_name: Document name
        amount: Amount in EUR (e.g., 25.00)
        description: Payment description (shown on bank statement, max 30 chars)
        return_url: Optional URL to redirect after payment

    Returns:
        dict with:
            - success: bool
            - transaction_id: Pay.nl order ID
            - redirect_url: URL to redirect user for payment
            - reference: Structured reference (DOCTYPE_CODE-DOCUMENT_NAME; Pay.nl refuses ":" with a 422, #2057)
            - message: Status message
    """
    try:
        # Check document exists
        if not frappe.db.exists(reference_doctype, reference_name):
            frappe.throw(_("Reference document not found: {0} {1}").format(reference_doctype, reference_name))

        # SECURITY: Verify user has permission to access reference document
        # This prevents users from creating payments for documents they cannot access
        ref_doc = frappe.get_doc(reference_doctype, reference_name)
        ref_doc.check_permission("read")

        # Ownership (#2814) is enforced by create_ideal_payment BEFORE this runs; that gate, not
        # check_permission("read") above (which a board member passes for a foreign invoice),
        # is what keeps a forbidden invoice's settled state unobservable. A direct caller of
        # create_ideal_order is trusted and sees this refusal (measured, #3023).
        amount = _ing_amount_to_charge(ref_doc, amount)
        if amount is None:
            return {"success": False, "message": _("There is nothing left to pay on this document.")}

        # Get settings
        from verenigingen.verenigingen_payments.doctype.ing_checkout_settings.ing_checkout_settings import (
            get_ing_checkout_settings,
        )

        settings = get_ing_checkout_settings()
        client = get_client(settings)

        # Build return URL
        # Pay.nl appends the order id to the return URL; the return page accepts `id` and `orderId`
        # Only OUR default page gets a return token (#2038). An internal caller's return_url (the
        # whitelisted endpoint passes none, #2568) or a
        # stored default_return_url override points at a page we do not render, so handing it
        # a proof would only leak it to that page; the override wins unchanged (as Mollie's does).
        if not return_url:
            return_url = settings.default_return_url or build_default_return_url(
                reference_doctype, reference_name
            )

        # Build webhook URL
        webhook_url = (
            f"{get_url()}/api/method/"
            "verenigingen.verenigingen_payments.ing_checkout.api.webhook.handle_payment"
        )

        # Create structured reference for reliable parsing
        # Format: DOCTYPE_CODE-DOCUMENT_NAME. Not ':' (#2057): Pay.nl Order:Create answers 422
        # "reference: Deze waarde is niet geldig" for a colon; '-' and digits were accepted.
        DOCTYPE_CODES = {
            "Sales Invoice": "SINV",
            "Member": "MEM",
            "Purchase Invoice": "PINV",
            "Payment Plan Payment": "PPP",
        }
        doctype_code = DOCTYPE_CODES.get(reference_doctype, reference_doctype[:4].upper())
        reference = f"{doctype_code}-{reference_name}"

        # Convert amount to cents using Decimal to avoid float precision issues
        # e.g., 19.99 * 100 = 1998.9999... with floats, but 1999 with Decimal
        amount_cents = int(Decimal(str(amount)) * 100)

        # Truncate description to 30 chars (bank statement limit)
        description = description[:30] if description else "Payment"

        # Create order
        order_data = {
            "serviceId": settings.service_id,
            "amount": {
                "value": amount_cents,
                "currency": "EUR",
            },
            "description": description,
            "reference": reference,
            "returnUrl": return_url,
            "exchangeUrl": webhook_url,
            "paymentMethod": {
                "id": PAYMENT_METHOD_IDEAL,
            },
        }

        response = client.create_order(order_data)

        # Extract redirect URL
        redirect_url = None
        if "links" in response:
            redirect_url = response["links"].get("redirect")
        elif "order_url" in response:
            redirect_url = response["order_url"]

        order_id = response.get("id")

        # Create ING Checkout Transaction record for tracking
        from verenigingen.verenigingen_payments.doctype.ing_checkout_transaction.ing_checkout_transaction import (
            get_or_create_transaction,
        )

        transaction = get_or_create_transaction(
            transaction_id=order_id,
            reference_doctype=reference_doctype,
            reference_name=reference_name,
            amount=amount,
            payment_method="iDEAL",
        )
        transaction.redirect_url = redirect_url
        transaction.return_url = return_url
        transaction.raw_request = frappe.as_json(order_data)
        transaction.raw_response = frappe.as_json(response)
        # SECURITY JUSTIFICATION: ignore_permissions=True is acceptable here because:
        # 1. User is authenticated (whitelisted method without allow_guest)
        # 2. Permission validated on reference document (ref_doc.check_permission above)
        # 3. Transaction is a tracking record for user's own payment request
        # 4. @standard_api decorator provides audit logging
        transaction.save(ignore_permissions=True)

        frappe.logger().info(
            f"Created iDEAL payment: order_id={order_id}, transaction={transaction.name}, "
            f"reference={reference}, amount={amount}"
        )

        return {
            "success": True,
            "transaction_id": order_id,
            "redirect_url": redirect_url,
            "reference": reference,
            "message": _("Payment created successfully"),
        }

    except PayNLError as e:
        frappe.log_error(
            title="ING Checkout Payment Error",
            message=f"Failed to create iDEAL payment: {str(e)}",
        )
        return {
            "success": False,
            "message": str(e),
        }
    except Exception as e:
        frappe.log_error(
            title="ING Checkout Payment Error",
            message=f"Unexpected error creating iDEAL payment: {str(e)}",
        )
        return {
            "success": False,
            "message": _("An unexpected error occurred"),
        }


def _ing_amount_to_charge(ref_doc, caller_amount):
    """What Pay.nl is asked to collect for ``ref_doc``; None means refuse (nothing to collect).

    A Sales Invoice charges its ``outstanding_amount`` (maintainer ruling #2225, as for Mollie):
    a caller-sent figure is ignored. The paid webhook books the amount stored on the ING
    Checkout Transaction, so a caller amount below the outstanding left the invoice "Partly
    Paid" and one above it booked an unallocated credit (#3023). A draft is refused because its
    outstanding mirrors grand_total (#209/#856); a settled or over-credited invoice has nothing
    left. A Payment Plan Payment charges its own ``amount`` through the same
    ``hooks.api._resolve_reference_amount`` (#3076); the paid webhook
    books that row amount, so a lower caller figure was booked as paid in full. A row with no
    positive amount is refused. Other reference doctypes (Member) have no server-side amount
    source and keep the caller's: a product decision, not settled here.
    """
    if ref_doc.doctype == "Payment Plan Payment":
        from verenigingen.verenigingen_payments.hooks.api import _resolve_reference_amount

        row_amount = _resolve_reference_amount("Payment Plan Payment", ref_doc)
        return row_amount if row_amount > 0 else None
    if ref_doc.doctype != "Sales Invoice":
        return caller_amount
    return charge_amount.sales_invoice_charge_amount(ref_doc)


def build_default_return_url(reference_doctype: str, reference_name: str) -> str:
    """Our /payment_success URL carrying the signed return token (#2038).

    The token binds to the reference document, not the Pay.nl order id: the id does not exist
    until Pay.nl answers create_order, which is after this URL has been sent. How Pay.nl appends
    the id to a URL that already has a query string is NOT measured (no usable sandbox merchant);
    the return page tolerates `&id=`, `&orderId=` and a glued `?id=` (see `_ing_return_params`).
    """
    token = generate_guest_return_token(ING_RETURN_TOKEN_PURPOSE, f"{reference_doctype}:{reference_name}")
    return f"{get_url('/payment_success')}?token={token}"


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_payment_status(transaction_id: str) -> dict:
    """
    Get the status of a payment.

    Args:
        transaction_id: Pay.nl order ID (EX-xxxx-xxxx-xxxx)

    Returns:
        dict with:
            - success: bool
            - status_code: Pay.nl status code
            - status_action: Status action (PAID, PENDING, etc.)
            - paid: bool indicating if payment is complete
            - customer_iban: IBAN of payer (if available)
            - customer_name: Name of payer (if available)
    """
    _require_order_access(transaction_id)
    return fetch_payment_status(transaction_id)


def fetch_payment_status(transaction_id: str) -> dict:
    """Pay.nl order status, WITHOUT the whitelist/auth decorators.

    For trusted internal callers that authorised the request themselves (the guest return
    page, after verifying its signed token). `get_payment_status` is the authenticated wrapper.
    """
    try:
        if not transaction_id:
            frappe.throw(_("Transaction ID is required"))

        client = get_client()
        order = client.get_order(transaction_id)

        status = order.get("status", {})
        status_code = status.get("code", 0)
        status_action = status.get("action", "UNKNOWN")

        # Extract customer info from payments
        customer_iban = None
        customer_name = None
        payments = order.get("payments", [])
        if payments:
            customer_method = payments[0].get("customerMethod", {})
            customer_iban = customer_method.get("iban")
            customer_name = customer_method.get("name")

        return {
            "success": True,
            "transaction_id": transaction_id,
            "status_code": status_code,
            "status_action": status_action,
            "paid": status_code == 100,  # 100 = PAID
            "customer_iban": customer_iban,
            "customer_name": customer_name,
            "raw_status": status,
        }

    except PayNLError as e:
        return {
            "success": False,
            "message": str(e),
        }
    except Exception as e:
        frappe.log_error(
            title="ING Checkout Status Error",
            message=f"Error getting payment status: {str(e)}",
        )
        return {
            "success": False,
            "message": _("Failed to get payment status"),
        }
