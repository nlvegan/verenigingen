# Copyright (c) 2025, Vegan Netwerk Nederland and contributors
# For license information, please see license.txt

"""
Ponto Webhook Handler

Receives and processes webhook events from Ponto/Ibanity.

Supported event types:
- pontoConnect.synchronization.succeeded - New transactions available
- pontoConnect.synchronization.failed - Sync failed
- pontoConnect.synchronization.succeededWithoutChange - No new transactions
- pontoConnect.account.detailsUpdated - Account details changed
- pontoConnect.account.transactionsCreated - New transactions created
- pontoConnect.account.transactionsUpdated - Transactions updated
- pontoConnect.integration.accountAdded - New account linked
- pontoConnect.integration.accountRevoked - Account unlinked
- pontoConnect.paymentRequest.closed - Payment request reached final status

Usage:
    Configure webhook URL in Ponto dashboard:
    https://your-site.com/api/method/verenigingen.verenigingen_payments.ponto.api.webhook.handle_ponto_webhook

Note:
    Webhooks in Ponto may not require manual secret configuration.
    Signature verification uses JWT with JWKS public keys from Ibanity.

Architecture:
    This module was split into three files (HIGH-4 PSP Integration Consolidation):
    - webhook.py: Entry point, routing, and configuration (this file)
    - webhook_handlers.py: Event-specific handlers
    - webhook_utils.py: Extraction/parsing utilities
"""

import json
from typing import Any, Dict, Optional

import frappe
from frappe import _
from frappe.utils import now_datetime

from verenigingen.utils.db_advisory_lock import advisory_lock
from verenigingen.utils.security.api_security_framework import OperationType, public_api
from verenigingen.utils.security.client_ip import get_client_ip
from verenigingen.utils.single_check_defaults import is_check_unset
from verenigingen.utils.webhook.logging import compute_webhook_hash, create_webhook_log, is_duplicate_webhook
from verenigingen.utils.webhook_error_handler import WebhookErrorHandler
from verenigingen.utils.webhook_rate_limiter import WebhookRateLimitExceeded, get_webhook_rate_limiter
from verenigingen.verenigingen_payments.ponto.exceptions import PontoWebhookError
from verenigingen.verenigingen_payments.ponto.utils.webhook_security import verify_ponto_webhook
from verenigingen.verenigingen_payments.utils.webhook_ack import message_log_length, webhook_ack

# Import handlers from split module
from .webhook_handlers import (
    handle_account_added,
    handle_account_revoked,
    handle_account_updated,
    handle_payment_initiation_closed,
    handle_payment_initiation_updated,
    handle_payment_request_closed,
    handle_periodic_payment_closed,
    handle_periodic_payment_execution,
    handle_periodic_payment_updated,
    handle_sync_failed,
    handle_sync_no_change,
    handle_sync_succeeded,
    handle_transactions_created,
    handle_transactions_updated,
)

# Import utilities from split module
from .webhook_utils import extract_event_type

# How long a delivery waits for another delivery of the same event to finish.
DELIVERY_LOCK_WAIT_SECONDS = 5


def _delivery_lock_name(webhook_id: str, raw_payload: str) -> str:
    """One lock per recorded delivery: the same key the Webhook Processing Log row is unique on."""
    return f"ponto_webhook_delivery:{compute_webhook_hash(webhook_id, raw_payload)}"


def _already_processed(webhook_id: str, raw_payload: str) -> bool:
    """Whether this delivery (event id and body) has a success row, read as of NOW.

    The commit ends this request's read view, which began before it waited for the delivery
    lock: without it a success row committed by the delivery it waited for stays invisible.
    Nothing of this delivery has been written yet, so the commit persists none of its work.
    Not a locking read: on a missing row that takes a gap lock, and two different events
    arriving together would then deadlock on their log inserts.
    """
    frappe.db.commit()
    return is_duplicate_webhook(webhook_id, raw_payload)


def _rows_not_updated(result: Dict[str, Any]) -> list:
    """The rows a handler rolled back and listed, so that the delivery can come again for them."""
    return list(result.get("failed_requests") or []) + list(result.get("failed_links") or [])


