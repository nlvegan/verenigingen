# Copyright (c) 2025, Verenigingen and contributors
# For license information, please see license.txt

from datetime import datetime, timedelta

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, add_months, flt, getdate, today

from verenigingen.utils.constants import is_terminated_member_status
from verenigingen.utils.member_utils import validate_member_ownership
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api
from verenigingen.utils.status_transition_guard import (
    DUES_SCHEDULE_SKIP_MINIMUM_VALIDATION,
    mark_doc_in_status_flow,
    refuse_unowned_status_change,
    server_context,
)
from verenigingen.utils.transaction_errors import (
    NON_RESUMABLE_DB_ERRORS,
    atomic_status_transition,
    insert_and_submit_atomically,
    rollback_to_savepoint,
)
from verenigingen.utils.validation_utilities import DocumentExistenceValidator
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout
from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config

# Roles that may set Paid / re-assign a plan by hand; the booking path uses a flag instead.
PRIVILEGED_PAYMENT_PLAN_ROLES = ("System Manager", "Verenigingen Administrator", "Verenigingen Staff")

# Initial statuses the two request flows write. Anything else is reached only through a lifecycle flow.
PAYMENT_PLAN_INITIAL_STATUSES = ("Draft", "Pending Approval")
PAYMENT_PLAN_LIFECYCLE_FLOW = "payment_plan_lifecycle"
# Amounts and schedule come from the request flow; a non-privileged user cannot edit them afterwards.
PAYMENT_PLAN_REQUEST_FIELDS = (
    "plan_type",
    "total_amount",
    "installment_amount",
    "number_of_installments",
    "frequency",
    "start_date",
    "approved_by",
)


