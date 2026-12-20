# Copyright (c) 2025, Frappe Technologies and contributors
# For license information, please see license.txt

"""
MemberUserAccountService - User account creation for members

This service handles user account creation logic for members that was previously
in the Member DocType class. It provides direct user creation without the
request/approval workflow of AccountCreationManager.

Extracted from:
- Member.create_user() - lines 1485-1552 (68 LOC)

Architecture:
- Direct user creation (no request workflow)
- Dutch naming convention support
- Secure document operations
- Role and module assignment
- Ownership transfer

ERROR HANDLING PATTERN: OperationResult Pattern
===============================================
API method returns OperationResult[str] with type-safe error handling.
Never throws exceptions - all errors returned as OperationResult.fail().

Public API Methods:
- create_member_user_account: Returns OperationResult[str] (username created/linked)
- validate_member_for_user_account: Returns MemberAccountValidationResult
- bulk_create_user_accounts: Returns BulkAccountCreationResult

Migration Status: ✅ COMPLETE (2025-12-09)
- API method migrated from dict-based to OperationResult pattern
- All security features and document operations preserved
- Type-safe error handling with comprehensive metadata
- Added validation and bulk creation methods (migrated from member_account_service.py)

Legacy Methods (still throw exceptions):
- create_user_for_member: Direct user creation (throws ValidationError)
- create_user_account_if_needed: UNWIRED legacy path (logs errors, doesn't throw).
  Was called from a dead Member.after_save(); account provisioning now goes through
  the Account Creation Request queue. Do not re-wire it — see member.py.

See: docs/patterns/OPERATION_RESULT_PATTERN.md
"""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Union

import frappe
from frappe import _
from frappe.utils import escape_html

from verenigingen.services.infrastructure.base_service import StatelessService
from verenigingen.services.member.account.member_role_service import get_member_role_service
from verenigingen.utils.dutch_name_utils import get_full_last_name
from verenigingen.utils.member_utils import get_volunteer_for_member
from verenigingen.utils.operation_result import OperationResult
from verenigingen.utils.secure_operations import secure_document_operation
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

if TYPE_CHECKING:
    from frappe.model.document import Document


# =============================================================================
# Dataclasses for Validation and Bulk Operations
# =============================================================================


@dataclass
class MemberAccountValidationResult:
    """
    Result of validating a member for user account creation.

    This provides pre-flight validation before attempting account creation,
    identifying issues that would cause creation to fail.

    Attributes:
        valid: Whether the member is ready for user account creation
        issues: List of specific issues preventing account creation
        member_name: Name of the member being validated
        member_email: Email of the member (if present)
        existing_user: Username if a user with this email already exists
        duplicate_member: Member name if email is used by another member

    Examples:
        >>> result = service.validate_member_for_user_account(member_doc)
        >>> if not result.valid:
        ...     print(f"Cannot create account: {'; '.join(result.issues)}")
    """

    valid: bool
    issues: List[str] = field(default_factory=list)
    member_name: str = ""
    member_email: str = ""
    existing_user: Optional[str] = None
    duplicate_member: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for API responses."""
        result = {
            "valid": self.valid,
            "issues": self.issues,
            "member_name": self.member_name,
        }
        if self.member_email:
            result["member_email"] = self.member_email
        if self.existing_user:
            result["existing_user"] = self.existing_user
        if self.duplicate_member:
            result["duplicate_member"] = self.duplicate_member
        return result


@dataclass
class BulkAccountCreationDetail:
    """
    Detail record for a single member in bulk account creation.

    Attributes:
        member: Member name/ID
        status: One of "success", "failed", "skipped"
        user: Username created/linked (if successful)
        action: "created_new" or "linked_existing" (if successful)
        reason: Reason for skip (if skipped)
        error: Error message (if failed)
    """

    member: str
    status: str  # "success", "failed", "skipped"
    user: Optional[str] = None
    action: Optional[str] = None
    reason: Optional[str] = None
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        result = {"member": self.member, "status": self.status}
        if self.user:
            result["user"] = self.user
        if self.action:
            result["action"] = self.action
        if self.reason:
            result["reason"] = self.reason
        if self.error:
            result["error"] = self.error
        return result


@dataclass
class BulkAccountCreationResult:
    """
    Result of bulk user account creation operation.

    This provides comprehensive tracking of bulk operations, including
    success/failure/skip counts and detailed results for each member.

    Attributes:
        total: Total number of members processed
        success: Number of successful account creations
        failed: Number of failed attempts
        skipped: Number of members skipped (validation failures)
        details: List of BulkAccountCreationDetail for each member
        stopped_early: Whether processing was stopped due to continue_on_error=False

    Examples:
        >>> result = service.bulk_create_user_accounts(member_names)
        >>> print(f"Created {result.success}/{result.total} accounts")
        >>> for detail in result.details:
        ...     if detail.status == "failed":
        ...         print(f"  {detail.member}: {detail.error}")
    """

    total: int = 0
    success: int = 0
    failed: int = 0
    skipped: int = 0
    details: List[BulkAccountCreationDetail] = field(default_factory=list)
    stopped_early: bool = False

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for API responses."""
        return {
            "total": self.total,
            "success": self.success,
            "failed": self.failed,
            "skipped": self.skipped,
            "details": [d.to_dict() for d in self.details],
            "stopped_early": self.stopped_early,
        }

    def add_success(self, member: str, user: str, action: str) -> None:
        """Record a successful account creation."""
        self.success += 1
        self.details.append(
            BulkAccountCreationDetail(member=member, status="success", user=user, action=action)
        )

    def add_failed(self, member: str, error: str) -> None:
        """Record a failed account creation."""
        self.failed += 1
        self.details.append(BulkAccountCreationDetail(member=member, status="failed", error=error))

    def add_skipped(self, member: str, reason: str) -> None:
        """Record a skipped member."""
        self.skipped += 1
        self.details.append(BulkAccountCreationDetail(member=member, status="skipped", reason=reason))


