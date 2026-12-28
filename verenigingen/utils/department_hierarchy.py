import hashlib

import frappe
from frappe import _
from frappe.utils import escape_html

from verenigingen.utils.notification_helpers import notify_administrators, was_delivered
from verenigingen.utils.secure_operations import secure_document_operation
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api, standard_api
from verenigingen.utils.security.staff_operation_gate import staff_only_global_operation
from verenigingen.utils.staff_alert_events import problem_reference
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.utils.user_role_grant import ensure_role_survives_profile_resync

SKIP_REALERT_SECONDS = 7 * 24 * 3600


class DepartmentHierarchyManager:
    """Manages department hierarchy for expense approval alignment with ERPNext"""

    def __init__(self):
        settings = frappe.get_single("Verenigingen Settings")
        if not settings.company:
            frappe.throw(_("Company not configured in Verenigingen Settings"))
        self.company = settings.company
        # Departments an approver sync could not find for self.company (#2551);
        # the daily sync reports these instead of claiming a clean success.
        self.skipped_departments = []

    def setup_association_departments(self):
        """Create complete department structure mirroring association hierarchy"""
        if not self.company:
            frappe.throw(_("No company configured. Cannot create departments."))

        # Create root structure
        self._create_root_departments()

        # Create chapter departments
        self._create_chapter_departments()

        # Create team departments
        self._create_team_departments()

        # Sync approvers
        self.sync_all_approvers()

        frappe.msgprint(_("Department hierarchy created successfully"))

    def _create_root_departments(self):
        """Create root department structure"""
        # National Organization (root)
        self._ensure_department("National Organization", parent=None)

        # Main branches
        self._ensure_department("National Board", parent="National Organization")
        self._ensure_department("Chapters", parent="National Organization")
        self._ensure_department("National Teams", parent="National Organization")
        self._ensure_department("National Committees", parent="National Organization")

    def _create_chapter_departments(self):
        """Create department for each active chapter"""
        chapters = frappe.get_all("Chapter", filters={"published": 1}, fields=["name", "region"])

        for chapter in chapters:
            # Main chapter department
            chapter_dept = f"Chapter {chapter.name}"
            self._ensure_department(chapter_dept, parent="Chapters")

            # Sub-departments
            self._ensure_department(f"{chapter_dept} Board", parent=chapter_dept)
            self._ensure_department(f"{chapter_dept} Teams", parent=chapter_dept)
            self._ensure_department(f"{chapter_dept} Volunteers", parent=chapter_dept)

    def _create_team_departments(self):
        """Create departments for teams"""
        # National teams (no chapter association)
        national_teams = frappe.get_all(
            "Team",
            filters={"chapter": ["is", "not set"], "status": "Active"},
            fields=["name", "team_name", "team_type"],
        )

        for team in national_teams:
            dept_name = f"{team.team_name} ({team.team_type or 'Team'})"
            self._ensure_department(dept_name, parent="National Teams")

    def _resolve_department_name(self, dept_name):
        """Resolve a human-readable department name to the actual stored record name.

        ERPNext's Department.autoname appends the company abbreviation
        (``"{department_name} - {abbr}"``) whenever a company is set — which it
        always is here, since __init__ requires one. The hierarchy is built with
        bare ``department_name`` values ("National Teams", "Chapter X Board"),
        so every lookup/exists check must translate through the stored name or
        it silently fails (no approvers synced, no employee department set, and
        _ensure_department would re-insert and hit a duplicate-PK error).

        Returns the real record name if a Department with this department_name
        exists FOR THIS MANAGER'S COMPANY, otherwise None. Both lookups are
        company-scoped: another company's same-named department must never be
        resolved, or ``_ensure_group`` would promote it (#2551).
        """
        # Exact record-name match first (already-abbreviated / no-company sites)
        if frappe.db.exists("Department", {"name": dept_name, "company": self.company}):
            return dept_name
        return frappe.db.get_value(
            "Department", {"department_name": dept_name, "company": self.company}, "name"
        )

    def _ensure_department(self, dept_name, parent=None):
        """Create department if it doesn't exist"""
        existing = self._resolve_department_name(dept_name)
        if existing:
            return frappe.get_doc("Department", existing)

        dept = frappe.get_doc(
            {"doctype": "Department", "department_name": dept_name, "company": self.company}
        )

        if parent:
            # Parents are referenced by their human-readable name but stored
            # abbreviated, so resolve to the actual record name.
            resolved_parent = self._resolve_department_name(parent)
            if not resolved_parent:
                # Never fall back to the raw name: it may be another company's
                # record, which must be neither promoted nor attached to (#2551).
                frappe.throw(
                    _("Parent department {0} not found for company {1}").format(parent, self.company)
                )
            dept.parent_department = resolved_parent
            self._ensure_group(resolved_parent)

        result = secure_document_operation(
            operation="insert",
            doc=dept,
            justification=f"Create department {dept_name} for association hierarchy management",
            required_permissions=["Department:create"],
        )

        if not result.success:
            frappe.log_error(
                f"Failed to create department {dept_name}: {'; '.join(result.errors)}",
                "Department Creation Security",
            )
            frappe.throw(_("Unable to create department: Security validation failed"))

        return dept

    def _ensure_group(self, dept_name):
        """Make an existing leaf Department a group so a child can attach to it.

        erpnext version-16 (01da148d49) rejects a child whose parent has
        ``is_group=0``. Departments are inserted as leaves, and sites that ran
        this setup before that rule hold their parents as leaves, so the parent
        is promoted when it first gains a child rather than at creation time.
        Saving it re-validates its own parent, so a legacy chain of leaves is
        promoted top-down.
        """
        if frappe.db.get_value("Department", dept_name, "is_group") != 0:
            return
        parent_doc = frappe.get_doc("Department", dept_name)
        if parent_doc.parent_department:
            self._ensure_group(parent_doc.parent_department)
        parent_doc.is_group = 1
        result = secure_document_operation(
            operation="save",
            doc=parent_doc,
            justification=f"Make department {dept_name} a group so child departments can attach",
            required_permissions=["Department:write"],
        )
        if not result.success:
            frappe.log_error(
                title="Department Creation Security",
                message=f"Failed to make department {dept_name} a group: {'; '.join(result.errors)}",
            )
            frappe.throw(_("Unable to create department: Security validation failed"))

    def get_volunteer_department(self, volunteer_name):
        """Determine appropriate department for a volunteer based on their assignments"""
        frappe.get_doc("Volunteer", volunteer_name)

        # Priority 1: Board positions
        board_positions = frappe.get_all(
            "Chapter Board Member",
            filters={"volunteer": volunteer_name, "is_active": 1},
            fields=["parent", "chapter_role"],
            order_by="from_date desc",
        )

        if board_positions:
            chapter = frappe.get_doc("Chapter", board_positions[0].parent)
            return f"Chapter {chapter.name} Board"

        # Priority 2: Team leadership positions
        team_leadership = frappe.db.sql(
            """
            SELECT tm.parent, t.team_name, t.chapter, t.team_type
            FROM `tabTeam Member` tm
            JOIN `tabTeam` t ON tm.parent = t.name
            WHERE tm.volunteer = %s
            AND tm.status = 'Active'
            AND tm.role IN ('Team Lead', 'Team Coordinator', 'Team Secretary')
            ORDER BY tm.from_date DESC
            LIMIT 1
        """,
            volunteer_name,
            as_dict=True,
        )

        if team_leadership:
            team = team_leadership[0]
            if team.chapter:
                chapter = frappe.get_doc("Chapter", team.chapter)
                return f"Chapter {chapter.name} Teams"
            else:
                return f"{team.team_name} ({team.team_type or 'Team'})"

        # Priority 3: Regular team membership
        team_memberships = frappe.db.sql(
            """
            SELECT tm.parent, t.team_name, t.chapter, t.team_type
            FROM `tabTeam Member` tm
            JOIN `tabTeam` t ON tm.parent = t.name
            WHERE tm.volunteer = %s
            AND tm.status = 'Active'
            ORDER BY tm.from_date DESC
            LIMIT 1
        """,
            volunteer_name,
            as_dict=True,
        )

        if team_memberships:
            team = team_memberships[0]
            if team.chapter:
                chapter = frappe.get_doc("Chapter", team.chapter)
                return f"Chapter {chapter.name} Volunteers"
            else:
                return "National Teams"

        # Default: National Organization
        return "National Organization"

    def sync_all_approvers(self):
        """Sync expense approvers from board positions to departments"""
        # National level
        self._sync_national_approvers()

        # Chapter level
        self._sync_chapter_approvers()

        # Team level (if teams have financial officers)
        self._sync_team_approvers()

    def _sync_national_approvers(self):
        """Sync national board approvers"""
        # Get national treasurer or financial officer
        settings = frappe.get_single("Verenigingen Settings")
        if not settings.national_board_chapter:
            return

        approvers = self._get_financial_approvers(settings.national_board_chapter)
        if approvers:
            self._update_department_approvers("National Board", approvers)

    def _sync_chapter_approvers(self):
        """Sync approvers for each chapter"""
        chapters = frappe.get_all("Chapter", filters={"published": 1})

        for chapter in chapters:
            # chapter_doc = frappe.get_doc("Chapter", chapter.name)
            chapter_doc = frappe.get_doc("Chapter", chapter.name)
            approvers = self._get_financial_approvers(chapter.name)

            if approvers:
                # Update chapter board department
                dept_name = f"Chapter {chapter_doc.name} Board"
                self._update_department_approvers(dept_name, approvers)

                # Also update parent chapter department for fallback
                parent_dept = f"Chapter {chapter_doc.name}"
                self._update_department_approvers(parent_dept, approvers)

    def _sync_team_approvers(self):
        """Sync approvers for teams that have financial responsibilities"""
        # This is optional - only if teams have their own budgets

    def sync_chapter_approvers_for_chapter(self, chapter_name, remove_approvers=(), system_operation=False):
        """
        Sync approvers for a single chapter to its department.

        Called by board member hooks when financial role holders change.
        More efficient than sync_all_approvers() for single-chapter updates.

        Args:
            chapter_name: Name of the chapter to sync
            remove_approvers: Users whose seat just ended or changed (#1682). When the
                chapter has no financial approver left they are taken off its departments
                (#1650: unassigned, not left stale); an approver added by hand stays.
            system_operation: The writes are system bookkeeping derived from board seats,
                not the acting user's discretionary edit (a board admin has no Department
                write).
        """
        if not frappe.db.exists("Chapter", chapter_name):
            frappe.logger().warning(
                f"Cannot sync department approvers: Chapter {chapter_name} does not exist"
            )
            return

        chapter_doc = frappe.get_doc("Chapter", chapter_name)
        approvers = self._get_financial_approvers(chapter_name)

        # The scheduled run writes "National Board" for the national chapter too.
        departments = [f"Chapter {chapter_doc.name} Board", f"Chapter {chapter_doc.name}"]
        if chapter_name == frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter"):
            departments.append("National Board")

        if approvers:
            for dept_name in departments:
                self._update_department_approvers(dept_name, approvers, system_operation=system_operation)

            frappe.logger().info(
                f"Synced {len(approvers)} approver(s) to departments for chapter {chapter_name}"
            )
        else:
            for dept_name in departments:
                self._remove_department_approvers(
                    dept_name, remove_approvers, system_operation=system_operation
                )
            frappe.logger().debug(f"No financial approvers found for chapter {chapter_name}")

    def _get_financial_approvers(self, chapter_name):
        """Get users who can approve expenses for a chapter"""
        # A financial seat is a Chapter Role with permissions_level Financial (#1650),
        # not a role name; Admin does not imply financial.
        financial_roles = frappe.get_all(
            "Chapter Role", filters={"permissions_level": "Financial", "is_active": 1}, pluck="name"
        )
        if not financial_roles:
            return []

        board_members = frappe.get_all(
            "Chapter Board Member",
            filters={"parent": chapter_name, "chapter_role": ["in", financial_roles], "is_active": 1},
            fields=["volunteer", "chapter_role"],
            order_by="idx asc",
        )

        if not board_members:
            return []

        # Process in priority order and return first valid approver
        for member in board_members:
            # Use db.get_value for efficiency - only need email fields
            volunteer_data = frappe.db.get_value(
                "Volunteer", member.volunteer, ["email", "personal_email"], as_dict=True
            )
            if not volunteer_data:
                continue

            user_email = volunteer_data.email or volunteer_data.personal_email

            if user_email:
                # Check if user exists and is enabled in single query
                is_enabled = frappe.db.get_value("User", user_email, "enabled")
                if is_enabled:
                    # Add expense approver role if not present
                    self._ensure_expense_approver_role(user_email)
                    return [user_email]  # Return first valid approver

        return []

    def _remove_department_approvers(self, dept_name, approver_emails, system_operation=False):
        """Take the given users off a department's expense approvers (others stay)."""
        if not approver_emails:
            return
        resolved = self._resolve_department_name(dept_name)
        if not resolved:
            # A departed approver may be left on a department we cannot find for this
            # company: record it like the update path does (#2663).
            self._record_skipped_department(dept_name)
            return

        dept = frappe.get_doc("Department", resolved)
        stale = [row for row in dept.get("expense_approvers") or [] if row.approver in approver_emails]
        if not stale:
            return

        for row in stale:
            dept.remove(row)

        result = secure_document_operation(
            operation="save",
            doc=dept,
            justification=f"Remove departed expense approvers from department {dept_name} (no financial seat left)",
            required_permissions=["Department:write"],
            system_operation=system_operation,
        )
        if not result.success:
            frappe.log_error(
                title="Department Approver Update Security",
                message=f"Failed to remove approvers from {dept_name}: {'; '.join(result.errors)}",
            )

    def _record_skipped_department(self, dept_name):
        skipped = {"department": dept_name, "company": self.company}
        if skipped not in self.skipped_departments:
            self.skipped_departments.append(skipped)

    def alert_skipped_departments(self, context):
        """Alert staff about departments skipped for this company (#2663).

        For the seat-change paths, where no result dict reaches anyone. A config fault (the
        company changed after setup, or a chapter with no department yet), so it follows the
        config-fault alerts: a Redis SETNX claim per (company, department) for a week, and
        the claim is released when nobody was notified.
        """
        fresh = [(d, key) for d in self.skipped_departments if (key := self._claim_skip_alert(d))]
        if not fresh:
            return
        names = ", ".join(d["department"] for d, _key in fresh)
        try:
            result = notify_administrators(
                subject=f"Department approver sync skipped {len(fresh)} department(s) for {self.company}",
                message=(
                    f"<p>{escape_html(context)}: department(s) <b>{escape_html(names)}</b> not found for "
                    f"company <b>{escape_html(self.company)}</b>. Approvers there were not updated or cleared, "
                    "so a departed approver may remain.</p><p>Action required: re-run department setup "
                    "for this company (Verenigingen Settings.company may have been changed after setup, "
                    "or the chapter has no department yet). This alert repeats at most once a week per "
                    "company and department.</p>"
                ),
                notification_key="department_approver_sync_skipped",  # literal: key discovery greps for it
                event_reference=problem_reference(
                    "department_approver_sync_skipped",
                    self.company,
                    *sorted((d["department"] for d, _key in fresh), key=str),
                ),
                exclude_users=["Administrator"],
                staff_alert=True,
            )
        except NON_RESUMABLE_DB_ERRORS:
            for _d, key in fresh:
                frappe.cache.delete(key)  # the alert was rolled back (1213): do not silence staff for a week
            raise
        except Exception:
            result = None
            frappe.log_error(title="Department approver skip alert failed", message=frappe.get_traceback())
        if not was_delivered(result):
            for _d, key in fresh:
                frappe.cache.delete(key)  # nobody was told: do not hold the alert back for a week

    def _claim_skip_alert(self, skipped):
        """The Redis key if this is the first alert for (company, department) in the window, else None."""
        digest = hashlib.sha256(f"{skipped['company']}:{skipped['department']}".encode()).hexdigest()[:16]
        key = frappe.cache.make_key(f"department_approver_sync_skipped:{digest}")
        try:
            return key if frappe.cache.set(key, "1", ex=SKIP_REALERT_SECONDS, nx=True) else None
        except Exception:
            return key  # cache down: a repeat alert beats a missed one

    def _update_department_approvers(self, dept_name, approver_emails, system_operation=False):
        """Update department's expense approvers"""
        resolved = self._resolve_department_name(dept_name)
        if not resolved:
            # Visible skip (#2551): the caller reports it in the sync result.
            self._record_skipped_department(dept_name)
            return

        dept = frappe.get_doc("Department", resolved)

        # Validate expense_approvers field exists (requires HRMS)
        if not hasattr(dept, "expense_approvers"):
            frappe.logger().warning(
                f"Department {dept_name} does not have expense_approvers field - HRMS may not be installed"
            )
            return

        # Validate approver emails before clearing existing approvers
        valid_approvers = []
        for email in approver_emails:
            if frappe.db.exists("User", email):
                valid_approvers.append(email)
            else:
                frappe.logger().warning(f"User {email} does not exist, skipping as department approver")

        if not valid_approvers:
            frappe.logger().info(f"No valid approvers found for department {dept_name}")
            return

        # Clear existing approvers and add validated ones
        dept.expense_approvers = []
        for email in valid_approvers:
            dept.append("expense_approvers", {"approver": email})

        result = secure_document_operation(
            operation="save",
            doc=dept,
            justification=f"Update department {dept_name} expense approvers for financial workflow",
            required_permissions=["Department:write"],
            system_operation=system_operation,
        )

        if not result.success:
            frappe.log_error(
                f"Failed to update department approvers for {dept_name}: {'; '.join(result.errors)}",
                "Department Approver Update Security",
            )

    def _ensure_expense_approver_role(self, user_email):
        """Ensure user has expense approver role"""
        user = frappe.get_doc("User", user_email)

        if "Expense Approver" not in [r.role for r in user.roles]:
            user.append("roles", {"role": "Expense Approver"})
            result = secure_document_operation(
                operation="save",
                doc=user,
                justification=f"Add Expense Approver role to user {user_email} for department approval workflow",
                required_permissions=["User:write"],
                system_operation=True,  # #2683: derived from the Financial seat, not the saver's User write
            )

            if not result.success:
                frappe.log_error(
                    f"Failed to add Expense Approver role to user {user_email}: {'; '.join(result.errors)}",
                    "User Role Update Security",
                )
                # Continue without failing - role addition is not critical to main workflow
            else:
                # #1195: the append above is silently defeated by User.validate()'s
                # role-profile re-derivation whenever user_email carries a Role
                # Profile that doesn't include "Expense Approver" -- verify and
                # fall back to a direct Has Role insert.
                ensure_role_survives_profile_resync(user_email, "Expense Approver")

    def update_employee_departments(self, volunteer_name=None):
        """Update employee departments for volunteers"""
        filters = {"employee_id": ["!=", ""]}
        if volunteer_name:
            filters["name"] = volunteer_name

        volunteers = frappe.get_all("Volunteer", filters=filters, fields=["name", "employee_id"])

        updated = 0
        for volunteer in volunteers:
            department = self.get_volunteer_department(volunteer.name)
            # Departments are stored under their abbreviated record name; resolve
            # the human-readable name to the actual record before looking it up.
            resolved_department = self._resolve_department_name(department) if department else None

            if frappe.db.exists("Employee", volunteer.employee_id):
                # Only set department if it exists - skip if not created yet
                if resolved_department:
                    frappe.db.set_value("Employee", volunteer.employee_id, "department", resolved_department)
                    updated += 1
                else:
                    frappe.logger().info(
                        f"Skipping employee department update for {volunteer.name}: "
                        f"Department '{department}' does not exist"
                    )

        return updated


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def setup_departments():
    """Whitelist function to set up department hierarchy"""
    manager = DepartmentHierarchyManager()
    manager.setup_association_departments()
    return {"success": True, "message": "Department hierarchy created"}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