class PaymentPlan(Document):
    def validate(self):
        self.validate_no_forged_payment_state()
        self.validate_owned_status_and_amounts()
        self.validate_plan_details()
        self.validate_member_and_schedule()
        self.calculate_end_date()
        self.generate_installments()
        self.update_tracking_fields()

    def validate_owned_status_and_amounts(self):
        """A plan starts in the request flow's initial status and only its owning flows move it on.

        The request flows (request_payment_plan, create_payment_plan_from_application) set
        flags.payment_plan_request; approve/cancel/activate/booking mark the lifecycle flow. A member
        (create + write on the doctype) therefore cannot insert an arbitrary plan, edit the amounts
        or schedule the request flow computed, or self-activate. Administrator is exempt; the
        privileged roles are exempt from the amount/insert checks only (status still needs its flow).
        """
        if frappe.session.user == "Administrator":
            return
        if self.is_new():
            self._refuse_insert_outside_request_flow()
            return
        status_values = {value: PAYMENT_PLAN_LIFECYCLE_FLOW for value in self._all_status_values()}
        if self.flags.get("payment_booking_path"):
            mark_doc_in_status_flow(self, PAYMENT_PLAN_LIFECYCLE_FLOW)
        refuse_unowned_status_change(self, "status", status_values, None)
        self._refuse_request_field_edits()

    def _all_status_values(self):
        return ("Draft", "Pending Approval", "Active", "Completed", "Cancelled", "Suspended")

    def _is_privileged_for_payment_plan(self):
        return bool(set(frappe.get_roles()) & set(PRIVILEGED_PAYMENT_PLAN_ROLES))

    def _refuse_insert_outside_request_flow(self):
        if self._is_privileged_for_payment_plan() and not self.flags.get("payment_plan_request"):
            return
        if not self.flags.get("payment_plan_request") or self.status not in PAYMENT_PLAN_INITIAL_STATUSES:
            frappe.throw(
                _("A payment plan can only be created through a payment plan request"), frappe.PermissionError
            )

    def _refuse_request_field_edits(self):
        if self._is_privileged_for_payment_plan() or self.flags.get("payment_booking_path"):
            return
        before = self.get_doc_before_save()
        if not before:
            return
        changed = any(before.get(f) != self.get(f) for f in PAYMENT_PLAN_REQUEST_FIELDS)
        old_rows = {r.name: (flt(r.amount), str(r.due_date)) for r in before.installments}
        changed = changed or {r.name for r in self.installments} != set(old_rows)
        changed = changed or len(self.installments) != len(old_rows)
        changed = changed or any(
            r.name in old_rows and old_rows[r.name] != (flt(r.amount), str(r.due_date))
            for r in self.installments
        )
        if changed:
            frappe.throw(
                _("The amounts of a payment plan can only be set by its request"), frappe.PermissionError
            )

    def validate_no_forged_payment_state(self):
        """Only the booking path (process_payment) or an admin may mark an installment
        Paid or move the plan to another member.

        update_tracking_fields trusts installment.status, so a member who can write the
        doc could otherwise self-certify payment (plan Completed, no Payment Entry).
        """
        if self.flags.get("payment_booking_path") or frappe.session.user == "Administrator":
            return
        if set(frappe.get_roles()) & set(PRIVILEGED_PAYMENT_PLAN_ROLES):
            return

        before = None if self.is_new() else self.get_doc_before_save()
        if before and before.member != self.member:
            frappe.throw(_("The member of a payment plan cannot be changed"), frappe.PermissionError)

        previous = {row.name: row.status for row in (before.installments if before else [])}
        for row in self.installments:
            if row.status == "Paid" and previous.get(row.name) != "Paid":
                frappe.throw(
                    _("Installments can only be marked as paid by a recorded payment"),
                    frappe.PermissionError,
                )

    def validate_plan_details(self):
        """Validate payment plan configuration"""
        # A payment plan must collect a positive amount; a zero/negative total is
        # nonsensical (and would yield zero/negative installments).
        if not self.total_amount or flt(self.total_amount) <= 0:
            frappe.throw(_("Total amount must be greater than 0"))

        if self.plan_type == "Equal Installments":
            if not self.number_of_installments or self.number_of_installments <= 0:
                frappe.throw(_("Number of installments must be greater than 0"))

            if not self.frequency:
                frappe.throw(_("Payment frequency is required for equal installments"))

            # Calculate installment amount
            self.installment_amount = flt(self.total_amount / self.number_of_installments, 2)

        elif self.plan_type == "Custom Schedule":
            # For custom schedules, installments will be manually added
            pass

        elif self.plan_type == "Deferred Payment":
            # Single payment at end date
            self.number_of_installments = 1
            self.installment_amount = self.total_amount

    def validate_member_and_schedule(self):
        """Validate member and associated dues schedule"""
        if not DocumentExistenceValidator.check_document_exists("Member", self.member):
            frappe.throw(_("Invalid member selected"))

        if self.membership_dues_schedule:
            if not DocumentExistenceValidator.check_document_exists(
                "Membership Dues Schedule", self.membership_dues_schedule
            ):
                frappe.throw(_("Invalid membership dues schedule"))

            # Check that the schedule belongs to the member
            schedule_member = frappe.db.get_value(
                "Membership Dues Schedule", self.membership_dues_schedule, "member"
            )
            if schedule_member != self.member:
                frappe.throw(_("Membership dues schedule does not belong to selected member"))

    def calculate_end_date(self):
        """Calculate expected end date based on plan configuration"""
        if not self.start_date:
            return

        if self.plan_type == "Equal Installments" and self.frequency and self.number_of_installments:
            start = getdate(self.start_date)

            if self.frequency == "Weekly":
                self.end_date = start + timedelta(weeks=self.number_of_installments - 1)
            elif self.frequency == "Bi-weekly":
                self.end_date = start + timedelta(weeks=(self.number_of_installments - 1) * 2)
            elif self.frequency == "Monthly":
                self.end_date = add_months(start, self.number_of_installments - 1)

        elif self.plan_type == "Deferred Payment":
            # For deferred payment, end date should be manually set
            if not self.end_date:
                # Default to 3 months from start
                self.end_date = add_months(getdate(self.start_date), 3)

    def generate_installments(self):
        """Generate installment schedule.

        Only auto-generates on initial setup. Once installments exist they carry
        payment state (Paid/Overdue/partial amounts), so regenerating on every
        save would wipe that state — e.g. process_payment() marks an installment
        Paid then save() runs validate(); without this guard the schedule would be
        rebuilt as all-Pending, discarding the payment.
        """
        if self.plan_type == "Custom Schedule":
            # Don't auto-generate for custom schedules
            return

        # Preserve installments once any carries payment state (Paid/Overdue/
        # Skipped/Failed): regenerating would wipe a recorded payment
        # (process_payment marks an installment Paid, then save() re-runs
        # validate()). While every installment is still Pending it is safe to
        # regenerate, so edits to the plan header (amount/count/frequency) before
        # any payment still take effect.
        # Only auto-generate on initial setup. Once installments exist they carry
        # state we must not clobber: payment status (Paid/Overdue/...) AND reduced
        # amounts from partial payments (which keep status "Pending"). validate()
        # also runs on submit, so regenerating/appending here would either
        # duplicate the rows (3 -> 6) or wipe a recorded partial payment. Skip
        # regeneration entirely whenever any installment row already exists.
        if self.installments:
            return

        if self.plan_type == "Equal Installments":
            self._generate_equal_installments()
        elif self.plan_type == "Deferred Payment":
            self._generate_deferred_payment()

    def _generate_equal_installments(self):
        """Generate equal installment schedule"""
        if not self.start_date or not self.number_of_installments:
            return

        current_date = getdate(self.start_date)

        for i in range(self.number_of_installments):
            # Calculate due date
            if self.frequency == "Weekly":
                due_date = current_date + timedelta(weeks=i)
            elif self.frequency == "Bi-weekly":
                due_date = current_date + timedelta(weeks=i * 2)
            elif self.frequency == "Monthly":
                due_date = add_months(current_date, i)
            else:
                due_date = current_date + timedelta(days=i * 30)  # Default fallback

            # Handle rounding for the last installment
            amount = self.installment_amount
            if i == self.number_of_installments - 1:
                # Last installment gets any remaining amount due to rounding
                total_previous = flt(self.installment_amount * (self.number_of_installments - 1), 2)
                amount = flt(self.total_amount - total_previous, 2)

            self.append(
                "installments",
                {"installment_number": i + 1, "due_date": due_date, "amount": amount, "status": "Pending"},
            )

    def _generate_deferred_payment(self):
        """Generate single deferred payment"""
        self.append(
            "installments",
            {
                "installment_number": 1,
                "due_date": self.end_date or add_months(getdate(self.start_date), 3),
                "amount": self.total_amount,
                "status": "Pending",
            },
        )

    def update_tracking_fields(self):
        """Update payment tracking fields"""
        if not self.installments:
            return

        # Calculate totals
        total_paid = 0
        last_payment_date = None
        next_payment_date = None
        consecutive_missed = 0

        today_date = getdate(today())

        for installment in self.installments:
            if installment.status == "Paid":
                total_paid += flt(installment.amount)
                if installment.payment_date:
                    if not last_payment_date or getdate(installment.payment_date) > getdate(
                        last_payment_date
                    ):
                        last_payment_date = installment.payment_date

            elif installment.status == "Pending":
                if not next_payment_date or getdate(installment.due_date) < getdate(next_payment_date):
                    next_payment_date = installment.due_date

            elif installment.status == "Overdue" and getdate(installment.due_date) < today_date:
                consecutive_missed += 1
            else:
                consecutive_missed = 0  # Reset counter if we find a non-overdue payment

        self.total_paid = total_paid
        self.remaining_balance = flt(self.total_amount - total_paid, 2)
        self.last_payment_date = last_payment_date
        self.next_payment_date = next_payment_date
        self.consecutive_missed_payments = consecutive_missed

        # Update status based on progress
        if self.remaining_balance <= 0:
            self.status = "Completed"
        elif consecutive_missed >= 3:
            self.status = "Suspended"
        elif self.status in ["Draft", "Pending Approval"]:
            pass  # Keep as draft/pending until approved
        elif self.status not in ["Cancelled", "Completed", "Suspended"]:
            self.status = "Active"

    def on_submit(self):
        """Handle payment plan submission"""
        if self.approval_required and not self.approved_by:
            frappe.throw(_("Payment plan requires approval before activation"))

        if self.status in ["Draft", "Pending Approval"]:
            self.status = "Active"

        # Update associated dues schedule if exists
        if self.membership_dues_schedule:
            self.update_dues_schedule_for_payment_plan()

    def activate_plan(self):
        """Activate the payment plan (used for direct activation without submission)"""
        if self.status == "Draft":
            mark_doc_in_status_flow(self, PAYMENT_PLAN_LIFECYCLE_FLOW)
            self.status = "Active"
            self.save()

            # Update associated dues schedule if exists
            if self.membership_dues_schedule:
                self.update_dues_schedule_for_payment_plan()

            return True
        return False

    def update_dues_schedule_for_payment_plan(self):
        """Update membership dues schedule when payment plan is activated"""
        try:
            schedule = frappe.get_doc("Membership Dues Schedule", self.membership_dues_schedule)

            # Pause regular billing while payment plan is active. This is a status-only
            # change (we are not editing the dues rate), so bypass the rate-boundary /
            # template-minimum checks (the server context entered around the save below) which
            # would otherwise block the pause for schedules whose rate differs from the
            # membership-type minimum.
            schedule.status = "Payment Plan Active"
            schedule.payment_plan = self.name
            schedule.add_comment(text=f"Payment plan {self.name} activated. Regular billing paused.")
            with server_context(DUES_SCHEDULE_SKIP_MINIMUM_VALIDATION, subject=schedule.name):
                schedule.save()

        except Exception as e:
            frappe.log_error(f"Error updating dues schedule: {str(e)}")

    # Not whitelisted: its booking mark skips the plan guards, and its only caller is internal
    # (payment_plan_finalization). Whitelisted, run_doc_method let any reader book a payment.
    @high_security_api(operation_type=OperationType.FINANCIAL)
    def process_payment(
        self,
        installment_number,
        payment_amount: float,
        payment_reference: str | None = None,
        payment_date: str | None = None,
    ):
        """Process a payment for a specific installment"""
        # Re-read from the database first: via run_doc_method(docs=...) `self` is built from client
        # JSON, and the booking mark below would otherwise carry forged amounts/status into save().
        self.reload()
        # The booking path: the Paid write is backed by a Payment Entry in the same
        # savepoint, so the payment-plan validate guards let it through. Cleared in a
        # finally so the same in-memory doc cannot be saved by hand-edited rows afterwards.
        self.flags.payment_booking_path = True
        try:
            return self._book_installment_payment(
                installment_number, payment_amount, payment_reference, payment_date
            )
        finally:
            self.flags.payment_booking_path = False

    def _book_installment_payment(self, installment_number, payment_amount, payment_reference, payment_date):
        if not payment_date:
            payment_date = today()

        # Find the installment
        installment = None
        for inst in self.installments:
            if inst.installment_number == installment_number:
                installment = inst
                break

        if not installment:
            frappe.throw(_("Installment {0} not found").format(installment_number))

        if installment.status == "Paid":
            frappe.throw(_("Installment {0} is already paid").format(installment_number))

        # The installment is marked Paid (and saved) ONLY after the Payment
        # Entry has actually been created -- #1288. Before this, the
        # installment was saved as Paid first and create_payment_entry()
        # swallowed its own exceptions, so any PE failure left the
        # installment permanently Paid with no PE and no retry. A savepoint
        # scopes the installment mutation (including the partial-payment
        # amount/notes rewrite below) and the PE creation as one atomic
        # unit: either both land, or neither does, so a redelivered webhook
        # sees the installment exactly as it was and can retry cleanly.
        savepoint = f"pp_process_payment_{frappe.generate_hash(length=10)}"
        frappe.db.savepoint(savepoint)
        try:
            installment.status = "Paid"
            installment.payment_date = payment_date
            installment.payment_reference = payment_reference or ""

            # Handle partial payments
            if flt(payment_amount) < flt(installment.amount):
                # Create a note about partial payment
                installment.notes = f"Partial payment of €{payment_amount} received. Outstanding: €{flt(installment.amount) - flt(payment_amount)}"
                installment.amount = flt(installment.amount) - flt(payment_amount)
                installment.status = "Pending"  # Keep as pending for remaining amount

            self.update_tracking_fields()
            self.save()

            # Create payment entry if ERPNext integration is available. No
            # longer swallows its own exceptions (#1288): a failure here
            # rolls back the installment mutation above and propagates to
            # the caller (finalize_payment_plan_installment), which turns
            # it into an error response so the gateway webhook retries.
            self.create_payment_entry(payment_amount, payment_reference, payment_date)
        except NON_RESUMABLE_DB_ERRORS:
            # A 1213/1205 has already destroyed (1213) or half-applied (1205) the
            # transaction server-side; ROLLBACK TO SAVEPOINT here would raise 1305
            # and replace this error instead of propagating it. Let it propagate
            # as-is (transaction_errors.py).
            raise
        except Exception:
            rollback_to_savepoint(savepoint)
            raise
        else:
            frappe.db.release_savepoint(savepoint)

        # Send payment confirmation
        self.send_payment_confirmation(installment_number, payment_amount)

    def create_payment_entry(self, amount, reference, payment_date):
        """Create ERPNext payment entry for the payment.

        Raises rather than swallowing its own exceptions (#1288): a caller
        (process_payment) must see a PE-creation failure so it can roll back
        the installment mutation, and the webhook finalizer must see it so
        it can signal an error for the gateway to retry. Silently logging
        and returning here left the installment permanently Paid with no PE
        and no retry.
        """
        # Get member's customer record
        member = frappe.get_doc("Member", self.member)
        if not member.customer:
            # Not a skip (#3894): returning here let process_payment() release its
            # savepoint with the installment Paid and no Payment Entry. Raising rolls
            # the installment mutation back, and the webhook finalizer turns it into
            # an error result + finance alert instead of a silent Paid.
            frappe.throw(
                _("Cannot book payment for Payment Plan {0}: member {1} has no Customer record.").format(
                    self.name, self.member
                )
            )

        # Create payment entry
        payment_entry = frappe.new_doc("Payment Entry")
        payment_entry.payment_type = "Receive"
        payment_entry.party_type = "Customer"
        payment_entry.party = member.customer
        payment_entry.paid_amount = amount
        payment_entry.received_amount = amount
        payment_entry.posting_date = payment_date
        payment_entry.reference_no = reference or f"Payment Plan {self.name}"
        payment_entry.reference_date = payment_date

        # `company` was never set here (#1200): insert() fails the same #906
        # way ("Source Exchange Rate is mandatory", since set_exchange_rate()
        # cannot resolve a currency without paid_from/paid_to being set on a
        # real company's accounts). Resolved the same way this file already
        # resolves it for the email context below (get_mollie_config
        # .get_default_company(): Verenigingen Settings.company -> Global
        # Defaults -> user default).
        #
        # The account lookup below ALSO fixes two more bugs found while
        # tracing #1200, independent of the missing company:
        # 1. "Verenigingen Settings" has never had a default_receivable_account
        #    field, and lost default_cash_account to "Verenigingen Payments
        #    Settings" in the v2_1 settings migration -- both
        #    get_single_value() calls always silently returned None.
        # 2. paid_from/paid_to were swapped relative to ERPNext's own
        #    "Receive" convention (Payment Entry.setup_party_account_field:
        #    for Receive, party_account = paid_from). member_utils.py's
        #    add_manual_payment_record() -- the same "Receive from a member"
        #    shape -- already resolves both fields correctly from Company;
        #    reused that shape here instead of the broken Settings lookup.
        payment_entry.company = get_mollie_config().get_default_company()
        payment_entry.paid_from = frappe.get_value(
            "Company", payment_entry.company, "default_receivable_account"
        )
        payment_entry.paid_to = frappe.get_value("Company", payment_entry.company, "default_cash_account")

        insert_and_submit_atomically(payment_entry)

    def send_payment_confirmation(self, installment_number, amount):
        """Send payment confirmation email"""
        try:
            member = frappe.get_doc("Member", self.member)

            # MIGRATED: Use unified EmailService with payment notification template
            from verenigingen.services.communication.email_service import get_email_service

            email_service = get_email_service()

            context = {
                "member_name": member.full_name,
                "notification_message": f"We have received your payment of €{amount:.2f} for installment #{installment_number} of your payment plan.",
                "payment_reference": self.name,
                "amount": f"€{amount:.2f}",
                "payment_date": str(frappe.utils.today()),
                "payment_method": "Payment Plan Installment",
                "next_steps": f"Remaining Balance: €{self.remaining_balance:.2f}. Next Payment Due: {self.next_payment_date or 'N/A'}",
                "company": get_mollie_config().get_default_company(),
            }

            email_service.send_templated_email(
                template_name="payment_notification",
                recipients=[member.email],
                context=context,
                subject_override=_("Payment Received - Payment Plan {0}").format(self.name),
                reference_doctype="Payment Plan",
                reference_name=self.name,
                notification_key="payment_success",
            )

        except NON_RESUMABLE_DB_ERRORS:
            # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as e:
            frappe.log_error(f"Error sending payment confirmation: {str(e)}")

    def mark_installment_overdue(self, installment_number):
        """Mark an installment as overdue and notify the member"""
        self.set_installment_overdue(installment_number)
        self.send_overdue_notification(installment_number)

    def set_installment_overdue(self, installment_number):
        """Mark an installment as overdue without notifying the member"""
        # update_tracking_fields below derives Suspended/Completed itself, before save().
        mark_doc_in_status_flow(self, PAYMENT_PLAN_LIFECYCLE_FLOW)
        for installment in self.installments:
            if installment.installment_number == installment_number:
                if installment.status == "Pending":
                    installment.status = "Overdue"
                    break

        self.update_tracking_fields()
        self.save()

    def send_overdue_notification(self, installment_number):
        """Send overdue payment notification"""
        try:
            member = frappe.get_doc("Member", self.member)

            # A member who has quit, died or been banned is not dunned (#4648)
            if is_terminated_member_status(member.status):
                return

            # MIGRATED: Use unified EmailService with payment notification template
            from verenigingen.services.communication.email_service import get_email_service

            email_service = get_email_service()

            context = {
                "member_name": member.full_name,
                "notification_message": f"Your payment for installment #{installment_number} is now overdue.",
                "payment_reference": self.name,
                "amount": f"€{self.remaining_balance:.2f}",
                "payment_date": str(frappe.utils.today()),
                "payment_method": "Payment Plan Installment",
                "action_required": f"Outstanding Amount: €{self.remaining_balance:.2f}. Consecutive Missed Payments: {self.consecutive_missed_payments}. Please make your payment as soon as possible to avoid suspension of your payment plan.",
                "next_steps": "If you are experiencing financial difficulties, please contact us to discuss options.",
                "company": get_mollie_config().get_default_company(),
            }

            email_service.send_templated_email(
                template_name="payment_notification",
                recipients=[member.email],
                context=context,
                subject_override=_("Payment Overdue - Payment Plan {0}").format(self.name),
                reference_doctype="Payment Plan",
                reference_name=self.name,
                notification_key="payment_reminder_urgent",
            )

        except NON_RESUMABLE_DB_ERRORS:
            # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as e:
            reraise_if_job_timeout(e)  # the daily job must stop, not go on to the next member
            frappe.log_error(f"Error sending overdue notification: {str(e)}")

    def cancel_plan(self, reason=None):
        """Cancel the payment plan"""
        mark_doc_in_status_flow(self, PAYMENT_PLAN_LIFECYCLE_FLOW)
        self.status = "Cancelled"
        if reason:
            self.add_comment(text=f"Plan cancelled: {reason}")

        # Reactivate dues schedule if it was paused
        if self.membership_dues_schedule:
            try:
                schedule = frappe.get_doc("Membership Dues Schedule", self.membership_dues_schedule)
                if schedule.status == "Payment Plan Active":
                    schedule.status = "Active"
                    schedule.payment_plan = ""
                    schedule.add_comment(text=f"Payment plan {self.name} cancelled. Regular billing resumed.")
                    schedule.save()
            except Exception as e:
                frappe.log_error(f"Error reactivating dues schedule: {str(e)}")

        self.save()


