"""
Volunteer Expense System Setup Utilities

This module contains setup and configuration functions for the volunteer expense system.
These were moved from the main expense page template to maintain proper separation of concerns.
"""

import frappe
from frappe import _
from frappe.utils import flt

from verenigingen.utils.secure_operations import secure_document_operation


def setup_expense_claim_types():
    """
    Set up expense claim types with proper account mappings.
    Moved from expense page template for better code organization.
    """
    print("   Setting up expense claim types with account mappings...")
    expense_type_name = "Volunteer Expenses"

    # Check if the expense type already exists
    if frappe.db.exists("Expense Claim Type", expense_type_name):
        print(f"   ✅ Expense type '{expense_type_name}' already exists")
        return expense_type_name

    try:
        # Create the expense claim type
        expense_claim_type = frappe.new_doc("Expense Claim Type")
        expense_claim_type.name = expense_type_name

        # Get default company
        default_company = frappe.db.get_single_value("Global Defaults", "default_company")

        # Try to find suitable expense account
        expense_account = frappe.db.get_value(
            "Account", {"company": default_company, "account_name": ["like", "%Volunteer%"]}, "name"
        )

        if not expense_account:
            expense_account = frappe.db.get_value(
                "Account", {"company": default_company, "root_type": "Expense", "is_group": 0}, "name"
            )

        if expense_account:
            # Add account configuration
            expense_claim_type.append(
                "accounts", {"company": default_company, "default_account": expense_account}
            )

            # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
            setup_result = secure_document_operation(
                operation="save",
                doc=expense_claim_type,
                justification=f"Configure expense type '{expense_type_name}' with account '{expense_account}' for volunteer expense processing",
                required_permissions=["Expense Claim Type:write"],
            )

            if not setup_result.success:
                frappe.logger().error(
                    f"Failed to configure expense claim type: {'; '.join(setup_result.errors)}"
                )
                raise frappe.ValidationError(
                    f"Expense type configuration failed: {setup_result.errors[0] if setup_result.errors else 'Unknown error'}"
                )

            print(f"   ✅ Configured expense type '{expense_type_name}' with account '{expense_account}'")
        else:
            # Fallback: Create the basic expense claim type without accounts
            basic_result = secure_document_operation(
                operation="save",
                doc=expense_claim_type,
                justification=f"Create basic expense type '{expense_type_name}' for volunteer expenses (no account configuration available)",
                required_permissions=["Expense Claim Type:write"],
            )

            if not basic_result.success:
                frappe.logger().error(
                    f"Failed to create basic expense claim type: {'; '.join(basic_result.errors)}"
                )
                raise frappe.ValidationError(
                    f"Basic expense type creation failed: {basic_result.errors[0] if basic_result.errors else 'Unknown error'}"
                )

            print(
                f"   ⚠️ Created basic expense type '{expense_type_name}' - accounts configuration not available"
            )

        return expense_type_name

    except Exception as e:
        frappe.logger().error("Error setting up expense claim types: %s", str(e))
        import traceback

        traceback.print_exc()
        return "Travel"  # Fallback to standard type


def create_default_cost_center(company):
    """
    Create default cost center for volunteer expenses if none exists.
    Moved from expense page template for better code organization.
    """
    try:
        # Resolve by (cost_center_name, company), NOT by a reconstructed name string.
        # ERPNext autonames Cost Centers as "<cost_center_name> - <company abbr>"
        # (and may append a number), so building "Volunteer Expenses - <company>"
        # from the full company name produced a name that never exists — the check
        # always missed, the function recreated every call, and it returned a
        # non-existent name. Look up the real record instead.
        existing = frappe.db.get_value(
            "Cost Center", {"cost_center_name": "Volunteer Expenses", "company": company}, "name"
        )
        if existing:
            return existing

        # Find parent cost center
        parent_cost_center = frappe.db.get_value("Cost Center", {"company": company, "is_group": 1}, "name")

        if not parent_cost_center:
            # Company has no group Cost Center at all (see #1359) -- fall back
            # to the company's root, creating it if needed, instead of the
            # literal company name. ERPNext autonames a Cost Center as
            # "<cost_center_name> - <company abbr>", so a Cost Center literally
            # named `company` never exists; using it as parent_cost_center
            # raised frappe.LinkValidationError ("Could not find Parent Cost
            # Center"), caught by this function's own `except Exception` and
            # falls through to get_fallback_cost_center(company) below.
            # ensure_root_cost_center() can itself return None (its own insert
            # failed and its last-resort search found nothing); that is handled
            # by the mandatory-field check on the insert() below, not here.
            # See #1441/#1477.
            from verenigingen.e_boekhouden.utils.eboekhouden_cost_center_fix import (
                ensure_root_cost_center,
            )

            parent_cost_center = ensure_root_cost_center(company)

        cost_center_doc = frappe.get_doc(
            {
                "doctype": "Cost Center",
                "cost_center_name": "Volunteer Expenses",
                "parent_cost_center": parent_cost_center,
                "company": company,
                "is_group": 0,
            }
        )

        # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
        center_result = secure_document_operation(
            operation="insert",
            doc=cost_center_doc,
            justification=f"Create default cost center for volunteer expenses in company {company}",
            required_permissions=["Cost Center:create"],
        )

        if not center_result.success:
            frappe.logger().error("Failed to create default cost center: %s", "; ".join(center_result.errors))
            return get_fallback_cost_center(company)

        # Return the ACTUAL name ERPNext assigned (with the company abbr), not a
        # reconstructed string.
        created_name = cost_center_doc.name or frappe.db.get_value(
            "Cost Center", {"cost_center_name": "Volunteer Expenses", "company": company}, "name"
        )
        frappe.logger().info("Created default cost center: %s", created_name)
        return created_name

    except Exception as e:
        frappe.log_error(
            message=f"Error creating default cost center: {str(e)}", title="Cost Center Creation Error"
        )
        return get_fallback_cost_center(company)


