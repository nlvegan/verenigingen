"""
Context for membership fee adjustment page
"""

import frappe
from frappe import _
from frappe.utils import flt, get_datetime, getdate, today

from verenigingen.services.billing.amendment_billing import (
    amendment_billing,
    choice_options,
    frequency_choices,
    per_period,
    usual_period,
)
from verenigingen.services.billing.template_configuration_service import load_template_for_membership_type
from verenigingen.utils.constants import Roles
from verenigingen.utils.member_portal_utils import setup_portal_context
from verenigingen.utils.member_utils import get_current_user_member_name
from verenigingen.utils.secure_operations import secure_document_operation
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    self_service_api,
)
from verenigingen.utils.settings_utils import populate_income_calculator_context
from verenigingen.utils.status_transition_guard import AMENDMENT_FORCE_APPLY, server_context
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout

# Default fallback fee amount in EUR
DEFAULT_STANDARD_FEE = 15.0


def get_context(context):
    """Get context for membership fee adjustment page"""

    from verenigingen.utils.validation_utilities import validate_document_exists

    member = setup_portal_context(context, "Adjust Membership Fee")
    if not member:
        return context

    # Validate member exists
    validate_document_exists("Member", member)

    context.member = frappe.get_doc("Member", member)

    # Get active membership
    membership = frappe.db.get_value(
        "Membership",
        {"member": member, "status": "Active", "docstatus": 1},
        ["name", "membership_type", "start_date", "renewal_date"],
        as_dict=True,
    )

    if not membership:
        frappe.throw(_("No active membership found"), frappe.DoesNotExistError)

    context.membership = membership

    # Get membership type details and minimum fee
    membership_type = frappe.get_doc("Membership Type", membership.membership_type)
    context.membership_type = membership_type

    # Calculate minimum fee (could be based on membership type, student status, etc.)
    minimum_fee = get_minimum_fee(context.member, membership_type, membership)
    context.minimum_fee = minimum_fee

    # Get current effective fee with billing frequency consideration
    current_fee = get_effective_fee_for_member(context.member, membership)
    context.current_fee = current_fee

    # Get standard fee for template display
    template = load_template_for_membership_type(membership_type)

    # Get standard fee with proper fallback chain
    standard_fee = (
        template.dues_rate
        or template.suggested_amount
        or membership_type.minimum_amount
        or DEFAULT_STANDARD_FEE
    )
    # Ensure standard_fee is never None/empty for template rendering
    context.standard_fee = float(standard_fee) if standard_fee else DEFAULT_STANDARD_FEE

    # Determine billing frequency from active dues schedule (not string matching)
    billing_frequency = "Monthly"  # Default
    active_schedule_frequency = frappe.db.get_value(
        "Membership Dues Schedule",
        {"member": member, "status": "Active"},
        "billing_frequency",
    )
    if active_schedule_frequency:
        billing_frequency = active_schedule_frequency
    context.billing_frequency = billing_frequency

    # Get fee adjustment settings
    settings = get_fee_adjustment_settings()
    context.settings = settings

    # Get member contact email and calculator settings from settings
    from verenigingen.utils.email_utils import get_member_contact_email

    verenigingen_settings = frappe.get_single("Verenigingen Settings")
    context.member_contact_email = get_member_contact_email()

    # Get calculator settings for the infobox
    populate_income_calculator_context(context, verenigingen_settings)

    # Get maximum fee multiplier setting
    context.maximum_fee_multiplier = getattr(verenigingen_settings, "maximum_fee_multiplier", 10)

    # Check if member can adjust their fee
    can_adjust, message = can_member_adjust_fee(context.member, settings)
    context.can_adjust_fee = can_adjust
    context.adjustment_message = message

    # Get adjustment history for the member
    date_365_days_ago = frappe.utils.add_days(today(), -365)
    adjustments_past_year = frappe.db.count(
        "Contribution Amendment Request",
        filters={
            "member": member,
            "amendment_type": "Fee Change",
            "creation": [">=", date_365_days_ago],
            "requested_by_member": 1,
        },
    )
    context.adjustments_past_year = adjustments_past_year
    context.adjustments_remaining = max(
        0, settings.get("max_adjustments_per_year", 2) - adjustments_past_year
    )

    # Get pending fee adjustment requests
    pending_fee_requests = frappe.get_all(
        "Contribution Amendment Request",
        filters={
            "member": member,
            "amendment_type": "Fee Change",
            "status": ["in", ["Draft", "Pending Approval"]],
            "requested_by_member": 1,
        },
        fields=["name", "status", "requested_amount", "reason", "creation", "amendment_type"],
        order_by="creation desc",
    )

    # Get pending membership type change requests
    pending_type_requests = frappe.get_all(
        "Contribution Amendment Request",
        filters={
            "member": member,
            "amendment_type": "Membership Type Change",
            "status": ["in", ["Draft", "Pending Approval"]],
            "requested_by_member": 1,
        },
        fields=["name", "status", "requested_membership_type", "reason", "creation", "amendment_type"],
        order_by="creation desc",
    )

    # Combine all pending requests
    pending_requests = pending_fee_requests + pending_type_requests
    pending_requests.sort(key=lambda x: x["creation"], reverse=True)
    for request in pending_requests:
        billing = amendment_billing(frappe.get_doc("Contribution Amendment Request", request.name))
        request.billed = billing["billed"] if billing else ""
    context.pending_requests = pending_requests

    # Add member portal links
    context.portal_links = [
        {"title": _("Dashboard"), "route": "/member_portal"},
        {"title": _("Profile"), "route": "/member_portal"},
        {"title": _("Personal Details"), "route": "/personal_details"},
        {"title": _("Fee Adjustment"), "route": "/membership_adjustment", "active": True},
    ]

    # Add effective date for membership type changes (end of current billing period)
    context.type_change_effective_date = _calculate_type_change_effective_date(member)

    return context


