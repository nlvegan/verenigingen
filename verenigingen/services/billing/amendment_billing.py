# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""How much and how often a contribution amendment will bill (#4933).

An amendment without a frequency keeps the one the member has (#1937). If its type is normally billed at
another one, the person who makes the amendment has to say which one is meant: the amount alone does not.
"""

import frappe
from frappe import _
from frappe.utils import flt, fmt_money

from verenigingen.repositories.dues_schedule_repository import DuesScheduleRepository
from verenigingen.services.billing.agreed_dues import template_terms
from verenigingen.services.billing.billing_period_calculator import BILLING_PERIOD_TO_FREQUENCY


def per_period(period):
    """ "per month" for a billing period (agreed_dues.billing_period)."""
    frequency, number, unit = period
    if frequency == "Custom" and number:
        return _("every {0} {1}").format(number, _((unit or "").lower()))
    labels = {
        "Daily": _("per day"),
        "Weekly": _("per week"),
        "Monthly": _("per month"),
        "Quarterly": _("per quarter"),
        "Semi-Annual": _("every 6 months"),
        "Annual": _("per year"),
        "Lifetime": _("once"),
    }
    return labels.get(frequency) or _(frequency)


def present_period(member):
    """What the member is billed on now, on the schedule that an amendment changes; None without one."""
    schedule = DuesScheduleRepository().get_active_or_paused_schedule(member, fields=["name"])
    return template_terms(schedule.name)[0] if schedule else None


def usual_period(membership_type):
    """What the type is normally billed on: its template, else its billing period. None if it says neither.

    A schedule has no frequency for a lifetime type, so there the template says nothing about it.
    """
    template, period = frappe.db.get_value(
        "Membership Type", membership_type, ["dues_schedule_template", "billing_period"]
    )
    if template and period != "Lifetime":
        return template_terms(template)[0]
    return (BILLING_PERIOD_TO_FREQUENCY.get(period, period), None, None) if period else None


def _period_of_first_schedule(membership_type):
    """What a member without a schedule gets: the template's, also for a lifetime type."""
    template = frappe.db.get_value("Membership Type", membership_type, "dues_schedule_template")
    return template_terms(template)[0] if template else usual_period(membership_type)


def frequency_choices(member, membership_type):
    """(present, usual) billing period if they differ, else None: then there is nothing to choose."""
    present, usual = present_period(member), usual_period(membership_type)
    return (present, usual) if present and usual and present != usual else None


def _can_be_filled_in(period):
    meta = frappe.get_meta("Contribution Amendment Request")
    return period[0] in meta.get_options("replacement_billing_frequency").split("\n")


def choice_options(choices):
    """What can be picked. A present "Custom" can: that leaves the field empty, which keeps it."""
    if not choices:
        return []
    present, usual = choices
    periods = [present, usual] if _can_be_filled_in(usual) else [present]
    return [{"value": period[0], "label": per_period(period)} for period in periods]


def frequency_to_keep(request):
    """The frequency that an approved request without one bills, to write into it; None if it cannot be."""
    if not changes_type(request):
        return None
    present = present_period(request.member)
    return present[0] if present and _can_be_filled_in(present) else None


def changes_type(request):
    """An amendment that replaces the schedule or its type. Only there a frequency can be asked."""
    return bool(request.requested_membership_type) and (
        request.amendment_type == "Membership Type Change"
        or (
            request.amendment_type == "Fee Change"
            and request.requested_membership_type != request.current_membership_type
        )
    )


def amendment_billing(request):
    """What the form shows and asks, as plain values; None if the amendment says nothing about an amount."""
    if request.amendment_type not in ("Fee Change", "Membership Type Change") or not request.member:
        return None
    new_type = request.requested_membership_type if changes_type(request) else None
    amount = request.requested_amount
    if new_type and not amount:  # as the approval service does
        amount = frappe.db.get_value("Membership Type", new_type, "minimum_amount")
    if not amount:
        return None
    amount = fmt_money(flt(amount), currency="EUR")

    chosen = new_type and request.replacement_billing_frequency
    period = (chosen, None, None) if chosen else present_period(request.member)
    if not period:
        period = _period_of_first_schedule(new_type or request.current_membership_type)
    choices = frequency_choices(request.member, new_type) if new_type else None
    usual = usual_period(new_type) if new_type else None
    return {
        "amount": amount,
        "billed": f"{amount} {per_period(period)}" if period else amount,
        "type": new_type,
        "present": per_period(choices[0]) if choices else None,
        "usual": per_period(usual) if usual else None,
        "ask": bool(choices) and not chosen,
        "unusual": bool(usual and period != usual),  # not what the type normally has
        "options": choice_options(choices),
        "must_choose": bool(choices) and not chosen and _can_be_filled_in(choices[0]),
    }


def require_frequency(request):
    """Refuse if nobody said how often the amount of the new type is billed.

    A Custom frequency cannot be filled in, so a member who has one is not refused; the form still asks.
    """
    billing = amendment_billing(request)
    if billing and billing["must_choose"]:
        frappe.throw(
            _(
                "{0} is normally billed {1}, but this member is billed {2} now. Choose in Replacement Billing "
                "Frequency how often {3} is billed, also if it stays {2}."
            ).format(billing["type"], billing["usual"], billing["present"], billing["amount"])
        )
