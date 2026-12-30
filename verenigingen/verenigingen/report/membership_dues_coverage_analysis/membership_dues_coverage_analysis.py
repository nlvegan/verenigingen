# Copyright (c) 2025, Verenigingen and contributors
# For license information, please see license.txt

import json
from datetime import datetime, timedelta

import frappe
from frappe import _
from frappe.utils import add_days, cint, date_diff, flt, getdate, today

from verenigingen.services.billing.billing_period_calculator import (
    MAX_ANCHOR_ROLL_STEPS,
    NO_DUES_SCHEDULE_TYPES_SQL,
    UnknownBillingFrequency,
    calculate_coverage_end,
    require_known_billing_frequency,
)
from verenigingen.services.billing.coverage_overlap_detector import find_overlapping_invoices
from verenigingen.services.billing.eligibility_checker import (
    free_days_before_end,
    pending_end_of_period_date,
)
from verenigingen.services.billing.never_invoiced_rule import (
    has_own_submitted_invoice,
    own_submitted_spans,
    unattributed_coverage,
)
from verenigingen.utils.member_utils import member_solely_holds_customer
from verenigingen.utils.secure_operations import secure_document_operation
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    development_only_api,
    high_security_api,
    standard_api,
)
from verenigingen.utils.security.permission_existence_guard import (
    require_record_permission,
    scope_condition_for_alias,
)
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, atomic_status_transition
from verenigingen.utils.validation_utilities import DateRangeValidator, validate_document_exists


def get_filters():
    """Define available filters for the report"""
    return [
        {
            "fieldname": "chapter",
            "label": _("Chapter"),
            "fieldtype": "Link",
            "options": "Chapter",
            "width": 150,
        },
        {
            "fieldname": "member",
            "label": _("Member"),
            "fieldtype": "Link",
            "options": "Member",
            "width": 150,
        },
        {
            "fieldname": "from_date",
            "label": _("From Date"),
            "fieldtype": "Date",
            "default": add_days(today(), -365),
        },
        {
            "fieldname": "to_date",
            "label": _("To Date"),
            "fieldtype": "Date",
            "default": today(),
        },
        {
            "fieldname": "billing_frequency",
            "label": _("Billing Frequency"),
            "fieldtype": "Select",
            "options": "\nDaily\nWeekly\nMonthly\nQuarterly\nSemi-Annual\nAnnual\nCustom",
        },
        {
            "fieldname": "gap_severity",
            "label": _("Gap Severity"),
            "fieldtype": "Select",
            "options": "\nMinor\nModerate\nSignificant\nCritical",
        },
        {
            "fieldname": "show_only_gaps",
            "label": _("Show Only Members with Gaps"),
            "fieldtype": "Check",
        },
        {
            "fieldname": "show_only_catchup_required",
            "label": _("Show Only Members Requiring Catch-up"),
            "fieldtype": "Check",
        },
        {
            "fieldname": "show_only_not_billed",
            "label": _("Show Only Members Whose Past Periods Are Not Billed"),
            "fieldtype": "Check",
        },
    ]


def execute(filters=None):
    """Main report execution function"""
    if not filters:
        filters = {}

    # Validate input filters
    try:
        validate_filters(filters)
    except Exception as e:
        frappe.throw(_("Invalid filters: {0}").format(str(e)))

    columns = get_columns()
    data = get_data(filters)

    return columns, data


def validate_filters(filters):
    """Validate input filters to prevent issues"""

    # Validate date range
    if filters.get("from_date") and filters.get("to_date"):
        from_date = getdate(filters["from_date"])
        to_date = getdate(filters["to_date"])

        if from_date > to_date:
            raise ValueError("From date cannot be after to date")

        # Prevent overly large date ranges using standardized validation
        date_result = DateRangeValidator.validate_date_range(
            from_date, to_date, max_duration_days=365 * 5, allow_past_start=True, throw_on_error=False
        )
        if not date_result.get("valid"):
            raise ValueError(date_result.get("message", "Date range too large (maximum 5 years)"))

    # Validate member exists if specified using standardized validator
    if filters.get("member"):
        try:
            validate_document_exists("Member", filters["member"])
        except Exception:
            raise ValueError(f"Member {filters['member']} does not exist")

    # Validate chapter exists if specified using standardized validator
    if filters.get("chapter"):
        try:
            validate_document_exists("Chapter", filters["chapter"])
        except Exception:
            raise ValueError(f"Chapter {filters['chapter']} does not exist")

    # Validate billing frequency
    if filters.get("billing_frequency"):
        valid_frequencies = ["Daily", "Weekly", "Monthly", "Quarterly", "Semi-Annual", "Annual", "Custom"]
        if filters["billing_frequency"] not in valid_frequencies:
            raise ValueError(f"Invalid billing frequency: {filters['billing_frequency']}")

    # Validate gap severity
    if filters.get("gap_severity"):
        valid_severities = ["Minor", "Moderate", "Significant", "Critical"]
        if filters["gap_severity"] not in valid_severities:
            raise ValueError(f"Invalid gap severity: {filters['gap_severity']}")


def get_columns():
    """Define report columns"""
    return [
        # Member Information
        {"fieldname": "member", "label": _("Member"), "fieldtype": "Link", "options": "Member", "width": 120},
        {"fieldname": "member_name", "label": _("Member Name"), "fieldtype": "Data", "width": 200},
        {"fieldname": "membership_start", "label": _("Membership Start"), "fieldtype": "Date", "width": 120},
        {"fieldname": "membership_status", "label": _("Status"), "fieldtype": "Data", "width": 100},
        # Coverage Analysis
        {"fieldname": "total_active_days", "label": _("Total Active Days"), "fieldtype": "Int", "width": 120},
        {"fieldname": "covered_days", "label": _("Covered Days"), "fieldtype": "Int", "width": 120},
        {"fieldname": "gap_days", "label": _("Gap Days"), "fieldtype": "Int", "width": 100},
        {"fieldname": "coverage_percentage", "label": _("Coverage %"), "fieldtype": "Percent", "width": 100},
        # Gap Details
        {"fieldname": "current_gaps", "label": _("Current Gaps"), "fieldtype": "Small Text", "width": 300},
        {
            "fieldname": "unpaid_coverage",
            "label": _("Unpaid Coverage Days"),
            "fieldtype": "Int",
            "width": 150,
        },
        {
            "fieldname": "outstanding_amount",
            "label": _("Outstanding Amount"),
            "fieldtype": "Currency",
            "width": 120,
        },
        # Billing Information
        {
            "fieldname": "billing_frequency",
            "label": _("Billing Frequency"),
            "fieldtype": "Data",
            "width": 120,
        },
        {"fieldname": "dues_rate", "label": _("Dues Rate"), "fieldtype": "Currency", "width": 100},
        {"fieldname": "last_invoice_date", "label": _("Last Invoice"), "fieldtype": "Date", "width": 120},
        {"fieldname": "next_invoice_due", "label": _("Next Invoice Due"), "fieldtype": "Date", "width": 120},
        # Catch-up Information
        {
            "fieldname": "catchup_required",
            "label": _("Catch-up Required"),
            "fieldtype": "Check",
            "width": 100,
        },
        {
            "fieldname": "catchup_attention",
            "label": _("Catch-up Needs Attention"),
            "fieldtype": "Check",
            "width": 100,
        },
        {"fieldname": "catchup_amount", "label": _("Catch-up Amount"), "fieldtype": "Currency", "width": 120},
        {
            "fieldname": "catchup_periods",
            "label": _("Catch-up Periods"),
            "fieldtype": "Small Text",
            "width": 200,
        },
        # Periods before the schedule's anchor that were decided not to be billed
        {
            "fieldname": "first_billed_period",
            "label": _("First Billed Period"),
            "fieldtype": "Date",
            "width": 120,
        },
        {
            "fieldname": "periods_not_billed",
            "label": _("Periods Not Billed"),
            "fieldtype": "Int",
            "width": 110,
        },
        {
            "fieldname": "not_billed_amount",
            "label": _("Amount Not Billed"),
            "fieldtype": "Currency",
            "width": 120,
        },
    ]