@staff_only_global_operation
def sync_approvers():
    """Whitelist function to sync approvers"""
    manager = DepartmentHierarchyManager()
    manager.sync_all_approvers()
    return {"success": True, "message": "Approvers synced successfully"}


@frappe.whitelist()
@standard_api(operation_type=OperationType.MEMBER_DATA)
def get_volunteer_department(volunteer):
    """Get department for a volunteer"""
    manager = DepartmentHierarchyManager()
    return manager.get_volunteer_department(volunteer)


def update_volunteer_employee_department(doc, method):
    """Hook to update employee department when volunteer is saved"""
    if doc.employee_id and frappe.db.exists("Employee", doc.employee_id):
        manager = DepartmentHierarchyManager()
        department = manager.get_volunteer_department(doc.name)
        # Resolve the human-readable name to the stored (abbreviated) record name.
        resolved_department = manager._resolve_department_name(department) if department else None

        # Only set department if it exists - don't fail if department hasn't been created yet
        # Departments are created when chapters are saved, but volunteers might be created first
        if resolved_department:
            frappe.db.set_value("Employee", doc.employee_id, "department", resolved_department)
        else:
            frappe.logger().info(
                f"Skipping employee department assignment for {doc.name}: "
                f"Department '{department}' does not exist yet"
            )
