# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""Which amount an approval may bill: what the applicant saw or typed, or what the reviewer fills in (#4908).

An amount that the applicant chose belongs to the membership type and the frequency they applied for. If the
reviewer approves another one, the reviewer has to say which amount was agreed for it. The rules for the
amounts themselves are in services/billing/agreed_dues.py.
"""

import math

import frappe
from frappe import _
from frappe.utils import cint, escape_html, flt, fmt_money

from verenigingen.services.billing.agreed_dues import (
    AgreedDuesUnclear,
    application_rate,
    billing_period,
    last_ended_schedule,
    period_label,
    require_minimum,
    template_terms,
)

REVIEW_PAGE = "Membership Application Review"


def parse_agreed_amount(value):
    """The reviewer's amount, also when the browser sends it as text; None if nothing was filled in."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        amount = math.nan if isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        amount = math.nan
    if not math.isfinite(amount):
        frappe.throw(_("The amount for this approval must be a number."))
    if amount < 0:
        frappe.throw(_("The amount for this approval cannot be negative."))
    return flt(amount, 2)


def amount_for_approval(application, data, membership_type, agreed_amount):
    """The amount the approval must use, or None for the one the application itself leads to.

    Runs before anything is written.

    Raises:
        AgreedDuesUnclear: the reviewer did not fill in an amount, and the applicant chose one for another
            type or frequency, sent 0 for a paid type, or has an earlier agreement for another amount.
    """
    agreed_amount = parse_agreed_amount(agreed_amount)
    applied_type = data.get("selected_membership_type")
    approved_type = membership_type or applied_type
    template = plan_template(approved_type, data.get("selected_dues_schedule"))
    if not template:
        return agreed_amount  # the approval refuses this type itself, with its own message

    chosen = chosen_amount(data)
    applicant = escape_html(application.applicant_name)  # typed by a guest; the message is shown as HTML
    period, standard_rate = template_terms(template)
    earlier = _earlier_agreement(application, data, approved_type, period, standard_rate)
    if chosen is not None:
        applied_period = _applied_period(data)
        # Nobody gets a paid type for nothing on the word of a guest: a chosen 0 is for the reviewer to confirm
        if chosen and (applied_type, applied_period) == (approved_type, period):
            if agreed_amount is not None and agreed_amount != flt(chosen, 2) and not earlier:
                frappe.throw(
                    _(
                        "{0} chose {1} ({2}) for {3}, and that is what you approve. Leave the amount empty."
                    ).format(applicant, fmt_money(chosen), period_label(period), approved_type)
                )
            if not earlier:
                return None
        elif agreed_amount is None:
            frappe.throw(
                _(
                    "{0} chose {1} ({2}) for {3}. The approval is for {4} ({5}), standard amount {6}. Nothing "
                    'was changed. Ask which amount was agreed, fill it in under "Amount for this approval" on '
                    "the page {7}, and approve again."
                ).format(
                    applicant,
                    fmt_money(chosen),
                    period_label(applied_period) if applied_period else _("frequency not known"),
                    applied_type or _("an unknown membership type"),
                    approved_type,
                    period_label(period),
                    fmt_money(standard_rate),
                    _(REVIEW_PAGE),
                ),
                AgreedDuesUnclear,
            )
    if agreed_amount is not None:
        require_minimum(agreed_amount, approved_type)
    elif earlier and _continues_earlier_amount(application, data, earlier):
        return earlier.earlier_amount
    elif earlier:
        frappe.throw(_("{0}: {1}. Nothing was changed.").format(applicant, earlier), AgreedDuesUnclear)
    return agreed_amount


def _earlier_agreement(application, data, membership_type, period, standard_rate):
    """Why an earlier agreement with the member does not fit this application, or None. Writes nothing."""
    from verenigingen.services.member.application.application_materialiser import _set_dues_choice

    name = frappe.db.get_value("Member", {"email": application.email})
    if not name:
        return None
    member = frappe.get_doc("Member", name)
    _set_dues_choice(member, data, quiet=True)
    try:
        application_rate(member, membership_type, period, standard_rate, last_ended_schedule(name))
    except AgreedDuesUnclear as unclear:
        return unclear
    return None


