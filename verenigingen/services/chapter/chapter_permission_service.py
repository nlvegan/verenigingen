# Copyright (c) 2025, Frappe Technologies and contributors
# For license information, please see license.txt

"""
ChapterPermissionService - Permission checking and access control for Chapters

This service centralizes all permission logic for Chapter documents, providing
consistent security validation across list views, document access, and API endpoints.

Extracted from chapter.py:
- get_chapter_permission_query_conditions() - Lines 746-787 (42 LOC)
- has_chapter_permission() - Lines 790-834 (45 LOC)
- Permission checks in get_board_memberships() - Lines 903-949 (47 LOC)
- Permission checks in get_chapter_board_history() - Lines 996-1018 (23 LOC)
Total extraction: ~157 LOC + helper methods

Architecture:
- Static methods for stateless permission checking
- Centralized admin role checking
- Centralized volunteer/member resolution
- Consistent permission patterns across all chapter operations
- Zero permission bypasses - all checks explicit

Security Model:
- Admin roles (System Manager, Verenigingen Administrator) have full access
- Board members can access their own chapters
- Regular members have read-only access to published chapters
- Row-level security enforced - board member role alone insufficient
- Explicit permission checks required for all operations

Dependencies:
- frappe.db for permission queries
- frappe.get_roles for role checking
"""

from typing import TYPE_CHECKING, List, Optional, Tuple

import frappe
from frappe import _

from verenigingen.services.infrastructure.base_service import StatelessService
from verenigingen.utils.board_seat import get_seats_with_active_role
from verenigingen.utils.constants import Roles
from verenigingen.utils.service_logger import get_service_logger

if TYPE_CHECKING:
    from frappe.model.document import Document

# Module-level counterpart to BaseService.logger, for the module-level helpers
# below that are not methods on the service. Same domain and prefix, so their
# messages land in the same file and read the same way.
_logger = get_service_logger("verenigingen.services", prefix="ChapterPermissionService")


