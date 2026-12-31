# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""
Pay.nl Webhook Handlers for ING Checkout

Handles exchange notifications from Pay.nl for:
- Order status changes (iDEAL payments)
- Mandate status changes (SEPA Direct Debit)
- Direct debit status changes

Security:
- Webhook signature verification (HMAC-SHA256) when configured
- Idempotency protection via Webhook Processing Log
- Savepoints for atomic operations
- Proper user context for background jobs

API Documentation: https://developer.pay.nl/docs/exchanges
"""

import json
from decimal import Decimal
from typing import Any, Dict

import frappe
from frappe import _

from verenigingen.utils.security.api_security_framework import OperationType, public_api
from verenigingen.utils.security.client_ip import get_client_ip
from verenigingen.utils.service_user import ServiceUserUnavailable, restores_session_user
from verenigingen.utils.transaction_errors import (
    rollback_to_savepoint,
    safe_savepoint_name as _safe_savepoint_name,
)
from verenigingen.utils.webhook_error_handler import WebhookErrorHandler
from verenigingen.utils.webhook_rate_limiter import WebhookRateLimitExceeded, get_webhook_rate_limiter
from verenigingen.verenigingen_payments.ing_checkout.models import TransactionStatus
from verenigingen.verenigingen_payments.ing_checkout.utils.webhook_security import (
    INGCheckoutWebhookError,
    WebhookSecretUnreadable,
    authenticate_webhook,
    compute_webhook_hash,
    is_duplicate_webhook,
    log_webhook,
    verify_ing_checkout_webhook,
)
from verenigingen.verenigingen_payments.utils.payment_services.logging_utils import log_webhook_received
from verenigingen.verenigingen_payments.utils.webhook_ack import message_log_length, webhook_ack


def _paid_amount_from_payload(order_object: dict):
    """The amount (EUR) the Pay.nl exchange reports, or None when absent, not a number or not EUR.

    A figure in another currency, or with no currency stated, is not comparable with the EUR
    installment, so it is reported as None, which the finalizer refuses (#3607, as Mollie's #3355).
    """
    amount = order_object.get("amount") or {}
    if amount.get("currency") != "EUR":
        return None
    value = amount.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        return float(Decimal(str(value)) / Decimal(100))
    except ArithmeticError:
        return None


def _amount_problem_from_payload(order_object: dict):
    """Why the exchange's amount is unusable when it states one in another currency, else None."""
    amount = order_object.get("amount") or {}
    if amount.get("value") is None or amount.get("currency") == "EUR":
        return None
    currency = amount.get("currency")
    if not currency:
        return "an amount with currency missing"
    # The code is gateway-supplied text headed for a log row and a mail: echo only a plain code.
    if not (isinstance(currency, str) and currency.isascii() and currency.isalpha() and len(currency) <= 8):
        return "an amount with an unrecognised currency, not EUR"
    return f"an amount with currency {currency}, not EUR"


def _maybe_finalize_payment_plan(order_id: str, payload: dict) -> bool:
    """If this Pay.nl order references a Payment Plan Payment, finalize the
    installment and return True (webhook consumed). Otherwise return False.

    Runs at webhook TOP LEVEL (no enclosing savepoint) so the shared finalizer's
    commit/rollback are safe. The caller has already switched to the webhook user (after the
    signature check, ``_switch_to_webhook_user``); this does not switch again.
    """
    order_object = payload.get("object", {}) or {}
    reference = order_object.get("reference", "")
    reference_doctype, reference_name = _parse_reference(reference)
    if reference_doctype != "Payment Plan Payment" or not reference_name:
        return False

    status_code = (order_object.get("status") or {}).get("code")
    gateway_status = {100: "paid", -63: "failed", -90: "failed", -64: "expired"}.get(status_code, "pending")
    if gateway_status == "pending":
        # Not final yet; ack 200 so Pay.nl doesn't hammer, do not finalize.
        return True

    from verenigingen.verenigingen_payments.services.payment_plan_finalization import (
        finalize_payment_plan_installment,
    )

    # What Pay.nl says it collected, in EUR; None when the exchange carries no usable amount.
    # Passed on a paid webhook only, so the finalizer can refuse to book row.amount for a
    # different sum (#3076). Exchange shape: object.amount.value in cents, as read by
    # _process_payment_webhook; not measured against a live Pay.nl merchant.
    result = finalize_payment_plan_installment(
        reference_name,
        payment_reference=order_id,
        status=gateway_status,
        paid_amount=_paid_amount_from_payload(order_object),
        amount_problem=_amount_problem_from_payload(order_object),
    )

    # Keep the ING Checkout Transaction status in sync for ops clarity (no PE).
    # Only advance to "Paid" on a genuine success - a duplicate-delivery
    # "skipped" result must NOT downgrade an already-Paid transaction back to
    # "Pending", so non-success results leave the field untouched.
    if result["status"] == "success":
        txn_name = frappe.db.get_value("ING Checkout Transaction", {"transaction_id": order_id}, "name")
        if txn_name:
            frappe.db.set_value("ING Checkout Transaction", txn_name, "status", "Paid")

    if result["status"] == "error":
        # Return 500 WITHOUT writing a Webhook Processing Log entry (an error
        # dedup row would make Pay.nl's identical retry short-circuit to 200
        # duplicate and never re-run). The finalizer already wrote an Error Log.
        frappe.local.response["http_status_code"] = 500
    return True


def _log_outcome(result: dict) -> dict:
    """The log status for a processed delivery.

    A paid order whose Payment Entry failed is not a success: the row says so, and (only a
    success row counts as a duplicate) a redelivery is processed again.
    """
    if result.get("status") == TransactionStatus.PAID_PE_FAILED.value:
        return {"status": "error", "error_details": "Paid, but the Payment Entry was not created"}
    return {"status": "success"}


def _switch_to_webhook_user() -> bool:
    """Run the rest of this request as the webhook service user; False means refuse it.

    Call it only AFTER the signature check, from a handler decorated with
    ``restores_session_user`` (that puts the caller's own user back on every exit, exceptions
    included). With no enabled webhook user ``authenticate_webhook`` has already written an
    Error Log row; this answers 500 so Pay.nl redelivers, and the caller returns DIRECTLY,
    never raises: any Webhook Processing Log row, an error row included, would make the
    identical retry a 200 "duplicate" that never processes (#1876). There is no Administrator
    fallback.
    """
    try:
        authenticate_webhook()
    except ServiceUserUnavailable:
        frappe.local.response["http_status_code"] = 500
        return False
    return True


@frappe.whitelist(allow_guest=True, methods=["POST"])
@public_api(operation_type=OperationType.WEBHOOK_PROCESSING)
@restores_session_user
def handle_payment():
    """
    Handle Pay.nl exchange notifications for payment orders.

    This endpoint receives POST requests from Pay.nl when order status changes.
    The exchange contains the full order object with current status.

    Security:
    - Verifies webhook signature if configured
    - Checks for duplicate webhooks (idempotency)
    - Uses savepoints for atomic operations

    Expected payload structure:
    {
        "event": "status_changed",
        "type": "order",
        "version": "1",
        "id": "EX-1234-5678-9012",
        "object": {
            "id": "EX-1234-5678-9012",
            "reference": "INV-2025-001",
            "status": {"code": 100, "action": "PAID"},
            "amount": {"value": 2500, "currency": "EUR"},
            "payments": [{...}]
        }
    }

    Returns:
        JSON response with status
    """
    # Initialize error handler for consistent logging and correlation IDs
    error_handler = WebhookErrorHandler("ing_checkout_payment")
    messages_before = message_log_length()
    raw_payload = None
    event_id = None

    try:
        # STEP 0: Rate limiting (before any expensive operations)
        ip_address = get_client_ip()
        # Use event ID from form data if available
        webhook_id = frappe.form_dict.get("id") if frappe.form_dict else None

        rate_limiter = get_webhook_rate_limiter()
        is_allowed, reason = rate_limiter.check_rate_limit(ip_address, webhook_id)

        if not is_allowed:
            error_handler.log_warning(
                f"Rate limited: IP={ip_address}, webhook_id={webhook_id}",
                {"reason": reason},
            )
            raise WebhookRateLimitExceeded(f"Rate limit exceeded: {reason}")

        # Get raw request data
        raw_payload = frappe.request.get_data()
        if not raw_payload:
            frappe.local.response["http_status_code"] = 400
            error_handler.handle_validation_error("Empty request body")
            return webhook_ack(messages_before)

        # Verify webhook signature
        signature = frappe.request.headers.get("X-Pay-Signature") or frappe.request.headers.get("Signature")
        try:
            verify_ing_checkout_webhook(raw_payload, signature)
        except INGCheckoutWebhookError as e:
            error_handler.log_error("Signature verification failed", e, {"details": e.details})
            frappe.local.response["http_status_code"] = 401
            error_handler.handle_validation_error("Signature verification failed")
            return webhook_ack(messages_before)
        except WebhookSecretUnreadable:
            # Not the caller's fault: retryable, nothing processed (the Error Log row is written once)
            frappe.local.response["http_status_code"] = 503
            return webhook_ack(messages_before)

        # Signature verified: only now does this request earn the service user's rights
        if not _switch_to_webhook_user():
            return webhook_ack(messages_before)

        # Parse payload
        try:
            payload = json.loads(
                raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else raw_payload
            )
        except json.JSONDecodeError as e:
            frappe.local.response["http_status_code"] = 400
            error_handler.handle_validation_error("Invalid JSON payload", {"error": str(e)})
            return webhook_ack(messages_before)

        raw_payload_str = raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else str(raw_payload)

        # Extract event ID for idempotency
        event_id = payload.get("id") or payload.get("object", {}).get("id") or f"ing_{frappe.utils.now()}"

        # Check for duplicate webhook (idempotency)
        if is_duplicate_webhook(event_id, raw_payload_str):
            error_handler.log_info(f"Duplicate webhook ignored: {event_id}")
            return webhook_ack(messages_before)

        # Validate payload structure
        if not payload.get("object"):
            frappe.local.response["http_status_code"] = 400
            log_webhook(
                event_id=event_id,
                webhook_type="ing_checkout_payment",
                raw_payload=raw_payload_str,
                status="error",
                error_details="Invalid webhook payload structure - missing 'object'",
            )
            error_handler.handle_validation_error("Invalid webhook payload structure - missing 'object'")
            return webhook_ack(messages_before)

        # Extract key fields
        order_id = payload.get("id")
        order_object = payload.get("object", {})
        reference = order_object.get("reference")

        log_webhook_received(
            webhook_id=order_id or reference or "unknown",
            webhook_type="ing_checkout",
            payload_size=(
                len(frappe.request.data)
                if getattr(frappe, "request", None) and getattr(frappe.request, "data", None)
                else 0
            ),
        )

        # Payment-plan payments finalize here, at top level, before the savepoint
        # block — the shared finalizer commits/rolls back and must not run inside
        # ING's savepoint.
        if _maybe_finalize_payment_plan(order_id, payload):
            return webhook_ack(messages_before)

        # Process the payment with savepoint for atomicity
        savepoint_name = _safe_savepoint_name("ing_payment", order_id)
        try:
            frappe.db.savepoint(savepoint_name)
            result = _process_payment_webhook(order_id, payload)

            log_webhook(
                event_id=event_id,
                webhook_type="ing_checkout_payment",
                raw_payload=raw_payload_str,
                processing_result=json.dumps(result, default=str),
                **_log_outcome(result),
            )

            error_handler.log_info(f"Payment webhook processed for order {order_id}", result)
            return webhook_ack(messages_before)

        except Exception:
            rollback_to_savepoint(savepoint_name)
            raise

    except WebhookRateLimitExceeded:
        # Return 429 to signal Pay.nl to retry later
        frappe.local.response["http_status_code"] = 429
        return webhook_ack(messages_before)

    except INGCheckoutWebhookError as e:
        error_handler.log_error(f"Webhook processing error: {e.message}", e, {"details": e.details})
        if raw_payload:
            raw_str = raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else str(raw_payload)
            log_webhook(
                event_id=event_id or f"ing_error_{frappe.utils.now()}",
                webhook_type="ing_checkout_payment",
                raw_payload=raw_str,
                status="error",
                error_details=str(e),
            )
        frappe.local.response["http_status_code"] = 400
        error_handler.handle_business_logic_error(str(e), e)
        return webhook_ack(messages_before)

    except Exception as e:
        error_handler.log_error("Unexpected error processing payment webhook", e)
        if raw_payload:
            raw_str = raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else str(raw_payload)
            log_webhook(
                event_id=event_id or f"ing_error_{frappe.utils.now()}",
                webhook_type="ing_checkout_payment",
                raw_payload=raw_str,
                status="error",
                error_details=str(e),
            )
        frappe.local.response["http_status_code"] = 500
        error_handler.handle_system_error("Error processing payment webhook", e)
        return webhook_ack(messages_before)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@public_api(operation_type=OperationType.WEBHOOK_PROCESSING)
@restores_session_user
def handle_mandate():
    """
    Handle Pay.nl exchange notifications for SEPA Direct Debit mandates.

    This endpoint receives POST requests from Pay.nl when mandate status changes.

    Returns:
        JSON response with status
    """
    # Initialize error handler for consistent logging and correlation IDs
    error_handler = WebhookErrorHandler("ing_checkout_mandate")
    messages_before = message_log_length()
    raw_payload = None
    mandate_id = None

    try:
        # STEP 0: Rate limiting (before any expensive operations)
        ip_address = get_client_ip()
        webhook_id = frappe.form_dict.get("id") if frappe.form_dict else None

        rate_limiter = get_webhook_rate_limiter()
        is_allowed, reason = rate_limiter.check_rate_limit(ip_address, webhook_id)

        if not is_allowed:
            error_handler.log_warning(
                f"Rate limited: IP={ip_address}, webhook_id={webhook_id}",
                {"reason": reason},
            )
            raise WebhookRateLimitExceeded(f"Rate limit exceeded: {reason}")

        raw_payload = frappe.request.get_data()
        if not raw_payload:
            frappe.local.response["http_status_code"] = 400
            error_handler.handle_validation_error("Empty request body")
            return webhook_ack(messages_before)

        # Verify webhook signature
        signature = frappe.request.headers.get("X-Pay-Signature") or frappe.request.headers.get("Signature")
        try:
            verify_ing_checkout_webhook(raw_payload, signature)
        except INGCheckoutWebhookError as e:
            error_handler.log_error("Signature verification failed", e, {"details": e.details})
            frappe.local.response["http_status_code"] = 401
            error_handler.handle_validation_error("Signature verification failed")
            return webhook_ack(messages_before)
        except WebhookSecretUnreadable:
            # Not the caller's fault: retryable, nothing processed (the Error Log row is written once)
            frappe.local.response["http_status_code"] = 503
            return webhook_ack(messages_before)

        # Signature verified: only now does this request earn the service user's rights
        if not _switch_to_webhook_user():
            return webhook_ack(messages_before)

        # Parse payload
        try:
            payload = json.loads(
                raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else raw_payload
            )
        except json.JSONDecodeError as e:
            frappe.local.response["http_status_code"] = 400
            error_handler.handle_validation_error("Invalid JSON payload", {"error": str(e)})
            return webhook_ack(messages_before)

        raw_payload_str = raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else str(raw_payload)

        # Extract event ID
        mandate_id = (
            payload.get("id") or payload.get("object", {}).get("id") or f"mandate_{frappe.utils.now()}"
        )

        # Check for duplicate webhook
        if is_duplicate_webhook(mandate_id, raw_payload_str):
            error_handler.log_info(f"Duplicate webhook ignored: {mandate_id}")
            return webhook_ack(messages_before)

        mandate_object = payload.get("object", {})
        status = mandate_object.get("status")

        error_handler.log_info(f"Processing mandate webhook: mandate={mandate_id}", {"status": status})

        # Process mandate status update with savepoint
        savepoint_name = _safe_savepoint_name("ing_mandate", mandate_id)
        try:
            frappe.db.savepoint(savepoint_name)
            result = _process_mandate_webhook(mandate_id, payload)

            log_webhook(
                event_id=mandate_id,
                webhook_type="ing_checkout_mandate",
                raw_payload=raw_payload_str,
                status="success",
                processing_result=json.dumps(result, default=str),
            )

            error_handler.log_info(f"Mandate webhook processed for {mandate_id}", result)
            return webhook_ack(messages_before)

        except Exception:
            rollback_to_savepoint(savepoint_name)
            raise

    except WebhookRateLimitExceeded:
        # Return 429 to signal Pay.nl to retry later
        frappe.local.response["http_status_code"] = 429
        return webhook_ack(messages_before)

    except Exception as e:
        error_handler.log_error("Unexpected error processing mandate webhook", e)
        if raw_payload:
            raw_str = raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else str(raw_payload)
            log_webhook(
                event_id=mandate_id or f"mandate_error_{frappe.utils.now()}",
                webhook_type="ing_checkout_mandate",
                raw_payload=raw_str,
                status="error",
                error_details=str(e),
            )
        frappe.local.response["http_status_code"] = 500
        error_handler.handle_system_error("Error processing mandate webhook", e)
        return webhook_ack(messages_before)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@public_api(operation_type=OperationType.WEBHOOK_PROCESSING)
@restores_session_user
def handle_direct_debit():
    """
    Handle Pay.nl exchange notifications for direct debit transactions.

    Returns:
        JSON response with status
    """
    # Initialize error handler for consistent logging and correlation IDs
    error_handler = WebhookErrorHandler("ing_checkout_direct_debit")
    messages_before = message_log_length()
    raw_payload = None
    reference_id = None

    try:
        # STEP 0: Rate limiting (before any expensive operations)
        ip_address = get_client_ip()
        webhook_id = frappe.form_dict.get("id") if frappe.form_dict else None

        rate_limiter = get_webhook_rate_limiter()
        is_allowed, reason = rate_limiter.check_rate_limit(ip_address, webhook_id)

        if not is_allowed:
            error_handler.log_warning(
                f"Rate limited: IP={ip_address}, webhook_id={webhook_id}",
                {"reason": reason},
            )
            raise WebhookRateLimitExceeded(f"Rate limit exceeded: {reason}")

        raw_payload = frappe.request.get_data()
        if not raw_payload:
            frappe.local.response["http_status_code"] = 400
            error_handler.handle_validation_error("Empty request body")
            return webhook_ack(messages_before)

        # Verify webhook signature
        signature = frappe.request.headers.get("X-Pay-Signature") or frappe.request.headers.get("Signature")
        try:
            verify_ing_checkout_webhook(raw_payload, signature)
        except INGCheckoutWebhookError as e:
            error_handler.log_error("Signature verification failed", e, {"details": e.details})
            frappe.local.response["http_status_code"] = 401
            error_handler.handle_validation_error("Signature verification failed")
            return webhook_ack(messages_before)
        except WebhookSecretUnreadable:
            # Not the caller's fault: retryable, nothing processed (the Error Log row is written once)
            frappe.local.response["http_status_code"] = 503
            return webhook_ack(messages_before)

        # Signature verified: only now does this request earn the service user's rights
        if not _switch_to_webhook_user():
            return webhook_ack(messages_before)

        # Parse payload
        try:
            payload = json.loads(
                raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else raw_payload
            )
        except json.JSONDecodeError as e:
            frappe.local.response["http_status_code"] = 400
            error_handler.handle_validation_error("Invalid JSON payload", {"error": str(e)})
            return webhook_ack(messages_before)

        raw_payload_str = raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else str(raw_payload)

        # Extract event ID
        reference_id = (
            payload.get("id") or payload.get("object", {}).get("id") or f"debit_{frappe.utils.now()}"
        )

        # Check for duplicate webhook
        if is_duplicate_webhook(reference_id, raw_payload_str):
            error_handler.log_info(f"Duplicate webhook ignored: {reference_id}")
            return webhook_ack(messages_before)

        debit_object = payload.get("object", {})
        status = debit_object.get("status")

        error_handler.log_info(
            f"Processing direct debit webhook: reference={reference_id}", {"status": status}
        )

        # Process with savepoint
        savepoint_name = _safe_savepoint_name("ing_debit", reference_id)
        try:
            frappe.db.savepoint(savepoint_name)
            result = _process_direct_debit_webhook(reference_id, payload)

            log_webhook(
                event_id=reference_id,
                webhook_type="ing_checkout_direct_debit",
                raw_payload=raw_payload_str,
                processing_result=json.dumps(result, default=str),
                **_log_outcome(result),
            )

            error_handler.log_info(f"Direct debit webhook processed for {reference_id}", result)
            return webhook_ack(messages_before)

        except Exception:
            rollback_to_savepoint(savepoint_name)
            raise

    except WebhookRateLimitExceeded:
        # Return 429 to signal Pay.nl to retry later
        frappe.local.response["http_status_code"] = 429
        return webhook_ack(messages_before)

    except Exception as e:
        error_handler.log_error("Unexpected error processing direct debit webhook", e)
        if raw_payload:
            raw_str = raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else str(raw_payload)
            log_webhook(
                event_id=reference_id or f"debit_error_{frappe.utils.now()}",
                webhook_type="ing_checkout_direct_debit",
                raw_payload=raw_str,
                status="error",
                error_details=str(e),
            )
        frappe.local.response["http_status_code"] = 500
        error_handler.handle_system_error("Error processing direct debit webhook", e)
        return webhook_ack(messages_before)


def _process_payment_webhook(order_id: str, payload: dict) -> Dict[str, Any]:
    """
    Process payment webhook and update/create transaction.

    Uses proper reference parsing and validates documents exist.

    Args:
        order_id: Pay.nl order ID
        payload: Full webhook payload

    Returns:
        Dict with processing result
    """
    from verenigingen.verenigingen_payments.doctype.ing_checkout_transaction.ing_checkout_transaction import (
        get_or_create_transaction,
    )

    order_object = payload.get("object", {})
    reference = order_object.get("reference", "")
    amount_data = order_object.get("amount", {})
    _refuse_unusable_amount_for_new_order(order_id, order_object)
    # Convert cents to EUR using Decimal for precision
    amount = float(Decimal(amount_data.get("value", 0)) / Decimal(100))

    # Parse reference to get doctype and name
    reference_doctype, reference_name = _parse_reference(reference)

    # Get or create transaction
    transaction = get_or_create_transaction(
        transaction_id=order_id,
        reference_doctype=reference_doctype,
        reference_name=reference_name,
        amount=amount,
        payment_method="iDEAL",
    )

    # Update from webhook (uses savepoint internally for Payment Entry creation)
    transaction.update_from_webhook(payload)

    return {
        "transaction_name": transaction.name,
        "status": transaction.status,
        "reference_doctype": reference_doctype,
        "reference_name": reference_name,
        "payment_entry": transaction.payment_entry,
    }


def _refuse_unusable_amount_for_new_order(order_id: str, order_object: dict) -> None:
    """Refuse, before a row is stored, a figure in another currency (or none stated) as EUR (#3619).

    get_or_create_transaction uses the payload amount only when no row exists for the order; an
    existing row (made by create_ideal_payment, amount reference-checked, #3023) is authoritative.
    """
    problem = _amount_problem_from_payload(order_object)
    if problem and not frappe.db.exists("ING Checkout Transaction", {"transaction_id": order_id}):
        raise INGCheckoutWebhookError(
            f"Refusing exchange {order_id}: it reports {problem}", {"order_id": order_id}
        )


def _parse_reference(reference: str) -> tuple:
    """
    Parse Pay.nl reference to extract DocType and document name.

    Supports formats:
    - Current format: "DOCTYPE_CODE-DOCUMENT_NAME" (e.g., "SINV-ACC-SINV-2025-00001"); Pay.nl
      refuses ':' in a reference (#2057)
    - Previous format: "DOCTYPE_CODE:DOCUMENT_NAME" (e.g., "SINV:ACC-SINV-2025-00001"), kept
      readable for orders created before #2057
    - Legacy format: Direct document name (e.g., "ACC-SINV-2025-00001")

    Args:
        reference: Reference string from Pay.nl

    Returns:
        Tuple of (reference_doctype, reference_name) or (None, None)
    """
    if not reference:
        return None, None

    # DocType code mapping
    DOCTYPE_MAP = {
        "SINV": "Sales Invoice",
        "MEM": "Member",
        "PINV": "Purchase Invoice",
        "PPP": "Payment Plan Payment",
    }

    # Current format: DOCTYPE_CODE-DOCUMENT_NAME. A legacy bare name that merely starts with a
    # code ("MEM-00001") reads as code MEM + "00001", so a miss falls through to legacy lookup.
    code, _sep, doc_name = reference.partition("-")
    dash_doctype = DOCTYPE_MAP.get(code.upper())
    if dash_doctype and doc_name and frappe.db.exists(dash_doctype, doc_name):
        return dash_doctype, doc_name

    # Previous format: DOCTYPE_CODE:DOCUMENT_NAME
    if ":" in reference:
        parts = reference.split(":", 1)
        if len(parts) == 2:
            doctype_code, doc_name = parts
            doctype = DOCTYPE_MAP.get(doctype_code.upper())
            if doctype:
                if frappe.db.exists(doctype, doc_name):
                    return doctype, doc_name
                else:
                    frappe.logger().warning(
                        f"Document not found: {doctype} '{doc_name}' from reference '{reference}'"
                    )
                    return None, None
            else:
                frappe.logger().warning(f"Unknown doctype code: {doctype_code}")
                # Fall through to legacy parsing

    # Legacy format: Try to find document directly
    for doctype in ["Sales Invoice", "Member"]:
        if frappe.db.exists(doctype, reference):
            return doctype, reference

    # Legacy prefix-based mapping (for backwards compatibility)
    legacy_prefix_map = {
        "SAL-INV": "Sales Invoice",
        "ACC-SINV": "Sales Invoice",
        "SINV": "Sales Invoice",
        "MEM": "Member",
    }

    for prefix, doctype in legacy_prefix_map.items():
        if reference.startswith(prefix):
            if frappe.db.exists(doctype, reference):
                return doctype, reference

    frappe.logger().debug(f"Could not match reference '{reference}' to any document")
    return None, None


def _process_mandate_webhook(mandate_id: str, payload: dict) -> Dict[str, Any]:
    """
    Process mandate webhook and update mandate status.

    Args:
        mandate_id: Pay.nl mandate ID
        payload: Full webhook payload

    Returns:
        Dict with processing result
    """
    mandate_object = payload.get("object", {})
    status = mandate_object.get("status", "")

    # Find existing mandate
    existing_mandate = frappe.db.get_value(
        "ING Checkout Mandate",
        {"mandate_id": mandate_id},
        "name",
    )

    if not existing_mandate:
        frappe.logger().warning(f"No ING Checkout Mandate found for mandate_id: {mandate_id}")
        return {"handled": True, "action": "logged", "reason": "mandate_not_found"}

    # Map Pay.nl status to our status
    from verenigingen.verenigingen_payments.doctype.ing_checkout_mandate.ing_checkout_mandate import (
        MANDATE_STATUS_MAP,
    )

    status_lower = status.lower() if status else ""
    if status_lower in MANDATE_STATUS_MAP:
        mandate_doc = frappe.get_doc("ING Checkout Mandate", existing_mandate)
        old_status = mandate_doc.status
        mandate_doc.status = MANDATE_STATUS_MAP[status_lower]
        mandate_doc.raw_response = frappe.as_json(payload)
        # Webhook user has write permission on ING Checkout Mandate (added 2026-01-10)
        mandate_doc.save()

        return {
            "handled": True,
            "action": "status_updated",
            "old_status": old_status,
            "new_status": mandate_doc.status,
        }

    return {"handled": True, "action": "logged", "reason": "unknown_status"}


def _process_direct_debit_webhook(reference_id: str, payload: dict) -> Dict[str, Any]:
    """
    Process direct debit webhook.

    Args:
        reference_id: Pay.nl debit reference ID
        payload: Full webhook payload

    Returns:
        Dict with processing result
    """
    debit_object = payload.get("object", {})
    _status = debit_object.get("status", "")  # noqa: F841 - extracted for future use

    # Find associated transaction
    existing_transaction = frappe.db.get_value(
        "ING Checkout Transaction",
        {"transaction_id": reference_id},
        "name",
    )

    if existing_transaction:
        # Update existing transaction
        transaction = frappe.get_doc("ING Checkout Transaction", existing_transaction)
        transaction.update_from_webhook(payload)
        return {
            "handled": True,
            "action": "transaction_updated",
            "transaction_name": transaction.name,
            "status": transaction.status,
        }

    # No existing transaction - log for review
    frappe.logger().info(f"Direct debit webhook for unknown transaction: {reference_id}")
    return {"handled": True, "action": "logged", "reason": "transaction_not_found"}