def _continues_earlier_amount(application, data, unclear):
    """MijnRood sent no amount, so nobody saw another one: the earlier agreement goes on."""
    return (
        application.source == "MijnRood"
        and _sent_amount(data) is None
        and getattr(unclear, "earlier_amount", None) is not None
    )


def agreed_amount_fields(member, membership_type, agreed_amount):
    """What the Member keeps of the reviewer's amount: who, when, why, and which plan it belongs to."""
    return {
        "fee_override_reason": f"Amount set at the approval for {membership_type}",  # stored text, not UI
        "fee_override_date": frappe.utils.today(),
        "fee_override_by": frappe.session.user,
        "application_custom_fee": agreed_amount,
        "application_dues_schedule": plan_template(membership_type, member.application_dues_schedule),
    }


def dues_change(member, application, data):
    """(has an earlier schedule, preview row or None) for a former member; ``member`` has the application applied."""
    last = last_ended_schedule(member.name)
    template = plan_template(member.selected_membership_type, member.application_dues_schedule)
    if not (last and template):
        return False, None
    period, standard_rate = template_terms(template)
    current = _terms_label(last.dues_rate, billing_period(last), last.membership_type)
    try:
        rate = application_rate(member, member.selected_membership_type, period, standard_rate, last)
        proposed = _terms_label(rate, period, member.selected_membership_type)
    except AgreedDuesUnclear as unclear:
        proposed = str(unclear)
        if _continues_earlier_amount(application, data, unclear):
            proposed = _terms_label(unclear.earlier_amount, period, member.selected_membership_type)
    if current == proposed:
        return True, None
    return True, {"field": "dues", "label": _("Dues"), "current": current, "proposed": proposed}


def _terms_label(amount, period, membership_type):
    return f"{fmt_money(amount)} ({period_label(period)}), {membership_type}"


def chosen_amount(data):
    """The amount the applicant chose, also 0; None if they chose none.

    /apply_for_membership always sends the amount it shows as ``custom_contribution_fee``. So the standard
    amount is no choice, unless the form says that the applicant picked it (``uses_custom_amount``).
    """
    amount = _sent_amount(data)
    if sent_the_standard(data) and not (amount and cint(data.get("uses_custom_amount"))):
        return None
    return amount


def _sent_amount(data):
    sent = data.get("custom_contribution_fee")
    try:
        return max(flt(float(sent), 2), 0) if sent not in (None, "") else None
    except (TypeError, ValueError):
        return None  # as the approval reads it


def sent_the_standard(data):
    """Whether the application has no amount, or the standard one of the type and frequency applied for."""
    amount = _sent_amount(data)
    template = _applied_template(data)
    if amount is None or not template:
        return not amount
    plan_type = frappe.db.get_value("Membership Dues Schedule", template, "membership_type")
    if plan_type and plan_type != data.get("selected_membership_type"):
        return False  # the amount of a plan that approval will not use
    period, standard_rate = template_terms(template)
    return _applied_period(data) == period and amount == flt(standard_rate, 2)


def plan_template(membership_type, selected_template):
    """The template that approval uses for this type, by its own rule."""
    from verenigingen.services.member.approval.membership_creation_service import MembershipCreationService

    if not membership_type or not frappe.db.exists("Membership Type", membership_type):
        return None
    type_doc = frappe.get_doc("Membership Type", membership_type)
    applicant = frappe._dict(name=None, application_dues_schedule=selected_template)
    return MembershipCreationService()._resolve_dues_template(applicant, type_doc) or (
        type_doc.dues_schedule_template
    )


def _applied_template(data):
    """The template that the applicant saw, else the plan of the type they applied for."""
    selected = data.get("selected_dues_schedule")
    if selected and frappe.db.exists("Membership Dues Schedule", selected):
        return selected
    applied_type = data.get("selected_membership_type")
    return applied_type and frappe.db.get_value("Membership Type", applied_type, "dues_schedule_template")


def _applied_period(data):
    """The frequency that MijnRood sent, else the one of the template."""
    if data.get("custom_amount_frequency"):
        return (data["custom_amount_frequency"], None, None)
    template = _applied_template(data)
    return template_terms(template)[0] if template else None
