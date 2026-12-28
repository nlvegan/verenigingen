import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, escape_html, getdate, now_datetime, today
from frappe.utils.background_jobs import is_job_enqueued

from verenigingen.events.event_emitter import enqueue_deduplicated
from verenigingen.repositories.dues_schedule_repository import DuesScheduleRepository
from verenigingen.services.billing.amendment_billing import (
    amendment_billing,
    record_approved_period,
    require_frequency,
    require_known_frequency,
)
from verenigingen.services.billing.template_configuration_service import load_template_for_membership_type
from verenigingen.utils.constants import Roles
from verenigingen.utils.notification_helpers import notify_administrators, resolve_admin_recipients
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    critical_api,
    high_security_api,
    self_service_api,
    standard_api,
)
from verenigingen.utils.security.permission_existence_guard import require_record_permission
from verenigingen.utils.status_transition_guard import (
    AMENDMENT_FLOW,
    AMENDMENT_FORCE_APPLY,
    AMENDMENT_PROTECTED,
    refuse_unowned_status_change,
    server_context,
)
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.utils.validation_utilities import DateRangeValidator, DocumentExistenceValidator

# Configuration Constants
MINIMUM_FEE_PERCENTAGE = 0.3  # 30% of base amount
ABSOLUTE_MINIMUM_FEE = 5.0  # EUR 5 absolute minimum
SMALL_ADJUSTMENT_THRESHOLD = 0.05  # 5% threshold for auto-approval
ERROR_MESSAGE_MAX_LENGTH = 200  # Maximum error message length for logging


def format_error_for_logging(error, context=""):
    """
    Format error messages for structured logging.

    Args:
        error: Exception or string error message
        context: Additional context for the error

    Returns:
        dict: Structured error information for logging
    """
    error_str = str(error)

    return {
        "error_type": type(error).__name__ if hasattr(error, "__class__") else "Unknown",
        "error_message": (
            error_str if len(error_str) <= ERROR_MESSAGE_MAX_LENGTH else error_str[:ERROR_MESSAGE_MAX_LENGTH]
        ),
        "full_error_logged": len(error_str) > ERROR_MESSAGE_MAX_LENGTH,
        "context": context,
    }