def _calculate_type_change_effective_date(member_name):
    """
    Calculate the effective date for a membership type change.

    Type changes take effect at the end of the current billing period,
    which is the next_invoice_date on the member's active dues schedule.

    Args:
        member_name: Name of the Member record

    Returns:
        date: The effective date for the type change, or today if no schedule found
    """
    # Get the next_invoice_date from the member's active dues schedule
    next_invoice_date = frappe.db.get_value(
        "Membership Dues Schedule",
        {"member": member_name, "status": "Active"},
        "next_invoice_date",
    )

    if next_invoice_date:
        return getdate(next_invoice_date)

    # Fallback to today if no active schedule (edge case)
    return getdate(today())


def get_effective_fee_for_member(member, membership):
    """Get the actual effective fee considering billing frequency and custom amounts"""
    try:
        # PRIORITY 1: Check for active dues schedule (new approach)
        active_dues_schedule = frappe.db.get_value(
            "Membership Dues Schedule",
            {"member": member.name, "status": "Active"},
            ["name", "dues_rate", "contribution_mode", "billing_frequency"],
            as_dict=True,
        )

        if active_dues_schedule:
            return {
                "amount": active_dues_schedule.dues_rate,
                "source": "dues_schedule",
                "reason": f"Active dues schedule ({active_dues_schedule.contribution_mode})",
                "schedule_name": active_dues_schedule.name,
            }

        # PRIORITY 2: Check membership record for custom amount (Updated to use dues schedule system)
        # This priority slot is reserved for future membership-level customizations

        # PRIORITY 3: Fall back to member's override fields (legacy support)
        if hasattr(member, "dues_rate") and member.dues_rate:
            return {
                "amount": member.dues_rate,
                "source": "member_override",
                "reason": "Legacy fee override (consider migrating to dues schedule)",
            }

        # PRIORITY 4: Fall back to the fee service (not the whitelisted Member method: #2927)
        from verenigingen.services.member.financial.member_fee_calculation_service import (
            get_member_fee_calculation_service,
        )

        return get_member_fee_calculation_service().get_current_membership_fee(member)

    except Exception as e:
        frappe.log_error(
            f"Error getting effective fee for member {member.name}: {str(e)}", "Fee Calculation Error"
        )
        return {"amount": 0, "source": "error"}


