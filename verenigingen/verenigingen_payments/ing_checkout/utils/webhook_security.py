# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""
ING Checkout (Pay.nl) Webhook Security

Handles webhook authentication and validation for Pay.nl webhooks.

Pay.nl uses exchange URLs (webhooks) to notify about order status changes.
This module provides:
1. IP validation (recommended - Pay.nl provides IP list via API)
2. Webhook secret verification (HMAC-SHA256) as fallback
3. User context authentication
4. Idempotency protection via webhook logging

Pay.nl IP Validation:
    Pay.nl provides an API endpoint to retrieve valid IP addresses:
    GET https://rest.pay.nl/v2/ipaddresses
    This is the recommended method per their SDKs.

Usage:
    from verenigingen.verenigingen_payments.ing_checkout.utils.webhook_security import (
        verify_ing_checkout_webhook,
        get_webhook_user,
        is_duplicate_webhook,
    )

    # In webhook handler:
    if not verify_ing_checkout_webhook(payload, signature):
        frappe.throw("Invalid webhook signature", frappe.AuthenticationError)

    if is_duplicate_webhook(event_id, payload):
        return {"status": "duplicate"}
"""

import hashlib
import hmac
from typing import List, Optional

import frappe
from frappe.utils import cint, now_datetime

from verenigingen.utils.security.client_ip import get_client_ip
from verenigingen.utils.security.constant_time import safe_compare_digest
from verenigingen.utils.service_user import get_service_user, require_service_user
from verenigingen.utils.settings_utils import get_payments_settings
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.utils.webhook.logging import (
    compute_webhook_hash as _unified_compute_hash,
    create_webhook_log as _unified_create_log,
    is_duplicate_webhook as _unified_is_duplicate,
)
from verenigingen.verenigingen_payments.utils.payment_services.logging_utils import (
    log_signature_validation_failed,
)
from verenigingen.verenigingen_payments.utils.webhook_ack import first_in_window, log_error_once

# Cache for Pay.nl IP addresses (refreshed every hour)
_paynl_ip_cache = {"ips": [], "last_updated": None}


class INGCheckoutWebhookError(Exception):
    """Exception for ING Checkout webhook errors."""

    def __init__(self, message: str, details: dict = None):
        self.message = message
        self.details = details or {}
        super().__init__(self.message)


class WebhookSecretUnreadable(Exception):
    """A secret key is stored (or its settings cannot be read) but its value cannot be read.

    Not an INGCheckoutWebhookError: the caller did nothing wrong, so the handlers answer with a
    retryable 5xx instead of 401. It is never the same as "no secret configured".
    """


def _secret_is_stored() -> bool:
    """Whether a non-empty value is stored for the secret key (``__Auth``), readable or not."""
    row = frappe.db.sql(
        "select 1 from `__Auth` where doctype=%s and name=%s and fieldname=%s and encrypted=1 "
        "and password is not null and password != '' limit 1",
        ("Verenigingen Payments Settings", "Verenigingen Payments Settings", "ing_checkout_webhook_secret"),
    )
    return bool(row)


def get_webhook_secret() -> Optional[str]:
    """
    Get the ING Checkout webhook secret from settings.

    Returns:
        Webhook secret string, or None when no secret is stored

    Raises:
        WebhookSecretUnreadable: a secret is stored but cannot be decrypted, or the settings
            cannot be read. That must never read as "no secret configured".
    """
    try:
        settings = get_payments_settings()
        # raise_exception=False: the default frappe.throws "Password not found ...
        # ing_checkout_webhook_secret", which lands in message_log and so in the
        # anonymous caller's _server_messages, telling them whether a secret is set
        # (#1772). Returns None when unset, and also when the stored value cannot be decrypted.
        secret = settings.get_password("ing_checkout_webhook_secret", raise_exception=False)
        if not secret and _secret_is_stored():
            raise WebhookSecretUnreadable("the stored secret key cannot be decrypted")
        return secret or None
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except WebhookSecretUnreadable:
        raise
    except Exception as e:
        raise WebhookSecretUnreadable(type(e).__name__) from e


def fetch_paynl_ip_addresses() -> List[str]:
    """
    Fetch current Pay.nl IP addresses from their API.

    Pay.nl provides an endpoint to retrieve all IP addresses they use
    for webhook callbacks. This is the recommended validation method.

    Returns:
        List of IP address strings
    """
    import requests

    # Check cache (refresh every hour)
    if _paynl_ip_cache["last_updated"]:
        age = (now_datetime() - _paynl_ip_cache["last_updated"]).total_seconds()
        if age < 3600 and _paynl_ip_cache["ips"]:
            return _paynl_ip_cache["ips"]

    try:
        response = requests.get(
            "https://rest.pay.nl/v2/ipaddresses",
            timeout=10,
        )
        response.raise_for_status()
        data = response.json()

        # Extract IP addresses from response
        # Response format may vary - handle common patterns
        ip_list = []
        if isinstance(data, list):
            ip_list = [item.get("ipAddress") or item for item in data if item]
        elif isinstance(data, dict) and "ipAddresses" in data:
            ip_list = data["ipAddresses"]
        elif isinstance(data, dict) and "data" in data:
            ip_list = [item.get("ipAddress") or item for item in data["data"] if item]

        # Update cache
        _paynl_ip_cache["ips"] = ip_list
        _paynl_ip_cache["last_updated"] = now_datetime()

        frappe.logger().debug(f"Fetched {len(ip_list)} Pay.nl IP addresses")
        return ip_list

    except Exception as e:
        frappe.logger().warning(f"Failed to fetch Pay.nl IP addresses: {e}")
        # Return cached IPs if available, empty list otherwise
        return _paynl_ip_cache.get("ips", [])


def verify_webhook_ip(remote_ip: str) -> bool:
    """
    Verify that the webhook request comes from a Pay.nl IP address.

    Args:
        remote_ip: IP address of the incoming request

    Returns:
        True if IP is valid Pay.nl IP, False otherwise
    """
    if not remote_ip:
        return False

    valid_ips = fetch_paynl_ip_addresses()

    if not valid_ips:
        # SECURITY: Fail-closed - reject when IP list unavailable and no signature fallback
        frappe.logger().error(
            "Could not fetch Pay.nl IP addresses - IP validation unavailable. "
            "Configure ing_checkout_webhook_secret in Verenigingen Payments Settings as fallback."
        )
        # Return False to indicate IP validation failed - signature can still validate
        return False

    return remote_ip in valid_ips


def get_request_ip() -> Optional[str]:
    """
    Get the IP address of the current request.

    Resolved by the app's trusted-proxy aware ``get_client_ip``: X-Forwarded-For
    is only consulted when the connecting address is a trusted proxy, and is
    walked from the right. The previous implementation took the LEFTMOST
    X-Forwarded-For entry (or X-Real-IP), both client-controlled, so a spoofed
    Pay.nl address passed ``verify_webhook_ip`` and skipped the signature
    requirement (issue #1764).

    SECURITY WARNING: IP-based validation is defense-in-depth only. Always
    enable signature verification (webhook secret) as the primary security
    mechanism, and configure the reverse proxy to overwrite X-Forwarded-For.

    Returns:
        IP address string or None when there is no request
    """
    if not hasattr(frappe, "request") or not frappe.request:
        return None

    return get_client_ip()


def verify_webhook_signature(payload: bytes, signature: str, secret: str) -> bool:
    """
    Verify Pay.nl webhook signature using HMAC-SHA256.

    Pay.nl sends a signature header that can be verified against the payload.

    Args:
        payload: Raw request body (bytes)
        signature: Signature from webhook header
        secret: Webhook secret from settings

    Returns:
        True if signature is valid, False otherwise
    """
    if not secret:
        return False

    if not signature:
        return False

    # Pay.nl uses HMAC-SHA256 for webhook signatures
    expected_signature = hmac.new(
        secret.encode("utf-8"),
        payload,
        hashlib.sha256,
    ).hexdigest()

    # Use constant-time comparison to prevent timing attacks
    return safe_compare_digest(signature.lower(), expected_signature.lower())


def _warn_once_a_day_that_no_secret_is_configured() -> None:
    """Tell administrators, once a day, that deliveries are accepted on the caller's address alone."""
    if first_in_window("ing_webhook_no_secret_warning", seconds=24 * 60 * 60):
        frappe.log_error(
            title="ING Checkout Webhook accepted without a secret key",
            message=(
                "A webhook was accepted on the caller's address alone because no secret key is "
                "configured. Set ing_checkout_webhook_secret in Verenigingen Payments Settings "
                "to make the signature mandatory."
            ),
        )


def verify_ing_checkout_webhook(
    payload: bytes, signature: str = None, skip_ip_validation: bool = False
) -> bool:
    """
    Verify an ING Checkout webhook request.

    A configured secret key makes the signature mandatory: without a valid one the request
    is refused, whatever its address. Without a secret key the caller's address (on the
    Pay.nl list) is accepted, and administrators get one warning a day.

    Args:
        payload: Raw request body (bytes)
        signature: Optional signature from webhook header
        skip_ip_validation: Skip IP validation (for testing)

    Returns:
        True if verification passes

    Raises:
        INGCheckoutWebhookError: If verification fails
    """
    try:
        secret = get_webhook_secret()
    except WebhookSecretUnreadable as e:
        # Once an hour per cause, never the value; the caller gets a retryable 5xx from the handler.
        log_error_once(
            "ING Checkout Webhook secret key cannot be read",
            "The ING Checkout secret key in Verenigingen Payments Settings cannot be read "
            f"({e}). Webhooks are refused until it is entered again.",
            "secret_unreadable",
        )
        raise
    ip_validated = False
    signature_validated = False

    # Layer 1: IP validation (secondary, defense-in-depth; signature is primary)
    if not skip_ip_validation:
        remote_ip = get_request_ip()
        if remote_ip:
            ip_validated = verify_webhook_ip(remote_ip)
            if not ip_validated:
                # Don't raise yet - signature verification may still pass
                frappe.logger().warning(
                    f"ING Checkout webhook from IP {remote_ip} not validated. "
                    "Will check signature if configured."
                )

    # Layer 2: with a secret configured a valid signature is ALWAYS required: a missing one is
    # refused exactly like a wrong one, whatever the caller's address.
    if secret:
        if signature and verify_webhook_signature(payload, signature, secret):
            signature_validated = True
        else:
            # Its Error Log row is written once an hour per caller IP, not per request: the
            # endpoint is anonymous and any signature header reaches here (#2251, as #2136).
            if first_in_window(f"ing_signature_failed:{get_client_ip()}"):
                log_signature_validation_failed(
                    webhook_id="ing_checkout",
                    expected_vs_actual={"signature_present": bool(signature)},
                )
            raise INGCheckoutWebhookError(
                message="Invalid webhook signature",
                details={"reason": "Signature verification failed"},
            )
    elif ip_validated:
        _warn_once_a_day_that_no_secret_is_configured()

    # Check if any security layer validated the request
    if ip_validated or signature_validated:
        return True

    # SECURITY: Fail-closed - reject webhooks that fail all validation
    # This prevents accepting webhooks when:
    # 1. IP list fetch failed AND no signature configured
    # 2. IP not in whitelist AND no signature configured
    # 3. IP not in whitelist AND signature verification failed
    remote_ip = get_request_ip() if not skip_ip_validation else "unknown"
    # Once an hour per caller IP, not per rejected request: the endpoint is anonymous (#2251).
    log_error_once(
        "ING Checkout webhook rejected - no valid security layer",
        (
            f"Webhook from IP {remote_ip} rejected. "
            "Neither IP validation nor signature verification passed. "
            "Configure ing_checkout_webhook_secret in Verenigingen Payments Settings."
        ),
        get_client_ip(),
    )
    raise INGCheckoutWebhookError(
        message="Webhook security validation failed",
        details={
            "reason": "No valid security layer",
            "ip": remote_ip,
            "ip_validated": ip_validated,
            "signature_validated": signature_validated,
            "secret_configured": bool(secret),
        },
    )


def get_webhook_user() -> Optional[str]:
    """
    Get the configured webhook user for background job execution.

    Returns:
        str | None: Username from Verenigingen Payments Settings, None when no enabled
            user is configured (never Administrator, #1876)
    """
    return get_service_user(
        settings_doctype="Verenigingen Payments Settings",
        user_field="webhook_user",
        service_name="ING Checkout Webhook",
    )


def authenticate_webhook():
    """
    Authenticate ING Checkout webhook request by setting proper user context.

    Raises ServiceUserUnavailable (after writing an Error Log row) when no enabled
    webhook user is configured; there is no Administrator fallback (#1876).
    """
    webhook_user = require_service_user(
        settings_doctype="Verenigingen Payments Settings",
        user_field="webhook_user",
        service_name="ING Checkout Webhook",
    )

    # Set user context
    frappe.set_user(webhook_user)
    frappe.logger().info(f"ING Checkout webhook authenticated with user: {webhook_user}")


def compute_webhook_hash(event_id: str, payload: str) -> str:
    """
    Compute a unique hash for a webhook event.

    This is a thin wrapper around the unified compute_webhook_hash function
    from verenigingen.utils.webhook.logging for backwards compatibility.

    Args:
        event_id: Unique event identifier from Pay.nl
        payload: Raw webhook payload

    Returns:
        SHA256 hash string
    """
    return _unified_compute_hash(event_id, payload)


def is_duplicate_webhook(event_id: str, payload: str) -> bool:
    """
    Check if this webhook has already been processed (idempotency check).

    This is a thin wrapper around the unified is_duplicate_webhook function
    from verenigingen.utils.webhook.logging for backwards compatibility.

    Args:
        event_id: Unique event identifier
        payload: Raw webhook payload

    Returns:
        True if this webhook was already processed
    """
    return _unified_is_duplicate(event_id, payload)


def log_webhook(
    event_id: str,
    webhook_type: str,
    raw_payload: str,
    status: str = "success",
    processing_result: str = None,
    error_details: str = None,
) -> Optional[str]:
    """
    Create a Webhook Processing Log entry for idempotency tracking.

    This is a thin wrapper around the unified create_webhook_log function
    from verenigingen.utils.webhook.logging for backwards compatibility.

    Args:
        event_id: Unique identifier for the webhook
        webhook_type: Type of webhook (ing_checkout_payment, ing_checkout_mandate, etc.)
        raw_payload: Original webhook payload as string
        status: Processing status (success, error, duplicate)
        processing_result: JSON string with processing result details
        error_details: Error message if status is error

    Returns:
        Name of created log document or None if logging failed
    """
    return _unified_create_log(
        webhook_id=event_id,
        webhook_type=webhook_type,
        raw_payload=raw_payload,
        status=status,
        processing_result=processing_result,
        error_details=error_details,
        auto_commit=False,  # ING Checkout didn't auto-commit before
    )