def _create_webhook_log(
    webhook_id: str,
    webhook_type: str,
    raw_payload: str,
    status: str = "success",
    processing_result: str = None,
    error_details: str = None,
) -> Optional[str]:
    """
    Create a Webhook Processing Log entry.

    This is a thin wrapper around the unified create_webhook_log function
    from verenigingen.utils.webhook.logging for backwards compatibility.

    Args:
        webhook_id: Unique identifier for the webhook (e.g., event ID from Ponto)
        webhook_type: Type of webhook (ponto_sync, ponto_payment, ponto_account)
        raw_payload: Original webhook payload as string
        status: Processing status (success, error, ignored)
        processing_result: JSON string with processing result details
        error_details: Error message if status is error

    Returns:
        Name of created log document or None if logging failed
    """
    return create_webhook_log(
        webhook_id=webhook_id,
        webhook_type=webhook_type,
        raw_payload=raw_payload,
        status=status,
        processing_result=processing_result,
        error_details=error_details,
        auto_commit=True,
    )


def _get_webhook_type_from_event(event_type: str) -> str:
    """Map Ponto event type to webhook log type."""
    if not event_type:
        return "ponto_sync"

    if "payment" in event_type.lower():
        return "ponto_payment"
    elif "account" in event_type.lower() or "integration" in event_type.lower():
        return "ponto_account"
    else:
        return "ponto_sync"


def _update_account_sync_status(
    account_id: str,
    status: str = "OK",
    error: str = None,
) -> bool:
    """
    Update the sync status on the Ponto Bank Account Mapping atomically.

    Uses direct database updates to avoid read-modify-write race conditions
    when multiple webhooks arrive concurrently.

    Args:
        account_id: Ponto account UUID
        status: Sync status - "OK", "Failed", or "Needs Re-authorization"
        error: Error message if status is Failed

    Returns:
        True if updated, False if account mapping not found
    """
    try:
        # Check if mapping exists first
        mapping = frappe.db.get_value(
            "Ponto Bank Account Mapping",
            {"parent": "Ponto Settings", "ponto_account_id": account_id},
            ["name", "sync_status"],
            as_dict=True,
        )

        if not mapping:
            frappe.logger().warning(f"No bank account mapping found for Ponto account {account_id}")
            return False
        mapping_name = mapping.name

        # Build atomic update based on status
        update_fields = {"sync_status": status}

        if status == "OK":
            update_fields["last_sync_time"] = now_datetime()
            # Clear error on successful sync
            update_fields["last_sync_error"] = None
        elif status in ("Failed", "Needs Re-authorization"):
            update_fields["last_sync_failure_time"] = now_datetime()
            update_fields["last_sync_error"] = error

        if mapping.sync_status == "Paused":
            # A pause carries the reason staff must see (#2125); a webhook must not erase it,
            # so status and error stay. A real failure is still timestamped.
            update_fields = {k: v for k, v in update_fields.items() if k == "last_sync_failure_time"}

        # Atomic update - no read-modify-write race condition
        if update_fields:
            frappe.db.set_value(
                "Ponto Bank Account Mapping", mapping_name, update_fields, update_modified=False
            )
        frappe.db.commit()

        frappe.logger().debug(f"Updated sync status for account {account_id}: {status}")
        return True

    except Exception as e:
        frappe.logger().error(f"Failed to update account sync status: {e}")
        return False


# Ponto Connect webhook event types
class PontoEventTypes:
    """Constants for Ponto webhook event types."""

    # Synchronization events
    SYNC_SUCCEEDED = "pontoConnect.synchronization.succeeded"
    SYNC_FAILED = "pontoConnect.synchronization.failed"
    SYNC_NO_CHANGE = "pontoConnect.synchronization.succeededWithoutChange"

    # Account events
    ACCOUNT_DETAILS_UPDATED = "pontoConnect.account.detailsUpdated"
    ACCOUNT_TRANSACTIONS_CREATED = "pontoConnect.account.transactionsCreated"
    ACCOUNT_TRANSACTIONS_UPDATED = "pontoConnect.account.transactionsUpdated"

    # Integration events
    INTEGRATION_ACCOUNT_ADDED = "pontoConnect.integration.accountAdded"
    INTEGRATION_ACCOUNT_REVOKED = "pontoConnect.integration.accountRevoked"
    INTEGRATION_CREATED = "pontoConnect.integration.created"
    INTEGRATION_REVOKED = "pontoConnect.integration.revoked"

    # Organization events
    ORGANIZATION_BLOCKED = "pontoConnect.organization.blocked"
    ORGANIZATION_UNBLOCKED = "pontoConnect.organization.unblocked"

    # Payment events (outgoing payments)
    PAYMENT_REQUEST_CLOSED = "pontoConnect.paymentRequest.closed"

    # Payment Initiation Request events (incoming payments / betaalverzoek)
    PAYMENT_INITIATION_STATUS_UPDATED = "pontoConnect.paymentInitiationRequest.statusUpdated"
    PAYMENT_INITIATION_CLOSED = "pontoConnect.paymentInitiationRequest.closed"

    # Periodic Payment Initiation Request events (recurring betaalverzoek)
    PERIODIC_PAYMENT_STATUS_UPDATED = "pontoConnect.periodicPaymentInitiationRequest.statusUpdated"
    PERIODIC_PAYMENT_CLOSED = "pontoConnect.periodicPaymentInitiationRequest.closed"
    PERIODIC_PAYMENT_EXECUTION = "pontoConnect.periodicPaymentInitiationRequest.executed"


