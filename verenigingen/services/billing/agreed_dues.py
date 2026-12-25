# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""Which amount a new dues schedule of an existing member gets (#4903).

One rule for every route that makes a missing schedule: the amount agreed with the member; the standard
amount only for somebody who never had one. If it is not certain what may be billed, no schedule is made
and staff decide.
"""

import frappe
from frappe import _
from frappe.utils import flt, fmt_money


class AgreedDuesUnclear(frappe.ValidationError):
    """No schedule may be made from the agreed amount. The message tells staff why."""


def billing_period(row):
    """What an amount is billed on. Two Custom frequencies are only equal if their length is."""
    if row.billing_frequency == "Custom":
        return ("Custom", row.get("custom_frequency_number"), row.get("custom_frequency_unit"))
    return (row.billing_frequency, None, None)


def last_ended_schedule(member_name):
    """The member's last cancelled schedule, chosen as for a rejoin (find_reusable_cancelled_schedule)."""
    rows = frappe.get_all(
        "Membership Dues Schedule",
        filters={"member": member_name, "is_template": 0, "status": "Cancelled", "test_mode": 0},
        fields=["name", "dues_rate", "billing_frequency", "custom_frequency_number", "custom_frequency_unit"],
        order_by="modified desc, creation desc",
        limit=1,
    )
    return rows[0] if rows else None


def agreed_dues_rate(member_name, membership_type, period, standard_rate=0):
    """The amount agreed with this member for a new schedule with ``period``; None if there never was one.

    ``Member.dues_rate`` is a copy of the amount of the schedule and has no frequency. The last schedule has
    both, so the two must agree. Requests for another amount (amendments) are not read: they count when they
    are applied, and that writes both.

    Raises:
        AgreedDuesUnclear: the amount is 0, below the minimum or for another period, or the sources differ.
    """
    member = frappe.get_doc("Member", member_name)
    last = last_ended_schedule(member_name)
    if last:
        amount = flt(member.dues_rate)
        if amount and flt(amount, 2) != flt(last.dues_rate, 2):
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

    _require_same_period(amount, agreed_period, period, standard_rate)
    _require_minimum(amount, membership_type)
    return amount


def refuse_rate_of_another_period(member, membership_type, period, standard_rate):
    """For a new membership: ``Member.dues_rate`` may still be the amount of the last schedule.

    It then belongs to the period of that schedule. If the member chose the same number again in an
    application, for this period, it is a new agreement. The standard amount of the new membership is right
    whatever the member paid before.
    """
    last = last_ended_schedule(member.name)
    if not last or flt(last.dues_rate, 2) != flt(member.dues_rate, 2) or billing_period(last) == period:
        return
    if flt(member.dues_rate, 2) == flt(standard_rate, 2):
        return
    if _period_of_application(member, membership_type, member.dues_rate) != period:
        _require_same_period(member.dues_rate, billing_period(last), period)


def _amount_without_schedule(member):
    """The order of the health check, without its fallback to an amount nobody agreed on."""
    from verenigingen.services.billing.dues_schedule_health_manager import DuesScheduleHealthManager

    found = DuesScheduleHealthManager().get_dues_rate_from_priority_hierarchy(member.name)
    if found["source"] in ("membership_type_minimum", "none_found"):
        return flt(member.csv_import_custom_fee)  # filled only until the import has used it
    return flt(found["dues_rate"])


def _period_without_schedule(member, membership_type, amount):
    """The schedule is gone: read the period from the fee history, else from the application or import."""
    for row in sorted(member.fee_change_history, key=lambda r: str(r.change_date), reverse=True):
        # The history writes "Custom" also when it did not know the frequency
        if flt(row.new_dues_rate, 2) == flt(amount, 2) and row.billing_frequency not in (None, "", "Custom"):
            return (row.billing_frequency, None, None)
    return _period_of_application(member, membership_type, amount)


def _period_of_application(member, membership_type, amount):
    """An applicant chooses an amount for a template, an import for the standard template of the type."""
    if flt(amount, 2) not in (flt(member.application_custom_fee, 2), flt(member.csv_import_custom_fee, 2)):
        return None
    template = member.application_dues_schedule or frappe.db.get_value(
        "Membership Type", membership_type, "dues_schedule_template"
    )
    row = template and frappe.db.get_value(
        "Membership Dues Schedule",
        template,
        ["billing_frequency", "custom_frequency_number", "custom_frequency_unit"],
        as_dict=True,
    )
    return billing_period(row) if row else None


def _require_same_period(amount, agreed_period, period, standard_rate=0):
    if agreed_period == period:
        return
    if agreed_period:
        raise AgreedDuesUnclear(
            _("the agreed amount {0} is billed {1}, but the new dues schedule would be billed {2}").format(
                fmt_money(amount), _period_label(agreed_period), _period_label(period)
            )
        )
    if flt(amount, 2) != flt(standard_rate, 2):
        raise AgreedDuesUnclear(
            _("it is not known how often the agreed amount {0} is due").format(fmt_money(amount))
        )


def _period_label(period):
    frequency, number, unit = period
    return f"{_(frequency)} ({number} {_(unit or '')})" if number else _(frequency)


def _require_minimum(amount, membership_type):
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
