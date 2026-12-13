"""Utility to delete all cancelled and draft Sales Invoices"""

import frappe
from frappe import _

from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import OperationType, critical_api


def validate_cleanup_permissions():
    """
    Strict permission validation for cleanup operations.
    Implements defense-in-depth security checks.
    """
    user = frappe.session.user

    # Level 1: Must be in developer mode
    if frappe.conf.get("developer_mode") != 1:
        frappe.throw(_("Cleanup operations can only be run in developer mode for safety"))

    # Level 2: User must be Administrator or have System Manager role
    if user != "Administrator":
        user_roles = frappe.get_roles()
        required_roles = Roles.ADMIN_PAIR

        if not any(role in user_roles for role in required_roles):
            frappe.throw(
                _(
                    "Insufficient permissions. You need Administrator access or System Manager/Verenigingen Administrator role."
                ),
                frappe.PermissionError,
            )

    # Level 3: Additional validation for destructive operations
    if not frappe.has_permission("Sales Invoice", "delete"):
        frappe.throw(
            _("You don't have delete permissions for Sales Invoice"),
            frappe.PermissionError,
        )

    # Level 4: Log the permission check for audit
    frappe.logger("verenigingen.security").info(
        f"Invoice cleanup permission validation passed for user: {user} with roles: {frappe.get_roles()}"
    )

    return True


def _has_ledger_rows(invoice_name):
    """True when deleting this Sales Invoice would strand GL Entry / Payment Ledger Entry rows.

    Deliberate copy of verenigingen/tests/utils/ledger_rows.has_ledger_rows: scripts must not import from tests/.
    """
    return any(
        frappe.db.exists(ledger, {"voucher_type": "Sales Invoice", "voucher_no": invoice_name})
        for ledger in ("GL Entry", "Payment Ledger Entry")
    )


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def delete_all_draft_invoices():
    """Delete all draft (unsaved/unsubmitted) sales invoices from the system

    Security: Requires developer mode, System Manager role, and delete permissions.
    """
    # Validate permissions
    validate_cleanup_permissions()

    # Get all draft sales invoices
    draft_invoices = frappe.db.sql(
        """
        SELECT name
        FROM `tabSales Invoice`
        WHERE docstatus = 0
        ORDER BY creation DESC
    """,
        as_dict=True,
    )

    total = len(draft_invoices)
    deleted = 0
    errors = []

    print(f"Found {total} draft sales invoices to delete")

    # Delete in batches
    batch_size = 100
    for i in range(0, total, batch_size):
        batch = draft_invoices[i : i + batch_size]

        for invoice in batch:
            try:
                # Security: @critical_api + validate_cleanup_permissions() - dev mode, System Manager, delete perms required
                frappe.delete_doc("Sales Invoice", invoice.name, force=True, ignore_permissions=True)
                deleted += 1
                if deleted % 50 == 0:
                    print(f"Progress: {deleted}/{total} deleted...")
            except Exception as e:
                errors.append(f"{invoice.name}: {str(e)}")

        # Commit each batch
        frappe.db.commit()
        print(f"Committed batch {i // batch_size + 1}/{(total // batch_size) + 1}")

    result = {
        "total": total,
        "deleted": deleted,
        "errors": len(errors),
        "error_samples": errors[:10] if errors else [],
    }

    print(f"\n{'=' * 60}")
    print("Draft Invoice Deletion Summary:")
    print(f"  Total found: {total}")
    print(f"  Successfully deleted: {deleted}")
    print(f"  Errors: {len(errors)}")
    print(f"{'=' * 60}")

    if errors:
        print("\nFirst 10 errors:")
        for error in errors[:10]:
            print(f"  - {error}")

    return result


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def delete_all_cancelled_invoices():
    """Delete cancelled sales invoices that own no ledger rows.

    A cancelled invoice that still has GL Entry / Payment Ledger Entry rows is kept and
    reported as skipped (#2828, same decision as #1413): force-deleting it strands those
    rows (Accounts Settings.delete_linked_ledger_entries defaults to off) and frees the
    docname for the next invoice, which would be born owning them.

    Security: Requires developer mode, System Manager role, and delete permissions.
    """
    # Validate permissions
    validate_cleanup_permissions()

    # Get all cancelled sales invoices
    cancelled_invoices = frappe.db.sql(
        """
        SELECT name
        FROM `tabSales Invoice`
        WHERE docstatus = 2
        ORDER BY creation DESC
    """,
        as_dict=True,
    )

    total = len(cancelled_invoices)
    deleted = 0
    skipped_with_ledger_rows = 0
    errors = []

    print(f"Found {total} cancelled sales invoices (those still owning ledger rows are kept)")

    # Delete in batches
    batch_size = 100
    for i in range(0, total, batch_size):
        batch = cancelled_invoices[i : i + batch_size]

        for invoice in batch:
            if _has_ledger_rows(invoice.name):
                skipped_with_ledger_rows += 1
                continue
            try:
                # Security: @critical_api + validate_cleanup_permissions() - dev mode, System Manager, delete perms required
                frappe.delete_doc("Sales Invoice", invoice.name, force=True, ignore_permissions=True)
                deleted += 1
                if deleted % 50 == 0:
                    print(f"Progress: {deleted}/{total} deleted...")
            except Exception as e:
                errors.append(f"{invoice.name}: {str(e)}")

        # Commit each batch
        frappe.db.commit()
        print(f"Committed batch {i // batch_size + 1}/{(total // batch_size) + 1}")

    result = {
        "total": total,
        "deleted": deleted,
        "skipped_with_ledger_rows": skipped_with_ledger_rows,
        "errors": len(errors),
        "error_samples": errors[:10] if errors else [],
    }

    print(f"\n{'=' * 60}")
    print("Deletion Summary:")
    print(f"  Found: {total}")
    print(f"  Successfully deleted: {deleted}")
    print(f"  Kept (still own ledger rows): {skipped_with_ledger_rows}")
    print(f"  Errors: {len(errors)}")
    print(f"{'=' * 60}")

    if errors:
        print("\nFirst 10 errors:")
        for error in errors[:10]:
            print(f"  - {error}")

    return result
