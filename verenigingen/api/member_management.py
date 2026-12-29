"""
Member management API endpoints with optimized performance and error handling
"""

from typing import Any, Dict, List, Optional

import frappe

from verenigingen.utils.constants import Roles
from verenigingen.utils.error_handling import (
    PermissionError,
    ValidationError,
    handle_api_error,
    log_error,
    validate_required_fields,
)
from verenigingen.utils.operation_result import OperationResult
from verenigingen.utils.performance_utils import QueryOptimizer, performance_monitor

# Import comprehensive security framework
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    critical_api,
    high_security_api,
    standard_api,
)
from verenigingen.utils.security.enhanced_validation import validate_with_schema
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS


@frappe.whitelist()
@critical_api(operation_type=OperationType.MEMBER_DATA)
@validate_with_schema("member_data")
@handle_api_error
@performance_monitor(threshold_ms=500)
def assign_member_to_chapter(member_name: str, chapter_name: str) -> OperationResult[Dict[str, Any]]:
    """Assign a member to a specific chapter using centralized manager"""
    return _assign_one_member_to_chapter(member_name, chapter_name)


# The body, without the security stack: bulk_assign_members_to_chapters calls this once per assignment
# (under handle_api_error, so one failing item still becomes a failed result), so a bulk call ticks its
# own rate-limit bucket once instead of N more of the endpoint's (#2280).
def _assign_one_member_to_chapter(member_name: str, chapter_name: str) -> OperationResult[Dict[str, Any]]:
    # Validate inputs using standardized validation
    validate_required_fields(
        {"member_name": member_name, "chapter_name": chapter_name}, ["member_name", "chapter_name"]
    )

    # Check permissions
    if not can_assign_member_to_chapter(member_name, chapter_name):
        raise PermissionError("You don't have permission to assign members to this chapter")

    # Use centralized chapter membership manager for proper history tracking
    from verenigingen.services.chapter.chapter_membership_manager import ChapterMembershipManager

    result = ChapterMembershipManager.assign_member_to_chapter(
        member_id=member_name,
        chapter_name=chapter_name,
        reason="Assigned via admin interface",
        assigned_by=frappe.session.user,
    )

    # Adapt result format for backward compatibility
    if result.get("success"):
        return OperationResult.ok(
            {"new_chapter": chapter_name},
            message=f"Member {member_name} has been assigned to {chapter_name}",
        )

    # Re-assigning a member who is already in the target chapter is an
    # idempotent no-op, not a hard error. The membership manager signals this
    # via action == "already_exists"; surface it as success so callers can
    # safely retry an assignment.
    if result.get("action") == "already_exists":
        return OperationResult.ok(
            {"new_chapter": chapter_name},
            message=result.get("message")
            or frappe._("Member is already assigned to {0}").format(chapter_name),
        )

    # Convert any other error result to ValidationError. The manager may report
    # the failure under "error" or, for non-exception outcomes, under "message".
    error_msg = result.get("error") or result.get("message") or "Unknown error occurred"
    raise ValidationError(error_msg)


@performance_monitor(threshold_ms=200)
def can_assign_member_to_chapter(member_name, chapter_name):
    """Check if current user can assign a member to a specific chapter - optimized version"""
    user = frappe.session.user

    # System managers and Association/Membership managers can assign anyone
    if any(role in frappe.get_roles(user) for role in Roles.ADMIN_ROLES):
        return True

    # Get user's member record
    user_member = frappe.db.get_value("Member", {"user": user}, "name")
    if not user_member:
        return False

    # Optimized permission check using single query with JOINs
    try:
        # Single query to check all board positions and roles
        board_permissions = frappe.db.sql(
            """
            SELECT cr.permissions_level
            FROM `tabChapter Board Member` cbm
            JOIN `tabVolunteer` v ON cbm.volunteer = v.name
            JOIN `tabChapter Role` cr ON cbm.chapter_role = cr.name
            WHERE v.member = %s
            AND cbm.parent = %s
            AND cbm.is_active = 1
            AND cr.is_active = 1
            AND cr.permissions_level = 'Admin'
        """,
            [user_member, chapter_name],
            as_dict=True,
        )

        if board_permissions:
            return True

        # Check national board access with optimized query
        settings = frappe.get_single("Verenigingen Settings")
        if hasattr(settings, "national_board_chapter") and settings.national_board_chapter:
            national_permissions = frappe.db.sql(
                """
                SELECT cr.permissions_level
                FROM `tabChapter Board Member` cbm
                JOIN `tabVolunteer` v ON cbm.volunteer = v.name
                JOIN `tabChapter Role` cr ON cbm.chapter_role = cr.name
                WHERE v.member = %s
                AND cbm.parent = %s
                AND cbm.is_active = 1
                AND cr.is_active = 1
                AND cr.permissions_level = 'Admin'
            """,
                [user_member, settings.national_board_chapter],
                as_dict=True,
            )

            if national_permissions:
                return True

        return False

    except Exception as e:
        log_error(
            e,
            context={"user": user, "member_name": member_name, "chapter_name": chapter_name},
            module="verenigingen.api.member_management",
        )
        return False

    return False