def is_signature_required(settings) -> bool:
    """Whether an unsigned webhook must be refused. Fails CLOSED (#2478).

    A Single's JSON default is applied only when the doctype has no ``tabSingles`` rows at all. A
    site that saved Ponto Settings before ``require_webhook_signature`` existed has rows for the
    other fields and none for this one, so the Document reads it as 0 ("not required"), which is
    the insecure mode. The Document also reads a blank or NULL value as 0. Only an explicit "0" row
    is the operator's opt-out; a missing, blank or NULL row means required.

    With no rows at all the Document applies the JSON default 1, so its value is trusted: only a
    Property Setter could make it 0 there, and that is an explicit operator choice.
    """
    try:
        # Belt and braces: Ponto Settings.load_from_db already reads an unset row as 1, but a
        # Document that bypassed it (or a stand-in) would still carry the raw 0.
        if is_check_unset("Ponto Settings", "require_webhook_signature"):
            return True
    except Exception:
        frappe.log_error(
            title="Ponto webhook: signature setting unreadable, requiring the signature",
            message=frappe.get_traceback(),
        )
        return True
    return bool(getattr(settings, "require_webhook_signature", True))


@frappe.whitelist(allow_guest=True, methods=["POST"])
@public_api(operation_type=OperationType.WEBHOOK_PROCESSING)
def handle_ponto_webhook():
    """
    Handle incoming Ponto webhook events.

    This endpoint receives webhook notifications from Ponto/Ibanity
    about synchronization events, account changes, and payment updates.

    The webhook signature is verified using JWT/JWKS before processing.

    Returns:
        dict: Processing result with status
    """
    # Initialize error handler for consistent logging and correlation IDs
    error_handler = WebhookErrorHandler("ponto")
    messages_before = message_log_length()
    payload = None
    webhook_id = None

    try:
        # STEP 0: Rate limiting (before any expensive operations)
        ip_address = get_client_ip()
        # Use event ID from headers if available for rate limit tracking
        header_webhook_id = frappe.request.headers.get("X-Event-ID") if frappe.request else None

        rate_limiter = get_webhook_rate_limiter()
        is_allowed, reason = rate_limiter.check_rate_limit(ip_address, header_webhook_id)

        if not is_allowed:
            error_handler.log_warning(
                f"Rate limited: IP={ip_address}, webhook_id={header_webhook_id}",
                {"reason": reason},
            )
            raise WebhookRateLimitExceeded(f"Rate limit exceeded: {reason}")

        # Get raw request data
        payload = frappe.request.get_data()
        signature = frappe.request.headers.get("Signature")

        settings = frappe.get_single("Ponto Settings")

        # Verify webhook signature (JWT/JWKS)
        # SECURITY: When require_webhook_signature is enabled, reject unsigned requests
        require_signature = is_signature_required(settings)
        claims = None

        if signature:
            try:
                claims = verify_ponto_webhook(payload, signature)
                error_handler.log_info(
                    "Webhook signature verified", {"claims_subject": claims.get("sub") if claims else None}
                )
            except PontoWebhookError as e:
                error_handler.log_error("Signature verification failed", e)
                frappe.local.response["http_status_code"] = 401
                error_handler.handle_validation_error("Signature verification failed")
                return webhook_ack(messages_before)
        elif require_signature:
            # No signature provided but signature is required - reject the request
            error_handler.log_warning(
                "Webhook rejected: no signature provided but require_webhook_signature is enabled"
            )
            frappe.local.response["http_status_code"] = 401
            error_handler.handle_validation_error(
                "Webhook signature required",
                {"reason": "missing_signature", "require_signature_enabled": True},
            )
            return webhook_ack(messages_before)
        else:
            # No signature provided but signatures not required (development mode)
            error_handler.log_warning(
                "Webhook received without signature - INSECURE MODE. "
                "Enable require_webhook_signature in Ponto Settings for production."
            )

        # Honour enable_webhooks only AFTER the request is authenticated (#1813): checked
        # first, an anonymous caller could read from the status code (200 off, 401 on)
        # whether the integration is enabled. A genuine, signed delivery to a disabled
        # integration is still acked so Ponto does not keep retrying it.
        if not settings.enable_webhooks:
            error_handler.log_info("Webhook received but webhooks are disabled")
            return webhook_ack(messages_before)

        # Parse the webhook payload
        try:
            event_data = json.loads(payload.decode("utf-8"))
        except json.JSONDecodeError as e:
            frappe.local.response["http_status_code"] = 400
            error_handler.handle_validation_error("Invalid JSON payload", {"error": str(e)})
            return webhook_ack(messages_before)

        # Extract event type
        # Ponto uses JSON:API format, so event type may be in different locations
        event_type = extract_event_type(event_data)

        # Extract webhook ID for logging (use data.id or generate one)
        webhook_id = event_data.get("data", {}).get("id", "") or f"ponto_{frappe.utils.now()}"
        raw_payload_str = payload.decode("utf-8") if isinstance(payload, bytes) else str(payload)

        if not event_type:
            error_handler.log_warning(
                "Unknown webhook event format", {"event_data_keys": list(event_data.keys())}
            )
            _create_webhook_log(
                webhook_id=webhook_id,
                webhook_type="ponto_sync",
                raw_payload=raw_payload_str,
                status="error",
                error_details="Unknown event format",
            )
            frappe.local.response["http_status_code"] = 400
            error_handler.handle_validation_error("Unknown event format")
            return webhook_ack(messages_before)

        # Log the webhook receipt
        error_handler.log_info(f"Processing webhook: {event_type}", {"webhook_id": webhook_id})

        # One delivery of an event at a time, and a processed one only once. An advisory lock,
        # not a row lock: the handlers and the log commit, which would release a row lock early.
        with advisory_lock(
            _delivery_lock_name(webhook_id, raw_payload_str),
            timeout=DELIVERY_LOCK_WAIT_SECONDS,
            raise_on_timeout=False,
        ) as acquired:
            if not acquired:
                # Still being handled elsewhere: do nothing, and ask for it again later.
                frappe.local.response["http_status_code"] = 503
                return webhook_ack(messages_before)
            if _already_processed(webhook_id, raw_payload_str):
                error_handler.log_info(f"Webhook already processed: {event_type}", {"webhook_id": webhook_id})
                return webhook_ack(messages_before)

            # Process the event
            result = process_webhook_event(event_type, event_data)

            # Only a success row makes the next delivery a repeat, so a delivery whose handler
            # rolled some rows back is recorded as an error and stays open for redelivery.
            not_updated = _rows_not_updated(result)
            _create_webhook_log(
                webhook_id=webhook_id,
                webhook_type=_get_webhook_type_from_event(event_type),
                raw_payload=raw_payload_str,
                status="error" if not_updated else "success",
                processing_result=json.dumps(result, default=str),
                error_details=f"Not updated: {not_updated}" if not_updated else None,
            )

        error_handler.log_info(f"Webhook processed: {event_type}", result)
        return webhook_ack(messages_before)

    except WebhookRateLimitExceeded:
        # Return 429 to signal Ponto/Ibanity to retry later
        frappe.local.response["http_status_code"] = 429
        return webhook_ack(messages_before)

    except PontoWebhookError as e:
        error_handler.log_error(f"Webhook processing error: {e}", e)
        # Log the error
        try:
            if payload:
                raw_payload_str = payload.decode("utf-8") if isinstance(payload, bytes) else str(payload)
                _create_webhook_log(
                    webhook_id=webhook_id or f"ponto_error_{frappe.utils.now()}",
                    webhook_type="ponto_sync",
                    raw_payload=raw_payload_str,
                    status="error",
                    error_details=str(e),
                )
        except Exception:
            pass  # Don't fail on logging errors
        frappe.local.response["http_status_code"] = 400
        error_handler.handle_business_logic_error(str(e), e)
        return webhook_ack(messages_before)

    except Exception as e:
        error_handler.log_error("Unexpected error processing webhook", e)
        # Log the error
        try:
            if payload:
                raw_payload_str = payload.decode("utf-8") if isinstance(payload, bytes) else str(payload)
                _create_webhook_log(
                    webhook_id=webhook_id or f"ponto_error_{frappe.utils.now()}",
                    webhook_type="ponto_sync",
                    raw_payload=raw_payload_str,
                    status="error",
                    error_details=str(e),
                )
        except Exception:
            pass  # Don't fail on logging errors
        frappe.local.response["http_status_code"] = 500
        error_handler.handle_system_error("Error processing webhook", e)
        return webhook_ack(messages_before)


