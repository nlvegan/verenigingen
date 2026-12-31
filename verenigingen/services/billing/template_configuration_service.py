# Copyright (c) 2025, Frappe Technologies and contributors
# For license information, please see license.txt

"""
TemplateConfigurationService - Template value loading and validation

This service handles retrieving configuration values from dues schedule templates
and membership types with comprehensive validation.

Extracted from membership_dues_schedule.py:
- get_template_values() - Lines 39-126 (87 LOC)

Architecture:
- StatelessService base class with unified logging and metrics
- Template value resolution with fallback logic
- Circular reference handling for self-referencing templates
- Minimum amount enforcement from membership types

Business Logic:
- Template value retrieval: minimum_amount, suggested_amount, billing_frequency, invoice_days_before
- Membership type minimum enforcement
- Calculator mode validation (requires suggested_amount)
- Template-to-membership-type consistency checks

Dependencies:
- frappe.model.document for template and membership type loading
- Configuration validation with clear error messages
"""

from typing import TYPE_CHECKING, Any, Dict, Optional

import frappe
from frappe.utils import flt

from verenigingen.services.infrastructure.base_service import StatelessService

if TYPE_CHECKING:
    from frappe.model.document import Document


def load_template_for_membership_type(
    membership_type,
    required: bool = True,
) -> Optional["Document"]:
    """Load the dues schedule template for a membership type.

    Centralizes the check+load pattern used across many locations.

    Args:
        membership_type: Membership Type name (str) or document.
        required: If True (default), throws when no template assigned.
                  If False, returns None.

    Returns:
        Membership Dues Schedule template document, or None if not required
        and no template is assigned.
    """
    if isinstance(membership_type, str):
        membership_type = frappe.get_doc("Membership Type", membership_type)

    if not membership_type.dues_schedule_template:
        if required:
            frappe.throw(
                f"Membership Type '{membership_type.name}' has no dues schedule template assigned. "
                f"Please configure a template in the Membership Type settings."
            )
        return None

    return frappe.get_doc("Membership Dues Schedule", membership_type.dues_schedule_template)


def zero_dues_allowed(membership_type, template_reference=None) -> bool:
    """Whether a dues rate of exactly 0 is allowed under a minimum above 0 (#4728).

    True when the Membership Type ticks "Allow dues of €0", or the dues schedule template does: the one the
    schedule was made from when that template belongs to the SAME membership type, else the type's default
    template. Only the type and a TEMPLATE are read, never the member's own schedule, and never a template
    of another type.
    """
    if not membership_type:
        return False
    type_tick, default_template = frappe.db.get_value(
        "Membership Type", membership_type, ["allow_zero_dues", "dues_schedule_template"]
    ) or (0, None)
    if type_tick:
        return True
    template = default_template
    if template_reference and _is_template_of(template_reference, membership_type):
        template = template_reference
    return bool(template) and bool(
        frappe.db.get_value(
            "Membership Dues Schedule", {"name": template, "is_template": 1}, "allow_zero_dues"
        )
    )


def _is_template_of(template, membership_type) -> bool:
    return bool(
        frappe.db.exists(
            "Membership Dues Schedule",
            {"name": template, "is_template": 1, "membership_type": membership_type},
        )
    )


def rate_is_below_minimum(schedule_doc, minimum) -> bool:
    """True when the schedule's rate is under ``minimum`` and not an allowed 0.

    A missing rate (None) is never an allowed 0. An existing schedule that is already free keeps saving
    while its rate and membership type stay as stored, so un-ticking later does not break termination,
    pausing or the scheduler; newly setting 0, or moving a free schedule to another type, needs the tick.
    """
    if schedule_doc.dues_rate is None:
        return True
    rate = flt(schedule_doc.dues_rate)
    if rate >= flt(minimum):
        return False
    if rate != 0:
        return True
    return not (
        _stays_free(schedule_doc)
        or zero_dues_allowed(schedule_doc.membership_type, schedule_doc.get("template_reference"))
    )


def _stays_free(schedule_doc) -> bool:
    """The stored row already has a rate of 0 and the same membership type as this save."""
    is_new = getattr(schedule_doc, "is_new", None)
    if not callable(is_new) or is_new() or not schedule_doc.name:
        return False
    stored = frappe.db.get_value(
        "Membership Dues Schedule", schedule_doc.name, ["dues_rate", "membership_type"], as_dict=True
    )
    return (
        bool(stored) and flt(stored.dues_rate) == 0 and stored.membership_type == schedule_doc.membership_type
    )


