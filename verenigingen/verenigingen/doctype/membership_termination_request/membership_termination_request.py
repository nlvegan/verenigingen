# File: verenigingen/verenigingen/doctype/membership_termination_request/membership_termination_request.py

from typing import Dict, Optional

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, getdate, now, today

from verenigingen.utils.security.api_security_framework import (
    OperationType,
    critical_api,
    high_security_api,
    standard_api,
    utility_api,
)
from verenigingen.utils.security.permission_existence_guard import require_record_permission
from verenigingen.utils.status_transition_guard import (
    TERMINATION_REQUEST_PROTECTED,
    refuse_unowned_status_change,
)
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

DISCIPLINARY_TYPES = ("Policy Violation", "Disciplinary Action", "Expulsion")
OPEN_STATUSES = ("Draft", "Pending", "Approved")


class MembershipTerminationRequest(Document):
    def validate(self):
        self.validate_status_flow()
        self.set_defaults()
        self.calculate_termination_date()  # Calculate date so it's visible in all statuses
        self.set_approval_requirements()
        self.validate_permissions()
        self.validate_dates()
        self.validate_one_open_disciplinary_request()
        self.validate_termination_request()  # Moved from hooks.py

    def validate_status_flow(self):
        """Executed/Approved are proof states (they drive Member status, the reapplication gate and
        analytics): only the termination execution/approval services and the importers may set them."""
        refuse_unowned_status_change(self, "status", TERMINATION_REQUEST_PROTECTED, None)

    def get_grace_period_days(self) -> int:
        """Get grace period days from Verenigingen Settings"""
        settings = frappe.get_cached_doc("Verenigingen Settings")
        return settings.default_grace_period_days or 30  # Fallback to 30 if not set

    def calculate_termination_date(self) -> None:
        """Calculate termination date from member request date or today"""
        if not self.termination_date:
            if self.member_request_date:
                if self.apply_grace_period:
                    grace_days = self.get_grace_period_days()
                    self.termination_date = add_days(self.member_request_date, grace_days)
                else:
                    self.termination_date = self.member_request_date
            else:
                # Disciplinary/Administrative terminations without member request date use today
                self.termination_date = today()

    def set_defaults(self):
        """Set default values"""
        # Auto-default status. status is reqd=1 with JSON default "Draft", but
        # Frappe v16 only applies field defaults at the form layer, not for
        # frappe.get_doc({...}).insert(). validate() runs before the mandatory
        # check at insert, so set it here to avoid MandatoryError on raw-dict
        # inserts. "Draft" is the correct initial state: a newly-created request
        # has not yet been submitted for approval.
        if not self.status:
            self.status = "Draft"
        if not self.requested_by:
            self.requested_by = frappe.session.user
        if not self.request_date:
            self.request_date = today()

    def before_save(self):
        """UPDATED: Now uses TerminationAuditService.log_document_update()"""
        from verenigingen.services.termination import TerminationAuditService

        TerminationAuditService().log_document_update(self)

    def before_insert(self):
        """UPDATED: Now uses TerminationAuditService.log_request_created()

        Not after_insert: the child rows are already written then, so the entry was never stored (#4781)."""
        from verenigingen.services.termination import TerminationAuditService

        # Serialises validate_one_open_disciplinary_request per member (#4630). Here and not next to the
        # check, because naming runs in between and locks the `tabSeries` counter until commit: the lock
        # order is Member, naming counter, request rows.
        if self._is_open_disciplinary():
            frappe.db.get_value("Member", self.member, "name", for_update=True)

        TerminationAuditService().log_request_created(self)

    def on_update_after_submit(self):
        """Handle status changes after document is submitted (workflow changes)"""
        if self.has_value_changed("status"):
            self.handle_status_change()

    def on_submit(self):
        """Called when document is submitted via workflow"""
        if self.status == "Executed":
            self.execute_termination_internal()

    def handle_status_change(self):
        """EXTRACTED: Moved to TerminationAuditService.log_status_change()

        Handle workflow status changes.
        Now delegates to TerminationAuditService for audit trail, then handles transitions.
        """
        from verenigingen.services.termination import TerminationAuditService

        # Log status change to audit trail
        TerminationAuditService().log_status_change(self)

        # Skip if already being executed by the service (prevents recursive execution)
        if getattr(self.flags, "skip_status_change_hook", False):
            return

        # Handle specific status transitions
        old_status = self.get_doc_before_save().status if self.get_doc_before_save() else None
        new_status = self.status

        if new_status == "Executed" and old_status != "Executed":
            frappe.logger().info(f"Executing termination for request {self.name}")
            self.execute_termination_internal()
        elif new_status == "Approved":
            self.handle_approved_status()
        elif new_status == "Rejected":
            self.handle_rejected_status()

    def execute_termination_internal(self) -> bool:
        """EXTRACTED: Moved to TerminationExecutionService.execute()

        Internal method for executing termination using safe integration methods.
        Now delegates to TerminationExecutionService for better testability and reusability.
        """
        from verenigingen.services.termination import TerminationExecutionService

        return TerminationExecutionService().execute(self)

    def execute_system_updates_safely(self) -> Dict:
        """EXTRACTED: Moved to TerminationExecutionService.execute_system_updates()

        Execute system updates using declarative operation pattern.
        Now delegates to TerminationExecutionService for better testability.
        """
        from verenigingen.services.termination import TerminationExecutionService

        return TerminationExecutionService().execute_system_updates(self)

    def add_audit_entry(self, action: str, details: str, is_system: bool = False) -> None:
        """EXTRACTED: Moved to TerminationAuditService.add_entry()

        Add an entry to the audit trail with proper user handling.
        Now delegates to TerminationAuditService for centralized audit management.
        """
        from verenigingen.services.termination import TerminationAuditService

        return TerminationAuditService().add_entry(self, action, details, is_system)

    def set_approval_requirements(self):
        """Set whether secondary approval is required based on termination type"""
        from verenigingen.services.approval import TerminationApprovalService

        approval_service = TerminationApprovalService(self)
        approval_service.set_approval_requirements()

    def handle_approved_status(self):
        """Handle when termination request is approved"""
        from verenigingen.services.approval import TerminationApprovalService

        approval_service = TerminationApprovalService(self)
        approval_service.handle_approved_status()

    def handle_rejected_status(self):
        """Handle when termination request is rejected"""
        from verenigingen.services.approval import TerminationApprovalService

        approval_service = TerminationApprovalService(self)
        approval_service.handle_rejected_status()

    @frappe.whitelist()
    @critical_api(operation_type=OperationType.ADMIN)
    def submit_for_approval(self):
        """Submit the termination request for approval"""
        from verenigingen.services.approval import TerminationApprovalService

        approval_service = TerminationApprovalService(self)
        return approval_service.submit_for_approval()

    # POST only: HIGH tier allows GET, and Frappe checks CSRF only on unsafe methods, so a GET
    # run_doc_method would approve without a CSRF token. critical_api was POST-only; keep that.
    @frappe.whitelist(methods=["POST"])
    # HIGH tier, not CRITICAL (#3286): the approvers are chapter board members, national board
    # members and staff, and the HIGH profiles are exactly those. Who may approve THIS request is
    # decided in TerminationApprovalService.validate_approver_permissions (role + chapter scope).
    # MEMBER_DATA, not ADMIN (maintainer ruling 2026-12-17): high_security_api always gates at HIGH, so
    # an ADMIN label claimed a CRITICAL gate it does not apply (#2774 Admin-label Tier Guard). The label
    # is not inert: it picks InputValidator.MAX_LENGTHS, so text arguments (notes) are capped at 5000
    # characters here (ADMIN allowed 50000).
    @high_security_api(operation_type=OperationType.MEMBER_DATA)
    def approve_request(self, decision, notes=""):
        """Approve or reject the termination request"""
        from verenigingen.services.approval import TerminationApprovalService

        approval_service = TerminationApprovalService(self)
        return approval_service.approve_request(decision, notes)

    @frappe.whitelist()
    @critical_api(operation_type=OperationType.ADMIN)
    def execute_termination(self):
        """EXTRACTED: Moved to TerminationExecutionService.execute_from_api()

        Execute the termination request via API.
        Now delegates to TerminationExecutionService for better testability.
        """
        from verenigingen.services.termination import TerminationExecutionService

        return TerminationExecutionService().execute_from_api(self)

    def validate_permissions(self):
        """Validate user permissions for different termination types"""
        # Skip for system-initiated operations (e.g. MijnRood sync)
        if getattr(self.flags, "skip_termination_validation", False):
            return

        # The approval service sets this flag for its own status-changing save, after it has checked
        # the caller's role and chapter scope (#3286). Staff and national board are approve-only: they
        # hold DocPerms here but not the create/edit rights this check withholds, so the flag is the
        # ONLY way past it for them.
        if getattr(self.flags, "approval_service_transition", False):
            return

        from verenigingen.permissions import can_access_termination_functions, can_terminate_member

        self.validate_status_changes_only_through_the_service()

        # Check if user can access termination functions in general
        if not can_access_termination_functions():
            frappe.throw(_("You don't have permission to access termination functions"))

        # Check if user can terminate this specific member
        if self.member and not can_terminate_member(self.member):
            frappe.throw(_("You don't have permission to terminate this member"))

    def validate_status_changes_only_through_the_service(self):
        """A plain save may not change `status`: that is the approval service's job (#3286).

        The admin pair keeps its existing latitude (execution and the scheduler run as them)."""
        from verenigingen.utils.constants import Roles

        if self.is_new() or Roles.ADMIN_PAIR & set(frappe.get_roles()):
            return
        before = self.get_doc_before_save()
        if before and before.status != self.status:
            frappe.throw(
                _("The status of a termination request changes only by approving or rejecting it"),
                frappe.PermissionError,
            )

    def validate_dates(self):
        """Validate termination and grace period dates"""
        # For voluntary exits, termination date shouldn't be before member request date
        if self.member_request_date and self.termination_date:
            if getdate(self.termination_date) < getdate(self.member_request_date):
                frappe.throw(_("Termination date cannot be before member request date"))

    def _is_open_disciplinary(self) -> bool:
        # before_insert() can see no status: Frappe fills in the default "Draft" before it, but not during a
        # data import, where only our own set_defaults() in validate() does.
        return self.termination_type in DISCIPLINARY_TYPES and (self.status or "Draft") in OPEN_STATUSES

    def _becomes_open_disciplinary(self) -> bool:
        """Whether this save makes it an open disciplinary request of this member.

        Not on every save: a member can have two from before this check existed, and staff must be able to
        edit, reject or cancel either of them."""
        if not self._is_open_disciplinary():
            return False
        before = self.get_doc_before_save()
        if not before or before.member != self.member:
            return True
        return not before._is_open_disciplinary()

    def validate_one_open_disciplinary_request(self):
        """A member has at most one open disciplinary request, whatever route creates it (#4775).

        Two writers skip it, with `skip_termination_validation`, which a client cannot send: the MijnRood
        sync, because a member who was expelled there has left whatever is open here, and the MijnRood CSV
        import, which looks for an open request itself (_plan_leaving).
        Every lock here is taken without waiting, or is already held:
        - Member: before_insert() has it. A save of an existing request holds its own row (Frappe locks it
          first), while an execution of that request has the Member and waits for the row.
        - The other request rows: a form button (Approve, Execute) holds its row while it waits for the
          Member or the naming counter, which this transaction can hold (#4630).
        Waiting would deadlock. Instead this raises QueryTimeoutError at once: the user is asked to try
        again. Not `skip_locked`: that would miss the very request that is being approved.
        """
        if self.flags.skip_termination_validation or not self._becomes_open_disciplinary():
            return

        frappe.db.get_value("Member", self.member, "name", for_update=True, wait=False)
        # A locking read: under REPEATABLE READ a plain one misses what another session committed while
        # this one waited for the Member lock. `member` is indexed; without that index this would lock the
        # whole table. Runs after naming: it locks an index gap that other members' requests are inserted
        # into, and holding that while waiting for the naming counter deadlocks with such an insert.
        existing_request = frappe.db.get_value(
            "Membership Termination Request",
            {
                "member": self.member,
                "termination_type": ["in", DISCIPLINARY_TYPES],
                "status": ["in", OPEN_STATUSES],
                "name": ["!=", self.name],
            },
            "name",
            order_by=None,
            for_update=True,
            wait=False,
        )
        if existing_request:
            frappe.throw(
                _("There is already a pending disciplinary termination request for this member: {0}").format(
                    existing_request
                )
            )

    def validate_termination_request(self):
        """Additional validation logic for termination requests (moved from hooks.py)"""
        # Skip validation if we're executing - member status was just changed by this process
        if self.status == "Executed":
            return

        # Closing a request terminates nobody: it must stay possible after the member has left (#4775).
        # Not for a new request, nor for a save that also moves it to another member.
        before = self.get_doc_before_save()
        if self.status in ("Rejected", "Cancelled") and before and before.member == self.member:
            return

        # Skip validation during error recovery
        if getattr(self.flags, "skip_termination_validation", False):
            return

        # Validate that member exists and is active
        if not frappe.db.exists("Member", self.member):
            frappe.throw(_("Member {0} does not exist").format(self.member))

        member_status = frappe.db.get_value("Member", self.member, "status")
        # Allow termination of Expired members (formal closure), but not already Terminated/Banned/Deceased
        if member_status in ["Quit", "Banned", "Deceased"]:
            frappe.throw(_("Cannot terminate member with status: {0}").format(member_status))

        # Validate commitment period for voluntary terminations
        # Disciplinary terminations bypass this check
        if self.termination_type == "Voluntary":
            self.validate_commitment_period()

        # Validate disciplinary terminations
        if self.termination_type in DISCIPLINARY_TYPES:
            # Require documentation
            if not self.disciplinary_documentation:
                frappe.throw(_("Documentation is required for disciplinary terminations"))

            # Require secondary approver for pending approval status.
            # The approval service moves disciplinary requests to "Pending" (the
            # actual Select value) when they await secondary approval — there is
            # no "Pending Approval" status, so the old comparison never fired.
            if not self.secondary_approver and self.status == "Pending":
                frappe.throw(_("Secondary approver is required for disciplinary terminations"))

            # Validate approver permissions
            if self.secondary_approver:
                from verenigingen.services.approval import TerminationApprovalService

                TerminationApprovalService().validate_approver_permissions(
                    self.secondary_approver, self.member
                )

    def validate_commitment_period(self):
        """
        Validate that member has completed their commitment period.
        Members who receive welcome gifts must remain for minimum 1 year.
        """
        # Get the member's current active membership
        current_membership = frappe.db.get_value("Member", self.member, "current_membership_plan")

        if not current_membership:
            # No active membership, no commitment to check
            return

        # Get the commitment end date from the membership
        commitment_end_date = frappe.db.get_value("Membership", current_membership, "commitment_end_date")

        if not commitment_end_date:
            # No commitment period set, allow termination
            return

        # Check if termination date is before commitment end date
        if getdate(self.termination_date) < getdate(commitment_end_date):
            frappe.throw(
                _(
                    "Member cannot quit before {0} due to welcome gift commitment period. "
                    "They must remain a member for at least one year from their membership start date."
                ).format(frappe.format(commitment_end_date, {"fieldtype": "Date"})),
                title=_("Commitment Period Not Met"),
            )

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.MEMBER_DATA)
    def get_termination_preview(self):
        """Get preview of what will be affected by this termination"""
        from verenigingen.utils.termination_utils import validate_termination_readiness

        return validate_termination_readiness(self.member)

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.MEMBER_DATA)
    def simulate_execution(self):
        """Simulate what would happen if this termination were executed"""
        from verenigingen.utils.termination_utils import get_termination_impact_summary

        return get_termination_impact_summary(self.member)