def get_data(filters):
    """Get report data"""

    # Build conditions based on filters
    conditions, params = build_conditions(filters)

    # Raw SQL bypasses permission_query_conditions: only the members this caller may read (#965).
    member_scope = scope_condition_for_alias("Member", "m")
    if member_scope:
        conditions = f"({conditions}) AND {member_scope}"

    # Get active members with their membership information
    # Note: DISTINCT is used because members can belong to multiple chapters
    # When filtering by chapter, we want each member only once
    members_data = frappe.db.sql(
        f"""
        SELECT DISTINCT
            m.name as member,
            m.full_name as member_name,
            m.status as membership_status,
            m.customer,
            mb.start_date as membership_start,
            mb.cancellation_date as membership_end,
            mds.name as dues_schedule,
            mds.billing_frequency,
            mds.dues_rate,
            mds.last_invoice_date,
            mds.next_invoice_date as next_invoice_due,
            mds.status as schedule_status
        FROM `tabMember` m
        LEFT JOIN `tabMembership` mb ON mb.member = m.name AND mb.status = 'Active' AND mb.docstatus = 1
        LEFT JOIN `tabMembership Dues Schedule` mds ON mds.member = m.name AND mds.status = 'Active'
        LEFT JOIN `tabChapter Member` cm ON cm.member = m.name AND cm.parenttype = 'Chapter' AND cm.enabled = 1
            AND cm.status != 'Pending'
        WHERE {conditions}
        ORDER BY m.name
    """,
        params,
        as_dict=True,
    )

    data = []

    for member_data in members_data:
        try:
            # Calculate coverage analysis for this member
            coverage_analysis = calculate_coverage_timeline(
                member_data["member"], filters.get("from_date"), filters.get("to_date")
            )

            # Build row data
            row = build_member_row(member_data, coverage_analysis)

            # Apply filters that require calculated data
            if should_include_row(row, filters):
                data.append(row)

        except Exception as e:
            # Log error and continue with next member
            frappe.log_error(
                f"Error processing member {member_data['member']}: {str(e)}", "Dues Coverage Report"
            )
            continue

    return data


def build_conditions(filters):
    """Build SQL WHERE conditions from filters with parameter placeholders"""
    conditions = ["m.status = 'Active'"]
    params = []

    if filters.get("member"):
        conditions.append("m.name = %s")
        params.append(filters["member"])

    if filters.get("chapter"):
        conditions.append("cm.parent = %s")
        params.append(filters["chapter"])

    if filters.get("billing_frequency"):
        conditions.append("mds.billing_frequency = %s")
        params.append(filters["billing_frequency"])

    # gap_severity is filtered after calculation

    return " AND ".join(conditions), params


def should_include_row(row, filters):
    """Check if row should be included based on calculated data filters"""

    # Filter by gap severity
    if filters.get("gap_severity"):
        if not row["current_gaps"] or row["current_gaps"] == "No gaps":
            return False
        if filters["gap_severity"] not in row["current_gaps"]:
            return False

    # Show only members with gaps
    if filters.get("show_only_gaps"):
        if row["gap_days"] == 0:
            return False

    # Show only members requiring catch-up
    if filters.get("show_only_catchup_required"):
        # A refused member or a held-back period is not "nothing to do": keep it visible
        if not row["catchup_required"] and not row["catchup_attention"]:
            return False

    # Show only members whose past periods were decided not to be billed (the treasurer's list)
    if filters.get("show_only_not_billed") and not row["on_not_billed_list"]:
        return False

    return True


def calculate_coverage_timeline(member_name, from_date=None, to_date=None):
    """
    Calculate comprehensive coverage timeline for a member
    Returns detailed coverage analysis including gaps and catch-up requirements
    """

    try:
        # Get member information
        if not frappe.db.exists("Member", member_name):
            frappe.log_error(f"Member {member_name} does not exist", "Coverage Timeline Calculation")
            return get_empty_coverage_analysis()

        member = frappe.get_doc("Member", member_name)

        if not member.customer:
            # A member without a customer record simply has no invoices/coverage
            # to analyse yet. This is a normal data condition (e.g. members who
            # have never been billed), NOT an error — logging it to the Error Log
            # would spam ~one row per such member on every full report run.
            frappe.logger("dues_coverage").debug(f"Member {member_name} has no customer record")
            return get_empty_coverage_analysis()

        # Get membership periods
        membership_periods = get_membership_periods(member_name, from_date, to_date)

        if not membership_periods:
            return get_empty_coverage_analysis()

    except Exception as e:
        frappe.log_error(
            f"Error in calculate_coverage_timeline for {member_name}: {str(e)}",
            "Coverage Timeline Calculation",
        )
        return get_empty_coverage_analysis()

    # Get all invoices with coverage dates for this member
    invoices = get_member_invoices_with_coverage(member.customer, from_date, to_date)

    # Build comprehensive coverage analysis
    timeline = []
    all_gaps = []
    total_active_days = 0
    total_covered_days = 0
    total_unpaid_days = 0
    total_outstanding = 0

    for membership_start, membership_end in membership_periods:
        # Calculate active days for this period
        period_active_days = date_diff(membership_end, membership_start) + 1
        total_active_days += period_active_days

        # Build coverage map for this membership period
        period_coverage = build_period_coverage_map(invoices, membership_start, membership_end)
        timeline.extend(period_coverage)

        # Calculate covered days for this period
        period_covered_days = sum(
            [date_diff(cov["coverage_end"], cov["coverage_start"]) + 1 for cov in period_coverage]
        )
        total_covered_days += period_covered_days

        # Calculate unpaid coverage days
        period_unpaid_days = sum(
            [
                date_diff(cov["coverage_end"], cov["coverage_start"]) + 1
                for cov in period_coverage
                if cov["payment_status"] != "Paid"
            ]
        )
        total_unpaid_days += period_unpaid_days

        # Calculate outstanding amounts
        period_outstanding = sum(
            [flt(cov["outstanding_amount"]) for cov in period_coverage if cov["payment_status"] != "Paid"]
        )
        total_outstanding += period_outstanding

        # Identify gaps in this period (includes both missing coverage and billing pattern issues)
        period_gaps = identify_coverage_gaps(period_coverage, membership_start, membership_end, member_name)
        all_gaps.extend(period_gaps)

        # Also identify billing pattern inconsistencies
        billing_inconsistencies = identify_billing_pattern_issues(
            period_coverage, membership_start, membership_end, member_name
        )
        all_gaps.extend(billing_inconsistencies)

    # Calculate catch-up requirements
    held_back = get_held_back_span(member_name)
    catchup_analysis = calculate_catchup_requirements(member_name, all_gaps, held_back)
    catchup_analysis["held_back"] = held_back

    # Build final analysis
    total_gap_days = sum([gap["gap_days"] for gap in all_gaps])
    coverage_percentage = (total_covered_days / total_active_days * 100) if total_active_days > 0 else 0

    return {
        "timeline": timeline,
        "gaps": all_gaps,
        "stats": {
            "total_active_days": total_active_days,
            "covered_days": total_covered_days,
            "gap_days": total_gap_days,
            "coverage_percentage": coverage_percentage,
            "unpaid_coverage_days": total_unpaid_days,
            "outstanding_amount": total_outstanding,
        },
        "catchup": catchup_analysis,
    }


def get_membership_periods(member_name, from_date=None, to_date=None):
    """Get all membership periods for a member within date range"""

    # A Lifetime membership is paid once, so it has no billing periods to be missing (#4450).
    conditions = [
        "mb.member = %s",
        "mb.docstatus = 1",
        f"mb.membership_type NOT IN {NO_DUES_SCHEDULE_TYPES_SQL}",
    ]
    params = [member_name]

    if from_date:
        conditions.append("(mb.cancellation_date IS NULL OR mb.cancellation_date >= %s)")
        params.append(from_date)

    if to_date:
        conditions.append("mb.start_date <= %s")
        params.append(to_date)

    memberships = frappe.db.sql(
        f"""
        SELECT mb.start_date, mb.cancellation_date as end_date
        FROM `tabMembership` mb
        WHERE {' AND '.join(conditions)}
        ORDER BY mb.start_date
    """,
        params,
        as_dict=True,
    )

    periods = []
    for membership in memberships:
        start_date = getdate(membership["start_date"])
        end_date = getdate(membership["end_date"]) if membership["end_date"] else getdate(today())

        # Apply date range filters
        if from_date:
            start_date = max(start_date, getdate(from_date))
        if to_date:
            end_date = min(end_date, getdate(to_date))

        if start_date <= end_date:
            periods.append((start_date, end_date))

    return periods


