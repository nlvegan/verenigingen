# File: verenigingen/services/approval/termination_approval_service.py
"""
Approval workflow service for membership termination requests.

Handles the multi-stage approval workflow with different rules based on
termination type (voluntary, disciplinary, non-payment, etc.).
"""

from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

import frappe
from frappe import _
from frappe.utils import now

from verenigingen.services.infrastructure.base_service import StatefulService
from verenigingen.utils.constants import Roles
from verenigingen.utils.status_transition_guard import mark_doc_in_status_flow
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

if TYPE_CHECKING:
    from verenigingen.verenigingen.doctype.membership_termination_request.membership_termination_request import (
        MembershipTerminationRequest,
    )


class TerminationApprovalService(StatefulService):
    """
    Service for managing termination request approval workflows.

    Approval Rules:
    - Voluntary/Non-payment: Direct to approved (no secondary approval)
    - Disciplinary (Policy Violation, Disciplinary Action, Expulsion):
      Requires secondary approval from authorized users
    """

    # Termination types requiring secondary approval
    DISCIPLINARY_TERMINATION_TYPES = ["Policy Violation", "Disciplinary Action", "Expulsion"]

    # Roles that may approve any member's termination request (maintainer ruling on #3286):
    # staff and up, and national board members.
    UNSCOPED_APPROVAL_ROLES = frozenset(
        {
            Roles.SYSTEM_MANAGER,
            Roles.VERENIGINGEN_ADMIN,
            Roles.VERENIGINGEN_STAFF,
            Roles.NATIONAL_BOARD_MEMBER,
        }
    )

    # Roles authorized to approve termination requests. A chapter board member is scoped to the
    # members of their own chapter (validate_approver_permissions); the roles above are not.
    APPROVAL_ROLES = [*sorted(UNSCOPED_APPROVAL_ROLES), Roles.CHAPTER_BOARD_MEMBER]

    def __init__(self, termination_request: "MembershipTerminationRequest" = None):
        """
        Initialize approval service for a termination request.

        Args:
            termination_request: The MembershipTerminationRequest document
        """
        super().__init__(service_name="TerminationApprovalService")
        self.request = termination_request

    # ====== Approval Requirements ======

    def requires_secondary_approval(self) -> bool:
        """Check if termination type requires secondary approval"""
        return self.request.termination_type in self.DISCIPLINARY_TERMINATION_TYPES

    def set_approval_requirements(self) -> None:
        """Set approval requirements based on termination type"""
        # Only set defaults for new documents
        if not self.request.is_new():
            return

        if self.requires_secondary_approval():
            # Default to requiring secondary approval for disciplinary
            # But Verenigingen Administrators can uncheck this if needed
            self.request.requires_secondary_approval = 1
        else:
            self.request.requires_secondary_approval = 0

    def validate_submission_requirements(self) -> None:
        """Validate that all requirements are met before submission"""
        # Validate required fields
        if not self.request.termination_reason:
            frappe.throw(_("Termination reason is required"))

        # Check disciplinary documentation requirement
        if self.requires_secondary_approval() and not self.request.disciplinary_documentation:
            frappe.throw(_("Documentation is required for disciplinary actions"))

    # ====== Submission and Approval ======

    def submit_for_approval(self) -> Dict[str, str]:
        """
        Submit the termination request for approval.

        Returns:
            Dict with status and message

        Raises:
            frappe.ValidationError: If validation fails
        """
        if self.request.status != "Draft":
            frappe.throw(_("Only draft requests can be submitted for approval"))

        # Validate requirements
        self.validate_submission_requirements()

        # Set approval requirements
        self.set_approval_requirements()

        # Determine next status based on approval requirements
        if self.request.requires_secondary_approval:
            self.request.status = "Pending"
            if not self.request.secondary_approver:
                frappe.throw(_("Secondary approver is required for this termination type"))
        else:
            # For simple terminations, go directly to approved
            mark_doc_in_status_flow(self.request, "termination_approval")
            self.request.status = "Approved"
            self.request.approved_by = frappe.session.user
            self.request.approval_date = now()

        # Calculate termination date
        self.request.calculate_termination_date()

        # Before the save: an entry added after it is never stored (#4781)
        self.request.add_audit_entry("Submitted for Approval", f"Status changed to {self.request.status}")

        # Save the document. The caller's role and chapter scope were checked above, so tell
        # validate_permissions this is the approval transition and not a plain edit.
        self.request.flags.approval_service_transition = True
        try:
            self.request.save()
        finally:
            self.request.flags.approval_service_transition = False

        # Send notifications if needed
        if self.request.status == "Pending" and self.request.secondary_approver:
            self.send_approval_notification()

        frappe.msgprint(_("Termination request submitted for approval"))

        return {"status": self.request.status, "message": "Request submitted successfully"}

    def approve_request(self, decision: str, notes: str = "") -> Dict[str, str]:
        """
        Approve or reject the termination request.

        Args:
            decision: "approved" or "rejected"
            notes: Optional approver notes

        Returns:
            Dict with status and message

        Raises:
            frappe.ValidationError: If validation fails
        """
        # Before the status check: a refused caller must learn nothing about the request's state.
        self.validate_approver_permissions(frappe.session.user)

        if self.request.status not in ["Pending", "Draft"]:
            frappe.throw(_("Only pending or draft requests can be approved/rejected"))

        if decision == "approved":
            self._handle_approval(notes)
            frappe.msgprint(_("Termination request approved"))
            message = "Request approved successfully"

        elif decision == "rejected":
            self._handle_rejection(notes)
            frappe.msgprint(_("Termination request rejected"))
            message = "Request rejected successfully"

        else:
            frappe.throw(_("Invalid decision. Must be 'approved' or 'rejected'"))

        # Save the document. The caller's role and chapter scope were checked above, so tell
        # validate_permissions this is the approval transition and not a plain edit.
        self.request.flags.approval_service_transition = True
        try:
            self.request.save()
        finally:
            self.request.flags.approval_service_transition = False

        return {"status": self.request.status, "message": message}

    def _handle_approval(self, notes: str) -> None:
        """Handle approval of the request"""
        if self.request.requires_secondary_approval:
            # The approval role check must pass BEFORE anything below runs with elevated
            # rights (the expulsion report entry is a system operation, #3281).
            self.validate_approver_permissions(frappe.session.user)

        mark_doc_in_status_flow(self.request, "termination_approval")
        self.request.status = "Approved"
        self.request.approved_by = frappe.session.user
        self.request.approval_date = now()
        self.request.approver_notes = notes

        # Calculate termination date
        self.request.calculate_termination_date()

        self.request.add_audit_entry("Request Approved", f"Approved by {frappe.session.user}")

        # Disciplinary approvals are recorded in the expulsion report (#3281). The approval
        # itself has passed its role check by now; only the report entry is created as a
        # system operation, so approver roles need no create permission on that doctype.
        if self.request.requires_secondary_approval:
            self._add_to_expulsion_report()

        # Send notification to requester
        self.send_approved_notification()

    def _handle_rejection(self, notes: str) -> None:
        """Handle rejection of the request"""
        self.request.status = "Rejected"
        self.request.approved_by = frappe.session.user
        self.request.approval_date = now()
        self.request.approver_notes = notes

        self.request.add_audit_entry("Request Rejected", f"Rejected by {frappe.session.user}: {notes}")

        # Send notification to requester
        self.send_rejection_notification()

    # ====== Status Handlers ======

    def handle_approved_status(self) -> None:
        """Handle when termination request transitions to approved status"""
        if not self.request.approved_by:
            self.request.approved_by = frappe.session.user
        if not self.request.approval_date:
            self.request.approval_date = now()

        # Calculate termination date using centralized logic
        self.request.calculate_termination_date()

        # Add to expulsion report if disciplinary
        if self.request.requires_secondary_approval:
            self._add_to_expulsion_report()

    def handle_rejected_status(self) -> None:
        """Handle when termination request is rejected"""
        if not self.request.approved_by:
            self.request.approved_by = frappe.session.user
        if not self.request.approval_date:
            self.request.approval_date = now()

    # ====== Notifications ======

    def _pending_approval_context(self, member) -> dict:
        """Context for the 'Termination Approval Required' template. The template uses
        member_name, approver_name, base_url and doc — provide all of them (the doc is
        the request itself) so the render never hits an undefined variable."""
        return {
            "doc": self.request,
            "member": member,
            "member_name": member.full_name,
            "member_id": self.request.member,
            "approver_name": frappe.db.get_value("User", self.request.secondary_approver, "full_name")
            or self.request.secondary_approver,
            "base_url": frappe.utils.get_url(),
            "request_id": self.request.name,
            "termination_type": self.request.termination_type,
            "termination_reason": self.request.termination_reason,
            "requested_by": self.request.requested_by,
            "requires_documentation": self.requires_secondary_approval(),
            "portal_link": frappe.utils.get_url()
            + "/app/membership-termination-request/"
            + self.request.name,
            "current_year": frappe.utils.now_datetime().year,
        }

    def send_approval_notification(self) -> None:
        """Send notification to secondary approver that a request is pending their review."""
        if not self.request.secondary_approver:
            return

        try:
            from verenigingen.services.communication.email_service import get_email_service

            member = frappe.get_doc("Member", self.request.member)

            email_service = get_email_service()
            result = email_service.send_templated_email(
                template_name="Termination Approval Required",
                recipients=[self.request.secondary_approver],
                context=self._pending_approval_context(member),
                reference_doctype="Membership Termination Request",
                reference_name=self.request.name,
                notification_key="termination_pending_approval",
                # Per request: a second request within the hour is a different ask (#2310).
                cooldown_scope=self.request.name,
            )

            if not result.success:
                frappe.log_error(
                    f"Failed to send approval notification: {result.error_message}",
                    "Termination Approval Email Error",
                )
            elif result.skip_reason:
                # Cooldown / disabled key / opt-out: nothing went out (#2096)
                self.logger.info(f"Approval notification skipped: {result.skip_reason}")
            else:
                self.logger.info(f"Approval notification sent to {self.request.secondary_approver}")
        except Exception as e:
            frappe.log_error(f"Error sending approval notification: {str(e)}")

    def _execution_notice_context(self, member) -> dict:
        """Context for the 'Termination Execution Notice' template. The template reads
        member.first_name/name, doc.termination_type/termination_reason, company,
        company_address, outstanding_amount and termination_date — provide all of them
        so the render never hits an undefined variable (the missing member/doc was the
        cause of the swallowed 'Termination Approved Email Error')."""
        company = getattr(self.request, "company", None) or frappe.defaults.get_global_default("company")
        return {
            "doc": self.request,
            "member": member,
            "member_name": member.full_name,
            "company": company or "",
            "company_address": "",
            "outstanding_amount": None,
            "request_id": self.request.name,
            "termination_type": self.request.termination_type,
            "termination_date": (
                frappe.utils.formatdate(self.request.termination_date)
                if self.request.termination_date
                else None
            ),
            "approved_by": self.request.approved_by,
            "approver_notes": self.request.approver_notes,
            "portal_link": frappe.utils.get_url()
            + "/app/membership-termination-request/"
            + self.request.name,
            "current_year": frappe.utils.now_datetime().year,
        }

    def send_approved_notification(self) -> None:
        """Send notification to requester that their termination request was approved."""
        if not self.request.requested_by:
            return

        try:
            from verenigingen.services.communication.email_service import get_email_service

            member = frappe.get_doc("Member", self.request.member)

            email_service = get_email_service()
            result = email_service.send_templated_email(
                template_name="Termination Execution Notice",
                recipients=[self.request.requested_by],
                context=self._execution_notice_context(member),
                reference_doctype="Membership Termination Request",
                reference_name=self.request.name,
                notification_key="termination_approved",
                cooldown_scope=self.request.name,
            )

            if not result.success:
                frappe.log_error(
                    f"Failed to send approved notification: {result.error_message}",
                    "Termination Approved Email Error",
                )
            elif result.skip_reason:
                # Cooldown / disabled key / opt-out: nothing went out (#2096)
                self.logger.info(f"Approved notification skipped: {result.skip_reason}")
            else:
                self.logger.info(f"Approved notification sent to {self.request.requested_by}")
        except Exception as e:
            frappe.log_error(f"Error sending approved notification: {str(e)}")

    def send_rejection_notification(self) -> None:
        """Send notification to requester that their termination request was rejected."""
        if not self.request.requested_by:
            return

        try:
            from verenigingen.services.communication.email_service import get_email_service

            member = frappe.get_doc("Member", self.request.member)

            email_service = get_email_service()
            result = email_service.send_templated_email(
                template_name="termination_rejected",
                recipients=[self.request.requested_by],
                context={
                    "member_name": member.full_name,
                    "request_id": self.request.name,
                    "termination_type": self.request.termination_type,
                    "rejection_reason": self.request.approver_notes or "No reason provided",
                    "rejected_by": self.request.approved_by,
                    "portal_link": frappe.utils.get_url()
                    + "/app/membership-termination-request/"
                    + self.request.name,
                    "current_year": frappe.utils.now_datetime().year,
                },
                reference_doctype="Membership Termination Request",
                reference_name=self.request.name,
                notification_key="termination_rejected",
                cooldown_scope=self.request.name,
            )

            if not result.success:
                frappe.log_error(
                    f"Failed to send rejection notification: {result.error_message}",
                    "Termination Rejection Email Error",
                )
            elif result.skip_reason:
                # Cooldown / disabled key / opt-out: nothing went out (#2096)
                self.logger.info(f"Rejection notification skipped: {result.skip_reason}")
            else:
                self.logger.info(f"Rejection notification sent to {self.request.requested_by}")
        except Exception as e:
            frappe.log_error(f"Error sending rejection notification: {str(e)}")

    # ====== Helper Methods ======

    def _add_to_expulsion_report(self) -> None:
        """Add disciplinary termination to expulsion report"""
        if self.request.termination_type not in self.DISCIPLINARY_TERMINATION_TYPES:
            return

        # Idempotent per request: handle_approved_status and _handle_approval both reach
        # here, and a retry must not record the same expulsion twice (#3281).
        request_marker = self._expulsion_request_marker()
        if frappe.db.exists("Expulsion Report Entry", {"notes": request_marker}):
            return

        try:
            from frappe.utils import today

            # Create expulsion report entry
            expulsion_entry = frappe.new_doc("Expulsion Report Entry")
            expulsion_entry.member_name = self.request.member_name
            expulsion_entry.member_id = self.request.member
            expulsion_entry.expulsion_date = self.request.termination_date or today()
            expulsion_entry.expulsion_type = self.request.termination_type
            expulsion_entry.initiated_by = self.request.requested_by
            expulsion_entry.approved_by = self.request.approved_by
            expulsion_entry.documentation = self.request.disciplinary_documentation
            expulsion_entry.status = "Active"
            expulsion_entry.notes = request_marker

            # Get member's primary chapter from Chapter Member table
            if frappe.has_permission("Chapter Member", "read"):
                member_chapters = frappe.get_all(
                    "Chapter Member",
                    filters={"member": self.request.member, "enabled": 1},
                    fields=["parent", "chapter_join_date"],
                )
                # Latest join date, the applied chapter on a tie (#2966).
                from verenigingen.services.chapter.chapter_utils import order_chapters_primary_first

                member_chapters = order_chapters_primary_first(self.request.member, member_chapters)
                if member_chapters:
                    expulsion_entry.chapter_involved = member_chapters[0].parent
            else:
                self.logger.warning(
                    f"User {frappe.session.user} lacks permission to read Chapter Member - "
                    f"chapter information omitted from expulsion report"
                )

            # System operation: the approver is a legitimate approver but need not hold
            # create on Expulsion Report Entry (#3281). approved_by above records who approved.
            from verenigingen.utils.secure_operations import secure_document_operation

            expulsion_result = secure_document_operation(
                operation="insert",
                doc=expulsion_entry,
                justification=f"Expulsion report entry creation for member termination {self.request.name}",
                system_operation=True,
            )

            if not expulsion_result.success:
                self._log_expulsion_report_failure("; ".join(expulsion_result.errors))
                return

            self.logger.info(f"Added expulsion report entry for {self.request.member_name}")

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            self._log_expulsion_report_failure(str(e))

    def _expulsion_request_marker(self) -> str:
        """Idempotency key: Expulsion Report Entry has no request link, so notes carries it."""
        return f"Termination request {self.request.name}"

    def _log_expulsion_report_failure(self, detail: str) -> None:
        """Make a missing entry visible. The approval stands: it was legitimate, and a
        failed report row must not undo it (matches the pre-existing swallow-and-continue)."""
        frappe.log_error(
            title="Expulsion report entry not created",
            message=f"Termination request {self.request.name} (member {self.request.member}) was "
            f"approved but its Expulsion Report Entry could not be created: {detail}",
        )

    def validate_approver_permissions(self, user: str, member: Optional[str] = None) -> None:
        """
        Validate that the user has permission to approve termination requests.

        Args:
            user: User ID to validate
            member: Member whose termination is at stake; defaults to the service's request.
                A chapter board member is accepted only for a member of their own chapter.

        Raises:
            frappe.ValidationError: If user is not authorized
        """
        # Check if user exists and is enabled
        if not frappe.db.exists("User", user):
            frappe.throw(_("Approver {0} does not exist").format(user))

        user_doc = frappe.get_doc("User", user)
        if not user_doc.enabled:
            frappe.throw(_("Approver {0} is disabled").format(user))

        # Check if user has appropriate roles
        user_roles = frappe.get_roles(user)

        if not any(role in user_roles for role in self.APPROVAL_ROLES):
            frappe.throw(_("User {0} does not have permission to approve termination requests").format(user))

        if self.UNSCOPED_APPROVAL_ROLES.intersection(user_roles):
            return

        # Chapter board only from here: the board of the member's own chapter (can_terminate_member
        # is the app's "board member of the member's chapter" decision).
        member = member or (self.request.member if self.request else None)
        from verenigingen.permissions import can_terminate_member

        if not member or not can_terminate_member(member, user):
            frappe.throw(_("User {0} does not have permission to approve termination requests").format(user))

    def get_eligible_approvers(
        self,
        doctype: Optional[str] = None,
        txt: Optional[str] = None,
        searchfield: Optional[str] = None,
        start: int = 0,
        page_len: int = 20,
        filters: Optional[Dict] = None,
    ) -> List[Tuple[str, str]]:
        """
        Get list of users eligible to approve termination requests.

        Used as query function for Link field - returns list of tuples.

        Args:
            doctype: DocType name (unused, required by Frappe API)
            txt: Search text
            searchfield: Field to search (unused, required by Frappe API)
            start: Offset for pagination
            page_len: Number of results per page
            filters: Additional filters (unused)

        Returns:
            List of (user_id, full_name) tuples
        """
        try:
            # Build parameterized conditions
            conditions = ["u.enabled = 1"]
            query_params = {
                "roles": self.APPROVAL_ROLES,
                "start": start,
                "page_len": page_len,
            }

            if txt:
                conditions.append("(u.name LIKE %(txt)s OR u.full_name LIKE %(txt)s OR u.email LIKE %(txt)s)")
                query_params["txt"] = f"%{txt}%"

            where_clause = " AND ".join(conditions)

            # Get users with approval roles - fully parameterized query
            users = frappe.db.sql(
                f"""
                SELECT DISTINCT u.name, u.full_name
                FROM `tabUser` u
                INNER JOIN `tabHas Role` hr ON hr.parent = u.name
                WHERE hr.role IN %(roles)s
                AND {where_clause}
                ORDER BY u.full_name
                LIMIT %(start)s, %(page_len)s
                """,
                query_params,
                as_list=True,
            )

            return users

        except Exception as e:
            self.logger.error(f"Error getting eligible approvers: {str(e)}")
            return []


def get_termination_approval_service(
    termination_request: "MembershipTerminationRequest",
) -> TerminationApprovalService:
    """Get instance of TerminationApprovalService."""
    return TerminationApprovalService(termination_request)
