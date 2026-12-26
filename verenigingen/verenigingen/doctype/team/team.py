# Copyright (c) 2025, Your Organization and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder import DocType
from frappe.utils import getdate

from verenigingen.events.team_events import (
    emit_team_leadership_changed,
    emit_team_membership_changed,
    emit_team_settings_changed,
)
from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    critical_api,
    development_only_api,
    high_security_api,
    standard_api,
)
from verenigingen.utils.security_decorators import development_only


class Team(Document):
    """
    Clean Team DocType controller with separated concerns.

    This controller focuses only on document lifecycle events
    and delegates business logic to service classes.
    """

    def validate(self):
        """Validate team document"""
        from verenigingen.services.team_service import TeamValidationService

        TeamValidationService().validate_dates(self)
        # First: the checks below read is_active, which this may still change
        TeamValidationService().validate_team_member_rows(self)
        TeamValidationService().validate_team_members(self)
        TeamValidationService().validate_role_profile_configuration(self)
        TeamValidationService().validate_responsibility_assignments(self)
        self._validate_unique_roles()
        self._update_team_lead()

    def _validate_links(self):
        """Frappe checks links before it calls any hook, so assignments to a member row that is
        gone have to be settled here (#4833)."""
        from verenigingen.services.team_service import TeamValidationService

        moved = TeamValidationService().release_assignments_to_gone_rows(self)
        try:
            super()._validate_links()
        finally:
            # The new rows are not stored yet, so the link check would not find them
            for responsibility, member_row in moved:
                responsibility.assigned_to = member_row

    def before_save(self):
        """Store document state before save for change tracking"""
        if not self.is_new():
            # Store full document state for proper change tracking
            self._doc_before_save = frappe.get_doc("Team", self.name)

    def on_update(self):
        """Handle team member changes with event emission for background processing"""
        if hasattr(self, "_team_member_changes_processed"):
            return  # Prevent recursive calls

        self._tell_which_responsibilities_are_free()

        try:
            self._team_member_changes_processed = True

            # Emit events for significant changes to trigger background operations
            if hasattr(self, "_doc_before_save") and self._doc_before_save:
                self._emit_team_change_events(self._doc_before_save)
                self._refresh_expense_approvers(self._doc_before_save)

        finally:
            if hasattr(self, "_team_member_changes_processed"):
                delattr(self, "_team_member_changes_processed")
            # NOTE: Do NOT delete _doc_before_save here. Frappe manages this attribute,
            # and doc_event hooks (on_team_lead_change, on_team_members_change) run AFTER
            # the controller's on_update() and need it for has_value_changed().

    def _tell_which_responsibilities_are_free(self):
        """One message, and only for a save that went through (#4833)."""
        released = self.flags.pop("released_responsibilities", None)
        if released:
            frappe.msgprint(
                _(
                    "Team {0}: these responsibilities no longer have anyone assigned, "
                    "because the team row they were assigned to was removed: {1}"
                ).format(self.name, ", ".join(released))
            )

    def _refresh_expense_approvers(self, old_doc):
        """A member leaving the team, or a new Team.chapter, can strand an approver (#2532)."""
        from verenigingen.services.volunteer.expense_approver_route_refresh import refresh_after_team_change

        refresh_after_team_change(self, old_doc)

    def after_insert(self):
        """Handle initial team member assignments"""
        self.handle_team_member_changes()

    def _validate_unique_roles(self):
        """Validate unique role constraints"""
        from verenigingen.services.team_service import TeamService

        TeamService().validate_unique_roles(self)

    def _update_team_lead(self):
        """Auto-populate team_lead field from active Team Leader"""
        current_leader = None

        for member in self.team_members or []:
            if member.is_active and member.team_role and member.volunteer:
                try:
                    team_role_doc = frappe.get_cached_doc("Team Role", member.team_role)
                    if team_role_doc and team_role_doc.is_team_leader:
                        # Get the user associated with this volunteer
                        volunteer_doc = frappe.get_doc("Volunteer", member.volunteer)
                        if volunteer_doc.member:
                            user = frappe.db.get_value("Member", volunteer_doc.member, "user")
                            if user:
                                current_leader = user
                                break
                except frappe.DoesNotExistError:
                    continue

        self.team_lead = current_leader

    def handle_team_member_changes(self):
        """Handle team member changes and update assignment history"""
        if not hasattr(self, "_doc_before_save") or self._doc_before_save is None:
            # For new teams, add all active members to history
            for member in self.team_members or []:
                if member.is_active and member.volunteer:
                    self.add_team_assignment_history(
                        member.volunteer, member.team_role, member.from_date, row_name=member.name
                    )
            return

        # Rows are identified by their own name (#2265): a volunteer can hold several rows
        # with the same from_date, and (volunteer, from_date) collapses them into one.
        pairs, added, removed = self._pair_member_rows(self._doc_before_save)
        self._relink_renamed_rows(pairs)

        for member in added:
            if member.is_active:
                self.add_team_assignment_history(
                    member.volunteer, member.team_role, member.from_date, row_name=member.name
                )

        for old_member, member in pairs:
            # Check for role changes (same row, different team_role or role)
            role_changed = (
                old_member.role != member.role
                or old_member.team_role != member.team_role
                or old_member.role_type != member.role_type
            )

            if role_changed and old_member.is_active and member.is_active:
                # Role changed - complete old assignment and create new one
                change_date = frappe.utils.today()
                self.complete_team_assignment_history(
                    old_member.volunteer,
                    old_member.team_role,
                    old_member.from_date,
                    change_date,
                    row_name=member.name,
                )
                # Start new assignment with new role using today's date
                self.add_team_assignment_history(
                    member.volunteer,
                    member.team_role,
                    change_date,  # Use change date, not original from_date
                    row_from_date=member.from_date,
                    row_name=member.name,
                )

            # Check if member was reactivated
            elif not old_member.is_active and member.is_active:
                self.add_team_assignment_history(
                    member.volunteer, member.team_role, member.from_date, row_name=member.name
                )
            # Check if member was deactivated
            elif old_member.is_active and not member.is_active:
                end_date = member.to_date or frappe.utils.today()
                self.complete_team_assignment_history(
                    member.volunteer,
                    member.team_role,
                    member.from_date,
                    end_date,
                    row_name=member.name,
                )

        # Find removed assignments
        for old_member in removed:
            if old_member.is_active:
                # Member was removed entirely
                end_date = frappe.utils.today()
                self.complete_team_assignment_history(
                    old_member.volunteer,
                    old_member.team_role,
                    old_member.from_date,
                    end_date,
                    row_name=old_member.name,
                )

    def add_team_assignment_history(
        self, volunteer_id: str, team_role: str, start_date: str, row_from_date=None, row_name=None
    ):
        """Add active assignment to volunteer history when joining team"""
        from verenigingen.services.team_service import TeamService

        return TeamService().add_assignment_history(
            self, volunteer_id, team_role, start_date, row_from_date=row_from_date, row_name=row_name
        )

    def complete_team_assignment_history(
        self, volunteer_id: str, team_role: str, start_date: str, end_date: str, row_name=None
    ):
        """Complete volunteer assignment history when leaving team"""
        from verenigingen.services.team_service import TeamService

        return TeamService().complete_assignment_history(
            self, volunteer_id, team_role, start_date, end_date, row_name=row_name
        )

    def get_role_description_for_history(self, team_member):
        """Generate role description for assignment history using Team Role system"""
        from verenigingen.services.team_service import TeamService

        return TeamService()._get_role_description_for_history(team_member)

    def _handle_team_member_changes_atomic(self):
        """Handle team member changes with proper error handling"""
        try:
            # Transaction already managed by Frappe framework
            # No nested transaction needed - let Frappe handle rollback
            self.handle_team_member_changes()

            # Validate that all assignment history updates succeeded
            self._validate_assignment_history_consistency()

        except Exception as e:
            # Log the error for debugging
            frappe.log_error(f"Team member change failed for {self.name}: {e}", "Team Member Change Error")
            # Re-raise to trigger framework rollback
            raise

    def _validate_assignment_history_consistency(self):
        """Validate that assignment history is consistent after changes"""
        try:
            # Check that active team members have corresponding assignment history
            active_members = [m for m in self.team_members if m.is_active and m.volunteer]

            for member in active_members:
                # Verify assignment history exists for this member (child table in Volunteer)
                from verenigingen.services.team_service import TeamService

                history_exists = TeamService.has_active_history(member.volunteer, self.name, member.name)

                if not history_exists:
                    # This indicates a consistency problem - attempt to fix it automatically
                    try:
                        # Try to create the missing assignment history
                        success = self.add_team_assignment_history(
                            member.volunteer,
                            member.team_role or member.role or "Team Member",
                            member.from_date or frappe.utils.today(),
                            row_name=member.name,
                        )

                        if success:
                            frappe.logger().info(
                                f"✅ Auto-fixed missing assignment history for {member.volunteer_name} in team {self.name}"
                            )
                        else:
                            # Create more informative error message with resolution steps
                            error_msg = (
                                f"Assignment history missing for volunteer '{member.volunteer_name}' "
                                f"in team '{self.name}'. "
                                f"\n\nTo fix this issue manually:\n"
                                f"1. Go to Workspace > Teams > {self.name}\n"
                                f"2. Remove and re-add the volunteer: {member.volunteer_name}\n"
                                f"3. Or run: fix_missing_assignment_history('{self.name}', '{member.volunteer}')\n\n"
                                f"Technical details: Active team member without corresponding Assignment History record"
                            )
                            frappe.log_error(error_msg, "Assignment History - Action Required")

                    except Exception as fix_error:
                        # Fallback to informative error if auto-fix fails
                        error_msg = (
                            f"Assignment history missing for volunteer '{member.volunteer_name}' "
                            f"in team '{self.name}'. Auto-repair failed: {str(fix_error)[:100]}\n\n"
                            f"Manual fix required:\n"
                            f"1. Go to Workspace > Teams > {self.name}\n"
                            f"2. Remove and re-add the volunteer: {member.volunteer_name}\n"
                            f"3. Or run: fix_missing_assignment_history('{self.name}', '{member.volunteer}')"
                        )
                        frappe.log_error(error_msg, "Assignment History - Manual Fix Required")

        except Exception as e:
            # Create informative error message for validation failures
            error_msg = (
                f"Assignment history validation failed for team '{self.name}'. "
                f"Error: {str(e)[:100]}{'...' if len(str(e)) > 100 else ''}\n\n"
                f"This may indicate data consistency issues. "
                f"Consider running team data validation or contact administrator."
            )
            frappe.log_error(error_msg, "Team Assignment History Validation Error")

    def _emit_team_change_events(self, old_doc):
        """Emit events for significant team changes to trigger background processing"""
        try:
            # Detect team membership changes
            self._detect_and_emit_membership_changes(old_doc)

            # Detect settings changes
            self._detect_and_emit_settings_changes(old_doc)

            # Detect leadership changes
            self._detect_and_emit_leadership_changes(old_doc)

        except Exception as e:
            frappe.log_error(
                f"Failed to emit team change events for {self.name}: {str(e)}", "Team Event Emission Error"
            )

    def _pair_member_rows(self, old_doc):
        """Match the rows of this save to the rows of the saved copy (#2265).

        Returns ``(pairs, added, removed)``: ``(old, new)`` row pairs, new rows with no old
        counterpart, and old rows with no new one. A row is identified by its name, never by
        (volunteer, from_date): a volunteer can hold several same-day rows. A save that
        rewrites ``team_members`` without names (API, import) gives every row a fresh name, so
        a new row that matches no old name is paired with a still-unmatched old row of the
        same volunteer, start date, role and active flag before it counts as added.
        """
        old_rows = [m for m in old_doc.team_members or [] if m.volunteer]
        old_by_name = {m.name: m for m in old_rows}
        pairs, unnamed, matched = [], [], set()
        for row in (m for m in self.team_members or [] if m.volunteer):
            old = old_by_name.get(row.name) if row.name else None
            if old:
                pairs.append((old, row))
                matched.add(old.name)
            else:
                unnamed.append(row)
        removed = [m for m in old_rows if m.name not in matched]
        added = []
        for row in unnamed:
            twin = next((o for o in removed if self._row_signature(o) == self._row_signature(row)), None)
            if twin:
                removed.remove(twin)
                pairs.append((twin, row))
            else:
                added.append(row)
        return pairs, added, removed

    @staticmethod
    def _row_signature(member):
        from_date = member.from_date
        return (
            member.volunteer,
            str(getdate(from_date)) if from_date else None,
            member.team_role,
            bool(member.is_active),
        )

    def _relink_renamed_rows(self, pairs):
        """Point history entries at the new name of a row that was re-created under one."""
        for old, row in pairs:
            if old.name != row.name:
                frappe.db.set_value(
                    "Volunteer Assignment",
                    {
                        "reference_doctype": "Team",
                        "reference_name": self.name,
                        "reference_row": old.name,
                    },
                    "reference_row",
                    row.name,
                    update_modified=False,
                )

    def _detect_and_emit_membership_changes(self, old_doc):
        """Detect and emit team membership changes"""
        # Match by row, not volunteer: a volunteer may hold several rows (#2265)
        pairs, added, removed = self._pair_member_rows(old_doc)
        self._relink_renamed_rows(pairs)

        # Find added members
        for member in added:
            if member.is_active:
                emit_team_membership_changed(
                    self.name,
                    {
                        "volunteer": member.volunteer,
                        "action": "added",
                        "role": member.team_role,
                        "from_date": member.from_date,
                        "row_name": member.name,
                        "changed_by": frappe.session.user,
                    },
                )

        # Find removed members
        for old_member in removed:
            if old_member.is_active:
                emit_team_membership_changed(
                    self.name,
                    {
                        "volunteer": old_member.volunteer,
                        "action": "removed",
                        "old_role": old_member.team_role,
                        "from_date": old_member.from_date,
                        "row_name": old_member.name,
                        "to_date": frappe.utils.today(),
                        "changed_by": frappe.session.user,
                    },
                )

        # Find role changes and status changes
        for old_member, member in pairs:
            # Check for role change
            if old_member.team_role != member.team_role and old_member.is_active and member.is_active:
                emit_team_membership_changed(
                    self.name,
                    {
                        "volunteer": member.volunteer,
                        "action": "role_changed",
                        "role": member.team_role,
                        "old_role": old_member.team_role,
                        "from_date": member.from_date,
                        "row_name": member.name,
                        "changed_by": frappe.session.user,
                    },
                )

            # Check for status change from active to inactive
            if old_member.is_active and not member.is_active:
                emit_team_membership_changed(
                    self.name,
                    {
                        "volunteer": member.volunteer,
                        "action": "removed",
                        "old_role": old_member.team_role,
                        "from_date": old_member.from_date,
                        "row_name": member.name,
                        "to_date": frappe.utils.today(),
                        "changed_by": frappe.session.user,
                    },
                )

            # Check for status change from inactive to active
            elif not old_member.is_active and member.is_active:
                emit_team_membership_changed(
                    self.name,
                    {
                        "volunteer": member.volunteer,
                        "action": "added",
                        "role": member.team_role,
                        "from_date": member.from_date,
                        "row_name": member.name,
                        "changed_by": frappe.session.user,
                    },
                )

    def _detect_and_emit_settings_changes(self, old_doc):
        """Detect and emit team settings changes"""
        important_fields = [
            "enable_role_profiles",
            "default_role_profile",
            "is_active",
            "team_description",
            "team_type",
        ]

        changed_fields = []
        for field in important_fields:
            if self.has_value_changed(field):
                changed_fields.append(field)

        if changed_fields:
            emit_team_settings_changed(
                self.name, {"changed_fields": changed_fields, "changed_by": frappe.session.user}
            )

    def _detect_and_emit_leadership_changes(self, old_doc):
        """Detect and emit team leadership changes"""
        if self.has_value_changed("team_lead"):
            emit_team_leadership_changed(
                self.name,
                {
                    "old_lead": old_doc.team_lead,
                    "new_lead": self.team_lead,
                    "changed_by": frappe.session.user,
                },
            )