def get_member_invoices_with_coverage(customer, from_date=None, to_date=None):
    """Get all invoices with coverage information for a customer"""

    conditions = ["si.customer = %s", "si.docstatus = 1", "si.custom_coverage_start_date IS NOT NULL"]
    params = [customer]

    if from_date:
        conditions.append("si.custom_coverage_end_date >= %s")
        params.append(from_date)

    if to_date:
        conditions.append("si.custom_coverage_start_date <= %s")
        params.append(to_date)

    return frappe.db.sql(
        f"""
        SELECT
            si.name as invoice,
            si.posting_date,
            si.status,
            si.grand_total,
            si.outstanding_amount,
            si.custom_coverage_start_date as coverage_start,
            si.custom_coverage_end_date as coverage_end,
            CASE
                WHEN si.outstanding_amount = 0 THEN 'Paid'
                WHEN si.status = 'Overdue' THEN 'Overdue'
                ELSE 'Outstanding'
            END as payment_status
        FROM `tabSales Invoice` si
        WHERE {' AND '.join(conditions)}
        ORDER BY si.custom_coverage_start_date
    """,
        params,
        as_dict=True,
    )


def build_period_coverage_map(invoices, period_start, period_end):
    """Build coverage map for a specific membership period"""

    coverage_map = []

    for invoice in invoices:
        coverage_start = getdate(invoice["coverage_start"])
        coverage_end = getdate(invoice["coverage_end"])

        # Clip coverage to membership period
        clipped_start = max(coverage_start, period_start)
        clipped_end = min(coverage_end, period_end)

        # Only include if there's actual overlap
        if clipped_start <= clipped_end:
            coverage_map.append(
                {
                    "invoice": invoice["invoice"],
                    "coverage_start": clipped_start,
                    "coverage_end": clipped_end,
                    "payment_status": invoice["payment_status"],
                    "amount": flt(invoice["grand_total"]),
                    "outstanding_amount": flt(invoice["outstanding_amount"]),
                    "posting_date": invoice["posting_date"],
                }
            )

    # Sort by coverage start date
    coverage_map.sort(key=lambda x: x["coverage_start"])

    # Remove overlaps (keep earliest invoice for overlapping periods)
    deduplicated_coverage = []
    for coverage in coverage_map:
        # Check if this coverage overlaps with any existing coverage
        overlaps = False
        for existing in deduplicated_coverage:
            if (
                coverage["coverage_start"] <= existing["coverage_end"]
                and coverage["coverage_end"] >= existing["coverage_start"]
            ):
                overlaps = True
                break

        if not overlaps:
            deduplicated_coverage.append(coverage)

    return deduplicated_coverage


def identify_coverage_gaps(coverage_map, period_start, period_end, member_name=None):
    """Identify gaps in coverage within a membership period, including missing expected invoices"""

    gaps = []
    current_date = period_start

    # Get membership type to understand expected billing pattern
    expected_billing_frequency = (
        get_expected_billing_frequency(member_name, period_start, period_end) if member_name else None
    )

    for coverage in coverage_map:
        coverage_start = coverage["coverage_start"]

        # Check for gap before this coverage period
        if current_date < coverage_start:
            gap_days = date_diff(coverage_start, current_date)
            gap_type = classify_gap_type(gap_days)

            # Enhance gap classification if we know the expected billing frequency
            if expected_billing_frequency:
                gap_type = classify_gap_with_billing_context(gap_days, expected_billing_frequency, gap_type)

            gaps.append(
                {
                    "gap_start": current_date,
                    "gap_end": add_days(coverage_start, -1),
                    "gap_days": gap_days,
                    "gap_type": gap_type,
                    "gap_reason": get_gap_reason(current_date, coverage_start, expected_billing_frequency),
                }
            )

        # Move current date forward
        current_date = max(current_date, add_days(coverage["coverage_end"], 1))

    # Check for gap after last coverage period
    if current_date <= period_end:
        gap_days = date_diff(period_end, current_date) + 1
        gap_type = classify_gap_type(gap_days)

        # Enhance gap classification if we know the expected billing frequency
        if expected_billing_frequency:
            gap_type = classify_gap_with_billing_context(gap_days, expected_billing_frequency, gap_type)

        gaps.append(
            {
                "gap_start": current_date,
                "gap_end": period_end,
                "gap_days": gap_days,
                "gap_type": gap_type,
                "gap_reason": get_gap_reason(
                    current_date, period_end, expected_billing_frequency, is_final_gap=True
                ),
            }
        )

    return gaps


def classify_gap_type(gap_days):
    """Classify gap severity based on number of days"""
    if gap_days <= 7:
        return "Minor"
    elif gap_days <= 30:
        return "Moderate"
    elif gap_days <= 90:
        return "Significant"
    else:
        return "Critical"


# A schedule in any of these states still defines how the member is billed.
# Cancelled (superseded or terminated) and Test schedules do not.
LIVE_SCHEDULE_STATUSES = ["Active", "Paused", "Grace Period", "Suspended", "Payment Plan Active"]


def get_expected_billing_frequency(member_name, period_start, period_end):
    """Get the expected billing frequency for a member during a period.

    The member is billed by their own Membership Dues Schedule, whose template may
    differ from the Membership Type's billing_period (#1909), so the schedule wins
    when it bills this period (see _get_schedule_frequency). A Membership Dues
    Schedule has no start/end window of its own, so its Membership link plus
    "is this the current period" is all that places it in time. Any other period,
    or a member without a live schedule, falls back to that period's Membership
    Type (as members_without_dues_schedule does).
    """

    try:
        # Get membership for this period
        membership = frappe.db.sql(
            """
            SELECT mb.name, mb.membership_type, mb.start_date, mb.cancellation_date
            FROM `tabMembership` mb
            WHERE mb.member = %s
              AND mb.docstatus = 1
              AND mb.start_date <= %s
              AND (mb.cancellation_date IS NULL OR mb.cancellation_date >= %s)
            ORDER BY mb.start_date DESC
            LIMIT 1
        """,
            [member_name, period_end, period_start],
            as_dict=True,
        )

        if not membership:
            return None

        schedule_frequency = _get_schedule_frequency(member_name, membership[0])
        if schedule_frequency:
            return schedule_frequency

        # Get the billing period from membership type
        return frappe.db.get_value("Membership Type", membership[0]["membership_type"], "billing_period")

    except Exception as e:
        frappe.log_error(
            f"Error getting billing frequency for {member_name}: {str(e)}", "Coverage Gap Analysis"
        )
        return None


def _get_schedule_frequency(member_name, membership):
    """billing_frequency of the member's live (non-template) schedule when it bills this period.

    `membership` is the Membership row covering the period. Whether the period is
    CURRENT is read from that Membership's own dates, not from the period handed to
    the report: get_membership_periods clamps the period end to the report's to_date,
    so a past to_date would make the current period look old.

    (a) the schedule is linked to this Membership, or
    (b) the Membership is current (started, and open-ended or ending today or later):
        whatever live schedule the member has is what bills them now, even when it is
        still linked to an older Membership (#1938: a new Membership does not replace it).
    Otherwise None, and the caller falls back to the Membership's Type.
    """
    schedule = frappe.db.get_value(
        "Membership Dues Schedule",
        # is_template is defensive: a template carries no member.
        {"member": member_name, "status": ["in", LIVE_SCHEDULE_STATUSES], "is_template": 0},
        ["membership", "billing_frequency"],
        as_dict=True,
        # A member should have ONE live schedule; if data ever has two, the newest wins.
        order_by="creation desc",
    )
    if not schedule:
        return None
    end = membership["cancellation_date"]
    is_current = getdate(membership["start_date"]) <= getdate(today()) and (
        not end or getdate(end) >= getdate(today())
    )
    if schedule.membership == membership["name"] or is_current:
        return schedule.billing_frequency
    return None


def classify_gap_with_billing_context(gap_days, expected_billing_frequency, base_classification):
    """Enhance gap classification based on expected billing frequency"""

    if not expected_billing_frequency:
        return base_classification

    # For daily billing, any gap is more serious
    if expected_billing_frequency == "Daily":
        if gap_days >= 14:  # Missing 2+ weeks of daily billing
            return "Critical"
        elif gap_days >= 7:  # Missing 1+ week of daily billing
            return "Significant"
        elif gap_days >= 3:  # Missing 3+ days of daily billing
            return "Moderate"
        else:
            return "Minor"

    # For monthly billing, adjust thresholds
    elif expected_billing_frequency == "Monthly":
        if gap_days >= 60:  # Missing 2+ months
            return "Critical"
        elif gap_days >= 35:  # Missing 1+ month
            return "Significant"
        elif gap_days >= 14:  # Half month missing
            return "Moderate"
        else:
            return "Minor"

    # For other frequencies, use base classification but with context
    return base_classification


