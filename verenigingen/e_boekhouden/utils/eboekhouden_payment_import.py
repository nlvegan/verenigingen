"""
Payment import function for E-Boekhouden integration.

This module provides payment statistics logging and a comparison report. Payment Entry creation
lives in consolidated/payment_entry_creation.py (#3904).
"""

import frappe
from frappe import _

from verenigingen.utils.security.api_security_framework import OperationType, high_security_api


def log_payment_statistics(payment_name, mutation_detail, handler):
    """Log payment processing statistics for monitoring."""
    try:
        pe = frappe.get_doc("Payment Entry", payment_name)

        stats = {
            "payment_entry": payment_name,
            "mutation_id": mutation_detail.get("id"),
            "payment_type": pe.payment_type,
            "amount": pe.paid_amount or pe.received_amount,
            "bank_account": pe.paid_to if pe.payment_type == "Receive" else pe.paid_from,
            "party": pe.party,
            "invoice_count": len(handler._parse_invoice_numbers(mutation_detail.get("invoiceNumber", ""))),
            "references_created": len(pe.references),
            "fully_allocated": sum(ref.allocated_amount for ref in pe.references)
            == (pe.paid_amount or pe.received_amount),
        }

        frappe.logger().info(f"Payment Statistics: {stats}")

        # Track bank account usage
        if not stats["bank_account"].endswith("Kas - NVV"):
            frappe.logger().info(
                f"✓ Payment {payment_name} correctly uses bank account: {stats['bank_account']}"
            )

    except Exception as e:
        frappe.logger().error(f"Error logging payment statistics: {str(e)}")


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def compare_payment_implementations(limit=10):
    """
    Compare hardcoded vs enhanced payment implementation results.

    Returns comparison data for analysis.
    """
    results = {
        "total_analyzed": 0,
        "bank_account_improvements": 0,
        "reconciliation_improvements": 0,
        "examples": [],
    }

    # Get recent payment mutations
    payments = frappe.db.sql(
        """
        SELECT
            pe.name,
            pe.eboekhouden_mutation_nr,
            pe.paid_to,
            pe.paid_from,
            pe.payment_type,
            pe.party,
            COUNT(per.name) as reference_count
        FROM `tabPayment Entry` pe
        LEFT JOIN `tabPayment Entry Reference` per ON per.parent = pe.name
        WHERE pe.eboekhouden_mutation_nr IS NOT NULL
        AND pe.docstatus = 1
        GROUP BY pe.name
        ORDER BY pe.creation DESC
        LIMIT %s
    """,
        limit,
        as_dict=True,
    )

    for payment in payments:
        results["total_analyzed"] += 1

        # Check if using hardcoded Kas account
        bank_account = payment.paid_to if payment.payment_type == "Receive" else payment.paid_from
        if bank_account and bank_account.endswith("Kas - NVV"):
            results["bank_account_improvements"] += 1

            results["examples"].append(
                {
                    "payment_entry": payment.name,
                    "mutation_id": payment.eboekhouden_mutation_nr,
                    "current_bank": bank_account,
                    "has_references": payment.reference_count > 0,
                    "improvement": "Would map to correct bank account",
                }
            )

        # Check reconciliation
        if payment.reference_count == 0 and payment.party:
            results["reconciliation_improvements"] += 1

    results["improvement_rate"] = {
        "bank_accounts": (
            f"{(results['bank_account_improvements'] / results['total_analyzed'] * 100):.1f}%"
            if results["total_analyzed"] > 0
            else "0%"
        ),
        "reconciliation": (
            f"{(results['reconciliation_improvements'] / results['total_analyzed'] * 100):.1f}%"
            if results["total_analyzed"] > 0
            else "0%"
        ),
    }

    return results