class ContributionAmendmentRequest(Document):
    def onload(self):
        open_request = self.status in ("Draft", "Pending Approval", "Approved")
        self.set_onload("billing", amendment_billing(self) if open_request else None)

    def validate(self):
        """Validate amendment request"""
        refuse_unowned_status_change(self, "status", AMENDMENT_PROTECTED, AMENDMENT_FLOW)
        self._refuse_change_after_applied()
        self.validate_replacement_billing_frequency()
        # For existing documents, only run essential validations
        # New documents get full validation in before_insert()
        # A request that is closed asks for nothing any more, also when its membership has ended (#4855)
        if not self.is_new() and self.status not in ("Rejected", "Cancelled"):
            self.validate_membership_exists()
            if self.status != "Applied":  # the hourly job also applies what an earlier day left behind
                self.validate_effective_date()
            self.validate_amount_changes()
            self.set_current_details()
            self.set_default_effective_date()
            self.set_requested_by()
        self.validate_frequency_is_named()
        self.set_approved_billing_period()

    def set_approved_billing_period(self):
        """Bill what was approved, also if the schedule gets another frequency before it is applied."""
        if self.status == "Approved" and self.has_value_changed("status"):  # always so for a new one
            require_known_frequency(self)
            record_approved_period(self)
        else:  # not what a client sends
            before = self.get_doc_before_save()
            self.approved_billing_period = before.approved_billing_period if before else None

    def validate_frequency_is_named(self):
        """Only when somebody makes or changes the request: approving one from before #4933 must work."""
        asked_by = (
            "membership",
            "amendment_type",
            "requested_membership_type",
            "requested_amount",
            "replacement_billing_frequency",
        )
        if any(self.has_value_changed(field) for field in asked_by):  # always so for a new one
            require_frequency(self)

    def _refuse_change_after_applied(self):
        """An Applied request records what was applied, and that it was: an older one must not undo it (#4855)."""
        before = self.get_doc_before_save()
        if not before or before.status != "Applied":
            return
        applied = ["status", "amendment_type", "requested_amount", "requested_membership_type"]
        dates = ["effective_date", "approved_date", "applied_date"]
        if any(self.has_value_changed(field) for field in applied + dates):
            frappe.throw(_("This request is already applied. Enter a new request to change it"))

    def validate_replacement_billing_frequency(self):
        """A requested frequency only applies where the schedule is replaced or re-typed.

        A pure fee change updates the schedule in place and never changes its cadence, so a
        requested frequency there would be silently ignored (#1937).
        """
        if not self.replacement_billing_frequency:
            return
        is_type_change = self.amendment_type == "Membership Type Change"
        is_non_pure_fee_change = (
            self.amendment_type == "Fee Change"
            and self.requested_membership_type
            and self.requested_membership_type != self.current_membership_type
        )
        if not (is_type_change or is_non_pure_fee_change):
            frappe.throw(
                _(
                    "A replacement billing frequency only applies to a membership type change, "
                    "or a fee change that also changes the type. "
                    "Clear it to keep the current billing frequency."
                )
            )

    def validate_membership_exists(self):
        """Ensure membership exists and is active"""
        if not self.membership:
            frappe.throw(_("Membership is required"))

        # Use validation utilities for existence and status checking
        DocumentExistenceValidator.validate_document_exists(
            "Membership", self.membership, "Membership is required for amendment request"
        )

        membership = frappe.get_doc("Membership", self.membership)
        if membership.status not in ["Active", "Inactive"]:
            frappe.throw(_("Can only create amendments for Active or Inactive memberships"))

    def validate_effective_date(self):
        """Validate effective date is today or in the future"""
        if self.effective_date:
            # Use DateRangeValidator for standardized date validation
            if not DateRangeValidator.is_date_today_or_future(self.effective_date):
                frappe.throw(
                    _("Effective date cannot be in the past. Date provided: {0}, Today: {1}").format(
                        getdate(self.effective_date), getdate(today())
                    )
                )

    def validate_amount_changes(self):
        """Validate amount changes are reasonable"""
        # Validate membership type changes
        if self.amendment_type == "Membership Type Change":
            if self.current_membership_type and self.requested_membership_type:
                if self.current_membership_type == self.requested_membership_type:
                    frappe.throw(_("Cannot change to the same membership type"))

        if self.amendment_type == "Fee Change" and self.requested_amount is not None:
            if self.requested_amount <= 0:
                frappe.throw(_("Requested amount must be greater than 0"))

            # Check if amount is significantly different (to avoid accidental changes)
            if self.current_amount and abs(self.requested_amount - self.current_amount) < 0.01:
                frappe.throw(_("Requested amount is the same as current amount"))

            # Check minimum fee enforcement
            if self.membership:
                membership = frappe.get_doc("Membership", self.membership)
                if membership.membership_type:
                    membership_type = frappe.get_doc("Membership Type", membership.membership_type)
                    template = load_template_for_membership_type(membership_type)
                    # Validate template configuration before proceeding
                    if not template.suggested_amount:
                        frappe.throw(
                            f"Dues schedule template '{membership_type.dues_schedule_template}' must have a suggested_amount configured for contribution calculations"
                        )
                    base_amount = template.suggested_amount

                    # Calculate minimum fee (configurable percentage of base or absolute minimum)
                    minimum_fee = max(base_amount * MINIMUM_FEE_PERCENTAGE, ABSOLUTE_MINIMUM_FEE)

                    if self.requested_amount < minimum_fee:
                        frappe.throw(
                            _("Requested amount is less than minimum fee of EUR{0}").format(minimum_fee)
                        )

    def validate_no_conflicting_amendments(self):
        """Validate that there are no existing pending amendments for this member"""
        if not self.member or not self.is_new():
            return  # Only check for new documents

        # Check for existing pending amendments (only "Pending Approval" should block new requests)
        existing_amendments = frappe.get_all(
            "Contribution Amendment Request",
            filters={
                "member": self.member,
                "name": ["!=", self.name],  # Exclude current amendment
                "status": ["in", ["Pending Approval"]],  # Only truly pending requests should block
            },
            fields=["name", "status", "requested_amount"],
        )

        if existing_amendments:
            amendment_details = []
            for amendment in existing_amendments:
                amendment_details.append(f"{amendment['name']} ({amendment['status']})")

            frappe.throw(
                _(
                    "Cannot create new amendment. Member {0} has pending amendments: {1}. "
                    "Please wait for approval before creating new ones."
                ).format(self.member, ", ".join(amendment_details))
            )

    def validate_adjustment_frequency(self):
        """Validate that member hasn't exceeded adjustment frequency limits"""
        if not self.member or not self.requested_by_member:
            return  # Only check for member-requested adjustments

        # Get settings
        settings = frappe.get_single("Verenigingen Settings")
        max_adjustments = getattr(settings, "max_fee_adjustments_per_year", 2)

        # Count adjustments in past 365 days (excluding this one if it exists)
        date_365_days_ago = add_days(today(), -365)
        filters = {
            "member": self.member,
            "amendment_type": "Fee Change",
            "creation": [">=", date_365_days_ago],
            "requested_by_member": 1,
        }

        # Exclude current amendment if it already exists
        if not self.is_new():
            filters["name"] = ["!=", self.name]

        adjustments_past_year = frappe.db.count("Contribution Amendment Request", filters=filters)

        if adjustments_past_year >= max_adjustments:
            frappe.throw(
                _(
                    "You have reached the maximum number of fee adjustments ({0}) allowed in a 365-day period"
                ).format(max_adjustments)
            )

    def set_current_details(self):
        """Set current membership details using new dues schedule approach"""
        if not self.membership:
            return

        membership = frappe.get_doc("Membership", self.membership)
        member_doc = frappe.get_doc("Member", self.member)

        # Set current membership type
        self.current_membership_type = membership.membership_type

        # PRIORITY 1: Get current amount from active dues schedule
        repo = DuesScheduleRepository()
        active_dues_schedule = repo.get_active_schedule(self.member)

        if active_dues_schedule:
            self.current_amount = active_dues_schedule.dues_rate
            self.current_billing_interval = active_dues_schedule.billing_frequency or "Monthly"
            self.current_dues_schedule = active_dues_schedule.name
        else:
            # PRIORITY 2: Fall back to legacy fee calculation
            try:
                # Service, not the whitelisted Member method (second bucket + MEDIUM gate, #2927)
                from verenigingen.services.member.financial.member_fee_calculation_service import (
                    get_member_fee_calculation_service,
                )

                current_fee = get_member_fee_calculation_service().get_current_membership_fee(member_doc)
                self.current_amount = current_fee.get("amount", 0)
            except Exception:
                self.current_amount = (
                    membership.get_billing_amount() if hasattr(membership, "get_billing_amount") else 0
                )

        # Set current billing interval from dues schedule or membership type
        if active_dues_schedule:
            # Already set above from dues schedule
            pass
        elif membership.membership_type:
            # Get billing interval from membership type (billing_period is optional)
            membership_type = frappe.get_doc("Membership Type", membership.membership_type)
            self.current_billing_interval = getattr(membership_type, "billing_period", None) or "Monthly"
        else:
            self.current_billing_interval = "Monthly"

    def set_default_effective_date(self):
        """Set default effective date to next billing period"""
        if not self.effective_date and self.membership:
            self.effective_date = None
            try:
                # Check if there's an active dues schedule
                repo = DuesScheduleRepository()
                active_dues_schedule = repo.get_active_schedule(
                    self.member, fields=["name", "next_invoice_date"]
                )

                if active_dues_schedule and active_dues_schedule.next_invoice_date:
                    # Set to next billing period, but not in the past
                    next_invoice_date = getdate(active_dues_schedule.next_invoice_date)
                    if next_invoice_date >= today():
                        self.effective_date = next_invoice_date
                    else:
                        # Next invoice date is in the past, use today + 30 days
                        self.effective_date = add_days(today(), 30)
                else:
                    # Fallback to next month
                    self.effective_date = add_days(today(), 30)
            except Exception:
                self.effective_date = add_days(today(), 30)

    def set_requested_by(self):
        """Set requested by to current user"""
        if not self.requested_by:
            self.requested_by = None
            self.requested_by = frappe.session.user

    def set_requested_date(self):
        """Default the request date to today when not provided.

        Mirrors the field's "Today" default for documents created via
        frappe.get_doc({...}), which does not apply field defaults.
        """
        if not self.requested_date:
            self.requested_date = today()

    def _is_privileged_amendment_user(self) -> bool:
        """True for staff/admin/system contexts that may create amendments for any
        member and use the auto-approval flow. False for an ordinary member acting
        in self-service."""
        if frappe.session.user in ("Administrator", "Guest"):
            return frappe.session.user == "Administrator"
        return bool(set(frappe.get_roles()) & Roles.ADMIN_ROLES)

    def _enforce_member_self_service_guard(self):
        """Security boundary for member self-service (the "Verenigingen Member"
        role now holds create on this doctype).

        A non-privileged creator may ONLY request changes for their OWN membership,
        and such requests must always go to manual staff review -- members must not
        be able to (a) submit on behalf of another member, nor (b) auto-approve
        their own dues changes (e.g. a decrease to the minimum). This binds the
        record to the caller's member and flags it as a member request regardless
        of the values posted directly to the REST API; the Pending-Approval routing
        is enforced in before_insert after the auto-approval decision. Privileged
        staff/admin are unaffected and retain the auto-approval flow."""
        if self._is_privileged_amendment_user():
            return
        from verenigingen.utils.member_utils import get_current_user_member_name

        own_member = get_current_user_member_name()
        if not own_member or (self.member and self.member != own_member):
            frappe.throw(_("You can only request membership changes for your own membership."))
        # The posted membership must also belong to the caller. Apply-time logic
        # re-derives the membership from the member, so a mismatch is not an
        # escalation, but reject it rather than stamp the request with another
        # member's membership link.
        if self.membership and frappe.db.get_value("Membership", self.membership, "member") != own_member:
            frappe.throw(_("You can only request membership changes for your own membership."))
        self.member = own_member
        self.requested_by_member = 1

    def before_insert(self):
        """Set approval status for certain cases with enhanced rules"""
        # SECURITY: bind member self-service submissions to the caller before any
        # validation reads self.member / self.membership.
        self._enforce_member_self_service_guard()

        # requested_date is a reqd field with a "Today" default, but that default
        # is only applied by frappe.new_doc(); documents built via
        # frappe.get_doc({...}) (the common API/test path) skip it and would fail
        # mandatory validation. Set it unconditionally and before the validation
        # try-block so it is populated on every creation path.
        self.set_requested_date()

        # Hard business-rule validations: these MUST block creation when they
        # fail, so let their frappe.throw propagate. (Previously they were wrapped
        # in a try/except that swallowed every ValidationError and silently
        # downgraded the request to "Pending Approval" — which defeated conflict
        # detection: a second pending amendment for the same member was created
        # instead of being rejected.)
        self.validate_membership_exists()
        self.validate_effective_date()
        self.validate_amount_changes()
        self.validate_no_conflicting_amendments()
        self.validate_adjustment_frequency()

        # Detail population for the auto-approval decision. If any of these can't
        # be determined, fall back to manual approval rather than auto-approving.
        try:
            self.set_current_details()
            self.set_default_effective_date()
            self.set_requested_by()

            from verenigingen.services.approval import ContributionAmendmentApprovalService

            approval_service = ContributionAmendmentApprovalService(self)
            approval_service.set_auto_approval_status()
        except frappe.ValidationError:
            # Could not determine details/auto-approval; require manual review.
            self.status = "Pending Approval"
            self.internal_notes = "Requires manual approval due to validation issues"

        # SECURITY: member self-service requests never auto-approve -- a member must
        # not be able to approve their own dues change (e.g. a decrease to the
        # minimum). Staff/admin-initiated requests keep the auto-approval decision.
        if self.requested_by_member and not self._is_privileged_amendment_user():
            # Only scrub when the request was actually AUTO-APPROVED just above. In that
            # case set_auto_approval_status() stamped approval provenance (approved_by =
            # the member, approved_date, "Auto-approved..." notes) that must not survive
            # onto a pending doc — it would falsely read as self-approved and mislead
            # staff review / any downstream logic keying off approved_by. If the request
            # was already Pending for a SPECIFIC reason (below the minimum fee, or a
            # membership-type change), leave that reason intact for the reviewer.
            if self.status == "Approved":
                self.approved_by = None
                self.approved_date = None
                self.internal_notes = "Requires manual approval: member self-service request"
            self.status = "Pending Approval"

    def after_insert(self):
        """Handle post-insertion tasks"""
        # If this amendment was auto-approved in before_insert, cancel conflicting amendments
        if self.status == "Approved":
            from verenigingen.services.approval import ContributionAmendmentApprovalService

            approval_service = ContributionAmendmentApprovalService(self)
            approval_service.cancel_conflicting_amendments()
            # Security: system bookkeeping after an auto-approval persists the
            # approved status. It runs regardless of who submitted the request;
            # member self-service submissions are create-only (and are forced to
            # Pending Approval above, so they never reach here), so this must not
            # be gated on the submitting user's write permission.
            self.save(ignore_permissions=True)

    def on_update(self):
        """Handle status changes and trigger Mollie sync when applicable.

        When amendment status becomes 'Applied', queues a background job to sync
        the subscription update to Mollie. This ensures the database transaction
        commits before making external API calls, preventing partial state issues.
        """
        # Check if status just changed to "Applied"
        if self.has_value_changed("status") and self.status == "Applied":
            # Emit event for Mollie subscription sync
            frappe.publish_realtime(
                event="amendment_applied",
                message={
                    "amendment_id": self.name,
                    "membership_id": self.membership,
                    "amendment_type": self.amendment_type,
                    "effective_date": self.effective_date,
                },
                user=frappe.session.user,
            )

            # Only queue job if not already completed or queued
            if not self.mollie_sync_completed and self.mollie_sync_status in ["Not Started", "Failed"]:
                job_id = f"mollie_sync_{self.name}"

                # Check if job already queued/running. Look this one job up by id: listing "RQ Job"
                # serialises EVERY job on the shared Redis and raises InvalidJobOperation when any of
                # them lost its hash mid-listing, aborting this save (#3210).
                if is_job_enqueued(job_id):
                    frappe.logger().info(f"Mollie sync job already queued for {self.name}")
                    return

                # Update status to Queued before queuing job
                frappe.db.set_value(
                    "Contribution Amendment Request",
                    self.name,
                    "mollie_sync_status",
                    "Queued",
                    update_modified=False,
                )
                frappe.db.commit()

                # Queue background job for Mollie sync
                # enqueue_deduplicated: a dedupe race must not abort this save (#3186). If the
                # retry races too, the job was NOT queued, so the row must not stay "Queued".
                enqueue_deduplicated(
                    "verenigingen.verenigingen_payments.mollie.events.amendment_events.sync_mollie_subscription_on_amendment_applied",
                    queue="default",
                    timeout=60,
                    doc=self,
                    is_async=True,
                    job_name=job_id,
                    job_id=job_id,
                    enqueue_after_commit=True,
                    on_not_queued=self._mark_mollie_sync_not_queued,
                )

    def _mark_mollie_sync_not_queued(self):
        """The sync job was lost to a dedupe race: "Failed" is what the guard above retries (#3186)."""
        frappe.db.set_value(
            "Contribution Amendment Request", self.name, "mollie_sync_status", "Failed", update_modified=False
        )
        # Committed like the "Queued" write it undoes: a later rollback must not restore "Queued".
        frappe.db.commit()

    def handle_mollie_sync_failure(self, error_message):
        """Handle Mollie sync failure notification.

        Called when background sync job fails. Updates status and notifies administrators.

        Args:
            error_message: Error message from failed sync operation
        """
        frappe.logger().error(f"Mollie sync failed for amendment {self.name}: {error_message}")

        # Update status to Failed
        frappe.db.set_value(
            "Contribution Amendment Request", self.name, "mollie_sync_status", "Failed", update_modified=False
        )
        frappe.db.commit()

        # Log error for tracking
        frappe.log_error(
            title=f"Mollie Sync Failed: {self.name}",
            message=f"Failed to sync amendment {self.name} to Mollie.\n\nError: {error_message}",
        )

        # Notify administrators using EmailService template
        try:
            from verenigingen.services.communication.email_service import get_email_service

            email_service = get_email_service()

            # Get administrator emails
            # The key's own recipients first, then enabled admin-pair holders' emails; never Administrator (#2095).
            recipients = resolve_admin_recipients(
                notification_key="contribution_sync_failed",
                default_roles=list(Roles.ADMIN_PAIR),
                exclude_users=("Administrator",),
                key_first=True,
            )

            if recipients:
                # Get member details for notification
                membership = frappe.get_doc("Membership", self.membership)
                member = frappe.get_doc("Member", membership.member)

                result = email_service.send_templated_email(
                    template_name="mollie_sync_failed",
                    recipients=recipients,
                    context={
                        "amendment_id": self.name,
                        "amendment_type": self.amendment_type,
                        "member_name": member.full_name,
                        "member_id": member.name,
                        "requested_amount": (
                            frappe.format_value(self.requested_amount, "Currency")
                            if self.requested_amount
                            else None
                        ),
                        "error_message": error_message,
                        "amendment_link": frappe.utils.get_url()
                        + "/app/contribution-amendment-request/"
                        + self.name,
                        "timestamp": frappe.utils.now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
                    },
                    reference_doctype="Contribution Amendment Request",
                    reference_name=self.name,
                    notification_key="contribution_sync_failed",
                    # The key's default cooldown is per recipient per key: without a scope, one failed
                    # amendment's alert silences every other amendment's for an hour.
                    cooldown_scope=self.name,
                )

                # An OperationResult, not a dict. A skip (key disabled, cooldown, master switch off) is a
                # successful result that sent nothing, so it must not be logged as sent (#2044).
                if result.skip_reason:
                    frappe.logger().info(f"Failure notification skipped: {result.skip_reason}")
                elif result.success:
                    frappe.logger().info(f"Sent failure notification to {len(recipients)} administrators")
                else:
                    frappe.log_error(
                        title="Mollie Sync Notification Error",
                        message=f"Failed to send Mollie sync failure notification: {result.error_message}",
                    )

        except NON_RESUMABLE_DB_ERRORS:
            # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as email_error:
            frappe.log_error(
                title="Mollie Sync Notification Error",
                message=f"Failed to send Mollie sync failure notification: {str(email_error)}",
            )

    def _stored_request(self):
        """The request as saved in the database.

        The desk form posts its whole document with a method call, so the values on ``self`` are what
        the form said, not what is stored. Approval, rejection and application decide on, and write,
        the stored row only; a document that has no stored row cannot be acted on.
        """
        if not self.name:
            raise frappe.DoesNotExistError(_("{0} not found").format(_(self.doctype)))
        return frappe.get_doc(self.doctype, self.name)

    @frappe.whitelist()
    @critical_api(operation_type=OperationType.FINANCIAL)
    def approve_amendment(self, approval_notes=None):
        """Approve the stored amendment request - delegates to service."""
        from verenigingen.services.approval import ContributionAmendmentApprovalService

        approval_service = ContributionAmendmentApprovalService(self._stored_request())
        approval_service.approve_amendment(approval_notes)
        self.reload()

    @frappe.whitelist()
    @critical_api(operation_type=OperationType.FINANCIAL)
    def reject_amendment(self, rejection_reason):
        """Reject the stored amendment request - delegates to service."""
        from verenigingen.services.approval import ContributionAmendmentApprovalService

        approval_service = ContributionAmendmentApprovalService(self._stored_request())
        approval_service.reject_amendment(rejection_reason)
        self.reload()

    @frappe.whitelist()
    @self_service_api(operation_type=OperationType.FINANCIAL)
    def apply_amendment(self):
        """Apply the approved stored amendment - delegates to service.

        Self-service: a member may apply their own approved amendment.
        Auth tier is LOW (any authenticated user); ownership is enforced by
        SelfServiceAccessController against the STORED request's `member`.
        """
        from verenigingen.services.approval import ContributionAmendmentApprovalService
        from verenigingen.utils.security.self_service_access_controller import SelfServiceAccessController

        stored = self._stored_request()
        SelfServiceAccessController().validate_access(member=stored.member)
        result = ContributionAmendmentApprovalService(stored).apply_amendment()
        self.reload()
        return result

    def create_dues_schedule_for_amendment(self):
        """Create dues schedule for this amendment - delegates to service."""
        from verenigingen.services.approval import ContributionAmendmentApprovalService

        approval_service = ContributionAmendmentApprovalService(self)
        return approval_service.create_dues_schedule_for_amendment()

    def apply_fee_change(self, membership):
        """Apply fee change to membership - delegates to service."""
        from verenigingen.services.approval import ContributionAmendmentApprovalService

        approval_service = ContributionAmendmentApprovalService(self)
        return approval_service.apply_fee_change(membership)

    def cancel_conflicting_amendments(self):
        """Cancel conflicting amendments - delegates to service."""
        from verenigingen.services.approval import ContributionAmendmentApprovalService

        approval_service = ContributionAmendmentApprovalService(self)
        return approval_service.cancel_conflicting_amendments()

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.FINANCIAL)
    def get_impact_preview(self):
        """
        Generate a preview of the financial impact of this amendment.

        Calculates the difference between current and requested amounts,
        including annual impact based on billing frequency.

        Returns:
            dict: Contains "html" key with formatted impact preview HTML,
                  or error message if preview cannot be generated
        """
        if not self.membership or self.amendment_type != "Fee Change":
            return {"html": "<p>No preview available</p>"}

        try:
            current_amount = self.current_amount or 0
            new_amount = self.requested_amount or current_amount

            difference = new_amount - current_amount
            percentage_change = (difference / current_amount * 100) if current_amount > 0 else 0

            impact_class = (
                "text-success" if difference > 0 else "text-danger" if difference < 0 else "text-muted"
            )
            impact_text = "increase" if difference > 0 else "decrease" if difference < 0 else "no change"

            # Get billing interval information
            billing_interval_display = "per month"
            annual_multiplier = 12

            if self.current_dues_schedule:
                try:
                    dues_schedule = frappe.get_doc("Membership Dues Schedule", self.current_dues_schedule)
                    billing_frequency = getattr(dues_schedule, "billing_frequency", "Monthly")

                    freq_mapping = {
                        "Monthly": ("per month", 12.0),
                        "Quarterly": ("per quarter", 4.0),
                        "Annual": ("per year", 1.0),
                        "Biannual": ("per 6 months", 2.0),
                        "Weekly": ("per week", 52.0),
                        "Daily": ("per day", 365.0),
                    }

                    if billing_frequency in freq_mapping:
                        billing_interval_display, annual_multiplier = freq_mapping[billing_frequency]
                    else:
                        billing_interval_display = f"per {billing_frequency.lower()}"
                        annual_multiplier = 12.0

                except Exception as e:
                    frappe.log_error(f"Error getting billing interval from dues schedule: {str(e)}")

            elif self.membership:
                try:
                    membership = frappe.get_doc("Membership", self.membership)
                    membership_type = frappe.get_doc("Membership Type", membership.membership_type)
                    billing_period = getattr(membership_type, "billing_period", None) or "Monthly"

                    period_mapping = {
                        "Monthly": ("per month", 12.0),
                        "Quarterly": ("per quarter", 4.0),
                        "Annual": ("per year", 1.0),
                        "Biannual": ("per 6 months", 2.0),
                        "Weekly": ("per week", 52.0),
                        "Daily": ("per day", 365.0),
                        "Lifetime": ("lifetime", 1.0),
                    }

                    if billing_period in period_mapping:
                        billing_interval_display, annual_multiplier = period_mapping[billing_period]
                    else:
                        billing_interval_display = f"per {billing_period.lower()}"
                        annual_multiplier = 12.0

                except Exception as e:
                    frappe.log_error(f"Error getting billing interval from membership type: {str(e)}")

            annual_difference = round(difference * annual_multiplier, 2)

            current_amount_formatted = frappe.format_value(current_amount, "Currency")
            new_amount_formatted = frappe.format_value(new_amount, "Currency")
            difference_formatted = frappe.format_value(abs(difference), "Currency")
            annual_difference_formatted = frappe.format_value(annual_difference, "Currency")

            effective_date_str = (
                frappe.utils.formatdate(self.effective_date) if self.effective_date else "Not set"
            )

            billing_display_clean = billing_interval_display.replace("per ", "").title()

            html = f"""
            <div class="amendment-impact">
                <h5>Amendment Impact Preview</h5>

                <div class="row">
                    <div class="col-md-6">
                        <h6>Current</h6>
                        <p><strong>{current_amount_formatted}</strong> {billing_interval_display}</p>
                    </div>
                    <div class="col-md-6">
                        <h6>After Amendment</h6>
                        <p><strong>{new_amount_formatted}</strong> {billing_interval_display}</p>
                    </div>
                </div>

                <div class="alert alert-info">
                    <h6 class="{impact_class}">
                        {difference_formatted} {impact_text}
                        ({percentage_change:+.1f}%)
                    </h6>
                    <p>Annual impact: <strong class="{impact_class}">{annual_difference_formatted}</strong></p>
                </div>

                <div class="small text-muted">
                    <p><strong>Effective Date:</strong> {effective_date_str}</p>
                    <p><strong>Billing Interval:</strong> {billing_display_clean}</p>
                    <p><strong>Next Billing:</strong> New amount will apply from the next billing period</p>
                </div>
            </div>
            """

            return {"html": html}

        except Exception as e:
            return {"html": f"<p class='text-danger'>Error generating preview: {str(e)}</p>"}


