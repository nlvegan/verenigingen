# Copyright (c) 2025, Frappe Technologies and contributors
# For license information, please see license.txt

"""
AccountCreationService - Single source of truth for user account creation logic

This service consolidates all account creation validation, existing user detection,
and user-member linking logic that was previously scattered across three code paths:
- AccountCreationManager._create_user_account() (individual creation)
- AccountCreationManager.queue_bulk_account_creation_for_members() (bulk creation)
- MijnroodCSVImport._process_user_account_creation() (CSV import)

The service ensures correct handling of the one-way Member→User relationship and
eliminates DRY violations through a single, well-tested implementation.

Architecture:
    Member DocType                    User DocType
    ├─ name (PK)                     ├─ name (PK)
    ├─ email                         ├─ email
    ├─ first_name                    ├─ first_name
    ├─ last_name                     ├─ last_name
    └─ user (Link) ──────────────────┘ [NO reciprocal field]

Key Design Decisions:
- Uses Member.user field to store User.name (one-way relationship)
- Never attempts to set non-existent User.custom_member field
- Queries existing user linkage via Member table, not User table
- Validates name matching for security when linking to existing users
"""

from typing import Dict, List, Optional, Tuple

import frappe
from frappe import _
from frappe.model.document import Document

from verenigingen.services.infrastructure.base_service import StatelessService
from verenigingen.utils.employee_user_link import (
    find_employee_of_user_for_account_request,
    find_reusable_employee_of_user,
)