# Module-level function for workflow integration
def on_workflow_action(doc, action):
    """Called by workflow when action is taken"""
    frappe.logger().info(f"Workflow action '{action}' taken on {doc.name}")

    if action == "Execute" and doc.status == "Executed":
        frappe.logger().info(f"Executing termination via workflow for {doc.name}")
        doc.execute_termination_internal()


# Public API methods that can be called from outside
@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def execute_termination_request(request_name: str):
    """Execute a termination request by name.

    The single-record form calls the `execute_termination` doc method via
    `frm.call()` (run_doc_method). List-view bulk actions have no form context,
    so they call this module-level wrapper. It delegates to the same
    TerminationExecutionService the doc method uses — calling the service
    directly (rather than the decorated doc method) avoids nesting
    @critical_api inside this already-ADMIN-gated endpoint.
    """
    from verenigingen.services.termination import TerminationExecutionService

    doc = frappe.get_doc("Membership Termination Request", request_name)
    return TerminationExecutionService().execute_from_api(doc)


@frappe.whitelist()
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def get_termination_impact_preview(member: str):
    """Public API to get termination impact preview"""
    from verenigingen.utils.termination_utils import validate_termination_readiness

    readiness_data = validate_termination_readiness(member)

    # Return the impact data in the format expected by the frontend
    if readiness_data and "impact" in readiness_data:
        impact = readiness_data["impact"]

        # Add customer linkage info
        member_doc = frappe.get_doc("Member", member)
        impact["customer_linked"] = bool(member_doc.customer)

        return impact
    else:
        # Fallback - return empty impact data
        return {
            "active_memberships": 0,
            "sepa_mandates": 0,
            "mollie_mandates": 0,
            "board_positions": 0,
            "outstanding_invoices": 0,
            "active_dues_schedules": 0,
            "volunteer_records": 0,
            "pending_volunteer_expenses": 0,
            "employee_records": 0,
            "user_account": False,
            "customer_linked": False,
        }


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def execute_safe_member_termination(member: str, termination_type, termination_date=None):
    """Public API to execute termination using safe methods"""
    from verenigingen.api.termination_api import execute_safe_termination

    return execute_safe_termination(member, termination_type, termination_date)


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_member_termination_status(member: str):
    """Get termination status for a member - redirect to member_utils"""
    from verenigingen.verenigingen.doctype.member.member_utils import get_member_termination_status

    return get_member_termination_status(member)


