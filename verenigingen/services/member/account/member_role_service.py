# Copyright (c) 2025, Frappe Technologies and contributors
# For license information, please see license.txt

"""
MemberRoleService - User role and module management for members

This service handles all user role and module restriction logic for members
that was previously in the Member DocType module. It provides centralized
management of member user permissions and access control.

Extracted from member.py:
- add_member_roles_to_user() - lines 3683-3720 (38 LOC)
- _assign_individual_member_roles() - lines 3723-3765 (43 LOC)
- set_member_user_modules() - lines 3803-3841 (39 LOC)
- create_verenigingen_member_role() - lines 3771-3801 (31 LOC)

Architecture:
- Role profile assignment with fallback
- Individual role assignment when profile unavailable
- Module access restriction management
- Role creation for new installations
"""

import json
from typing import Optional

import frappe
from frappe import _

from verenigingen.services.infrastructure.base_service import StatelessService
from verenigingen.utils.constants import Roles
from verenigingen.utils.secure_operations import follow_on_ignore_permissions, secure_document_operation
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.utils.user_role_grant import ensure_role_survives_profile_resync


class MemberRoleService(StatelessService):
    """
    Service for managing user roles and modules for member accounts.

    This service provides:
    - Role profile assignment
    - Individual role assignment (fallback)
    - Module access restrictions
    - Role creation and initialization
    """

    def __init__(self) -> None:
        """Initialize the member role service."""
        super().__init__(service_name="MemberRoleService")

    @staticmethod
    def _caller_may_modify_user_roles() -> bool:
        from verenigingen.utils.security.authorization_engine import get_authorization_engine
        from verenigingen.utils.security.types import SecurityLevel

        if Roles.SYSTEM_MANAGER in frappe.get_roles():
            return True
        return get_authorization_engine().authorize(frappe.session.user, SecurityLevel.CRITICAL).granted

    def add_member_roles_to_user(
        self, user_name: str, role_profile_name: Optional[str] = None, linked_existing: bool = False
    ) -> Optional[str]:
        """
        Add appropriate role profile for a member user to access portal pages.

        Args:
            user_name: Username/email of the user
            role_profile_name: Optional role profile to assign. If not provided,
                              defaults to "Verenigingen Member"
                              Ignored for staff accounts and linked existing users, which
                              always get "Verenigingen Member".
            linked_existing: True when the member was linked to a user that ALREADY existed
                              (#1294, maintainer ruling 2026-12-04): the member profile is
                              added on top of the user's roles and profiles, which are never
                              emptied. A brand-new user keeps getting only the member profile.

        Returns:
            Optional[str]: Username if successful, None if failed

        Raises:
            frappe.PermissionError: If user lacks permission to modify roles
        """
        try:
            # Check if user has permission to modify roles
            # follow_on_ignore_permissions() is True only inside an approval's authorised_follow_on_steps
            # (the approver was already checked, #3822); everywhere else the check stands.
            # #3828: allow exactly the callers the entry points already require: the critical tier
            # (the engine behind @critical_api, reused here) or System Manager. Not a doc-less
            # has_permission("User", "write"): User.share_with_self() makes that True for every
            # logged-in user, who could then grant the member role on another account. Nor a
            # per-doc one: only System Manager has it on other users' docs, so a critical-tier
            # caller (Verenigingen Administrator) would be refused silently.
            if not (follow_on_ignore_permissions() or self._caller_may_modify_user_roles()):
                frappe.throw(_("Insufficient permissions to modify user roles"))

            # #3217: the replacing path below must never run on a staff account.
            # Administrator is a Frappe standard user: role profiles are discarded
            # for it, so there is nothing to add and the refusal stays.
            if user_name == "Administrator":
                # Error Log row (self.logger writes only a site log file): without it a
                # refused member link is silent for the operator.
                frappe.log_error(
                    title="Member roles NOT applied: staff account",
                    message=(
                        f"User {user_name} is a staff account (Administrator or System Manager), so "
                        "the member roles/role profile were NOT applied and its existing roles were "
                        "left untouched."
                    ),
                )
                frappe.throw(_("Refusing to replace the roles of staff account {0}").format(user_name))

            # #3218 (maintainer ruling 2026-11-25): a System Manager who is also a member gets
            # the member profile as a SECOND profile, additively; staff roles are kept.
            # #1294 (ruling 2026-12-04): the same holds for ANY existing user the member was
            # linked to; only a brand-new account is given the member profile alone.
            if linked_existing or self._is_staff_account(user_name):
                return self._add_member_profile_additively(user_name)

            # Use provided role profile or default to Verenigingen Member
            if not role_profile_name:
                role_profile_name = "Verenigingen Member"
            if not frappe.db.exists("Role Profile", role_profile_name):
                self.logger.warning(
                    f"Role Profile {role_profile_name} does not exist. Creating basic roles manually."
                )
                # Fallback to individual role assignment
                return self._assign_individual_member_roles(user_name)

            # Add role profile to user
            user = frappe.get_doc("User", user_name)

            # A brand-new account: nothing to preserve (existing users, staff or not, were
            # routed to the additive path above, #1294), so it starts from the member profile alone.
            user.roles = []

            # Assign the role profile. Frappe v16 moved role-profile assignment to
            # the `role_profiles` child table; setting only the legacy
            # `role_profile_name` Link is silently discarded by the User controller
            # (move_role_profile_name_to_role_profiles() clears it when the
            # role_profiles table is empty), leaving the member account with NO
            # roles. Assign via the child table so the profile's roles are applied.
            user.set("role_profiles", [])
            user.append("role_profiles", {"role_profile": role_profile_name})
            # The sync removes only profiles recorded as its own; this base profile is its own.
            from verenigingen.services.member.account.user_role_profile_calculator import (
                record_requested_profile,
            )

            record_requested_profile(user, role_profile_name, keep_existing=False)

            # Ensure user is enabled
            if not user.enabled:
                user.enabled = 1

            # Save with proper permissions (no bypass). The roles are set here, not recalculated.
            from verenigingen.services.member.account.user_role_profile_calculator import (
                enabling_handled_by_caller,
            )

            with enabling_handled_by_caller():
                user.save()
            self.logger.info(f"Assigned role profile '{role_profile_name}' to user {user_name}")

            return user.name

        except NON_RESUMABLE_DB_ERRORS:
            # A 1213/1205 is not "member access could not be added, tell staff and carry on" (#3827's None is
            # for ordinary failures): the unit of work is gone (1213) or half-applied (1205), and the caller
            # owns the retry (#4573, #4535, #4485).
            raise
        except Exception as e:
            self.logger.error(
                f"Error adding roles to user {user_name}: {str(e)}\n\nTraceback: {frappe.get_traceback()}"
            )
            return None

    def _add_member_profile_additively(self, user_name: str) -> str:
        """Give an existing account member access WITHOUT replacing anything (#3218, per #1969).

        Used for staff accounts (#3218) and for every existing user a member is linked to (#1294).

        "Profile if safe, else role" (maintainer ruling on #3218): attach the member profile
        as a second profile only when that cannot let a later User.save() drop a role the
        user holds now; otherwise grant the Verenigingen Member role directly.

        The profile is hard-wired to "Verenigingen Member": a caller-supplied profile could
        carry more roles than member access, and a staff account must not gain them here.
        A disabled staff account stays disabled; ``enabled`` is never touched on this path.
        Limits: the direct grant survives a plain ``User.save()`` only when the user holds
        NO role profile. For a user who already has a profile plus an unprofiled direct
        role, ``User.validate`` re-derives roles from the profile on the next save and drops
        the direct roles, the member role included. That was already true for their other
        direct roles before this change. The event-mode ``sync_user_role_profile`` also
        strips direct roles (pre-existing, tracked in #3269).
        """
        role_profile_name = "Verenigingen Member"
        user = frappe.get_doc("User", user_name)
        held_profiles = [row.role_profile for row in user.get("role_profiles")]

        if frappe.db.exists("Role Profile", role_profile_name) and self._profile_attach_is_safe(
            user_name, held_profiles, role_profile_name
        ):
            self._attach_member_profile(user, held_profiles, role_profile_name)
        else:
            self._grant_member_role_directly(user_name)
            self._record_member_profile_as_sync_granted(user_name)
        self.logger.info(f"Added member access '{role_profile_name}' to existing user {user_name}")
        return user.name

    @staticmethod
    def _profile_attach_is_safe(user_name: str, held_profiles: list, new_profile: str) -> bool:
        """True when every role the user holds now is supplied by their profiles plus ``new_profile``.

        User.validate() re-derives ``roles`` from ``role_profiles`` on every save and drops
        any role no profile supplies. Attaching a profile therefore makes the user's
        directly-held roles (e.g. a System Manager with no profile) disappear on the next
        plain save, unless the profiles already cover them.
        """
        supplied = set()
        for profile in [*held_profiles, new_profile]:
            supplied.update(r.role for r in frappe.get_cached_doc("Role Profile", profile).roles)
        held = frappe.get_all("Has Role", filters={"parent": user_name, "parenttype": "User"}, pluck="role")
        return set(held) <= supplied

    @staticmethod
    def _attach_member_profile(user, held_profiles: list, role_profile_name: str) -> None:
        from verenigingen.services.member.account.user_role_profile_calculator import (
            record_requested_profile,
        )

        if role_profile_name not in held_profiles:
            user.append("role_profiles", {"role_profile": role_profile_name})
        record_requested_profile(user, role_profile_name, keep_existing=True)
        # Security: True only inside an approval's authorised_follow_on_steps (#3822), else None.
        user.save(ignore_permissions=follow_on_ignore_permissions())

    @staticmethod
    def _record_member_profile_as_sync_granted(user_name: str) -> None:
        """Mark the member profile as the sync's own although it is not attached (role path).

        Without any record the first sync takes its bootstrap branch and withdraws every
        built-in profile the user holds (e.g. a hand-assigned Volunteer) that it does not derive.
        A saved User doc would re-derive roles and drop the direct role just granted, so the
        marker is written straight to the column, as the sync does when only the record moved.
        """
        from verenigingen.services.member.account.user_role_profile_calculator import (
            PROFILE_MEMBER,
            SYNC_GRANTED_FIELD,
            read_sync_granted_profiles,
        )

        if not frappe.get_meta("User").has_field(SYNC_GRANTED_FIELD):
            return
        recorded = read_sync_granted_profiles(user_name) or []
        frappe.db.set_value(
            "User",
            user_name,
            SYNC_GRANTED_FIELD,
            json.dumps(sorted({*recorded, PROFILE_MEMBER})),
            update_modified=False,
        )

    def _grant_member_role_directly(self, user_name: str) -> None:
        """Write the Verenigingen Member role as a Has Role row; no profile, no role replacement."""
        if not frappe.db.exists("Role", "Verenigingen Member"):
            self.create_verenigingen_member_role()
        ensure_role_survives_profile_resync(user_name, "Verenigingen Member")

    @staticmethod
    def _is_staff_account(user_name: str) -> bool:
        """Administrator, or any user holding System Manager (Has Role rows, not just cached roles)."""
        if user_name == "Administrator":
            return True
        return bool(
            frappe.db.exists(
                "Has Role", {"parent": user_name, "parenttype": "User", "role": "System Manager"}
            )
        )

    def _assign_individual_member_roles(self, user_name: str) -> str:
        """
        Fallback method to assign individual roles when role profile is not available.

        Args:
            user_name: Username/email of the user

        Returns:
            str: Username if successful

        Raises:
            Exception: If role assignment fails
        """
        try:
            # Define the roles that members need for portal access
            # No explicit "All" (#2860): it is an automatic role every user already has, and a
            # stored Has Role row for it carries desk_access=1, which alone makes the account a
            # System User again on its next save.
            member_roles = [
                "Verenigingen Member",  # Primary member role for all member access
            ]

            # Check if Verenigingen Member role exists, create if not
            if not frappe.db.exists("Role", "Verenigingen Member"):
                self.create_verenigingen_member_role()

            # Add roles to user
            user = frappe.get_doc("User", user_name)

            # Reached only for a brand-new account whose member profile record is missing:
            # add_member_roles_to_user() sends every existing user (linked_existing, staff)
            # down the additive path instead (#1294, #3217/#3218), so nothing is cleared that
            # anyone assigned.
            user.roles = []

            for role in member_roles:
                if not frappe.db.exists("Role", role):
                    self.logger.warning(f"Role {role} does not exist, skipping")
                    continue
                # Always add the role since we cleared roles above
                user.append("roles", {"role": role})

            # Ensure user is enabled
            if not user.enabled:
                user.enabled = 1

            # Save with proper permissions (no bypass). The roles are set here, not recalculated.
            from verenigingen.services.member.account.user_role_profile_calculator import (
                enabling_handled_by_caller,
            )

            with enabling_handled_by_caller():
                user.save()
            # #1195: the appends above are silently defeated by User.validate()'s
            # role-profile re-derivation if `user_name` carries a Role Profile that
            # doesn't include one of `member_roles`. Existing users no longer reach
            # this method (#1294), so this is a safety net for a new account; verify
            # and fall back to a direct Has Role insert for each.
            for role in member_roles:
                if frappe.db.exists("Role", role):
                    ensure_role_survives_profile_resync(user_name, role)
            self.logger.info(f"Assigned individual roles to user {user_name}: {member_roles}")

            return user.name

        except Exception as e:
            self.logger.error(
                f"Error assigning individual member roles to user {user_name}: {str(e)}\n\nTraceback: {frappe.get_traceback()}"
            )
            raise

    def set_member_user_modules(self, user_name: str) -> None:
        """
        Set allowed modules for member users - restrict to relevant modules only.

        Args:
            user_name: Username/email of the user

        Returns:
            None

        Raises:
            frappe.ValidationError: If module restriction setup fails
        """
        try:
            # Define modules that members should have access to
            allowed_modules = [
                "Verenigingen",  # Main app module
                "Core",  # Essential Frappe core functionality
                "Desk",  # Basic desk access
                "Home",  # Home page access
            ]

            user = frappe.get_doc("User", user_name)

            # Clear existing module access and set only allowed ones
            user.set("block_modules", [])

            # Get all available modules
            all_modules = frappe.get_all("Module Def", fields=["name"])

            # Block all modules except the allowed ones
            for module in all_modules:
                if module.name not in allowed_modules:
                    user.append("block_modules", {"module": module.name})

            # Module restriction is a mechanical step driven by the role
            # profile, not discretionary. secure_document_operation would
            # require User:write (System Manager only), but the ACR pipeline
            # that invokes this is already authorization-gated upstream.
            # Security: gated upstream by @high_security_api at API entry + Roles.ADMIN_ROLES check in validate_processing_permissions.
            user.save(ignore_permissions=True)
            self.logger.info(f"Set module restrictions for user {user_name}")

        except NON_RESUMABLE_DB_ERRORS:
            # A 1213/1205 is not "module restriction failed, carry on": the unit of work is gone (1213) or
            # half-applied (1205), and the caller owns the retry (#4535, #4485).
            raise
        except Exception as e:
            self.logger.error(
                f"Error setting module restrictions for user {user_name}: {str(e)}\n\nTraceback: {frappe.get_traceback()}"
            )

    def create_verenigingen_member_role(self) -> None:
        """
        Create the Verenigingen Member role for consolidated member access.

        This role provides access to member portal functionality without
        granting full desk access.

        Returns:
            None

        Raises:
            frappe.ValidationError: If role creation fails
        """
        try:
            role = frappe.new_doc("Role")
            role.role_name = "Verenigingen Member"
            role.desk_access = 0  # Portal users don't need desk access
            role.is_custom = 1  # This is a custom role for the app

            # WHY system_operation (#3544): the role is created from a hardcoded name by the member
            # provisioning pipeline, whose caller (a Treasurer) holds no Role create right, and the creation
            # user may no longer hold System Manager to escalate to.
            role_result = secure_document_operation(
                operation="insert",
                doc=role,
                justification="Create Verenigingen Member role for member portal access",
                system_operation=True,
            )

            if not role_result.success:
                self.logger.error(
                    f"Failed to create Verenigingen Member role: {'; '.join(role_result.errors)}"
                )
                frappe.throw(
                    _("Failed to create Verenigingen Member role: {0}").format("; ".join(role_result.errors))
                )

            self.logger.info("Created Verenigingen Member role successfully")

        except Exception as e:
            self.logger.error(
                f"Error creating Verenigingen Member role: {str(e)}\n\nTraceback: {frappe.get_traceback()}"
            )
            raise


def get_member_role_service() -> MemberRoleService:
    """Get singleton instance of MemberRoleService"""
    return MemberRoleService()