def get_gap_reason(gap_start, gap_end, expected_billing_frequency, is_final_gap=False):
    """Determine the likely reason for a coverage gap"""

    if not expected_billing_frequency:
        return "No coverage (unknown billing schedule)"

    gap_days = date_diff(gap_end, gap_start) + (0 if is_final_gap else 1)

    if expected_billing_frequency == "Daily":
        if gap_days == 1:
            return "Missing 1 day of daily billing"
        else:
            return f"Missing {gap_days} days of daily billing"

    elif expected_billing_frequency == "Monthly":
        if gap_days < 32:
            return "Partial month gap in monthly billing"
        else:
            months = gap_days // 30
            return f"Missing ~{months} month(s) of monthly billing"

    elif expected_billing_frequency == "Quarterly":
        if gap_days < 90:
            return "Partial quarter gap in quarterly billing"
        else:
            quarters = gap_days // 90
            return f"Missing ~{quarters} quarter(s) of quarterly billing"

    elif expected_billing_frequency == "Annual":
        if gap_days < 365:
            return "Partial year gap in annual billing"
        else:
            years = gap_days // 365
            return f"Missing ~{years} year(s) of annual billing"

    else:
        return f"Coverage gap in {expected_billing_frequency.lower()} billing"


def identify_billing_pattern_issues(coverage_map, period_start, period_end, member_name):
    """Identify periods where billing pattern doesn't match expected membership type"""

    issues = []

    # Get expected billing frequency
    expected_billing_frequency = get_expected_billing_frequency(member_name, period_start, period_end)

    if not expected_billing_frequency or expected_billing_frequency != "Daily":
        # Only check daily billing patterns for now
        return issues

    # For daily billing, we need to check if long-duration invoices are replacing missing daily invoices
    # or if they're legitimate adjustments alongside proper daily invoices

    for coverage in coverage_map:
        coverage_days = date_diff(coverage["coverage_end"], coverage["coverage_start"]) + 1

        # If a single invoice covers more than 7 days for daily billing, investigate further
        if coverage_days > 7:
            # Check if there are other invoices covering individual days within this period
            period_has_daily_invoices = any(
                other_cov
                for other_cov in coverage_map
                if other_cov != coverage
                and other_cov["coverage_start"] >= coverage["coverage_start"]
                and other_cov["coverage_end"] <= coverage["coverage_end"]
                and date_diff(other_cov["coverage_end"], other_cov["coverage_start"]) + 1
                <= 2  # Daily or 2-day invoices
            )

            # If there are no daily invoices for this period, it might be a billing issue
            if not period_has_daily_invoices:
                # Check if this might be a legitimate adjustment or special case
                is_likely_adjustment = (
                    coverage["amount"] < 10
                    or "adjustment"  # Very low amount suggests adjustment
                    in coverage.get("invoice", "").lower()
                    or "correction" in coverage.get("invoice", "").lower()
                )

                if is_likely_adjustment:
                    # This looks like a manual adjustment covering a period that should have daily invoices
                    # Calculate how many daily invoices should have been generated
                    expected_daily_invoices = coverage_days
                    missing_daily_invoices = expected_daily_invoices - 1  # -1 because we have this adjustment

                    if missing_daily_invoices > 0:
                        # Report this as a billing pattern issue
                        issues.append(
                            {
                                "gap_start": coverage["coverage_start"],
                                "gap_end": coverage["coverage_end"],
                                "gap_days": missing_daily_invoices,
                                "gap_type": classify_gap_with_billing_context(
                                    missing_daily_invoices, "Daily", "Moderate"
                                ),
                                "gap_reason": f"Billing schedule misconfiguration: {coverage_days}-day adjustment invoice instead of {expected_daily_invoices} daily invoices (Missing {missing_daily_invoices} invoices)",
                                "issue_type": "billing_pattern_mismatch",
                                "covering_invoice": coverage["invoice"],
                            }
                        )

    return issues


def get_held_back_span(member_name):
    """What the schedule's anchor keeps from being billed, or None.

    The anchor means "never bill before this date", for every route (daily run, the generate button,
    gap fill). `first_billed_period` is the anchor; the button takes nothing earlier.

    Periods that began before today and before the anchor, and that no invoice of the member's own
    covers (see `never_invoiced_rule`), are "not billed (decided)" and go on the treasurer's list.
    For a member who was never invoiced that is every such period; for a member who has invoices it
    is the gaps between and after them, but only while the anchor is still ahead. For an anchor still
    ahead the periods run up to today: the wait from today to the anchor is not past. A reached anchor
    of an invoiced member, or of a rejoiner, holds nothing back.

    Invoices on a shared Customer that name no member are neither proven theirs nor somebody else's:
    only periods after the last day they cover are counted and the row says to check them
    (`unattributed`); a member with nothing left to count stays on the list for that check.
    `listed` is False for a fixed-date plan and for a member whose only active membership is Lifetime
    (paid once, #4450); both are held back the same way but silently.
    """
    schedule = frappe.db.get_value(
        "Membership Dues Schedule",
        {"member": member_name, "status": "Active", "is_template": 0},
        [
            "billing_frequency",
            "custom_frequency_number",
            "custom_frequency_unit",
            "dues_rate",
            "coverage_anchor_date",
            "template_reference",
        ],
        as_dict=True,
    )
    if not schedule or not schedule.coverage_anchor_date or not schedule.billing_frequency:
        return None
    anchor = getdate(schedule.coverage_anchor_date)
    ahead = anchor > getdate(today())
    billable_start = _active_membership_start(member_name, anchor, billable=True)
    start = billable_start or _active_membership_start(member_name, anchor)
    member = frappe.db.get_value("Member", member_name, "customer")
    if not start:
        return None
    solely = member_solely_holds_customer(member_name, member)
    invoiced = has_own_submitted_invoice(member_name, member, before=anchor, solely=solely)
    if invoiced and not ahead:
        return None
    cutoff = min(anchor, getdate(today()))
    check = unattributed_coverage(member_name, member, before=anchor, solely=solely)
    covered = own_submitted_spans(member_name, member, before=anchor, solely=solely) if invoiced else []
    counted_from, periods = _count_periods_before(
        start, cutoff, schedule, after=check and check["end"], covered=covered
    )
    fixed = _is_fixed_date_plan(member_name, schedule.template_reference)
    if not periods and not check:
        return _clamp_only(start, anchor) if ahead else None
    return {
        "start": counted_from or getdate(start),
        "end": add_days(cutoff, -1),
        "first_billed_period": anchor,
        "periods": periods,
        "amount": flt(schedule.dues_rate) * periods,
        "unattributed": check,
        "listed": bool(billable_start) and not fixed,
    }


def _active_membership_start(member_name, before, billable=False):
    """Start of the latest active membership that began before the day `before`, or None. With
    `billable`, Lifetime memberships are left out: they are paid once and have no periods (#4450)."""
    extra = f"AND mb.membership_type NOT IN {NO_DUES_SCHEDULE_TYPES_SQL}" if billable else ""
    rows = frappe.db.sql(
        f"""
        SELECT mb.start_date
        FROM `tabMembership` mb
        WHERE mb.member = %s AND mb.status = 'Active' AND mb.docstatus = 1 AND mb.start_date < %s
            {extra}
        ORDER BY mb.start_date DESC
        LIMIT 1
    """,
        (member_name, before),
    )
    return rows[0][0] if rows else None


def _clamp_only(start, anchor):
    """The anchor stops billing before it; nothing is listed."""
    return {
        "start": getdate(start),
        "end": add_days(anchor, -1),
        "first_billed_period": anchor,
        "periods": 0,
        "amount": 0,
        "unattributed": None,
        "listed": False,
    }


def _count_periods_before(start, cutoff, schedule, after=None, covered=()):
    """(start of the first period counted, number of running periods) from `start` that begin before
    `cutoff`, on a later day than `after` when that is given, and outside every span in `covered`."""
    count, first, period_start = 0, None, getdate(start)
    steps = 0
    while period_start < cutoff and steps < MAX_ANCHOR_ROLL_STEPS:
        steps += 1
        if (after is None or period_start > getdate(after)) and not any(
            getdate(span_start) <= period_start <= getdate(span_end) for span_start, span_end in covered
        ):
            first = first or period_start
            count += 1
        period_start = add_days(
            calculate_coverage_end(
                schedule.billing_frequency,
                period_start,
                schedule.custom_frequency_number,
                schedule.custom_frequency_unit,
            ),
            1,
        )
    return first, count


def _is_fixed_date_plan(member_name, template_name):
    from verenigingen.services.billing.fixed_date_period_anchor import door_plan_of_member

    return bool(door_plan_of_member(frappe.get_doc("Member", member_name), template_name))


