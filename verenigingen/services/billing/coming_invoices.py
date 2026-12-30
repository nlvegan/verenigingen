# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""The invoices that a dues schedule will still make, for the pages and the reports that announce them (#4996)."""

from typing import Iterator

import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.services.billing.billing_period_calculator import (
    add_billing_periods,
    calculate_coverage_end,
)
from verenigingen.services.billing.coverage_calculator import CoverageCalculator
from verenigingen.services.billing.last_period import (
    amount_for_period,
    end_of_period,
    last_day_of_membership,
    last_start_of_a_period,
    whole_period,
)


def coming_invoices(schedule_name) -> Iterator[frappe._dict]:
    """(date, start, end, amount) of each next invoice, without an end unless the membership ends.

    `date` is when it is made. That is not where its period starts: that follows the last invoice, as the
    calculator of the billing itself says. Billing looks at which days are covered, not at the date on the
    schedule: before the membership ends it always bills what is left. A date after the end is then too late.
    """
    schedule = frappe.get_doc("Membership Dues Schedule", schedule_name)
    interval = (
        schedule.billing_frequency,
        schedule.custom_frequency_number,
        schedule.custom_frequency_unit,
    )
    period = CoverageCalculator(schedule).calculate_next_coverage_period(
        frappe.get_doc("Member", schedule.member)
    )
    if not period.success:
        return  # the billing refuses it as well
    last_day, last_start = last_day_of_membership(schedule.member), last_start_of_a_period(schedule)
    first_date = getdate(schedule.next_invoice_date or today())
    start = getdate(period.data.start_date)
    number, previous = 0, getdate(today())
    while True:
        day = add_billing_periods(first_date, number, *interval)
        if day is None or (last_day and start > last_start):
            return
        day = getdate(day)
        if last_day and day > last_day:
            day = max(previous, start)
        if number == 0 or last_day:
            whole_end = whole_period(schedule, start).end
            end = end_of_period(schedule, start)
            amount = amount_for_period(schedule, start, end)
        else:
            whole_end = end = getdate(calculate_coverage_end(interval[0], start, *interval[1:]))
            amount = schedule.dues_rate
        yield frappe._dict(date=day, start=start, end=end, amount=amount)
        start = getdate(add_days(whole_end, 1))
        number, previous = number + 1, max(previous, day)


def next_invoice_date(schedule_name):
    """The date of the next invoice; None when none comes any more."""
    invoice = next(coming_invoices(schedule_name), None)
    return invoice and invoice.date