class ChapterPermissionService(StatelessService):
    """
    Service for managing Chapter permission checking and access control.

    This service handles:
    - List view permission queries (query conditions)
    - Document-level permission checking (row-level security)
    - API endpoint permission validation
    - Board member access verification
    - Member information access control
    """

    # ========================================================================
    # ADMIN ROLE CONSTANTS
    # ========================================================================

    ADMIN_ROLES = tuple(Roles.ADMIN_PAIR)
    STAFF_ROLES = tuple(Roles.ADMIN_ROLES)
    BOARD_MEMBER_ROLE = "Verenigingen Chapter Board Member"
    MEMBER_ROLE = "Verenigingen Member"

    def __init__(self) -> None:
        """Initialize the chapter permission service."""
        super().__init__(service_name="ChapterPermissionService")

    # ========================================================================
    # QUERY PERMISSION METHODS
    # ========================================================================

    def get_permission_query_conditions(self, user: Optional[str] = None) -> str:
        """Get permission query conditions for Chapters in list views.

        This method controls which chapters appear in list views based on
        user roles and board membership. Used by Frappe's permission system.

        Args:
            user: User to check permissions for (defaults to session user)

        Returns:
            SQL WHERE clause conditions for chapter queries

        Examples:
            Admin users: "" (no restrictions)
            Board members: "(name IN ('Chapter1', 'Chapter2') OR published = 1)"
            Regular users: "published = 1"
        """
        try:
            if not user:
                user = frappe.session.user

            # Admin users see all chapters
            if self._is_admin_user(user):
                return ""

            user_roles = frappe.get_roles(user)

            # Board members see their chapters + published chapters
            if self.BOARD_MEMBER_ROLE in user_roles:
                board_chapters = self._get_user_board_chapters(user)
                if board_chapters:
                    # Use frappe.db.escape() to prevent SQL injection (follows codebase pattern)
                    escaped_names = [frappe.db.escape(c) for c in board_chapters]
                    return f"(`tabChapter`.name IN ({','.join(escaped_names)}) OR `tabChapter`.published = 1)"

            # Regular users and members see only published chapters
            return "`tabChapter`.published = 1"

        except Exception as e:
            self.logger.error(f"Error in chapter permission query: {str(e)}")
            # Fail safe - show only published chapters on error
            return "`tabChapter`.published = 1"

    # ========================================================================
    # DOCUMENT PERMISSION METHODS
    # ========================================================================

    def has_chapter_permission(
        self, doc: "Document", ptype: str = "read", user: Optional[str] = None
    ) -> bool:
        """Control document-level access to specific Chapter.

        Provides row-level security ensuring board members can only access
        their own chapters. Without this, any user with board member role
        could access ALL chapters.

        Args:
            doc: Chapter document to check permission for
            ptype: Permission type (read, write, delete, submit, cancel)
            user: User to check permission for (defaults to session user)

        Returns:
            True if user has specified permission on document, False otherwise

        Security Note:
            This method enforces row-level security. Role permissions alone
            are insufficient - users must be explicitly associated with the
            chapter through board membership or other relationships.
        """
        if not user:
            user = frappe.session.user

        user_roles = frappe.get_roles(user)

        # Admin roles always have full access
        if self._is_admin_or_staff(user_roles):
            return True

        # Service accounts (webhooks, background jobs) defer to standard Frappe DocPerm
        from verenigingen.permissions import _check_service_account_permission

        service_result = _check_service_account_permission(user, "Chapter", ptype)
        if service_result is not None:
            return service_result

        # Check board member access (full access to their chapters)
        if self.BOARD_MEMBER_ROLE in user_roles:
            if self._is_user_board_member_of_chapter(user, doc.name):
                return True
            # Board member role but NOT on this chapter's board - explicitly deny
            self._log_permission_denial(user, doc.name, ptype, "board_member_not_on_chapter")
            return False

        # Regular members have read-only access to published chapters
        if self.MEMBER_ROLE in user_roles:
            if ptype == "read":
                return True
            # Explicitly deny write operations for regular members
            if ptype in ["write", "delete", "submit", "cancel"]:
                self._log_permission_denial(user, doc.name, ptype, "member_write_denied")
                return False

        # Default deny - never delegate to role permissions alone
        # Row-level security requires explicit permission grant
        self._log_permission_denial(user, doc.name, ptype, "no_explicit_permission")
        return False

    # ========================================================================
    # API PERMISSION METHODS
    # ========================================================================

    def can_user_view_member_board_info(self, member_name: str, user: Optional[str] = None) -> bool:
        """Check if user can view board information for a member.

        Used by get_board_memberships() API to validate access.

        Args:
            member_name: Member to check board info access for
            user: User requesting access (defaults to session user)

        Returns:
            True if user can view board info, False otherwise

        Access Rules:
            - Admins can view all board info
            - Users can view their own board info
            - Board members can view info for members in their chapters
        """
        if not user:
            user = frappe.session.user

        user_roles = frappe.get_roles(user)

        # Admins have full access
        if self._is_admin_user(user_roles):
            return True

        # Users can view their own board info
        current_member = frappe.db.get_value("Member", {"user": user}, "name")
        if current_member == member_name:
            return True

        # Board members can view info for members in their chapters
        if current_member:
            return self._has_shared_chapter_access(current_member, member_name)

        return False

    def can_user_view_chapter_board_history(self, chapter_name: str, user: Optional[str] = None) -> bool:
        """Check if user can view board history for a chapter.

        Used by get_chapter_board_history() API to validate access.

        Args:
            chapter_name: Chapter to check board history access for
            user: User requesting access (defaults to session user)

        Returns:
            True if user can view board history, False otherwise

        Access Rules:
            - Admins can view all board history
            - Board members of the chapter can view its history
        """
        if not user:
            user = frappe.session.user

        user_roles = frappe.get_roles(user)

        # Admins have full access
        if self._is_admin_user(user_roles):
            return True

        # Board members of this chapter can view its history
        return self._is_user_board_member_of_chapter(user, chapter_name)

    # ========================================================================
    # HELPER METHODS (Private)
    # ========================================================================

    def _is_admin_user(self, user_or_roles) -> bool:
        """Check if user has admin role.

        Args:
            user_or_roles: Either user email or list of roles

        Returns:
            True if user has System Manager or Verenigingen Administrator role
        """
        if isinstance(user_or_roles, str):
            roles = frappe.get_roles(user_or_roles)
        else:
            roles = user_or_roles

        return any(role in self.ADMIN_ROLES for role in roles)

    def _is_admin_or_staff(self, user_or_roles) -> bool:
        """Check if user has admin or staff role.

        Args:
            user_or_roles: Either user email or list of roles

        Returns:
            True if user has admin or staff role
        """
        if isinstance(user_or_roles, str):
            roles = frappe.get_roles(user_or_roles)
        else:
            roles = user_or_roles

        return any(role in self.STAFF_ROLES for role in roles)

    def _get_member_and_volunteer(self, user: str) -> Tuple[Optional[str], Optional[str]]:
        """Get member and volunteer records for a user.

        Args:
            user: User email

        Returns:
            Tuple of (member_name, volunteer_name), either can be None
        """
        member = frappe.db.get_value("Member", {"user": user}, "name")
        volunteer = None
        if member:
            volunteer = frappe.db.get_value("Volunteer", {"member": member}, "name")
        return member, volunteer

    def _get_user_board_chapters(self, user: str) -> List[str]:
        """Get list of chapters where user is an active board member.

        Args:
            user: User email

        Returns:
            List of chapter names
        """
        member, volunteer = self._get_member_and_volunteer(user)
        if not volunteer:
            return []

        # A seat on a deactivated Chapter Role confers nothing (#3349).
        seats = get_seats_with_active_role(volunteer)
        return list(dict.fromkeys(seat.chapter for seat in seats))

    def _is_user_board_member_of_chapter(self, user: str, chapter_name: str) -> bool:
        """Check if user is an active board member of specific chapter.

        Args:
            user: User email
            chapter_name: Chapter to check

        Returns:
            True if user is active board member of chapter
        """
        member, volunteer = self._get_member_and_volunteer(user)
        if not volunteer:
            return False

        # A seat on a deactivated Chapter Role confers nothing (#3349).
        return bool(get_seats_with_active_role(volunteer, chapter=chapter_name))

    def _has_shared_chapter_access(self, requesting_member: str, target_member: str) -> bool:
        """Check if requesting member has board access to any of target member's chapters.

        Used to determine if a board member can view another member's information.

        Args:
            requesting_member: Member requesting access
            target_member: Member whose info is being accessed

        Returns:
            True if requesting member is board member of any chapter where target is member
        """
        # Get chapters where target member belongs
        target_chapters = frappe.db.sql(
            """
            SELECT parent FROM `tabChapter Member`
            WHERE member = %s AND enabled = 1
            """,
            (target_member,),
            as_dict=True,
        )

        if not target_chapters:
            return False

        # Get volunteer for requesting member
        requesting_volunteer = frappe.db.get_value("Volunteer", {"member": requesting_member}, "name")
        if not requesting_volunteer:
            return False

        # Get chapters where requesting member is board member
        requesting_board_chapters = frappe.db.sql(
            """
            SELECT parent FROM `tabChapter Board Member`
            WHERE volunteer = %s AND is_active = 1
            """,
            (requesting_volunteer,),
            as_dict=True,
        )

        if not requesting_board_chapters:
            return False

        # Check for intersection
        target_chapter_set = {ch.parent for ch in target_chapters}
        requesting_chapter_set = {ch.parent for ch in requesting_board_chapters}

        return bool(target_chapter_set & requesting_chapter_set)

    def _log_permission_denial(self, user: str, chapter: str, ptype: str, reason: str):
        """Log permission denial for audit trail.

        Args:
            user: User who was denied
            chapter: Chapter name
            ptype: Permission type requested
            reason: Denial reason code
        """
        self.logger.info(
            f"Chapter permission denied: user={user}, chapter={chapter}, "
            f"permission={ptype}, reason={reason}"
        )