def calculate_catchup_requirements(member_name, gaps, held_back=None):
    """Calculate what invoices need to be generated to fill gaps"""

    if not gaps:
        return {"periods": [], "total_amount": 0, "required": False, "summary": "No catch-up required"}

    # Get member's dues schedule
    dues_schedule = frappe.db.get_value(
        "Membership Dues Schedule",
        {"member": member_name, "status": "Active"},
        ["billing_frequency", "dues_rate", "custom_frequency_number", "custom_frequency_unit"],
        as_dict=True,
    )

    if not dues_schedule:
        return {"periods": [], "total_amount": 0, "required": False, "summary": "No active dues schedule"}

    try:
        # a blank or unknown frequency is refused for THIS member, in the row,
        # not guessed as Monthly and not allowed to abort the report for everyone else.
        require_known_billing_frequency(dues_schedule["billing_frequency"])
    except UnknownBillingFrequency as refusal:
        return {
            "periods": [],
            "conflicts": [],
            "total_amount": 0,
            "required": False,
            "error": str(refusal),
            "summary": f"Catch-up refused: {refusal}",
        }

    customer = frappe.db.get_value("Member", member_name, "customer")
    end_bound = _earliest(
        get_billing_end_bound(member_name), _last_start_before_pending_end(member_name, dues_schedule)
    )
    catchup_periods = []
    conflicts = []
    total_catchup_amount = 0

    for gap in gaps:
        gap_start = gap["gap_start"]
        if held_back:
            # Decided not to be billed: nothing before the schedule's anchor. The periods then chain
            # from the anchor, so they stay on the member's own grid whatever the report's date window.
            if getdate(gap["gap_end"]) < held_back["first_billed_period"]:
                continue
            gap_start = max(getdate(gap_start), held_back["first_billed_period"])
        # Calculate periods needed to fill this gap
        periods = calculate_billing_periods_for_gap(
            gap_start,
            gap["gap_end"],
            dues_schedule["billing_frequency"],
            dues_schedule["dues_rate"],
            next_coverage_start=_next_coverage_start_after(customer, gap["gap_end"]),
        )

        for period in periods:
            if end_bound and getdate(period["start"]) > end_bound:
                continue  # not owed: it starts after the member left, or just before the end (#4993)
            if period.get("overlaps_coverage_from"):
                conflicts.append(period)
                continue
            catchup_periods.append(period)
            total_catchup_amount += flt(period["amount"])

    summary = f"{len(catchup_periods)} period(s) needed - {dues_schedule['billing_frequency']} billing"
    if conflicts:
        summary += f"; {len(conflicts)} period(s) not billed because they would overlap later coverage"

    return {
        "periods": catchup_periods,
        "conflicts": conflicts,
        "total_amount": total_catchup_amount,
        "required": len(catchup_periods) > 0,
        "summary": summary,
    }


def _earliest(*dates):
    return min((d for d in dates if d), default=None)


def _last_start_before_pending_end(member_name, dues_schedule):
    """The last day a period may START on before a pending End of Period cancellation, else None.

    The same rule as EligibilityChecker.check_pending_end_of_period_cancellation, which the catch-up
    does not pass through (#4993).
    """
    end = pending_end_of_period_date(member_name)
    if not end:
        return None
    free_days = free_days_before_end(
        dues_schedule["billing_frequency"],
        dues_schedule["custom_frequency_number"],
        dues_schedule["custom_frequency_unit"],
    )
    return getdate(add_days(end, -free_days - 1))


def get_billing_end_bound(member_name):
    """The last day a period may START on, for a member who is leaving; None when there is no bound.

    A member is billed for the period that was paid for, to its end, but no period that starts after
    the end date is owed. The report and the generator share this bound (the generator takes its periods
    from the report's analysis). It does not apply to:
      * a Suspended member, who is still billed (as the eligibility checker decides), or
      * an end date that is not after the start of the member's current membership: the member
        re-joined (a same-day re-join included) and the date is stale. Member validation clears
        the date on the same test (<=), so the two agree.
    """
    member = frappe.db.get_value("Member", member_name, ["member_end_date", "status"], as_dict=True)
    if not member or not member.member_end_date or member.status == "Suspended":
        return None
    latest_start = frappe.db.get_value(
        "Membership",
        {"member": member_name, "docstatus": 1},
        "start_date",
        order_by="start_date desc",
    )
    if latest_start and getdate(member.member_end_date) <= getdate(latest_start):
        return None
    return getdate(member.member_end_date)


def _next_coverage_start_after(customer, after_date):
    """Earliest coverage start of any non-cancelled invoice of the customer after `after_date`.

    Read straight from the invoices, not from the report's date-filtered coverage map: a full
    last catch-up period must not run into coverage the filters happen not to show.
    """
    if not customer:
        return None
    return frappe.db.get_value(
        "Sales Invoice",
        {
            "customer": customer,
            "docstatus": ["!=", 2],
            "custom_coverage_start_date": [">", getdate(after_date)],
        },
        "custom_coverage_start_date",
        order_by="custom_coverage_start_date asc",
    )


def get_book_year_boundaries():
    """
    Get book year start and end month/day from Verenigingen Settings.

    Returns:
        tuple: (start_month, start_day, end_month, end_day)
    """
    settings = frappe.get_single("Verenigingen Settings")
    # ast-skip: Fields verified in verenigingen_settings.json (book_year_start_month, etc.)
    start_month = cint(getattr(settings, "book_year_start_month", 1)) or 1
    start_day = cint(getattr(settings, "book_year_start_day", 1)) or 1
    end_month = cint(getattr(settings, "book_year_end_month", 12)) or 12
    end_day = cint(getattr(settings, "book_year_end_day", 31)) or 31

    return (start_month, start_day, end_month, end_day)


def get_book_year_for_date(ref_date, start_month, start_day):
    """
    Determine which book year a date belongs to.

    For a calendar year book year (Jan 1 - Dec 31), the book year equals the calendar year.
    For a non-calendar book year (e.g., Apr 1 - Mar 31), dates before the start
    belong to the previous book year.

    Args:
        ref_date: The date to check
        start_month: Book year start month (1-12)
        start_day: Book year start day (1-31)

    Returns:
        int: The book year (year number when the book year started)
    """
    ref_date = getdate(ref_date)

    # Create the book year start date for the current calendar year
    try:
        book_year_start_this_year = ref_date.replace(month=start_month, day=start_day)
    except ValueError:
        # Handle edge cases like Feb 30
        import calendar

        max_day = calendar.monthrange(ref_date.year, start_month)[1]
        book_year_start_this_year = ref_date.replace(month=start_month, day=min(start_day, max_day))

    # If ref_date is before the book year start in this calendar year,
    # it belongs to the previous book year
    if ref_date < book_year_start_this_year:
        return ref_date.year - 1
    else:
        return ref_date.year


def get_book_year_end_date(book_year, end_month, end_day):
    """
    Get the end date for a specific book year.

    Args:
        book_year: The book year (year when book year started)
        end_month: Book year end month (1-12)
        end_day: Book year end day (1-31)

    Returns:
        date: The end date of the book year
    """
    import calendar
    from datetime import date as date_type

    # For calendar year (end in Dec), end is same year
    # For non-calendar (e.g., end in Mar), end is next year
    if end_month >= 1 and end_month <= 12:
        # Determine if end month is in same calendar year or next
        # If book year starts in Jan and ends in Dec -> same year
        # If book year starts in Apr and ends in Mar -> next year
        start_month = get_book_year_boundaries()[0]  # Only need start_month for comparison

        if end_month < start_month:
            # End is in next calendar year (e.g., Apr start, Mar end)
            end_year = book_year + 1
        else:
            # End is in same calendar year
            end_year = book_year

        # Handle day overflow
        max_day = calendar.monthrange(end_year, end_month)[1]
        actual_end_day = min(end_day, max_day)

        return date_type(end_year, end_month, actual_end_day)

    # Fallback to Dec 31
    return date_type(book_year, 12, 31)