# Module-level functions for scheduled tasks and API calls


def _report_not_applied(amendment, error):
    """The hourly job tries an approved request again; staff hear once a day that it did not work."""
    mark = f"[{today()}] Not applied"
    if mark in (amendment.internal_notes or ""):
        return
    amendment.db_set(
        "internal_notes",
        f"{amendment.internal_notes or ''}\n{mark}: {escape_html(error)}",
        update_modified=False,
    )
    notify_administrators(
        subject=_("Amendment {0} could not be applied").format(amendment.name),
        message="<p>{}</p><p>{}</p>".format(
            escape_html(
                _("The approved amendment {0} of member {1} was not applied: {2}").format(
                    amendment.name, amendment.member, error
                )
            ),
            _("Nothing was changed; the present dues schedule stays. It is tried again every hour."),
        ),
        document_type=amendment.doctype,
        document_name=amendment.name,
        notification_key="dues_schedule_creation_failed",  # literal: key discovery greps for it
        exclude_users=["Administrator"],  # ruling 2026-11-01: staff alerts never go to Administrator
        staff_alert=True,
    )


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def process_pending_amendments():
    """Hourly scheduled task to process approved amendments that are ready to be applied"""
    from verenigingen.services.approval import ContributionAmendmentApprovalService

    try:
        # Get all approved amendments with effective date today or earlier
        amendments_to_process = frappe.get_all(
            "Contribution Amendment Request",
            filters={
                "status": "Approved",
                "effective_date": ["<=", today()],
                "applied_date": ["is", "not set"],
            },
            fields=["name", "effective_date", "member", "requested_amount"],
            order_by="creation asc",
        )

        processed_count = 0
        error_count = 0
        closed = []

        for amendment_data in amendments_to_process:
            try:
                amendment = frappe.get_doc("Contribution Amendment Request", amendment_data.name)

                # SAFETY CHECK: Skip if already applied
                if amendment.status == "Applied" or amendment.applied_date:
                    frappe.logger().info(
                        f"Skipping amendment {amendment.name} - already applied "
                        f"(status: {amendment.status}, applied_date: {amendment.applied_date})"
                    )
                    continue

                # Force apply even if effective date is future
                approval_service = ContributionAmendmentApprovalService(amendment)
                with server_context(AMENDMENT_FORCE_APPLY):
                    result = approval_service.apply_amendment()

                if result.get("status") == "success":
                    processed_count += 1
                    frappe.logger().info(
                        "Applied amendment %s for member %s", amendment.name, amendment.member
                    )
                elif result.get("status") == "cancelled":
                    closed.append(amendment.name)
                    frappe.logger().info(f"Amendment {amendment.name}: {result['message']}")
                else:
                    error_count += 1
                    _report_not_applied(amendment, result.get("message", "Unknown error"))

                    error_info = format_error_for_logging(
                        result.get("message", "Unknown error"),
                        f"Daily processing of amendment {amendment.name}",
                    )
                    frappe.logger().error(f"Failed to apply amendment {amendment.name}", extra=error_info)

            except NON_RESUMABLE_DB_ERRORS as lock_error:
                # A 1205 leaves the rate written while the request stays Approved: undo it, retry next hour.
                frappe.db.rollback()
                error_count += 1
                frappe.log_error(
                    title="Amendment Processing Lock Error",
                    message=f"Amendment {amendment_data.name} is retried next hour: {lock_error}",
                )

            except Exception as e:
                error_count += 1
                try:
                    amendment = frappe.get_doc("Contribution Amendment Request", amendment_data.name)
                    _report_not_applied(amendment, str(e))
                except Exception as save_error:
                    frappe.logger().error(
                        f"Could not update failed amendment {amendment_data.name}: {save_error}"
                    )

                error_info = format_error_for_logging(
                    e, f"Daily processing of amendment {amendment_data.name}"
                )
                frappe.logger().error(f"Error processing amendment {amendment_data.name}", extra=error_info)

            frappe.db.commit()  # per request, so that a rollback above undoes only its own request

        message = f"Processed {processed_count} amendments with {error_count} errors"
        if closed:
            message += f"; closed as Cancelled: {', '.join(closed)}"
        if processed_count > 0 or error_count > 0 or closed:
            frappe.logger().info(message)

        return {
            "success": True,
            "processed": processed_count,
            "errors": error_count,
            "closed": closed,
            "message": message,
        }

    except Exception as e:
        error_info = format_error_for_logging(e, "Scheduled amendment processing")
        frappe.logger().error("Error in scheduled amendment processing", extra=error_info)
        return {"success": False, "error": error_info["error_message"]}


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def create_fee_change_amendment(member_name: str, new_amount, reason, effective_date=None):
    """
    Create a fee change amendment for a member.

    Args:
        member_name (str): Name/ID of the member to create amendment for
        new_amount (float): New requested dues amount
        reason (str): Reason for the fee change (required for audit trail)
        effective_date (str, optional): Date when change should take effect.

    Returns:
        ContributionAmendmentRequest: The created amendment document
    """
    member = frappe.get_doc("Member", member_name)

    # Get current active membership using service
    from verenigingen.services.member.core.member_membership_service import get_member_membership_service

    membership = get_member_membership_service().get_active_membership(member_name)
    if not membership:
        frappe.throw(_("No active membership found for this member"))

    # Set default effective date if not provided
    if not effective_date:
        try:
            repo = DuesScheduleRepository()
            active_dues_schedule = repo.get_active_schedule(member.name, fields=["next_invoice_date"])

            if active_dues_schedule and active_dues_schedule.next_invoice_date:
                effective_date = active_dues_schedule.next_invoice_date
            else:
                effective_date = add_days(today(), 30)
        except Exception:
            effective_date = add_days(today(), 30)

    # Create amendment request
    amendment = frappe.get_doc(
        {
            "doctype": "Contribution Amendment Request",
            "membership": membership.name,
            "member": member.name,
            "amendment_type": "Fee Change",
            "requested_amount": new_amount,
            "reason": reason,
            "effective_date": effective_date,
            "status": "Draft",
        }
    )

    amendment.insert()

    # Auto-approve if it's a fee increase by the member themselves
    if (
        amendment.current_amount
        and new_amount > amendment.current_amount
        and frappe.session.user == member.user
    ):
        amendment.approve_amendment("Auto-approved fee increase by member")

    return amendment


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_amendment_billing(doc: str):
    """What this amendment, as it is in the form, would bill and how often. See amendment_billing."""
    request = frappe.get_doc({**frappe.parse_json(doc), "doctype": "Contribution Amendment Request"})
    if not request.membership:
        return None
    require_record_permission("Membership", request.membership)
    request.member, request.current_membership_type = frappe.db.get_value(
        "Membership", request.membership, ["member", "membership_type"]
    )
    return amendment_billing(request)


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_member_pending_contribution_amendments(member_name: str):
    """
    Get all pending contribution amendments for a member.

    Args:
        member_name (str): Name/ID of the member to get amendments for

    Returns:
        list[dict]: List of amendment records
    """
    require_record_permission("Member", member_name)  # #965: tier is not ownership
    amendments = frappe.get_all(
        "Contribution Amendment Request",
        filters={"member": member_name, "status": ["in", ["Draft", "Pending Approval", "Approved"]]},
        fields=["name", "amendment_type", "status", "requested_amount", "effective_date", "reason"],
        order_by="creation desc",
    )

    # Filter out approved amendments that have passed their effective date
    filtered_amendments = []
    for amendment in amendments:
        if amendment.status in ["Draft", "Pending Approval"]:
            filtered_amendments.append(amendment)
        elif amendment.status == "Approved" and amendment.effective_date:
            if DateRangeValidator.is_date_today_or_future(amendment.effective_date):
                filtered_amendments.append(amendment)
        elif amendment.status == "Approved" and not amendment.effective_date:
            filtered_amendments.append(amendment)

    return filtered_amendments
