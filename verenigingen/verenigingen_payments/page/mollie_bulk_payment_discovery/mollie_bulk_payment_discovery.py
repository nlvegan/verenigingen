# Copyright (c) 2025, Molecular Bits and contributors
# For license information, please see license.txt

import frappe
from frappe import _

from verenigingen.utils.security.api_security_framework import OperationType, critical_api
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def run_discovery(retrieval_mode="customer", days_back=7, max_members=None, date_offset=0):
    """
    API endpoint for running bulk payment discovery.

    Args:
        retrieval_mode: "customer" or "balance_transactions"
        days_back: Number of days to look back
        max_members: Maximum members to check (customer mode only)
        date_offset: Start lookback N days ago

    Returns:
        dict: Discovery results with payments, orphaned transactions, etc.
    """
    from verenigingen.verenigingen_payments.mollie.services.bulk_payment_checker import BulkPaymentChecker

    # Convert string parameters to appropriate types
    days_back = int(days_back)
    date_offset = int(date_offset)
    max_members = int(max_members) if max_members else None

    checker = BulkPaymentChecker()

    try:
        result = checker.check_all_customers_for_new_payments(
            days_back=days_back,
            retrieval_mode=retrieval_mode,
            max_members=max_members,
            date_offset=date_offset,
        )

        # The checker never raises out of discovery: it records the failure in result["error"] and
        # returns the half-built (all-zero) result. Reporting that as success showed the operator a
        # clean empty run (#3579). Keep the data for debugging; the page shows `error` on failure.
        if result.get("error"):
            return {
                "success": False,
                "error": result["error"],
                "data": result,
            }

        # Format result for frontend consumption
        return {
            "success": True,
            "data": result,
        }
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.log_error(f"Bulk Payment Discovery Error: {e}", "Mollie Bulk Payment Discovery")
        return {
            "success": False,
            "error": str(e),
        }


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def process_payment(payment_id: str):
    """
    API endpoint for processing a single payment.

    Args:
        payment_id: Mollie payment ID to process

    Returns:
        dict: Processing result, checked against what is stored (see ``book_payments``)
    """
    from verenigingen.verenigingen_payments.mollie.services.bulk_payment_booking import (
        book_payments,
        separate_messages,
    )

    try:
        with separate_messages():  # the text of an error is in the answer
            (result,) = book_payments([payment_id])["details"]
        return {
            "success": result["status"] == "success",
            "data": result,
        }
    except Exception as e:
        # Nothing is open here: the payment is already stored or undone
        frappe.log_error(title="Mollie Bulk Payment Discovery", message=f"Payment Processing Error: {e}")
        return {
            "success": False,
            "error": str(e),
        }


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def process_bulk_payments(payment_ids: str | list):
    """
    API endpoint for processing multiple payments in bulk.

    Args:
        payment_ids: JSON string or list of Mollie payment IDs

    Returns:
        dict: Bulk processing results, counted from what is stored (see ``book_payments``)
    """
    import json

    from verenigingen.verenigingen_payments.mollie.services.bulk_payment_booking import book_payments

    # Parse payment_ids if string
    if isinstance(payment_ids, str):
        payment_ids = json.loads(payment_ids)

    return {
        "success": True,
        "data": book_payments(payment_ids),
    }