def split_gap_by_book_year(gap_start, gap_end):
    """
    Split a coverage gap into segments by book year boundaries.

    Args:
        gap_start: Start date of the gap
        gap_end: End date of the gap

    Returns:
        list: List of (segment_start, segment_end, book_year) tuples

    Raises:
        frappe.ValidationError: If book year settings create an impossible configuration
    """
    from datetime import date as date_type

    gap_start = getdate(gap_start)
    gap_end = getdate(gap_end)

    start_month, start_day, end_month, end_day = get_book_year_boundaries()

    # Upfront validation: verify book year settings create a valid ~12 month period
    # Calculate a sample book year to check if configuration is reasonable
    sample_year = gap_start.year
    try:
        sample_start = date_type(sample_year, start_month, start_day)
        # End year depends on whether the period wraps
        sample_end_year = sample_year + 1 if end_month < start_month else sample_year
        sample_end = date_type(sample_end_year, end_month, end_day)
    except ValueError as e:
        frappe.throw(
            _(
                "Invalid book year configuration: {error}. "
                "Please check book_year_start_month/day and book_year_end_month/day in Verenigingen Settings."
            ).format(error=str(e)),
            title=_("Book Year Configuration Error"),
        )

    # Check that the book year period is approximately a year (300-400 days)
    # This catches configurations like Jan 1 - Mar 31 (only 90 days)
    period_days = (sample_end - sample_start).days + 1
    if period_days < 300 or period_days > 400:
        frappe.throw(
            _(
                "Invalid book year configuration: Period from {start_month}/{start_day} to "
                "{end_month}/{end_day} is {days} days (expected ~365 days for a book year). "
                "Please check book_year_start_month/day and book_year_end_month/day in Verenigingen Settings."
            ).format(
                start_month=start_month,
                start_day=start_day,
                end_month=end_month,
                end_day=end_day,
                days=period_days,
            ),
            title=_("Book Year Configuration Error"),
        )

    segments = []
    current_start = gap_start
    max_iterations = 100  # Safety limit to prevent infinite loops

    for _i in range(max_iterations):  # noqa: F841 - _i intentionally unused
        if current_start > gap_end:
            break

        # Determine which book year current_start belongs to
        book_year = get_book_year_for_date(current_start, start_month, start_day)

        # Get the end date of this book year
        book_year_end = get_book_year_end_date(book_year, end_month, end_day)

        # The segment ends at either the book year end or the gap end, whichever is earlier
        segment_end = min(book_year_end, gap_end)

        # Guard: detect invalid book year configuration where end is before start
        if segment_end < current_start:
            frappe.throw(
                _(
                    "Invalid book year configuration in Verenigingen Settings. "
                    "Book year end ({end_month}/{end_day}) creates a period that ends before "
                    "the current date ({current}). Please check book_year_start_month/day "
                    "and book_year_end_month/day settings."
                ).format(
                    end_month=end_month,
                    end_day=end_day,
                    current=current_start.strftime("%Y-%m-%d"),
                ),
                title=_("Book Year Configuration Error"),
            )

        segments.append((current_start, segment_end, book_year))

        # Move to the next day after this segment
        current_start = add_days(segment_end, 1)
    else:
        # Loop exhausted max_iterations - something is wrong
        frappe.throw(
            _(
                "Book year calculation exceeded maximum iterations. "
                "This usually indicates an invalid book year configuration in Verenigingen Settings. "
                "Please verify book_year_start_month/day and book_year_end_month/day create a valid year period."
            ),
            title=_("Book Year Configuration Error"),
        )

    return segments


def calculate_billing_periods_for_gap(
    gap_start, gap_end, billing_frequency, dues_rate, next_coverage_start=None
):
    """Calculate billing periods needed to fill a specific gap.

    Annual, Semi-Annual, Quarterly, Monthly and Weekly periods are rolled forward from
    gap_start via calculate_coverage_end(): this association bills on RUNNING periods
    anchored to the member's own cycle (see CLAUDE.md's "running periods" section), not
    calendar boundaries, and one invoice is one FULL period (#207, #884, #1196). Rolling a
    natural period forward gives exactly one period per period actually missed, whether or
    not it crosses 1 January.

    The last period runs its FULL length even when that is past gap_end: the invoice
    charges the full dues_rate, so a clipped last period was a part period at full price. The
    regular generator carries on from the latest coverage end, so a full last period that
    ends after today does not get billed twice. If `next_coverage_start` (the start of
    coverage that already exists after the gap) falls inside a full period, that period is
    returned with ``overlaps_coverage_from`` set and must not be billed: the caller reports
    it instead of double billing the overlap.

    Daily and Custom still split by book year first (see ``split_gap_by_book_year``) and
    chunk within each segment as one lump per book year. Custom has no natural period length
    available here (the caller does not pass custom_frequency_number/unit), and rolling Daily
    the same way would turn a long gap into one invoice per day, a large behaviour change
    #870 item 2 flags as needing its own design decision (#1196).

    Raises:
        UnknownBillingFrequency: billing_frequency is blank or not one of the options.
    """
    gap_start = getdate(gap_start)
    gap_end = getdate(gap_end)

    require_known_billing_frequency(billing_frequency)

    if billing_frequency in ("Annual", "Semi-Annual", "Quarterly", "Monthly", "Weekly"):
        return _calculate_running_periods(
            gap_start, gap_end, billing_frequency, dues_rate, next_coverage_start
        )

    periods = []
    for segment_start, segment_end, book_year in split_gap_by_book_year(gap_start, gap_end):
        periods.append(
            {
                "start": segment_start,
                "end": segment_end,
                "amount": dues_rate,
                "billing_frequency": billing_frequency,
                "book_year": book_year,
            }
        )

    return periods


def _calculate_running_periods(gap_start, gap_end, billing_frequency, dues_rate, next_coverage_start=None):
    """Roll full running periods forward from gap_start until gap_end is covered.

    Each period runs a full billing_frequency period forward from where the previous one
    ended, via calculate_coverage_end() - the same running-period calculation the dues
    schedule itself uses (billing_period_calculator.py) - instead of snapping to a calendar
    boundary or collapsing into a single lump. By construction, period N's start is always
    period N-1's end + 1 (or gap_start for the first period), so a period can never land on
    a span other than one full billing_frequency period.

    The last period is NOT clipped to gap_end. Each period is labelled with the book
    year its OWN start date falls in, purely for the informational ``book_year`` display key
    (not used to compute period boundaries).
    """
    from verenigingen.services.billing.billing_period_calculator import calculate_coverage_end

    start_month, start_day, _end_month, _end_day = get_book_year_boundaries()
    next_coverage_start = getdate(next_coverage_start) if next_coverage_start else None

    periods = []
    current_start = gap_start

    while current_start <= gap_end:
        period_end = calculate_coverage_end(billing_frequency, current_start)

        period = {
            "start": current_start,
            "end": period_end,
            "amount": dues_rate,
            "billing_frequency": billing_frequency,
            "book_year": get_book_year_for_date(current_start, start_month, start_day),
        }
        if next_coverage_start and period_end >= next_coverage_start:
            period["overlaps_coverage_from"] = next_coverage_start
        periods.append(period)

        current_start = add_days(period_end, 1)

    return periods


def build_member_row(member_data, coverage_analysis):
    """Build a single row of report data for a member"""

    stats = coverage_analysis["stats"]
    gaps = coverage_analysis["gaps"]
    catchup = coverage_analysis["catchup"]

    # Format current gaps for display
    current_gaps_text = format_gaps_for_display(gaps)

    # Format catch-up periods for display
    catchup_periods_text = format_catchup_text(catchup)
    held_back = catchup.get("held_back")
    listed = held_back if held_back and held_back["listed"] else None

    return {
        "member": member_data["member"],
        "member_name": member_data["member_name"],
        "membership_start": member_data["membership_start"],
        "membership_status": member_data["membership_status"],
        "total_active_days": stats["total_active_days"],
        "covered_days": stats["covered_days"],
        "gap_days": stats["gap_days"],
        "coverage_percentage": round(stats["coverage_percentage"], 1),
        "current_gaps": current_gaps_text,
        "unpaid_coverage": stats["unpaid_coverage_days"],
        "outstanding_amount": stats["outstanding_amount"],
        "billing_frequency": member_data.get("billing_frequency", ""),
        "dues_rate": member_data.get("dues_rate", 0),
        "last_invoice_date": member_data.get("last_invoice_date"),
        "next_invoice_due": member_data.get("next_invoice_due"),
        "catchup_required": 1 if catchup["required"] else 0,
        "catchup_attention": 1 if catchup.get("error") or catchup.get("conflicts") else 0,
        "catchup_amount": catchup["total_amount"],
        "catchup_periods": catchup_periods_text,
        "first_billed_period": listed["first_billed_period"] if listed else None,
        "on_not_billed_list": 1 if listed else 0,
        "periods_not_billed": listed["periods"] if listed else 0,
        "not_billed_amount": listed["amount"] if listed else 0,
    }


def format_gaps_for_display(gaps):
    """Format gaps list for display in report"""
    if not gaps:
        return "No gaps"

    gap_strings = []
    for gap in gaps:
        # Include gap reason if available
        reason = gap.get("gap_reason", "")
        if reason:
            gap_str = f"{gap['gap_start']} to {gap['gap_end']} ({gap['gap_days']} days, {gap['gap_type']}) - {reason}"
        else:
            gap_str = f"{gap['gap_start']} to {gap['gap_end']} ({gap['gap_days']} days, {gap['gap_type']})"
        gap_strings.append(gap_str)

    return "; ".join(gap_strings)


