"""
Verenigingen Permissions and Access Control System
==================================================

Comprehensive permission management system for the Verenigingen association
management platform. This module implements role-based access control,
hierarchical permissions, and member-specific access restrictions to ensure
data security and proper authorization throughout the system.

Primary Purpose:
    Provides granular access control for member data, financial information,
    administrative functions, and organizational hierarchy management. Implements
    security policies that respect member privacy while enabling necessary
    operational access for board members, administrators, and staff.

Key Features:
    * Member-based permission hierarchies with chapter and team-level access
    * Financial information access control with configurable privacy levels
    * Board member and administrative override capabilities
    * Dynamic permission queries for efficient database-level filtering
    * Team and volunteer management access control
    * Address and contact information privacy protection

Permission Hierarchies:
    1. **System Level**: System Managers and Verenigingen Administrators
    2. **Organization Level**: Verenigingen Staffs and operational staff
    3. **Chapter Level**: Chapter Board Members and local administrators
    4. **Team Level**: Team Leaders and volunteer coordinators
    5. **Member Level**: Individual member self-access and privacy controls

Business Rules:
    * Members can access their own data with full visibility
    * Board members can access members within their chapters with restrictions
    * Financial information access is governed by member privacy preferences
    * Administrative functions require appropriate role-based permissions
    * Termination and sensitive operations require elevated access levels

Security Framework:
    * SQL injection prevention through proper parameter escaping
    * Permission caching for performance optimization
    * Audit trail integration for sensitive operations
    * Multi-level validation for critical functions
    * Graceful fallback to standard Frappe permissions when appropriate

Integration Points:
    * Frappe Framework permission system for baseline security
    * Member DocType for personal data and privacy preferences
    * Chapter and Team DocTypes for organizational hierarchy
    * Volunteer management system for role-based access
    * Financial data access control for billing and payment information

Technical Implementation:
    Implements both document-level permissions (has_*_permission functions)
    and query-level filtering (get_*_permission_query functions) to ensure
    comprehensive access control at both application and database levels.
"""

import time

import frappe
from frappe.utils import cint

from verenigingen.utils.board_seat import ACTIVE_ROLE_SEAT_JOIN, get_seats_with_active_role
from verenigingen.utils.constants import Roles
from verenigingen.utils.member_utils import (
    get_member_name_for_board_access,
    get_member_name_for_user,
    get_volunteer_for_member,
    member_solely_holds_customer,
)
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    development_only_api,
    high_security_api,
)
from verenigingen.utils.validation_utilities import DocumentExistenceValidator

# Permission Caching System
# =========================


_SEAT_CACHE_KEY = "verenigingen_board_seat_lookups"


def _request_memo(kind, user, compute):
    """Memoise a seat lookup for the current request only.

    This used to be a process-wide ``lru_cache`` keyed by (user, 5-minute bucket): no site in
    the key, and invalidated only inside the process that happened to save the row, so a
    revoked seat kept reading for up to 5 minutes and one worker could answer site Y with
    site X's seats (#1873). ``frappe.local`` is per request/job and per site, and Frappe
    resets it on every ``frappe.init``. The query is one 3-table join, so one query per
    user per request is enough.
    """
    memo = frappe.local.cache.setdefault(_SEAT_CACHE_KEY, {})
    key = (kind, user)
    if key not in memo:
        memo[key] = compute(user)
    return list(memo[key])


def get_user_chapter_memberships_cached(user, cache_key=None):
    """User's chapter memberships, memoised for the current request (see _request_memo)

    Args:
        user: User email/ID
        cache_key: Ignored; kept so existing callers keep working

    Returns:
        List of chapter names where user is a board member
    """
    if not user:
        return []

    return _request_memo("memberships", user, _query_user_chapter_memberships)


def _query_user_chapter_memberships(user):
    # No try/except: a DB error must not read as "no seats" nor be memoised as [] for the
    # rest of the request. It propagates, and the caller fails closed.
    user_chapters = frappe.db.sql(
        f"""
        SELECT DISTINCT cbm.parent as chapter_name
        FROM `tabChapter Board Member` cbm
        JOIN `tabVolunteer` v ON cbm.volunteer = v.name
        JOIN `tabMember` m ON v.member = m.name
        {ACTIVE_ROLE_SEAT_JOIN}
        WHERE m.user = %s AND cbm.is_active = 1
    """,
        (user,),
        as_dict=True,
    )

    return [c.chapter_name for c in user_chapters]


def get_user_treasurer_chapters_cached(user, cache_key=None):
    """User's treasurer positions, memoised for the current request (see _request_memo)

    Args:
        user: User email/ID
        cache_key: Ignored; kept so existing callers keep working

    Returns:
        List of chapter names where user is treasurer
    """
    if not user:
        return []

    return _request_memo("treasurer", user, _query_user_treasurer_chapters)


def _query_user_treasurer_chapters(user):
    # No try/except, for the same reason as _query_user_chapter_memberships.
    treasurer_chapters = frappe.db.sql(
        f"""
        SELECT DISTINCT cbm.parent as chapter_name
        FROM `tabChapter Board Member` cbm
        JOIN `tabVolunteer` v ON cbm.volunteer = v.name
        JOIN `tabMember` m ON v.member = m.name
        {ACTIVE_ROLE_SEAT_JOIN}
        WHERE m.user = %s
        AND cbm.is_active = 1
        AND cr.permissions_level = 'Financial'
    """,
        (user,),
        as_dict=True,
    )

    return [c.chapter_name for c in treasurer_chapters]


# #1596 maintainer rulings (2026-12-02, 2026-12-03): any active board seat may READ the Members
# of its chapter; only an Admin, Financial (treasurer) or Membership seat may WRITE them; Basic
# stays read-only. "Membership" is not an option Chapter Role.permissions_level offers today
# (Basic/Financial/Admin); it is kept so this agrees with
# chapter_security.get_user_manageable_chapters, which names the same pair.
_MEMBER_WRITE_SEAT_LEVELS = ("Admin", "Financial", "Membership")
_MEMBER_READ_PTYPES = frozenset({"read", "select", "print", "email", "export", "report"})


def get_user_member_write_chapters_cached(user):
    """Chapters where `user` holds an active seat that may WRITE Member records (#1596)."""
    if not user:
        return []

    return _request_memo("member_write", user, _query_user_member_write_chapters)


def _query_user_member_write_chapters(user):
    # No try/except, for the same reason as _query_user_chapter_memberships.
    rows = frappe.db.sql(
        """
        SELECT DISTINCT cbm.parent as chapter_name
        FROM `tabChapter Board Member` cbm
        JOIN `tabVolunteer` v ON cbm.volunteer = v.name
        JOIN `tabMember` m ON v.member = m.name
        JOIN `tabChapter Role` cr ON cbm.chapter_role = cr.name
        WHERE m.user = %s
        AND cbm.is_active = 1
        AND cr.is_active = 1
        AND cr.permissions_level IN %s
    """,
        (user, _MEMBER_WRITE_SEAT_LEVELS),
        as_dict=True,
    )

    return [r.chapter_name for r in rows]


def invalidate_board_seat_memo():
    """Drop only this request's seat lookups. Call wherever a board seat is written,
    including Chapter saves, which write the rows without running their own hooks."""
    frappe.local.cache.pop(_SEAT_CACHE_KEY, None)


def clear_permission_cache():
    """Clear permission caches - call when roles/memberships change"""
    try:
        invalidate_board_seat_memo()

        # Clear Frappe's internal cache as well
        if hasattr(frappe.local, "cache"):
            frappe.local.cache = {}

    except Exception as e:
        frappe.log_error(f"Error clearing permission cache: {e}")