# Backward compatibility API wrappers
@frappe.whitelist()
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def get_team_members(team):
    """Get team members with volunteer info - backward compatibility wrapper"""
    from verenigingen.api.team_management import get_team_members as _get_team_members

    return _get_team_members(team)


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def sync_team_with_volunteers(team_name: str = None):
    """Sync team members with volunteer system - backward compatibility wrapper"""
    from verenigingen.api.team_management import sync_team_with_volunteers as _sync_team_with_volunteers

    return _sync_team_with_volunteers(team_name)


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def get_role_profile_preview(team_name: str):
    """Get preview of role profiles - backward compatibility wrapper"""
    from verenigingen.api.team_management import get_role_profile_preview as _get_role_profile_preview

    return _get_role_profile_preview(team_name)


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def bulk_apply_team_role_profiles(team_name: str):
    """Apply role profiles to team members - backward compatibility wrapper"""
    from verenigingen.api.team_management import (
        bulk_apply_team_role_profiles as _bulk_apply_team_role_profiles,
    )

    return _bulk_apply_team_role_profiles(team_name)


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def fix_all_missing_assignment_history():
    """Fix missing assignment history - backward compatibility wrapper"""
    from verenigingen.api.team_admin_utilities import (
        fix_all_missing_assignment_history as _fix_all_missing_assignment_history,
    )

    return _fix_all_missing_assignment_history()


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def fix_missing_assignment_history(team_name: str = None, volunteer_name: str = None):
    """Fix missing assignment history for specific team/volunteer - backward compatibility wrapper"""
    from verenigingen.api.team_admin_utilities import (
        fix_missing_assignment_history as _fix_missing_assignment_history,
    )

    return _fix_missing_assignment_history(team_name, volunteer_name)


