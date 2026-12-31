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
        dict: Processing result
    """
    from verenigingen.verenigingen_payments.mollie.services.payment_type_router import get_payment_router

    router = get_payment_router()

    try:
        result = router.route_payment(payment_id)
        return {
            "success": result.get("status") == "success",
            "data": result,
        }
    except Exception as e:
        frappe.log_error(f"Payment Processing Error: {e}", "Mollie Bulk Payment Discovery")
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
        dict: Bulk processing results with aggregated statistics
    """
    import json

    from verenigingen.verenigingen_payments.mollie.services.payment_type_router import get_payment_router

    # Parse payment_ids if string
    if isinstance(payment_ids, str):
        payment_ids = json.loads(payment_ids)

    router = get_payment_router()

    results = {
        "total": len(payment_ids),
        "processed": 0,
        "errors": 0,
        "skipped": 0,
        "already_processed": 0,
        "details": [],
    }

    for payment_id in payment_ids:
        try:
            result = router.route_payment(payment_id)
            results["details"].append(result)

            status = result.get("status")
            if status == "success":
                results["processed"] += 1
            elif status == "error":
                results["errors"] += 1
            elif status == "already_processed":
                results["already_processed"] += 1
            else:
                results["skipped"] += 1

        except Exception as e:
            results["errors"] += 1
            results["details"].append(
                {
                    "payment_id": payment_id,
                    "status": "error",
                    "error": str(e),
                    "payment_type": "unknown",
                }
            )
            frappe.log_error(
                f"Bulk Payment Processing Error for {payment_id}: {e}",
                "Mollie Bulk Payment Discovery",
            )

    return {
        "success": True,
        "data": results,
    }