def get_chapter_permission_service() -> ChapterPermissionService:
    """Get singleton instance of ChapterPermissionService."""
    return ChapterPermissionService()


def volunteer_has_active_board_seat(volunteer: Optional[str], chapter: str) -> bool:
    """True when the volunteer holds an active seat on an ACTIVE Chapter Role of the chapter.

    A seat on a deactivated Chapter Role is not board membership (#3135, #3315, #2958). Keyed by VOLUNTEER; a member-keyed counterpart
    (`has_active_board_seat(member_name, chapter_name)`, chapter_utils) is coming in #3317 and the two are to
    be consolidated later. The
    inner join also drops a seat whose role row no longer exists (fail closed).
    """
    if not volunteer:
        return False

    return bool(
        frappe.db.sql(
            """
            SELECT cbm.name
            FROM `tabChapter Board Member` cbm
            JOIN `tabChapter Role` cr ON cr.name = cbm.chapter_role
            WHERE cbm.parent = %s AND cbm.volunteer = %s
                AND cbm.is_active = 1 AND cr.is_active = 1
            LIMIT 1
            """,
            (chapter, volunteer),
        )
    )


def get_user_board_chapters(user: Optional[str] = None) -> List[dict]:
    """Chapters a user may act on in board-facing portal pages, with region and role.

    Returns dicts carrying at least ``chapter_name`` and ``region``; the board-member path
    additionally returns ``chapter_role``, ``from_date``, ``to_date`` and ``is_active``.

    An empty list always means "no chapters", never "the lookup failed" - a database
    error propagates rather than being reported as no access. See the except clause.

    Admin *and staff* roles (``Roles.ADMIN_ROLES``) short-circuit to every chapter. This is
    deliberately broader than ``get_permission_query_conditions()``, which grants all-chapter
    visibility only to ``Roles.ADMIN_PAIR`` and restricts staff to published chapters. Keep
    that difference in mind before reusing this for list-view permissions.

    Previously duplicated in templates/pages/chapter_dashboard.py and
    templates/pages/volunteer/skills.py, which had silently diverged on exactly this role set
    (see docs/audits/2026-07-17-portal-pages-code-quality-audit.md, LIVE-1).

    AUTHORIZATION SCOPE - read before widening the role set again.
    This function is not merely a page helper. Nine whitelisted endpoints in
    verenigingen/api/chapter_dashboard_api.py import it via templates.pages.chapter_dashboard
    and take it as their chapter gate: get_chapter_member_emails, get_active_members_count,
    get_pending_applications_count, get_board_members_count, get_new_members_count,
    get_filed_expense_claims_count, get_approved_expense_claims_count,
    get_volunteer_expenses_count and quick_approve_application - plus
    chapter_dashboard.get_chapter_dashboard_data, which exposes financial_summary,
    dues_payment_status, member_overview, pending_actions and board_documents for the chapter.
    For the eight read endpoints it is the ONLY chapter check: the @high_security_api /
    @standard_api decorators gate on tier, not chapter, and authorization_policy.py grants
    Roles.VERENIGINGEN_STAFF the HIGH/MEDIUM/LOW levels - so for them what this returns is the
    access-control decision.

    Historical note - get_chapter_member_emails used to bypass this gate entirely. Its
    decorator stack had @cached(ttl=300) innermost, so a cache hit returned before the body's
    check ran, and the cache key (performance_utils.py::cached) carries no user while
    CacheManager._cache is process-wide. Any caller clearing the HIGH tier therefore read any
    warmed chapter's member emails for 5 minutes - demonstrated on production data with a board
    member of another chapter (110 addresses). Fixed 2026-07-17 by caching only the
    chapter-scoped query (_fetch_chapter_member_emails) and keeping the access check in the
    whitelisted caller; regression-tested in tests/services/test_chapter_board_chapters.py.
    Keep permission checks OUT of cached callables.

    Staff being included here is therefore an explicit owner decision (2026-07-17): staff act
    as read-only administrators over all chapters, including member email addresses via
    get_chapter_member_emails. Mutating actions remain closed because they take a second gate -
    quick_approve_application requires get_user_board_role().permissions.can_approve_members, and
    get_user_board_role() has no staff branch, so it returns None for staff. That is a load-
    bearing safety property; tests/services/test_chapter_board_chapters.py pins it.
    """
    from frappe.query_builder import DocType, Order

    from verenigingen.utils.constants import Roles

    if not user:
        user = frappe.session.user

    if any(role in Roles.ADMIN_ROLES for role in frappe.get_roles(user)):
        chapters = frappe.get_all("Chapter", fields=["name", "region"], order_by="name")
        return [{"chapter_name": ch["name"], "region": ch.get("region")} for ch in chapters]

    # Resolve the member strictly (Member.user link ONLY). #1546 maintainer ruling:
    # board identity is Member.user only, full stop, for every board permission
    # check -- this function is the chapter gate for the nine whitelisted endpoints
    # documented above, so it is squarely one of them.
    #
    # This used to fall back to Member.email when `strict_user_link` was left at
    # its old default (False), which admits a User who merely SHARES an email
    # address with a Member they are not linked to: on this database 126 Members
    # have an email equal to an existing User while their `user` field is empty or
    # points elsewhere, and for one of them that Member's volunteer holds an active
    # board seat. That was already narrower than plain "email fallback" reasoning
    # would suggest is safe, and permissions.assign_chapter_board_role /
    # get_member_name_for_board_access now apply the same strict rule everywhere
    # else, so this function no longer has a legitimate reason to differ. The
    # `strict_user_link` parameter is removed rather than merely defaulted to
    # True: no caller ever asked for the fallback, and leaving the option in place
    # would be a standing footgun against the ruling's "full stop".
    member = frappe.db.get_value("Member", {"user": user}, "name")
    if not member:
        return []

    volunteer = frappe.db.get_value("Volunteer", {"member": member}, "name")
    if not volunteer:
        return []

    ChapterBoardMember = DocType("Chapter Board Member")
    Chapter = DocType("Chapter")
    ChapterRole = DocType("Chapter Role")

    try:
        # A seat on a deactivated Chapter Role confers nothing (#3315, #3183/#2958): the inner
        # join drops it, and also a seat whose role row no longer exists (fail closed).
        query = (
            frappe.qb.from_(ChapterBoardMember)
            .inner_join(Chapter)
            .on(ChapterBoardMember.parent == Chapter.name)
            .inner_join(ChapterRole)
            .on(ChapterBoardMember.chapter_role == ChapterRole.name)
            .select(
                ChapterBoardMember.parent.as_("chapter_name"),
                Chapter.region,
                ChapterBoardMember.chapter_role,
                ChapterBoardMember.from_date,
                ChapterBoardMember.to_date,
                ChapterBoardMember.is_active,
            )
            .where(
                (ChapterBoardMember.volunteer == volunteer)
                & (ChapterBoardMember.is_active == 1)
                & (ChapterRole.is_active == 1)
            )
            .orderby(ChapterBoardMember.from_date, order=Order.desc)
            .distinct()
        )
        return query.run(as_dict=True)
    except Exception:
        # Log to disk, then propagate. Returning [] here would report an outage as
        # "no chapters", which for the endpoints listed above is the authorization
        # answer - indistinguishable from a genuine empty result.
        #
        # frappe.log_error() alone is not enough: the failure that actually occurs
        # here is a MariaDB deadlock (1213), which rolls the transaction back and
        # takes the Error Log row with it, leaving no trace anywhere. See
        # docs/plans/2026-06-09-order-dependence-tail-handoff.md. The service logger
        # writes to sites/<site>/logs, which survives the rollback.
        #
        # Re-raising is also the only safe option after a deadlock: the transaction
        # is already dead, so continuing to query against it is meaningless.
        _logger.error(
            "get_user_board_chapters failed for user %s (volunteer %s)", user, volunteer, exc_info=True
        )
        raise