@frappe.whitelist()
@development_only_api(operation_type=OperationType.UTILITY)
def debug_team_assignments():
    """Debug team assignments - backward compatibility wrapper"""
    from verenigingen.api.team_admin_utilities import debug_team_assignments as _debug_team_assignments

    return _debug_team_assignments()


def _is_team_admin(user):
    """Roles that see every team. Shared so both permission halves use one list."""
    user_roles = frappe.get_roles(user)
    return Roles.SYSTEM_MANAGER in user_roles or Roles.VERENIGINGEN_ADMIN in user_roles


def _user_active_team_names(user):
    """Teams where `user` holds an ACTIVE Team Member row, resolved via Member -> Volunteer.

    Returns an empty list when the actor has no Member record, no Volunteer record,
    or no active membership. Shared by get_team_permission_query_conditions and
    has_team_permission so the list and document halves cannot drift apart.

    A team_lead needs no branch of its own: Team._update_team_lead derives that field
    from an active Team Member row whose Team Role carries is_team_leader, so a team
    lead is always also an active member of the team they lead.

    ALL of the member's volunteers are considered, not just one. `tabVolunteer` has no
    unique index on `member`, and utils/member_utils.py documents a production path
    where a swallowed error creates a second Volunteer for a member who already has
    one. Resolving a single record with frappe.db.get_value (which orders by creation
    ASC) would silently pick the older duplicate and drop every team reached through
    the other -- and now that a doc-level check consumes this, that is an access
    denial, not just a thin list. permissions.py:1500, :1533 and :1578 iterate for the
    same reason.

    The actor is resolved by the `user` LINK only, deliberately not via
    get_member_name_for_user, whose Member.email fallback would let an email match
    stand in for an account link inside an authorization gate.
    """
    member = frappe.db.get_value("Member", {"user": user}, "name")
    if not member:
        return []

    # get_all, not get_list: a permission helper must not recurse into permission
    # checks (Volunteer has a permission query of its own).
    volunteers = frappe.get_all("Volunteer", filters={"member": member}, pluck="name")
    if not volunteers:
        return []

    TM = DocType("Team Member")
    team_memberships = (
        frappe.qb.from_(TM)
        .select(TM.parent)
        .distinct()
        .where(TM.volunteer.isin(volunteers) & (TM.is_active == 1))
    ).run(as_dict=True)

    return [team.parent for team in team_memberships]


