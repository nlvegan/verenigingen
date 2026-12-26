"""
Sales Invoice Account Handler
=============================

This module ensures that Sales Invoices created for membership dues use the
correct receivable account from Verenigingen Payments Settings instead of the Company default.

The issue:
- Verenigingen Payments Settings has 'dues_payments_receivable_account' for membership dues
- Company has default_receivable_account set to a general receivables account
- Sales Invoices should use the specific dues receivable account for membership invoices

The solution:
- Hook into Sales Invoice validation to set the correct debit_to account
- Check that the invoice is a dues invoice: the app's own is_membership_invoice
  marker, or (hand-made/imported invoices) a Payments Settings dues_keywords match
  on item name, item group or remarks. The customer being a Member is not enough.
- Use Verenigingen Payments Settings dues_payments_receivable_account if applicable
"""

import frappe
from frappe import _


def set_membership_receivable_account(doc, method=None):
    """
    Set the correct receivable account for membership-related Sales Invoices.

    This function is called during Sales Invoice validation to ensure
    membership dues invoices use the dues_payments_receivable_account specified
    in Verenigingen Payments Settings rather than the Company default.

    Args:
        doc: Sales Invoice document
        method: Event method (validate, before_insert, etc.)
    """
    # Skip if debit_to is already manually set to something other than company default
    if not doc.debit_to:
        return

    # A return keeps the account ERPNext gave it: make_return_doc copies the original's
    # debit_to and submit refuses any other. Moving it would break a credit note of an
    # invoice booked before the dues account was configured (#4667 review N1).
    if getattr(doc, "is_return", 0):
        return

    # Get Verenigingen Payments Settings
    try:
        from verenigingen.utils.settings_utils import get_payments_settings

        settings = get_payments_settings()
        if not settings or not settings.dues_payments_receivable_account:
            return
    except frappe.DoesNotExistError:
        frappe.log_error("Verenigingen Payments Settings not found", "Sales Invoice Account Handler")
        return
    except AttributeError as e:
        frappe.log_error(
            f"Field dues_payments_receivable_account missing: {str(e)}", "Sales Invoice Account Handler"
        )
        return
    except frappe.ValidationError as e:
        frappe.log_error(
            f"Verenigingen Payments Settings validation error: {str(e)}", "Sales Invoice Account Handler"
        )
        return

    # Get Company default to check if we need to override
    try:
        company_doc = frappe.get_cached_doc("Company", doc.company)
        company_default = company_doc.default_receivable_account
        if not company_default:
            frappe.log_error(
                f"Company {doc.company} has no default_receivable_account set",
                "Sales Invoice Account Handler",
            )
            return
    except frappe.DoesNotExistError:
        frappe.log_error(f"Company {doc.company} not found", "Sales Invoice Account Handler")
        return

    # Only proceed if current debit_to is the company default
    if doc.debit_to != company_default:
        return

    # Only dues invoices move (maintainer ruling 2026-12-22, #4667). Being a Member's
    # customer is deliberately NOT a signal: a donation or consulting invoice to a
    # member stays on the company default receivable account.
    is_membership_invoice = _is_dues_invoice(doc, settings)

    # Set the correct account if this is a membership invoice
    if is_membership_invoice:
        # Verify the settings account belongs to the same company as the invoice
        # to avoid company mismatch errors (e.g., in tests using different companies)
        account_company = frappe.db.get_value("Account", settings.dues_payments_receivable_account, "company")
        if account_company != doc.company:
            # Account belongs to a different company - skip override to avoid GL errors
            frappe.logger().debug(
                f"Skipping membership receivable override: account {settings.dues_payments_receivable_account} "
                f"belongs to {account_company}, but invoice is for {doc.company}"
            )
            return

        doc.debit_to = settings.dues_payments_receivable_account
        # Log for debugging but don't show popup during bulk operations
        frappe.logger().info(
            f"Using membership dues receivable account: {settings.dues_payments_receivable_account}"
        )


def _is_dues_invoice(doc, settings) -> bool:
    """True when the invoice is a membership dues invoice.

    Primary signal: ``is_membership_invoice``, which every app path that bills dues
    sets (dues invoice generator, application approval, Mollie dues processor).
    Fallback for invoices the app did not generate (hand-made, imported): one of the
    configured ``dues_keywords`` (default "contributie", as the other readers of
    that setting) appears in an item name, an item group name or the remarks.
    """
    if doc.get("is_membership_invoice"):
        return True

    from verenigingen.utils.settings_utils import parse_dues_keywords

    keywords = parse_dues_keywords(settings.dues_keywords)
    texts = [(item.item_name or "").lower() for item in doc.items]
    texts += [(item.item_group or "").lower() for item in doc.items]
    texts.append((doc.remarks or "").lower())
    return any(keyword in text for keyword in keywords for text in texts)