def process_webhook_event(event_type: str, event_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Process a webhook event based on its type.

    Args:
        event_type: The type of webhook event
        event_data: The full event payload

    Returns:
        Dict with processing result
    """
    # Route to appropriate handler
    # Note: Sync handlers need the update_account_sync_status_fn callback
    handlers = {
        PontoEventTypes.SYNC_SUCCEEDED: lambda data: handle_sync_succeeded(
            data, update_account_sync_status_fn=_update_account_sync_status
        ),
        PontoEventTypes.SYNC_FAILED: lambda data: handle_sync_failed(
            data, update_account_sync_status_fn=_update_account_sync_status
        ),
        PontoEventTypes.SYNC_NO_CHANGE: handle_sync_no_change,
        PontoEventTypes.ACCOUNT_TRANSACTIONS_CREATED: handle_transactions_created,
        PontoEventTypes.ACCOUNT_TRANSACTIONS_UPDATED: handle_transactions_updated,
        PontoEventTypes.ACCOUNT_DETAILS_UPDATED: handle_account_updated,
        PontoEventTypes.INTEGRATION_ACCOUNT_ADDED: handle_account_added,
        PontoEventTypes.INTEGRATION_ACCOUNT_REVOKED: handle_account_revoked,
        # Outgoing payment events
        PontoEventTypes.PAYMENT_REQUEST_CLOSED: handle_payment_request_closed,
        # Incoming payment / betaalverzoek events
        PontoEventTypes.PAYMENT_INITIATION_STATUS_UPDATED: handle_payment_initiation_updated,
        PontoEventTypes.PAYMENT_INITIATION_CLOSED: handle_payment_initiation_closed,
        # Periodic payment / recurring betaalverzoek events
        PontoEventTypes.PERIODIC_PAYMENT_STATUS_UPDATED: handle_periodic_payment_updated,
        PontoEventTypes.PERIODIC_PAYMENT_CLOSED: handle_periodic_payment_closed,
        PontoEventTypes.PERIODIC_PAYMENT_EXECUTION: handle_periodic_payment_execution,
    }

    handler = handlers.get(event_type)

    if handler:
        # Every handler may write as Guest and queue a job that runs as the webhook user.
        # With no usable user (#1876) refuse BEFORE any of that, so the 500 asks Ponto to
        # redeliver (whether Ponto retries a 5xx is unverified) and nothing changes
        # meanwhile. Only for an event that HAS a handler: an unknown event is a no-op and
        # keeps its 200 ack, instead of becoming a retry loop. Raises ServiceUserUnavailable
        # after writing an Error Log row.
        from .webhook_handlers import _get_webhook_user

        _get_webhook_user()
        return handler(event_data)
    else:
        # Unknown event type - log and acknowledge
        frappe.logger().info(f"Unhandled Ponto webhook event type: {event_type}")
        return {"handled": False, "reason": "unknown_event_type"}


# Re-export utilities for backwards compatibility
# (Any code importing directly from webhook.py will still work)
from .webhook_utils import (  # noqa: E402, F401, F811
    extract_account_id,
    extract_debtor_info,
    extract_event_type,
    extract_payment_link_id,
    extract_payment_request_id,
    extract_payment_status,
)