def get_minimum_fee(member, membership_type, membership=None):
    """Calculate minimum fee for a member considering billing frequency"""
    # Get the base amount from template for calculations
    template = load_template_for_membership_type(membership_type)
    base_amount = template.suggested_amount or 0

    # CRITICAL: Use template's minimum_amount as the absolute floor
    # This ensures portal matches backend validation
    template_minimum = flt(template.minimum_amount or 0)

    # For quarterly memberships, we need to consider the quarterly amount
    if membership and (
        "kwartaal" in membership.membership_type.lower() or "quarter" in membership.membership_type.lower()
    ):
        # For quarterly members, use a reasonable quarterly minimum
        base_minimum = flt(base_amount * 0.5)  # 50% of standard quarterly fee
    else:
        base_minimum = flt(base_amount * 0.3)  # 30% of standard fee as absolute minimum

    # Income-based minimum (if available)
    if hasattr(member, "annual_income") and member.annual_income:
        if member.annual_income in ["Under €25,000", "€25,000 - €40,000"]:
            base_minimum = max(base_minimum, flt(membership_type.minimum_amount * 0.4))  # Low income 40%

    # Ensure minimum respects template minimum_amount, membership type minimum, and €5 floor
    return max(base_minimum, template_minimum, flt(membership_type.minimum_amount or 0), 5.0)


# Policy constants for the self-service fee-adjustment form. These are NOT
# Verenigingen Settings fields; they are deliberately fixed here so the code
# stops implying a configuration surface that does not exist (issue #356).
#
# ADJUSTMENT_REASON_REQUIRED: a member must justify a dues change. Requiring the
# reason is the safer default and no operational scenario has ever needed it
# flipped at runtime, so it stays a constant rather than becoming a settings
# field nobody asked for.
#
# REQUIRE_APPROVAL_FOR_*: these two describe what the portal TELLS the member
# about approval routing (membership_adjustment.html renders one bullet per
# flag). They do not decide anything: routing is decided by the C1 guard in
# ContributionAmendmentRequest.before_insert, which forces EVERY member
# self-service request to "Pending Approval". Do not delete them without also
# fixing the template -- see issue #356.
ADJUSTMENT_REASON_REQUIRED = 1
REQUIRE_APPROVAL_FOR_INCREASES = 0
REQUIRE_APPROVAL_FOR_DECREASES = 1


def get_fee_adjustment_settings():
    """Get fee adjustment settings from Verenigingen Settings"""
    policy = {
        "require_approval_for_increases": REQUIRE_APPROVAL_FOR_INCREASES,
        "require_approval_for_decreases": REQUIRE_APPROVAL_FOR_DECREASES,
        "adjustment_reason_required": ADJUSTMENT_REASON_REQUIRED,
    }
    try:
        settings = frappe.get_single("Verenigingen Settings")
        # Read directly, no getattr default: this is a real Check field now, and a
        # getattr fallback here is precisely what silently swallowed an
        # administrator's "off" before. Measured on a Single whose tabSingles row
        # predates the field (absent row and stored NULL both tested): the doctype
        # default 1 is applied, while an explicit stored 0 survives -- so an
        # upgraded site stays enabled and the kill switch still works.
        return {
            "enable_member_fee_adjustment": settings.enable_member_fee_adjustment,
            "max_adjustments_per_year": getattr(settings, "max_fee_adjustments_per_year", 2),
            **policy,
        }
    except Exception:
        # Verenigingen Settings is unreadable; fall back to the permissive
        # defaults so the portal degrades to its documented behaviour.
        return {
            "enable_member_fee_adjustment": 1,
            "max_adjustments_per_year": 2,
            **policy,
        }


def can_member_adjust_fee(member, settings):
    """Check if member can adjust their fee"""
    if not settings.get("enable_member_fee_adjustment"):
        return False, _("Fee adjustment is not enabled")

    # Check how many adjustments in the past 365 days (not just this calendar year)
    date_365_days_ago = frappe.utils.add_days(today(), -365)
    adjustments_past_year = frappe.db.count(
        "Contribution Amendment Request",
        filters={
            "member": member.name,
            "amendment_type": "Fee Change",
            "creation": [">=", date_365_days_ago],
            "requested_by_member": 1,
        },
    )

    # Get max adjustments from settings
    max_adjustments = settings.get("max_adjustments_per_year", 2)
    if adjustments_past_year >= max_adjustments:
        return False, _(
            "You have reached the maximum number of fee adjustments ({0}) in the past 365 days"
        ).format(max_adjustments)

    return True, ""