def get_cache_key():
    """Generate cache invalidation key based on current time (5 minute intervals)"""
    return int(time.time() // 300)  # 5-minute cache intervals


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def can_terminate_member_api(member_name: str):
    """Whitelisted API wrapper for can_terminate_member"""
    return can_terminate_member(member_name)


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def can_access_termination_functions_api():
    """Whitelisted API wrapper for can_access_termination_functions"""
    return can_access_termination_functions()


@frappe.whitelist()
@development_only_api()
def test_team_member_access(team_name: str | None = None):
    """Test function to verify team member access permissions"""
    user = frappe.session.user

    # Get user's roles
    user_roles = frappe.get_roles(user)

    # Get user's member record
    member = get_member_name_for_user(user)
    if not member:
        return {"error": "No member record found", "user": user, "roles": user_roles}

    # Get user's volunteer record
    volunteer = get_volunteer_for_member(member)
    if not volunteer:
        return {"error": "No volunteer record found", "member": member, "roles": user_roles}

    # Get user's teams
    user_teams = frappe.db.sql(
        """
        SELECT DISTINCT parent, role_type, role
        FROM `tabTeam Member`
        WHERE volunteer = %s AND is_active = 1
    """,
        volunteer,
        as_dict=True,
    )

    result = {
        "user": user,
        "roles": user_roles,
        "member": member,
        "volunteer": volunteer,
        "teams": user_teams,
        "can_access_team": False,
        "portal_url": None,
    }

    if team_name:
        # Check if user can access specific team
        can_access = DocumentExistenceValidator.check_document_exists(
            "Team Member", {"parent": team_name, "volunteer": volunteer, "is_active": 1}
        )
        result["can_access_team"] = bool(can_access)
        result["requested_team"] = team_name

        if can_access:
            result["portal_url"] = f"/team_members?team={team_name}"

    return result


def _check_service_account_permission(user, doctype, permission_type="read"):
    """
    Check if user is a service account with proper DocPerm for the specified DocType.

    Service accounts (webhooks, background jobs) bypass chapter-based filtering
    and defer to standard Frappe DocPerm entries instead.

    Args:
        user: User email
        doctype: DocType name to check permissions for
        permission_type: Permission type (read, write, create, delete, submit, cancel)

    Returns:
        True if service account has permission
        False if service account lacks permission
        None if user is not a service account (caller should continue with normal permission logic)
    """
    user_roles = frappe.get_roles(user)
    service_roles = [Roles.WEBHOOK_USER]

    if not any(role in user_roles for role in service_roles):
        return None  # Not a service account, caller should continue with normal logic

    frappe.logger().debug(f"User {user} is a service account, checking DocPerm for {doctype}")

    perm_type = permission_type or "read"
    docperm_filters = {
        "parent": doctype,
        "role": ["in", service_roles],
        perm_type: 1,
    }
    has_docperm = frappe.db.exists("DocPerm", docperm_filters)

    if has_docperm:
        frappe.logger().debug(f"Service account {user} has DocPerm for {doctype} {perm_type}")
        return True

    frappe.logger().debug(f"Service account {user} lacks DocPerm for {doctype} {perm_type}")
    return False


def _get_board_chapters_for_member(member_name):
    """Return list of chapter names where member is an active board member.

    Queries Chapter Board Member → Volunteer → Member to find chapters
    where the given member holds an active board position.

    Args:
        member_name: Member document name

    Returns:
        List of chapter name strings (empty list on error or no results)
    """
    if not member_name:
        return []

    try:
        rows = frappe.db.sql(
            f"""
            SELECT DISTINCT cbm.parent as chapter_name
            FROM `tabChapter Board Member` cbm
            JOIN `tabVolunteer` v ON cbm.volunteer = v.name
            {ACTIVE_ROLE_SEAT_JOIN}
            WHERE v.member = %s AND cbm.is_active = 1
            """,
            member_name,
            as_dict=True,
        )
        return [r.chapter_name for r in rows]
    except Exception as e:
        frappe.log_error(f"Error getting board chapters for member {member_name}: {e}")
        return []


def _is_member_in_chapters(member_name, chapter_names, include_pending=False):
    """Check if a member has active (or, with include_pending, pending)
    membership in any of the given chapters.

    Args:
        member_name: Member document name to check
        chapter_names: List of chapter names to check against
        include_pending: Also match a Chapter Member row with status='Pending',
            but ONLY when `member_name` is ITSELF an unapproved application
            (Member.application_status == 'Pending'). #1518, still needed after #1765:
            approve_application's materialise_member writes the applicant's Chapter Member
            row with status="Pending" (application_helpers.create_pending_chapter_membership)
            and approval flips it to "Active" at its end, so while the approval core runs
            as the reviewer, an Active-only check here refuses the reviewer's own
            member.save() on their own chapter's applicant. Measured (#1765, task 9): with
            include_pending ignored, TestApproveApplicationBoard.
            test_board_member_approves_own_chapter_application goes from OK to a
            PermissionError. Rejecting touches no Member and no Chapter Member row.

            The extra application_status condition closes an escalation found
            in review of #1518's first fix round: a Chapter Member row can ALSO
            be "Pending" for an already-Active, already-approved member who
            simply requested an ADDITIONAL chapter
            (member_manager.py::request_to_join, reached via
            Chapter.join_chapter / ChapterMembershipManager.join_chapter).
            Matching on the child row's status alone -- with no reference to
            whether member_name is an application at all -- let that
            requested chapter's board read and write the member's entire,
            unrelated record with no expiry. Reproduced on test_site_7:
            an Active member M with a home chapter A requests to join chapter
            B; chapter B's board then got has_permission("Member", "read"/
            "write", doc=M) == True.

            Default False keeps every other caller of this helper (donations,
            addresses, termination requests, volunteers) exactly as strict as
            before -- those doctypes have no equivalent "still pending, not
            yet mine to manage" case, so widening them was not asked for and
            is not done here.

    Returns:
        True if member is an active (or pending-application, if requested)
        member in at least one of the chapters
    """
    if not member_name or not chapter_names:
        return False

    # #1518 review, SIGNIFICANT 2: neither branch checked `enabled` before this
    # fix, unlike chapter_security.py's equivalent SQL (which always has). A
    # disabled (enabled=0) Chapter Member row -- someone the chapter itself
    # has switched off, independent of `status` -- must not grant a board
    # member document-level access any more than an Inactive one does. Added
    # to both branches: it narrows every caller of this helper (Member,
    # Membership, Donor, SEPA Mandate, Donation, Address, Membership
    # Termination Request, Volunteer), not just the include_pending ones, but
    # in the same direction chapter_security.py already enforces, so this
    # brings the two gates back into agreement rather than diverging them
    # further.
    if include_pending:
        result = frappe.db.sql(
            """
            SELECT 1
            FROM `tabChapter Member` cm
            JOIN `tabMember` m ON m.name = cm.member
            WHERE cm.member = %s
              AND cm.parent IN ({})
              AND cm.enabled = 1
              AND (
                  cm.status = 'Active'
                  OR (cm.status = 'Pending' AND m.application_status = 'Pending')
              )
            LIMIT 1
            """.format(
                ",".join(["%s"] * len(chapter_names)),
            ),
            [member_name] + list(chapter_names),
        )
    else:
        result = frappe.db.sql(
            """
            SELECT 1
            FROM `tabChapter Member`
            WHERE member = %s
              AND parent IN ({})
              AND enabled = 1
              AND status = 'Active'
            LIMIT 1
            """.format(
                ",".join(["%s"] * len(chapter_names)),
            ),
            [member_name] + list(chapter_names),
        )
    return bool(result)


def _has_admin_access(user_roles, admin_role_set=None):
    """Check if user has any admin role.

    Centralizes the admin role check pattern used across 13+ permission functions.

    Args:
        user_roles: List of role names for the user (from frappe.get_roles())
        admin_role_set: Specific admin role set to check against.
            Defaults to Roles.ADMIN_ROLES if not provided.

    Returns:
        True if user has at least one admin role
    """
    if admin_role_set is None:
        admin_role_set = Roles.ADMIN_ROLES
    return any(role in user_roles for role in admin_role_set)


def can_view_chapter_roster(chapter, user=None):
    """May ``user`` see who belongs to / applies to ``chapter``? Staff, or a board seat ON that chapter (#965).

    The chapter-keyed twin of ``has_member_permission``'s board rule: any active seat counts, only
    the seats of the chapter asked about. A chapter name that does not exist is simply "not a
    chapter this user sits on", so an unknown and a foreign chapter answer alike.
    """
    user = user or frappe.session.user
    user_roles = frappe.get_roles(user)
    if _has_admin_access(user_roles):
        return True
    if Roles.CHAPTER_BOARD_MEMBER not in user_roles:
        return False
    return chapter in get_user_chapter_memberships_cached(user, get_cache_key())


def _check_chapter_board_access(user, target_member_name, include_pending=False):
    """Check if user has chapter board access to the target member.

    Composite helper: resolves user → member → board chapters, then checks
    whether the target member is in any of those chapters.

    Args:
        user: User email/ID
        target_member_name: Member name of the document being accessed
        include_pending: See ``_is_member_in_chapters`` -- forwarded as-is.

    Returns:
        True if user is a board member of a chapter containing the target member,
        False otherwise
    """
    # #1546 maintainer ruling: board identity is Member.user only -- never
    # get_member_name_for_user's Member.email fallback. Every caller of this
    # helper (Donor, SEPA Mandate, Membership, Donation, Address, Membership
    # Termination Request) uses it purely to decide board access, never
    # own-record access. (#2205: own-record access is now strict too.)
    user_member = get_member_name_for_board_access(user)
    if not user_member:
        frappe.logger().debug(f"User {user} has no Member record linked via user")
        return False

    from verenigingen.services.chapter.chapter_utils import get_active_seat_chapters

    # A seat on a deactivated Chapter Role confers nothing (#3286, #3183 class)
    board_chapters = get_active_seat_chapters(user_member)
    if not board_chapters:
        frappe.logger().debug(f"User {user} is not an active board member in any chapter")
        return False

    return _is_member_in_chapters(target_member_name, board_chapters, include_pending=include_pending)


def has_member_permission(doc, user=None, ptype=None):
    """
    Direct permission check for Member doctype with chapter-based access control

    Permission Hierarchy:
    1. Admin roles (System Manager, Verenigingen Staff, Verenigingen Administrator) - Full access
    2. Service accounts (Webhooks) - Defer to standard DocPerm
    3. Chapter Board Members - Access to members in their chapters only
    4. Verenigingen Staff - Read-only access (limited by query conditions)
    5. Verenigingen Members - Access to own record only
    """
    if not user:
        user = frappe.session.user

    # Log for debugging
    frappe.logger().debug(f"Checking Member permissions for user {user} with roles {frappe.get_roles(user)}")

    user_roles = frappe.get_roles(user)

    # #2562: Member.has_permission() calls this directly, so Frappe's hook list never runs for it.
    # Unrestricted DocPerm holders (staff, System Manager) are let through inside the guard itself.
    if not has_unforged_owner(doc, user, ptype):
        return False

    # Admin roles always have access
    if _has_admin_access(user_roles):
        return True

    # Service accounts (webhooks, background jobs) defer to standard Frappe DocPerm
    service_result = _check_service_account_permission(user, "Member", ptype)
    if service_result is not None:
        return service_result

    # Get the member record name being accessed
    member_name = doc.name if hasattr(doc, "name") else doc if isinstance(doc, str) else None
    if not member_name:
        frappe.logger().debug(f"Could not determine member name from doc: {doc}")
        return False

    # Chapter Board Members - can access members in their chapters only
    if Roles.CHAPTER_BOARD_MEMBER in user_roles:
        try:
            # Use cached function to get user's chapters
            user_chapter_names = get_user_chapter_memberships_cached(user, get_cache_key())

            # #1596: a Basic seat reads but never writes a Member, so for any
            # write-like ptype only the chapters where the user holds an Admin/Financial/Membership seat
            # count. None/"read"-like ptypes keep every active seat.
            is_read_like = ptype is None or ptype in _MEMBER_READ_PTYPES
            if user_chapter_names and not is_read_like:
                user_chapter_names = get_user_member_write_chapters_cached(user)

            if user_chapter_names:
                # include_pending=True: Member is the doctype a membership
                # application IS, and its Chapter Member row is "Pending" until
                # approval (#1518) -- without this, has_member_permission
                # (and therefore member.save() during approve/reject, which
                # checks "write" permission) refuses a board member acting on
                # their own chapter's still-pending applicant.
                if _is_member_in_chapters(member_name, user_chapter_names, include_pending=True):
                    return True

                # Fallback: check if user has a termination request for this member.
                # Read-like only (#1596): the request check passes for ANY active seat, so
                # for write it would hand a Basic seat (even one held next to an Admin seat
                # on another chapter) the write the chapter check just refused.
                termination_requests = frappe.db.sql(
                    """
                    SELECT name
                    FROM `tabMembership Termination Request`
                    WHERE member = %s
                """,
                    member_name,
                    as_dict=True,
                )

                if is_read_like and termination_requests:
                    for req in termination_requests:
                        if has_membership_termination_request_permission(req.name, user, "read"):
                            frappe.logger().debug(
                                f"User {user} has termination request access for member {member_name}"
                            )
                            return True
            else:
                frappe.logger().debug(f"User {user} is not an active board member in any chapter")

        except Exception as e:
            frappe.log_error(f"Error checking chapter board member permissions: {str(e)}")

    # Verenigingen Staff - handled by query conditions, allow individual document access
    if Roles.VERENIGINGEN_STAFF in user_roles:
        frappe.logger().debug(f"User {user} has Verenigingen Staff role, allowing access")
        return True

    # For regular members, check if they own the record
    if Roles.VERENIGINGEN_MEMBER in user_roles:
        # Get user's member record
        user_member = get_member_name_for_board_access(user)
        if user_member == member_name:
            frappe.logger().debug(f"User {user} accessing own member record")
            return True

        # Also check owner field for backward compatibility
        if isinstance(doc, str):
            owner = frappe.db.get_value("Member", doc, "owner")
            return owner == user
        else:
            return getattr(doc, "owner", None) == user

    # Return False for users without proper roles
    frappe.logger().debug(f"User {user} has no appropriate role for Member access")
    return False


def has_volunteer_permission(doc, user=None, ptype=None):
    """
    Direct permission check for Volunteer doctype with member and chapter-based access control

    Permission Hierarchy:
    1. Admin roles (System Manager, etc.) - Full access
    2. Volunteer Manager - Full access
    3. Chapter Board Members - Access to volunteers in their chapters
    4. Team Leaders - Access to volunteers in their teams
    5. Verenigingen Members - Access to own volunteer record only
    """
    if not user:
        user = frappe.session.user

    frappe.logger().debug(f"Checking Volunteer permissions for user {user}")

    user_roles = frappe.get_roles(user)

    # Admin roles always have access
    if _has_admin_access(user_roles, Roles.VOLUNTEER_ADMIN_ROLES):
        return True

    # Service accounts (webhooks, background jobs) defer to standard Frappe DocPerm
    service_result = _check_service_account_permission(user, "Volunteer", ptype)
    if service_result is not None:
        return service_result

    # Get the volunteer record name being accessed
    volunteer_name = doc.name if hasattr(doc, "name") else doc if isinstance(doc, str) else None
    if not volunteer_name:
        frappe.logger().debug(f"Could not determine volunteer name from doc: {doc}")
        return False

    # Get the volunteer's linked member
    volunteer_member = frappe.db.get_value("Volunteer", volunteer_name, "member")
    if not volunteer_member:
        frappe.logger().debug(f"Volunteer {volunteer_name} has no linked member")
        return False

    # Get current user's member record
    user_member = get_member_name_for_board_access(user)
    if not user_member:
        frappe.logger().debug(f"User {user} has no Member record")
        return False

    # Members can access their own volunteer record
    if Roles.VERENIGINGEN_MEMBER in user_roles:
        if user_member == volunteer_member:
            frappe.logger().debug(f"User {user} accessing own volunteer record")
            return True

    # Chapter Board Members can access volunteers in their chapters. #1546:
    # board access is resolved strictly (Member.user only), like the own-record
    # check above (#2205: no Member.email fallback anywhere in this module).
    if Roles.CHAPTER_BOARD_MEMBER in user_roles:
        try:
            board_member = get_member_name_for_board_access(user)
            board_chapters = _get_board_chapters_for_member(board_member) if board_member else []
            if board_chapters and _is_member_in_chapters(volunteer_member, board_chapters):
                return True
        except Exception as e:
            frappe.log_error(f"Error checking chapter board member permissions for volunteer: {str(e)}")

    # Team leaders can access volunteers on teams they lead. Leadership is derived
    # from the team data — an is_team_leader Team Role on an ACTIVE membership —
    # NOT from a role gate: production never assigns the "Team Leader" role
    # (leaders hold an is_team_leader Team Role, or are a Team.team_lead), so a
    # `Roles.TEAM_LEADER in user_roles` pre-filter would make this branch dead.
    # `tabTeam Member`.volunteer holds Volunteer docnames, so we join tabVolunteer
    # to resolve the leader by member (covering a member with multiple volunteers,
    # matching get_volunteer_permission_query); the target's Volunteer is
    # volunteer_name. The query self-limits to actual leaders, so running it for a
    # non-leader simply returns 0.
    try:
        team_overlap = frappe.db.sql(
            """
            SELECT COUNT(*) as count
            FROM `tabTeam Member` tm1
            JOIN `tabTeam Role` tr1 ON tm1.team_role = tr1.name
            JOIN `tabVolunteer` lead_v ON tm1.volunteer = lead_v.name
            JOIN `tabTeam Member` tm2 ON tm1.parent = tm2.parent
            WHERE lead_v.member = %s AND tr1.is_team_leader = 1 AND tm1.status = 'Active'
            AND tm2.volunteer = %s AND tm2.status = 'Active'
        """,
            (user_member, volunteer_name),
            as_dict=True,
        )

        if team_overlap and team_overlap[0].count > 0:
            frappe.logger().debug(f"User {user} is team leader with access to volunteer {volunteer_name}")
            return True

    except Exception as e:
        frappe.log_error(f"Error checking team leader permissions for volunteer: {str(e)}")

    # No access granted
    frappe.logger().debug(f"User {user} has no appropriate access to volunteer {volunteer_name}")
    return False


def _make_member_linked_permission(doctype, member_field="member", include_pending=False):
    """Build the (has_permission, permission_query) pair for a doctype that links to
    Member via a direct ``member`` Link field and must be member-scoped.

    The access policy is identical across such doctypes: admins/staff and service
    accounts pass through, a chapter board member reaches records for members in
    their chapters, and a regular member reaches only their own records. Donor and
    SEPA Mandate share this exact shape byte-for-byte, so both pairs are generated
    here instead of being maintained as copies.

    (Donation is excluded: it links two hops via Donor, not a direct ``member``
    field. Address is excluded: it links via Dynamic Link. Member is the base record
    itself. Those keep their own bespoke functions.)

    Args:
        doctype: The DocType name (e.g. "Donor", "SEPA Mandate").
        member_field: The Link-to-Member fieldname on the doctype (default "member").
        include_pending: Forwarded to ``_check_chapter_board_access`` /
            ``_is_member_in_chapters`` for the has_permission half only (the
            permission_query half -- list views -- is untouched and stays
            Active-only; see that function's own docstring). #1518: Membership
            passes True because a board member's approve_application
            creates the applicant's Membership record BEFORE their Chapter
            Member row is activated from "Pending" to "Active"
            (activate_pending_chapter_memberships runs after
            create_membership_on_approval), so an Active-only check here
            refused the insert. Donor and SEPA Mandate keep the default: an
            applicant does not get either created for them while still
            Pending, so admitting Pending there was not asked for and is not
            done.

    Returns:
        (has_permission, permission_query) — a has_permission(doc, user, ptype)
        callable and a permission_query(user) callable, named after the doctype.
    """
    # doctype + member_field are interpolated into SQL (table name + column). They are
    # always hardcoded DocType/field literals today; guard the contract so this reusable
    # access-control primitive cannot be handed an injection vector by a future caller.
    if "`" in doctype:
        raise ValueError(f"Invalid doctype for permission factory: {doctype!r}")
    if not member_field.isidentifier():
        raise ValueError(f"member_field must be a valid identifier, got {member_field!r}")

    table = f"`tab{doctype}`"
    slug = doctype.lower().replace(" ", "_")

    def has_permission(doc, user=None, ptype=None):
        # #1778: the parameter MUST be named `ptype`. frappe.call(method, doc=, ptype=,
        # user=, debug=) drops any keyword the callee does not declare, so the old name
        # `permission_type` was always None and every check ran as "read". The ptype now
        # reaches _check_service_account_permission, so a webhook account is held to the
        # DocPerm right actually being exercised (write/delete/...), not read.
        if not user:
            user = frappe.session.user

        # Defense-in-depth: never grant access to a disabled user account that still
        # holds roles. Frappe normally blocks disabled users at login, but a disabled
        # user retaining roles would otherwise pass the checks below. Administrator is
        # always treated as enabled; get_value returns None for service accounts (NOT
        # == 0), so only an explicitly-disabled real User is denied here.
        if user not in ("Administrator", "Guest"):
            if frappe.db.get_value("User", user, "enabled") == 0:
                frappe.logger().debug(f"User {user} is disabled; denying {doctype} access")
                return False

        user_roles = frappe.get_roles(user)

        # Admin / staff roles always have access (org-wide)
        if _has_admin_access(user_roles):
            return True

        # Service accounts (webhooks, background jobs) defer to standard Frappe DocPerm
        service_result = _check_service_account_permission(user, doctype, ptype)
        if service_result is not None:
            return service_result

        # Resolve the record's linked member
        if isinstance(doc, str):
            if not DocumentExistenceValidator.check_document_exists(doctype, doc):
                frappe.logger().debug(f"{doctype} record {doc} does not exist")
                return False
            linked_member = frappe.db.get_value(doctype, doc, member_field)
        else:
            linked_member = getattr(doc, member_field, None)

        if not linked_member:
            frappe.logger().debug(f"{doctype} record has no linked member")
            return False

        # A dangling member link (member deleted) is denied for non-admins.
        if not DocumentExistenceValidator.check_document_exists("Member", linked_member):
            frappe.logger().debug(f"Linked member {linked_member} no longer exists")
            return False

        # Chapter board members can access records for members in their chapters
        if Roles.CHAPTER_BOARD_MEMBER in user_roles:
            try:
                if _check_chapter_board_access(user, linked_member, include_pending=include_pending):
                    return True
            except Exception as e:
                frappe.logger().error(f"Error checking chapter board {doctype} permission: {str(e)}")

        # For regular members, grant only their own records
        if Roles.VERENIGINGEN_MEMBER in user_roles:
            try:
                user_member = get_member_name_for_board_access(user)
                if not user_member:
                    frappe.logger().debug(
                        f"User {user} has Verenigingen Member role but no member record found"
                    )
                    return False
                return linked_member == user_member
            except Exception as e:
                frappe.logger().error(f"Error checking {doctype} permission for user {user}: {str(e)}")
                return False

        # Users without proper roles see nothing
        return False

    def permission_query(user):
        if not user:
            user = frappe.session.user

        user_roles = frappe.get_roles(user)

        # Admin / staff roles get access to all records (org-wide)
        if _has_admin_access(user_roles):
            return ""  # No filter needed

        conditions = []

        # Chapter board members can see records for members in their chapters.
        # #1546: board access resolved strictly (Member.user only), separately
        # from the own-record lookup below.
        if Roles.CHAPTER_BOARD_MEMBER in user_roles:
            board_member = get_member_name_for_board_access(user)
            if board_member:
                board_chapters = _get_board_chapters_for_member(board_member)
                if board_chapters:
                    chapter_names = [frappe.db.escape(ch) for ch in board_chapters]
                    # #1543: the has_permission half of this factory reaches
                    # _check_chapter_board_access -> _is_member_in_chapters(
                    # include_pending=include_pending), which requires cm.enabled = 1
                    # for every caller regardless of include_pending. This list query
                    # matched cm.status = 'Active' unconditionally, so a member who left
                    # (remove_member(permanent=False) leaves enabled=0, status='Active')
                    # or was terminated (disable_chapter_memberships_safe leaves enabled=0,
                    # status='Inactive') stayed listed here for the source chapter's board
                    # even though has_permission already refused doc-level access (#1529's
                    # sibling gap for Donor/SEPA Mandate). Neither doctype passes
                    # include_pending=True, so -- unlike get_member_permission_query --
                    # there is no Pending-application row to admit here.
                    conditions.append(
                        f"""
                    {table}.{member_field} IN (
                        SELECT cm.member
                        FROM `tabChapter Member` cm
                        WHERE cm.parent IN ({','.join(chapter_names)})
                          AND cm.enabled = 1
                          AND cm.status = 'Active'
                    )
                """
                    )

        # For regular members, limit to records linked to their own member record
        if Roles.VERENIGINGEN_MEMBER in user_roles:
            user_member = get_member_name_for_board_access(user)
            if user_member:
                conditions.append(f"{table}.{member_field} = {frappe.db.escape(user_member)}")

        if conditions:
            return f"({' OR '.join(conditions)})"

        # Users without proper roles see no records
        return "1=0"

    has_permission.__name__ = has_permission.__qualname__ = f"has_{slug}_permission"
    permission_query.__name__ = permission_query.__qualname__ = f"get_{slug}_permission_query"
    return has_permission, permission_query


# Donor and SEPA Mandate share the identical member-scoped policy; generate both pairs
# from the factory rather than maintaining byte-identical copies. The module-level names
# remain importable (e.g. `from verenigingen.permissions import has_donor_permission`) and
# resolvable by the hooks in hooks/permissions.py.
has_donor_permission, get_donor_permission_query = _make_member_linked_permission("Donor")
_has_sepa_mandate_scoped_permission, get_sepa_mandate_permission_query = _make_member_linked_permission(
    "SEPA Mandate"
)

# Payment Plan has the same shape (a required `member` Link). Its DocPerm gives the member
# role read/write/create with no record scoping, so without this pair any member could read,
# edit or create a plan for ANY member.
_has_payment_plan_scoped_permission, get_payment_plan_permission_query = _make_member_linked_permission(
    "Payment Plan"
)

_PAYMENT_PLAN_MUTATING_PTYPES = frozenset({"write", "create", "submit", "cancel", "delete", "amend"})


def has_payment_plan_permission(doc, user=None, ptype=None):
    """Member-linked scoping, but a chapter board member only READS plans of their chapter.

    The shared factory also serves Donor (board read+write there is unchanged) and SEPA
    Mandate (``has_sepa_mandate_permission`` below); for Payment Plan, board access is
    read-only: any mutating ptype is refused unless the plan is the caller's OWN, or the
    caller is admin/staff or a service account.
    """
    user = user or frappe.session.user
    if not _has_payment_plan_scoped_permission(doc, user=user, ptype=ptype):
        return False
    if ptype not in _PAYMENT_PLAN_MUTATING_PTYPES:
        return True

    user_roles = frappe.get_roles(user)
    if _has_admin_access(user_roles) or Roles.WEBHOOK_USER in user_roles:
        return True
    plan_member = (
        frappe.db.get_value("Payment Plan", doc, "member") if isinstance(doc, str) else doc.get("member")
    )
    return bool(plan_member) and plan_member == get_member_name_for_board_access(user)


def has_sepa_mandate_permission(doc, user=None, ptype=None):
    """Member-linked scoping, but a board seat WRITES a mandate only with a write-capable seat (#3699).

    The shared factory grants write to any active seat of the member's chapter, so a Basic seat
    (read-only since #1596) could write. For a mutating ptype only admin/staff, the webhook
    account, the member's OWN mandate, or an Admin/Financial seat of the member's chapter pass.
    Which FIELDS of an existing mandate each of them may change is the controller's rule
    (``enforce_money_field_authority``); this is the doc-level half.
    """
    user = user or frappe.session.user
    if not _has_sepa_mandate_scoped_permission(doc, user=user, ptype=ptype):
        return False
    if ptype not in _PAYMENT_PLAN_MUTATING_PTYPES:
        return True

    user_roles = frappe.get_roles(user)
    if _has_admin_access(user_roles) or Roles.WEBHOOK_USER in user_roles:
        return True
    linked_member = (
        frappe.db.get_value("SEPA Mandate", doc, "member") if isinstance(doc, str) else doc.get("member")
    )
    if not linked_member:
        return False
    if linked_member == get_member_name_for_board_access(user):
        return True
    write_chapters = get_user_member_write_chapters_cached(user)
    return bool(write_chapters) and _is_member_in_chapters(linked_member, write_chapters)


# Membership has the same shape (a required `member` Link) and the same intended policy,
# so its doc-level check is generated here too. It previously had a hand-written stub that
# returned None for every non-admin, which is a hard DENY, not "no opinion":
# frappe/permissions.py::has_controller_permissions does
#     if not controller_permission:
#         return bool(controller_permission)
# so the doctype's DocPerms for `Verenigingen Chapter Board Member` and `Verenigingen
# Member` were unreachable -- a board member could not insert the Membership that
# approving an application creates, and the failure surfaced as an empty "Error creating
# membership: " because frappe.PermissionError is raised bare
# (frappe/model/document.py::raise_no_permission_to). Same falsy-return class as PR #191,
# inverted: there a falsy result read as "unrestricted", here it read as "locked out".
#
# The stub must NOT simply return True instead. `Verenigingen Chapter Board Member` holds
# create/read/write/submit on Membership with no `if_owner`, and a permission_query_condition
# scopes LIST views only -- frappe.client.get calls doc.check_permission() -- so an
# unconditional True would grant every board member read and write on every Membership in
# the database by name, across all chapters. The factory applies the chapter scope the
# query condition already describes.
#
# Only the has_permission half is taken. get_membership_permission_query below is kept
# hand-written because it mirrors get_member_permission_query's
# `status NOT IN ('Quit', 'Banned', 'Deceased')` exclusion, which Donor and SEPA Mandate do
# not have; generating it here would silently widen board list visibility to quit and
# banned members. The resulting doc-level/list divergence already exists for Member
# (has_member_permission does not apply that exclusion either).
#
# Indexed rather than unpacked into `_`: this module does not import frappe's translation
# function today, but binding `_` at module scope would silently shadow it if anyone does.
#
# include_pending=True (#1518): approve_application creates this very
# Membership record BEFORE activate_pending_chapter_memberships flips the applicant's
# Chapter Member row from "Pending" to "Active", so an Active-only check here refused
# the insert -- the board member had already cleared the approval permission check and
# Member.save() by that point, and the create failed one step later on Membership
# itself for the identical underlying reason.
has_membership_permission = _make_member_linked_permission("Membership", include_pending=True)[0]


# Whitelisted methods that build a document from the CLIENT's posted dict and permission-check it:
# run_doc_method (#2562) and the two printview twins that call
# ``frappe.get_doc(parse_json(doc), check_permission=True)`` (#2852).
_CLIENT_DICT_METHODS = (
    "run_doc_method",
    "frappe.www.printview.get_html_and_style",
    "frappe.www.printview.get_rendered_raw_commands",
)


def _is_run_doc_method_dispatch():
    """True while the request being served builds a document from the CLIENT's dict: ``run_doc_method`` or
    the printview ``get_html_and_style`` / ``get_rendered_raw_commands`` (v1 ``cmd``, short or dotted, or
    the v2 path).

    Those are the only routes that build a document from the CLIENT's dict and permission-check it.
    Elsewhere an unsaved document owned by the caller is server-made (``frappe.new_doc``, e.g. the
    check File.validate runs for an attachment on a form that is not saved yet), so it is legitimate."""
    cmd = str(frappe.form_dict.get("cmd") or "")  # str(): a client can post a non-string cmd
    path = (getattr(getattr(frappe.local, "request", None), "path", None) or "").rstrip("/")
    return any(
        cmd == method or cmd.rsplit(".", 1)[-1] == method or path.endswith("/" + method)
        for method in _CLIENT_DICT_METHODS
    )


def _holds_unrestricted_permission(doctype, user, ptype):
    """True if one of the user's DocPerm rows grants ``ptype`` WITHOUT ``if_owner`` (Frappe's own notion,
    ``get_role_permissions``). Only an if_owner grant can be satisfied by posting an owner (#2562).

    Relies on the shape of Frappe's ``get_role_permissions``: ``perms[ptype]`` is 1 for ANY grant,
    including an if_owner-only one, and ``perms["if_owner"]`` lists the ptypes granted only with
    if_owner. Staff and a bare System Manager hold only an if_owner read on Donation Campaign, so
    this returns False for them there and they still get 403 on a forged owner, by design."""
    perms = frappe.permissions.get_role_permissions(frappe.get_meta(doctype), user)
    ptype = ptype or "read"
    # an if_owner-only grant still reads as perms[read] == 1 (list access), but is keyed in perms.if_owner
    return bool(perms.get(ptype)) and ptype not in perms.get("if_owner", {})


def has_unforged_owner(doc, user=None, ptype=None):
    """has_permission hook: refuse a document whose ``owner`` was posted by the client (#2562).

    ``frappe.handler.run_doc_method`` (and the v2 twin) with ``docs=`` builds the document from the
    CLIENT's dict and runs the permission check on it, so a role's ``if_owner`` row was satisfied by
    posting ``owner=<me>``. Frappe's own check cannot tell, so deny here: a document whose
    claimed owner is the caller but whose stored row says otherwise (or has no stored row) is refused.
    An unknown name is refused too, so it matches the forbidden one on every channel (a bare 404
    would tell the caller which ids exist). Only the owner claim is examined, and only when it names
    the caller, so staff and the real owner pay one lookup and are otherwise untouched.

    Deliberate behaviour change: inside a ``run_doc_method`` request an UNSAVED document owned by the
    caller now returns False for every ptype except ``create`` (it was True), because "unsaved" is
    exactly what a forged posted dict looks like. Outside that dispatch the guard stands down for a
    NAMELESS document only (a named one is always compared with its stored row): a server-built
    ``new_doc`` is also unsaved and owned by the caller (a File attached to a Member form that is not
    saved yet checks write on one), and nothing there carries a client-posted owner. Returning True
    from a has_permission hook never grants access; it only falls through to
    Frappe's own check. That is why the non-``get`` input path (a bare name) may return True: a name
    carries no posted owner, so there is nothing to refuse and Frappe's DocPerm/if_owner check decides.
    """
    if not hasattr(doc, "get"):  # a bare name or other non-document input: nothing was posted
        return True
    user = user or frappe.session.user
    if _holds_unrestricted_permission(doc.get("doctype"), user, ptype):
        return True  # a forged owner claim cannot widen a grant that is not if_owner
    claimed = (doc.get("owner") or "").lower()
    # `create` is the one verb a not-yet-stored document legitimately asks for (Document.insert sets
    # the owner itself). `__islocal` and `name` are NOT trusted: the client's posted dict controls both.
    if claimed != user.lower() or ptype == "create":
        return True
    if not doc.get("name") and not _is_run_doc_method_dispatch():
        return True  # server-built unsaved doc (frappe.new_doc); no client posted this owner
    stored = frappe.db.get_value(doc.get("doctype"), doc.get("name"), "owner") if doc.get("name") else None
    return (stored or "").lower() == claimed


# Doctypes whose run_doc_method guard (#2562) refuses a forged owner. Their unknown names must be
# refused exactly like a forbidden one (see `refuse_unknown_run_doc_method_target`).
_RUN_DOC_METHOD_GUARDED_DOCTYPES = frozenset(
    {"Donation Campaign", "Member", "Membership", "Contribution Amendment Request"}
)


def _posted_run_doc_method_document():
    """The document dict a ``run_doc_method`` request posted (v1 ``docs``, v2 ``document``), or None."""
    posted = frappe.form_dict.get("docs") or frappe.form_dict.get("document")
    try:
        posted = frappe.parse_json(posted) if isinstance(posted, str) else posted
    except ValueError:
        return None
    return posted if isinstance(posted, dict) else None


def _frappe_loads_run_doc_method_target_by_name():
    """True on Frappe >= 16.61.0, whose ``run_doc_method`` loads a posted document without a truthy
    ``__islocal`` by name (``frappe.has_permission(doctype, ptype, name, throw=True)``). Older Frappe
    permission-checks the posted dict instead, which never raises DoesNotExistError."""
    try:
        return tuple(int(x) for x in frappe.__version__.split("-")[0].split(".")[:3]) >= (16, 61, 0)
    except ValueError:
        return True  # an unparseable version string: assume the newer behaviour (the stricter refusal)


def refuse_unknown_run_doc_method_target():
    """auth_hooks hook: an unknown name must be refused like a forbidden one on ``run_doc_method`` (#2562).

    Frappe 16.61 (version-16, 2026-11-24) loads the target of ``run_doc_method`` (v1 ``docs=``, and v2)
    by name when the posted document has no truthy ``__islocal`` (or no name). For an id that does not
    exist that load raises DoesNotExistError (404) while a real, forbidden id gets 403: an existence
    oracle, and ``has_unforged_owner`` never runs because there is no row to hand it. This runs after
    authentication (``before_request`` runs BEFORE it, so the user is not known there) and, for the
    guarded doctypes only, asks Frappe the permission question for the posted document with its
    ``owner`` dropped, which is what a stored row owned by somebody else looks like to it: the same 403
    with the same message a real forbidden id gets (a posted owner would make ``has_unforged_owner``
    answer instead, with another message). A caller who passes that check falls through to Frappe.

    A posted ``__islocal`` (#3848) does NOT exempt the request: Frappe treats it as "unsaved" and then
    still asks the stored-row question for an id that exists (v1 ``has_permission(read, name)``, v2
    ``write``) but a different one for an id that does not (v1 checks the posted dict, v2 asks ``create``),
    so a forged and an unknown id got different messages, and on v2 403 against 200. The client controls
    ``__islocal``, so it must not choose which question is asked: the guarded doctypes get the one
    owner-less question whatever the name, which refuses a caller holding only if_owner grants the same
    way for both. A desk form on an unsaved document is unaffected for staff (the question passes and
    Frappe runs as before) and was already refused for an if_owner-only caller by ``has_unforged_owner``."""
    if not _is_run_doc_method_dispatch():
        return
    posted = _posted_run_doc_method_document()
    doctype = posted.get("doctype") if posted else None
    if doctype not in _RUN_DOC_METHOD_GUARDED_DOCTYPES:
        return
    if not cint(posted.get("__islocal")):
        if not _frappe_loads_run_doc_method_target_by_name():
            return
        name = posted.get("name")
        if isinstance(name, str) and name and frappe.db.exists(doctype, name):
            return  # a stored row: Frappe loads it and the has_permission hook judges it
    is_v2_write = "/api/v2/" in frappe.request.path and frappe.request.method != "GET"
    unowned = frappe.get_doc({k: v for k, v in posted.items() if k != "owner"})
    frappe.has_permission(doctype, "write" if is_v2_write else "read", doc=unowned, throw=True)


def has_donation_permission(doc, user=None, ptype=None):
    """Direct permission check for Donation doctype

    Donations are staff/admin-only (#1567). Grants access to:
    - Admin roles (Roles.ADMIN_ROLES) - True from this hook
    - Service accounts (Webhooks) - Defer to standard DocPerm

    Verenigingen Staff counts as admin here, but Donation's DocPerm does not list Staff, so
    Frappe refuses Staff before this hook runs; only a direct call of this function sees True.

    Everyone else is refused. Chapter board members and members used to have branches
    here, but no base DocPerm grants either role read on Donation and a controller hook
    can only deny, so those branches never granted anything; they were deleted.
    """
    if not user:
        user = frappe.session.user

    user_roles = frappe.get_roles(user)

    # Admin roles always have access (org-wide)
    if _has_admin_access(user_roles):
        return True

    # Service accounts (webhooks, background jobs) defer to standard Frappe DocPerm
    service_result = _check_service_account_permission(user, "Donation", ptype)
    if service_result is not None:
        return service_result

    return False


def has_address_permission(doc, user=None, ptype=None):
    """Permission check for Address doctype - allows members to access their own addresses
    and chapter board members to access addresses of members in their chapters"""
    if not user:
        user = frappe.session.user

    user_roles = frappe.get_roles(user)

    # Admin roles always have access
    if _has_admin_access(user_roles):
        return True

    # Handle both doc object and string (address name)
    address_name = doc.name if hasattr(doc, "name") else doc

    # Chapter Board Members can access addresses of members in their chapters
    if Roles.CHAPTER_BOARD_MEMBER in user_roles:
        try:
            # Get member linked to this address via Dynamic Link
            address_member = frappe.db.get_value(
                "Dynamic Link",
                {"parent": address_name, "parenttype": "Address", "link_doctype": "Member"},
                "link_name",
            )

            if address_member and _check_chapter_board_access(user, address_member):
                return True
        except Exception as e:
            frappe.log_error(
                f"Error checking chapter board member address permission: {str(e)}", "Address Permission"
            )

    # Check if this address is linked to the user's own member record
    member_name = get_member_name_for_board_access(user)

    if member_name:
        # Check if address is linked to this member via Dynamic Link
        link_exists = DocumentExistenceValidator.check_document_exists(
            "Dynamic Link",
            {
                "parent": address_name,
                "parenttype": "Address",
                "link_doctype": "Member",
                "link_name": member_name,
            },
        )

        if link_exists:
            return True

        # Also check if this is the member's primary address
        member_primary_address = frappe.db.get_value("Member", member_name, "primary_address")
        if member_primary_address == address_name:
            return True

    # #2436: no Contact.email_id fallback. A login that merely equals the email of a
    # Contact linked to the Address is not an owner; identity is Member.user only (#2205).
    return False


def get_address_permission_query(user):
    """Permission query for Address - filters to show only member's addresses
    and addresses of members in the user's chapters (for board members)"""
    if not user:
        user = frappe.session.user

    user_roles = frappe.get_roles(user)

    # Admin roles see all
    if _has_admin_access(user_roles):
        return ""

    conditions = []

    # Find member by email or user field
    member_name = get_member_name_for_board_access(user)

    if member_name:
        # Add condition for addresses linked to this member
        escaped_member_name = frappe.db.escape(member_name)
        conditions.append(
            f"""
            `tabAddress`.name in (
                SELECT parent FROM `tabDynamic Link`
                WHERE parenttype = 'Address'
                AND link_doctype = 'Member'
                AND link_name = {escaped_member_name}
            )
        """
        )

    # Chapter Board Members can see addresses of members in their chapters.
    # #1546: board access resolved strictly (Member.user only), as is the
    # own-address condition above (#2205).
    board_member = (
        get_member_name_for_board_access(user) if Roles.CHAPTER_BOARD_MEMBER in user_roles else None
    )
    if board_member:
        board_chapters = _get_board_chapters_for_member(board_member)
        if board_chapters:
            chapter_names = [frappe.db.escape(ch) for ch in board_chapters]
            # #1543: has_address_permission's board branch goes through
            # _check_chapter_board_access(user, address_member) with no
            # include_pending, which requires cm.enabled = 1. This list query only
            # checked cm.status = 'Active', so a departed or terminated member's
            # address stayed listed for the source chapter's board after
            # has_permission had already refused it doc-level (same #1529 shape).
            conditions.append(
                f"""
                `tabAddress`.name in (
                    SELECT parent FROM `tabDynamic Link` dl
                    WHERE dl.parenttype = 'Address'
                    AND dl.link_doctype = 'Member'
                    AND dl.link_name IN (
                        SELECT cm.member
                        FROM `tabChapter Member` cm
                        WHERE cm.parent IN ({','.join(chapter_names)})
                          AND cm.enabled = 1
                          AND cm.status = 'Active'
                    )
                )
            """
            )

    if conditions:
        return f"({' OR '.join(conditions)})"

    # No Member.user link (and not a board member): no access
    return "1=0"


def get_member_permission_query(user):
    """
    Permission query for Member doctype with chapter-based filtering

    Returns SQL WHERE conditions to filter Member list views based on user roles:
    - Admin roles: No restrictions (see all members)
    - Chapter Board Members: See members in their chapters only
    - Verenigingen Staff: No restrictions (handled by DocType permissions)
    - Verenigingen Members: See own record only
    """
    if not user:
        user = frappe.session.user

    user_roles = frappe.get_roles(user)

    # Admin roles see all members
    if _has_admin_access(user_roles):
        return ""

    conditions = []

    # Chapter Board Members can see members in their chapters
    if Roles.CHAPTER_BOARD_MEMBER in user_roles:
        try:
            # #1546 maintainer ruling: resolve the CALLING board user's own
            # identity strictly (Member.user only) -- get_member_name_for_user's
            # Member.email fallback must never be an authorization path for
            # board access. Mirrors has_member_permission's
            # get_user_chapter_memberships_cached, which was already strict;
            # this list query previously disagreed with it.
            user_member = get_member_name_for_board_access(user)
            if user_member:
                board_chapters = _get_board_chapters_for_member(user_member)
                if board_chapters:
                    chapter_names = [frappe.db.escape(ch) for ch in board_chapters]
                    # #1529: mirror has_member_permission -> _is_member_in_chapters(
                    # include_pending=True) exactly, or the Desk list disagrees with the
                    # doc-level check. Two changes from the pre-#1529 "cm.status = 'Active'"
                    # shape, both taken from _is_member_in_chapters's docstring:
                    # - `cm.enabled = 1`: a disabled row (left/transferred-out member,
                    #   `remove_member(permanent=False)`) must not keep listing them for the
                    #   SOURCE chapter's board, matching get_termination_permission_query and
                    #   get_volunteer_permission_query, which already require it.
                    # - `OR (cm.status = 'Pending' AND m.application_status = 'Pending')`:
                    #   lists a board's own chapter's real applicant (Chapter Member row
                    #   written Pending by application_helpers.create_pending_chapter_membership).
                    #   The `m.application_status = 'Pending'` guard is required, not optional --
                    #   without it this would also match an ALREADY-ACTIVE member's Pending row
                    #   from requesting a second chapter (member_manager.request_to_join /
                    #   Chapter.join_chapter), granting that chapter's board list access to a
                    #   member who is not theirs to manage (the same escalation #1518's review
                    #   found and fixed doc-level).
                    chapters_condition = f"""
                        (`tabMember`.name IN (
                            SELECT DISTINCT cm.member
                            FROM `tabChapter Member` cm
                            JOIN `tabMember` m ON m.name = cm.member
                            WHERE cm.parent IN ({','.join(chapter_names)})
                              AND cm.enabled = 1
                              AND (
                                  cm.status = 'Active'
                                  OR (cm.status = 'Pending' AND m.application_status = 'Pending')
                              )
                              AND m.status NOT IN ('Quit', 'Banned', 'Deceased')
                        ))
                    """
                    conditions.append(chapters_condition)
                    frappe.logger().debug(f"Added chapter board member condition for user {user}")

        except Exception as e:
            frappe.log_error(f"Error building chapter board member query: {str(e)}")

    # Members can see their own records
    if Roles.VERENIGINGEN_MEMBER in user_roles:
        # Check both user field and owner field for backward compatibility
        user_member_condition = f"""
            (`tabMember`.user = {frappe.db.escape(user)} OR `tabMember`.owner = {frappe.db.escape(user)})
        """
        conditions.append(user_member_condition)
        frappe.logger().debug(f"Added member self-access condition for user {user}")

    # Combine conditions with OR logic
    if conditions:
        final_condition = f"({' OR '.join(conditions)})"
        frappe.logger().debug(f"Final Member query condition for {user}: {final_condition}")
        return final_condition

    # No access if no conditions matched
    frappe.logger().debug(f"No Member access conditions matched for user {user}")
    return "1=0"


def get_membership_permission_query(user):
    """Permission query for Membership doctype with chapter-based filtering.

    Mirrors get_member_permission_query so Membership list visibility matches the
    scoping already applied to Member, Employee, Donor and Termination Request:
    - Admin roles: no restrictions (see all memberships)
    - Chapter Board Members: see memberships of members in their chapters only
    - Verenigingen Members: see their own membership records only
    """
    if not user:
        user = frappe.session.user

    user_roles = frappe.get_roles(user)

    # Admin roles see all memberships
    if _has_admin_access(user_roles):
        return ""

    conditions = []

    # Chapter Board Members can see memberships of members in their chapters
    if Roles.CHAPTER_BOARD_MEMBER in user_roles:
        try:
            # #1546: board access resolved strictly (Member.user only) -- see
            # get_member_permission_query above for the reasoning.
            user_member = get_member_name_for_board_access(user)
            if user_member:
                board_chapters = _get_board_chapters_for_member(user_member)
                if board_chapters:
                    chapter_names = [frappe.db.escape(ch) for ch in board_chapters]
                    # #1529: same fix as get_member_permission_query above -- see its
                    # comment for the reasoning (`enabled` check + Pending-application
                    # widening, matching has_membership_permission's
                    # _is_member_in_chapters(include_pending=True)).
                    conditions.append(
                        f"""
                        (`tabMembership`.member IN (
                            SELECT DISTINCT cm.member
                            FROM `tabChapter Member` cm
                            JOIN `tabMember` m ON m.name = cm.member
                            WHERE cm.parent IN ({','.join(chapter_names)})
                              AND cm.enabled = 1
                              AND (
                                  cm.status = 'Active'
                                  OR (cm.status = 'Pending' AND m.application_status = 'Pending')
                              )
                              AND m.status NOT IN ('Quit', 'Banned', 'Deceased')
                        ))
                        """
                    )
        except Exception as e:
            frappe.log_error(f"Error building membership chapter board query: {str(e)}")

    # Members can see their own membership records
    if Roles.VERENIGINGEN_MEMBER in user_roles:
        user_member = get_member_name_for_board_access(user)
        if user_member:
            conditions.append(f"`tabMembership`.member = {frappe.db.escape(user_member)}")

    # Combine conditions with OR logic
    if conditions:
        return f"({' OR '.join(conditions)})"

    # No access if no conditions matched
    return "1=0"


def _employee_board_chapter_condition(user):
    """SQL limiting `tabEmployee` to employees of members in the user's board chapters.

    Returns None when the user holds no active board seat. Shared by
    get_employee_permission_query and has_employee_permission so the list and
    document halves cannot drift apart -- #1543: unlike Donor/SEPA Mandate/Address,
    Employee's list and doc-level checks were WRONG TOGETHER (both call this one
    helper), not divergent: neither required cm.enabled = 1, so a departed
    (remove_member(permanent=False), enabled=0/status='Active') or terminated
    (disable_chapter_memberships_safe, enabled=0/status='Inactive') member's linked
    Employee record -- personal data: date of birth, personal email, phone,
    address -- stayed reachable both in the source chapter's board list and by
    opening it directly.

    #1546: the CALLER's own identity is resolved strictly (Member.user only)
    -- this helper only ever answers a board-access question (Employee's
    own-record access is handled separately, via Employee.user_id, not
    through Member at all).
    """
    user_member = get_member_name_for_board_access(user)
    if not user_member:
        return None

    board_chapters = _get_board_chapters_for_member(user_member)
    if not board_chapters:
        return None

    chapter_names = [frappe.db.escape(ch) for ch in board_chapters]
    return f"""
        (`tabEmployee`.name IN (
            SELECT DISTINCT m.employee
            FROM `tabMember` m
            JOIN `tabChapter Member` cm ON cm.member = m.name
            WHERE cm.parent IN ({','.join(chapter_names)})
              AND cm.enabled = 1
              AND cm.status = 'Active'
              AND m.status NOT IN ('Quit', 'Banned', 'Deceased')
              AND m.employee IS NOT NULL
        ))
    """


def has_employee_permission(doc, user=None, ptype=None):
    """Document-level check for Employee. Mirrors get_employee_permission_query.

    The third parameter is named `ptype` because that is the keyword frappe actually
    passes: has_controller_permissions calls frappe.call(method, doc=doc, ptype=ptype, ...)
    and frappe.call's get_newargs drops kwargs absent from the callee's signature. Its
    siblings used to say `permission_type` and always received None (#1778, fixed).
    This check ignores the value entirely.

    Employee had a permission query and NO has_permission hook. Those two halves
    have disjoint coverage -- frappe/model/db_query.py calls frappe.has_permission
    WITHOUT a doc, so the hook never runs for lists, and frappe.client.get calls
    doc.check_permission() (frappe/client.py:104), which never consults the query --
    so doc-level access fell entirely to DocPerms. setup/custom_docperm_setup.py (formerly
    fixtures/custom_docperm.json)
    grants the ERPNext `Employee` role read with no if_owner, and 8 of the 11 role
    profiles hand out that role, so any volunteer could read any Employee record by
    name (date of birth, personal email, phone, address) while seeing none of them
    in any list view. MEASURED against production config before this fix:
    get_employee_permission_query -> "1=0", frappe.has_permission(read, doc=...) -> True.

    ERPNext's own answer to this is a User Permission per employee-user, which is
    why its DocPerm is deliberately broad. That mechanism cannot cover this app: the
    `Employee` role is granted by role profile to volunteers who have no Employee
    record at all, and a user with no User Permission is unrestricted, so the users
    most exposed are exactly the ones User Permissions would not reach.

    Access:
    - Admin / HR roles: all employees
    - The employee themselves (Employee.user_id): their own record
    - Chapter board members: employees of members in their chapters
    """
    if not user:
        user = frappe.session.user

    user_roles = frappe.get_roles(user)

    if _has_admin_access(user_roles, Roles.HR_ADMIN_ROLES | {Roles.HR_USER}):
        return True

    # A document being inserted is not yet in the database, so there is nothing to
    # scope: creation is governed by the create DocPerm (HR roles only, both of which
    # short-circuit above). Test __islocal rather than "name is empty" -- the name is
    # empty today only because Employee uses a naming series and
    # frappe/model/document.py checks create permission BEFORE set_new_name(); a
    # switch to prompt naming, or any caller that assigns doc.name itself, would make
    # the name-based test silently start denying legitimate inserts.
    if not isinstance(doc, str) and doc.get("__islocal"):
        return True

    employee_name = doc if isinstance(doc, str) else getattr(doc, "name", None)
    if not employee_name:
        return True

    # The employee's own record. Employee Self Service depends on this.
    if frappe.db.get_value("Employee", employee_name, "user_id") == user:
        return True

    if Roles.CHAPTER_BOARD_MEMBER in user_roles:
        # Deliberately NOT wrapped in try/except. This is an authorization decision:
        # a swallowed failure here returns False, which is indistinguishable from
        # "policy says no" and is exactly the failure mode services/chapter/
        # chapter_utils.py documents at length when it stopped swallowing in
        # get_user_accessible_chapters -- and _employee_board_chapter_condition sits
        # on that same call chain via get_member_name_for_user. A permission check
        # that throws is visible; one that quietly denies is not. It is also unsafe
        # after a deadlock (1213), where the transaction is already dead.
        condition = _employee_board_chapter_condition(user)
        if condition and frappe.db.sql(
            f"SELECT name FROM `tabEmployee` WHERE name = %s AND {condition}", employee_name
        ):
            return True

    return False


def get_employee_permission_query(user):
    """
    Permission query for Employee doctype to restrict VBCM users to employees
    linked to members in their chapters only.

    Returns SQL WHERE conditions:
    - Admin / HR roles: No restrictions (see all employees)
    - The employee themselves: their own record
    - Chapter Board Members: employees linked to members in their chapters
    - Others: no access

    Kept in lockstep with has_employee_permission -- see its docstring for why both
    halves are required.
    """
    if not user:
        user = frappe.session.user

    user_roles = frappe.get_roles(user)

    # Admin roles see all employees
    if _has_admin_access(user_roles, Roles.HR_ADMIN_ROLES | {Roles.HR_USER}):
        return ""

    conditions = []

    # An employee can always see their own record. This branch was missing, so the
    # fall-through below denied a plain employee their own record in list views
    # while DocPerms granted them every record by name -- wrong in both directions.
    #
    # Gated on actually having an Employee record so that a user without one still
    # falls through to "1=0" rather than to a condition that matches nothing. Same
    # result, but it keeps "no access" expressed as no access.
    if frappe.db.exists("Employee", {"user_id": user}):
        conditions.append(f"`tabEmployee`.user_id = {frappe.db.escape(user)}")

    # Chapter Board Members can only see employees for members in their chapters
    if Roles.CHAPTER_BOARD_MEMBER in user_roles:
        try:
            board_condition = _employee_board_chapter_condition(user)
            if board_condition:
                conditions.append(board_condition)
        except Exception as e:
            frappe.log_error(f"Error building employee permission query: {str(e)}")

    if conditions:
        return f"({' OR '.join(conditions)})"

    # No access for non-admin, non-VBCM users
    return "1=0"


def can_view_financial_info(doctype, name=None, user=None):
    """Check if user can view financial information for a member"""
    if not user:
        user = frappe.session.user

    # System managers and Verenigingen managers can always view
    if Roles.SYSTEM_MANAGER in frappe.get_roles(user) or Roles.VERENIGINGEN_STAFF in frappe.get_roles(user):
        return True

    # Get the member for this user. #1546: resolved strictly (Member.user only)
    # -- this variable is only ever used below for the BOARD-access branch
    # (chapter.can_view_member_payments); the own-record short-circuit a few
    # lines down compares target_member.user directly to `user` and does not
    # use this value at all, so narrowing it cannot affect own-record access.
    viewer_member = get_member_name_for_board_access(user)
    if not viewer_member:
        return False

    if not name:
        # Just checking general permission
        return False

    # Allow members to view their own financial info
    target_member = frappe.get_doc("Member", name)
    if target_member.user == user:
        return True

    # Check if viewer is a board member with financial permissions.
    # This is an INTERNAL permission-evaluation lookup: we read the target member's
    # chapter memberships to decide whether the viewer may see their financial info,
    # independent of the viewer's own read rights on Chapter Member.
    #
    # (The previous secure_document_operation wrapper passed a plain dict as its
    # "doc" argument; secure_document_operation builds an operation id from
    # doc.doctype, so a dict raised AttributeError before any query ran — the
    # except below then returned False for EVERY caller, wrongly denying legitimate
    # board members. This is the same defect already fixed in can_terminate_member.)
    try:
        target_member_chapters = frappe.get_all(
            "Chapter Member",
            filters={"member": target_member.name, "enabled": 1},
            fields=["parent", "chapter_join_date"],
        )
        # The primary chapter: latest join date, the applied chapter on a tie (#2966).
        from verenigingen.services.chapter.chapter_utils import order_chapters_primary_first

        target_member_chapters = order_chapters_primary_first(target_member.name, target_member_chapters)
    except Exception as e:
        frappe.logger().error(f"Permission check query failed for member {target_member.name}: {str(e)}")
        return False
    if target_member_chapters:
        chapter = frappe.get_doc("Chapter", target_member_chapters[0].parent)
        return chapter.can_view_member_payments(viewer_member)

    # Not permitted
    return False


def check_member_payment_access(member_name, user=None):
    """Check if a user can access payment information for a member"""
    if not user:
        user = frappe.session.user

    # Admins can access all
    if Roles.SYSTEM_MANAGER in frappe.get_roles(user) or Roles.VERENIGINGEN_STAFF in frappe.get_roles(user):
        return True

    # Allow members to view their own payment info
    member = frappe.get_doc("Member", member_name)
    if member.user == user:
        return True

    # Check permission category
    if member.permission_category == "Public":
        return True
    elif member.permission_category == "Admin Only":
        return False

    # For Board Only - check if user is on board with financial permissions.
    # #1546: resolved strictly (Member.user only) -- the own-record
    # short-circuit above already returned by comparing member.user directly
    # to `user`, so narrowing this (board-only) branch cannot affect it.
    viewer_member = get_member_name_for_board_access(user)
    if not viewer_member:
        return False

    # Get member's primary chapter from Chapter Member table
    member_chapters = frappe.get_all(
        "Chapter Member",
        filters={"member": member.name, "enabled": 1},
        fields=["parent", "chapter_join_date"],
    )
    # Latest join date, the applied chapter on a tie (#2966).
    from verenigingen.services.chapter.chapter_utils import order_chapters_primary_first

    member_chapters = order_chapters_primary_first(member.name, member_chapters)
    if member_chapters:
        chapter = frappe.get_doc("Chapter", member_chapters[0].parent)
        return chapter.can_view_member_payments(viewer_member)

    return False


def can_terminate_member(member_name, user=None):
    """Check if user can terminate a specific member"""
    if not user:
        user = frappe.session.user

    # System managers and Association managers always can
    user_roles = frappe.get_roles(user)
    if _has_admin_access(user_roles, Roles.ADMIN_PAIR):
        return True

    # The member being terminated: only the name is needed. An existence check, not a load: a
    # failed load queues a "not found" message for the caller, which a refusal for a member the
    # caller may not terminate does not, so the two could be told apart. Filtered on the name: the
    # bare form answers "exists" for the doctype's own name.
    if not frappe.db.exists("Member", {"name": member_name}):
        frappe.logger().error(f"Member {member_name} not found")
        return False

    # Get the user making the request as a member. #1546: resolved strictly
    # (Member.user only) -- this whole function is a board-access decision
    # (a board member of the target's chapter may terminate them), with no
    # own-record branch of its own.
    requesting_member = get_member_name_for_board_access(user)
    if not requesting_member:
        frappe.logger().debug(f"User {user} is not a member")
        return False

    # Check if user is a board member of any of the member's chapters.
    # This is an INTERNAL permission-evaluation lookup: we must read the member's
    # chapter memberships to decide whether the requesting user may terminate
    # them, independent of the requesting user's own read rights on Chapter
    # Member. (The previous secure_document_operation wrapper passed a plain dict
    # as the "doc" and gated the lookup behind the requesting user's escalation
    # rights, so board members were wrongly denied — the lookup raised/returned
    # empty and can_terminate_member fell through to False.)
    try:
        # Check ALL chapters the member belongs to, not just the most recent.
        # A board member of ANY of the member's chapters may terminate them;
        # restricting to the single most-recently-joined chapter wrongly denied
        # board members of the member's other chapters.
        member_chapters = frappe.get_all(
            "Chapter Member",
            filters={"member": member_name, "enabled": 1},
            fields=["parent"],
            order_by="chapter_join_date desc",
        )
    except Exception as e:
        frappe.logger().error(f"Permission evaluation query failed for member {member_name}: {str(e)}")
        return False
    # Seats on a deactivated Chapter Role confer nothing (#3286, #3183 class), which
    # Chapter.is_board_member does not look at.
    from verenigingen.services.chapter.chapter_utils import get_active_seat_chapters

    # A failing lookup raises: the caller is refused by the error, not by a swallowed False.
    seat_chapters = set(get_active_seat_chapters(requesting_member))
    if seat_chapters.intersection(mc.parent for mc in member_chapters):
        return True

    # Beyond its own chapters a seat reaches other members only from the national board chapter, and
    # only at level Financial or Admin; a national seat of level Basic has what any chapter seat has
    # (the branch above). No national chapter answers False. A failing lookup here raises, as the seat
    # lookup above does (the older Chapter Member lookup above still answers False on an error).
    if _holds_national_financial_or_admin_seat(user):
        return True

    frappe.logger().debug(f"User {user} does not have termination permission for member {member_name}")
    return False


def can_access_termination_functions(user=None):
    """Check if user can access general termination functions"""
    if not user:
        user = frappe.session.user

    # System managers and Association managers always can
    user_roles = frappe.get_roles(user)
    if _has_admin_access(user_roles, Roles.ADMIN_PAIR):
        return True

    # Check if user is a board member of any chapter. #1546: resolved
    # strictly (Member.user only) -- this whole function is a board-access
    # decision with no own-record branch of its own.
    requesting_member = get_member_name_for_board_access(user)
    if not requesting_member:
        return False

    # Check for active board positions
    volunteer_records = frappe.get_all("Volunteer", filters={"member": requesting_member}, fields=["name"])

    for volunteer_record in volunteer_records:
        board_positions = get_seats_with_active_role(volunteer_record.name)

        if board_positions:
            return True

    return False


def get_chapter_member_permission_query(user):
    """Permission query for Chapter Member doctype"""
    if not user:
        user = frappe.session.user

    # Admin roles get full access
    if _has_admin_access(frappe.get_roles(user)):
        return ""

    # Allow users to see Chapter Member records for:
    # 1. Their own member record
    # 2. Chapters where they have board access
    requesting_member = get_member_name_for_board_access(user)
    if not requesting_member:
        return "1=0"  # No access if not a member

    # Get chapters where user has board access. #1546: resolved strictly
    # (Member.user only), as is `requesting_member` above (#2205).
    user_chapters = []
    board_member = get_member_name_for_board_access(user)
    volunteer_records = (
        frappe.get_all("Volunteer", filters={"member": board_member}, fields=["name"]) if board_member else []
    )

    for volunteer_record in volunteer_records:
        board_positions = get_seats_with_active_role(volunteer_record.name)

        for position in board_positions:
            if position.chapter not in user_chapters:
                user_chapters.append(position.chapter)

    # Build permission filter (escape values to prevent SQL injection)
    conditions = [f"`tabChapter Member`.member = {frappe.db.escape(requesting_member)}"]  # Own records

    if user_chapters:
        escaped_chapters = [frappe.db.escape(chapter) for chapter in user_chapters]
        chapter_conditions = " OR ".join(
            [f"`tabChapter Member`.parent = {chapter}" for chapter in escaped_chapters]
        )
        conditions.append(f"({chapter_conditions})")  # Board access chapters

    return f"({' OR '.join(conditions)})"


def get_termination_permission_query(user):
    """
    Permission query for Membership Termination Request doctype
    Chapter Board Members can only see termination requests for their chapter members
    """
    if not user:
        user = frappe.session.user

    # Admin roles get full access
    if _has_admin_access(frappe.get_roles(user)):
        return ""

    # The list must show a row exactly when has_membership_termination_request_permission
    # allows reading it, so it takes its chapters from the same two helpers: the Chapter
    # Board Member role, live board seats (_check_chapter_board_access), and an enabled,
    # Active Chapter Member row (_is_member_in_chapters). A national board member sees
    # national-chapter requests through their national seat like any other seat; the
    # configured national chapter grants nothing by itself.
    if Roles.CHAPTER_BOARD_MEMBER not in frappe.get_roles(user):
        return "1=0"

    # #1546: strict (Member.user only) identity; this query has no own-record branch.
    requesting_member = get_member_name_for_board_access(user)
    if not requesting_member:
        return "1=0"  # No access if not a member

    from verenigingen.services.chapter.chapter_utils import get_active_seat_chapters

    user_chapters = get_active_seat_chapters(requesting_member)
    if not user_chapters:
        return "1=0"  # No access if not on any board

    # Return filter to only show termination requests for members in their chapters
    escaped_chapters = [frappe.db.escape(chapter) for chapter in user_chapters]
    chapter_filter = " OR ".join([f"cm.parent = {chapter}" for chapter in escaped_chapters])

    return f"""EXISTS (
        SELECT 1 FROM `tabMember` m
        JOIN `tabChapter Member` cm ON cm.member = m.name
        WHERE m.name = `tabMembership Termination Request`.member
        AND cm.enabled = 1
        AND cm.status = 'Active'
        AND ({chapter_filter})
    )"""


def has_membership_termination_request_permission(doc, user=None, ptype=None):
    """
    Direct permission check for Membership Termination Request doctype
    Chapter Board Members can create, read, and write termination requests for their chapter members
    """
    if not user:
        user = frappe.session.user

    frappe.logger().debug(
        f"Checking Membership Termination Request permissions for user {user} with roles {frappe.get_roles(user)}"
    )

    user_roles = frappe.get_roles(user)

    # Admin roles always have access
    if _has_admin_access(user_roles):
        return True

    # Get the member being terminated
    termination_member = (
        doc.member
        if hasattr(doc, "member")
        else frappe.db.get_value(
            "Membership Termination Request", doc if isinstance(doc, str) else doc.name, "member"
        )
    )

    if not termination_member:
        frappe.logger().debug(f"Could not determine member from termination request: {doc}")
        return False

    # Chapter Board Members - can access termination requests for members in their chapters
    if Roles.CHAPTER_BOARD_MEMBER in user_roles:
        try:
            has_access = _check_chapter_board_access(user, termination_member)
            frappe.logger().debug(
                f"Chapter board access for user {user} to termination member {termination_member}: {has_access}"
            )
            return has_access
        except Exception as e:
            frappe.log_error(f"Error checking chapter board member termination request permissions: {str(e)}")
            return False

    # No access for other roles
    frappe.logger().debug(f"User {user} has no appropriate role for Membership Termination Request access")
    return False


def get_user_chapter_board_positions(user_member):
    """
    Get all active board positions for a user across all chapters.
    A seat on a deactivated Chapter Role confers nothing (#2958).
    Returns list of dicts with chapter_name, chapter_role, and permissions_level
    """
    try:
        positions = frappe.db.sql(
            """
            SELECT
                cbm.parent as chapter_name,
                cbm.chapter_role,
                cr.permissions_level,
                cr.role_name
            FROM `tabChapter Board Member` cbm
            JOIN `tabChapter Role` cr ON cbm.chapter_role = cr.name
            JOIN `tabVolunteer` v ON cbm.volunteer = v.name
            WHERE v.member = %s
            AND cbm.is_active = 1
            AND cr.is_active = 1
            ORDER BY cbm.parent, cr.permissions_level
        """,
            user_member,
            as_dict=True,
        )
        return positions
    except Exception as e:
        frappe.log_error(f"Error getting user board positions: {str(e)}")
        return []


def assign_chapter_board_role(user_email):
    """
    Automatically assign Chapter Board Member role to users with active board positions
    This should be called when chapter board positions are created/updated
    """
    from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
    from verenigingen.verenigingen.doctype.chapter.managers import BoardAccessWithdrawalError

    try:
        # Get user's member record. #1546: resolved strictly (Member.user
        # only) -- this decides whether to GRANT or REMOVE the Chapter Board
        # Member ROLE itself, which is a board-access decision like any other;
        # granting it via an email match would let a User inherit an unrelated
        # Member's board seat's role. Deliberately NOT an early `return False`
        # when no strictly-linked member is found: a user who currently holds
        # the role only through an email match must fall through to the
        # "no board positions" branch below and have the role REMOVED, not be
        # left holding it forever because this function gave up early.
        user_member = get_member_name_for_board_access(user_email)
        if not user_member:
            frappe.logger().debug(f"No member record found for user {user_email} via user link")

        # Check if user has any active board positions
        board_positions = get_user_chapter_board_positions(user_member) if user_member else []

        if board_positions:
            # User has board positions, ensure they have the Chapter Board Member role
            if not DocumentExistenceValidator.check_document_exists(
                "Has Role", {"parent": user_email, "role": Roles.CHAPTER_BOARD_MEMBER}
            ):
                # Add role via direct child table insert
                # NOTE: We use direct insert rather than loading/saving User doc to avoid
                # triggering validation on ALL existing user roles (which causes issues like
                # "Could not find Row #7: Role: Bank Reconciliation User")
                # validator-skip: child-table-direct-insert (intentional - see comment above)
                #
                # SECURITY JUSTIFICATION: ignore_permissions=True is acceptable here because:
                # 1. This is a system operation triggered by business events (board position changes)
                # 2. Only assigns a specific role (Verenigingen Chapter Board Member) - not arbitrary roles
                # 3. Assignment based on validated business logic (active board positions)
                # 4. Comprehensive audit logging below for security compliance
                # 5. Function is not directly exposed as API - called internally from hooks
                frappe.get_doc(
                    {
                        "doctype": "Has Role",
                        "parent": user_email,
                        "parenttype": "User",
                        "parentfield": "roles",
                        "role": Roles.CHAPTER_BOARD_MEMBER,
                    }
                    # Security: Internal hook function - protected by has_permission check on Chapter Board Member doc
                ).insert(ignore_permissions=True)

                # Audit log for security
                frappe.logger().info(
                    f"SECURITY AUDIT: Added Chapter Board Member role to {user_email} "
                    f"based on active board positions - User: {frappe.session.user}"
                )

                # Clear permission cache so new role takes effect immediately
                frappe.clear_cache(user=user_email)

                return True
            else:
                frappe.logger().debug(f"User {user_email} already has Chapter Board Member role")
                return True
        else:
            # User has no board positions, remove the role if they have it
            if DocumentExistenceValidator.check_document_exists(
                "Has Role", {"parent": user_email, "role": Roles.CHAPTER_BOARD_MEMBER}
            ):
                try:
                    _withdraw_chapter_board_access(user_email, user_member)
                except (BoardAccessWithdrawalError, *NON_RESUMABLE_DB_ERRORS):
                    raise
                except Exception as e:
                    # #2718: ANY other failure here (a ValidationError from User.save, a TypeError)
                    # leaves the board access attached. The catch-all below would log it and return
                    # False ("nothing to remove"), so refuse in the type every caller already handles.
                    frappe.log_error(
                        title="Board access withdrawal failed",
                        message=f"Withdrawing Chapter Board Member access of {user_email}: "
                        f"{e.__class__.__name__}: {e}\n{frappe.get_traceback()}",
                    )
                    raise BoardAccessWithdrawalError(
                        frappe._("Board access of User {0} could not be withdrawn: {1}").format(
                            user_email, f"{e.__class__.__name__}: {e}"
                        )
                    ) from e
                frappe.logger().info(f"Removed Chapter Board Member role from {user_email}")
                return True
            else:
                frappe.logger().debug(f"User {user_email} doesn't have Chapter Board Member role to remove")
                return False

    except BoardAccessWithdrawalError:
        # A failed WITHDRAWAL must reach the caller (#1953, #702): logging it and returning
        # False reads as "nothing to remove" while the user keeps the board access.
        raise
    except NON_RESUMABLE_DB_ERRORS:
        raise  # a deadlock/lock-wait leaves the transaction unusable: never read as "False"
    except Exception as e:
        frappe.log_error(f"Error assigning chapter board role to {user_email}: {str(e)}")
        return False


def _withdraw_chapter_board_access(user_email, user_member):
    """Withdraw a seatless user's board role AND the role profile that would re-grant it (#702).

    User.populate_role_profile_roles resets ``roles`` to the attached profiles' roles on every
    save, so deleting the Has Role row alone is undone by the next User.save(). Same order as
    BoardManager.flush_pending_board_profile_syncs: profile first, then the role, then a
    post-condition that raises, because a withdrawal that did not withdraw must be loud (#1953).
    """
    from verenigingen.verenigingen.doctype.chapter.managers import BoardAccessWithdrawalError

    if user_member:
        _withdraw_via_profile_sync(user_email, user_member)
    else:
        # No Member.user link (an email-only holder, or the OLD user of a Member.user re-link):
        # the calculator derives nothing for this user, so the sync cannot run for it.
        _strip_board_profiles_and_role(user_email)

    frappe.clear_cache(user=user_email)
    # Same shape as BoardManager._assert_board_access_withdrawn (#1953): the board role may
    # legitimately survive through ANOTHER profile (a manual Treasurer or National one), so
    # only a profile the SYNC owns that is still attached is a failed withdrawal.
    still_attached = _sync_owned_board_profiles_attached(user_email)
    if still_attached:
        raise BoardAccessWithdrawalError(
            frappe._("Board membership of {0} ended but role profile(s) {1} are still attached.").format(
                user_email, ", ".join(still_attached)
            )
        )


def _sync_owned_board_profiles_attached(user_email):
    """Board-conferring profiles still on the user that the sync granted (and so must withdraw).

    The recorded sync-granted set is authoritative; only when nothing was ever recorded (None,
    the bootstrap case) do the built-in profiles count as ours.
    """
    from verenigingen.services.member.account.user_role_profile_calculator import (
        BUILTIN_PROFILES,
        get_user_role_profiles,
        read_sync_granted_profiles,
    )

    recorded = read_sync_granted_profiles(user_email)
    owned = BUILTIN_PROFILES if recorded is None else set(recorded)
    return [p for p in get_user_role_profiles(user_email) if p in owned and _profile_confers_board_role(p)]


def _withdraw_via_profile_sync(user_email, user_member):
    """The sanctioned two steps for a user with a Member: recalculate the profile, then drop the role."""
    from verenigingen.services.member.account.user_role_profile_calculator import sync_user_role_profile
    from verenigingen.verenigingen.doctype.chapter.managers import BoardAccessWithdrawalError
    from verenigingen.verenigingen.doctype.chapter_board_member.chapter_board_member import (
        withdraw_board_member_role_if_unseated,
    )

    # allow_disabled: this only ever downgrades, and a disabled account still holds its profile.
    # A deadlock/lock-wait is re-raised by the sync itself for every caller (#1888).
    result = sync_user_role_profile(user_email, allow_disabled=True)
    if not result.get("success"):
        raise BoardAccessWithdrawalError(
            frappe._(
                "Board access of User {0} could not be withdrawn because its role profile could not be "
                "recalculated: {1}. Fix or remove the invalid role row on that User, then try again."
            ).format(user_email, result.get("error"))
        )
    for volunteer in frappe.get_all("Volunteer", filters={"member": user_member}, pluck="name"):
        withdraw_board_member_role_if_unseated(volunteer)


def _strip_board_profiles_and_role(user_email):
    """Drop the board-conferring profiles the sync owns, and the board role, from an unlinked User."""
    from verenigingen.services.member.account.user_role_profile_calculator import (
        _has_multi_profile_support,
        get_user_role_profiles,
        read_sync_granted_profiles,
        record_sync_granted_profiles,
    )

    user_doc = frappe.get_doc("User", user_email)
    drop = _sync_owned_board_profiles_attached(user_email)

    for row in [r for r in user_doc.roles if r.role == Roles.CHAPTER_BOARD_MEMBER]:
        user_doc.roles.remove(row)
    if drop:
        held = get_user_role_profiles(user_email)
        keep = [p for p in held if p not in drop]
        if _has_multi_profile_support():
            user_doc.set("role_profiles", [{"role_profile": p} for p in keep])
        record_sync_granted_profiles(
            user_doc, [p for p in (read_sync_granted_profiles(user_email) or []) if p not in drop]
        )
        user_doc.role_profile_name = keep[0] if keep else None
    # Security: ignore_permissions is safe here. This is an internal hook/maintenance path whose
    # outcome derives only from the user's own (absent) board seats, never from the caller, and it
    # only ever removes the board role and the sync-granted board profiles.
    user_doc.save(ignore_permissions=True)


def _profile_confers_board_role(profile):
    if not frappe.db.exists("Role Profile", profile):
        return False
    return any(
        r.role == Roles.CHAPTER_BOARD_MEMBER for r in frappe.get_cached_doc("Role Profile", profile).roles
    )


def update_all_chapter_board_roles():
    """
    Update Chapter Board Member roles for all users based on their current board positions
    This can be run as a maintenance function
    """
    from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
    from verenigingen.verenigingen.doctype.chapter.managers import BoardAccessWithdrawalError

    try:
        # Get all users with active board positions
        board_members = frappe.db.sql(
            """
            SELECT DISTINCT m.user, m.email
            FROM `tabChapter Board Member` cbm
            JOIN `tabVolunteer` v ON cbm.volunteer = v.name
            JOIN `tabMember` m ON v.member = m.name
            WHERE cbm.is_active = 1
            AND m.user IS NOT NULL
            AND m.user != ''
        """,
            as_dict=True,
        )

        success_count = 0
        for member in board_members:
            user_email = member.user or member.email
            if user_email and assign_chapter_board_role(user_email):
                success_count += 1

        # Also check for users who should have the role removed. #1546:
        # delegate entirely to assign_chapter_board_role, which now resolves
        # the role-holder's board seat strictly (Member.user only) and
        # removes the role when none is found that way -- including a user
        # who currently holds it ONLY through an email match. A pre-check
        # here using the (fallback-inclusive) get_member_name_for_user would
        # skip calling assign_chapter_board_role for exactly that user,
        # silently keeping their role forever instead of letting this
        # maintenance run correct it.
        failed = []
        for user_email in _users_with_chapter_board_role():
            _withdraw_for_sweep(user_email, failed)

        frappe.logger().info(f"Updated chapter board roles for {success_count} users")
        if failed:
            # Every user was attempted first, so one bad account cannot shield the others; the
            # failure is still loud because a withdrawal that did not withdraw must not read
            # as "N users updated" (#702, #1953).
            raise BoardAccessWithdrawalError(
                frappe._("Board access was not withdrawn for: {0}").format(", ".join(failed))
            )
        return success_count

    except (BoardAccessWithdrawalError, *NON_RESUMABLE_DB_ERRORS):
        raise
    except Exception as e:
        frappe.log_error(f"Error updating all chapter board roles: {str(e)}")
        return 0


def _withdraw_for_sweep(user_email, failed):
    """One user's turn in the sweep: a refusal is collected in ``failed``, never allowed to abort the rest."""
    from frappe.database import savepoint

    from verenigingen.verenigingen.doctype.chapter.managers import BoardAccessWithdrawalError

    if not frappe.db.exists("User", user_email):
        # An orphan Has Role row (its User was deleted) has nothing to withdraw from.
        frappe.log_error(
            title="Chapter board sweep: orphan Has Role row",
            message=f"Has Role '{Roles.CHAPTER_BOARD_MEMBER}' points at missing User {user_email}; skipped.",
        )
        return
    # The savepoint undoes this user's half-done writes when the withdrawal is refused; a
    # deadlock/lock-wait is not caught by it and propagates, as it must.
    withdrawn = False
    with savepoint(catch=BoardAccessWithdrawalError):
        assign_chapter_board_role(user_email)
        withdrawn = True
    if not withdrawn:
        failed.append(user_email)


def _users_with_chapter_board_role():
    """Return user emails that currently hold the Chapter Board Member role."""
    rows = frappe.db.sql(
        "SELECT parent as user_email FROM `tabHas Role` WHERE role = %s AND parenttype = 'User'",
        Roles.CHAPTER_BOARD_MEMBER,
        as_dict=True,
    )
    return [r.user_email for r in rows]


def get_volunteer_permission_query(user):
    """Permission query for Volunteer doctype - Enhanced for better volunteer management"""
    if not user:
        user = frappe.session.user

    # Admin roles get full access
    user_roles = frappe.get_roles(user)
    if _has_admin_access(user_roles, Roles.VOLUNTEER_ADMIN_ROLES):
        return ""

    # Get requesting user's member record
    requesting_member = get_member_name_for_board_access(user)
    if not requesting_member:
        return "1=0"  # No access if not a member

    # Chapter-wide access is gated on the (genuinely-assigned) board/chapter roles.
    # Team-leader access is NOT role-gated — see the team block below.
    chapter_management_roles = [
        Roles.VOLUNTEER_COORDINATOR,
        Roles.CHAPTER_MANAGER,
        Roles.CHAPTER_BOARD_MEMBER,
    ]

    conditions = []

    # Always allow access to own volunteer records (escape to prevent SQL injection)
    conditions.append(f"`tabVolunteer`.member = {frappe.db.escape(requesting_member)}")

    # Board members / chapter managers can access volunteers in their chapters.
    if any(role in user_roles for role in chapter_management_roles):
        # Board members can access volunteers in their chapters (using cached function)
        user_chapter_names = get_user_chapter_memberships_cached(user, get_cache_key())

        if user_chapter_names:
            # Escape each chapter name (Chapter uses prompt-based naming, so names
            # are user-controlled — raw interpolation would be SQL-injectable).
            # frappe.db.escape() adds the surrounding quotes.
            chapter_list = ", ".join(frappe.db.escape(c) for c in user_chapter_names)
            conditions.append(
                f"""
                `tabVolunteer`.member IN (
                    SELECT cm.member
                    FROM `tabChapter Member` cm
                    WHERE cm.parent IN ({chapter_list})
                      AND cm.enabled = 1
                      AND cm.status = 'Active'
                )
            """
            )

    # Team leaders can access volunteers in teams they lead. This is derived from the
    # team data (an is_team_leader Team Role on an active membership) and is NOT gated
    # on a role: production never assigns the "Team Leader" role, so a role gate would
    # make it dead. The query self-limits — a non-leader's user_teams is empty and
    # nothing is added.
    user_teams = frappe.db.sql(
        """
        SELECT DISTINCT tm.parent
        FROM `tabTeam Member` tm
        JOIN `tabVolunteer` v ON tm.volunteer = v.name
        JOIN `tabTeam Role` tr ON tm.team_role = tr.name
        WHERE v.member = %s AND tm.status = 'Active'
        AND tr.is_team_leader = 1
    """,
        (requesting_member,),
        as_dict=True,
    )

    if user_teams:
        # Escape each team name (Team names are user-controlled via team_name).
        # frappe.db.escape() adds the surrounding quotes.
        team_list = ", ".join(frappe.db.escape(t.parent) for t in user_teams)
        conditions.append(
            f"""
            `tabVolunteer`.name IN (
                SELECT tm.volunteer
                FROM `tabTeam Member` tm
                WHERE tm.parent IN ({team_list}) AND tm.status = 'Active'
            )
        """
        )

    # Join conditions with OR
    if len(conditions) > 1:
        return f"({' OR '.join(conditions)})"
    else:
        return conditions[0] if conditions else "1=0"


def get_team_member_permission_query(user):
    """Permission query for Team Member doctype"""
    if not user:
        user = frappe.session.user

    # Admin roles get full access
    if _has_admin_access(frappe.get_roles(user), Roles.VOLUNTEER_ADMIN_ROLES):
        return ""

    # Get requesting user's member and volunteer records
    requesting_member = get_member_name_for_board_access(user)
    if not requesting_member:
        return "1=0"  # No access if not a member

    requesting_volunteer = get_volunteer_for_member(requesting_member)
    if not requesting_volunteer:
        return "1=0"  # No access if not a volunteer

    # Users can view team members for teams where they are members themselves
    # This allows team members to see other members of their teams
    user_teams = frappe.db.sql(
        """
        SELECT DISTINCT parent
        FROM `tabTeam Member`
        WHERE volunteer = %s AND is_active = 1
    """,
        requesting_volunteer,
    )

    if not user_teams:
        return "1=0"  # No access if not a member of any team

    # Escape team names to prevent SQL injection (defense in depth)
    team_names = [frappe.db.escape(team[0]) for team in user_teams]
    team_filter = " OR ".join([f"`tabTeam Member`.parent = {team}" for team in team_names])

    return f"({team_filter})"


def _amended_from_is_allowed(doc, user, ptype):
    """A claim may be created, or re-pointed, only at an ``amended_from`` the user may read (#3035).

    Frappe checks that the link exists, never that the user may see it, so a member could amend a
    stranger's cancelled claim onto their own employee. This runs from the create/write permission
    check because Frappe validates links BEFORE any validate hook, and answers "not found" for an
    unknown id only; here an unknown and a forbidden id take one path and leave one refusal.
    Admins never reach it (they return earlier); ``ignore_permissions`` never calls the check.
    """
    source = doc.get("amended_from")
    if not source:
        return True
    if doc.get("name") and source == frappe.db.get_value("Expense Claim", doc.name, "amended_from"):
        return True  # stored link, unchanged: a legacy link is not re-judged on any later check

    stored = frappe.db.get_value("Expense Claim", source, ["employee", "custom_chapter"], as_dict=True)
    if not stored:
        # Equaliser, not a lookup: for an existing source has_expense_claim_permission reads its
        # employee's user; an unknown id skips that read, so repeat one query of the same shape here.
        # It must mirror that extra query, or an unknown and a forbidden id differ in query count.
        frappe.db.get_value("Employee", "", "user_id")
    return bool(stored) and has_expense_claim_permission(stored, user)


def has_expense_claim_permission(doc, user=None, ptype=None):
    """Permission check for Expense Claim doctype

    Grants access to:
    - Admins (System Manager, HR Manager, Verenigingen Administrator, Treasurer, National Board Member).
      Plain Verenigingen Staff is NOT one: Staff approves as an Expense Approver, scoped to the
      chapters they sit on the board of, claims they are the designated approver of, and their own (#1606)
    - Expense Approvers: Can see expense claims for chapters they are board members of
    - Employees: Can see their own expense claims
    """
    if not user:
        user = frappe.session.user

    user_roles = frappe.get_roles(user)

    # Admin roles can see all
    if _has_admin_access(user_roles, Roles.EXPENSE_CLAIM_FULL_ACCESS_ROLES):
        return True

    if (
        not isinstance(doc, str)
        and ptype in ("create", "write")
        and not _amended_from_is_allowed(doc, user, ptype)
    ):
        return False

    # Get expense claim chapter
    if isinstance(doc, str):
        expense_chapter = frappe.db.get_value("Expense Claim", doc, "custom_chapter")
        expense_employee = frappe.db.get_value("Expense Claim", doc, "employee")
    else:
        expense_chapter = getattr(doc, "custom_chapter", None)
        expense_employee = getattr(doc, "employee", None)

    # Employees can see their own expense claims
    if expense_employee:
        employee_user = frappe.db.get_value("Employee", expense_employee, "user_id")
        if employee_user == user:
            return True

    # Expense approvers can see expense claims for their chapters
    if Roles.EXPENSE_APPROVER in user_roles:
        from verenigingen.services.chapter.chapter_utils import get_user_accessible_chapters
        from verenigingen.services.volunteer.expense_approval_limits import (
            has_national_financial_seat,
            is_view_only_seat,
        )

        # A Financial seat on the national board acts on every chapter's claims (#1715)
        if has_national_financial_seat(user):
            return True

        # National expense claims are intentionally not attributed to a chapter
        # (custom_chapter is empty). Their approvers are the board of the configured
        # national_board_chapter, so resolve that as the effective chapter for the
        # access check.
        effective_chapter = expense_chapter
        if not effective_chapter:
            effective_chapter = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")

        if effective_chapter:
            accessible_chapters = get_user_accessible_chapters(
                user, admin_roles=Roles.EXPENSE_CLAIM_FULL_ACCESS_ROLES
            )

            # None means admin access (already handled above)
            if accessible_chapters is None:
                return True

            # Check if effective chapter is in accessible list
            if accessible_chapters and effective_chapter in accessible_chapters:
                return True

            # Basic seats are view-only (#1716): read, never change or decide
            if is_view_only_seat(user, effective_chapter):
                return _view_only_seat_allows(doc, ptype, user, effective_chapter)

    return False


# What a view-only (Basic) seat may do to a claim; ptype None is the form's overall permission probe
_VIEW_ONLY_PTYPES = (None, "read", "select", "print", "email", "report", "export")


def _view_only_seat_allows(doc, ptype, user, chapter):
    """Read-family rights only. A refused change of a loaded claim says WHY: the refusal is for a
    claim the user can read (they hold a seat on its chapter), so it tells nothing about one they
    cannot; a claim they hold no seat on is refused silently, as an unknown one is."""
    from frappe import _

    if ptype in _VIEW_ONLY_PTYPES:
        return True
    if not isinstance(doc, str):
        frappe.msgprint(view_only_seat_message(chapter), title=_("View-only board seat"), indicator="red")
    return False


def view_only_seat_message(chapter):
    from frappe import _

    return _(
        "You hold a Basic board seat on chapter {0}. A Basic seat can view the chapter's expense claims "
        "but cannot change, approve or reject them. Ask an Admin or Financial board member of the "
        "chapter."
    ).format(chapter)


def get_expense_claim_permission_query(user):
    """Permission query for Expense Claim doctype - limits records to those the user can access

    Filters for:
    - Admins: All records (no filter)
    - Expense Approvers: Expense claims for chapters they are board members of
    - Employees: Their own expense claims
    """
    if not user:
        user = frappe.session.user

    user_roles = frappe.get_roles(user)

    # Admin roles see all
    if _has_admin_access(user_roles, Roles.EXPENSE_CLAIM_FULL_ACCESS_ROLES):
        return ""

    conditions = []

    # Employees can see their own expense claims
    employee_name = frappe.db.get_value("Employee", {"user_id": user}, "name")
    if employee_name:
        conditions.append(f"`tabExpense Claim`.employee = {frappe.db.escape(employee_name)}")

    # Expense Approvers can see expense claims for their chapters
    if Roles.EXPENSE_APPROVER in user_roles:
        from verenigingen.services.chapter.chapter_utils import get_user_accessible_chapters
        from verenigingen.services.volunteer.expense_approval_limits import has_national_financial_seat

        # A Financial seat on the national board sees every chapter's claims (#1715)
        if has_national_financial_seat(user):
            return ""

        # Basic seats read their chapter's claims too (#1716), though they cannot change them
        accessible_chapters = get_user_accessible_chapters(
            user,
            required_permission_levels=["Admin", "Financial", "Basic"],
            admin_roles=Roles.EXPENSE_CLAIM_FULL_ACCESS_ROLES,
        )

        # None means admin access (already handled above)
        if accessible_chapters is None:
            return ""

        # Add chapter filter for accessible chapters
        if accessible_chapters:
            chapter_names = [frappe.db.escape(ch) for ch in accessible_chapters]
            conditions.append(f"`tabExpense Claim`.custom_chapter IN ({','.join(chapter_names)})")

            # National expense claims have no custom_chapter; board members of the
            # configured national_board_chapter approve them, so include unattributed
            # claims for them.
            national_chapter = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
            if national_chapter and national_chapter in accessible_chapters:
                conditions.append(
                    "(`tabExpense Claim`.custom_chapter IS NULL " "OR `tabExpense Claim`.custom_chapter = '')"
                )

    if conditions:
        return f"({' OR '.join(conditions)})"

    # Users without proper roles see no records
    return "1=0"


# Roles that get the Verenigingen tile on the desk's Apps screen. Narrower than who may open the
# workspace on purpose: "Verenigingen Volunteer" carries desk access, so every volunteer is a System
# User and a desk-access gate would show the tile to all of them. ("Verenigingen Member" has none
# since #2860; members are Website Users.)
# "Verenigingen Member Manager" exists only as a site-created role; it is listed so it is not lost.
APPS_SCREEN_ROLES = frozenset(
    {
        Roles.SYSTEM_MANAGER,
        Roles.VERENIGINGEN_ADMIN,
        Roles.VERENIGINGEN_STAFF,
        Roles.FINANCIAL_MANAGER,
        Roles.AUDITOR,
        Roles.CHAPTER_BOARD_MEMBER,
        "Verenigingen Treasurer",
        "Verenigingen National Board Member",
        "Verenigingen Member Manager",
    }
)


def check_app_permission():
    """`has_permission` for the `add_to_apps_screen` hook: whether this user sees the tile."""
    return bool(APPS_SCREEN_ROLES.intersection(frappe.get_roles()))


# --- Membership Application Submission (#1765) ---------------------------------------------
# Read follows ANY active board seat on the application's chapter, exactly as reading a pending
# applicant's Member does (has_member_permission -> get_user_chapter_memberships_cached).
# Approving or rejecting needs an Admin-level seat and is decided by chapter_security
# (can_user_manage_application_record), not here: this hook only scopes who SEES a row.


def _seat_chapters_for_application_read(user):
    """ "all" for admin/staff/national board and for a seat in the configured national board chapter
    (#1868: that seat read every pending application before applications became their own record),
    else the chapters of every active seat."""
    from verenigingen.services.chapter.chapter_security import get_user_manageable_chapters

    if get_user_manageable_chapters(user) == "all":
        return "all"
    chapters = get_user_chapter_memberships_cached(user, get_cache_key())
    national = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
    if national and national in chapters:
        return "all"
    return chapters


def get_application_permission_query(user):
    """List scope: all applications for admins, those of the seat chapters for a board member,
    nothing for anyone else (a MAS with no chapter is therefore admin-only)."""
    if not user:
        user = frappe.session.user
    chapters = _seat_chapters_for_application_read(user)
    if chapters == "all":
        return ""
    if not chapters:
        return "1=0"
    quoted = ", ".join(frappe.db.escape(chapter) for chapter in chapters)
    return f"`tabMembership Application Submission`.`chapter` IN ({quoted})"


def has_application_permission(doc, user=None, ptype=None):
    """Document scope, read-only for board members; the list query above and this agree."""
    if not user:
        user = frappe.session.user
    chapters = _seat_chapters_for_application_read(user)
    if chapters == "all":
        return True
    if ptype not in ("read", "select"):
        return False
    chapter = frappe.db.get_value("Membership Application Submission", doc.name, "chapter")
    return bool(chapter) and chapter in chapters


# Contact scope ------------------------------------------------------------------------------
# Users who hold one of the two scoped roles list and read their own Contact, plus Contacts
# linked to Members they may already read; everyone else keeps the access they have always had.
_CONTACT_SCOPED_ROLES = frozenset({"Employee Self Service", Roles.CHAPTER_BOARD_MEMBER})
_CONTACT_FULL_ACCESS_ROLES = Roles.ADMIN_ROLES | frozenset(
    {
        Roles.WEBHOOK_USER,
        "Verenigingen Public Document Creator",
        "Accounts Manager",
        "Sales Manager",
        "Sales Master Manager",
        "Purchase Manager",
        "Purchase Master Manager",
        "Maintenance Manager",
    }
)


def _contact_access_is_own_only(user):
    roles = set(frappe.get_roles(user))
    return bool(roles & _CONTACT_SCOPED_ROLES) and not roles & _CONTACT_FULL_ACCESS_ROLES


def get_contact_permission_query(user):
    """List scope for Contact: unchanged for everyone except users limited to their own Contact.

    A limited user lists (a) the Contact whose ``user`` is theirs and (b) a Contact linked by a
    Dynamic Link row to a Member that the app's own Member list rule shows them. Neither leg
    follows a field the caller can edit on their own records: ``Contact.user`` and the link rows
    can only be written by someone who may write that Contact."""
    if not user:
        user = frappe.session.user
    if not _contact_access_is_own_only(user):
        return ""
    conditions = [f"`tabContact`.`user` = {frappe.db.escape(user)}"]
    member_scope = get_member_permission_query(user)
    if member_scope:
        conditions.append(
            "`tabContact`.`name` IN (SELECT dl.`parent` FROM `tabDynamic Link` dl "
            "WHERE dl.`parenttype` = 'Contact' AND dl.`link_doctype` = 'Member' "
            f"AND dl.`link_name` IN (SELECT `tabMember`.`name` FROM `tabMember` WHERE {member_scope}))"
        )
    return "(" + " OR ".join(conditions) + ")"


_CONTACT_LINKED_READ_PTYPES = ("read", "select", "report")


def has_contact_permission(doc, user=None, ptype=None):
    """Document scope for Contact; agrees with get_contact_permission_query. It can only refuse.

    Own Contact (``user`` is the caller): every right the DocPerm gives. A Contact linked to a
    Member the caller may read under the Member rules: read only. Anything else: refused."""
    if not user:
        user = frappe.session.user
    if not _contact_access_is_own_only(user):
        return True
    if not doc.get("name") or doc.is_new():
        return True  # nothing stored yet: the doctype's own create rule decides
    if doc.get("user") == user:
        return True
    if ptype not in _CONTACT_LINKED_READ_PTYPES:
        return False
    return any(
        frappe.has_permission("Member", "read", doc=member, user=user)
        for member in _members_linked_to_contact(doc.name)
    )


def _members_linked_to_contact(contact_name):
    return frappe.get_all(
        "Dynamic Link",
        filters={"parenttype": "Contact", "parent": contact_name, "link_doctype": "Member"},
        pluck="link_name",
    )


# Sales Invoice scope ----------------------------------------------------------------------------
# A chapter board seat reads (and runs the Overdue Member Payments report and the dues charts over)
# the invoices of the chapters where it holds an ACTIVE seat, plus its own member's, nothing else.
# Its own member's includes an invoice that names no Member, on a Customer that member alone holds (#2493).
# The grant is `read` and `report` on the board role (CORE_GRANTS); this pair narrows it. It binds a
# user whose Sales Invoice read comes from the board role alone, also when that user holds Staff (a
# national seat): Staff has no Sales Invoice row of its own. Fail closed: only another role whose
# row gives UNRESTRICTED read lifts the limit (accounts, treasurer, webhook, administrators), or a live
# Financial or Admin seat on the national board chapter (Chapter Role.permissions_level), who then reads the
# invoices that belong to a member, of every chapter. A row
# restricted to the owner, and a row for a role every seat holds anyway, do not.
BOARD_PROFILE = "Verenigingen Chapter Board Member"
_ROLES_EVERY_USER_HOLDS = frozenset({"All", "Guest", "Desk User"})


def _sales_invoice_unrestricted_readers():
    profile_roles = frappe.get_all(
        "Has Role", {"parenttype": "Role Profile", "parent": BOARD_PROFILE}, pluck="role"
    )
    if not profile_roles:
        # Cannot say which roles every seat holds, so no other role may lift the limit (fail closed). A
        # database error here is not caught: the read is refused.
        return set()
    return _unrestricted_reader_roles(
        frappe.get_meta("Sales Invoice").permissions, _ROLES_EVERY_USER_HOLDS | set(profile_roles)
    )


def _unrestricted_reader_roles(permission_rows, every_seat_holds):
    """Roles, other than the board role, whose permission row gives plain unrestricted read."""
    return {
        perm.role
        for perm in permission_rows
        if cint(perm.read)
        and not cint(perm.permlevel)
        and not cint(perm.if_owner)
        and perm.role != Roles.CHAPTER_BOARD_MEMBER
        and perm.role not in every_seat_holds
    }


def _sales_invoice_board_scope(user):
    """None: not a reader limited to the board grant. "own": limited to the user's own seats' chapters.
    "all": board-grant reader whose national Financial or Admin seat lifts the limit (read only)."""
    if user == "Administrator":  # holds every role, the board role included
        return None
    roles = set(frappe.get_roles(user))
    if Roles.CHAPTER_BOARD_MEMBER not in roles:
        return None
    if roles & _sales_invoice_unrestricted_readers():
        return None
    return "all" if _holds_national_financial_or_admin_seat(user) else "own"


def _sales_invoice_access_is_board_scoped(user):
    return _sales_invoice_board_scope(user) == "own"


def _holds_national_financial_or_admin_seat(user):
    """Whether `user` holds an active seat on the national board chapter whose Chapter Role has
    permissions_level Financial or Admin. Only those seats see the invoices of all chapters; a role cannot
    say so, the seat does. The level is read from the seat on the NATIONAL chapter only (the expense approval
    helper), so an Admin seat elsewhere counts for nothing. Basic, an empty or unknown level, and a seat on a
    deactivated Chapter Role do not lift. Fails closed: no national chapter answers False, and a database
    error is not caught (the read is refused)."""
    from verenigingen.services.volunteer.expense_approval_limits import get_seat_permission_levels

    national_chapter = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
    if not national_chapter:
        return False
    return bool(get_seat_permission_levels(user, national_chapter) & {"Financial", "Admin"})


def _board_invoice_member_condition(user, member_column):
    """(sql, params): `member_column` IN the members of the user's ACTIVE seat chapters, or the user's own
    Member (Member.user only, #1546). Placeholders only; the caller binds or escapes the params."""
    seat_member = get_member_name_for_board_access(user)
    chapters = _get_board_chapters_for_member(seat_member) if seat_member else []
    condition, params = "m.`user` = %s", [user]
    if chapters:
        marks = ", ".join(["%s"] * len(chapters))
        condition += (
            " OR m.`name` IN (SELECT cm.`member` FROM `tabChapter Member` cm"
            " JOIN `tabMember` mm ON mm.`name` = cm.`member`"
            f" WHERE cm.`parent` IN ({marks}) AND cm.enabled = 1"
            " AND (cm.status = 'Active' OR (cm.status = 'Pending' AND mm.`application_status` = 'Pending'))"
            " AND mm.`status` NOT IN ('Quit', 'Banned', 'Deceased'))"
        )
        params += chapters
    return f"{member_column} IN (SELECT m.`name` FROM `tabMember` m WHERE {condition})", params


def _own_unnamed_invoice_condition(user, invoice):
    """(sql, params): `invoice` (table or alias) names no Member and is on the Customer of the user's own
    Member, who alone holds that Customer. The same rule by which the payment APIs let a member pay it
    (#2493); (None, []) when the user has no such Customer."""
    own = frappe.db.get_value("Member", {"user": user}, ["name", "customer"], as_dict=True)
    if not own or not member_solely_holds_customer(own.name, own.customer):
        return None, []
    return f"(IFNULL({invoice}.`member`, '') = '' AND {invoice}.`customer` = %s)", [own.customer]


def _sales_invoice_scope_condition(user, scope, invoice):
    """(sql, params) for the invoices a board-limited user reads; `invoice` is the table or its alias.
    One rule for the list and for a single document."""
    if scope == "all":
        sql, params = f"IFNULL({invoice}.`member`, '') != ''", []
    else:
        sql, params = _board_invoice_member_condition(user, f"{invoice}.`member`")
    own_sql, own_params = _own_unnamed_invoice_condition(user, invoice)
    if own_sql:
        return f"({sql} OR {own_sql})", params + own_params
    return sql, params


def get_sales_invoice_permission_query(user):
    """List scope for Sales Invoice: unchanged except for a user limited to the board grant. An invoice
    without a Member link is not listed, also for a seat that sees every chapter, unless it is the user's
    own (_own_unnamed_invoice_condition)."""
    if not user:
        user = frappe.session.user
    scope = _sales_invoice_board_scope(user)
    if scope is None:
        return ""
    sql, params = _sales_invoice_scope_condition(user, scope, "`tabSales Invoice`")
    return sql % tuple(frappe.db.escape(param) for param in params)


def has_sales_invoice_permission(doc, user=None, ptype=None):
    """Document scope for Sales Invoice; agrees with get_sales_invoice_permission_query. It can only
    refuse: a limited user reads (never writes) an invoice in scope. The member is read from the stored
    row, never from the document the client sent."""
    if not user:
        user = frappe.session.user
    scope = _sales_invoice_board_scope(user)
    if scope is None:
        return True
    if not doc.get("name") or doc.is_new():
        return True  # nothing stored yet: the doctype's own create rule decides
    if ptype not in ("read", "select", "report"):
        return False  # the board grant is read only, also where the national seat lifts the chapter limit
    sql, params = _sales_invoice_scope_condition(user, scope, "si")
    return bool(
        frappe.db.sql(
            f"SELECT 1 FROM `tabSales Invoice` si WHERE si.`name` = %s AND {sql} LIMIT 1",
            [doc.name, *params],
        )
    )


# Customer and Supplier lookup scope -------------------------------------------------------------
# Stock roles give volunteer, team and board profiles `select` on Customer and Supplier so that link
# fields work, without any `read`. A user in that position looks up the Customer of a Member that
# the Member list rule already shows them. They look up no Supplier, unless they read Purchase
# Invoices (the national board profile), in which case the Supplier lookup is left as it is.
# The rule keys on permission rows, not on role names: any role whose row gives plain read (staff,
# accounts, sales, purchase, administrators) leaves the user unrestricted. Two things such a user
# had before stay: rows they own, where a read row restricted to the owner says so, and rows named
# in a User Permission of theirs.
def _has_read_row(doctype, user, if_owner=False):
    """Whether one of the user's roles has a permlevel-0 read row on `doctype`: a plain one, or with
    `if_owner` one restricted to the owner. Read from the cached meta, no query of its own."""
    roles = set(frappe.get_roles(user))
    return any(
        cint(perm.read)
        and not cint(perm.permlevel)
        and bool(cint(perm.if_owner)) == if_owner
        and perm.role in roles
        for perm in frappe.get_meta(doctype).permissions
    )


def _looks_up_by_select_only(doctype, user):
    """Whether none of the user's roles gives plain `read` on `doctype`, so that whatever they list
    comes from `select`. A row at a higher permlevel or restricted to the owner does not count."""
    return user != "Administrator" and not _has_read_row(doctype, user)


def _rows_kept_for_select_only(doctype, user):
    """SQL legs for the rows a select-only user keeps whatever the scope says: their own rows when a
    read row restricted to the owner covers them, and rows a User Permission names."""
    table = f"`tab{doctype}`"
    legs = []
    if _has_read_row(doctype, user, if_owner=True):
        legs.append(f"{table}.`owner` = {frappe.db.escape(user)}")
    from frappe.permissions import get_user_permissions

    permitted = [row.get("doc") for row in get_user_permissions(user).get(doctype, [])]
    if permitted:
        legs.append(f"{table}.`name` IN ({', '.join(frappe.db.escape(name) for name in permitted)})")
    return legs


def _stored_row_is_in_scope(doctype, name, condition):
    """The list condition applied to one stored row, so that list and document rule cannot disagree.
    The condition's literals come from frappe.db.escape, which writes them for a query that is run
    with parameters; the name is therefore passed as one."""
    return bool(
        frappe.db.sql(
            f"SELECT 1 FROM `tab{doctype}` WHERE `name` = %(name)s AND {condition} LIMIT 1", {"name": name}
        )
    )


def get_customer_permission_query(user):
    """List scope for Customer: unchanged for a user with a read right. A user with `select` alone
    lists the Customers of the Members that get_member_permission_query shows them."""
    if not user:
        user = frappe.session.user
    if not _looks_up_by_select_only("Customer", user):
        return ""
    member_scope = get_member_permission_query(user)
    if not member_scope:
        return ""  # sees every Member (administrators): nothing to narrow
    legs = [
        "`tabCustomer`.`name` IN (SELECT `tabMember`.`customer` FROM `tabMember` "
        f"WHERE `tabMember`.`customer` IS NOT NULL AND {member_scope})"
    ]
    return "(" + " OR ".join(legs + _rows_kept_for_select_only("Customer", user)) + ")"


def has_customer_permission(doc, user=None, ptype=None):
    """Document scope for Customer; agrees with get_customer_permission_query. It can only refuse."""
    if not user:
        user = frappe.session.user
    if not doc.get("name") or doc.is_new():
        return True  # nothing stored yet: the doctype's own create rule decides
    condition = get_customer_permission_query(user)
    return not condition or _stored_row_is_in_scope("Customer", doc.name, condition)


def get_supplier_permission_query(user):
    """List scope for Supplier: unchanged for a user with a read right, and for a user who reads
    Purchase Invoices. Anyone else with `select` alone lists no Supplier beyond the rows they keep."""
    if not user:
        user = frappe.session.user
    if not _looks_up_by_select_only("Supplier", user) or _has_read_row("Purchase Invoice", user):
        return ""
    legs = _rows_kept_for_select_only("Supplier", user)
    return "(" + " OR ".join(legs) + ")" if legs else "1=0"


def has_supplier_permission(doc, user=None, ptype=None):
    """Document scope for Supplier; agrees with get_supplier_permission_query. It can only refuse."""
    if not user:
        user = frappe.session.user
    if not doc.get("name") or doc.is_new():
        return True  # nothing stored yet: the doctype's own create rule decides
    condition = get_supplier_permission_query(user)
    return not condition or _stored_row_is_in_scope("Supplier", doc.name, condition)
