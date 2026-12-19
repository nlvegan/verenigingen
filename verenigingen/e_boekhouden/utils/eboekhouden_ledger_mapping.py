"""
E-Boekhouden Ledger ID to Account Code Mapping
Maps internal E-Boekhouden ledger IDs to actual account codes
"""

import frappe
import requests

from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import OperationType, critical_api, high_security_api


def _escape_like_4543(value: str) -> str:
    """Escape LIKE wildcards so a company name such as "My_Co" matches only itself."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _find_erpnext_account_by_code(ledger_code: str, company: str = None) -> str | None:
    """
    Find ERPNext Account by matching account_number to ledger_code.

    Args:
        ledger_code: E-Boekhouden ledger code (e.g., "1110")
        company: Optional company filter

    Returns:
        Account name if found, None otherwise
    """
    if not ledger_code:
        return None

    filters = {"account_number": ledger_code, "disabled": 0}
    if company:
        filters["company"] = company

    return frappe.db.get_value("Account", filters, "name")


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def fetch_and_create_ledger_mapping():
    """Fetch all ledger accounts from E-Boekhouden and create mapping"""

    try:
        # Use the REST iterator which already handles authentication
        from .eboekhouden_rest_iterator import EBoekhoudenRESTIterator

        iterator = EBoekhoudenRESTIterator()

        # Get session token
        session_token = iterator._get_session_token()
        if not session_token:
            return {"success": False, "error": "Could not obtain session token"}

        # REST API endpoint for ledgers
        base_url = iterator.base_url

        headers = {"Authorization": session_token, "Accept": "application/json"}

        # Fetch all ledger accounts with pagination
        all_ledgers = []
        limit = 1000
        offset = 0

        while True:
            ledger_url = f"{base_url}/v1/ledger?limit={limit}&offset={offset}"

            response = requests.get(ledger_url, headers=headers, timeout=30)

            if response.status_code != 200:
                return {
                    "success": False,
                    "error": f"API returned status {response.status_code}: {response.text}",
                }

            data = response.json()
            items = data.get("items", [])

            if not items:
                break

            all_ledgers.extend(items)

            # Check if we have all items
            if len(all_ledgers) >= data.get("count", 0):
                break

            offset += limit

        ledgers = all_ledgers

        if not ledgers:
            return {"success": False, "error": "No ledgers returned from API"}

        # Get default company for account matching
        company = frappe.db.get_single_value("Verenigingen Settings", "company") or frappe.db.get_value(
            "Company", {}, "name"
        )

        # Create or update mapping doctype entries
        created = 0
        updated = 0
        auto_linked = 0
        errors = []

        for ledger in ledgers:
            try:
                ledger_id = str(ledger.get("id"))
                ledger_code = ledger.get("code")
                ledger_name = ledger.get("description", "")

                if not ledger_id or not ledger_code:
                    continue

                # Check if mapping exists
                existing = frappe.db.exists("E-Boekhouden Ledger Mapping", {"ledger_id": ledger_id})

                if existing:
                    # Update existing
                    doc = frappe.get_doc("E-Boekhouden Ledger Mapping", existing)
                    doc.ledger_code = ledger_code
                    doc.ledger_name = ledger_name

                    # Auto-link if not already linked
                    if not doc.erpnext_account:
                        erpnext_account = _find_erpnext_account_by_code(ledger_code, company)
                        if erpnext_account:
                            doc.erpnext_account = erpnext_account
                            auto_linked += 1

                    doc.save()
                    updated += 1
                else:
                    # Create new
                    doc = frappe.new_doc("E-Boekhouden Ledger Mapping")
                    doc.ledger_id = ledger_id
                    doc.ledger_code = ledger_code
                    doc.ledger_name = ledger_name

                    # Auto-link based on account_number match
                    erpnext_account = _find_erpnext_account_by_code(ledger_code, company)
                    if erpnext_account:
                        doc.erpnext_account = erpnext_account
                        auto_linked += 1

                    doc.insert()
                    created += 1

            except Exception as e:
                errors.append({"ledger_id": ledger.get("id"), "error": str(e)})

        frappe.db.commit()

        return {
            "success": True,
            "created": created,
            "updated": updated,
            "auto_linked": auto_linked,
            "errors": errors,
            "total_ledgers": len(ledgers),
            "message": f"Created {created}, updated {updated}, auto-linked {auto_linked} ledger mappings",
        }

    except Exception as e:
        return {"success": False, "error": str(e), "traceback": frappe.get_traceback()}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def get_account_code_from_ledger_id(ledger_id):
    """Get account code from E-Boekhouden ledger ID"""

    if not ledger_id:
        return None

    # Convert to string for consistency
    ledger_id = str(ledger_id)

    # Check mapping table
    ledger_code = frappe.db.get_value("E-Boekhouden Ledger Mapping", {"ledger_id": ledger_id}, "ledger_code")

    return ledger_code


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def create_ledger_mapping_doctype():
    """Create the E-Boekhouden Ledger Mapping DocType"""

    try:
        # Check if doctype already exists
        if frappe.db.exists("DocType", "E-Boekhouden Ledger Mapping"):
            return {"success": True, "message": "DocType already exists"}

        # Create the doctype
        doctype = frappe.new_doc("DocType")
        doctype.name = "E-Boekhouden Ledger Mapping"
        doctype.module = "Verenigingen"
        doctype.custom = 0
        doctype.is_submittable = 0
        doctype.issingle = 0
        doctype.istable = 0
        doctype.editable_grid = 1
        doctype.track_changes = 1
        doctype.autoname = "field:ledger_id"

        # Add fields
        doctype.append(
            "fields",
            {
                "fieldname": "ledger_id",
                "label": "Ledger ID",
                "fieldtype": "Data",
                "reqd": 1,
                "unique": 1,
                "in_list_view": 1,
            },
        )

        doctype.append(
            "fields",
            {
                "fieldname": "ledger_code",
                "label": "Ledger Code",
                "fieldtype": "Data",
                "reqd": 1,
                "in_list_view": 1,
            },
        )

        doctype.append(
            "fields",
            {"fieldname": "ledger_name", "label": "Ledger Name", "fieldtype": "Data", "in_list_view": 1},
        )

        doctype.append(
            "fields",
            {
                "fieldname": "erpnext_account",
                "label": "ERPNext Account",
                "fieldtype": "Link",
                "options": "Account",
                "in_list_view": 1,
            },
        )

        # Add permissions
        doctype.append(
            "permissions", {"role": Roles.SYSTEM_MANAGER, "read": 1, "write": 1, "create": 1, "delete": 1}
        )

        doctype.insert()

        return {"success": True, "message": "E-Boekhouden Ledger Mapping DocType created successfully"}

    except Exception as e:
        return {"success": False, "error": str(e), "traceback": frappe.get_traceback()}


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def quick_create_mapping_from_logs():
    """Quick create mapping from error logs to fix immediate issue"""

    try:
        from verenigingen.e_boekhouden.utils.eboekhouden_migration_config import (
            get_eboekhouden_default_company,
        )

        # The mapper logs "... not found in company <name>" with ITS company; scrape
        # the rows of the company E-Boekhouden Settings points at.
        company = get_eboekhouden_default_company()

        # Get unique ledger IDs from error logs
        ledger_ids = frappe.db.sql(
            """
            SELECT DISTINCT
                SUBSTRING_INDEX(SUBSTRING_INDEX(error, 'Account code ', -1), ' not found', 1) as ledger_id
            FROM `tabError Log`
            WHERE error LIKE %s
            AND creation > '2025-01-01'
            LIMIT 100
        """,
            f"Account code % not found in company {_escape_like_4543(company)}",
            as_dict=True,
        )

        # For now, create a simple mapping based on patterns
        # This is a temporary solution until we can fetch from API
        created = 0

        for row in ledger_ids:
            ledger_id = row.ledger_id
            if ledger_id and ledger_id.isdigit():
                # Create a temporary mapping
                # We'll need to update these with actual codes later
                existing = frappe.db.exists("E-Boekhouden Ledger Mapping", {"ledger_id": ledger_id})

                if not existing:
                    doc = frappe.new_doc("E-Boekhouden Ledger Mapping")
                    doc.ledger_id = ledger_id
                    doc.ledger_code = f"TEMP-{ledger_id}"  # Temporary code
                    doc.ledger_name = f"Unmapped Ledger {ledger_id}"
                    doc.insert()
                    created += 1

        frappe.db.commit()

        return {
            "success": True,
            "created": created,
            "message": f"Created {created} temporary mappings. Run fetch_and_create_ledger_mapping to get actual codes.",
        }

    except Exception as e:
        return {"success": False, "error": str(e), "traceback": frappe.get_traceback()}