class MemberUserAccountService(StatelessService):
    """
    Service for creating user accounts for members.

    This service handles the direct creation of user accounts without the
    request/approval workflow, suitable for:
    - Manual member-to-user conversion
    - Quick user account creation from Member form
    - API-driven account creation
    """

    def __init__(self) -> None:
        """Initialize the member user account service."""
        super().__init__(service_name="MemberUserAccountService")

    def create_user_for_member(
        self,
        member_doc: "Document",
        send_welcome_email: bool = True,
        silent: bool = False,
    ) -> tuple:
        """
        Create a user account for a member.

        This method performs direct user creation with:
        - Email validation
        - Existing user detection and linking
        - Dutch naming convention support
        - Secure user document creation
        - Role and module assignment
        - Ownership transfer to new user

        Args:
            member_doc: Member document object
            send_welcome_email: Whether to send welcome email (default True)
            silent: If True, suppress msgprint messages (for API calls)

        Returns:
            tuple: (username: str, action: str) where action is one of:
                - "already_exists": User was already linked to member
                - "linked_existing": Linked to existing user with same email
                - "created_new": Created new user account

        Raises:
            frappe.ValidationError: If email is missing or user creation fails
        """
        from verenigingen.utils.boolean_utils import cbool

        # Check if user already exists on member
        if member_doc.user:
            if not silent:
                frappe.msgprint(_("User {0} already exists for this member").format(member_doc.user))
            return member_doc.user, "already_exists"

        # Validate required fields are present
        if not member_doc.email:
            frappe.throw(_("Email is required to create a user"))

        if not member_doc.first_name:
            frappe.throw(_("First name is required to create a user"))

        if not member_doc.last_name:
            frappe.throw(_("Last name is required to create a user"))

        # Check if user with this email already exists
        if frappe.db.exists("User", member_doc.email):
            user = frappe.get_doc("User", member_doc.email)
            # Link existing user to member
            member_doc.user = user.name
            member_doc.flags.ignore_validate_update_after_submit = True
            member_doc.flags.ignore_mandatory = False
            member_doc.save()

            # Add member roles to existing user (on top of what it holds, #1294)
            self._add_member_roles_or_tell_staff(user.name, linked_existing=True)

            self._warn_linked_user_disabled(user.name)
            if not silent:
                frappe.msgprint(_("Linked to existing user {0}").format(user.name))
            return user.name, "linked_existing"

        # Create new user document
        user = frappe.new_doc("User")
        user.email = member_doc.email
        user.first_name = member_doc.first_name

        # Handle Dutch naming conventions for User creation
        if getattr(member_doc, "tussenvoegsel", None):  # the record answers it (#780)
            # For Dutch installations, use combined last name with tussenvoegsel
            user.last_name = get_full_last_name(member_doc.last_name, member_doc.tussenvoegsel)
            # Don't use middle_name for User when we have tussenvoegsel
        else:
            # Standard naming for non-Dutch installations or when no tussenvoegsel
            user.last_name = member_doc.last_name
            if member_doc.middle_name:
                user.middle_name = member_doc.middle_name

        user.send_welcome_email = cbool(send_welcome_email)
        user.user_type = "System User"
        user.enabled = 1

        # Secure user creation with explicit permission validation
        user_result = secure_document_operation(
            operation="insert",
            doc=user,
            justification=f"Automated user creation for member {member_doc.name}",
            required_permissions=["User:create"],
        )

        if not user_result.success:
            frappe.throw(_("Failed to create user: {0}").format("; ".join(user_result.errors)))

        # Add member-specific roles after user is created
        self._add_member_roles_or_tell_staff(user.name)

        # Set allowed modules for member users
        get_member_role_service().set_member_user_modules(user.name)

        # Transfer ownership to the member's user account
        # This allows members to view and edit their own records
        if member_doc.owner != user.name:
            original_owner = member_doc.owner
            # Use direct database update to bypass "set only once" validation on owner field
            frappe.db.set_value("Member", member_doc.name, "owner", user.name, update_modified=False)
            member_doc.reload()
            self.logger.info(
                f"Transferred ownership of member {member_doc.name} from {original_owner} to {user.name}"
            )

        # Update user field and save member document with proper validation and audit trail
        # NOTE: member_doc.user must be set (or re-set) here because:
        # - If ownership transfer occurred above, reload() clears unsaved changes
        # - Even without transfer, we need to ensure user field is set before save
        member_doc.user = user.name
        member_doc.flags.ignore_validate_update_after_submit = True
        member_doc.flags.ignore_mandatory = False  # Keep validation
        member_doc.save()

        if not silent:
            frappe.msgprint(_("User {0} created successfully").format(user.name))
        return user.name, "created_new"

    @staticmethod
    def _add_member_roles_or_tell_staff(user_name: str, linked_existing: bool = False) -> None:
        """Add the member profile; when that is refused or fails, tell staff (#3827).

        add_member_roles_to_user catches every error and answers None. The link or approval goes
        ahead anyway (the member record is fine), so a None must never pass silently: staff get a
        message now and ONE staff alert naming the account, to fix by hand (maintainer ruling
        2026-12-04, same pattern as the disabled-account warning, #1294).

        The msgprint reaches only an interactive session. In a background-job approval nobody sees
        it, so the staff alert is the signal there. msgprint renders raw HTML, hence escape_html.
        """
        extra = {"linked_existing": True} if linked_existing else {}
        result = get_member_role_service().add_member_roles_to_user(user_name, **extra)
        if result is not None:
            return
        frappe.msgprint(
            _(
                "The member access could not be added to account {0}. The member is linked, but the account "
                "may not reach the member portal. Staff have been alerted to fix it by hand."
            ).format(escape_html(user_name)),
            indicator="red",
        )
        MemberUserAccountService._alert_staff_member_roles_missing(user_name)

    @staticmethod
    def _alert_staff_member_roles_missing(user_name: str) -> None:
        """The staff alert for #3827. Best effort: the refusal is already in force and the link stands."""
        from verenigingen.utils.notification_helpers import notify_administrators

        try:
            notify_administrators(
                subject=f"Member access NOT added to account {escape_html(user_name)}",
                message=(
                    f"<p>A member was linked to the account <b>{escape_html(user_name)}</b>, but adding the "
                    "member profile to it failed or was refused.</p>"
                    "<p>Action required: check the account's roles and add the Verenigingen Member profile "
                    "by hand. The Error Log may hold the cause; a permission refusal writes no entry.</p>"
                ),
                notification_key="system_alert",
                document_type="User",
                document_name=user_name,
                # staff alerts never go to Administrator (ruling 2026-11-01)
                exclude_users=["Administrator"],
                staff_alert=True,
                requires_action=True,
            )
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception:
            frappe.log_error(title="Member roles staff alert failed", message=frappe.get_traceback())

    @staticmethod
    def _warn_linked_user_disabled(user_name: str) -> None:
        """Tell staff a linked existing account is disabled; linking never re-enables it (#1294)."""
        if not frappe.db.get_value("User", user_name, "enabled"):
            frappe.msgprint(
                _(
                    "The linked account {0} is disabled and stays disabled. Enable it by hand if the member needs access."
                ).format(escape_html(user_name)),
                indicator="orange",
            )

    def create_organization_user_for_member(
        self,
        member_doc: "Document",
        email: str,
        first_name: str,
        last_name: str = "",
        send_welcome_email: bool = True,
    ) -> tuple:
        """Create a user account for a member from explicit account details.

        Unlike create_user_for_member (which uses the member's own email/name),
        this provisions a user with a caller-supplied email and name — used by
        the Member form's "Create Organization User Account" action for
        organization members that need a dedicated org-domain login. It shares
        the same role/module assignment, ownership transfer and member linking.

        Returns:
            tuple: (username, action) where action is "already_exists",
            "linked_existing" or "created_new".
        """
        from verenigingen.utils.boolean_utils import cbool

        if member_doc.user:
            frappe.msgprint(_("User {0} already exists for this member").format(member_doc.user))
            return member_doc.user, "already_exists"

        if not email:
            frappe.throw(_("Email is required to create a user"))
        if not first_name:
            frappe.throw(_("First name is required to create a user"))

        # Link an existing user with this email rather than creating a duplicate
        if frappe.db.exists("User", email):
            existing_user = frappe.get_doc("User", email)
            member_doc.user = existing_user.name
            member_doc.flags.ignore_validate_update_after_submit = True
            member_doc.save()
            self._add_member_roles_or_tell_staff(existing_user.name, linked_existing=True)
            self._warn_linked_user_disabled(existing_user.name)
            frappe.msgprint(_("Linked to existing user {0}").format(existing_user.name))
            return existing_user.name, "linked_existing"

        user = frappe.new_doc("User")
        user.email = email
        user.first_name = first_name
        user.last_name = last_name
        user.send_welcome_email = cbool(send_welcome_email)
        user.user_type = "System User"
        user.enabled = 1

        user_result = secure_document_operation(
            operation="insert",
            doc=user,
            justification=f"Organization user creation for member {member_doc.name}",
            required_permissions=["User:create"],
        )
        if not user_result.success:
            frappe.throw(_("Failed to create user: {0}").format("; ".join(user_result.errors)))

        self._add_member_roles_or_tell_staff(user.name)
        get_member_role_service().set_member_user_modules(user.name)

        # Transfer ownership so the member record is editable by the new account
        if member_doc.owner != user.name:
            frappe.db.set_value("Member", member_doc.name, "owner", user.name, update_modified=False)
            member_doc.reload()

        member_doc.user = user.name
        member_doc.flags.ignore_validate_update_after_submit = True
        member_doc.flags.ignore_mandatory = False
        member_doc.save()

        frappe.msgprint(_("Organization user {0} created successfully").format(user.name))
        return user.name, "created_new"

    def request_user_for_member(
        self,
        member_doc: "Document",
        email: str | None = None,
        first_name: str | None = None,
        last_name: str = "",
        send_welcome_email: bool = True,
    ) -> tuple:
        """The Member form's user-account buttons (#3544): link an existing user, else QUEUE the account.

        Creating the User in the request needs `secure_document_operation` to escalate to a creation user
        with System Manager, which #3544 forbids; the Account Creation Request job creates it instead
        (`queue_member_account_from_admin_button`). With `email` / `first_name` this is the organization
        account of `create_organization_user_for_member`.

        Returns:
            tuple: (username or request name, action) with action "already_exists", "linked_existing" or
            "queued".
        """
        from verenigingen.services.member.account.account_creation_api import (
            queue_member_account_from_admin_button,
        )
        from verenigingen.utils.boolean_utils import cbool

        if member_doc.user:
            return self.create_user_for_member(member_doc, silent=True)  # "already_exists"
        organization = email is not None
        for value, label in (
            (email if organization else member_doc.email, _("Email")),
            (first_name if organization else member_doc.first_name, _("First name")),
            ("x" if organization else member_doc.last_name, _("Last name")),
        ):
            if not value:
                frappe.throw(_("{0} is required to create a user").format(label))
        account_email = email if organization else member_doc.email
        if frappe.db.exists("User", account_email or ""):
            # Linking an existing user creates none; the established paths do exactly that.
            if organization:
                return self.create_organization_user_for_member(
                    member_doc, email, first_name or "", last_name
                )
            return self.create_user_for_member(member_doc, silent=True)
        full_name = f"{first_name} {last_name}".strip() if organization else None
        result = queue_member_account_from_admin_button(
            member_doc.name, email=email, full_name=full_name, send_welcome_email=cbool(send_welcome_email)
        )
        if not result.success:
            frappe.throw(_("Failed to queue the user account: {0}").format("; ".join(result.errors or [])))
        return result.data["request_name"], "queued"

    def create_member_user_account(
        self, member_name: str, send_welcome_email: bool = True
    ) -> OperationResult[str]:
        """
        Create a user account for a member - API-compatible wrapper.

        This is a wrapper around create_user_for_member() that provides:
        - OperationResult return type for type-safe error handling
        - Exception catching (never throws)
        - Silent operation (no msgprint)

        Args:
            member_name: Name/ID of the member document
            send_welcome_email: Whether to send welcome email (default True)

        Returns:
            OperationResult[str]: Username on success with metadata:
                - action: "created_new", "linked_existing", or "already_exists"

        Example:
            >>> result = service.create_member_user_account("Member-001")
            >>> if result.success:
            >>>     print(f"User created: {result.data}")

        Note:
            - Never throws exceptions (returns failed OperationResult)
            - Uses create_user_for_member() internally for full functionality:
              - Dutch naming support (tussenvoegsel)
              - Ownership transfer to new user
              - Proper document save flags for submitted members
            - Uses secure_document_operation for all document operations
        """
        try:
            # Get the member document
            member = frappe.get_doc("Member", member_name)

            # Call the core method with silent=True for API use
            username, action = self.create_user_for_member(
                member_doc=member,
                send_welcome_email=send_welcome_email,
                silent=True,
            )

            # Handle "already_exists" case specially - return as failure for API compatibility
            if action == "already_exists":
                return OperationResult.fail(
                    _("User account already exists for this member"),
                    errors=["User already exists"],
                    user=username,
                    action=action,
                )

            # Success cases: "created_new" or "linked_existing"
            if action == "linked_existing":
                message = _("Linked existing user account to member")
            else:
                message = _("User account created successfully")

            self.logger.info(f"Created/linked user account {username} for member {member_name} ({action})")

            return OperationResult.ok(username, message=message, action=action)

        except Exception as e:
            self.logger.error(
                f"Error creating user account for member {member_name}: {str(e)}", exc_info=True
            )
            return OperationResult.fail(
                _("Failed to create user account: {0}").format(str(e)),
                errors=[str(e)],
                member=member_name,
            )

    def request_member_user_account(
        self, member_name: str, send_welcome_email: bool = True
    ) -> OperationResult[str]:
        """`create_member_user_account` for the Member form's button (#3544): queues the account request
        rather than creating the User in the request. Never throws."""
        try:
            username, action = self.request_user_for_member(
                frappe.get_doc("Member", member_name), send_welcome_email=send_welcome_email
            )
            if action == "already_exists":
                return OperationResult.fail(
                    _("User account already exists for this member"),
                    errors=["User already exists"],
                    user=username,
                    action=action,
                )
            message = (
                _("Linked existing user account to member")
                if action == "linked_existing"
                else _("User account creation has been queued")
            )
            return OperationResult.ok(username, message=message, action=action)
        except Exception as e:
            self.logger.error(f"Error queueing user account for member {member_name}: {e}", exc_info=True)
            return OperationResult.fail(
                _("Failed to create user account: {0}").format(str(e)), errors=[str(e)], member=member_name
            )

    def create_user_account_if_needed(self, member_doc: "Document") -> None:
        """
        Create user account for member if conditions are met.

        This method checks various conditions before creating a user account:
        - Not for application members (handled in approval process)
        - Only if user doesn't already exist
        - Requires email address
        - Only for active members or new members

        Args:
            member_doc: Member document object

        Returns:
            None (creates user account as side effect if conditions met)

        Note:
            - Does not raise exceptions (logs errors instead)
            - NOT wired to any document event. It was called from a Member.after_save()
              that Frappe never dispatched; provisioning now goes through the Account
              Creation Request queue and this direct path must not be re-wired.
            - Sends no welcome email (send_welcome_email=False)
        """
        try:
            # Don't create user for application members (handled in approval process)
            if member_doc.is_application_member():
                return

            # Don't create if user already exists
            if member_doc.user:
                return

            # Must have email to create user
            if not member_doc.email:
                return

            # Only create for active members
            if getattr(member_doc, "status", "") not in ["Active", ""]:
                return

            # Create user account using wrapper method
            result = self.create_member_user_account(member_doc.name, send_welcome_email=False)

            if result.success:
                self.logger.info(f"Auto-created user account for manually created member {member_doc.name}")
            else:
                self.logger.warning(
                    f"Could not auto-create user account for member {member_doc.name}: "
                    f"{result.error_message or 'Unknown error'}"
                )

        except Exception as e:
            self.logger.error(
                f"Error in create_user_account_if_needed for member {member_doc.name}: {str(e)}",
                exc_info=True,
            )
            # Don't raise exception to avoid blocking member save

    def validate_member_for_user_account(
        self, member: Union[str, "Document"]
    ) -> MemberAccountValidationResult:
        """
        Validate that a member is ready for user account creation.

        This provides pre-flight validation before attempting account creation,
        identifying issues that would cause creation to fail. Use this method
        to check eligibility before calling create_member_user_account().

        Args:
            member: Member document or member name/ID

        Returns:
            MemberAccountValidationResult with:
                - valid: True if member can have an account created
                - issues: List of specific problems preventing creation
                - Additional metadata about existing users/duplicates

        Examples:
            >>> service = get_member_user_account_service()
            >>> result = service.validate_member_for_user_account("MEM-00001")
            >>> if result.valid:
            ...     service.create_member_user_account("MEM-00001")
            >>> else:
            ...     print(f"Cannot create: {'; '.join(result.issues)}")

        Note:
            This method does NOT create any accounts - it only validates.
            Call create_member_user_account() to actually create the account.

        TOCTOU Warning:
            This validation is a point-in-time check. The member's state could
            change between validation and account creation (e.g., another user
            links the same email, member status changes). For critical operations,
            consider:
            - Calling create_member_user_account() directly (it validates internally)
            - Using database locks if strict atomicity is required
            - Re-validating in time-sensitive scenarios
        """
        issues: List[str] = []
        existing_user: Optional[str] = None
        duplicate_member: Optional[str] = None

        try:
            # Handle both document and name
            if isinstance(member, str):
                if not frappe.db.exists("Member", member):
                    return MemberAccountValidationResult(
                        valid=False,
                        issues=[f"Member '{member}' does not exist"],
                        member_name=member,
                    )
                member_doc = frappe.get_doc("Member", member)
            else:
                member_doc = member

            member_name = member_doc.name
            member_email = getattr(member_doc, "email", "") or ""

            # Check if user already linked
            if member_doc.user:
                issues.append(f"Member already has user account: {member_doc.user}")
                return MemberAccountValidationResult(
                    valid=False,
                    issues=issues,
                    member_name=member_name,
                    member_email=member_email,
                    existing_user=member_doc.user,
                )

            # Check required fields - email
            if not member_email:
                issues.append("Member must have an email address")

            # Check required fields - name (at least first or last name)
            first_name = getattr(member_doc, "first_name", "") or ""
            last_name = getattr(member_doc, "last_name", "") or ""
            if not first_name and not last_name:
                issues.append("Member must have at least first name or last name")

            # Check member status - must be Active, Approved, or empty (new member)
            #
            # PERMISSIVE BY DESIGN: This validation intentionally allows:
            # - "Active": Standard active members
            # - "Approved": Members approved but not yet Active (approval workflow)
            # - "" (empty): New members without status set yet
            # - None: Members where status field is not set (defensive)
            #
            # Rejected statuses include: "Suspended", "Quit", "Pending", etc.
            # This prevents creating portal access for members who shouldn't have it.
            #
            # Logic migrated from deprecated member_account_service.py with empty status
            # support added for new member creation scenarios.
            status = getattr(member_doc, "status", None)
            if status is not None and status not in ["Active", "Approved", ""]:
                issues.append(f"Member status '{status}' not suitable for user account creation")

            # Check for duplicate email in other members (if email present)
            if member_email:
                duplicate = frappe.db.get_value(
                    "Member",
                    {"email": member_email, "name": ["!=", member_name]},
                    "name",
                )
                if duplicate:
                    issues.append(f"Email {member_email} is already used by member {duplicate}")
                    duplicate_member = duplicate

                # Check if user with this email already exists (informational)
                existing = frappe.db.get_value("User", {"email": member_email}, "name")
                if existing:
                    existing_user = existing
                    # Note: This is not an error - we can link to existing user
                    # But we record it for informational purposes

            return MemberAccountValidationResult(
                valid=len(issues) == 0,
                issues=issues,
                member_name=member_name,
                member_email=member_email,
                existing_user=existing_user,
                duplicate_member=duplicate_member,
            )

        except Exception as e:
            self.logger.error(f"Error validating member for user account: {str(e)}", exc_info=True)
            return MemberAccountValidationResult(
                valid=False,
                issues=[f"Validation error: {str(e)}"],
                member_name=str(member) if isinstance(member, str) else getattr(member, "name", ""),
            )

    def bulk_create_user_accounts(
        self,
        member_names: List[str],
        send_welcome_emails: bool = True,
        continue_on_error: bool = True,
    ) -> BulkAccountCreationResult:
        """
        Create user accounts for multiple members in bulk.

        This method is particularly useful for import processes or batch
        operations where multiple member accounts need to be created at once.
        It validates each member before attempting creation and provides
        comprehensive tracking of results.

        Args:
            member_names: List of member names/IDs to create accounts for
            send_welcome_emails: Whether to send welcome emails to new users (default True)
            continue_on_error: Whether to continue processing if individual members fail
                              (default True). If False, stops on first failure.

        Returns:
            BulkAccountCreationResult with:
                - total: Number of members processed
                - success: Number of successful creations
                - failed: Number of failed attempts
                - skipped: Number of members skipped due to validation failures
                - details: Per-member results
                - stopped_early: True if continue_on_error=False caused early stop

        Examples:
            >>> service = get_member_user_account_service()
            >>> result = service.bulk_create_user_accounts(
            ...     ["MEM-00001", "MEM-00002", "MEM-00003"],
            ...     send_welcome_emails=False
            ... )
            >>> print(f"Created {result.success}/{result.total} accounts")
            >>> if result.failed > 0:
            ...     for detail in result.details:
            ...         if detail.status == "failed":
            ...             print(f"  {detail.member}: {detail.error}")

        Note:
            - Uses secure_document_operation for all document operations
            - Each member is validated before creation attempt
            - Results are logged at completion for audit trail
            - Does not use ignore_permissions - proper permission checks apply

        Transaction Behavior:
            This method does NOT wrap all operations in a single transaction.
            Each member's account creation is committed individually. This design:
            - Allows partial success (some accounts created even if others fail)
            - Prevents a single bad member from rolling back all successful creations
            - Matches the continue_on_error=True default behavior
            - Individual failures are logged to Error Log for audit

            If atomic all-or-nothing behavior is needed, wrap the call in a
            savepoint/transaction at the calling site.
        """
        result = BulkAccountCreationResult(total=len(member_names))

        for member_name in member_names:
            try:
                # Validate member first
                validation = self.validate_member_for_user_account(member_name)
                if not validation.valid:
                    result.add_skipped(member_name, "; ".join(validation.issues))
                    continue

                # Create user account
                creation_result = self.create_member_user_account(
                    member_name, send_welcome_email=send_welcome_emails
                )

                if creation_result.success:
                    result.add_success(
                        member=member_name,
                        user=creation_result.data,
                        action=creation_result.metadata.get("action", "created_new"),
                    )
                else:
                    error_msg = creation_result.error_message or "Unknown error"
                    if creation_result.errors:
                        error_msg = "; ".join(creation_result.errors)
                    result.add_failed(member_name, error_msg)

                    # Log error for audit trail before potentially breaking
                    frappe.log_error(
                        title="Bulk Account Creation Error",
                        message=f"Failed to create user account for member {member_name}: {error_msg}",
                    )

                    if not continue_on_error:
                        result.stopped_early = True
                        break

            except Exception as e:
                error_msg = str(e)
                result.add_failed(member_name, error_msg)

                # Log error for audit trail before potentially breaking
                frappe.log_error(
                    title="Bulk Account Creation Error",
                    message=f"Error processing member {member_name} in bulk operation: {error_msg}",
                )

                if not continue_on_error:
                    result.stopped_early = True
                    break

        # Log summary
        self.logger.info(
            f"Bulk user account creation completed: "
            f"{result.success} success, {result.failed} failed, {result.skipped} skipped"
            + (" (stopped early)" if result.stopped_early else "")
        )

        return result


