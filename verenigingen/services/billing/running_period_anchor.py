"""Where a member's first running period starts when their start date lies in the past (#4023).

A period runs from the member's own anchor date and is never snapped to the calendar. For a member
imported with a historic start date nothing before the import is billed: the first period is the
running period, on the grid of the start date, that contains the import date.
"""

from frappe.utils import add_days, getdate

from verenigingen.services.billing.billing_period_calculator import (
    MAX_ANCHOR_ROLL_STEPS,
    calculate_coverage_end,
)


def running_period_start_containing(
    start_date,
    on_date,
    billing_frequency,
    custom_frequency_number=None,
    custom_frequency_unit=None,
):
    """Start of the running period, on the grid of `start_date`, that contains `on_date`.

    Rolls the way the invoice chain does (each period begins the day after the previous one ends),
    so the result is a date the chain would also reach. `start_date` itself when it is not before
    `on_date`; a start that is still ahead is returned unchanged. Raises ValueError when the
    start is so far back that the roll runs out of steps (a wrong period is never guessed).
    """
    period_start, on_date = getdate(start_date), getdate(on_date)
    for _ in range(MAX_ANCHOR_ROLL_STEPS):
        period_end = calculate_coverage_end(
            billing_frequency, period_start, custom_frequency_number, custom_frequency_unit
        )
        if period_end >= on_date:
            return period_start
        period_start = add_days(period_end, 1)
    raise ValueError(
        f"No {billing_frequency} period from {getdate(start_date)} reaches {on_date} "
        f"within {MAX_ANCHOR_ROLL_STEPS} periods"
    )