@frappe.whitelist()
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def get_member_termination_history(member: str):
    """Get termination history for a member"""
    require_record_permission("Member", member)  # #965: tier is not ownership
    try:
        # Get all termination requests for this member
        termination_requests = frappe.get_all(
            "Membership Termination Request",
            filters={"member": member},
            fields=[
                "name",
                "termination_type",
                "termination_reason",
                "status",
                "request_date",
                "termination_date",
                "execution_date",
                "requested_by",
                "approved_by",
                "executed_by",
            ],
            order_by="request_date desc",
        )

        # Get audit trail for each request
        for request in termination_requests:
            audit_trail = frappe.get_all(
                "Termination Audit Entry",
                filters={"parent": request.name},
                fields=["timestamp", "action", "user", "details", "system_action"],
                order_by="timestamp desc",
            )
            request["audit_trail"] = audit_trail

        return {
            "success": True,
            "termination_requests": termination_requests,
            "total_requests": len(termination_requests),
        }

    except Exception as e:
        frappe.log_error(f"Error getting termination history for {member}: {str(e)}")
        return {"success": False, "error": str(e), "termination_requests": []}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.REPORTING)
def get_termination_statistics():
    """Get termination statistics for dashboard display"""
    try:
        # Get statistics for different termination types and statuses
        stats = {}

        # Total termination requests
        stats["total_requests"] = frappe.db.count("Membership Termination Request")

        # By status
        status_counts = frappe.db.sql(
            """
            SELECT status, COUNT(*) as count
            FROM `tabMembership Termination Request`
            GROUP BY status
        """,
            as_dict=True,
        )

        stats["by_status"] = {item.status: item.count for item in status_counts}

        # By termination type
        type_counts = frappe.db.sql(
            """
            SELECT termination_type, COUNT(*) as count
            FROM `tabMembership Termination Request`
            GROUP BY termination_type
        """,
            as_dict=True,
        )

        stats["by_type"] = {item.termination_type: item.count for item in type_counts}

        # Recent requests (last 30 days)
        recent_count = frappe.db.sql(
            """
            SELECT COUNT(*) as count
            FROM `tabMembership Termination Request`
            WHERE request_date >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)
        """,
            as_dict=True,
        )

        stats["recent_requests"] = recent_count[0].count if recent_count else 0

        # Pending approvals. "Pending" is the only Select value for requests
        # awaiting secondary approval; the old ["Pending Approval", "Under Review"]
        # filter matched nothing, so this count was always 0.
        pending_count = frappe.db.count(
            "Membership Termination Request", filters={"status": ["in", ["Pending"]]}
        )

        stats["pending_approvals"] = pending_count

        return {"success": True, "statistics": stats}

    except Exception as e:
        frappe.log_error(f"Error getting termination statistics: {str(e)}")
        return {"success": False, "error": str(e), "statistics": {}}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def get_eligible_approvers(
    doctype: str | None = None, txt=None, searchfield=None, start=0, page_len=20, filters: dict | None = None
):
    """Get list of users eligible to approve termination requests

    Used as query function for Link field - returns list of tuples
    """
    from verenigingen.services.approval import TerminationApprovalService

    return TerminationApprovalService().get_eligible_approvers(
        doctype=doctype, txt=txt, searchfield=searchfield, start=start, page_len=page_len, filters=filters
    )