class AccountCreationService(StatelessService):
    """
    Service for user account creation with proper relationship management.

    This service is the single source of truth for:
    - Member validation for account eligibility
    - Existing user detection via correct relationship direction
    - User-member linking with security validation
    - Bulk account request orchestration
    """

    # Valid member statuses for account creation
    VALID_ACCOUNT_STATUSES = ["Active", "Pending", "Suspended"]

    # Member statuses that should never get user accounts
    INVALID_ACCOUNT_STATUSES = ["Quit", "Banned", "Deceased", "Rejected"]

    def __init__(self):
        """Initialize the Account Creation Service."""
        super().__init__(service_name="AccountCreationService")

    def validate_member_for_account(
        self,
        member: Document,
        roles: Optional[List[Dict]] = None,
        create_employee: bool = False,
    ) -> Tuple[bool, Optional[str]]:
        """
        Validate that a member is eligible for user account creation.

        Checks:
        - Member has email address
        - Member status allows account creation
        - Member doesn't already have a user account linked
        - If user exists, checks for missing artifacts that would allow completion

        Args:
            member: Member document to validate
            roles: List of role dicts [{"role": "RoleName"}] to check for completeness
            create_employee: Whether employee record is expected

        Returns:
            Tuple of (is_valid, error_message)
            - (True, None) if valid or if existing account needs completion
            - (False, "error description") if invalid or already complete
        """
        # Check email exists
        if not member.email:
            return False, f"Member {member.name} has no email address"

        # Check email format (basic validation)
        if "@" not in member.email or "." not in member.email:
            return False, f"Member {member.name} has invalid email format: {member.email}"

        # Check status allows account creation
        if member.status in self.INVALID_ACCOUNT_STATUSES:
            return False, f"Member {member.name} has status '{member.status}' which cannot have user accounts"

        # Check if member already has a user account linked
        if member.user:
            # Verify the linked user actually exists
            if frappe.db.exists("User", member.user):
                # User exists - check if all requested artifacts are also present
                role_names = [r.get("role") for r in roles] if roles else []
                _, missing_artifacts = self._check_missing_artifacts(
                    member.user, member.name, role_names, create_employee
                )

                # If artifacts are missing, allow ACR creation to complete the setup
                if missing_artifacts:
                    self.logger.info(
                        f"Member {member.name} has user account but missing: {', '.join(missing_artifacts)}. "
                        "Creating ACR to complete setup."
                    )
                    return True, None

                # Everything is complete - skip ACR creation
                return False, f"Member {member.name} already has complete account setup: {member.user}"
            else:
                # Stale link - log warning but allow creation
                self.logger.warning(
                    f"Member {member.name} has stale user link to {member.user} (user deleted). "
                    "Will allow new account creation."
                )

        return True, None

    def _check_missing_artifacts(
        self,
        user_name: str,
        member_name: str,
        roles: List[str],
        create_employee: bool,
    ) -> Tuple[bool, List[str]]:
        """
        Check if a linked user is missing required artifacts (Employee, Volunteer, Roles).

        Args:
            user_name: The User document name (email)
            member_name: The Member document name
            roles: List of role names that should be assigned
            create_employee: Whether employee record is required

        Returns:
            Tuple of (needs_acr, missing_artifacts_list)
        """
        missing_artifacts = []

        # Only an Active Employee counts as present (#2972 ruling, as in validate_member_for_account)
        if create_employee:
            user_has_employee = find_reusable_employee_of_user(user_name)
            if not user_has_employee:
                missing_artifacts.append("Employee record")

        # Check if volunteer record is required and missing
        if create_employee and roles and "Verenigingen Volunteer" in roles:
            if not frappe.db.exists("Volunteer", {"member": member_name}):
                missing_artifacts.append("Volunteer record")

        # Check if required roles are missing
        if roles:
            user_doc = frappe.get_doc("User", user_name)
            current_roles = [r.role for r in user_doc.roles]
            missing_roles = [r for r in roles if r not in current_roles]
            if missing_roles:
                missing_artifacts.append(f"Roles: {', '.join(missing_roles)}")

        return bool(missing_artifacts), missing_artifacts

    def detect_existing_user(self, email: str) -> Optional[Dict]:
        """
        Detect if a user account already exists with the given email.

        Uses CORRECT relationship direction: Queries User table for email,
        then queries Member table to check if that user is already linked.

        DOES NOT query non-existent User.custom_member field.

        Args:
            email: Email address to check

        Returns:
            None if no user exists, or dict with:
            {
                "user_name": str,         # User.name
                "first_name": str,        # User.first_name
                "last_name": str,         # User.last_name
                "linked_member": str|None # Member.name if linked, None if not
            }
        """
        # Query User table for account with this email
        user_data = frappe.db.get_value(
            "User", {"email": email}, ["name", "first_name", "last_name"], as_dict=True
        )

        if not user_data:
            return None

        # Check if this user is already linked to ANY member
        # CORRECT: Query Member.user field, not non-existent User.custom_member
        linked_member = frappe.db.get_value("Member", {"user": user_data.name}, "name")

        return {
            "user_name": user_data.name,
            "first_name": user_data.first_name,
            "last_name": user_data.last_name,
            "linked_member": linked_member,
        }

    def link_existing_user(
        self, member: Document, user_name: str, validate_names: bool = True
    ) -> Tuple[bool, Optional[str]]:
        """
        Link an existing user account to a member.

        Sets Member.user field to establish the one-way relationship.
        DOES NOT attempt to set non-existent User.custom_member field.

        Args:
            member: Member document to link
            user_name: Name of existing User document
            validate_names: If True, verify member and user names match (security)

        Returns:
            Tuple of (success, error_message)
            - (True, None) if linked successfully
            - (False, "error description") if linking failed

        Note:
            This method uses frappe.db.set_value() which updates the database
            directly but does NOT update the in-memory member.user attribute.
            If callers need to access member.user after this call, they must
            call member.reload() to fetch the updated value from the database.
            The commit ensures subsequent database reads will see the change.
        """
        # Verify user exists
        user_data = frappe.db.get_value("User", user_name, ["first_name", "last_name", "email"], as_dict=True)

        if not user_data:
            return False, f"User {user_name} does not exist"

        # Security validation: Names must match
        if validate_names:
            names_match = (
                user_data.first_name == member.first_name and user_data.last_name == member.last_name
            )

            if not names_match:
                error_msg = (
                    f"Security: Cannot link user {user_name} to member {member.name}. "
                    f"Names do not match: User({user_data.first_name} {user_data.last_name}) != "
                    f"Member({member.first_name} {member.last_name})"
                )
                self.logger.warning(error_msg)
                return False, error_msg

        # Check if user is already linked to a different member
        existing_user_info = self.detect_existing_user(user_data.email)
        if existing_user_info and existing_user_info["linked_member"]:
            if existing_user_info["linked_member"] != member.name:
                return False, (
                    f"Security: User {user_name} is already linked to different member "
                    f"{existing_user_info['linked_member']}"
                )
            else:
                # Already linked to this member - idempotent operation
                self.logger.info(f"User {user_name} already linked to member {member.name}, no action needed")
                return True, None

        # Set Member.user field (CORRECT relationship direction)
        try:
            frappe.db.set_value("Member", member.name, "user", user_name, update_modified=False)
            frappe.db.commit()
            # set_value skips Member hooks, so drop the volunteer-lookup memo by hand (#1902)
            from verenigingen.utils.project_permissions import invalidate_volunteer_lookup_memo

            invalidate_volunteer_lookup_memo()

            self.logger.info(f"Linked existing user {user_name} ({user_data.email}) to member {member.name}")

        except Exception as e:
            frappe.db.rollback()
            error_msg = f"Failed to link user {user_name} to member {member.name}: {str(e)}"
            self.logger.error(error_msg)
            return False, error_msg

        self._add_member_access_to_linked_user(member.name, user_name)
        return True, None

    @staticmethod
    def _add_member_access_to_linked_user(member_name: str, user_name: str) -> None:
        """Give the linked, already existing User the member profile ON TOP of what it holds (#3826).

        Maintainer ruling 2026-12-04 (#1294/#3822): never replace roles or profiles; a disabled account
        stays disabled and staff are told. The link stands even when the profile cannot be added: the
        shared helper tells staff then, so a refusal is never silent. It runs after the link's commit
        and outside its try, so a failure here cannot roll the link back.
        """
        from verenigingen.services.member.account.member_user_account_service import MemberUserAccountService

        MemberUserAccountService._add_member_roles_or_tell_staff(user_name, linked_existing=True)
        MemberUserAccountService._warn_linked_user_disabled(user_name)
        AccountCreationService._link_volunteer_inline(member_name, user_name)
        # Pattern 1: the bulk loop has no final commit, and a later member's rollback (this method's own
        # except, or create_account_request's ACR-insert except) would otherwise drop this grant while the
        # Member stays linked and counted.
        frappe.db.commit()

    @staticmethod
    def _link_volunteer_inline(member_name: str, user_name: str) -> None:
        """Link the member's Volunteer to the pre-existing user and recalculate its role profile (#3826).

        Done here, not through a queued ACR: the ACR pipeline attaches a profile and saves, and that save
        re-derives roles from profiles (#1293), which strips a pre-existing user's DIRECT roles and breaks
        the 2026-12-04 additive ruling. ``auto_sync_on_role_change`` keeps directly held roles (#3269).
        Blank-only (volunteer_user_sync's rule); a populated Volunteer.user is never repointed.
        """
        from verenigingen.services.member.account.user_role_profile_calculator import (
            auto_sync_on_role_change,
        )
        from verenigingen.services.volunteer.volunteer_user_sync import fill_blank_volunteer_user
        from verenigingen.utils.project_permissions import invalidate_volunteer_lookup_memo

        if fill_blank_volunteer_user(member_name, user_name):
            invalidate_volunteer_lookup_memo()
            auto_sync_on_role_change(user_name)

    def create_account_request(
        self,
        member: Document,
        roles: List[str],
        role_profile: Optional[str] = None,
        priority: str = "Normal",
        create_employee: bool = False,
        justification: Optional[str] = None,
    ) -> Tuple[bool, Optional[str], Optional[Dict]]:
        """
        Create an account creation request for a member.

        This method handles the orchestration of:
        - Member validation
        - Existing user detection
        - Request creation or user linking

        Args:
            member: Member document to create account for
            roles: List of role names to assign
            role_profile: Optional role profile name
            priority: Request priority (Normal, Low, High)
            create_employee: Whether to create Employee record
            justification: Reason for account creation

        Returns:
            Tuple of (success, error_message, result_dict)
            - (True, None, {"action": "created", "request_name": "..."}) if request created
            - (True, None, {"action": "linked", "user_name": "..."}) if linked to existing user
            - (False, "error", None) if failed
        """
        # Validate member eligibility (convert roles to dict format for artifact checking)
        roles_as_dicts = [{"role": r} for r in roles] if roles else None
        is_valid, error_msg = self.validate_member_for_account(
            member, roles=roles_as_dicts, create_employee=create_employee
        )
        if not is_valid:
            return False, error_msg, None

        # Check for existing user with this email
        existing_user_info = self.detect_existing_user(member.email)

        if existing_user_info:
            # User exists - attempt to link if not already linked
            if existing_user_info["linked_member"]:
                if existing_user_info["linked_member"] == member.name:
                    # Already linked - but check if we need an ACR to complete missing artifacts
                    user_name = existing_user_info["user_name"]
                    needs_acr, missing_artifacts = self._check_missing_artifacts(
                        user_name, member.name, roles, create_employee
                    )

                    if needs_acr:
                        self.logger.info(
                            f"Member {member.name} already linked to user {user_name} but missing: "
                            f"{', '.join(missing_artifacts)}. Creating ACR to complete setup."
                        )
                        # Fall through to ACR creation
                    else:
                        return (
                            True,
                            None,
                            {"action": "already_linked", "user_name": user_name},
                        )
                else:
                    # Linked to different member - security violation
                    return (
                        False,
                        (
                            f"User with email {member.email} is already linked to different member "
                            f"{existing_user_info['linked_member']}"
                        ),
                        None,
                    )
            else:
                # User exists but not linked - attempt linking
                success, error = self.link_existing_user(
                    member, existing_user_info["user_name"], validate_names=True
                )

                if success:
                    # User linked successfully - but check if we still need to create
                    # an ACR to complete missing artifacts (e.g., Employee record)
                    user_name = existing_user_info["user_name"]
                    needs_acr, missing_artifacts = self._check_missing_artifacts(
                        user_name, member.name, roles, create_employee
                    )

                    if needs_acr:
                        self.logger.info(
                            f"User {user_name} linked to member {member.name} but missing: "
                            f"{', '.join(missing_artifacts)}. Creating ACR to complete setup."
                        )
                        # Fall through to ACR creation
                    else:
                        return True, None, {"action": "linked", "user_name": user_name}
                else:
                    # Linking failed (likely name mismatch) - need to create new request
                    self.logger.warning(
                        f"Could not link existing user {existing_user_info['user_name']} "
                        f"to member {member.name}: {error}. Will create new request."
                    )
                    # Fall through to request creation

        # No existing user or linking failed - create account creation request
        refusal = self._refuse_new_request(member.name, create_employee)
        if refusal:
            return False, refusal, None

        # Create the request
        try:
            request_doc = frappe.get_doc(
                {
                    "doctype": "Account Creation Request",
                    "source_record": member.name,
                    "request_type": "Member",
                    "email": member.email,  # Required field
                    "full_name": member.full_name,  # Required field
                    "priority": priority,
                    "business_justification": justification or "Account creation via AccountCreationService",
                    "requested_roles": [{"role": role} for role in roles],
                    "role_profile": role_profile,
                    "create_employee_record": (
                        1 if create_employee else 0
                    ),  # Persistent field for employee creation
                }
            )

            request_doc.insert()
            frappe.db.commit()

            return True, None, {"action": "created", "request_name": request_doc.name}

        except Exception as e:
            frappe.db.rollback()
            error_msg = f"Failed to create account request for {member.name}: {str(e)}"
            self.logger.error(error_msg)
            return False, error_msg, None

    def _refuse_new_request(self, member_name: str, create_employee: bool) -> Optional[str]:
        """Why a new Member request must not be queued now, or None (#3737).

        Same blocking rule as the API layer (#1614): an open request, or a Failed one that can
        still be retried, blocks; a Completed, Cancelled or retry-spent one does not. A Completed
        request used to block too, so a returning volunteer whose Employee had been retired
        (#2972) was never re-queued.
        """
        from verenigingen.services.member.account.account_creation_api import _find_blocking_request

        blocking = _find_blocking_request(member_name)
        if blocking:
            return f"Account creation request already exists: {blocking}"
        stalled = self._completed_request_that_got_no_employee(member_name) if create_employee else None
        if stalled:
            tried = (
                f"Account creation request {stalled.name} already tried to provide the Employee and "
                f"did not ({stalled.failure_reason or 'no reason recorded'}). "
            )
            override = (
                "queue_account_creation_for_member, which a user who may create Users can call, "
                "overrides this."
            )
            if not stalled.employee:
                return (
                    f"{tried}No Employee exists for this member, so there is nothing to edit: once the "
                    f"cause is fixed, only {override}"
                )
            return (
                f"{tried}Edit the Employee {stalled.employee} to fix that (any save of it lets one new "
                f"request through), or use {override}"
            )
        return None

    @staticmethod
    def _completed_request_that_got_no_employee(member_name: str):
        """The member's latest Completed request if it asked for an Employee, linked none, and the
        Employee has not been touched since.

        Phase 1 records a failed Employee step (e.g. reactivating a retired record that no longer
        validates) and carries on, so such a request ends Completed with the Employee still
        retired. Re-queueing on that alone would repeat the failure on every run: this is the
        bound on the re-queue. Any later edit of the Employee (a data fix, a reactivation, a new
        retirement) supersedes the stall and lets exactly one more request through; if that one
        fails too it becomes the new latest stalled request (#3737).
        """
        latest = frappe.get_all(
            "Account Creation Request",
            filters={"source_record": member_name, "request_type": "Member", "status": "Completed"},
            fields=["name", "create_employee_record", "created_employee", "failure_reason", "modified"],
            order_by="creation desc, name desc",
            limit=1,
        )
        if not (latest and latest[0].create_employee_record and not latest[0].created_employee):
            return None
        request = latest[0]
        request.employee = find_employee_of_user_for_account_request(
            frappe.db.get_value("Member", member_name, "user")
        )
        if (
            request.employee
            and frappe.db.get_value("Employee", request.employee, "modified") > request.modified
        ):
            return None
        return request

    def queue_bulk_requests(
        self,
        member_names: List[str],
        roles: List[str],
        role_profile: Optional[str] = None,
        batch_size: int = 50,
        priority: str = "Low",
        create_employee: bool = False,
        filter_by_status: bool = True,
    ) -> Dict:
        """
        Queue bulk account creation requests for multiple members.

        This is the consolidated implementation that replaces the three previous
        code paths with a single, tested approach.

        Args:
            member_names: List of Member document names
            roles: List of role names to assign to all members
            role_profile: Optional role profile name
            batch_size: Number of members to process per batch
            priority: Request priority (Normal, Low, High)
            create_employee: Whether to create Employee records
            filter_by_status: If True, only process Active members

        Returns:
            Dict with:
            {
                "success": bool,
                "requests_created": int,
                "users_linked": int,
                "validation_errors_count": int,
                "validation_errors": List[str],
                "request_names": List[str],
                "linked_users": List[str]
            }
        """
        self.logger.info(
            f"[AccountCreationService] Starting bulk requests for {len(member_names)} members, "
            f"create_employee={create_employee}, filter_by_status={filter_by_status}"
        )

        validation_errors = []
        requests_created = []
        users_linked = []
        already_has_account = []  # Track members who already have accounts
        skipped_by_status = []  # Track members skipped due to status

        for idx, member_name in enumerate(member_names, 1):
            try:
                # Load member document
                member = frappe.get_doc("Member", member_name)

                # Filter by status if requested
                if filter_by_status and member.status not in self.VALID_ACCOUNT_STATUSES:
                    skipped_by_status.append(f"{member_name} ({member.status})")
                    self.logger.debug(
                        f"[AccountCreationService] {idx}/{len(member_names)}: Skipped {member_name} - "
                        f"status '{member.status}' not in {self.VALID_ACCOUNT_STATUSES}"
                    )
                    continue

                # Create request or link existing user
                success, error, result = self.create_account_request(
                    member=member,
                    roles=roles,
                    role_profile=role_profile,
                    priority=priority,
                    create_employee=create_employee,
                    justification=f"Bulk account creation for {len(member_names)} members",
                )

                if success:
                    if result["action"] == "created":
                        requests_created.append(result["request_name"])
                        self.logger.info(
                            f"[AccountCreationService] {idx}/{len(member_names)}: Created request "
                            f"{result['request_name']} for {member_name}"
                        )
                    elif result["action"] == "linked":
                        users_linked.append(result["user_name"])
                        self.logger.info(
                            f"[AccountCreationService] {idx}/{len(member_names)}: Linked existing user "
                            f"{result['user_name']} to {member_name}"
                        )
                    elif result["action"] == "already_linked":
                        # Already has account - not an error, but track it
                        already_has_account.append(f"{member_name} → {result['user_name']}")
                        self.logger.debug(
                            f"[AccountCreationService] {idx}/{len(member_names)}: {member_name} already "
                            f"linked to {result['user_name']}, skipping"
                        )
                else:
                    validation_errors.append(f"{member_name}: {error}")
                    self.logger.warning(
                        f"[AccountCreationService] {idx}/{len(member_names)}: Failed for {member_name}: {error}"
                    )

            except frappe.DoesNotExistError:
                validation_errors.append(f"Member {member_name} does not exist")
                self.logger.error(f"[AccountCreationService] Member {member_name} does not exist")
            except Exception as e:
                validation_errors.append(f"Member {member_name}: Unexpected error - {str(e)}")
                self.logger.error(
                    f"[AccountCreationService] Unexpected error for {member_name}: {str(e)}", exc_info=True
                )

        # Log comprehensive summary
        self.logger.info(
            f"[AccountCreationService] BULK COMPLETE: "
            f"{len(requests_created)} requests created, "
            f"{len(users_linked)} users linked, "
            f"{len(already_has_account)} already had accounts, "
            f"{len(skipped_by_status)} skipped by status, "
            f"{len(validation_errors)} validation errors"
        )

        # Log details of what was skipped
        if skipped_by_status:
            self.logger.info(
                f"[AccountCreationService] Skipped by status: {skipped_by_status[:10]}"
                + (f" ... and {len(skipped_by_status) - 10} more" if len(skipped_by_status) > 10 else "")
            )

        if already_has_account:
            self.logger.info(
                f"[AccountCreationService] Already had accounts: {already_has_account[:10]}"
                + (f" ... and {len(already_has_account) - 10} more" if len(already_has_account) > 10 else "")
            )

        return {
            "success": True,  # Overall process succeeded even if some members failed
            "requests_created": len(requests_created),
            "users_linked": len(users_linked),
            "validation_errors_count": len(validation_errors),
            "validation_errors": validation_errors[:50],  # Limit to first 50
            "request_names": requests_created,
            "linked_users": users_linked,
        }


def get_account_creation_service() -> AccountCreationService:
    """
    Factory function to get AccountCreationService instance.

    This allows for future dependency injection or service configuration
    without changing calling code.

    Returns:
        AccountCreationService instance
    """
    return AccountCreationService()