@frappe.whitelist()
@self_service_api(operation_type=OperationType.FINANCIAL, implicit_allowed=True)
def submit_fee_adjustment_request(new_amount, reason="", effective_date=None):
    """Submit a fee adjustment request from member portal.

    Self-service: member is derived from session via get_current_user_member_name().
    Auth tier is LOW (any authenticated user); ownership is implicit (the
    function only ever operates on the caller's own member record).
    """
    # Get member using standardized utility
    member = get_current_user_member_name()
    if not member:
        frappe.throw(_("No member record found"))

    member_doc = frappe.get_doc("Member", member)

    # Validate amount
    new_amount = flt(new_amount)
    if new_amount <= 0:
        frappe.throw(_("Amount must be greater than 0"))

    # Get membership and minimum fee
    membership = frappe.db.get_value(
        "Membership", {"member": member, "status": "Active", "docstatus": 1}, ["name", "membership_type"]
    )

    if not membership:
        frappe.throw(_("No active membership found"))

    membership_type = frappe.get_doc("Membership Type", membership[1])
    minimum_fee = get_minimum_fee(member_doc, membership_type)

    # Get maximum fee multiplier from settings
    verenigingen_settings = frappe.get_single("Verenigingen Settings")
    maximum_fee_multiplier = getattr(verenigingen_settings, "maximum_fee_multiplier", 10)
    # Use minimum fee as base for calculating maximum (more logical than template suggested amount)
    maximum_fee = minimum_fee * maximum_fee_multiplier

    if new_amount < minimum_fee:
        frappe.throw(
            _("Amount cannot be less than minimum fee of {0}").format(
                frappe.format_value(minimum_fee, {"fieldtype": "Currency"})
            )
        )

    if new_amount > maximum_fee:
        frappe.throw(
            _(
                "Amount cannot be more than maximum fee of {0} (for higher amounts, please contact us directly)"
            ).format(frappe.format_value(maximum_fee, {"fieldtype": "Currency"}))
        )

    # Check if member can adjust fee
    settings = get_fee_adjustment_settings()
    can_adjust, error_msg = can_member_adjust_fee(member_doc, settings)

    if not can_adjust:
        frappe.throw(error_msg)

    # Get current fee. Call the fee-calculation service directly rather than the
    # member_doc.get_current_membership_fee() method: that method is a whitelisted
    # endpoint guarded by @standard_api (MEDIUM), and a plain member (LOW) calling
    # it from inside this already-authorized self-service flow would be denied.
    from verenigingen.services.member.financial.member_fee_calculation_service import (
        get_member_fee_calculation_service,
    )

    current_fee = get_member_fee_calculation_service().get_current_membership_fee(member_doc)
    # Fallback to template suggested amount if no current fee
    template = load_template_for_membership_type(membership_type)
    current_amount = current_fee.get("amount", template.suggested_amount or 0)

    # Validate amount is different and reasonable
    if abs(new_amount - current_amount) < 0.01:
        # Return a proper API response instead of redirect
        return {
            "success": False,
            "message": _("The requested amount ({0}) is the same as your current membership fee.").format(
                frappe.utils.fmt_money(new_amount, currency="EUR")
            ),
            "no_change": True,
        }

    # The amendment's before_insert method will determine if approval is needed
    # based on the settings and business rules

    # Validate reason if required
    if settings.get("adjustment_reason_required") and not reason.strip():
        frappe.throw(_("Please provide a reason for the fee adjustment"))

    # Parse and validate effective date
    if effective_date:
        effective_date = getdate(effective_date)
        if effective_date < getdate(today()):
            frappe.throw(_("Effective date cannot be in the past"))
    else:
        effective_date = getdate(today())

    # Get current active membership
    current_membership = frappe.db.get_value(
        "Membership", {"member": member, "status": "Active", "docstatus": 1}
    )

    if not current_membership:
        frappe.throw(_("No active membership found. Cannot process fee adjustment."))

    # Create amendment request
    amendment = frappe.get_doc(
        {
            "doctype": "Contribution Amendment Request",
            "member": member,
            "membership": current_membership,
            "amendment_type": "Fee Change",
            "current_amount": current_amount,
            "requested_amount": new_amount,
            "reason": reason,
            # Status will be set by the amendment's before_insert method
            "requested_by_member": 1,
            "effective_date": effective_date,
        }
    )

    try:
        # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
        result = secure_document_operation(
            operation="insert",
            doc=amendment,
            justification=f"Member {member} self-service fee adjustment request from €{current_amount} to €{new_amount} - financial member portal functionality",
            required_permissions=["Contribution Amendment Request:create"],
        )

        if not result.success:
            frappe.log_error(
                f"Failed to create fee adjustment amendment: {'; '.join(result.errors)}",
                "Fee Adjustment Security",
            )
            return {
                "success": False,
                "message": _("Unable to process your request: Permission denied"),
                "permission_error": True,
            }

        amendment = frappe.get_doc("Contribution Amendment Request", result.doc_name)

        # If effective date is today and amendment is approved, apply it immediately
        if effective_date == getdate(today()) and amendment.status == "Approved":
            try:
                with server_context(AMENDMENT_FORCE_APPLY):
                    apply_result = amendment.apply_amendment()
                if apply_result.get("status") == "success":
                    amendment.reload()  # Reload to get updated status
            except NON_RESUMABLE_DB_ERRORS:
                raise  # the rate can be written already: only the end of the transaction undoes it
            except Exception as e:
                reraise_if_job_timeout(e)
                if not frappe.db.exists(amendment.doctype, amendment.name):
                    # A deadlock deeper down: the server dropped the whole transaction, this request too.
                    frappe.db.rollback()  # what was still written after that
                    frappe.throw(_("Your request was not saved. Please try again"))
                # Use shorter title to avoid truncation issues
                error_msg = str(e)
                if len(error_msg) > 100:
                    error_msg = error_msg[:100] + "..."
                frappe.log_error(
                    f"Amendment {amendment.name}: {error_msg}",
                    "Amendment Apply Error",
                )
                # Continue - the amendment is still created and can be applied later

    except frappe.ValidationError as e:
        # Handle validation errors more gracefully
        error_msg = str(e)
        if "same as current amount" in error_msg:
            return {
                "success": False,
                "message": _("No changes were made as the requested amount is the same as your current fee."),
                "no_change": True,
            }
        else:
            return {
                "success": False,
                "message": _("Unable to process your request: {0}").format(error_msg),
                "validation_error": True,
            }
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        # Handle unexpected errors
        frappe.log_error(f"Error creating fee adjustment amendment: {str(e)}", "Fee Adjustment Error")
        frappe.throw(_("An unexpected error occurred. Please try again or contact support."))

    # Return response based on the amendment's actual status
    if amendment.status == "Applied":
        message = _("Your fee adjustment has been applied immediately and is now active")
        needs_approval = False
    elif amendment.status == "Approved" or amendment.status == "Auto-Approved":
        if effective_date == getdate(today()):
            message = _("Your fee adjustment has been approved and will be applied automatically")
        else:
            message = _("Your fee adjustment has been approved and will take effect on {0}").format(
                frappe.utils.formatdate(amendment.effective_date)
            )
        needs_approval = False
    elif amendment.status == "Pending Approval":
        if effective_date == getdate(today()):
            message = _(
                "Your fee adjustment request has been submitted for approval. It will be applied immediately once approved."
            )
        else:
            message = _(
                "Your fee adjustment request has been submitted for approval and will take effect on {0}"
            ).format(frappe.utils.formatdate(amendment.effective_date))
        needs_approval = True
    else:
        # Unexpected status
        message = _("Your fee adjustment request has been submitted")
        needs_approval = True

    return {
        "success": True,
        "message": message,
        "amendment_id": amendment.name,
        "needs_approval": needs_approval,
        "status": amendment.status,
    }