# API Functions


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def create_payment_plan_from_application(member: str, total_amount, installments, frequency, reason=None):
    """Create payment plan from membership application or dues schedule"""
    validate_member_ownership(member, allow_admin=True)

    try:
        payment_plan = frappe.new_doc("Payment Plan")
        payment_plan.member = member
        payment_plan.plan_type = "Equal Installments"
        payment_plan.total_amount = total_amount
        payment_plan.number_of_installments = installments
        payment_plan.frequency = frequency
        payment_plan.start_date = today()
        payment_plan.status = "Pending Approval"
        payment_plan.approval_required = 1
        payment_plan.flags.payment_plan_request = True
        payment_plan.reason = reason or "Member requested installment payments"

        payment_plan.save()
        return payment_plan.name

    except Exception as e:
        frappe.log_error(f"Error creating payment plan: {str(e)}")
        frappe.throw(_("Error creating payment plan: {0}").format(str(e)))


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def approve_payment_plan(plan_name: str, approver_notes=None):
    """Approve a payment plan"""
    try:
        plan = frappe.get_doc("Payment Plan", plan_name)

        if plan.status != "Pending Approval":
            frappe.throw(_("Payment plan is not pending approval"))

        mark_doc_in_status_flow(plan, PAYMENT_PLAN_LIFECYCLE_FLOW)
        plan.approved_by = frappe.session.user
        plan.approval_date = datetime.now()
        plan.status = "Active"

        if approver_notes:
            plan.add_comment(text=f"Approved: {approver_notes}")

        plan.save()
        # NOT `plan.submit()` (#992/#987/#350): Payment Plan has no
        # `is_submittable` in its DocType JSON, so submitting it moved
        # docstatus to 1 on a doctype whose own schema says that should
        # never happen. Status (set above) is how this doctype tracks its
        # lifecycle; `on_submit`'s only other effect -- pausing the linked
        # dues schedule -- is reproduced directly here, the same way
        # `activate_plan()` already does for its own non-submit activation
        # path.
        if plan.membership_dues_schedule:
            plan.update_dues_schedule_for_payment_plan()

        return True

    except Exception as e:
        frappe.log_error(f"Error approving payment plan: {str(e)}")
        frappe.throw(_("Error approving payment plan: {0}").format(str(e)))


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def process_overdue_installments():
    """Daily job: mark the overdue installments of every open plan and notify the members.

    Returns ``{"updated": installments marked, "failed": [plan names]}``. A failed plan is rolled
    back, logged by name and does not stop the others (#4688). It is not re-raised: the scheduler
    would then roll back the plans that succeeded. No commit here: the scheduler commits after the job.
    """
    plan_names = frappe.get_all(
        "Payment Plan", filters={"status": ["in", ["Active", "Pending Approval"]]}, pluck="name"
    )

    marked, failed = [], []
    for plan_name in plan_names:
        try:
            marked.extend(_mark_overdue_installments_of_plan(plan_name))
        except NON_RESUMABLE_DB_ERRORS:
            # The transaction, savepoints included, may be gone: its owner must abandon the whole run.
            raise
        except Exception as e:
            reraise_if_job_timeout(e)  # RQ raises it once: it ends the job, it is not this plan's failure
            failed.append(plan_name)
            frappe.log_error(
                title=f"Overdue installments not processed: {plan_name}", message=frappe.get_traceback()
            )

    # Only after every plan is done, so no mail is queued for a mark that its own plan rolls back.
    # A timeout or 1213/1205 in this loop rolls back the whole run, mails already queued included.
    # Their mail cooldown lives in Redis; that it goes too, so the next run mails again, relies on #4644.
    for plan, installment_number in marked:
        plan.send_overdue_notification(installment_number)

    frappe.logger().info(f"Marked {len(marked)} installments as overdue; {len(failed)} plans failed")
    return {"updated": len(marked), "failed": failed}


def _mark_overdue_installments_of_plan(plan_name):
    """Mark one plan's overdue installments, all or none; returns the ``(plan, installment_number)`` pairs."""
    today_date = getdate(today())
    marked = []
    with atomic_status_transition("overdue_plan"):
        plan = frappe.get_doc("Payment Plan", plan_name)
        for installment in plan.installments:
            if installment.status == "Pending" and getdate(installment.due_date) < today_date:
                plan.set_installment_overdue(installment.installment_number)
                marked.append((plan, installment.installment_number))
    return marked