@frappe.whitelist(methods=["POST"])
# LOW tier (any signed-in user), not the approval's HIGH: this only answers a yes/no and the read check is
# inside, so a caller who cannot read the request gets False and not a refusal by the gate of the question.
@utility_api(operation_type=OperationType.UTILITY)
def can_current_user_approve(name: str) -> bool:
    """Whether the caller may approve or reject this request, by the approval rule itself.

    The form shows Approve/Reject from this answer, so there is no second copy of the rule. It is
    judged on the stored request, and leaves no message, log row or write behind. A request the
    caller may not read, or that does not exist, answers False (the same for both)."""
    from verenigingen.services.approval import TerminationApprovalService
    from verenigingen.utils.security.authorization_engine import get_authorization_engine
    from verenigingen.utils.security.types import SecurityLevel

    if not isinstance(name, str) or not frappe.db.exists("Membership Termination Request", name):
        return False
    if not frappe.has_permission("Membership Termination Request", "read", name):
        return False
    # approve_request is HIGH tier: a caller the tier gate would refuse is not offered the buttons.
    if not get_authorization_engine().authorize(frappe.session.user, SecurityLevel.HIGH).granted:
        return False
    member = frappe.db.get_value("Membership Termination Request", name, "member")
    # frappe.throw() appends to the message log before raising: take that back, nothing is shown.
    logged = len(frappe.local.message_log)
    try:
        TerminationApprovalService().validate_approver_permissions(frappe.session.user, member)
    except frappe.ValidationError:
        return False
    finally:
        del frappe.local.message_log[logged:]
    return True