def create_new_dues_schedule(member, new_amount, reason):
    """DEPRECATED: Direct dues schedule creation is no longer allowed.

    All fee adjustments must go through the Contribution Amendment Request workflow.
    This function is kept for backward compatibility but should not be used.
    """
    frappe.throw(
        _(
            "Direct dues schedule creation is no longer allowed. "
            "Please use the Contribution Amendment Request workflow instead."
        )
    )


@frappe.whitelist()
@self_service_api(operation_type=OperationType.MEMBER_DATA, implicit_allowed=True)
def get_fee_calculation_info():
    """Get fee calculation information for member"""
    # Get member using standardized utility
    member = get_current_user_member_name()
    if not member:
        frappe.throw(_("No member record found"))

    member_doc = frappe.get_doc("Member", member)

    # Get membership type
    membership = frappe.db.get_value(
        "Membership",
        {"member": member, "status": "Active", "docstatus": 1},
        ["name", "membership_type"],
        as_dict=True,
    )

    if not membership:
        frappe.throw(_("No active membership found"))

    membership_type = frappe.get_doc("Membership Type", membership.membership_type)

    # Calculate fees using new priority system
    template = load_template_for_membership_type(membership_type)

    # Get standard fee with proper fallback chain
    standard_fee = (
        template.dues_rate
        or template.suggested_amount
        or membership_type.minimum_amount
        or DEFAULT_STANDARD_FEE
    )

    # Ensure standard_fee is never None/empty for template rendering
    standard_fee = float(standard_fee) if standard_fee else DEFAULT_STANDARD_FEE
    minimum_fee = get_minimum_fee(member_doc, membership_type)
    current_fee = get_effective_fee_for_member(member_doc, membership)

    # Get historical fee information
    fee_history = get_member_fee_history(member)

    return {
        "standard_fee": standard_fee,
        "minimum_fee": minimum_fee,
        "current_fee": current_fee.get("amount", standard_fee),
        "current_source": current_fee.get("source", "membership_type"),
        "current_reason": current_fee.get("reason", "Standard membership fee"),
        "membership_type": membership_type.membership_type_name,
        "fee_history": fee_history,
        "active_dues_schedule": current_fee.get("schedule_name"),
    }


