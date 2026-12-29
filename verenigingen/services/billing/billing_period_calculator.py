# Copyright (c) 2025, Verenigingen and contributors
# For license information, please see license.txt

"""
Pure functions for billing period and invoice date calculations.
Extracted from MembershipDuesSchedule to reduce complexity and improve testability.
"""

from datetime import date, timedelta
from typing import Optional, Tuple

import frappe
from frappe.utils import add_days, add_months, add_years, cint, date_diff, getdate, today

# Nominal length in days of one billing period, per frequency. Approximate on
# purpose - used only to scale gap-detection thresholds to a schedule's own
# cadence instead of a single constant tuned for Monthly billing (see
# derive_coverage_from_invoice_data below). For exact calendar boundaries use
# calculate_coverage_end() or calculate_billing_period() instead.
NOMINAL_PERIOD_DAYS = {
    "Daily": 1,
    "Weekly": 7,
    "Monthly": 30,
    "Quarterly": 90,
    "Semi-Annual": 182,
    "Annual": 365,
}


# Membership Type.billing_period has its own vocabulary ("Biannual", "Lifetime")
# while Membership Dues Schedule.billing_frequency uses "Semi-Annual" and has no
# Lifetime. This is the ONE translation (#4022, #495). "Lifetime" is deliberately
# absent: a Lifetime membership has no schedule (maintainer ruling, 2026-12-17), so
# each caller decides what to do with it instead of inheriting a made-up frequency.
BILLING_PERIOD_TO_FREQUENCY = {
    "Daily": "Daily",
    "Monthly": "Monthly",
    "Quarterly": "Quarterly",
    "Biannual": "Semi-Annual",
    "Annual": "Annual",
    "Custom": "Custom",
}


def frequency_from_membership_type(billing_period, billing_period_in_months=None):
    """The (frequency, custom number, custom unit) a Membership Type's billing_period names.

    Returns None when the type names none: blank, Lifetime (no schedule), or a Custom period
    without its number of months. Callers decide what to do then.
    """
    frequency = BILLING_PERIOD_TO_FREQUENCY.get(billing_period or "")
    if frequency != "Custom":
        return (frequency, None, None) if frequency else None
    months = cint(billing_period_in_months)
    return ("Custom", months, "Months") if months >= 1 else None


def frequency_for_new_schedule(template_terms=None, billing_period=None, billing_period_in_months=None):
    """The (frequency, custom number, custom unit) a schedule is CREATED with.

    The template's frequency wins, then the Membership Type's billing_period, then Monthly.
    A Custom interval always comes from the same source as its frequency.
    """
    template_frequency = ((template_terms or {}).get("billing_frequency") or "").strip()
    if template_frequency:
        return (
            template_frequency,
            template_terms.get("custom_frequency_number"),
            template_terms.get("custom_frequency_unit"),
        )
    return frequency_from_membership_type(billing_period, billing_period_in_months) or (
        "Monthly",
        None,
        None,
    )


def get_nominal_period_days(billing_frequency: str) -> int:
    """
    Approximate length, in days, of one billing period for the given frequency.

    Args:
        billing_frequency: One of Daily, Weekly, Monthly, Quarterly, Semi-Annual, Annual

    Returns:
        Nominal period length in days. Falls back to 30 (the historical
        Monthly-sized default) for Custom or unrecognized/missing frequencies,
        since Custom periods need both custom_frequency_number and
        custom_frequency_unit to size correctly and this function only takes
        billing_frequency.
    """
    return NOMINAL_PERIOD_DAYS.get(billing_frequency, 30)


# Length of one billing period as (count, unit), for every fixed billing_frequency
# option of Membership Dues Schedule. The single source for "how many periods in a
# year" / "how far apart are two invoices" outside the date arithmetic below (#1282).
FIXED_PERIOD_LENGTH = {
    "Daily": (1, "Days"),
    "Weekly": (1, "Weeks"),
    "Monthly": (1, "Months"),
    "Quarterly": (3, "Months"),
    "Semi-Annual": (6, "Months"),
    "Annual": (1, "Years"),
}


class UnknownBillingFrequency(frappe.ValidationError):
    """A billing frequency that is blank or not one of the schedule's options."""


