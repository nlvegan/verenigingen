"""
Webhook Processing Utilities

Common utilities for Mollie webhook processing to eliminate code duplication
and ensure consistent behavior across all webhook endpoints.
"""

from typing import Any, Dict

import frappe


def get_donation_by_payment_id(payment_id: str):
    """
    Find donation document by Mollie payment ID.

    Args:
        payment_id: Mollie payment ID (tr_xxxxx)

    Returns:
        Donation document or None if not found

    Raises:
        frappe.DoesNotExistError: If donation found but cannot be loaded
    """
    if not payment_id:
        frappe.logger().warning("❌ Empty payment_id provided to get_donation_by_payment_id")
        return None

    donations = frappe.get_all("Donation", filters={"payment_id": payment_id}, fields=["name"])

    if not donations:
        frappe.logger().warning(f"❌ Original donation not found for payment {payment_id}")
        return None

    return frappe.get_doc("Donation", donations[0]["name"])


def standardized_webhook_response(status: str, message: str, **additional_data) -> Dict[str, Any]:
    """
    Create standardized webhook response format.

    Args:
        status: "success", "error", or "ignored"
        message: Human-readable message
        **additional_data: Additional fields to include

    Returns:
        Standardized response dictionary
    """
    response = {"status": status, "message": message, "timestamp": frappe.utils.now()}

    # Add any additional fields
    response.update(additional_data)

    return response