def format_catchup_text(catchup):
    """The row's catch-up text: the refusal, or the periods to bill plus any period held back."""
    if catchup.get("error"):
        return _("Catch-up refused: {0}").format(catchup["error"])
    text = _catchup_periods_and_conflicts_text(catchup)
    decided = _not_billed_text(catchup.get("held_back"))
    if not decided:
        return text
    return decided if not catchup["periods"] and not catchup.get("conflicts") else text + " | " + decided


def _catchup_periods_and_conflicts_text(catchup):
    conflicts = catchup.get("conflicts")
    if not conflicts:
        return format_catchup_periods_for_display(catchup["periods"])
    held_back = "; ".join(_conflict_text(c) for c in conflicts)
    if not catchup["periods"]:
        return held_back
    return format_catchup_periods_for_display(catchup["periods"]) + " | " + held_back


def _not_billed_text(held_back):
    """The 'not billed, decided' line (span, number of periods, amount) and, when invoices on a shared
    customer name no member, the instruction to check them."""
    if not held_back or not held_back["listed"]:
        return ""
    parts = []
    if held_back["periods"]:
        parts.append(
            _("Not billed (decided): {0} to {1}, {2} period(s), €{3}").format(
                held_back["start"], held_back["end"], held_back["periods"], held_back["amount"]
            )
        )
    check = held_back.get("unattributed")
    if check:
        parts.append(
            _(
                "Check: invoices without a member name on this customer cover {0} to {1}; they may "
                "belong to this member or to the other member. Set the member on those invoices; "
                "this row is then recalculated."
            ).format(check["start"], check["end"])
        )
        if held_back["periods"]:
            parts[-1] += " " + _("Periods up to {0} are not counted above.").format(check["end"])
    return " | ".join(parts)


def _uncovered_dates(conflict):
    """The days left uncovered: from the period's start to the day before the later coverage."""
    return conflict["start"], add_days(conflict["overlaps_coverage_from"], -1)


def _conflict_text(conflict):
    first, last = _uncovered_dates(conflict)
    return _(
        "Not billed: {0} to {1} is uncovered, but a full period ({2} to {3}) would overlap the coverage "
        "that starts {4}"
    ).format(first, last, conflict["start"], conflict["end"], conflict["overlaps_coverage_from"])


def _conflict_message(member_name, conflict):
    return f"{member_name}: {_conflict_text(conflict)}"


def format_catchup_periods_for_display(periods):
    """Format catch-up periods for display in report"""
    if not periods:
        return "None required"

    period_strings = []
    for period in periods:
        period_str = f"{period['start']} to {period['end']} (€{period['amount']})"
        period_strings.append(period_str)

    return "; ".join(period_strings)


def get_empty_coverage_analysis():
    """Return empty coverage analysis structure"""
    return {
        "timeline": [],
        "gaps": [],
        "stats": {
            "total_active_days": 0,
            "covered_days": 0,
            "gap_days": 0,
            "coverage_percentage": 0,
            "unpaid_coverage_days": 0,
            "outstanding_amount": 0,
        },
        "catchup": {"periods": [], "total_amount": 0, "required": False, "summary": "No analysis available"},
    }


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def generate_catchup_invoices(members: str | list, from_date=None, to_date=None):
    """Generate catch-up invoices for members with coverage gaps"""
    import html
    from datetime import timedelta

    from verenigingen.services.billing.billing_period_calculator import calculate_coverage_end
    from verenigingen.services.billing.invoice_generator import InvoiceGenerator

    # Check permissions
    if not frappe.has_permission("Sales Invoice", "create"):
        frappe.throw(_("Insufficient permissions to create invoices"))

    # Frappe's @whitelist() decorator usually auto-deserializes JSON to Python objects
    # But in some cases (especially with complex nested structures), it might still be a string
    # And sometimes it HTML-encodes the JSON (using &quot; instead of ")
    # Handle both cases gracefully
    if isinstance(members, str):
        try:
            # First try to HTML-decode in case it's HTML-encoded JSON
            decoded_members = html.unescape(members)
            members = json.loads(decoded_members)
        except (json.JSONDecodeError, ValueError) as e:
            # Log more details for debugging
            frappe.log_error(
                f"JSON decode error in generate_catchup_invoices: {str(e)}\n"
                f"Received data type: {type(members)}\n"
                f"Data (first 1000 chars): {members[:1000] if len(members) > 1000 else members}",
                "Catchup Invoice Generation",
            )
            frappe.throw(_("Invalid members data format. Please try again or contact support."))

    # Ensure members is a list
    if not isinstance(members, list):
        frappe.throw(_("Members parameter must be a list, got {0}").format(type(members).__name__))

    generated_invoices = []
    errors = []

    for member_data in members:
        try:
            member_name = member_data["member"]

            # Get detailed coverage analysis - RESPECT DATE FILTERS
            coverage_analysis = calculate_coverage_timeline(member_name, from_date, to_date)

            if coverage_analysis["catchup"].get("error"):
                # refused for this member only (blank or unknown billing frequency)
                errors.append(f"{member_name}: {coverage_analysis['catchup']['error']}")
                continue

            if not coverage_analysis["catchup"]["required"]:
                # Nothing to bill, but periods held back for overlapping coverage are still reported
                errors.extend(
                    _conflict_message(member_name, c)
                    for c in coverage_analysis["catchup"].get("conflicts", [])
                )
                continue

            # Get member document
            member_doc = frappe.get_doc("Member", member_name)

            # Get the member's active dues schedule
            dues_schedule_name = frappe.db.get_value(
                "Membership Dues Schedule",
                {"member": member_name, "status": "Active"},
                "name",
            )

            if not dues_schedule_name:
                error_msg = f"No active dues schedule found for {member_name}"
                errors.append(error_msg)
                continue

            # Get the schedule document
            schedule_doc = frappe.get_doc("Membership Dues Schedule", dues_schedule_name)

            for conflict in coverage_analysis["catchup"].get("conflicts", []):
                errors.append(_conflict_message(member_name, conflict))

            # Generate invoices for each catch-up period using InvoiceGenerator
            for period in coverage_analysis["catchup"]["periods"]:
                # Validate period data
                if not period.get("start") or not period.get("end") or not period.get("amount"):
                    error_msg = f"Invalid catch-up period data for {member_name}: {period}"
                    frappe.log_error(title=f"Catchup: {member_name[:20]}", message=error_msg)
                    errors.append(error_msg)
                    continue

                # Fix period end date if it's clipped to "today" - extend to proper billing period end
                period_start = period["start"]
                period_end = period["end"]

                # The current/most recent period (ends close to today, or later) is extended to a
                # full RUNNING period from period_start (the member's own anchor) - NOT the calendar
                # period surrounding it. calculate_coverage_end is how the coverage sequence is
                # actually built (see its docstring and CLAUDE.md's "running periods" section);
                # calculate_billing_period returns the calendar period and over/under-bills anyone
                # not anchored to a calendar boundary (#890).
                if (getdate(period_end) - getdate(today())).days >= -7:
                    period_end = calculate_coverage_end(
                        schedule_doc.billing_frequency,
                        period_start,
                        getattr(schedule_doc, "custom_frequency_number", None),
                        getattr(schedule_doc, "custom_frequency_unit", None),
                    )

                # Check if invoice already exists for this period
                existing_invoice = frappe.db.exists(
                    "Sales Invoice",
                    {
                        "customer": member_doc.customer,
                        "custom_coverage_start_date": period_start,
                        "custom_coverage_end_date": period_end,
                        "docstatus": ["!=", 2],  # Not cancelled
                    },
                )

                if existing_invoice:
                    continue  # Skip if invoice already exists

                # A full period must not bill days an existing invoice already covers (double billing)
                overlapping = find_overlapping_invoices(member_doc.customer, period_start, period_end)
                if overlapping:
                    errors.append(
                        f"Not billed for {member_name}: {period_start} to {period_end} overlaps the "
                        f"coverage of invoice {overlapping[0]['name']}"
                    )
                    continue

                # Use InvoiceGenerator to create the catch-up invoice
                try:
                    generator = InvoiceGenerator(schedule_doc)

                    # One savepoint per item (#4089). generate_invoice never raises: it returns
                    # a failed result that still holds the inserted draft, so the failure is
                    # raised inside the block for the savepoint to roll that draft back.
                    with atomic_status_transition("catchup_dues_invoice"):
                        result = generator.generate_invoice(
                            coverage_start=period_start,
                            coverage_end=period_end,
                            member_doc=member_doc,
                        )
                        if not result.success:
                            # Plain raise, not frappe.throw: throw appends a red popup to
                            # message_log for every failed item, on top of the report's summary.
                            raise frappe.ValidationError(result.error_message)

                    generated_invoices.append(
                        {
                            "member": member_name,
                            "invoice": result.data.name,
                            "amount": period["amount"],
                            "period": f"{period['start']} to {period['end']}",
                        }
                    )

                except NON_RESUMABLE_DB_ERRORS:
                    raise  # 1213/1205: stop the run, do not record and carry on (#4089)

                except Exception as gen_error:
                    error_msg = f"Failed to generate invoice for {member_name}: {str(gen_error)}"
                    frappe.log_error(title=f"Catchup: {member_name[:20]}", message=error_msg)
                    errors.append(error_msg)

        except NON_RESUMABLE_DB_ERRORS:
            raise  # see the inner handler (#4089)

        except Exception as e:
            member_id = member_data.get("member", "Unknown")
            error_msg = f"Error generating catch-up invoice for {member_id}: {str(e)}"
            # Use shorter title to avoid character limit (max 140 chars)
            frappe.log_error(title=f"Catchup: {member_id[:20]}", message=error_msg)
            errors.append(error_msg)

    # Build response message
    success_count = len(generated_invoices)
    error_count = len(errors)

    message = f"Generated {success_count} catch-up invoices"
    if error_count > 0:
        message += f" ({error_count} not billed or failed - listed below and in the Error Log)"
        frappe.log_error(title="Catchup: invoices not generated", message="\n".join(errors))

    return {"message": message, "generated_invoices": generated_invoices, "errors": errors}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def export_gap_analysis(filters: dict | str | None):
    """Export detailed gap analysis to Excel"""

    # Check permissions
    if not frappe.has_permission("Member", "read"):
        frappe.throw(_("Insufficient permissions to export member data"))

    from frappe.utils.file_manager import save_file
    from frappe.utils.xlsxutils import make_xlsx

    from verenigingen.utils.validation.api_validators import parse_json_filters

    filters = parse_json_filters(filters)

    # Get report data
    columns, data = execute(filters)

    # make_xlsx expects rows as lists of cell values (not dicts). Build a header
    # row from the column labels, then one list per data row in column order.
    fieldnames = [col["fieldname"] for col in columns]
    rows = [[col.get("label", col["fieldname"]) for col in columns]]

    for row in data:
        if row.get("gap_days", 0) > 0:  # Only include members with gaps
            member_name = row["member"]

            # Add summary row
            rows.append([row.get(fieldname, "") for fieldname in fieldnames])

            # Add one sub-row per gap
            coverage_analysis = calculate_coverage_timeline(
                member_name, filters.get("from_date"), filters.get("to_date")
            )
            for gap in coverage_analysis["gaps"]:
                gap_values = {
                    "member_name": f"  → Gap: {gap['gap_start']} to {gap['gap_end']}",
                    "gap_days": gap["gap_days"],
                    "gap_type": gap["gap_type"],
                    "current_gaps": f"{gap['gap_days']} days ({gap['gap_type']})",
                }
                rows.append([gap_values.get(fieldname, "") for fieldname in fieldnames])

    # Generate the Excel file and persist it as a private File so the caller can
    # download it via the returned file_url (the report JS opens file_url).
    file_name = f"dues_coverage_gap_analysis_{frappe.utils.now()}.xlsx"
    xlsx_file = make_xlsx(rows, "Gap Analysis")
    saved = save_file(file_name, xlsx_file.getvalue(), None, None, is_private=1)

    return {"file_url": saved.file_url, "message": _("Gap analysis exported to {0}").format(file_name)}


