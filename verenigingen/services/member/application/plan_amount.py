# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""Which amount an applicant may send for the payment plan they picked on /apply_for_membership (#4961).

The page shows the same minimum (``lowest_amount``) that the server enforces here.
"""

import math

import frappe
from frappe import _
from frappe.utils import flt, fmt_money

from verenigingen.services.billing.template_configuration_service import TemplateConfigurationService

CENT = 0.005
# Nobody may choose less than this part of the plan's own rate (#428)
LOWEST_PART_OF_RATE = 0.5


def lowest_amount(membership_type: str, rate) -> float:
    """The lowest amount for a plan with this rate: half of it, and never less than approval accepts."""
    values = TemplateConfigurationService().get_template_values(
        schedule_doc=frappe._dict(), membership_type=membership_type, skip_validation=True
    )
    type_minimum = frappe.db.get_value("Membership Type", membership_type, "minimum_amount")
    return max(flt(rate) * LOWEST_PART_OF_RATE, flt(values["minimum_amount"]), flt(type_minimum))


def amount_refusal(membership_type: str, dues_schedule, amount) -> str | None:
    """Why this amount cannot be accepted for the plan, in words for the applicant, or None.

    No amount (or 0) is right for a Fixed plan, which has its own amount, and for a Flexible plan that is
    free. Any other plan needs one: approval would bill the standard amount without saying so.
    """
    plan = _applied_plan(membership_type, dues_schedule)
    lowest = lowest_amount(membership_type, plan.rate)
    minimum = fmt_money(lowest, currency=plan.currency or "EUR")
    number = _number(amount)
    if number is None:
        return _("Please enter a valid amount. The minimum amount is {0}.").format(minimum)
    if number == 0:
        if plan.mode == "Fixed" or (plan.mode == "Flexible" and lowest == 0):
            return None
        return _("Please choose an amount for this payment plan. The minimum amount is {0}.").format(minimum)
    if number < lowest - CENT:
        return _("This amount is too low. The minimum amount is {0}.").format(minimum)
    return None


def _number(amount) -> float | None:
    """The amount as a number, 0 when there is none, None when it is something else."""
    if amount is None or amount == "":
        return 0
    try:
        number = float(amount)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _applied_plan(membership_type, dues_schedule) -> frappe._dict:
    """The plan approval will use: the one picked, or the default of the type when that is not one of its
    templates (as MembershipCreationService._resolve_dues_template does)."""
    fields = [
        "contribution_mode",
        "dues_rate",
        "suggested_amount",
        "currency",
        "is_template",
        "membership_type",
    ]
    row = None
    if isinstance(dues_schedule, str) and dues_schedule:
        row = frappe.db.get_value("Membership Dues Schedule", dues_schedule, fields, as_dict=True)
        if row and not (row.is_template and row.membership_type in (membership_type, None, "")):
            row = None
    if not row:
        default = frappe.db.get_value("Membership Type", membership_type, "dues_schedule_template")
        row = default and frappe.db.get_value("Membership Dues Schedule", default, fields, as_dict=True)
    row = row or frappe._dict()
    return frappe._dict(
        mode=row.contribution_mode or "Fixed",
        rate=flt(row.dues_rate) or flt(row.suggested_amount),
        currency=row.currency,
    )