@frappe.whitelist()
@handle_api_error
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def get_members_without_chapter(**kwargs) -> OperationResult[Dict[str, Any]]:
    """Get list of members without chapter assignment"""
    try:
        # Check permissions
        if not can_view_members_without_chapter():
            return OperationResult.fail("You don't have permission to view this data")

        # Get members who are not in any Chapter Member records
        members_with_chapters = frappe.get_all(
            "Chapter Member", filters={"enabled": 1}, fields=["member"], distinct=True
        )

        excluded_members = [m.member for m in members_with_chapters]

        # Get members without chapter
        member_filters = {}
        if excluded_members:
            member_filters["name"] = ["not in", excluded_members]

        # Pagination support
        limit = frappe.utils.cint(kwargs.get("limit", 100))
        offset = frappe.utils.cint(kwargs.get("offset", 0))
        if limit > 1000:
            limit = 1000  # Max limit for performance

        members = frappe.get_all(
            "Member",
            filters=member_filters,
            fields=["name", "full_name", "email", "status", "creation"],
            order_by="creation desc",
            limit=limit,
            start=offset,
        )

        return OperationResult.ok({"members": members, "count": len(members)})

    # #505: this catch-all sits BELOW @handle_api_error, so its own guard (#481/#504)
    # never sees a 1205/1213 raised in here -- it is caught and returned as an
    # OperationResult one frame below the decorator. Re-raise unconditionally and let
    # @handle_api_error's own NON_RESUMABLE_DB_ERRORS clause log and propagate it.
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.log_error(f"Error getting members without chapter: {str(e)}", "Members Without Chapter Error")
        return OperationResult.fail(f"Failed to get members: {str(e)}")


def can_view_members_without_chapter():
    """Check if current user can view members without chapter"""
    user = frappe.session.user

    # System managers and Association/Membership managers can view
    if any(role in frappe.get_roles(user) for role in Roles.ADMIN_ROLES):
        return True

    # Chapter board members with admin/membership permissions can view
    user_member = frappe.db.get_value("Member", {"user": user}, "name")
    if not user_member:
        return False

    try:
        volunteer_names = frappe.get_all("Volunteer", filters={"member": user_member}, pluck="name")
        if not volunteer_names:
            return False

        # One query per table instead of one Chapter Role get_doc per board seat (#2909)
        board_roles = frappe.get_all(
            "Chapter Board Member",
            filters={"volunteer": ["in", volunteer_names], "is_active": 1},
            pluck="chapter_role",
        )
        board_roles = [role for role in set(board_roles) if role]
        if board_roles:
            return bool(
                frappe.db.exists("Chapter Role", {"name": ["in", board_roles], "permissions_level": "Admin"})
            )
    except Exception:
        pass

    return False


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def bulk_assign_members_to_chapters(assignments) -> OperationResult[Dict[str, Any]]:
    """Bulk assign multiple members to chapters

    Args:
        assignments: List of dicts with member_name and chapter_name
    """
    try:
        if not assignments:
            return OperationResult.fail("No assignments provided")

        results = []
        success_count = 0
        error_count = 0

        for assignment in assignments:
            member_name = assignment.get("member_name")
            chapter_name = assignment.get("chapter_name")

            result = handle_api_error(_assign_one_member_to_chapter)(member_name, chapter_name)
            # Handle OperationResult from assign_member_to_chapter
            result_dict = (
                result.to_dict(scrub_sensitive=True) if isinstance(result, OperationResult) else result
            )
            results.append({"member_name": member_name, "chapter_name": chapter_name, "result": result_dict})

            if isinstance(result, OperationResult):
                if result.success:
                    success_count += 1
                else:
                    error_count += 1
            elif result.get("success"):
                success_count += 1
            else:
                error_count += 1

        return OperationResult.ok(
            {
                "results": results,
                "success_count": success_count,
                "error_count": error_count,
            },
            message=f"Processed {len(assignments)} assignments: {success_count} successful, {error_count} failed",
        )

    # #506: assign_member_to_chapter re-raises a 1205/1213 (#504). Keep going and the
    # remaining members run on a transaction the server may have discarded, and the
    # summary would count the earlier ones as done. As in bulk_suspend_members (#475):
    # stop the loop, roll back (this frame owns the unit of work; a plain rollback, not a
    # savepoint one, so it cannot mask the error), log, re-raise. No partial result is
    # reported -- after a 1213 it would be fiction.
    except NON_RESUMABLE_DB_ERRORS:
        frappe.db.rollback()
        frappe.log_error(
            title="Bulk Assignment Error",
            message=f"Non-resumable DB error in bulk_assign_members_to_chapters\n{frappe.get_traceback()}",
        )
        raise
    except Exception as e:
        frappe.log_error(f"Error in bulk assignment: {str(e)}", "Bulk Assignment Error")
        return OperationResult.fail(f"Failed to process bulk assignments: {str(e)}")