def get_member_fee_history(member_name):
    """Get historical fee information for a member"""
    try:
        # Get all dues schedules for the member (active and historical)
        dues_schedules = frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member_name},
            fields=[
                "name",
                "dues_rate",
                "contribution_mode",
                "status",
                "next_invoice_date",
                "custom_amount_reason",
                "creation",
            ],
            order_by="creation desc",
        )

        # Get amendment requests
        amendment_requests = frappe.get_all(
            "Contribution Amendment Request",
            filters={"member": member_name, "amendment_type": "Fee Change"},
            fields=[
                "name",
                "current_amount",
                "requested_amount",
                "status",
                "requested_date",
                "reason",
                "applied_date",
            ],
            order_by="requested_date desc",
        )

        # Combine and format history
        history = []

        # Add dues schedules
        for schedule in dues_schedules:
            history.append(
                {
                    "date": schedule.creation,  # effective_date field doesn't exist
                    "type": "Dues Schedule",
                    "amount": schedule.dues_rate,
                    "status": schedule.status,
                    "reason": schedule.custom_amount_reason or f"{schedule.contribution_mode} contribution",
                    "source": "dues_schedule",
                    "reference": schedule.name,
                }
            )

        # Add amendment requests
        for request in amendment_requests:
            history.append(
                {
                    "date": request.applied_date or request.requested_date,
                    "type": "Amendment Request",
                    "amount": request.requested_amount,
                    "status": request.status,
                    "reason": request.reason,
                    "source": "amendment_request",
                    "reference": request.name,
                    "previous_amount": request.current_amount,
                }
            )

        # Sort by date descending. Entries mix Date (amendment requested_date)
        # and Datetime (schedule creation) values; normalize to datetime so the
        # comparison never raises (a mismatch previously bubbled up to the
        # except below and silently returned an empty history).
        def _sort_key(entry):
            value = entry.get("date")
            return get_datetime(value) if value else get_datetime("1900-01-01")

        history.sort(key=_sort_key, reverse=True)

        return history[:10]  # Return last 10 entries

    except Exception as e:
        frappe.log_error(f"Error getting fee history for {member_name}: {str(e)}", "Fee History Error")
        return []


