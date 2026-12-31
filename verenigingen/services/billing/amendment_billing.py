# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""How much and how often a contribution amendment will bill (#4933).

An amendment without a frequency keeps the one the member has (#1937). If its type is normally billed at
another one, the person who makes the amendment has to say which one is meant: the amount alone does not.

Nothing is guessed. If it is not known how often an amount is billed, or if that changed after the approval,
the amendment is not applied and staff decide.

A change to a Lifetime type ends the dues schedule (#4450). There is nothing to ask then: its amount is not
billed by the amendment.
"""

import frappe
from frappe import _
from frappe.utils import flt, fmt_money

from verenigingen.repositories.dues_schedule_repository import DuesScheduleRepository
from verenigingen.services.billing.agreed_dues import template_terms
from verenigingen.services.billing.billing_period_calculator import (
    frequency_from_membership_type,
    membership_type_has_no_dues_schedule,
)

LIFETIME = ("Lifetime", None, None)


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


def _known(period):
    """The period, or None if it does not say how often: no frequency, or Custom without a length."""
    return period if period and period[0] and (period[0] != "Custom" or period[1]) else None


def present_period(member):
    """What the member is billed on now, on the schedule that an amendment changes; None without one."""
    schedule = DuesScheduleRepository().get_live_schedule(member, fields=["name"])
    return _known(template_terms(schedule.name)[0]) if schedule else None


def _period_of_new_schedule(membership_type):
    """What a member without a schedule gets: the period of the template, else of the type. None if unknown.

    A lifetime type without a template is None: a schedule cannot bill once.
    """
    template, period, months = frappe.db.get_value(
        "Membership Type",
        membership_type,
        ["dues_schedule_template", "billing_period", "billing_period_in_months"],
    )
    of_template = template_terms(template)[0] if template else None
    if of_template and of_template[0]:
        return _known(of_template)
    return frequency_from_membership_type(period, months)


def usual_period(membership_type):
    """What the type is normally billed on; None if it does not say.

    A schedule has no frequency for a lifetime type, so there the template says nothing about it.
    """
    if membership_type_has_no_dues_schedule(membership_type):
        return LIFETIME
    return _period_of_new_schedule(membership_type)


def ends_the_schedule(request):
    """A change of the membership to a type without a dues schedule. A Fee Change leaves the membership as it is."""
    return request.amendment_type == "Membership Type Change" and membership_type_has_no_dues_schedule(
        request.requested_membership_type
    )


def period_to_bill(request):
    """What the request bills if it is applied now: the choice, else what the member has, else the type's.

    LIFETIME if it ends the schedule: then nothing is billed by it.
    """
    if ends_the_schedule(request):
        return LIFETIME
    new_type = request.requested_membership_type if changes_type(request) else None
    if new_type and request.replacement_billing_frequency:
        return (request.replacement_billing_frequency, None, None)
    membership_type = new_type or request.current_membership_type
    return present_period(request.member) or (
        _period_of_new_schedule(membership_type) if membership_type else None
    )


def frequency_choices(member, membership_type):
    """What a change to this type asks: (present, usual) billing period if they differ, else None."""
    if membership_type_has_no_dues_schedule(membership_type):
        return None
    return _different_periods(member, membership_type)


def _different_periods(member, membership_type):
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


def _as_text(period):
    return " ".join(str(part) for part in period if part)


def amount_to_bill(request):
    """What a change of type bills: without an amount the minimum of the type, once approved what was approved."""
    if request.requested_amount or request.approved_billing_period:
        return flt(request.requested_amount)
    return flt(frappe.db.get_value("Membership Type", request.requested_membership_type, "minimum_amount"))


def record_approved_terms(request):
    """Write into the request what is approved: later the schedule or the type can have another amount or period."""
    if ends_the_schedule(request):  # nothing is billed, so no amount is filled in either
        request.approved_billing_period = _as_text(LIFETIME)
        request.replacement_billing_frequency = None
        return
    if changes_type(request):
        request.requested_amount = amount_to_bill(request)
    period = period_to_bill(request)
    request.approved_billing_period = _as_text(period) if period else None
    if period and changes_type(request) and _can_be_filled_in(period):
        request.replacement_billing_frequency = period[0]


def require_approved_period(request, period):
    """The ``period`` that the approved amount is going to be billed on, if it is known and the approved one.

    A request that was approved before #4933 does not say which one: it keeps what the member has (#1937).
    """
    if not period:
        frappe.throw(_not_known(request))
    approved = request.approved_billing_period
    if approved and approved != _as_text(period):
        frequency, number, unit = (*approved.split(" "), None, None)[:3]
        frappe.throw(
            _(
                "This amount was approved {0}, but it would now be billed {1}. Correct what changed (the dues "
                "schedule, the membership type or the frequency on this request), or set the status to Rejected, save, "
                "and enter a new request."
            ).format(per_period((frequency, number, unit)), per_period(period))
        )
    return period


def _not_known(request):
    return _(
        "It is not known how often {0} is billed for {1}. Choose it in Replacement Billing Frequency."
    ).format(
        fmt_money(amount_to_bill(request), currency="EUR"),
        request.requested_membership_type or request.current_membership_type,
    )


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
    if ends_the_schedule(request):
        return {
            "amount": fmt_money(flt(request.requested_amount), currency="EUR"),
            "billed": _("nothing; a Lifetime membership has no dues schedule"),
            "type": request.requested_membership_type,
            "present": None,
            "usual": per_period(LIFETIME),
            "ask": False,
            "unusual": False,
            "options": [],
            "must_choose": False,
        }
    new_type = request.requested_membership_type if changes_type(request) else None
    amount = amount_to_bill(request) if new_type else request.requested_amount
    if not amount:
        return None
    amount = fmt_money(flt(amount), currency="EUR")

    chosen = new_type and request.replacement_billing_frequency
    period = period_to_bill(request)
    choices = _different_periods(request.member, new_type) if new_type else None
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


def require_known_frequency(request):
    """Refuse a change of type with an amount if nothing says how often it is billed."""
    if changes_type(request) and amount_to_bill(request) and not period_to_bill(request):
        frappe.throw(_not_known(request))


def require_frequency(request):
    """Refuse if nobody said how often the amount of the new type is billed.

    A Custom frequency cannot be filled in, so a member who has one is not refused; the form still asks.
    """
    if ends_the_schedule(request) and request.replacement_billing_frequency:
        frappe.throw(
            _("{0} has no dues schedule: a Lifetime membership is not billed again. Empty {1}.").format(
                request.requested_membership_type, _("Replacement Billing Frequency")
            )
        )
    require_known_frequency(request)
    billing = amendment_billing(request)
    if billing and billing["must_choose"]:
        frappe.throw(
            _(
                "{0} is normally billed {1}, but this member is billed {2} now. Choose in Replacement Billing "
                "Frequency how often {3} is billed, also if it stays {2}."
            ).format(billing["type"], billing["usual"], billing["present"], billing["amount"])
        )