def _sanitize_member_filters(filters):
    """Validate and sanitize member list filters.

    Accepts a dict or JSON string. Applies a whitelist of allowed filter keys
    to prevent unauthorized field access. Returns a sanitized filter dict.
    """
    if not isinstance(filters, dict):
        try:
            from verenigingen.utils.validation.api_validators import parse_json_filters

            filters = parse_json_filters(filters) or {}
        except Exception as e:
            frappe.log_error(f"Invalid filters JSON: {filters} - Error: {str(e)}", "Member List API")
            filters = {}

    if isinstance(filters, dict):
        allowed_filters = {"status", "member_since", "current_membership_type"}
        return {k: v for k, v in filters.items() if k in allowed_filters}

    return {}


def _enrich_members_with_chapters(members, chapter_relationships, chapter_info):
    """Enrich each member dict with chapter data from pre-fetched maps.

    Returns list of member dicts with added 'chapters' and 'primary_chapter' keys.
    """
    enriched_members = []
    for member in members:
        member_name = member["name"]

        member_chapters = []
        if member_name in chapter_relationships:
            for rel in chapter_relationships[member_name]:
                chapter_name = rel.get("parent")
                if chapter_name and chapter_name in chapter_info:
                    chapter_data = chapter_info[chapter_name]
                    member_chapters.append(
                        {
                            "chapter_name": chapter_name,
                            "region": chapter_data["region"],
                            "status": rel.get("status", "Active"),
                            "join_date": rel.get("chapter_join_date"),
                        }
                    )

        member["chapters"] = member_chapters
        member["primary_chapter"] = member_chapters[0] if member_chapters else None
        enriched_members.append(member)

    return enriched_members


@frappe.whitelist()
@standard_api(operation_type=OperationType.MEMBER_DATA)
@performance_monitor(threshold_ms=1000)
def get_members_with_chapter_info(
    filters: dict | str | None = None, limit=50
) -> OperationResult[Dict[str, Any]]:
    """
    Get member list with chapter relationships using optimized queries (N+1 prevention)

    Security-first approach: permission filtering happens before data fetching

    Args:
        filters: Optional dict with status, chapter_name, etc.
        limit: Maximum members to return (default 50)

    Returns:
        OperationResult with members list and metadata
    """
    if limit is None or limit > 500:
        limit = 50  # Security: prevent large data dumps

    base_filters = {"docstatus": ["<", 2]}
    if filters:
        base_filters.update(_sanitize_member_filters(filters))

    # get_list, not get_all: only the members this caller may read (permissions.py), #965.
    members = frappe.get_list(
        "Member",
        filters=base_filters,
        fields=["name", "full_name", "email", "status", "member_since", "current_membership_type", "age"],
        limit=limit,
        order_by="full_name asc",
    )

    if not members:
        return OperationResult.ok({"members": [], "total_count": 0})

    member_names = [m["name"] for m in members]

    # Batch get chapter relationships (single query - prevents N+1)
    chapter_relationships = QueryOptimizer.bulk_get_linked_docs(
        doctype="Chapter Member",
        parent_field="member",
        parent_names=member_names,
        fields=["member", "parent", "enabled", "chapter_join_date", "status"],
        filters={"enabled": 1},
    )

    # Batch get chapter info (single query)
    all_chapter_names = set()
    for relationships in chapter_relationships.values():
        for rel in relationships:
            if rel.get("parent"):
                all_chapter_names.add(rel["parent"])

    chapter_info = {}
    if all_chapter_names:
        chapters = frappe.get_all(
            "Chapter", filters={"name": ["in", list(all_chapter_names)]}, fields=["name", "region"]
        )
        chapter_info = {ch["name"]: ch for ch in chapters}

    enriched_members = _enrich_members_with_chapters(members, chapter_relationships, chapter_info)

    return OperationResult.ok(
        {
            "members": enriched_members,
            "total_count": len(enriched_members),
            "query_optimization": {
                "queries_used": 3,
                "n_plus_1_prevented": True,
                "members_processed": len(members),
            },
        }
    )


