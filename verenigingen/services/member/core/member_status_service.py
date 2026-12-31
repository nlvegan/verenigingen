"""
Member Status Service - Centralized member status management.

This service owns member status reads/writes. Originally extracted from
member.py; T4.1 absorbed is_application_member from the retired
MemberLifecycleService here, making this the single source of truth for
status-related queries.

Functions:
    - is_application_member(): Was the member created via the application flow?
    - set_member_application_status_defaults(): Set application status defaults
    - sync_member_status_fields(): Synchronize status fields
    - update_member_membership_status(): Update membership status based on active memberships
"""

import logging

import frappe

from verenigingen.services.billing.billing_period_calculator import membership_type_has_no_dues_schedule

# Import member utils for active membership lookup
from verenigingen.utils.member_utils import get_active_membership_for_member
from verenigingen.utils.operation_result import OperationResult
from verenigingen.utils.service_error_handler import handle_service_error, safe_import
from verenigingen.utils.status_transition_guard import MEMBER_CSV_IMPORT, in_server_context

logger = logging.getLogger(__name__)


def set_member_application_status_defaults(member_doc) -> OperationResult[str]:
    """Set appropriate defaults for application_status based on member type.

    Extracted from member.py without modification. Implements logic directly
    to avoid circular import issues.

    Args:
        member_doc: Member document instance to update

    Returns:
        OperationResult[str]: OperationResult with application_status on success
    """
    try:
        # Skip application_status setting during CSV import
        # CSV imported members are backend-created, not application-created
        if in_server_context(MEMBER_CSV_IMPORT, member_doc.name):
            current_status = getattr(member_doc, "application_status", None)
            return OperationResult.ok(current_status, skipped=True)

        # Set default application_status if not set
        if not getattr(member_doc, "application_status", ""):
            # Check if this is a new application or existing member
            if not member_doc.name or member_doc.is_new():
                member_doc.application_status = "Pending"
            else:
                # Existing member without application status - assume approved
                member_doc.application_status = "Approved"

        return OperationResult.ok(member_doc.application_status)

    except Exception as e:
        handle_service_error(
            e,
            "MemberStatusService",
            "Set application status defaults",
            {"member": getattr(member_doc, "name", "Unknown")},
            raise_error=False,
        )
        return OperationResult.fail(f"Failed to set application status defaults: {str(e)}")


def sync_member_status_fields(member_doc) -> OperationResult[dict]:
    """Ensure status and application_status fields are synchronized.

    Extracted from member.py without modification. Implements logic directly
    to avoid circular import issues.

    Args:
        member_doc: Member document instance to synchronize

    Returns:
        OperationResult[dict]: OperationResult with status fields on success
    """
    try:
        # Ensure application_status is set
        app_status_result = set_member_application_status_defaults(member_doc)
        if not app_status_result.success:
            return app_status_result.chain("Failed to set application status")

        # Update membership status based on current memberships
        update_member_membership_status(member_doc)

        status_data = {
            "status": member_doc.status,
            "application_status": member_doc.application_status,
            "membership_status": member_doc.membership_status,
        }

        return OperationResult.ok(status_data)

    except Exception as e:
        handle_service_error(
            e,
            "MemberStatusService",
            "Sync status fields",
            {"member": getattr(member_doc, "name", "Unknown")},
            raise_error=False,
        )
        return OperationResult.fail(f"Failed to sync status fields: {str(e)}")


def update_member_membership_status(member_doc):
    """Update member's membership_status field based on active memberships.

    Extracted from member.py without modification. Implements the logic directly
    to avoid circular import issues with member_lifecycle_service.

    Args:
        member_doc: Member document instance to update

    Returns:
        str or None: Updated membership status or None if error occurred
    """
    try:
        from frappe.utils import getdate, today

        # Check for any submitted membership (active or expired)
        memberships = frappe.get_all(
            "Membership",
            filters={"member": member_doc.name, "docstatus": 1},  # Submitted memberships
            fields=["name", "membership_type", "status", "renewal_date", "start_date"],
            order_by="renewal_date desc",
        )
        # The renewal date of a Lifetime membership says nothing about a cancelled one (#5033)
        dated = [
            m
            for m in memberships
            if m.status != "Cancelled" or not membership_type_has_no_dues_schedule(m.membership_type)
        ]

        if memberships and not dated:
            membership_status = "Expired"
        elif memberships:
            membership = dated[0]
            # Check if membership is actually active or expired
            renewal_date = getdate(membership.get("renewal_date", today()))
            if renewal_date >= getdate(today()):
                membership_status = "Active"
            else:
                membership_status = "Expired"
        else:
            # No submitted membership found
            membership_status = "Lapsed"

        # Update the member document (but don't save - let caller handle save)
        member_doc.membership_status = membership_status

        return membership_status

    except Exception as e:
        handle_service_error(
            e,
            "MemberStatusService",
            "Update membership status",
            {"member": getattr(member_doc, "name", "Unknown")},
            raise_error=False,
        )
        return None


def is_application_member(member_doc) -> bool:
    """Check whether a member was created through the application process.

    A member is an "application member" iff they carry an application_id.
    Moved here from MemberLifecycleService in T4.1; the lifecycle service
    has been retired and this is the only one of its methods that survived.
    """
    return bool(getattr(member_doc, "application_id", None))


def get_member_status_color(status):
    """Get Bootstrap color class for member status display.

    Args:
        status (str): Member status to get color for

    Returns:
        str: Bootstrap color class
    """
    # Simple status color mapping without lifecycle service dependency
    status_colors = {
        "Active": "success",
        "Expired": "warning",
        "Lapsed": "secondary",
        "Pending": "info",
        "Suspended": "warning",
        "Quit": "danger",
        "Rejected": "danger",
    }
    return status_colors.get(status, "secondary")


def get_member_status_summary(member_doc):
    """Get a summary of member's current status information.

    Args:
        member_doc: Member document instance

    Returns:
        dict: Status summary with all relevant status fields
    """
    return {
        "member_name": member_doc.name,
        "full_name": getattr(member_doc, "full_name", ""),
        "status": getattr(member_doc, "status", ""),
        "application_status": getattr(member_doc, "application_status", ""),
        "membership_status": getattr(member_doc, "membership_status", ""),
        "is_application": bool(getattr(member_doc, "application_status", "")),
        "status_color": get_member_status_color(getattr(member_doc, "status", "")),
    }