def get_organization_cost_center(company=None):
    """Get organization's main cost center for volunteer expenses"""
    if not company:
        company = frappe.db.get_single_value("Global Defaults", "default_company")

    # Try to find existing volunteer expense cost center by field (the record's
    # real name uses the company abbr, not the full company name).
    existing = frappe.db.get_value(
        "Cost Center", {"cost_center_name": "Volunteer Expenses", "company": company}, "name"
    )
    if existing:
        return existing

    # If not found, create it
    return create_default_cost_center(company)


def get_fallback_cost_center(company):
    """Get a fallback Cost Center for `company`, as an absolute last resort.

    Must NEVER return a Cost Center belonging to a DIFFERENT company: the
    unscoped `{"is_group": 0}` lookup this used to run (any company, first
    match) is exactly how a company whose own Cost Center creation failed
    (see #1441/#1477) got silently attributed to a completely unrelated
    company's books. Returns None -- not the bare literal "Main" this used
    to fall back to, which never matches ERPNext's actual
    "<cost_center_name> - <company abbr>" autoname and is the same
    reconstruction bug this module's other functions already carry comments
    about having fixed -- so a caller can tell "this company genuinely has
    nothing" apart from a real answer, instead of receiving a name that
    resolves to someone else's company or to nothing at all.
    """
    try:
        cost_center = frappe.db.get_value("Cost Center", {"company": company, "is_group": 0}, "name")
        if cost_center:
            return cost_center

        # Resolved by field, not a reconstructed name string -- see the
        # module docstring above for why.
        main = frappe.db.get_value("Cost Center", {"cost_center_name": "Main", "company": company}, "name")
        if main:
            return main

    except Exception:
        pass

    return None


def ensure_expense_claim_type_for_category(category):
    """Make sure an Expense Claim Type named exactly `category` exists (#2529).

    The portal files the Expense Category NAME as the claim line's expense_type
    (a Link to Expense Claim Type), so every category needs a same-named type.
    A new type gets the category's expense account for that account's company.
    An existing same-named type is reused untouched: it may have been
    hand-configured, and the claim line carries its own default_account anyway.

    The insert ignores permissions on purpose: the caller can be a portal
    volunteer, who has no write access to Expense Claim Type, and this is a
    system-owned side effect of a category the administrator already created.
    """
    if frappe.db.exists("Expense Claim Type", category):
        return category

    expense_type = frappe.new_doc("Expense Claim Type")
    expense_type.expense_type = category
    expense_account = frappe.db.get_value("Expense Category", category, "expense_account")
    company = frappe.db.get_value("Account", expense_account, "company") if expense_account else None
    if expense_account and company:
        expense_type.append("accounts", {"company": company, "default_account": expense_account})
    logged = len(frappe.local.message_log)
    try:
        expense_type.insert(ignore_permissions=True)
    except frappe.DuplicateEntryError:
        # A concurrent first submit created it between our check and insert; the
        # type now exists, which is all the caller needs. Frappe's db_insert queued
        # a red "Duplicate Name" dialog before raising; drop what the insert queued so the
        # volunteer who lost the race is not shown an error for a submit that worked (#3994).
        del frappe.local.message_log[logged:]
    return category


def get_or_create_expense_type(category):
    """
    Get expense account from Expense Category.

    This function returns the category name for use as expense_type in Expense Claim.
    The actual expense account is retrieved separately from the Expense Category DocType.

    It validates that the Expense Category exists and is properly configured,
    and creates the same-named Expense Claim Type if it is missing (#2529).
    """
    try:
        # Check if our custom Expense Category exists
        if not frappe.db.exists("Expense Category", category):
            frappe.throw(
                frappe._(
                    "Expense Category '{0}' not found. Please contact your administrator to configure this category."
                ).format(category)
            )

        # Validate that the category has an expense account configured
        expense_account = frappe.db.get_value("Expense Category", category, "expense_account")
        if not expense_account:
            frappe.throw(
                frappe._(
                    "Expense Category '{0}' does not have an expense account configured. Please contact your administrator."
                ).format(category)
            )

        # The portal files the category name as the line's expense_type, so
        # the same-named Expense Claim Type must exist (#2529).
        return ensure_expense_claim_type_for_category(category)

    except frappe.ValidationError:
        # The validations above raise specific, user-facing ValidationErrors
        # (category not found / no expense account). Re-raise them unchanged so
        # the caller sees the real reason instead of a generic message.
        raise
    except Exception as e:
        frappe.log_error(
            f"Error validating expense category {category}: {str(e)}", "Expense Category Validation"
        )
        frappe.throw(
            frappe._("Unable to process expense category '{0}'. Please contact your administrator.").format(
                category
            )
        )