def add_member_to_chapter_roster(member_name, new_chapter):
    """Add member to chapter's member roster using centralized manager"""
    try:
        if new_chapter:
            # Use centralized chapter membership manager for proper history tracking
            from verenigingen.services.chapter.chapter_membership_manager import ChapterMembershipManager

            result = ChapterMembershipManager.assign_member_to_chapter(
                member_id=member_name,
                chapter_name=new_chapter,
                reason="Administrative assignment",
                assigned_by=frappe.session.user,
            )

            if not result.get("success"):
                frappe.log_error(
                    title="Chapter Roster Update Error",
                    message=f"Failed to add member {member_name} to chapter {new_chapter}: "
                    f"{result.get('error') or result.get('message')}",
                )

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.log_error(f"Error updating chapter roster: {str(e)}", "Chapter Roster Update Error")


@frappe.whitelist()
@standard_api(operation_type=OperationType.UTILITY)
def get_mt940_import_url() -> OperationResult[str]:
    """Get URL for MT940 import page"""
    return OperationResult.ok("/mt940_import")


@frappe.whitelist()
@standard_api(operation_type=OperationType.MEMBER_DATA)
@handle_api_error
@performance_monitor(threshold_ms=1000)
def get_chapter_member_emails(chapter_name: str) -> OperationResult[Dict[str, Any]]:
    """
    Get email addresses of all members in a specific chapter.

    Args:
        chapter_name (str): Name of the chapter

    Returns:
        OperationResult: List of member emails and metadata
    """
    # Validate input
    validate_required_fields({"chapter_name": chapter_name}, ["chapter_name"])

    # Check permissions - user must be able to approve members or be admin
    if not can_approve_members():
        raise PermissionError("You do not have permission to access member email lists")

    # Validate chapter exists
    if not frappe.db.exists("Chapter", chapter_name):
        raise ValidationError(f"Chapter '{chapter_name}' does not exist")

    # Get chapter members through Chapter Member relationship
    chapter_members = frappe.get_all(
        "Chapter Member",
        filters={
            "parent": chapter_name,
            "enabled": 1,
            "status": ["in", ["Active", "Pending"]],
        },
        fields=["member"],
    )

    # Get member details for active chapter members
    member_names = [cm.member for cm in chapter_members]
    members = frappe.get_all(
        "Member",
        filters={
            "name": ["in", member_names],
            "membership_status": ["in", ["Active", "Pending"]],
            "email": ["is", "set"],  # Only members with email addresses
        },
        fields=["name", "full_name", "email", "membership_status", "member_since"],
        order_by="full_name",
    )

    # Filter out invalid emails and prepare email list
    valid_emails = []
    member_details = []

    for member in members:
        if member.email and "@" in member.email:
            valid_emails.append(member.email)
            member_details.append(
                {
                    "name": member.name,
                    "full_name": member.full_name,
                    "email": member.email,
                    "status": member.membership_status,
                    "member_since": member.member_since,
                }
            )

    # Get chapter information
    chapter = frappe.get_doc("Chapter", chapter_name)

    return OperationResult.ok(
        {
            "chapter": {"name": chapter_name, "chapter_name": chapter.name, "region": chapter.region},
            "emails": valid_emails,
            "members": member_details,
            "total_members": len(member_details),
            "email_list": ", ".join(valid_emails),  # Convenient for copy-paste
        }
    )


def can_approve_members():
    """Check if current user can approve members (has required roles)"""
    user_roles = frappe.get_roles(frappe.session.user)
    required_roles = [Roles.SYSTEM_MANAGER, Roles.VERENIGINGEN_ADMIN, Roles.CHAPTER_ADMIN, "Board Member"]

    return any(role in user_roles for role in required_roles)