class TemplateConfigurationService(StatelessService):
    """
    Service for managing dues schedule template configuration.

    This service handles:
    - Retrieving configuration values from templates
    - Validating template configuration
    - Enforcing membership type minimums
    - Handling self-referencing templates
    """

    def __init__(self):
        super().__init__(service_name="TemplateConfigurationService")

    def get_template_values(
        self,
        schedule_doc: "Document",
        membership_type: str,
        is_template: bool = False,
        skip_validation: bool = False,
    ) -> Dict[str, Any]:
        """
        Get billing and contribution values from template if available.

        Retrieves configuration from the dues schedule template assigned to the
        membership type, with comprehensive validation and fallback logic.

        Args:
            schedule_doc: The schedule document (for self-reference detection)
            membership_type: Name of the membership type
            is_template: Whether this schedule is itself a template
            skip_validation: Skip template validation (for updates)

        Returns:
            Dict with keys:
                - minimum_amount (float): Minimum contribution amount
                - suggested_amount (float): Suggested/default amount
                - billing_frequency (str): Billing frequency
                - invoice_days_before (int): Days before period to invoice

        Raises:
            frappe.ValidationError: If template not found, not configured, or invalid

        Example:
            >>> service = TemplateConfigurationService()
            >>> values = service.get_template_values(
            ...     schedule_doc=schedule,
            ...     membership_type="Standard",
            ...     is_template=False
            ... )
            >>> print(values["minimum_amount"])  # 15.0
        """
        if not membership_type:
            return {
                "minimum_amount": 0,
                "suggested_amount": 0,
                "billing_frequency": "Annual",
                "invoice_days_before": 30,
            }

        membership_type_doc = frappe.get_doc("Membership Type", membership_type)
        values = {
            "minimum_amount": 0,
            "suggested_amount": 0,
            "billing_frequency": "Annual",
            "invoice_days_before": 30,
        }

        # Special case: if this template is calling get_template_values() on itself during validation,
        # use the current unsaved values instead of loading from database
        if (
            is_template
            and hasattr(schedule_doc, "name")
            and schedule_doc.name == membership_type_doc.dues_schedule_template
        ):
            template = schedule_doc
        else:
            # Use centralized helper — returns None if no template assigned
            template = load_template_for_membership_type(membership_type_doc, required=False)

        if not template:
            return values

        # Calculate membership type minimum first to use as fallback
        membership_type_minimum = (
            membership_type_doc.minimum_amount if membership_type_doc.minimum_amount is not None else 0
        )

        # Note: suggested_amount is optional for Income-Based mode.
        # Members declare their own dues_rate based on income; the template's
        # suggested_amount is only a reference point for multiplier calculations.

        values.update(
            {
                "minimum_amount": (
                    template.minimum_amount
                    if template.minimum_amount is not None
                    else membership_type_minimum
                ),
                "suggested_amount": template.suggested_amount or 0,
                "billing_frequency": template.billing_frequency or "Annual",
                "invoice_days_before": (
                    template.invoice_days_before if template.invoice_days_before is not None else 30
                ),
            }
        )

        # Validate template respects membership type minimum (both required)
        # Skip this validation when updating existing schedules to allow flexible dues rates
        template_minimum = values["minimum_amount"]
        template_suggested = values["suggested_amount"]

        # Use the maximum of template minimum and membership type minimum
        # This ensures compliance even if template is misconfigured
        if not skip_validation:
            if template_minimum < membership_type_minimum:
                self.logger.warning(
                    f"Template minimum amount (€{template_minimum:.2f}) is less than "
                    f"membership type minimum (€{membership_type_minimum:.2f}). "
                    f"Using membership type minimum instead."
                )
                values["minimum_amount"] = membership_type_minimum
                template_minimum = membership_type_minimum

            # Use the same logic as application helpers: dues_rate takes precedence over suggested_amount
            effective_amount = (
                template.dues_rate
                if hasattr(template, "dues_rate") and template.dues_rate
                else template_suggested
            ) or 0
            # Only validate effective amount against minimum if the template has an amount configured.
            # Income-Based templates may have no suggested_amount because members declare their own rate.
            if effective_amount and effective_amount < membership_type_minimum:
                amount_type = (
                    "dues rate"
                    if hasattr(template, "dues_rate") and template.dues_rate
                    else "suggested amount"
                )
                frappe.throw(
                    f"Template {amount_type} (€{effective_amount:.2f}) cannot be less than "
                    f"membership type minimum (€{membership_type_minimum:.2f})"
                )

        return values


def get_template_configuration_service() -> TemplateConfigurationService:
    """Get singleton instance of TemplateConfigurationService"""
    return TemplateConfigurationService()
