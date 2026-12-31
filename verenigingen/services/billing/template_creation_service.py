# Copyright (c) 2025, Frappe Technologies and contributors
# For license information, please see license.txt

"""
TemplateCreationService - Membership dues schedule template management

This service handles creation of dues schedules from templates and creation
of default templates for membership types.

Extracted from membership_dues_schedule.py:
- create_from_template() - Lines 1913-2114 (203 LOC)
- create_default_template() - Lines 1878-1910 (35 LOC)

Architecture:
- StatelessService base class with unified logging and metrics
- Template-based instance creation with field copying
- Sophisticated dues rate priority logic
- Member document linking with concurrency handling

Business Logic:
- Template selection from explicit name, membership type, or auto-detection
- Field copying from template to individual schedules
- Dues rate priority: user-selected > CSV import > template defaults
- Default template creation with standard billing configuration

Dependencies:
- frappe.model.document for template and schedule management
- DocumentExistenceValidator for duplicate detection
- schedule_naming_helper for naming conventions
- Member document for linking schedules
"""

from typing import TYPE_CHECKING, Optional

import frappe
from frappe.utils import flt, today

from verenigingen.services.billing.agreed_dues import billing_period, refuse_rate_of_another_period
from verenigingen.services.billing.billing_period_calculator import (
    NOMINAL_PERIOD_DAYS,
    frequency_from_membership_type,
    get_nominal_period_days,
)
from verenigingen.services.infrastructure.base_service import StatelessService
from verenigingen.utils.secure_operations import follow_on_ignore_permissions
from verenigingen.utils.validation_utilities import DocumentExistenceValidator

if TYPE_CHECKING:
    from frappe.model.document import Document


