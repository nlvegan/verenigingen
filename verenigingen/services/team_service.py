"""
Team Service

Business logic service for team management operations,
extracted from the Team DocType controller to maintain clean architecture.
"""

import frappe
from frappe import _
from frappe.utils import cint, getdate, today

from verenigingen.services.infrastructure.base_service import StatelessService


class TeamService(StatelessService):
    """Service class for team business logic operations"""

    def __init__(self):
        """Initialize the Team Service"""
        super().__init__(service_name="TeamService")

    def sync_with_volunteers(self, team_doc):
        """Sync team members with volunteer system"""
        # Trigger volunteer assignment history updates
        if hasattr(team_doc, "handle_team_member_changes"):
            team_doc.handle_team_member_changes()
        self.logger.info(f"Successfully synced team {team_doc.name} with volunteers")
        return True

    def add_assignment_history(
        self,
        team_doc,
        volunteer_id: str,
        team_role: str,
        start_date: str,
        row_from_date=None,
        row_name=None,
    ):
        """Add assignment history for a team member.

        ``row_name`` is the Team Member row the entry describes (#2265): the one reliable
        identity, since rows of a volunteer can share their from_date and role. Without it
        (callers that only know the volunteer), ``row_from_date`` identifies the row when
        the history starts on a different day than the row (a role change starts today); it
        defaults to ``start_date``."""
        from verenigingen.utils.assignment_history_manager import AssignmentHistoryManager

        # Get the team member to access both team_role and role fields
        team_member = self._find_member_for_new_history(
            team_doc, volunteer_id, team_role, row_from_date or start_date, row_name
        )

        if not team_member:
            self.logger.warning(f"Could not find team member for volunteer {volunteer_id}")
            return False

        # Create role description using Team Role system
        role_description = self._get_role_description_for_history(team_member)

        success = AssignmentHistoryManager.add_assignment_history(
            volunteer_id=volunteer_id,
            assignment_type="Team",
            reference_doctype="Team",
            reference_name=team_doc.name,
            role=role_description,
            start_date=start_date,
            reference_row=team_member.name,
            claim_legacy=not self._same_role_sibling_rows(team_doc, team_member),
        )

        if success:
            self.logger.info(
                f"Added team assignment history for volunteer {volunteer_id}: {role_description}"
            )
        else:
            self.logger.error(
                f"Error adding team assignment history for volunteer {volunteer_id}: {role_description}"
            )

        return success

    @staticmethod
    def _find_member_for_new_history(team_doc, volunteer_id, team_role, row_from_date, row_name=None):
        """The row a new history entry describes (#2181, #2265).

        A ``row_name`` is the row's identity and decides alone. Without one (a caller that
        only knows the volunteer, or a job queued before #2265), rows are matched by
        (volunteer, from_date). Prefer the active row of that day holding ``team_role``, then the legacy date-only
        match. It never picks "any row holding the role": a volunteer may hold the same
        team_role in two rows, and the wrong row's description is deduplicated against the
        other row's Active entry, so the changed row would get no history.
        """
        if row_name:
            return next((m for m in team_doc.team_members or [] if m.name == row_name), None)
        same_day = [
            m
            for m in team_doc.team_members or []
            if m.volunteer == volunteer_id and str(m.from_date) == str(row_from_date)
        ]
        holding = [m for m in same_day if m.is_active and m.team_role == team_role]
        for candidates in (holding, same_day):
            if candidates:
                return candidates[0]
        return None

    def complete_assignment_history(
        self,
        team_doc,
        volunteer_id: str,
        team_role: str,
        start_date: str,
        end_date: str,
        row_name=None,
    ):
        """Complete assignment history for a team member.

        ``row_name`` is the Team Member row whose entry ends (#2265); without it the row is
        matched by (volunteer, start_date), which cannot tell same-day rows apart."""
        from verenigingen.utils.assignment_history_manager import AssignmentHistoryManager

        # Get the team member to access both team_role and role fields
        team_member = self._find_member_to_complete(team_doc, volunteer_id, start_date, row_name)

        if not team_member:
            # Use team_role as-is if we can't find the member
            role_description = team_role or "Team Member"
        elif row_name and team_role and team_member.team_role != team_role:
            # The row holds another role by now (a role change job): describe the role that ends.
            role_description = self._get_role_description_for_history(
                frappe._dict(team_member.as_dict(), team_role=team_role)
            )
        else:
            # Create role description using Team Role system
            role_description = self._get_role_description_for_history(team_member)

        success = AssignmentHistoryManager.complete_assignment_history(
            volunteer_id=volunteer_id,
            assignment_type="Team",
            reference_doctype="Team",
            reference_name=team_doc.name,
            role=role_description,
            start_date=start_date,
            end_date=end_date,
            reference_row=row_name,
        )

        if success:
            self.logger.info(
                f"Completed team assignment history for volunteer {volunteer_id}: {role_description}"
            )
        else:
            self.logger.error(
                f"Error completing team assignment history for volunteer {volunteer_id}: {role_description}"
            )

        return success

    def _same_role_sibling_rows(self, team_doc, team_member):
        """Other active rows of the volunteer that hold the same role as ``team_member``.

        An entry that carries no row (written before #2265) cannot be told apart from theirs,
        so it must not be taken for ``team_member``."""
        description = self._get_role_description_for_history(team_member)
        return [
            m
            for m in team_doc.team_members or []
            if m.name != team_member.name
            and m.volunteer == team_member.volunteer
            and m.is_active
            and self._get_role_description_for_history(m) == description
        ]

    @staticmethod
    def has_active_history(volunteer, team_name, row_name):
        """Whether this Team Member row has an Active entry in the volunteer's history (#2265).

        An entry that carries another row's name does not count: two same-day rows of one
        volunteer would otherwise hide each other's missing entry. An entry written before
        rows were recorded carries none and counts for any row (the old behaviour)."""
        row_links = frappe.get_all(
            "Volunteer Assignment",
            filters={
                "parent": volunteer,
                "parenttype": "Volunteer",
                "reference_doctype": "Team",
                "reference_name": team_name,
                "status": "Active",
            },
            pluck="reference_row",
        )
        return any(link in (row_name, None, "") for link in row_links)

    @staticmethod
    def _find_member_to_complete(team_doc, volunteer_id, start_date, row_name):
        """The row an ending history entry describes: current rows first, then the saved copy
        from before this save (a removed row is only there)."""
        sources = [team_doc.team_members or []]
        if getattr(team_doc, "_doc_before_save", None):
            sources.append(team_doc._doc_before_save.team_members or [])
        for members in sources:
            for member in members:
                if row_name:
                    if member.name == row_name:
                        return member
                elif member.volunteer == volunteer_id and str(member.from_date) == str(start_date):
                    return member
        return None

    def _get_role_description_for_history(self, team_member):
        """Generate role description for assignment history using Team Role system"""
        role_description = "Team Member"  # Default fallback

        # Get the Team Role name as primary identifier
        if team_member.team_role:
            try:
                team_role_doc = frappe.get_cached_doc("Team Role", team_member.team_role)
                if team_role_doc:
                    role_description = team_role_doc.role_name
            except frappe.DoesNotExistError:
                # Fallback to role_type if Team Role doesn't exist
                role_description = team_member.role_type or "Team Member"
        elif team_member.role_type:
            # Fallback to old role_type system for backwards compatibility
            role_description = team_member.role_type

        # Append additional role description if provided
        if team_member.role and team_member.role.strip():
            role_description = f"{role_description} - {team_member.role}"

        return role_description

    def validate_team_member_changes(self, team_doc):
        """Validate team member changes before save"""
        # This could include business rule validation
        # that doesn't belong in the DocType controller
        return True

    def handle_member_role_change(self, team_doc, old_member, new_member):
        """Handle role changes for team members"""
        if not old_member or not new_member:
            return

        # Check for role changes
        role_changed = (
            old_member.role != new_member.role
            or old_member.team_role != new_member.team_role
            or old_member.role_type != new_member.role_type
        )

        if role_changed and old_member.is_active and new_member.is_active:
            # Role changed - complete old assignment and create new one
            change_date = frappe.utils.today()
            self.complete_assignment_history(
                team_doc,
                old_member.volunteer,
                old_member.team_role,
                old_member.from_date,
                change_date,
                row_name=old_member.name,
            )

            # Start new assignment with new role using today's date
            self.add_assignment_history(
                team_doc,
                new_member.volunteer,
                new_member.team_role,
                change_date,
                row_from_date=new_member.from_date,
                row_name=new_member.name,
            )

    def validate_unique_roles(self, team_doc):
        """Validate unique role constraints across teams"""
        # This logic could be moved here from the controller
        # to separate business logic from document lifecycle

        # Get all unique roles that need validation
        unique_roles_to_check = set()
        role_assignments = {}

        for member in team_doc.team_members:
            if not member.is_active or not member.team_role:
                continue

            try:
                team_role_doc = frappe.get_cached_doc("Team Role", member.team_role)
                if not team_role_doc or not team_role_doc.is_unique:
                    continue
                unique_roles_to_check.add(member.team_role)
            except frappe.DoesNotExistError:
                continue

            # Track assignments of unique roles
            role_name = team_role_doc.role_name
            if role_name not in role_assignments:
                role_assignments[role_name] = []

            role_assignments[role_name].append(
                {"volunteer_name": member.volunteer_name or member.volunteer, "team_role": member.team_role}
            )

        # If no unique roles to validate, exit early
        if not unique_roles_to_check:
            return True

        # REMOVED: Global validation across teams - unique roles should only be unique WITHIN a team
        # self._validate_unique_roles_globally(team_doc, unique_roles_to_check, role_assignments)

        # Check for violations within this team (this is the correct behavior)
        for role_name, assignments in role_assignments.items():
            if len(assignments) > 1:
                member_names = [a["volunteer_name"] for a in assignments]
                frappe.throw(
                    f"Unique role '{role_name}' conflicts. Assigned: {', '.join(member_names[:2])}...",
                    title="Role Conflict",
                )

        return True

    def _validate_unique_roles_globally(self, team_doc, unique_roles_to_check, role_assignments):
        """Validate unique roles across all teams with database-level concurrency protection"""

        if not unique_roles_to_check:
            return

        try:
            # Use proper parameterized query to prevent SQL injection
            roles_list = list(unique_roles_to_check)
            if not roles_list:
                return

            roles_placeholder = ", ".join(["%s"] * len(roles_list))
            existing_assignments = frappe.db.sql(
                f"""
                SELECT tm.parent, tm.volunteer, tm.volunteer_name, tm.team_role, tr.role_name
                FROM `tabTeam Member` tm
                INNER JOIN `tabTeam Role` tr ON tm.team_role = tr.name
                WHERE tm.team_role IN ({roles_placeholder})
                    AND tm.is_active = 1
                    AND tr.is_unique = 1
                    AND tm.parent != %s
                FOR UPDATE
            """,
                roles_list + [team_doc.name or ""],
                as_dict=True,
            )

            # Check for conflicts with existing assignments
            for assignment in existing_assignments:
                role_name = assignment.role_name
                if role_name in role_assignments:
                    # We have a conflict - this unique role is already assigned elsewhere
                    existing_assignee = assignment.volunteer_name or assignment.volunteer
                    existing_team = assignment.parent

                    frappe.throw(
                        f"'{role_name}' already assigned to {existing_assignee} in {existing_team}.",
                        title="Unique Role Conflict",
                    )

        except Exception as e:
            if "Unique role" in str(e) or "conflict" in str(e).lower():
                raise  # Re-raise validation errors
            else:
                # Log other errors but don't block the transaction
                self.logger.error(f"Error in unique role validation: {e}")