def require_known_billing_frequency(billing_frequency) -> str:
    """The frequency itself, or UnknownBillingFrequency when it is blank or not an option.

    Every date calculator below refuses instead of guessing a period: a guessed Monthly
    bills a member a wrong period without anyone seeing it. A caller that loops over
    schedules catches this per schedule, so one bad schedule is refused visibly while
    the others carry on.
    """
    if billing_frequency == "Custom" or billing_frequency in FIXED_PERIOD_LENGTH:
        return billing_frequency
    raise UnknownBillingFrequency(
        frappe._("Billing frequency is blank or unknown ({0}); set a valid billing frequency first.").format(
            billing_frequency or frappe._("blank")
        )
    )


# Periods of a given unit per year. Money convention (365 days, 52 weeks, 12 months);
# nominal, not a calendar, which is also how the running-period model bills: a period
# runs from the member's own anchor date and is never prorated.
PERIODS_PER_YEAR_BY_UNIT = {"Days": 365, "Weeks": 52, "Months": 12, "Years": 1}


def get_period_length(
    billing_frequency: str,
    custom_frequency_number: int = None,
    custom_frequency_unit: str = None,
) -> Optional[Tuple[int, str]]:
    """
    Length of one billing period as (count, unit), or None when it is not known.

    Custom needs a positive number and a known unit. Anything else (a missing
    interval, an unrecognised frequency) is None rather than a guessed default, so
    a caller shows nothing instead of a wrong amount.
    """
    if billing_frequency == "Custom":
        if not custom_frequency_number or custom_frequency_number < 1:
            return None
        if custom_frequency_unit not in PERIODS_PER_YEAR_BY_UNIT:
            return None
        return (int(custom_frequency_number), custom_frequency_unit)
    return FIXED_PERIOD_LENGTH.get(billing_frequency)


def get_periods_per_year(
    billing_frequency: str,
    custom_frequency_number: int = None,
    custom_frequency_unit: str = None,
) -> Optional[float]:
    """Number of billing periods in a year, or None when the period is not known."""
    length = get_period_length(billing_frequency, custom_frequency_number, custom_frequency_unit)
    if not length:
        return None
    count, unit = length
    return PERIODS_PER_YEAR_BY_UNIT[unit] / count


def get_monthly_equivalent_amount(
    rate,
    billing_frequency: str,
    custom_frequency_number: int = None,
    custom_frequency_unit: str = None,
) -> Optional[float]:
    """
    Monthly equivalent of ONE full period's rate (`qty 1, rate dues_rate` is one
    full running period; there is no proration), or None when the period is unknown.
    """
    per_year = get_periods_per_year(billing_frequency, custom_frequency_number, custom_frequency_unit)
    if per_year is None:
        return None
    return rate * per_year / 12


def add_billing_periods(
    from_date,
    periods: int,
    billing_frequency: str,
    custom_frequency_number: int = None,
    custom_frequency_unit: str = None,
) -> Optional[date]:
    """
    `from_date` advanced by `periods` whole billing periods, or None when the period
    is not known. Chains calculate_next_invoice_date period by period, exactly as the
    invoice chain does, so month-end schedules land on the dates that are billed
    (Monthly from 31 Jan: 28 Feb, 28 Mar), not on anchor-based dates. Never snapped to a
    calendar boundary (#884).
    """
    if get_period_length(billing_frequency, custom_frequency_number, custom_frequency_unit) is None:
        return None
    current = getdate(from_date)
    for _ in range(periods):
        current = calculate_next_invoice_date(
            billing_frequency, current, custom_frequency_number, custom_frequency_unit
        )
    return current