@frappe.whitelist()
@self_service_api(operation_type=OperationType.MEMBER_DATA, implicit_allowed=True)
def get_available_membership_types():
    """Get available membership types for the member to switch to"""
    # Get member using standardized utility
    member = get_current_user_member_name()
    if not member:
        frappe.throw(_("No member record found"))

    # Get current membership
    membership = frappe.db.get_value(
        "Membership",
        {"member": member, "status": "Active", "docstatus": 1},
        ["membership_type"],
        as_dict=True,
    )

    if not membership:
        frappe.throw(_("No active membership found"))

    # Get all active membership types with their suggested fees from templates
    membership_types_raw = frappe.get_all(
        "Membership Type",
        filters={"is_active": 1},
        fields=["name", "membership_type_name", "minimum_amount", "description", "dues_schedule_template"],
        order_by="minimum_amount",
    )

    # Enhance with template fee information
    membership_types = []
    for mt in membership_types_raw:
        # Get the suggested amount from the dues schedule template
        suggested_amount = mt.minimum_amount  # Fallback to minimum
        usual = usual_period(mt.name)

        if mt.dues_schedule_template:
            template_amount = frappe.db.get_value(
                "Membership Dues Schedule", mt.dues_schedule_template, "suggested_amount"
            )
            if template_amount:
                suggested_amount = template_amount

        membership_types.append(
            {
                "name": mt.name,
                "membership_type_name": mt.membership_type_name,
                "description": mt.description,
                "minimum_amount": mt.minimum_amount,
                "amount": suggested_amount,  # This is what the JavaScript expects
                "suggested_amount": suggested_amount,
                "per": per_period(usual) if usual else "",
                # Asked if the member is billed at another frequency now (#4933)
                "frequencies": choice_options(frequency_choices(member, mt.name)),
            }
        )

    return {"membership_types": membership_types, "current_type": membership.membership_type}


@frappe.whitelist()
@self_service_api(operation_type=OperationType.FINANCIAL, implicit_allowed=True)
def submit_membership_type_change_request(
    new_membership_type, reason="", effective_date=None, requested_amount=None, billing_frequency=None
):
    """Submit a membership type change request from member portal.

    Note: effective_date parameter is ignored - type changes always take effect
    at the end of the current billing period (next_invoice_date on dues schedule).

    billing_frequency: how often the amount is billed; required if the new type is normally billed at
    another frequency than the member is now, and then one of these two (#4933).

    Self-service: member is derived from session via get_current_user_member_name().
    Auth tier is LOW (any authenticated user); ownership is implicit (the
    function only ever operates on the caller's own member record).
    """
    # Get member using standardized utility
    member = get_current_user_member_name()
    if not member:
        frappe.throw(_("No member record found"))

    member_doc = frappe.get_doc("Member", member)

    # Get current membership
    membership = frappe.db.get_value(
        "Membership",
        {"member": member, "status": "Active", "docstatus": 1},
        ["name", "membership_type"],
        as_dict=True,
    )

    if not membership:
        frappe.throw(_("No active membership found"))

    # Validate new membership type
    if not frappe.db.exists("Membership Type", new_membership_type):
        frappe.throw(_("Invalid membership type selected"))

    # Check if it's actually a change
    if membership.membership_type == new_membership_type:
        frappe.throw(_("You are already on this membership type"))

    # Validate reason
    if not reason.strip():
        frappe.throw(_("Please provide a reason for the membership type change"))

    # Auto-calculate effective date from dues schedule (end of current billing period)
    effective_date = _calculate_type_change_effective_date(member)

    # Check if there's already a pending membership type change request
    pending_request = frappe.db.exists(
        "Contribution Amendment Request",
        {
            "member": member,
            "amendment_type": "Membership Type Change",
            "status": ["in", ["Draft", "Pending Approval"]],
        },
    )

    if pending_request:
        frappe.throw(_("You already have a pending membership type change request"))

    # Get new membership type details
    new_type_doc = frappe.get_doc("Membership Type", new_membership_type)
    old_type_doc = frappe.get_doc("Membership Type", membership.membership_type)

    # Determine the requested amount
    # If member provided a custom amount, validate it's at least the minimum
    if requested_amount:
        requested_amount = flt(requested_amount)
        if requested_amount < new_type_doc.minimum_amount:
            frappe.throw(
                _("Requested amount (€{0}) cannot be less than the minimum rate (€{1}) for {2}").format(
                    requested_amount, new_type_doc.minimum_amount, new_type_doc.membership_type_name
                )
            )
    else:
        # Use the minimum amount if no custom amount provided
        requested_amount = new_type_doc.minimum_amount

    options = choice_options(frequency_choices(member, new_membership_type))
    if options and billing_frequency not in [option["value"] for option in options]:
        frappe.throw(
            _("Please choose how often you want to pay {0}: {1}").format(
                frappe.utils.fmt_money(requested_amount, currency="EUR"),
                " / ".join(option["label"] for option in options),
            )
        )
    # "Custom" cannot be stored; empty keeps the frequency that the member has
    replacement_frequency = billing_frequency if options and billing_frequency != "Custom" else None

    # Create amendment request
    amendment = frappe.get_doc(
        {
            "doctype": "Contribution Amendment Request",
            "member": member,
            "membership": membership.name,
            "amendment_type": "Membership Type Change",
            "current_membership_type": membership.membership_type,
            "requested_membership_type": new_membership_type,
            "replacement_billing_frequency": replacement_frequency,
            "current_amount": old_type_doc.minimum_amount,
            "requested_amount": requested_amount,
            "reason": reason,
            "status": "Pending Approval",  # All membership type changes require approval
            "requested_by_member": 1,
            "effective_date": effective_date,
        }
    )

    try:
        # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
        result = secure_document_operation(
            operation="insert",
            doc=amendment,
            justification=f"Member {member} membership type change request from {membership.membership_type} to {new_membership_type} - member portal functionality",
            required_permissions=["Contribution Amendment Request:create"],
        )

        if not result.success:
            frappe.log_error(
                f"Failed to create membership type change amendment: {'; '.join(result.errors)}",
                "Membership Type Change Security",
            )
            return {
                "success": False,
                "message": _("Unable to process your request: Permission denied"),
                "permission_error": True,
            }

        amendment = frappe.get_doc("Contribution Amendment Request", result.doc_name)

        # Send notification to membership committee
        send_membership_type_change_notification(member_doc, old_type_doc, new_type_doc, reason, amendment)

        # Create message with effective date information
        if effective_date == getdate(today()):
            message = _(
                "Your membership type change request has been submitted for approval and will be applied immediately once approved"
            )
        else:
            message = _(
                "Your membership type change request has been submitted for approval and will take effect on {0}"
            ).format(frappe.utils.formatdate(effective_date))

        return {
            "success": True,
            "message": message,
            "amendment_id": amendment.name,
            "effective_date": frappe.utils.formatdate(effective_date),
        }

    except Exception as e:
        frappe.log_error(
            f"Error creating membership type change request: {str(e)}", "Membership Type Change Error"
        )
        frappe.throw(_("Error creating membership type change request: {0}").format(str(e)))