@frappe.whitelist()
@development_only_api(operation_type=OperationType.UTILITY)
def debug_coverage_fields():
    """Debug function to check coverage field existence and data"""

    results = []
    results.append("=== COVERAGE ANALYSIS DEBUG ===")

    # 1. Check if coverage fields exist in Sales Invoice
    try:
        has_start = frappe.db.has_column("tabSales Invoice", "custom_coverage_start_date")
        has_end = frappe.db.has_column("tabSales Invoice", "custom_coverage_end_date")

        results.append("Coverage fields exist:")
        results.append(f"  - custom_coverage_start_date: {has_start}")
        results.append(f"  - custom_coverage_end_date: {has_end}")

        if not (has_start and has_end):
            # Show what custom fields do exist
            columns = frappe.db.sql("DESCRIBE `tabSales Invoice`", as_dict=True)
            custom_cols = [col["Field"] for col in columns if col["Field"].startswith("custom_")]
            results.append(f"\nFound {len(custom_cols)} custom fields in Sales Invoice:")
            for col in custom_cols[:10]:  # Show first 10
                results.append(f"  - {col}")

    except Exception as e:
        results.append(f"Error checking fields: {e}")

    # 2. Test with sample data
    try:
        # Get sample member with customer
        sample_member = frappe.db.sql(
            """
            SELECT m.name, m.full_name, m.customer
            FROM `tabMember` m
            WHERE m.status = 'Active' AND m.customer IS NOT NULL
            LIMIT 1
        """,
            as_dict=True,
        )

        if sample_member:
            member = sample_member[0]
            results.append(f"\nTesting with member: {member.name} ({member.full_name})")
            results.append(f"Customer: {member.customer}")

            # Test membership periods
            periods = get_membership_periods(member.name)
            results.append(f"Membership periods: {len(periods)}")
            for i, (start, end) in enumerate(periods):
                results.append(f"  Period {i + 1}: {start} to {end}")

            # Test invoice query (without coverage filter first)
            all_invoices = frappe.db.sql(
                """
                SELECT name, posting_date, grand_total, status
                FROM `tabSales Invoice`
                WHERE customer = %s AND docstatus = 1
                LIMIT 5
            """,
                [member.customer],
                as_dict=True,
            )

            results.append(f"\nAll invoices for customer: {len(all_invoices)}")
            for inv in all_invoices:
                results.append(f"  - {inv.name}: €{inv.grand_total} ({inv.status})")

            # Now test with coverage fields if they exist
            if has_start and has_end:
                coverage_invoices = get_member_invoices_with_coverage(member.customer)
                results.append(f"\nInvoices with coverage: {len(coverage_invoices)}")
                for inv in coverage_invoices:
                    results.append(f"  - {inv.invoice}: {inv.coverage_start} to {inv.coverage_end}")
            else:
                results.append("\n❌ Cannot test coverage invoices - fields don't exist!")

            # Test the main function
            coverage_analysis = calculate_coverage_timeline(member.name)
            stats = coverage_analysis["stats"]
            results.append("\nCoverage Analysis Results:")
            results.append(f"  - Total Active Days: {stats['total_active_days']}")
            results.append(f"  - Covered Days: {stats['covered_days']}")
            results.append(f"  - Gap Days: {stats['gap_days']}")
            results.append(f"  - Coverage %: {stats['coverage_percentage']:.1f}%")

        else:
            results.append("\n❌ No active members with customers found!")

    except Exception as e:
        results.append(f"\nError in testing: {e}")
        import traceback

        results.append(traceback.format_exc())

    return "\n".join(results)


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_coverage_timeline_data(member: str, from_date=None, to_date=None):
    """Get detailed coverage timeline data for visualization"""

    # Check permissions: the record, not only the doctype (#965)
    if not frappe.has_permission("Member", "read"):
        frappe.throw(_("Insufficient permissions to access member data"))
    require_record_permission("Member", member)

    coverage_analysis = calculate_coverage_timeline(member, from_date, to_date)

    # Format data for timeline visualization
    timeline_events = []

    # Add coverage periods
    for coverage in coverage_analysis["timeline"]:
        timeline_events.append(
            {
                "type": "coverage",
                "start": coverage["coverage_start"],
                "end": coverage["coverage_end"],
                "status": coverage["payment_status"],
                "invoice": coverage["invoice"],
                "amount": coverage["amount"],
                "title": f"Invoice {coverage['invoice']} - {coverage['payment_status']}",
            }
        )

    # Add gaps
    for gap in coverage_analysis["gaps"]:
        timeline_events.append(
            {
                "type": "gap",
                "start": gap["gap_start"],
                "end": gap["gap_end"],
                "severity": gap["gap_type"],
                "days": gap["gap_days"],
                "title": f"Gap: {gap['gap_days']} days ({gap['gap_type']})",
            }
        )

    # Sort by start date
    timeline_events.sort(key=lambda x: x["start"])

    return {
        "timeline_events": timeline_events,
        "stats": coverage_analysis["stats"],
        "catchup": coverage_analysis["catchup"],
    }