def has_team_permission(doc, user=None, ptype=None):
    """Document-level check for Team. Mirrors get_team_permission_query_conditions.

    Team had a permission query and NO has_permission hook. Those two halves have
    disjoint coverage -- frappe/model/db_query.py calls frappe.has_permission WITHOUT
    a doc, so the hook never runs for lists, and frappe.client.get calls
    doc.check_permission() (frappe/client.py:104), which never consults the query --
    so doc-level access fell entirely to DocPerms, and team.json grants
    `Verenigingen Member` read with no if_owner. MEASURED against real config before
    this fix: get_team_permission_query_conditions -> `` `tabTeam`.name = '' `` (zero
    teams in any list view) and frappe.has_permission("Team", "read", doc=<any>) ->
    True. Because the Team Member child rows travel with the parent, that disclosed
    team rosters -- volunteer, role, dates, status -- plus team_lead and chapter.

    The third parameter is named `ptype` rather than `permission_type` because that is
    the keyword frappe actually passes; see has_employee_permission in
    verenigingen/permissions.py for why the distinction matters. The value is ignored
    here: this check narrows an existing DocPerm grant and never widens one, so read
    and write both resolve to "is the actor on this team". Team's only non-admin write
    grant is the `Team Lead` role, which this scopes from every team to their own.

    Access:
    - System Manager / Verenigingen Administrator: all teams
    - The creator of the team: that team
    - Anyone holding an active Team Member row on that team: that team
    """
    if not user:
        user = frappe.session.user

    if _is_team_admin(user):
        return True

    # A document being inserted is not yet in the database, so there is nothing to
    # scope: creation is governed by the create DocPerm (System Manager, Verenigingen
    # Administrator, Team Lead), and the first two short-circuit above. Test __islocal
    # rather than an empty name -- Team autonames from team_name, so a new document
    # already HAS a name and a name-based test would deny every insert.
    if not isinstance(doc, str) and doc.get("__islocal"):
        return True

    team_name = doc if isinstance(doc, str) else getattr(doc, "name", None)
    if not team_name:
        return True

    # The creator keeps the team they created. `Team Lead` holds create AND write on
    # Team with no if_owner, so without this branch that role could insert a team (the
    # __islocal arm above) and be denied on the very next read: at insert time there is
    # no Team Member row yet and _update_team_lead leaves team_lead empty, so nothing
    # below would match and the team would be editable only by an administrator.
    owner = doc.get("owner") if not isinstance(doc, str) else frappe.db.get_value("Team", team_name, "owner")
    if owner and owner == user:
        return True

    # Deliberately NOT wrapped in try/except, unlike the query below. This is an
    # authorization decision, and a swallowed failure here returns False, which is
    # indistinguishable from "policy says no". A permission check that throws is
    # visible; one that quietly denies is not.
    return team_name in _user_active_team_names(user)