def send_membership_type_change_notification(member, old_type, new_type, reason, amendment):
    """Send notification about membership type change request"""
    from frappe.utils import escape_html

    from verenigingen.utils.notification_helpers import (
        create_system_notification,
        get_notification_recipients,
    )

    try:
        # Get notification recipients (membership committee + chapter admins)
        recipients = get_notification_recipients(
            "membership_committee_email",
            default_roles=list(Roles.ADMIN_PAIR),
        )

        # Also notify chapter administrators
        if hasattr(member, "chapter") and member.chapter:
            chapter_doc = frappe.get_doc("Chapter", member.chapter)
            for board_member in chapter_doc.board_members:
                if board_member.is_active and board_member.chapter_role in ["Chapter Head", "Secretary"]:
                    if board_member.email:
                        recipients.append(board_member.email)

        if recipients:
            # Escape user-controlled data to prevent XSS
            safe_full_name = escape_html(member.full_name or "")
            safe_member_name = escape_html(member.name or "")
            safe_old_type = escape_html(old_type.membership_type_name or "")
            safe_new_type = escape_html(new_type.membership_type_name or "")
            safe_reason = escape_html(reason or "")
            billing = amendment_billing(amendment)
            billed = escape_html(billing["billed"]) if billing else "-"

            message = f"""
                <h3>Membership Type Change Request</h3>
                <p><strong>Member:</strong> {safe_full_name} ({safe_member_name})</p>
                <p><strong>Current Type:</strong> {safe_old_type} (€{old_type.minimum_amount:.2f})</p>
                <p><strong>Requested Type:</strong> {safe_new_type} (€{new_type.minimum_amount:.2f})</p>
                <p><strong>Will be billed:</strong> {billed}</p>
                <p><strong>Reason:</strong> {safe_reason}</p>
                <p><strong>Submitted:</strong> {frappe.utils.now_datetime()}</p>
                <br>
                <p>Please review this request in the system.</p>
                """

            create_system_notification(
                recipients=list(set(recipients)),  # Remove duplicates
                subject=f"Membership Type Change Request - {safe_full_name}",
                message=message,
                notification_type="Alert",
                document_type="Member",
                document_name=member.name,
            )

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.log_error(f"Error sending membership type change notification: {str(e)}", "Notification Error")
