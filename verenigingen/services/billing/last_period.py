# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""The last day of a membership, and what its last period costs (#4996).

One invoice is one FULL period (#882). The only exception is the period in which a membership ends: only its
days up to and including the last day are owed. `amount_for_period` is the one place that may answer with a
part of the dues, and it does so only for that period.
"""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import NamedTuple, Optional

import frappe
from frappe import _
from frappe.utils import add_days, date_diff, getdate

from verenigingen.services.billing.billing_period_calculator import (
    calculate_coverage_end,
    get_period_length,
    membership_type_has_no_dues_schedule,
)
from verenigingen.verenigingen_payments.utils.financial_calculation_utils import prorate_amount_by_days

# No new period is billed that begins on one of the last three days (#4993). Periods that began on the 29th to
# 31st begin on the 28th after February (#4067), so an extra one can begin 1 to 3 days before the end.
FREE_DAYS_BEFORE_END = 3


# `cancellation_end` for a query with `tabMembership` as `mb`
CANCELLATION_END_SQL = (
    "CASE WHEN mb.cancellation_date IS NULL THEN NULL"
    " WHEN mb.status NOT IN ('Cancelled', 'Expired') AND IFNULL(mb.cancellation_type, '') != 'End of Period'"
    " AND NOT mb.renewal_date <=> DATE_ADD(mb.cancellation_date, INTERVAL 1 DAY) THEN NULL"
    " WHEN mb.cancellation_type = 'End of Period' THEN DATE_SUB(mb.renewal_date, INTERVAL 1 DAY)"
    " ELSE mb.cancellation_date END"
)


class Period(NamedTuple):
    start: date
    end: date
    dues: Optional[float] = None  # of the whole period, when a part of it was billed before


def last_day_of_membership(member_name, on=None) -> Optional[date]:
    """The last day this member pays for; None when no end is known. With several ends the earliest counts.

    * a cancellation "End of Period": the day before `renewal_date`;
    * a cancellation "Immediate": `cancellation_date`;
    * an approved termination request that is not executed yet: its `termination_date`.

    A membership that is over only counts when the member has no running one, or when `on` lies in it: the
    period that starts on that day belonged to a membership from before the member came back.
    """
    if not member_name:
        return None
    memberships = frappe.get_all(
        "Membership",
        filters={"member": member_name, "docstatus": 1},
        fields=["status", "start_date", "renewal_date", "cancellation_date", "cancellation_type"],
        order_by="start_date desc",
    )
    running = [m for m in memberships if m.status not in ("Cancelled", "Expired")]
    if not running:
        return cancellation_end(memberships[0]) if memberships else None
    if on and getdate(on) < min(getdate(m.start_date) for m in running):
        for old in (m for m in memberships if m not in running):
            end = cancellation_end(old)
            if end and getdate(old.start_date) <= getdate(on) <= end:
                return end

    ends = [cancellation_end(m) for m in running]
    # A request says nothing about a membership that began after its date.
    first_start = min(getdate(m.start_date) for m in running)
    ends += [
        getdate(day)
        for day in frappe.get_all(
            "Membership Termination Request",
            filters={
                "member": member_name,
                "status": "Approved",
                "termination_date": [">=", first_start],
            },
            pluck="termination_date",
        )
    ]
    return min((end for end in ends if end), default=None)


def is_cancelled_or_pending(membership) -> bool:
    """Whether somebody cancelled this running membership; a date alone does not say that.

    The Mollie repair tool writes the day a subscription was stopped as `cancellation_date`. The type does not
    tell either: Frappe fills in its first option, "Immediate", on every membership. But a pending cancellation
    also moves `renewal_date`, to the day after.
    """
    if not membership.cancellation_date:
        return False
    if membership.cancellation_type == "End of Period":
        return True
    return bool(membership.renewal_date) and getdate(membership.renewal_date) == getdate(
        add_days(membership.cancellation_date, 1)
    )


def cancellation_end(membership) -> Optional[date]:
    """The last day of one cancelled membership, also while the cancellation is still pending."""
    if not membership.cancellation_date:
        return None
    if membership.status not in ("Cancelled", "Expired") and not is_cancelled_or_pending(membership):
        return None
    if membership.cancellation_type == "End of Period":
        return getdate(add_days(membership.renewal_date, -1)) if membership.renewal_date else None
    return getdate(membership.cancellation_date)


def free_days_before_end(billing_frequency, custom_frequency_number=None, custom_frequency_unit=None) -> int:
    """How many of the membership's last days no new period may begin on (#4993).

    Only for periods counted in months or years: only those move when a month is short. A period
    counted in days or weeks that begins 3 days before the end is a normal one, and is billed.
    """
    length = get_period_length(billing_frequency, custom_frequency_number, custom_frequency_unit)
    return FREE_DAYS_BEFORE_END if length and length[1] in ("Months", "Years") else 0


def last_start_of_a_period(schedule, on=None) -> Optional[date]:
    """The last day on which a period of this dues schedule may still begin; None when no end is known."""
    last_day = last_day_of_membership(schedule.member, on)
    if not last_day:
        return None
    return getdate(add_days(last_day, -_free_days(schedule)))


def _free_days(schedule) -> int:
    return free_days_before_end(
        schedule.billing_frequency,
        getattr(schedule, "custom_frequency_number", None),
        getattr(schedule, "custom_frequency_unit", None),
    )


def whole_period(schedule, start) -> Period:
    """The full period that `start` lies in: from `start`, or from the part of it that was billed before.

    A part is billed when a membership ends halfway. When the end is moved or withdrawn, the rest of the same
    period is billed next, so that the periods of the member do not move.
    """
    start = getdate(start)
    billed_part = frappe.db.get_value(
        "Sales Invoice",
        {
            "membership_dues_schedule_display": schedule.name,
            "docstatus": 1,
            "is_return": 0,
            "custom_coverage_end_date": add_days(start, -1),
            "custom_full_period_end": [">=", start],
        },
        ["custom_full_period_start", "custom_full_period_end", "custom_full_period_dues"],
        as_dict=True,
    )
    if billed_part:
        return Period(
            getdate(billed_part.custom_full_period_start),
            getdate(billed_part.custom_full_period_end),
            billed_part.custom_full_period_dues,
        )
    end = calculate_coverage_end(
        schedule.billing_frequency,
        start,
        getattr(schedule, "custom_frequency_number", None),
        getattr(schedule, "custom_frequency_unit", None),
    )
    return Period(start, getdate(end))


def end_of_period(schedule, start) -> date:
    """The last day to bill of the period that begins on `start`."""
    end = whole_period(schedule, start).end
    last_day = _last_day_for(schedule, start)
    return last_day if last_day and getdate(start) <= last_day < end else end


def part_of_period(schedule, start, end) -> Optional[Period]:
    """The whole period when `start` to `end` may be billed as a part of it, else None.

    That is only so when the part ends with the membership, or when it is the rest of a period of which a part
    was billed before. Any other short period is not a part: it costs the full dues, as it always did.
    """
    start, end = getdate(start), getdate(end)
    whole = whole_period(schedule, start)
    if end > whole.end or (start, end) == whole[:2]:
        return None
    return whole if end in (whole.end, _last_day_for(schedule, start)) else None


def amount_for_period(schedule, start, end, dues_rate=None):
    """What `start` to `end` costs: the full dues, or the part of them for `part_of_period`.

    The parts of one period all follow from the dues of that period when it was first billed: new dues count from
    the next period on.
    """
    rate = schedule.dues_rate if dues_rate is None else dues_rate
    whole = part_of_period(schedule, start, end)
    if not whole:
        return rate
    rate = _dues_of(whole, rate)
    # Up to the end minus what came before, so that the parts of one period add up to the dues to the cent.
    before = _dues_up_to(add_days(getdate(start), -1), whole, rate)
    return float(_dues_up_to(getdate(end), whole, rate) - before)


def _dues_of(whole, rate):
    return rate if whole.dues is None else whole.dues


def mark_part_of_period(invoice, schedule, dues_rate) -> str:
    """Write on an invoice for a part which period it is a part of; answers the line for its text."""
    start, end = invoice.custom_coverage_start_date, invoice.custom_coverage_end_date
    whole = part_of_period(schedule, start, end)
    if not whole:
        return ""
    invoice.custom_full_period_start, invoice.custom_full_period_end = whole[:2]
    invoice.custom_full_period_dues = _dues_of(whole, dues_rate)
    return "\n" + _("Part of a period: {0} of {1} days").format(days_in(start, end), days_in(*whole[:2]))


def _dues_up_to(day, whole, rate) -> Decimal:
    """The dues of the first days of a period, up to and including `day`, rounded to the cent."""
    amount = prorate_amount_by_days(rate, days_in(whole.start, whole.end), days_in(whole.start, day))
    return Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def days_in(start, end) -> int:
    return date_diff(end, start) + 1


def _last_day_for(schedule, start) -> Optional[date]:
    if membership_type_has_no_dues_schedule(getattr(schedule, "membership_type", None)):
        return None  # Lifetime is paid once
    return last_day_of_membership(schedule.member, on=start)
