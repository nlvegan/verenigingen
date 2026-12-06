"""
Administrative endpoints for membership status management and data migration.

These are production admin endpoints (not debug-gated) used from the Member list view
and for one-time data migrations.
Extracted from membership_application_review.py for separation of concerns.
"""

import frappe
from frappe import _
from frappe.utils import add_days, today

from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import critical_api, standard_api
from verenigingen.utils.status_transition_guard import owned_by_status_flow


def _safe_log_error(message, title=None):
    """Helper to log errors; the message is kept in full (#1138), the title is never empty."""
    # frappe.log_error(title=None, message=<truthy>) raises TypeError inside
    # frappe's own swap-detection heuristic (`"\n" in title`) -- title must
    # never be None/empty here (#1121 follow-up). Fall back to the message's
    # own first line so the fallback itself can never look like a multi-line
    # traceback and re-trigger that same heuristic.
    safe_title = title or message.split("\n")[0][:140]
    frappe.log_error(title=safe_title, message=message)


@frappe.whitelist()
@critical_api()  # Administrative member status synchronization
@owned_by_status_flow("member_admin_operations")
def sync_member_statuses():
    """Sync member application and status fields to ensure consistency"""
    try:
        # Get all members to check for inconsistencies
        members = frappe.get_all("Member", fields=["name", "status", "application_status", "application_id"])

        updated_count = 0

        for member_data in members:
            member = frappe.get_doc("Member", member_data.name)
            is_application_member = bool(getattr(member, "application_id", None))

            updated = False

            if is_application_member:
                # Handle application-created members
                if member.application_status == "Approved" and member.status != "Active":
                    member.status = "Active"
                    updated = True
                elif member.application_status == "Rejected" and member.status != "Rejected":
                    member.status = "Rejected"
                    updated = True
            else:
                # Handle backend-created members (no application process)
                if not member.application_status:
                    member.application_status = "Approved"
                    updated = True

                # Ensure backend-created members are Active by default unless explicitly set
                if not member.status or member.status == "Pending":
                    member.status = "Active"
                    updated = True

            if updated:
                member.save()
                updated_count += 1

        return {
            "success": True,
            "message": f"Synchronized {updated_count} member records",
            "updated_count": updated_count,
        }

    except Exception as e:
        _safe_log_error(f"Error syncing member statuses: {str(e)}")
        return {"success": False, "error": str(e)}


@frappe.whitelist()
@critical_api()  # Administrative member status correction
@owned_by_status_flow("member_admin_operations")
def fix_backend_member_statuses():
    """One-time fix for backend-created members showing as Pending"""
    try:
        # Get all members that have Pending application_status but no application_id
        members = frappe.get_all(
            "Member",
            fields=["name", "application_status", "application_id"],
            filters={"application_status": "Pending"},
        )

        fixed_count = 0

        for member_data in members:
            # If no application_id, this is a backend-created member
            if not member_data.application_id:
                member = frappe.get_doc("Member", member_data.name)
                member.application_status = "Approved"
                member.status = "Active"
                member.save()
                fixed_count += 1

        return {
            "success": True,
            "message": f"Fixed {fixed_count} backend-created members",
            "fixed_count": fixed_count,
        }

    except Exception as e:
        _safe_log_error(f"Error fixing backend member statuses: {str(e)}")
        return {"success": False, "error": str(e)}


@frappe.whitelist()
@critical_api()  # Administrative data migration
@owned_by_status_flow("member_admin_operations")
def migrate_active_application_status():
    """Migrate members with 'Active' application_status to 'Approved'"""
    try:
        # Check if user has permission
        if not any(role in frappe.get_roles() for role in Roles.ADMIN_PAIR):
            frappe.throw(_("Only System Managers and Verenigingen Administrators can run this migration"))

        # Find all members with 'Active' application_status
        members_to_migrate = frappe.get_all(
            "Member", filters={"application_status": "Active"}, fields=["name", "full_name", "application_id"]
        )

        migrated_count = 0

        for member_data in members_to_migrate:
            try:
                member = frappe.get_doc("Member", member_data.name)
                member.application_status = "Approved"
                member.save()
                migrated_count += 1
                frappe.logger().info(
                    f"Migrated member {member.name} from Active to Approved application status"
                )

            except Exception as e:
                _safe_log_error(f"Error migrating member {member_data.name}: {str(e)}")
                continue

        return {
            "success": True,
            "message": f"Successfully migrated {migrated_count} members from 'Active' to 'Approved' application status",
            "migrated_count": migrated_count,
            "total_found": len(members_to_migrate),
        }

    except Exception as e:
        _safe_log_error(f"Error in migrate_active_application_status: {str(e)}")
        return {"success": False, "error": str(e)}


@frappe.whitelist()
@standard_api()  # Application statistics - read-only
def get_application_stats():
    """Get statistics for membership applications"""
    # Check permissions
    if not any(role in frappe.get_roles() for role in Roles.ADMIN_ROLES):
        frappe.throw(_("Insufficient permissions"))

    # Applications are Membership Application Submissions, not Members (#1765). Admin-only (above), so
    # these counts are unscoped on purpose; a board member's lists go through the permission query.
    submission = "Membership Application Submission"
    stats = {}

    status_counts = frappe.db.sql(
        "SELECT status, COUNT(*) AS count FROM `tabMembership Application Submission` GROUP BY status",
        as_dict=True,
    )
    stats["by_status"] = {row.status: row.count for row in status_counts}

    stats["last_30_days"] = frappe.db.count(submission, {"confirmed_on": [">=", add_days(today(), -30)]})

    # Average days from confirmation to decision, over applications that were approved.
    avg_time = frappe.db.sql(
        """
        SELECT AVG(TIMESTAMPDIFF(DAY, confirmed_on, review_date)) AS avg_days
        FROM `tabMembership Application Submission`
        WHERE status = 'Approved' AND review_date IS NOT NULL AND confirmed_on IS NOT NULL
    """,
        as_dict=True,
    )
    stats["avg_processing_days"] = round(avg_time[0].avg_days or 0, 1)

    stats["overdue_count"] = frappe.db.count(
        submission, {"status": "Pending Review", "confirmed_on": ["<", add_days(today(), -14)]}
    )

    # Pending Review applications by chapter ("Unassigned" is a NULL chapter)
    stats["by_chapter"] = frappe.db.sql(
        """
        SELECT chapter AS current_chapter_display, COUNT(*) AS count
        FROM `tabMembership Application Submission`
        WHERE status = 'Pending Review'
        GROUP BY chapter
        ORDER BY count DESC
        LIMIT 10
    """,
        as_dict=True,
    )

    return stats