def calculate_next_invoice_date(
    billing_frequency: str,
    from_date=None,
    custom_frequency_number: int = None,
    custom_frequency_unit: str = None,
) -> date:
    """
    Calculate next billing date based on frequency.

    Args:
        billing_frequency: One of Daily, Weekly, Monthly, Quarterly, Semi-Annual, Annual, Custom
        from_date: Starting date (defaults to today if not provided)
        custom_frequency_number: Number of units for custom frequency
        custom_frequency_unit: Unit for custom frequency (Days, Weeks, Months, Years)

    Returns:
        Next invoice date as a date object

    Raises:
        UnknownBillingFrequency: billing_frequency is blank or not one of the options.
    """
    require_known_billing_frequency(billing_frequency)

    if not from_date:
        from_date = today()

    from_date = getdate(from_date)

    if billing_frequency == "Daily":
        return add_days(from_date, 1)
    elif billing_frequency == "Weekly":
        return add_days(from_date, 7)
    elif billing_frequency == "Monthly":
        return add_months(from_date, 1)
    elif billing_frequency == "Quarterly":
        return add_months(from_date, 3)
    elif billing_frequency == "Semi-Annual":
        return add_months(from_date, 6)
    elif billing_frequency == "Annual":
        return add_years(from_date, 1)
    elif billing_frequency == "Custom":
        # Use custom frequency settings with validation
        if not custom_frequency_number or custom_frequency_number < 1:
            custom_frequency_number = 1  # Safe default

        if not custom_frequency_unit:
            custom_frequency_unit = "Months"  # Safe default

        if custom_frequency_unit == "Days":
            return add_days(from_date, custom_frequency_number)
        elif custom_frequency_unit == "Weeks":
            return add_days(from_date, custom_frequency_number * 7)
        elif custom_frequency_unit == "Months":
            return add_months(from_date, custom_frequency_number)
        elif custom_frequency_unit == "Years":
            return add_years(from_date, custom_frequency_number)
        else:
            # Fallback to monthly if unit is invalid
            return add_months(from_date, 1)