@frappe.whitelist()
@critical_api(operation_type=OperationType.REPORTING)
def generate_expulsion_report(filters: dict | None = None):
    """Generate expulsion report based on filters"""
    try:
        if not filters:
            filters = {}

        # Build query conditions
        conditions = ["1=1"]
        values = []

        if filters.get("from_date"):
            conditions.append("ter.termination_date >= %s")
            values.append(filters["from_date"])

        if filters.get("to_date"):
            conditions.append("ter.termination_date <= %s")
            values.append(filters["to_date"])

        if filters.get("termination_type"):
            conditions.append("ter.termination_type = %s")
            values.append(filters["termination_type"])

        if filters.get("chapter"):
            # WHY: filter on mem.current_chapter (a Link field = real DB column),
            # not mem.current_chapter_display, which is an HTML fieldtype with no
            # backing column — selecting/filtering it raised "Unknown column" and
            # made the whole report fail whenever a disciplinary row was in range.
            conditions.append("mem.current_chapter = %s")
            values.append(filters["chapter"])

        # Add disciplinary/expulsion filter using parameterized query
        disciplinary_types = ["Policy Violation", "Disciplinary Action", "Expulsion"]
        # Build IN clause with proper number of placeholders
        in_placeholders = ", ".join(["%s"] * len(disciplinary_types))
        conditions.append(f"ter.termination_type IN ({in_placeholders})")
        values.extend(disciplinary_types)  # Add each type individually to values list

        # Get expulsion data - safe from SQL injection via parameterized WHERE clause
        where_clause = " AND ".join(conditions)
        query = f"""
            SELECT
                ter.name as termination_request,
                ter.member,
                mem.full_name as member_name,
                mem.email as member_email,
                mem.current_chapter as current_chapter_display,
                ter.termination_type,
                ter.termination_reason,
                ter.termination_date,
                ter.execution_date,
                ter.executed_by,
                ter.status
            FROM `tabMembership Termination Request` ter
            LEFT JOIN `tabMember` mem ON ter.member = mem.name
            WHERE {where_clause}
            ORDER BY ter.termination_date DESC
        """

        expulsions = frappe.db.sql(query, tuple(values), as_dict=True)

        # Get summary statistics
        summary = {
            "total_expulsions": len(expulsions),
            "by_type": {},
            "by_chapter": {},
            "date_range": {"from": filters.get("from_date"), "to": filters.get("to_date")},
        }

        for exp in expulsions:
            # Count by type
            exp_type = exp.termination_type
            summary["by_type"][exp_type] = summary["by_type"].get(exp_type, 0) + 1

            # Count by chapter
            chapter = exp.current_chapter_display or "Unknown"
            summary["by_chapter"][chapter] = summary["by_chapter"].get(chapter, 0) + 1

        return {"success": True, "expulsions": expulsions, "summary": summary}

    except Exception as e:
        frappe.log_error(f"Error generating expulsion report: {str(e)}")
        return {"success": False, "error": str(e), "expulsions": [], "summary": {}}


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def initiate_disciplinary_termination(
    member: str,
    reason,
    evidence=None,
    reporter=None,
    termination_type=None,
    secondary_approver=None,
):
    """Initiate disciplinary termination procedure for a member.

    Creates the disciplinary Membership Termination Request in Draft. The caller (the
    request form's disciplinary dialog) chooses the disciplinary subtype
    (Policy Violation / Disciplinary Action / Expulsion; defaults to Disciplinary
    Action) and may pre-assign a secondary approver. Submitting for approval is a
    separate governance step driven from the request form.
    """
    try:
        # Validate input
        if not member:
            frappe.throw(_("Member is required"))

        if not reason:
            frappe.throw(_("Reason is required for disciplinary termination"))

        termination_type = termination_type or "Disciplinary Action"
        if termination_type not in DISCIPLINARY_TYPES:
            frappe.throw(_("Termination type {0} is not a disciplinary type").format(termination_type))

        # Check if member exists and is active. FOR UPDATE: this answer has to hold until the insert, and the
        # Member is the first lock of the insert anyway (see before_insert, #4630).
        member_doc = frappe.get_doc("Member", member, for_update=True)
        if member_doc.membership_status in ["Quit", "Suspended"]:
            frappe.throw(_("Member is already terminated or suspended"))

        # Create disciplinary termination request
        termination_request = frappe.new_doc("Membership Termination Request")
        termination_request.member = member
        # Use the chosen disciplinary subtype (validated above). The old code forced an
        # invalid "Disciplinary" Select value, so every call failed on insert.
        termination_request.termination_type = termination_type
        termination_request.termination_reason = reason
        termination_request.requested_by = reporter or frappe.session.user
        termination_request.request_date = today()
        termination_request.status = "Draft"
        if secondary_approver:
            termination_request.secondary_approver = secondary_approver

        # Add evidence if provided. Disciplinary terminations require
        # `disciplinary_documentation` (see validate_termination_request); the old
        # code wrote to a non-existent `supporting_documentation` field, so validation
        # always failed with "Documentation is required for disciplinary terminations".
        if evidence:
            termination_request.disciplinary_documentation = evidence

        # Save the request as Draft. Submission for approval is a separate step on the
        # request form: it requires a secondary approver (governance rule) and runs the
        # approval-notification workflow, which is out of scope for "initiate".
        # The audit entry comes before the insert: one added after it is never stored (#4781).
        termination_request.add_audit_entry(
            "Disciplinary Procedure Initiated",
            f"Disciplinary termination initiated by {frappe.session.user}. Reason: {reason}",
        )
        termination_request.insert()

        # Notify the member if required by policy
        # TODO: Add notify_member_of_disciplinary_action field to Verenigingen Settings doctype
        # Future enhancement: mail the member (needs shipped template wording; #2019)

        return {
            "success": True,
            "termination_request": termination_request.name,
            # `request_id` is the key the request-form JS reads from the response.
            "request_id": termination_request.name,
            "message": _("Disciplinary termination procedure has been initiated for {0}").format(
                member_doc.full_name
            ),
        }

    except NON_RESUMABLE_DB_ERRORS:
        # Returning a dict would commit on a rolled-back or half-applied transaction.
        raise
    except Exception as e:
        # Pass the detail as `message` with a short, fixed `title`. The first
        # positional arg of frappe.log_error is the title (capped at 140 chars);
        # the dynamic member name + error text easily overflows that, which would
        # make the audit log_error itself raise CharacterLengthExceededError and
        # mask the original error.
        frappe.log_error(
            message=f"Error initiating disciplinary termination for {member}: {str(e)}",
            title="Disciplinary Termination Error",
        )
        return {"success": False, "error": str(e)}
