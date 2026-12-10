"""
Authentication and Session Management Hooks

This module provides comprehensive authentication and session management capabilities
for the Verenigingen association management system. It handles user-specific routing,
role-based access control, member portal redirections, and security enforcement
to ensure proper user experience and system security.

Key Features:
- Intelligent session routing based on user roles and member status
- Member portal integration with automatic redirection
- Role-based access control with security enforcement
- Volunteer and chapter management integration
- System security with restricted area protection
- API endpoints for programmatic authentication management

Business Context:
The association operates a multi-tier user system with distinct access patterns:
- Members: Access to member portal with dues, donations, and personal information
- Volunteers: Access to volunteer tools and chapter management features
- Administrators: Full system access for operational management
- System Users: Backend access for technical operations

Architecture:
This module integrates with:
- Frappe's authentication and session management framework
- Member DocType for member identification and validation
- Volunteer DocType for volunteer access management
- Role management system for permission enforcement
- Portal systems for user experience customization
- Security monitoring for access control enforcement

Authentication Flow:
1. Session Creation:
   - Identify user type (member, volunteer, administrator)
   - Determine appropriate home page and portal access
   - Set session-specific configurations and permissions
   - Log authentication events for audit purposes

2. Access Control:
   - Validate role-based permissions for system areas
   - Enforce member portal restrictions for non-system users
   - Redirect unauthorized access attempts appropriately
   - Maintain security audit trails

3. User Experience:
   - Customize home page based on user role and context
   - Provide seamless navigation between system areas
   - Support programmatic redirection and routing
   - Ensure consistent user interface experience

Security Features:
- Prevents unauthorized access to administrative areas
- Enforces member portal boundaries for security
- Logs authentication events for audit compliance
- Validates user permissions before system access
- Protects sensitive administrative functions

Integration Points:
- Member management for portal access validation
- Volunteer systems for specialized tool access
- Chapter management for regional administration
- Role management for permission enforcement
- Portal systems for customized user experience

Author: Development Team
Date: 2025-08-02
Version: 1.0
"""

import frappe
from frappe import _

from verenigingen.utils.constants import Roles
from verenigingen.utils.member_utils import (
    get_member_name_for_board_access,
    get_volunteer_name_for_user,
)
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

# REMOVED: validate_session_before_request function (August 21, 2025)
#
# This function was causing "User None is disabled" errors because it interfered
# with Frappe's core session initialization process. The function attempted to
# validate and "fix" sessions by checking if frappe.session.user was None and
# setting it to "Guest", but this created a race condition where normal session
# initialization was interrupted.
#
# PROPER ALTERNATIVES:
# - Session cleanup: Use utils/session_cleanup.py background jobs
# - Role checking: Use frappe.get_roles() directly, after validating the user
# - Portal redirect: member_portal_redirect.js + get_member_home_page()


def has_member_role(user):
    """Check if user has Member role"""
    try:
        # CRITICAL: Validate user before checking roles
        if not user or not isinstance(user, str) or user in ["", "None", "Guest"]:
            return False

        user_roles = frappe.get_roles(user)
        # Members hold the "Verenigingen Member" role; the bare "Member" role
        # does not exist on this site (phantom role), so checking it never matched.
        return Roles.VERENIGINGEN_MEMBER in user_roles
    except Exception as e:
        frappe.logger().error(f"Error checking member role for user {repr(user)}: {str(e)}")
        return False


def has_volunteer_role(user):
    """Check if user has Volunteer-related roles"""
    try:
        # CRITICAL: Validate user before checking roles
        if not user or not isinstance(user, str) or user in ["", "None", "Guest"]:
            return False

        user_roles = frappe.get_roles(user)
        volunteer_roles = [
            Roles.VOLUNTEER,
            Roles.CHAPTER_BOARD_MEMBER,
        ]
        return any(role in user_roles for role in volunteer_roles)
    except Exception as e:
        frappe.logger().error(f"Error checking volunteer role for user {repr(user)}: {str(e)}")
        return False


def get_default_home_page(user=None):
    """
    Get the default home page for a user
    This can be called from other parts of the application

    A falsy or invalid ``user`` (None, "", "None", non-string) is treated as
    "no valid user" and routed to the public landing page rather than silently
    falling back to the current session user, which could leak a privileged
    home page to an unauthenticated context.
    """
    # CRITICAL: Validate user parameter before any fallback
    if not user or not isinstance(user, str) or user in ["", "None"]:
        return "/web"

    if user == "Guest":
        return "/web"

    # Check if user is a member: Member.user link ONLY (#1936, #2207)
    try:
        member_record = get_member_name_for_board_access(user)
    except NON_RESUMABLE_DB_ERRORS:
        # A lock error is not "no Member": answering from the role checks would route a linked
        # user without the role to /app on a transient failure (#4136, #958).
        raise
    except Exception as e:
        frappe.log_error(
            title="Home page: Member lookup failed",
            message=f"Error getting member record for user {repr(user)}: {str(e)}",
        )
        member_record = None

    # A Member-role user without a linked Member still goes to the portal: the portal pages
    # render the "not linked to a membership" banner for them (#2207).
    if member_record or has_member_role(user):
        return "/member_portal"

    # Check if user is a volunteer
    try:
        volunteer_record = get_volunteer_name_for_user(user)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.log_error(
            title="Home page: Volunteer lookup failed",
            message=f"Error getting volunteer record for user {repr(user)}: {str(e)}",
        )
        volunteer_record = None

    if volunteer_record or has_volunteer_role(user):
        # Could return volunteer-specific dashboard
        return "/member_portal"  # For now, use member portal

    # Default for system users
    return "/app"


@frappe.whitelist(methods=["POST"])
def get_member_home_page():
    """
    API method to get the home page for the current user
    Can be called from JavaScript to programmatically redirect

    Deliberately NOT behind @self_service_api (#2207): it only picks a route and
    returns no member data, and the strict self-service gate refuses a logged-in
    user with no linked Member with a 403, which the browser showed as an error
    dialog. Guest is refused over HTTP by Frappe's whitelist gate (no allow_guest); the
    check below only guards direct Python calls.
    """
    user = frappe.session.user
    if not user or user == "Guest":
        frappe.throw(_("Please log in"), frappe.PermissionError)
    return get_default_home_page(user)


def on_logout(login_manager):
    """
    Hook called when user logs out
    Can be used for cleanup or redirect logic
    """
    try:
        # Clear any member-specific session data if needed
        # For now, just use default logout behavior
        pass
    except Exception as e:
        frappe.logger().error(f"Error in logout hook: {str(e)}")


def has_system_access(user):
    """Check if user has roles that grant system access"""
    try:
        # CRITICAL: Validate user before checking roles (prevents security bypass)
        if not user or not isinstance(user, str) or user in ["", "None", "Guest"]:
            return False

        user_roles = frappe.get_roles(user)
        system_roles = [
            Roles.SYSTEM_MANAGER,
            Roles.VERENIGINGEN_ADMIN,
            Roles.VERENIGINGEN_STAFF,
            "Verenigingen Governance Auditor",
        ]
        return any(role in user_roles for role in system_roles)
    except Exception as e:
        frappe.logger().error(f"Error checking system access for user {repr(user)}: {str(e)}")
        return False