def count_missed_running_periods(
    next_invoice_date,
    billing_frequency: str,
    custom_frequency_number: int = None,
    custom_frequency_unit: str = None,
    as_of=None,
) -> int:
    """
    Number of running periods that began before `as_of` (default today), counting from
    `next_invoice_date`, the anchor the reports measure `days_overdue` from. That is
    the schedule's own next-invoice date, not a proven coverage lapse (#3935).

    Each period begins the day after the previous one ends (calculate_coverage_end),
    never on a calendar boundary. 0 when nothing is overdue, and 0 when the period
    length is unknown (blank or invalid frequency): show nothing, not a wrong amount
    (get_period_length, #1282).
    """
    if not next_invoice_date:
        return 0
    length = get_period_length(billing_frequency, custom_frequency_number, custom_frequency_unit)
    if length is None:
        return 0
    as_of = getdate(as_of or today())
    start = getdate(next_invoice_date)
    if start >= as_of:
        return 0
    count, unit = length
    if unit in ("Days", "Weeks"):
        # Fixed-day periods: O(1), so a Daily schedule unbilled for decades stays cheap.
        step = count * (7 if unit == "Weeks" else 1)
        return -(-date_diff(as_of, start) // step)
    missed = 0
    while start < as_of and missed < MAX_ANCHOR_ROLL_STEPS:
        missed += 1
        start = add_days(
            calculate_coverage_end(billing_frequency, start, custom_frequency_number, custom_frequency_unit),
            1,
        )
    return missed


def estimate_overdue_dues(
    next_invoice_date,
    billing_frequency: str,
    dues_rate,
    custom_frequency_number: int = None,
    custom_frequency_unit: str = None,
    as_of=None,
) -> float:
    """Overdue dues estimate: missed running periods x dues_rate (one invoice = one full period)."""
    missed = count_missed_running_periods(
        next_invoice_date, billing_frequency, custom_frequency_number, custom_frequency_unit, as_of
    )
    return missed * float(dues_rate or 0)


def calculate_billing_period(
    billing_frequency: str,
    invoice_date,
    custom_frequency_number: int = None,
    custom_frequency_unit: str = None,
) -> tuple[date, date]:
    """
    Calculate the billing period start and end dates for a given invoice date.

    Args:
        billing_frequency: One of Daily, Weekly, Monthly, Quarterly, Semi-Annual, Annual, Custom
        invoice_date: Date for which to calculate the billing period
        custom_frequency_number: Number of units for custom frequency
        custom_frequency_unit: Unit for custom frequency (Days, Weeks, Months, Years)

    Returns:
        Tuple of (period_start, period_end) as date objects

    Raises:
        UnknownBillingFrequency: billing_frequency is blank or not one of the options.
    """
    require_known_billing_frequency(billing_frequency)
    invoice_date = getdate(invoice_date)

    if billing_frequency == "Daily":
        # For daily billing, the period is just the single day
        return invoice_date, invoice_date

    elif billing_frequency == "Weekly":
        # Weekly period: Monday to Sunday
        days_since_monday = invoice_date.weekday()
        period_start = add_days(invoice_date, -days_since_monday)
        period_end = add_days(period_start, 6)
        return period_start, period_end

    elif billing_frequency == "Monthly":
        # Monthly period: 1st to last day of month
        period_start = invoice_date.replace(day=1)
        # Get last day of month
        if invoice_date.month == 12:
            next_month = invoice_date.replace(year=invoice_date.year + 1, month=1, day=1)
        else:
            next_month = invoice_date.replace(month=invoice_date.month + 1, day=1)
        period_end = add_days(next_month, -1)
        return period_start, period_end

    elif billing_frequency == "Quarterly":
        # Quarterly periods: Q1 (Jan-Mar), Q2 (Apr-Jun), Q3 (Jul-Sep), Q4 (Oct-Dec)
        quarter = (invoice_date.month - 1) // 3 + 1
        period_start = invoice_date.replace(month=(quarter - 1) * 3 + 1, day=1)
        period_end_month = quarter * 3
        if period_end_month == 12:
            period_end = invoice_date.replace(month=12, day=31)
        else:
            next_quarter = invoice_date.replace(month=period_end_month + 1, day=1)
            period_end = add_days(next_quarter, -1)
        return period_start, period_end

    elif billing_frequency == "Semi-Annual":
        # Semi-annual: H1 (Jan-Jun), H2 (Jul-Dec)
        if invoice_date.month <= 6:
            period_start = invoice_date.replace(month=1, day=1)
            period_end = invoice_date.replace(month=6, day=30)
        else:
            period_start = invoice_date.replace(month=7, day=1)
            period_end = invoice_date.replace(month=12, day=31)
        return period_start, period_end

    elif billing_frequency == "Annual":
        # Annual period: Jan 1 to Dec 31
        period_start = invoice_date.replace(month=1, day=1)
        period_end = invoice_date.replace(month=12, day=31)
        return period_start, period_end

    elif billing_frequency == "Custom":
        # For custom frequency, calculate period based on custom settings
        if not custom_frequency_number or custom_frequency_number < 1:
            custom_frequency_number = 1

        if not custom_frequency_unit:
            custom_frequency_unit = "Months"

        # Calculate period end based on frequency
        if custom_frequency_unit == "Days":
            period_start = invoice_date
            period_end = add_days(invoice_date, custom_frequency_number - 1)
        elif custom_frequency_unit == "Weeks":
            # Week starts on Monday
            days_since_monday = invoice_date.weekday()
            period_start = add_days(invoice_date, -days_since_monday)
            period_end = add_days(period_start, custom_frequency_number * 7 - 1)
        elif custom_frequency_unit == "Months":
            period_start = invoice_date.replace(day=1)
            end_month = add_months(period_start, custom_frequency_number)
            period_end = add_days(end_month, -1)
        elif custom_frequency_unit == "Years":
            period_start = invoice_date.replace(month=1, day=1)
            period_end = invoice_date.replace(
                year=invoice_date.year + custom_frequency_number - 1, month=12, day=31
            )
        else:
            # Fallback to monthly
            period_start = invoice_date.replace(day=1)
            end_month = add_months(period_start, 1)
            period_end = add_days(end_month, -1)

        return period_start, period_end


def calculate_coverage_end(
    billing_frequency: str,
    coverage_start,
    custom_frequency_number: int = None,
    custom_frequency_unit: str = None,
) -> date:
    """
    Calculate the end of a billing period that RUNS FROM coverage_start.

    Distinct from calculate_billing_period(), which returns the calendar period
    surrounding a date. This one runs a full period forward from a given start, which
    is how the coverage sequence is actually built: each period begins the day after
    the previous one ended.

    Args:
        billing_frequency: Daily, Weekly, Monthly, Quarterly, Semi-Annual, Annual or Custom
        coverage_start: First day of the period
        custom_frequency_number: Period length for Custom frequency
        custom_frequency_unit: Days, Weeks, Months or Years for Custom frequency

    Returns:
        date: Last day of the period (inclusive)

    Raises:
        UnknownBillingFrequency: billing_frequency is blank or not one of the options.
    """
    require_known_billing_frequency(billing_frequency)
    coverage_start = getdate(coverage_start)

    if billing_frequency == "Daily":
        return coverage_start
    elif billing_frequency == "Weekly":
        return add_days(coverage_start, 6)  # 7 days total
    elif billing_frequency == "Monthly":
        return add_days(add_months(coverage_start, 1), -1)
    elif billing_frequency == "Quarterly":
        return add_days(add_months(coverage_start, 3), -1)
    elif billing_frequency == "Semi-Annual":
        return add_days(add_months(coverage_start, 6), -1)
    elif billing_frequency == "Annual":
        return add_days(add_months(coverage_start, 12), -1)
    elif billing_frequency == "Custom":
        if not custom_frequency_number or custom_frequency_number < 1:
            return add_days(add_months(coverage_start, 1), -1)  # Default to monthly

        if custom_frequency_unit == "Days":
            return add_days(coverage_start, custom_frequency_number - 1)
        elif custom_frequency_unit == "Weeks":
            return add_days(coverage_start, custom_frequency_number * 7 - 1)
        elif custom_frequency_unit == "Months":
            return add_days(add_months(coverage_start, custom_frequency_number), -1)
        elif custom_frequency_unit == "Years":
            return add_days(add_months(coverage_start, custom_frequency_number * 12), -1)
        else:
            return add_days(add_months(coverage_start, 1), -1)  # Default to monthly


# A period that legitimately runs from a member's join date, rolled forward once per
# generation cycle, could in principle need many steps to reach a far-future
# coverage_start. Daily billing needs ~365 steps a year, so this only trips on
# genuinely nonsensical inputs (mirrors coverage_calculator.MAX_PERIOD_ROLL_STEPS).
MAX_ANCHOR_ROLL_STEPS = 10000


def is_coverage_start_anchored(
    coverage_start,
    billing_frequency: str,
    anchor_date=None,
    previous_coverage_end=None,
    custom_frequency_number: int = None,
    custom_frequency_unit: str = None,
) -> bool:
    """
    Check whether coverage_start is anchored to the member's own running-period
    cycle (#882/#884/#890), not merely one period long.

    Under the running-period billing model (see calculate_coverage_end above), a
    generated period's coverage_start must be either:
      - the day after the member's previous coverage period ended (previous_coverage_end
        given), or
      - the member's own cycle anchor (e.g. Membership.start_date), or that anchor
        rolled forward by whole periods (no previous coverage - first period).

    A coverage_start that sits on a calendar boundary (1st of month, 1 January, a
    quarter start) instead of the member's own cycle is a period-generation defect
    even when the period's LENGTH matches one billing period exactly - which is why
    this checks the START, not the length.

    Args:
        coverage_start: Proposed coverage period start
        billing_frequency: Daily, Weekly, Monthly, Quarterly, Semi-Annual, Annual or Custom
        anchor_date: The member's own cycle anchor, used only when
            previous_coverage_end is None
        previous_coverage_end: End date of the member's most recent coverage period,
            if one exists - takes priority over anchor_date when both are given
        custom_frequency_number: Period length for Custom frequency
        custom_frequency_unit: Days, Weeks, Months or Years for Custom frequency

    Returns:
        bool: True if the invariant holds, or if there is no anchor to check against
        (neither previous_coverage_end nor anchor_date given - nothing to violate).
    """
    coverage_start = getdate(coverage_start)

    if previous_coverage_end is not None:
        return coverage_start == add_days(getdate(previous_coverage_end), 1)

    if anchor_date is None:
        return True

    period_start = getdate(anchor_date)
    if coverage_start < period_start:
        return False
    if coverage_start == period_start:
        return True

    for _ in range(MAX_ANCHOR_ROLL_STEPS):
        period_end = calculate_coverage_end(
            billing_frequency, period_start, custom_frequency_number, custom_frequency_unit
        )
        next_start = add_days(period_end, 1)
        if next_start == coverage_start:
            return True
        if next_start > coverage_start:
            return False
        period_start = next_start

    return False


def assert_coverage_start_anchored(
    coverage_start,
    billing_frequency: str,
    anchor_date=None,
    previous_coverage_end=None,
    custom_frequency_number: int = None,
    custom_frequency_unit: str = None,
) -> None:
    """
    Hard-failing counterpart to is_coverage_start_anchored(), for tests that need
    to fail rather than assert on a boolean.

    Raises:
        AssertionError: with the offending coverage_start and what it should have
            been, if the invariant does not hold.
    """
    if is_coverage_start_anchored(
        coverage_start,
        billing_frequency,
        anchor_date=anchor_date,
        previous_coverage_end=previous_coverage_end,
        custom_frequency_number=custom_frequency_number,
        custom_frequency_unit=custom_frequency_unit,
    ):
        return

    if previous_coverage_end is not None:
        expected = add_days(getdate(previous_coverage_end), 1)
        raise AssertionError(
            f"coverage_start {getdate(coverage_start)} is not anchored to the member's cycle: "
            f"expected {expected} (the day after previous coverage end {getdate(previous_coverage_end)})"
        )

    raise AssertionError(
        f"coverage_start {getdate(coverage_start)} is not anchored to the member's cycle: "
        f"not reachable from anchor {getdate(anchor_date)} by whole {billing_frequency} periods"
    )


def derive_coverage_from_invoice_data(
    posting_date, last_invoice_date=None, next_invoice_date=None, billing_frequency=None
):
    """
    Derive coverage period from invoice and schedule dates when explicit coverage dates are missing.

    Includes comprehensive validation to prevent silent failures and ensure reliable results.

    Args:
        posting_date: Invoice posting date (required)
        last_invoice_date: Previous invoice date from schedule (optional)
        next_invoice_date: Next invoice date from schedule (optional)
        billing_frequency: Billing frequency for period calculation (optional)

    Returns:
        tuple: (start_date, end_date) for the coverage period

    Raises:
        ValueError: If unable to derive valid coverage dates
    """
    # Input validation
    if not posting_date:
        raise ValueError("posting_date is required for coverage derivation")

    try:
        posting_date = getdate(posting_date)
    except Exception as e:
        raise ValueError(f"Invalid posting_date format: {posting_date} - {str(e)}")

    # Validate billing frequency
    valid_frequencies = ["Daily", "Weekly", "Monthly", "Quarterly", "Semi-Annual", "Annual", "Custom"]
    if billing_frequency and billing_frequency not in valid_frequencies:
        frappe.log_error(
            f"Unknown billing frequency '{billing_frequency}' for coverage derivation, using fallback logic",
            "Coverage Derivation Warning",
        )
        billing_frequency = None

    # Determine coverage start date with validation
    coverage_start = None
    if last_invoice_date:
        try:
            last_date = getdate(last_invoice_date)
            coverage_start = add_days(last_date, 1)

            # Sanity check: coverage start shouldn't be too far in the future from posting date
            if coverage_start > add_days(posting_date, 365):
                frappe.log_error(
                    f"Suspicious coverage start derivation: last_invoice_date={last_invoice_date}, "
                    f"posting_date={posting_date}, derived start={coverage_start}. Using posting date instead.",
                    "Coverage Derivation Warning",
                )
                coverage_start = posting_date

            # Gap detection: if coverage would start too far in the past, reset forward to posting date.
            # Threshold scales to the schedule's own billing period (30 for Monthly, 7 for
            # Weekly, etc.) - a flat 30-day threshold let more than 4 Weekly periods pass
            # as "not a gap" while treating a single normal Monthly cycle as suspicious.
            gap_days = (posting_date - coverage_start).days
            max_gap_days = get_nominal_period_days(billing_frequency)

            if gap_days > max_gap_days:
                frappe.log_error(
                    f"Large coverage gap detected: {gap_days} days between last invoice coverage "
                    f"({last_invoice_date}) and posting date ({posting_date}). "
                    f"Resetting forward - coverage will start from posting date.",
                    "Coverage Gap Reset",
                )
                coverage_start = posting_date
        except Exception as e:
            frappe.log_error(
                f"Failed to parse last_invoice_date '{last_invoice_date}': {str(e)}. Using posting date.",
                "Coverage Derivation Warning",
            )
            coverage_start = posting_date
    else:
        # Fallback: coverage starts at posting date
        coverage_start = posting_date

    # Calculate coverage end based on billing frequency with validation
    coverage_end = None

    try:
        if billing_frequency == "Daily":
            coverage_end = coverage_start
        elif billing_frequency == "Weekly":
            coverage_end = add_days(coverage_start, 6)
        elif billing_frequency == "Monthly":
            coverage_end = add_days(add_months(coverage_start, 1), -1)
        elif billing_frequency == "Quarterly":
            coverage_end = add_days(add_months(coverage_start, 3), -1)
        elif billing_frequency == "Semi-Annual":
            coverage_end = add_days(add_months(coverage_start, 6), -1)
        elif billing_frequency == "Annual":
            coverage_end = add_days(add_months(coverage_start, 12), -1)
        else:
            # Unknown frequency - use next_invoice_date if available, otherwise assume monthly
            if next_invoice_date:
                try:
                    next_date = getdate(next_invoice_date)
                    coverage_end = add_days(next_date, -1)

                    # Validation: next invoice date should be after coverage start
                    if coverage_end <= coverage_start:
                        frappe.log_error(
                            f"Invalid coverage period derived from next_invoice_date: "
                            f"start={coverage_start}, end={coverage_end}. Using monthly fallback.",
                            "Coverage Derivation Warning",
                        )
                        coverage_end = add_days(add_months(coverage_start, 1), -1)
                except Exception as e:
                    frappe.log_error(
                        f"Failed to parse next_invoice_date '{next_invoice_date}': {str(e)}. Using monthly fallback.",
                        "Coverage Derivation Warning",
                    )
                    coverage_end = add_days(add_months(coverage_start, 1), -1)
            else:
                # Final fallback: assume monthly
                coverage_end = add_days(add_months(coverage_start, 1), -1)
    except Exception as e:
        frappe.log_error(
            f"Error calculating coverage end for frequency '{billing_frequency}': {str(e)}. Using monthly fallback.",
            "Coverage Derivation Error",
        )
        coverage_end = add_days(add_months(coverage_start, 1), -1)

    # Final validation
    if not coverage_start or not coverage_end:
        raise ValueError(f"Failed to derive valid coverage dates: start={coverage_start}, end={coverage_end}")

    # Daily is the one frequency whose period is a single day (coverage_end ==
    # coverage_start by construction - see the "Daily" branch above and
    # calculate_coverage_end()/calculate_billing_period() in this module, which
    # agree). Every other frequency adds a positive offset, so this only loosens
    # the check for Daily; mirrors the same start == end carve-out in
    # coverage_calculator.py's calculate_next_coverage_period().
    if coverage_end < coverage_start or (coverage_end == coverage_start and billing_frequency != "Daily"):
        raise ValueError(
            f"Invalid coverage period: end date ({coverage_end}) must be after start date ({coverage_start})"
        )

    # Sanity check: coverage period shouldn't exceed 2 years
    if (coverage_end - coverage_start) > timedelta(days=730):
        frappe.log_error(
            f"Suspiciously long coverage period derived: {coverage_start} to {coverage_end} "
            f"({(coverage_end - coverage_start).days} days). This may indicate a data issue.",
            "Coverage Derivation Warning",
        )

    return coverage_start, coverage_end


# The billing period whose memberships get NO dues schedule (maintainer ruling on
# #4022, 2026-12-17; built on every creation path in #4450). Custom, blank and every
# other period are billed as before.
NO_DUES_SCHEDULE_BILLING_PERIOD = "Lifetime"

# The same predicate for a SQL WHERE clause: ``<alias>.membership_type NOT IN`` this.
NO_DUES_SCHEDULE_TYPES_SQL = (
    "(SELECT lt.name FROM `tabMembership Type` lt "
    f"WHERE lt.billing_period = '{NO_DUES_SCHEDULE_BILLING_PERIOD}')"
)


# The start a member's periods are counted from, over the rows ``ms`` of `tabMembership`: the earliest
# ordinary one. A Lifetime membership has no periods; its start counts only when there is nothing else.
FIRST_BILLABLE_START_SQL = f"""COALESCE(
        MIN(CASE WHEN ms.membership_type NOT IN {NO_DUES_SCHEDULE_TYPES_SQL} THEN ms.start_date END),
        MIN(ms.start_date))"""


def first_billable_membership_start(member_name):
    """The start date a member's first period runs from (active, submitted memberships), or None."""
    return frappe.db.sql(
        f"""
        SELECT {FIRST_BILLABLE_START_SQL}
        FROM `tabMembership` ms
        WHERE ms.member = %s AND ms.status = 'Active' AND ms.docstatus = 1
        """,
        (member_name,),
    )[0][0]


def membership_type_has_no_dues_schedule(membership_type) -> bool:
    """True when this Membership Type's billing period is Lifetime: a member of it is billed once."""
    if not membership_type:
        return False
    return (
        frappe.db.get_value("Membership Type", membership_type, "billing_period")
        == NO_DUES_SCHEDULE_BILLING_PERIOD
    )


def no_dues_schedule_message(membership_type) -> str:
    """The one sentence every path uses to say why a Lifetime membership has no schedule, and what to do."""
    from frappe import _  # local: two loops in this module use `_` as their variable

    return _(
        "Membership type '{0}' has billing period {1}: a Lifetime membership is not billed through a "
        "dues schedule. Nothing needs to be done: the member pays no dues."
    ).format(membership_type, NO_DUES_SCHEDULE_BILLING_PERIOD)
