# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""Which amount a new dues schedule of an existing member gets (#4903).

One rule for every route that makes a missing schedule: the amount agreed with the member; the standard
amount only for somebody who never had one. If it is not certain what may be billed, no schedule is made
and staff decide.

Somebody who comes back (#4908): a new application is a new agreement, for the type and the period applied
for (application_rate, approval_amount). Without one, the old agreement continues only for the same type
and period (rejoin_rate).
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, fmt_money

# What approval writes as the reason if the member has an amount but no reason: nobody chose that amount
APPROVAL_REASON = "Application approval"


class AgreedDuesUnclear(frappe.ValidationError):
    """No schedule may be made from the agreed amount. The message tells staff why."""


def billing_period(row):
    """What an amount is billed on. Two Custom frequencies are only equal if their length is."""
    if row.billing_frequency == "Custom":
        return ("Custom", row.get("custom_frequency_number"), row.get("custom_frequency_unit"))
    return (row.billing_frequency, None, None)


def template_terms(template_name):
    """(billing period, standard amount) of a template; without a rate, its suggested amount.

    For a member's own schedule: its billing period and amount.
    """
    row = frappe.db.get_value(
        "Membership Dues Schedule",
        template_name,
        [
            "billing_frequency",
            "custom_frequency_number",
            "custom_frequency_unit",
            "dues_rate",
            "suggested_amount",
        ],
        as_dict=True,
    )
    return billing_period(row), flt(row.dues_rate) or flt(row.suggested_amount)


_TERMS = [
    "name",
    "membership_type",
    "dues_rate",
    "billing_frequency",
    "custom_frequency_number",
    "custom_frequency_unit",
]


def last_ended_schedule(member_name):
    """The member's last cancelled schedule, chosen as for a rejoin (find_reusable_cancelled_schedule)."""
    rows = frappe.get_all(
        "Membership Dues Schedule",
        filters={"member": member_name, "is_template": 0, "status": "Cancelled", "test_mode": 0},
        fields=_TERMS,
        order_by="modified desc, creation desc",
        limit=1,
    )
    return rows[0] if rows else None


def left_over_schedules(member_name, membership_name=None):
    """Schedules that are not cancelled and not of ``membership_name``, the newest first.

    For an application: the member left, but their schedule could not be cancelled then.
    """
    rows = frappe.get_all(
        "Membership Dues Schedule",
        filters={"member": member_name, "is_template": 0, "status": ["!=", "Cancelled"], "test_mode": 0},
        fields=[*_TERMS, "membership"],
        order_by="modified desc, creation desc",
    )
    return [row for row in rows if not membership_name or row.membership != membership_name]


def schedule_before_application(member_name):
    """The schedule that an application continues: one that was left over, else the last cancelled one."""
    return next(iter(left_over_schedules(member_name)), None) or last_ended_schedule(member_name)


def last_fee_change(member):
    """The newest row of the member's fee history; of two rows of one moment the one added last."""
    return max(member.fee_change_history, key=lambda row: (str(row.change_date), row.idx or 0), default=None)


def agreed_dues_rate(member_name, membership_type, period, standard_rate=0):
    """The amount agreed with this member for a new schedule with ``period``; None if there never was one.

    ``Member.dues_rate`` is a copy of the amount of the schedule and has no frequency. The last schedule has
    both, so the two must agree. Requests for another amount (amendments) are not read: they count when they
    are applied, and that writes both.

    Raises:
        AgreedDuesUnclear: the amount is 0, below the minimum, for another period or for another membership
            type, or the sources differ.
    """
    member = frappe.get_doc("Member", member_name)
    last = last_ended_schedule(member_name)
    if last:
        _require_same_type(last, membership_type, period, standard_rate)
        amount = flt(member.dues_rate)
        if amount and not _same_amount(amount, last.dues_rate):
            raise AgreedDuesUnclear(
                _("the member has {0}, but the last dues schedule {1} has {2}").format(
                    fmt_money(amount), last.name, fmt_money(last.dues_rate)
                )
            )
        amount = flt(last.dues_rate)
        if not amount:
            raise AgreedDuesUnclear(_("the amount of the last dues schedule {0} is 0").format(last.name))
        agreed_period = billing_period(last)
    else:
        amount = _amount_without_schedule(member)
        if not amount:
            return None
        agreed_period = _period_without_schedule(member, membership_type, amount)

    require_same_period(amount, agreed_period, period, standard_rate)
    require_minimum(amount, membership_type)
    return amount


def rejoin_rate(member, membership_type, period, standard_rate):
    """A member comes back without a new application: the old agreement, or AgreedDuesUnclear.

    A free membership of the same type and period stays free. Any other 0 is a question for staff.
    """
    last = last_ended_schedule(member.name)
    if (
        last
        and not (flt(last.dues_rate) or flt(member.dues_rate) or flt(standard_rate))
        and (last.membership_type, billing_period(last)) == (membership_type, period)
    ):
        return 0.0
    return agreed_dues_rate(member.name, membership_type, period, standard_rate)


def application_rate(member, membership_type, period, standard_rate, last=None):
    """A new application: the amount chosen in it, else the standard amount, which the form showed (#1741).

    ``Member.dues_rate`` can also be the copy of the amount of the ``last`` schedule, which is no choice. If
    staff or an amendment agreed another amount for this type and period, the applicant did not see it: the
    reviewer decides. An agreement for another type or period has ended.

    Raises:
        AgreedDuesUnclear: an earlier agreement differs from the standard amount.
    """
    from verenigingen.services.member.approval.application_helpers import fee_came_from_application

    amount = flt(member.dues_rate)
    if amount and fee_came_from_application(member):
        return amount
    if member.fee_override_reason in (None, "", APPROVAL_REASON) or _same_amount(amount, standard_rate):
        return standard_rate
    if last and _same_amount(amount, last.dues_rate):
        if (last.membership_type, billing_period(last)) != (membership_type, period):
            return standard_rate
        unclear = AgreedDuesUnclear(
            _(
                "{0} ({1}) for {2} was agreed with the member earlier, but this application leads to {3}. Fill "
                'in the right amount under "Amount for this approval" on the page Membership Application '
                "Review and approve again"
            ).format(fmt_money(amount), period_label(period), membership_type, fmt_money(standard_rate))
        )
        unclear.earlier_amount = amount
        raise unclear
    if not amount:
        return standard_rate
    raise AgreedDuesUnclear(
        _(
            "staff set the amount {0} on the member, but it is not known for which membership type and "
            'frequency. Fill in the amount for {1} ({2}) under "Amount for this approval" on the page '
            "Membership Application Review and approve again"
        ).format(fmt_money(amount), membership_type, period_label(period))
    )


def refuse_rate_of_another_period(member, membership_type, period, standard_rate):
    """For a new membership: ``Member.dues_rate`` may still be the amount of the last schedule.

    It then belongs to the period and the membership type of that schedule. If the member chose the same
    number again in an application, for this type and period, it is a new agreement. The standard amount of
    the new membership is right whatever the member paid before.
    """
    last = last_ended_schedule(member.name)
    if not last or not _same_amount(last.dues_rate, member.dues_rate):
        return
    if flt(member.dues_rate, 2) == flt(standard_rate, 2):
        return
    if _applied_for(member, membership_type) and (
        _periods_of_application(member, membership_type, member.dues_rate) == {period}
    ):
        return
    _require_same_type(last, membership_type, period, standard_rate)
    require_same_period(member.dues_rate, billing_period(last), period)


def _same_amount(first, second):
    """One cent is a matter of rounding."""
    return abs(flt(flt(first) - flt(second), 2)) <= 0.01


def _amount_without_schedule(member):
    """The order of the health check, without its fallback to an amount nobody agreed on.

    The health check passes over a 0. Here a 0 in the fee history was agreed: it is not "never an amount".
    """
    from verenigingen.services.billing.dues_schedule_health_manager import DuesScheduleHealthManager

    newest = last_fee_change(member)
    if newest and not flt(member.dues_rate) and not flt(newest.new_dues_rate):
        raise AgreedDuesUnclear(_("the last amount in the fee history of the member is 0"))

    found = DuesScheduleHealthManager().get_dues_rate_from_priority_hierarchy(member.name)
    if found["source"] in ("membership_type_minimum", "none_found"):
        return flt(member.csv_import_custom_fee)  # filled only until the import has used it
    return flt(found["dues_rate"])


def _period_without_schedule(member, membership_type, amount):
    """The schedule is gone: read the period from the fee history, else from the application or import."""
    for row in sorted(
        member.fee_change_history, key=lambda r: (str(r.change_date), r.idx or 0), reverse=True
    ):
        # The history writes "Custom" also when it did not know the frequency
        if flt(row.new_dues_rate, 2) == flt(amount, 2) and row.billing_frequency not in (None, "", "Custom"):
            return (row.billing_frequency, None, None)
    periods = _periods_of_application(member, membership_type, amount)
    if len(periods) > 1:
        raise AgreedDuesUnclear(
            _(
                "it is not certain how often the agreed amount {0} is due ({1}): the template of the dues "
                "schedule changed after the application or the import"
            ).format(fmt_money(amount), ", ".join(sorted(period_label(period) for period in periods)))
        )
    return next(iter(periods), None)


def _applied_for(member, membership_type):
    """Whether the application of the member was for this membership type."""
    if member.application_dues_schedule:
        return membership_type == frappe.db.get_value(
            "Membership Dues Schedule", member.application_dues_schedule, "membership_type"
        )
    return membership_type == member.selected_membership_type


def _periods_of_application(member, membership_type, amount):
    """The period of an amount of an application or import: the one that its template had at that moment.

    An applicant chooses an amount for a template, an import for the standard template of the type. The
    exact moment is not always known, so these are all periods from the application (for an import: from the
    creation of the member) until now. More than one: it is not certain which one was agreed.
    """
    from_application = flt(amount, 2) == flt(member.application_custom_fee, 2)
    if not from_application and flt(amount, 2) != flt(member.csv_import_custom_fee, 2):
        return set()
    since = (from_application and member.application_date) or member.creation
    if member.application_dues_schedule:
        templates = {member.application_dues_schedule}
    else:
        rows = _values_since("Membership Type", membership_type, ["dues_schedule_template"], since)
        templates = {row.dues_schedule_template for row in rows if row.dues_schedule_template}
    fields = ["billing_frequency", "custom_frequency_number", "custom_frequency_unit"]
    return {
        billing_period(row)
        for template in templates
        for row in _values_since("Membership Dues Schedule", template, fields, since)
    }


def _values_since(doctype, name, fields, since):
    """The present values of a document, and those before each change after ``since``.

    A direct write to the database leaves no Version, so it is not seen here.
    """
    values = frappe.db.get_value(doctype, name, fields, as_dict=True)
    if not values:
        return []
    found = [values]
    for data in frappe.get_all(
        "Version",
        filters={"ref_doctype": doctype, "docname": name, "creation": [">=", since]},
        order_by="creation desc",
        pluck="data",
    ):
        changed = frappe.parse_json(data or "{}").get("changed") or []
        old = {field: value for field, value, _new in changed if field in fields}
        if "custom_frequency_number" in old:  # a Version keeps numbers as text
            old["custom_frequency_number"] = cint(old["custom_frequency_number"])
        found.append(frappe._dict(found[-1], **old))
    return found


def _require_same_type(last, membership_type, period, standard_rate):
    if last.membership_type == membership_type:
        return
    raise AgreedDuesUnclear(
        _(
            "the last dues schedule {0} was {1} ({2}) for {3}, but the member now has {4} with standard "
            "amount {5} ({6})"
        ).format(
            last.name,
            fmt_money(last.dues_rate),
            period_label(billing_period(last)),
            last.membership_type,
            membership_type,
            fmt_money(standard_rate),
            period_label(period),
        )
    )


def require_same_period(amount, agreed_period, period, standard_rate=0):
    if agreed_period == period:
        return
    if agreed_period:
        raise AgreedDuesUnclear(
            _("the agreed amount {0} is billed {1}, but the new dues schedule would be billed {2}").format(
                fmt_money(amount), period_label(agreed_period), period_label(period)
            )
        )
    if flt(amount, 2) != flt(standard_rate, 2):
        raise AgreedDuesUnclear(
            _("it is not known how often the agreed amount {0} is due").format(fmt_money(amount))
        )


def period_label(period):
    frequency, number, unit = period
    return f"{_(frequency)} ({number} {_(unit or '')})" if number else _(frequency)


def require_minimum(amount, membership_type):
    """The minimum that saving a new schedule checks: the higher one of the template and the type."""
    type_minimum, template = frappe.db.get_value(
        "Membership Type", membership_type, ["minimum_amount", "dues_schedule_template"]
    )
    template_minimum = template and frappe.db.get_value(
        "Membership Dues Schedule", template, "minimum_amount"
    )
    minimum = max(flt(type_minimum), flt(template_minimum))
    if flt(amount, 2) < flt(minimum, 2):
        raise AgreedDuesUnclear(
            _("the agreed amount {0} is below the minimum amount {1} of {2}").format(
                fmt_money(amount), fmt_money(minimum), membership_type
            )
        )