def get_member_user_account_service() -> MemberUserAccountService:
    """Get singleton instance of MemberUserAccountService"""
    return MemberUserAccountService()


def create_secure_user_account_for_member(member, activate_as_volunteer=False):
    """
    Create user account for approved member using secure AccountCreationManager with proper role profiles.

    Args:
        member: Member document
        activate_as_volunteer: If True, assign Volunteer role profile; otherwise Member role profile

    Returns:
        dict: OperationResult.to_dict() (nested schema); ``action`` and ``account_request``
              live under ``meta``, not at the top level

    Note:
        Read the action as result.get("meta", {}).get("action"); a top-level
        result.get("action") is always None (#1739).
    """
    try:
        from verenigingen.utils.account_creation_manager import queue_account_creation_for_member

        # Determine role profile from membership type, with fallback to default
        # The membership type's role_profile field defines what permissions members get
        role_profile = None
        if member.selected_membership_type:
            # Validate membership type exists
            if not frappe.db.exists("Membership Type", member.selected_membership_type):
                frappe.logger().error(
                    f"Membership Type '{member.selected_membership_type}' no longer exists for member {member.name}"
                )
            else:
                role_profile = frappe.db.get_value(
                    "Membership Type", member.selected_membership_type, "role_profile"
                )
                # Validate retrieved role_profile exists
                if role_profile and not frappe.db.exists("Role Profile", role_profile):
                    frappe.logger().warning(
                        f"Role Profile '{role_profile}' configured for Membership Type "
                        f"'{member.selected_membership_type}' does not exist - using default"
                    )
                    role_profile = None

        if not role_profile:
            role_profile = "Verenigingen Member"  # Fallback default
            frappe.logger().info(
                f"Using default role profile 'Verenigingen Member' for member {member.name} "
                f"(membership_type: {member.selected_membership_type or 'not set'})"
            )
        additional_roles = []  # Only for roles not covered by role profiles

        # Override with Volunteer profile if explicitly requested via activate_as_volunteer parameter
        if activate_as_volunteer:
            # Verify volunteer record exists before assigning volunteer profile
            volunteer_name = get_volunteer_for_member(member.name)
            if volunteer_name:
                volunteer_status = frappe.db.get_value("Volunteer", volunteer_name, "status")
                if volunteer_status in ["Active", "Pending"]:
                    role_profile = "Verenigingen Volunteer"  # Volunteer role profile
                    frappe.logger().info(
                        f"Member {member.name} activated as volunteer, using Verenigingen Volunteer profile"
                    )

                    # Check if volunteer is a board member - this requires additional role assignment
                    board_member_chapters = frappe.get_all(
                        "Chapter Board Member",
                        filters={"volunteer": volunteer_name, "is_active": 1},
                        fields=["parent"],
                    )
                    if board_member_chapters:
                        additional_roles.append("Verenigingen Chapter Board Member")
                        frappe.logger().info(
                            f"Member {member.name} is board member of {len(board_member_chapters)} chapters - adding board member role"
                        )
                else:
                    frappe.logger().warning(
                        f"Cannot assign Volunteer profile to {member.name} - volunteer status is {volunteer_status}"
                    )
            else:
                frappe.logger().warning(
                    f"Cannot assign Volunteer profile to {member.name} - no volunteer record found"
                )

        frappe.logger().info(
            f"Creating secure user account for member {member.name} with role_profile: {role_profile}, additional_roles: {additional_roles}"
        )

        # Check if user already exists (quick check)
        if frappe.db.exists("User", member.email):
            frappe.logger().info(f"User already exists for {member.email}, linking to member")
            # Security: Simple reference link to existing User.
            # Uses db.set_value to link Member to User without triggering
            # Member validation hooks. The user already exists and is valid.
            # Explicit commit ensures link persists before verification check.
            frappe.db.set_value("Member", member.name, "user", member.email)
            frappe.db.commit()
            # set_value skips Member hooks, so drop the volunteer-lookup memo by hand (#1902)
            from verenigingen.utils.project_permissions import invalidate_volunteer_lookup_memo

            invalidate_volunteer_lookup_memo()

            # Verify linkage persisted correctly
            linked_user = frappe.db.get_value("Member", member.name, "user")
            if linked_user != member.email:
                frappe.log_error(
                    title="Account Linking Verification",
                    message=f"User linkage verification failed: expected {member.email}, got {linked_user}",
                )
                return OperationResult.fail(
                    _("Failed to link user account"),
                    errors=["Linkage verification failed"],
                    user=None,
                    action="link_failed",
                ).to_dict()

            # Approval (#3822, ruling 2026-12-04, same rule as #1294): the existing user gets the
            # member profile ON TOP of its roles/profiles, so the new member can reach the portal.
            MemberUserAccountService._add_member_roles_or_tell_staff(member.email, linked_existing=True)
            MemberUserAccountService._warn_linked_user_disabled(member.email)

            return OperationResult.ok(
                member.email,
                message=_("Linked to existing user account"),
                user=member.email,
                action="linked_existing",
            ).to_dict()

        # Check for existing account creation request
        existing_request = frappe.db.get_value(
            "Account Creation Request",
            {
                "source_record": member.name,
                # The real Account Creation Request statuses; "Pending"/"In Progress" never existed,
                # so an in-flight request fell through to the queue's refusal (#1639).
                "status": ["in", ["Requested", "Queued", "Processing", "Completed"]],
            },
            "name",
        )

        if existing_request:
            frappe.logger().info(
                f"Account creation request already exists for {member.name}: {existing_request}"
            )
            return OperationResult.ok(
                existing_request,
                message=_("Account creation already in progress or completed"),
                user=None,
                action="existing_request",
                account_request=existing_request,
            ).to_dict()

        # Create new account creation request - this returns OperationResult
        account_result = queue_account_creation_for_member(
            member_name=member.name,
            roles=additional_roles if additional_roles else None,
            role_profile=role_profile,
            priority="High",  # Member approval is high priority
        )

        # Handle dict result from queue_account_creation_for_member
        # (@critical_api decorator converts OperationResult to dict via to_dict())
        if account_result and account_result.get("success"):
            result_data = account_result.get("data") or {}
            request_name = (
                result_data.get("request_name")
                if isinstance(result_data, dict)
                else str(result_data)
                if result_data
                else None
            )
            return OperationResult.ok(
                request_name,
                message=_("User account creation queued successfully via secure system"),
                user=None,  # Will be set when background job completes
                action="queued_secure",
                account_request=request_name,
            ).to_dict()
        else:
            queue_error = (account_result or {}).get("error") or {}
            error_msg = queue_error.get("message", "Unknown error")
            details = [str(e) for e in queue_error.get("errors") or []]
            # Both callers drop this result (approval approves anyway, by contract), so the
            # refusal is recorded here, once. frappe.logger() is never read (#1639).
            frappe.log_error(
                title="Account Creation Queue Refused",
                message=f"Member {member.name}: {error_msg} {'; '.join(details)}".strip(),
            )
            return OperationResult.fail(
                _("Failed to queue account creation request"),
                errors=[error_msg, *details],
                error_code=queue_error.get("code") or "ACR_QUEUE_REFUSED",
                user=None,
                action="queue_failed",
            ).to_dict()

    except NON_RESUMABLE_DB_ERRORS:
        # 1213/1205 (#4443, #3002): not an "Account creation failed" result for the approval to drop;
        # the caller's transaction is gone or half-applied (maintainer ruling 2026-12-18).
        raise
    except Exception as e:
        # Create shortened error message to avoid log title length issues
        error_msg = str(e)[:100] + "..." if len(str(e)) > 100 else str(e)
        # Single-positional form: detail string becomes title (method field, 140-char Data).
        # No `message` arg means auto-swap can never trigger (utils/error.py:48 `if message:`),
        # so the long f-string would land in the wrong field. Use kw args explicitly.
        frappe.log_error(
            title="Account Creation Error",
            message=f"Account creation error for {member.name}: {error_msg}",
        )
        return OperationResult.fail(
            _("Account creation failed"),
            errors=[error_msg],
            user=None,
            action="exception",
        ).to_dict()