def default_invoice_lead_days(billing_frequency: str) -> int:
    """
    Sensible default for invoice_days_before, scaled to the template's own
    billing cadence instead of a flat 30 days that only happens to fit
    Annual/Quarterly/Semi-Annual templates.

    A 30-day lead time is reasonable ahead of a 365-day Annual period, but
    generating an invoice 30 days before a 7-day Weekly (or 1-day Daily)
    period would fire more than four periods early. The lead time is
    capped at 30 and floored at 1, scaling as roughly a third of the
    nominal period in between.

    Unknown/Custom/missing frequencies keep the historical flat 30-day
    default rather than scaling a period length we don't actually know:
    get_nominal_period_days() falls back to a *Monthly-sized* 30 for those,
    which would otherwise silently shrink this lead time to 10.
    """
    if billing_frequency not in NOMINAL_PERIOD_DAYS:
        return 30
    period_days = get_nominal_period_days(billing_frequency)
    return min(30, max(1, period_days // 3))


def starting_billing_terms(membership_type_doc) -> dict:
    """The billing fields a new template of this Membership Type starts with (#5054).

    They follow the billing period of the type. A type that names none (blank, Lifetime, or Custom
    without its number of months) keeps the default of the field, Annual.
    """
    frequency, number, unit = frequency_from_membership_type(
        membership_type_doc.billing_period, membership_type_doc.billing_period_in_months
    ) or ("Annual", None, None)
    return {
        "billing_frequency": frequency,
        "custom_frequency_number": number,
        "custom_frequency_unit": unit,
        "invoice_days_before": default_invoice_lead_days(frequency),
    }


class TemplateCreationService(StatelessService):
    """
    Service for managing membership dues schedule templates.

    This service handles:
    - Creating individual schedules from templates
    - Creating default templates for membership types
    - Template field copying and configuration
    - Dues rate priority logic
    """

    def __init__(self):
        super().__init__(service_name="TemplateCreationService")

    def create_default_template(self, membership_type: str) -> "Document":
        """
        Create a default template for a membership type.

        Creates a basic template with standard billing configuration and links it
        back to the membership type document.

        Args:
            membership_type: Name of the membership type to create template for

        Returns:
            Created template document

        Raises:
            frappe.ValidationError: If template creation fails

        Template Configuration:
            - Billing Frequency: the billing period of the type, else Annual
            - Contribution Mode: Calculator
            - Minimum Amount: 0
            - Suggested Amount: 15.0
            - Invoice Days Before: fits the frequency (30 for Annual)
            - Billing Day: 1
            - Auto Generate: Yes

        Example:
            >>> service = TemplateCreationService()
            >>> template = service.create_default_template("Standard")
            >>> print(template.schedule_name)  # "Default-Template-Standard"
        """
        try:
            membership_type_doc = frappe.get_doc("Membership Type", membership_type)

            # Create basic template
            template = frappe.new_doc("Membership Dues Schedule")
            template.is_template = 1
            template.schedule_name = f"Default-Template-{membership_type}"
            template.membership_type = membership_type
            template.status = "Active"
            template.update(starting_billing_terms(membership_type_doc))
            template.contribution_mode = "Income-Based"
            template.minimum_amount = 0
            template.suggested_amount = 15.0  # Default template value
            template.billing_day = 1  # Default template billing day
            template.auto_generate = 1

            # Security: follow_on_ignore_permissions() is True only inside authorised_follow_on_steps (caller already permission-checked), else None.
            template.insert(ignore_permissions=follow_on_ignore_permissions())

            # Link back to membership type
            membership_type_doc.dues_schedule_template = template.name
            # Security: follow_on_ignore_permissions() is True only inside authorised_follow_on_steps (caller already permission-checked), else None.
            membership_type_doc.save(ignore_permissions=follow_on_ignore_permissions())

            return template

        except Exception as e:
            self.logger.error(f"Error creating default template for {membership_type}: {str(e)}")
            raise frappe.ValidationError(f"Could not create default template for {membership_type}: {str(e)}")

    def _refuse_blank_amount_under_a_minimum(self, template, rate) -> None:
        """A template with no amount must not give a free membership by omission (#4728).

        With "Allow dues of €0" ticked a schedule of 0 is valid, so a blank template amount would no longer be
        stopped by the minimum. A 0 here is a chosen 0 only on a type whose minimum is already 0.
        """
        if rate:
            return
        minimum = max(
            flt(getattr(template, "minimum_amount", 0)), self._type_minimum(template.membership_type)
        )
        if minimum > 0:
            frappe.throw(
                f"Template {template.name} has no amount, so no schedule is made from it: "
                f"an empty amount is not the same as dues of 0."
            )

    @staticmethod
    def _type_minimum(membership_type) -> float:
        return flt(frappe.db.get_value("Membership Type", membership_type, "minimum_amount"))

    def create_from_template(
        self,
        member_name: str,
        template_name: Optional[str] = None,
        membership_type: Optional[str] = None,
        membership_name: Optional[str] = None,
        custom_amount: Optional[float] = None,
        custom_amount_reason: Optional[str] = None,
        custom_amount_approved: int = 0,
        agreed_rate: Optional[float] = None,
    ) -> str:
        """
        Create an individual dues schedule from a template.

        Creates a member-specific dues schedule by copying configuration from a
        template and applying member-specific customizations.

        Args:
            member_name: Name of the member to create schedule for
            template_name: Explicit template name to use (optional)
            membership_type: Membership type to get template from (optional)
            membership_name: Name of membership to link to (optional)
            custom_amount: Custom dues amount for CSV imports (optional)
            custom_amount_reason: Reason for custom amount (optional)
            custom_amount_approved: Whether custom amount is pre-approved (optional)
            agreed_rate: The amount a new application settled, also when it is 0; nothing else is read (#4908)

        Returns:
            Name of the created schedule document

        Raises:
            frappe.ValidationError: If template not found, not a template, or member
                has existing schedule

        Template Selection Logic:
            1. If template_name provided: use that template
            2. If membership_type provided: use dues_schedule_template from type
            3. Otherwise: auto-detect from member's active membership

        Dues Rate Priority:
            1. User-selected rate from application (highest priority)
            2. CSV import custom amount
            3. Template dues_rate or suggested_amount

        Example:
            >>> service = TemplateCreationService()
            >>> schedule_name = service.create_from_template(
            ...     member_name="Member-001",
            ...     membership_type="Standard"
            ... )
            >>> print(schedule_name)  # "Member-001-Standard-001"
        """

        # Determine template to use and get membership info
        membership_id = membership_name
        template = None

        if template_name:
            # Explicit template provided
            template = frappe.get_doc("Membership Dues Schedule", template_name)
            if not template.is_template:
                frappe.throw(f"{template_name} is not a template")

        elif membership_type:
            # Get template from membership type's explicit assignment
            membership_type_doc = frappe.get_doc("Membership Type", membership_type)

            if not membership_type_doc.dues_schedule_template:
                frappe.throw(
                    f"Membership Type '{membership_type}' has no dues schedule template assigned. "
                    f"Please assign a template to the membership type before creating schedules."
                )

            template = frappe.get_doc("Membership Dues Schedule", membership_type_doc.dues_schedule_template)
            if not template.is_template:
                frappe.throw(
                    f"Template '{membership_type_doc.dues_schedule_template}' is not marked as a template"
                )

        else:
            # Auto-detect from member's membership type (fallback)
            active_membership = frappe.db.get_value(
                "Membership",
                {"member": member_name, "status": "Active", "docstatus": 1},
                ["membership_type", "name"],
                as_dict=True,
            )
            if not active_membership:
                frappe.throw(f"Member {member_name} has no active membership")

            membership_type = active_membership.membership_type
            membership_id = active_membership.name

            # Get template from membership type's explicit assignment (NO implicit lookup)
            membership_type_doc = frappe.get_doc("Membership Type", membership_type)

            if not membership_type_doc.dues_schedule_template:
                frappe.throw(
                    f"Membership Type '{membership_type}' has no dues schedule template assigned. "
                    f"Cannot create dues schedule for member {member_name}. "
                    f"Please assign a template to the membership type first."
                )

            template = frappe.get_doc("Membership Dues Schedule", membership_type_doc.dues_schedule_template)
            if not template.is_template:
                frappe.throw(
                    f"Template '{membership_type_doc.dues_schedule_template}' is not marked as a template"
                )

        # Check if member already has a schedule. A Cancelled one is finished (e.g. its
        # membership was cancelled) and must not block the next membership's schedule (#1938).
        existing = DocumentExistenceValidator.check_document_exists(
            "Membership Dues Schedule",
            {"member": member_name, "is_template": 0, "status": ["!=", "Cancelled"]},
        )
        if existing:
            frappe.throw(f"Member {member_name} already has a dues schedule: {existing}")

        # Create new individual schedule
        schedule = frappe.new_doc("Membership Dues Schedule")

        # Copy template fields
        template_fields = [
            "membership_type",
            "billing_frequency",
            "custom_frequency_number",
            "custom_frequency_unit",
            "contribution_mode",
            "default_multiplier",
            "minimum_amount",
            "suggested_amount",
            "invoice_days_before",
            "billing_day",
            "payment_terms_template",
            "auto_generate",
        ]

        for field in template_fields:
            value = getattr(template, field, None)
            if value is not None and value != "":
                setattr(schedule, field, value)

        # Set instance-specific fields
        schedule.is_template = 0
        schedule.member = member_name
        schedule.template_reference = template.name
        schedule.status = "Active"

        # SOPHISTICATED DUES RATE LOGIC: Preserve user's selected amount when available
        member_doc = frappe.get_doc("Member", member_name)
        user_selected_rate = getattr(member_doc, "dues_rate", None) if agreed_rate is None else agreed_rate

        # Check for CSV import custom fee stored on member record
        # This is the primary source for CSV imports (persisted to DB)
        member_csv_custom_fee = getattr(member_doc, "csv_import_custom_fee", None)
        member_csv_custom_fee_reason = getattr(member_doc, "csv_import_custom_fee_reason", None)

        # Use member's stored CSV fee if no custom_amount was passed as parameter
        if not custom_amount and member_csv_custom_fee:
            custom_amount = member_csv_custom_fee
            custom_amount_reason = member_csv_custom_fee_reason or "CSV import"
            self.logger.info(
                f"[DUES SCHEDULE] Using csv_import_custom_fee from member record: €{custom_amount} for {member_name}"
            )

        # Priority 1: User-selected rate from application (MOST AUTHORITATIVE)
        # User's explicit selection represents an active choice and should always win
        if agreed_rate is not None or (user_selected_rate and user_selected_rate > 0):
            # User has selected a specific dues rate during application - preserve it
            # The contribution_mode (Income-Based/Flexible) already implies user selection
            schedule.dues_rate = user_selected_rate
            # Of a member who had a schedule before, this can be the amount of another period (#4903)
            if agreed_rate is None:
                refuse_rate_of_another_period(
                    member_doc,
                    membership_type or template.membership_type,
                    billing_period(schedule),
                    standard_rate=template.dues_rate or template.suggested_amount,
                )

            # Validate user's selection against template minimum
            template_minimum = getattr(template, "minimum_amount", 0)
            if template_minimum and user_selected_rate < template_minimum:
                frappe.throw(
                    f"Selected contribution amount (€{user_selected_rate:.2f}) is less than the minimum required "
                    f"for {template.membership_type} membership (€{template_minimum:.2f}). "
                    f"Please contact support to resolve this discrepancy."
                )
        # Priority 2: CSV import custom amount (from parameter or member record)
        # Historic data from imports, should not override active user choices
        elif custom_amount and custom_amount > 0:
            schedule.dues_rate = custom_amount
            self.logger.info(
                f"[DUES SCHEDULE] Using CSV import custom amount: €{custom_amount:.2f} for member {member_name}"
            )
        # Priority 3: Template fallbacks
        else:
            # No user selection - use template's dues_rate as fallback
            template_dues_rate = getattr(template, "dues_rate", None)
            if template_dues_rate and template_dues_rate > 0:
                schedule.dues_rate = template_dues_rate
            else:
                # Final fallback to suggested_amount if template has no dues_rate
                schedule.dues_rate = getattr(template, "suggested_amount", 0)
                self._refuse_blank_amount_under_a_minimum(template, schedule.dues_rate)

        # CRITICAL: Set the membership field if available
        if membership_id:
            schedule.membership = membership_id

        # Use new naming pattern with sequence numbers
        from verenigingen.utils.schedule_naming_helper import generate_dues_schedule_name

        schedule.schedule_name = generate_dues_schedule_name(member_name, template.membership_type)

        # Set member-specific data
        member = frappe.get_doc("Member", member_name)
        schedule.member_name = member.full_name

        # Set initial billing date based on member anniversary and frequency
        next_billing = schedule.calculate_next_invoice_date()
        if next_billing:
            schedule.next_invoice_date = next_billing
        else:
            schedule.next_invoice_date = today()

        # Insert and return
        # Security: follow_on_ignore_permissions() is True only inside authorised_follow_on_steps (caller already permission-checked), else None.
        schedule.insert(ignore_permissions=follow_on_ignore_permissions())

        # Link schedule back to member.  Use db.set_value to avoid
        # TimestampMismatchError — after_insert hooks and the caller's
        # consolidated save will also touch this member record.
        frappe.db.set_value(
            "Member",
            member_name,
            {
                "current_dues_schedule": schedule.name,
                "dues_rate": schedule.dues_rate,
            },
            update_modified=False,
        )

        return schedule.name


def get_template_creation_service() -> TemplateCreationService:
    """Get singleton instance of TemplateCreationService"""
    return TemplateCreationService()