def get_team_permission_query_conditions(user=None):
    """Get permission query conditions for Teams.

    Kept in lockstep with has_team_permission -- see its docstring for why both halves
    are required. One asymmetry is deliberate: this half swallows a failure and returns
    a blanket denial (fail closed, with an Error Log row), while the doc-level check
    lets it raise. A quietly empty list view is recoverable; a quietly wrong
    authorization answer is not.
    """
    try:
        if not user:
            user = frappe.session.user

        if _is_team_admin(user):
            return ""

        conditions = []

        # Gated on actually owning a team so that a user who owns none still falls
        # through to the blanket denial below rather than to a condition that matches
        # nothing. Same result, but it keeps "no access" expressed as no access.
        if frappe.db.exists("Team", {"owner": user}):
            conditions.append(f"`tabTeam`.owner = {frappe.db.escape(user)}")

        team_names = _user_active_team_names(user)
        if team_names:
            escaped_teams = [frappe.db.escape(name) for name in team_names]
            conditions.append(f"`tabTeam`.name in ({', '.join(escaped_teams)})")

        if conditions:
            return f"({' OR '.join(conditions)})"

        return "`tabTeam`.name = ''"

    except Exception as e:
        frappe.log_error(f"Error in team permission query: {str(e)}")
        return "`tabTeam`.name = ''"