class TeamValidationService(StatelessService):
    """Separate service for team validation logic"""

    def __init__(self):
        """Initialize the Team Validation Service"""
        super().__init__(service_name="TeamValidationService")

    def validate_team_members(self, team_doc):
        """Validate team members data and structure"""
        # Check if there's at least one team leader
        has_leader = False

        for member in team_doc.team_members:
            if member.is_active and member.team_role:
                try:
                    team_role_doc = frappe.get_cached_doc("Team Role", member.team_role)
                    if team_role_doc and team_role_doc.is_team_leader:
                        has_leader = True
                        break
                except frappe.DoesNotExistError:
                    continue

        if not has_leader and team_doc.status == "Active" and team_doc.team_members:
            frappe.msgprint(_("Warning: Active team should have at least one active team leader"))

        return True

    def validate_role_profile_configuration(self, team_doc):
        """Validate role profile configuration"""
        # Validate default role profile exists
        if team_doc.default_role_profile and not frappe.db.exists(
            "Role Profile", team_doc.default_role_profile
        ):
            frappe.throw(_("Default Role Profile '{0}' does not exist").format(team_doc.default_role_profile))

        # Validate role-specific profiles if enabled
        if team_doc.enable_role_specific_profiles:
            if not team_doc.default_role_profile:
                frappe.msgprint(
                    _(
                        "Warning: Role-specific profiles are enabled but no default role profile is set. "
                        "Team members without specific role assignments will not get any role profile."
                    )
                )

            # Check for duplicate role assignments
            role_assignments = {}
            for row in team_doc.role_specific_profiles or []:
                if row.team_role:
                    if row.team_role in role_assignments:
                        frappe.throw(
                            _("Duplicate role profile assignment for Team Role '{0}'").format(row.team_role)
                        )
                    role_assignments[row.team_role] = row.role_profile

                    # Validate that the role profile exists
                    if row.role_profile and not frappe.db.exists("Role Profile", row.role_profile):
                        frappe.throw(_("Role Profile '{0}' does not exist").format(row.role_profile))

                    # Validate that the team role exists
                    if not frappe.db.exists("Team Role", row.team_role):
                        frappe.throw(_("Team Role '{0}' does not exist").format(row.team_role))

        self._validate_mapped_profiles(team_doc)
        return True

    def _validate_mapped_profiles(self, team_doc):
        """A team lead edits this mapping, and it decides their own roles (#1616).
        The national board profiles never belong on a team."""
        from verenigingen.services.member.account.role_profile_mapping_guard import validate_mapped_profiles
        from verenigingen.services.member.account.role_profile_mapping_row_guard import (
            refuse_rows_of_other_parents,
        )

        refuse_rows_of_other_parents(team_doc, "role_specific_profiles")
        mapped = {("default", team_doc.default_role_profile)} | {
            (row.team_role, row.role_profile) for row in team_doc.role_specific_profiles or []
        }
        previous = set()
        if not team_doc.is_new():
            previous = {("default", frappe.db.get_value("Team", team_doc.name, "default_role_profile"))} | {
                (row.team_role, row.role_profile)
                for row in frappe.get_all(
                    "Team Role Profile Assignment",
                    filters={"parenttype": "Team", "parent": team_doc.name},
                    fields=["team_role", "role_profile"],
                )
            }
        validate_mapped_profiles(
            mapped,
            previous,
            national_allowed=False,
            system_mapping=bool(team_doc.flags.get("system_profile_mapping")),
        )

    def validate_dates(self, team_doc):
        """Validate start and end dates"""
        if team_doc.end_date and team_doc.start_date and team_doc.end_date < team_doc.start_date:
            frappe.throw(_("End date cannot be before start date"))

        return True

    def validate_team_member_rows(self, team_doc):
        """Enforce the per-row rules `Team Member.validate()` stated but never ran.

        Team Member is a child table (`"istable": 1`), so Frappe never calls its own
        validate() -- see #596. `required volunteer` and `Team Role must exist` are
        already covered by the field's own `reqd`/Link-field validation, which DOES
        run for children regardless of custom validate(). Unique-role-per-team is
        already covered by `TeamService.validate_unique_roles`, called from
        `Team._validate_unique_roles()` in `Team.validate()`. Neither of those,
        nor anything else, checked a per-row date range or is_active/status
        consistency, so this is what's left to port.
        """
        from verenigingen.services.termination.termination_integration import note_active_team_place

        stored_rows = self._stored_rows(team_doc, "team_members")
        for member in team_doc.team_members or []:
            # getdate(), not a raw `<`: Frappe Date fields are not reliably typed --
            # frappe.utils.today() (the idiomatic way to set one, used throughout this
            # app, including by tests exercising this exact save path) returns a STRING,
            # while a row freshly loaded from the DB already holds a datetime.date. A
            # bare `member.to_date < member.from_date` raises TypeError the moment the
            # two sides disagree, rather than validating anything. Measured: this exact
            # line crashed 10 CI tests across 3 shards when this rule went live (#596).
            if member.to_date and member.from_date and getdate(member.to_date) < getdate(member.from_date):
                frappe.throw(_("Row {0}: End date cannot be before start date").format(member.idx))

            stored = stored_rows.get(member.name)
            self._settle_active_flag_and_status(member, stored)
            note_active_team_place(member)
            self._hint_active_after_end_date(member, stored)

        return True

    @staticmethod
    def _stored_rows(team_doc, table):
        """The rows of ``table`` as this team has them stored, by name. A new team has none."""
        stored_team = team_doc.get_doc_before_save()
        return {row.name: row for row in (stored_team.get(table) if stored_team else None) or []}

    @staticmethod
    def _settle_active_flag_and_status(member, stored):
        """Make ``is_active`` and ``status`` agree; permission checks read both (#4812).

        The field that was changed decides. Without exactly one changed field (a new row, both
        changed, or a contradiction that was already stored) the row is inactive: becoming
        active gives access, so only a clear change may do that.
        """
        member.is_active = cint(member.is_active)
        if bool(member.is_active) == (member.status == "Active"):
            return

        active = False
        if stored:
            flag_changed = member.is_active != cint(stored.is_active)
            status_changed = (member.status or "") != (stored.status or "")
            if flag_changed != status_changed:
                active = bool(member.is_active) if flag_changed else member.status == "Active"

        member.is_active = int(active)
        if active:
            member.status = "Active"
        elif member.status == "Active":
            member.status = "Inactive"

    @staticmethod
    def _hint_active_after_end_date(member, stored):
        """Say so once when this save makes a row active with an end date of today or earlier."""
        if not member.is_active or not member.to_date or getdate(member.to_date) > getdate(today()):
            return
        already_so = stored and stored.is_active and stored.to_date
        if already_so and getdate(stored.to_date) == getdate(member.to_date):
            return
        frappe.msgprint(
            _("Row {0}: this team member is active, but the end date is {1}.").format(
                member.idx, frappe.format(member.to_date, "Date")
            )
        )

    def release_assignments_to_gone_rows(self, team_doc):
        """Clear stored assignments to a member row that this save removes, or that was already
        gone (#4833). Otherwise Frappe refuses every later save of the team.

        A row of another team stays (#4812), and a new assignment to a row that does not exist is
        left for the link check to refuse. When a client sends the member rows without names, the
        same membership gets a new row; its assignments are returned as (responsibility, new row)
        for the caller to set after the link check.
        """
        stored_team = team_doc.get_doc_before_save()
        if not stored_team:
            return []
        own_rows = {member.name for member in team_doc.team_members or []}
        gone = {row.assigned_to for row in stored_team.key_responsibilities or [] if row.assigned_to}
        gone -= own_rows
        if gone:
            gone -= set(
                frappe.get_all(
                    "Team Member",
                    filters={"name": ["in", list(gone)], "parent": ["!=", team_doc.name]},
                    pluck="name",
                )
            )
        if not gone:
            return []

        new_row_of = {old.name: new.name for old, new in team_doc._pair_member_rows(stored_team)[0]}
        moved, released = [], []
        for row in team_doc.key_responsibilities or []:
            if row.assigned_to not in gone:
                continue
            if row.assigned_to in new_row_of:
                moved.append((row, new_row_of[row.assigned_to]))
            else:
                released.append(row.responsibility or str(row.idx))
            row.assigned_to = None
        if released:
            team_doc.flags.released_responsibilities = released
            # Nobody sees the message in a sync. Lines below error level are not written by default.
            self.logger.error(
                f"Team {team_doc.name}: cleared assignments to removed member rows: {', '.join(released)}"
            )
        return moved

    def validate_responsibility_assignments(self, team_doc):
        """A responsibility can only be assigned to a member row of this team (#4812).

        Only new and changed assignments are checked: one that was wrong before this check
        existed must not block saving the team.
        """
        own_rows = {member.name for member in team_doc.team_members or []}
        stored_rows = self._stored_rows(team_doc, "key_responsibilities")
        refused = []
        for row in team_doc.key_responsibilities or []:
            stored = stored_rows.get(row.name)
            unchanged = stored and stored.assigned_to == row.assigned_to
            if row.assigned_to and row.assigned_to not in own_rows and not unchanged:
                refused.append(str(row.idx))

        if refused:
            frappe.throw(
                _(
                    "Responsibilities, row {0}: the assigned person is not a member of this team. "
                    "Choose a member of this team or leave the field empty."
                ).format(", ".join(refused))
            )

        return True


def get_team_service() -> TeamService:
    """Get instance of TeamService."""
    return TeamService()


def get_team_validation_service() -> TeamValidationService:
    """Get instance of TeamValidationService."""
    return TeamValidationService()
