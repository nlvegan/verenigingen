# Copyright (c) 2025, Verenigingen and contributors
# For license information, please see license.txt

import json
from datetime import datetime, timedelta

import frappe
from frappe import _
from frappe.utils import add_months, cint, flt, fmt_money, getdate, now_datetime, today
from xlsxwriter.worksheet import Worksheet

from verenigingen.services.member.utils.member_age_service import calculate_member_age
from verenigingen.utils.constants import (
    SQLFilters,
    build_billing_frequency_multiplier_sql,
    get_year_date_range,
)
from verenigingen.utils.csv_safety import neutralise_csv_cell
from verenigingen.utils.secure_operations import secure_document_operation
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    critical_api,
    high_security_api,
    standard_api,
)
from verenigingen.utils.settings_utils import (
    get_payments_settings,
    parse_dues_keywords,
    payments_settings_unavailable_message,
)
from verenigingen.utils.sql_like import escape_sql_like_wildcards
from verenigingen.utils.validation_utilities import DocumentExistenceValidator


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_dashboard_data(
    year=None,
    period="year",
    compare_previous: bool = False,
    cohort_interval="monthly",
    filters: dict | str | None = None,
):
    """Get all dashboard data for membership analytics"""
    if not year:
        # Site-tz calendar throughout this module: every year/month below becomes a
        # SQL bound against site-clock columns, so a process-clock year selects the
        # wrong period across a year/month boundary (#637).
        year = getdate().year

    # Ensure year is an integer
    year = int(year)

    from verenigingen.utils.validation.api_validators import parse_json_filters

    filters = parse_json_filters(filters) or {}

    data = {
        "summary": get_summary_metrics(year, period, filters),
        "growth_trend": get_growth_trend(year, period, filters),
        "revenue_projection": get_revenue_projection(year, filters),
        "current_year_revenue": get_current_year_revenue(year),
        "membership_breakdown": get_membership_breakdown(year, filters),
        "goals": get_goals_progress(year),
        "insights": get_top_insights(year),
        "segmentation": get_segmentation_data(year, period, filters),
        "cohort_analysis": get_cohort_analysis(year, cohort_interval),
        "last_updated": now_datetime(),
    }

    if compare_previous:
        data["previous_period"] = get_summary_metrics(year - 1, period, filters)

    return data


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_summary_metrics(year, period="year", filters: dict | None = None):
    """Get summary metrics for the dashboard header"""
    filters = filters or {}

    # Ensure year is an integer
    year = int(year)

    # Define date range
    if period == "year":
        start_date, end_date = get_year_date_range(year)
    elif period == "quarter":
        # Get current quarter
        current_month = getdate().month
        quarter = (current_month - 1) // 3 + 1
        start_month = (quarter - 1) * 3 + 1
        start_date = f"{year}-{start_month:02d}-01"
        end_date = getdate(add_months(start_date, 3)) - timedelta(days=1)
    else:  # month
        current_month = getdate().month
        start_date = f"{year}-{current_month:02d}-01"
        end_date = getdate(add_months(start_date, 1)) - timedelta(days=1)

    # Total members active as of the cutoff date
    # For current year: use today's date
    # For past/future years: use December 31st of that year
    # NOTE: getdate is already imported at module level. Re-importing it here as
    # a function-local made it a local name, so the earlier getdate() calls in
    # the quarter/month branches (above) raised UnboundLocalError. Only import
    # the name that isn't available at module scope.
    from frappe.utils import nowdate

    current_year = getdate().year
    if year == current_year:
        # For current year, count members active as of today
        cutoff_date = nowdate()
    else:
        # For past/future years, count members active as of year-end
        cutoff_date = f"{year}-12-31"

    # Count active and suspended members as of the cutoff date
    # - Joined on or before the cutoff date
    # - Either never terminated, or terminated after the cutoff date
    # - Only Active or Suspended status (excludes Terminated, Banned, Deceased, Rejected)
    total_members = frappe.db.sql(
        """
        SELECT COUNT(*)
        FROM `tabMember`
        WHERE member_since <= %s
            AND status IN ('Active', 'Suspended')
            AND (member_end_date IS NULL OR member_end_date > %s)
        """,
        (cutoff_date, cutoff_date),
    )[0][0]

    # New members in period
    new_members = frappe.db.count(
        "Member", filters={"member_since": ["between", [start_date, end_date]], "status": ["!=", "Rejected"]}
    )

    # Lost members in period - count by member_end_date on Member DocType
    # This captures both formal termination requests AND imported terminated members
    lost_members = frappe.db.count(
        "Member",
        filters={
            "member_end_date": ["between", [start_date, end_date]],
            "status": ["in", ["Quit", "Banned", "Suspended"]],
        },
    )

    # Net growth
    net_growth = new_members - lost_members

    # Growth rate
    members_at_start = frappe.db.count(
        "Member", filters={"member_since": ["<", start_date], "status": "Active"}
    )

    growth_rate = 0
    if members_at_start > 0:
        growth_rate = (net_growth / members_at_start) * 100

    # Calculate projected annual revenue
    projected_revenue = calculate_projected_revenue(year)

    return {
        "total_members": total_members,
        "new_members": new_members,
        "lost_members": lost_members,
        "net_growth": net_growth,
        "growth_rate": growth_rate,
        "projected_revenue": projected_revenue,
        "period": f"{start_date} to {end_date}",
    }


def calculate_projected_revenue(year):
    """Calculate projected annual revenue for the year following the selected year

    This projects revenue based on:
    - Active Membership Dues Schedules with their billing frequencies
    - Member dues_rate (custom rates) or schedule suggested_amount
    - Excludes members with termination dates within the projection year
    - Annualizes based on billing frequency (Monthly=12x, Quarterly=4x, Annual=1x)

    Args:
        year: The reference year - will calculate projected revenue for year+1

    Returns:
        float: Projected annual revenue for the following year (year+1)
    """
    # Ensure year is an integer
    year = int(year)

    # Calculate projection for the following year
    projection_year = year + 1
    projection_start = f"{projection_year}-01-01"
    projection_end = f"{projection_year}-12-31"

    # Build annualized amount SQL using shared helper
    annualized_amount_sql = build_billing_frequency_multiplier_sql(
        frequency_column="mds.billing_frequency",
        amount_expression="COALESCE(m.dues_rate, mds.suggested_amount, 0)",
        include_custom=True,
        custom_frequency_number_col="mds.custom_frequency_number",
        custom_frequency_unit_col="mds.custom_frequency_unit",
    )

    # SQL query to calculate annualized revenue based on billing frequency
    # Includes members who were active during the projection year
    query = f"""
        SELECT
            SUM({annualized_amount_sql}) as total_annual_revenue
        FROM `tabMembership Dues Schedule` mds
        JOIN `tabMember` m ON m.name = mds.member
        WHERE mds.status = 'Active'
            AND mds.is_template = 0
            AND m.status != 'Rejected'
            AND m.member_since <= %s
            AND (m.member_end_date IS NULL OR m.member_end_date > %s)
    """

    try:
        result = frappe.db.sql(query, (projection_end, projection_start), as_dict=True)
        total_revenue = result[0].total_annual_revenue if result and result[0].total_annual_revenue else 0
        return float(total_revenue)
    except Exception as e:
        frappe.log_error(
            f"Error calculating projected revenue: {str(e)}", "Membership Analytics Revenue Projection"
        )
        return 0


def get_current_year_revenue(year):
    """Calculate actual and estimated revenue for the selected year

    Returns both the invoiced revenue (all invoices generated whether paid or not)
    and estimated remaining revenue (pro-rated for members without invoices yet
    generated for the rest of the year).

    This function executes these SQL queries:
    1. All membership invoices (invoiced_amount)
    2. Dues payments, or the part of them, not linked to invoices
    3. Outstanding (unpaid) invoices
    4. Estimated ungenerated dues based on coverage gaps

    Performance Note: On large datasets (500+ members, 5000+ invoices),
    expect 2-5 second execution time.

    Args:
        year: The calendar year to calculate revenue for (int or str)

    Returns:
        dict: {
            'actual_revenue': float,  # All invoiced revenue (paid + unpaid) + direct payments
            'estimated_remaining': float,  # Estimated revenue not yet invoiced
            'total_estimated': float,  # actual + estimated
            'outstanding_invoices': float,  # Unpaid invoices (subset of actual)
            'breakdown': {
                'invoiced_amount': float,
                'direct_payments': float,
                'outstanding_invoices': float,
                'ungenerated_dues': float
            },
            'error': str  # Only present if an error occurred
        }

    Raises:
        ValueError: If year is invalid (caught and returned in error field)
    """
    try:
        year = int(year)
        year_start, year_end = get_year_date_range(year)
    except (ValueError, TypeError) as e:
        frappe.log_error(f"Invalid year parameter: {year}", "Membership Analytics Revenue Error")
        return _get_error_response(f"Invalid year: {str(e)}")

    try:
        # 1. Get all membership invoices for the year (paid or unpaid)
        invoiced_amount_query = f"""
            SELECT COALESCE(SUM(si.grand_total), 0) as total
            FROM `tabSales Invoice` si
            WHERE si.docstatus = 1
                AND si.posting_date BETWEEN %s AND %s
                AND {SQLFilters.MEMBERSHIP_INVOICE}
        """
        invoiced_amount = frappe.db.sql(invoiced_amount_query, (year_start, year_end), as_dict=True)[0].total

        # 2. Get direct dues payments not linked to invoices
        payments_settings = get_payments_settings()
        if not payments_settings:
            # Keyword filter and income account both come from settings; a figure built
            # without them would be silently wrong, so report the documented error shape (#4165).
            return _get_error_response(payments_settings_unavailable_message())
        direct_by_payer = _get_direct_dues_payments(year_start, year_end, payments_settings)
        direct_payments = sum(direct_by_payer.values())

        # 3. Get outstanding (unpaid) membership invoices
        outstanding_invoices_query = f"""
            SELECT COALESCE(SUM(si.outstanding_amount), 0) as total
            FROM `tabSales Invoice` si
            WHERE si.docstatus = 1
                AND si.posting_date BETWEEN %s AND %s
                AND si.status IN ('Unpaid', 'Overdue', 'Partly Paid')
                AND {SQLFilters.MEMBERSHIP_INVOICE}
        """
        outstanding_invoices = frappe.db.sql(
            outstanding_invoices_query, (year_start, year_end), as_dict=True
        )[0].total

        # 4. Estimate ungenerated dues for remainder of year based on coverage gaps
        # Only estimate for current/future years - past years have all invoices already generated
        from frappe.utils import getdate, now_datetime

        current_year = now_datetime().year
        year_end_date = getdate(year_end)
        days_in_year = (year_end_date - getdate(year_start)).days + 1

        # Skip ungenerated dues estimation for past years
        if year < current_year:
            ungenerated_dues = 0
        else:
            # The annualised rate comes from the one period table (#2688): this CASE used to
            # test 'Yearly' and singular units, which are not Membership Dues Schedule options,
            # so Annual, Semi-Annual, Weekly, Daily and every Custom row priced to 0.
            annualized_rate_sql = build_billing_frequency_multiplier_sql(
                frequency_column="mds.billing_frequency",
                amount_expression="COALESCE(m.dues_rate, mds.suggested_amount, 0)",
                include_custom=True,
                custom_frequency_number_col="mds.custom_frequency_number",
                custom_frequency_unit_col="mds.custom_frequency_unit",
            )
            ungenerated_dues_query = f"""
            SELECT
                    MIN(NULLIF(m.customer, '')) as customer,
                    MIN(m.name) as member,
                    SUM(
                        CASE
                            -- Calculate days in year not covered by invoices
                            -- Use GREATEST to ensure we don't estimate before member joined
                            WHEN GREATEST(COALESCE(last_coverage.coverage_end, %s), COALESCE(m.member_since, %s)) < %s THEN
                                ({annualized_rate_sql}) *
                                DATEDIFF(%s, GREATEST(COALESCE(last_coverage.coverage_end, %s), COALESCE(m.member_since, %s))) / %s
                            ELSE
                                0
                        END
                    ) as total
            FROM `tabMembership Dues Schedule` mds
            JOIN `tabMember` m ON m.name = mds.member
            LEFT JOIN (
                SELECT
                    member,
                    MAX(custom_coverage_end_date) as coverage_end
                FROM `tabSales Invoice`
                WHERE docstatus = 1
                    AND YEAR(posting_date) = %s
                GROUP BY member
            ) as last_coverage ON last_coverage.member = m.name
            WHERE mds.status = 'Active'
                AND mds.is_template = 0
                AND m.status = 'Active'
                AND (m.member_end_date IS NULL OR m.member_end_date > %s)
            GROUP BY COALESCE(NULLIF(m.customer, ''), m.name)
        """
            expected_by_payer = frappe.db.sql(
                ungenerated_dues_query,
                (
                    year_start,
                    year_start,
                    year_end,  # for GREATEST/COALESCE checks (coverage_end default, member_since default, year_end comparison)
                    year_end,
                    year_start,
                    year_start,
                    days_in_year,
                    year,  # for filtering invoices by year
                    year_end,  # for member_end_date check
                ),
                as_dict=True,
            )
            # Dues already received without an invoice are no longer expected (#4857). Per
            # payer, so that one member's payment never lowers what another still owes.
            ungenerated_dues = sum(
                max(flt(row.total) - direct_by_payer.get(_dues_payer(row.customer, row.member), 0), 0)
                for row in expected_by_payer
            )

        # Actual revenue = all invoiced amounts (whether paid or not) + direct payments
        actual_revenue = float(invoiced_amount) + float(direct_payments)
        # Estimated remaining = only the ungenerated portion
        estimated_remaining = float(ungenerated_dues)

        return {
            "actual_revenue": actual_revenue,
            "estimated_remaining": estimated_remaining,
            "total_estimated": actual_revenue + estimated_remaining,
            "outstanding_invoices": float(outstanding_invoices),
            "breakdown": {
                "invoiced_amount": float(invoiced_amount),
                "direct_payments": float(direct_payments),
                "outstanding_invoices": float(outstanding_invoices),
                "ungenerated_dues": float(ungenerated_dues),
            },
        }

    except Exception as e:
        frappe.log_error(
            f"Error calculating current year revenue for {year}: {str(e)}\n{frappe.get_traceback()}",
            "Membership Analytics Revenue Error",
        )
        return _get_error_response(str(e))


def _get_direct_dues_payments(year_start, year_end, payments_settings):
    """Dues received in the period that no invoice accounts for, per payer (#4857).

    Returns {payer: amount in company currency}; see _dues_payer for the key.

    Two parts of a received Payment Entry, which never overlap:
    1. What is still unallocated on the member's customer, when the remarks contain a dues
       keyword. The allocated part counts through its invoice, if that is a dues invoice.
    2. What the payment itself books as income (a deduction row): ERPNext leaves that out of
       unallocated_amount. With a dues income account set, only that account counts, also
       without a keyword. Without one, a keyword makes every income account count.
    """
    period = {"year_start": year_start, "year_end": year_end}
    keywords = parse_dues_keywords(payments_settings.dues_keywords)
    keyword_params = {f"kw{i}": f"%{escape_sql_like_wildcards(kw)}%" for i, kw in enumerate(keywords)}
    keyword_conditions = " OR ".join(f"LOWER(pe.remarks) LIKE %({key})s" for key in keyword_params)
    # EXISTS, not JOIN: a customer can belong to more than one member.
    is_dues_payment = f"""
        pe.docstatus = 1
        AND pe.payment_type = 'Receive'
        AND pe.posting_date BETWEEN %(year_start)s AND %(year_end)s
        AND ({keyword_conditions})
        AND (
            (pe.party_type = 'Customer'
                AND EXISTS (SELECT 1 FROM `tabMember` m WHERE m.customer = pe.party))
            OR pe.party_type = 'Member'
        )
    """
    rows = frappe.db.sql(
        f"""
            SELECT pe.party_type, pe.party, SUM(pe.unallocated_amount * pe.source_exchange_rate) AS amount
            FROM `tabPayment Entry` pe
            WHERE {is_dues_payment}
            GROUP BY pe.party_type, pe.party
        """,
        {**period, **keyword_params},
        as_dict=True,
    )

    if payments_settings.dues_income_account:
        # GREATEST: a write-off against an invoice debits the account; that is no payment.
        rows += frappe.db.sql(
            """
                SELECT pe.party_type, pe.party, GREATEST(SUM(gl.credit - gl.debit), 0) AS amount
                FROM `tabGL Entry` gl
                JOIN `tabPayment Entry` pe ON pe.name = gl.voucher_no
                WHERE gl.voucher_type = 'Payment Entry'
                    AND gl.account = %(dues_income_account)s
                    AND gl.is_cancelled = 0
                    AND pe.docstatus = 1
                    AND pe.payment_type = 'Receive'
                    AND pe.posting_date BETWEEN %(year_start)s AND %(year_end)s
                GROUP BY pe.name, pe.party_type, pe.party
            """,
            {**period, "dues_income_account": payments_settings.dues_income_account},
            as_dict=True,
        )
    else:
        # ERPNext does not subtract an exchange gain from unallocated_amount: it is no payment.
        rows += frappe.db.sql(
            f"""
                SELECT pe.party_type, pe.party, GREATEST(-SUM(ped.amount), 0) AS amount
                FROM `tabPayment Entry` pe
                JOIN `tabPayment Entry Deduction` ped ON ped.parent = pe.name
                JOIN `tabAccount` acc ON acc.name = ped.account
                WHERE {is_dues_payment}
                    AND acc.root_type = 'Income'
                    AND ped.is_exchange_gain_loss = 0
                GROUP BY pe.name, pe.party_type, pe.party
            """,
            {**period, **keyword_params},
            as_dict=True,
        )

    by_payer = {}
    for row in rows:
        payer = (row.party_type, row.party)
        if row.party_type == "Member":
            payer = _dues_payer(frappe.db.get_value("Member", row.party, "customer"), row.party)
        by_payer[payer] = by_payer.get(payer, 0) + flt(row.amount)
    return by_payer


def _dues_payer(customer, member):
    """Who pays a member's dues: the customer, which members can share, or else the member."""
    return ("Customer", customer) if customer else ("Member", member)


def _get_error_response(error_message):
    """Helper to return consistent error response structure"""
    return {
        "actual_revenue": 0,
        "estimated_remaining": 0,
        "total_estimated": 0,
        "outstanding_invoices": 0,
        "breakdown": {
            "invoiced_amount": 0,
            "direct_payments": 0,
            "outstanding_invoices": 0,
            "ungenerated_dues": 0,
        },
        "error": error_message,
    }


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_growth_trend(year, period="year", filters: dict | None = None):
    """Get member growth trend data for charts"""
    filters = filters or {}
    growth_data = []

    # Ensure year is an integer
    year = int(year)

    if period == "year":
        # Monthly data for the year
        for month in range(1, 13):
            start_date = f"{year}-{month:02d}-01"
            end_date = getdate(add_months(start_date, 1)) - timedelta(days=1)

            new_members = frappe.db.count(
                "Member", filters={"member_since": ["between", [start_date, end_date]]}
            )

            # Count lost members by member_end_date to include imported terminated members
            lost_members = frappe.db.count(
                "Member",
                filters={
                    "member_end_date": ["between", [start_date, end_date]],
                    "status": ["in", ["Quit", "Banned", "Suspended"]],
                },
            )

            growth_data.append(
                {
                    "period": datetime(year, month, 1).strftime("%B"),
                    "new_members": new_members,
                    "lost_members": lost_members,
                    "net_growth": new_members - lost_members,
                }
            )

    return growth_data


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def get_revenue_projection(year, filters: dict | None = None):
    """Get revenue by membership type for a specific year

    Calculates actual revenue from invoices for the selected year,
    grouped by membership type.
    """
    filters = filters or {}

    # Ensure year is an integer
    year = int(year)
    year_start, year_end = get_year_date_range(year)

    membership_types = frappe.get_all(
        "Membership Type", filters={"is_active": 1}, fields=["name", "minimum_amount"]
    )

    revenue_data = []

    for mt in membership_types:
        # Get actual revenue from invoices for this membership type in the selected year
        # Uses dues schedule link to get membership type at time of invoice generation,
        # correctly counting revenue from members who have since quit
        result = frappe.db.sql(
            """
            SELECT
                COUNT(DISTINCT si.member) as count,
                SUM(si.grand_total) as revenue
            FROM `tabSales Invoice` si
            JOIN `tabMembership Dues Schedule` mds ON si.membership_dues_schedule_display = mds.name
            WHERE si.docstatus = 1
                AND si.posting_date BETWEEN %s AND %s
                AND mds.membership_type = %s
        """,
            (year_start, year_end, mt.name),
            as_dict=True,
        )[0]

        revenue_data.append(
            {
                "membership_type": mt.name,
                "member_count": result.count or 0,
                "revenue": result.revenue or 0,
                "average_fee": (result.revenue / result.count) if result.count else mt.minimum_amount,
            }
        )

    return revenue_data


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_membership_breakdown(year, filters: dict | None = None):
    """Get membership breakdown by type for a specific year

    Returns membership type distribution based on:
    - Members who were active at some point during the specified year
    - Members who joined before or during the year
    - Members who hadn't yet terminated before the year started
    """
    from frappe.query_builder import Case
    from frappe.query_builder.functions import Coalesce, Count, Sum

    filters = filters or {}

    # Ensure year is an integer
    year = int(year)
    year_start = f"{year}-01-01"
    year_end = f"{year}-12-31"

    Membership = frappe.qb.DocType("Membership")
    Member = frappe.qb.DocType("Member")
    MembershipType = frappe.qb.DocType("Membership Type")

    query = (
        frappe.qb.from_(Membership)
        .join(Member)
        .on(Membership.member == Member.name)
        .join(MembershipType)
        .on(Membership.membership_type == MembershipType.name)
        .select(
            Membership.membership_type,
            Count(Membership.member).distinct().as_("count"),
            Sum(Coalesce(Member.dues_rate, MembershipType.minimum_amount)).as_("revenue"),
        )
        .where(Membership.status == "Active")
        .where(Member.member_since <= year_end)
        .where((Member.member_end_date.isnull()) | (Member.member_end_date >= year_start))
        .groupby(Membership.membership_type)
    )

    breakdown = query.run(as_dict=True)
    return breakdown


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_goals_progress(year):
    """Get progress on membership goals"""

    # Ensure year is an integer
    year = int(year)
    goals = frappe.get_all(
        "Membership Goal",
        filters={"goal_year": year, "status": ["in", ["Active", "In Progress", "Achieved"]]},
        fields=[
            "name",
            "goal_name",
            "goal_type",
            "target_value",
            "current_value",
            "achievement_percentage",
            "status",
        ],
    )

    # Update achievement for each goal
    for goal in goals:
        goal_doc = frappe.get_doc("Membership Goal", goal.name)
        goal_doc.update_achievement()
        # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
        save_result = secure_document_operation(
            operation="save",
            doc=goal_doc,
            justification=f"Update achievement for membership goal {goal_doc.name} in analytics dashboard",
            required_permissions=["Membership Goal:write"],
        )

        if not save_result.success:
            frappe.log_error(f"Could not update goal {goal_doc.name}: Permission denied")
            continue

        goal.current_value = goal_doc.current_value
        goal.achievement_percentage = goal_doc.achievement_percentage
        goal.status = goal_doc.status

    return goals


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_top_insights(year):
    """Get AI-like insights based on data analysis"""

    # Ensure year is an integer
    year = int(year)
    insights = []

    # Get growth by chapter using Chapter Member relationship
    chapter_growth = frappe.db.sql(
        """
        SELECT
            c.name as chapter,
            COUNT(DISTINCT m.name) as new_members
        FROM `tabMember` m
        JOIN `tabChapter Member` cm ON cm.member = m.name
        JOIN `tabChapter` c ON c.name = cm.parent
        WHERE m.member_since BETWEEN %s AND %s
        AND cm.enabled = 1 AND cm.status != 'Pending'
        GROUP BY c.name
        ORDER BY new_members DESC
        LIMIT 1
    """,
        (f"{year}-01-01", f"{year}-12-31"),
        as_dict=True,
    )

    if chapter_growth:
        avg_growth = frappe.db.sql(
            """
            SELECT AVG(member_count) as avg_count
            FROM (
                SELECT COUNT(DISTINCT m.name) as member_count
                FROM `tabMember` m
                JOIN `tabChapter Member` cm ON cm.member = m.name
                JOIN `tabChapter` c ON c.name = cm.parent
                WHERE m.member_since BETWEEN %s AND %s
                AND cm.enabled = 1 AND cm.status != 'Pending'
                GROUP BY c.name
            ) as chapter_counts
        """,
            (f"{year}-01-01", f"{year}-12-31"),
        )[0][0]

        if avg_growth and chapter_growth[0].new_members > avg_growth * 1.15:
            growth_pct = ((chapter_growth[0].new_members - avg_growth) / avg_growth) * 100
            insights.append(
                {
                    "type": "success",
                    "message": f"Chapter {chapter_growth[0].chapter} growing {growth_pct:.0f}% faster than average",
                }
            )

    # Check retention improvements
    current_retention = calculate_retention_rate(year)
    previous_retention = calculate_retention_rate(year - 1)

    if current_retention > previous_retention:
        improvement = current_retention - previous_retention
        insights.append(
            {
                "type": "success",
                "message": f"Member retention improved by {improvement:.1f}% compared to last year",
            }
        )

    # Identify at-risk members based on payment activity
    # Members whose last payment was >90 days ago may be at risk of churning
    cutoff_date = getdate() - timedelta(days=90)
    at_risk_result = frappe.db.sql(
        """
        SELECT COUNT(*) FROM (
            SELECT m.name
            FROM `tabMember` m
            INNER JOIN `tabMember Payment History` mph ON mph.parent = m.name
            WHERE m.status = 'Active'
            GROUP BY m.name
            HAVING MAX(mph.payment_date) < %s
        ) as at_risk
    """,
        (cutoff_date,),
    )
    at_risk_count = at_risk_result[0][0] if at_risk_result else 0

    if at_risk_count > 0:
        insights.append(
            {
                "type": "warning",
                "message": f"{at_risk_count} members at risk of churning (no payment in >90 days)",
            }
        )

    return insights


def calculate_retention_rate(year):
    """Calculate retention rate for a year"""

    # Ensure year is an integer
    year = int(year)
    start_date = f"{year}-01-01"
    end_date = f"{year}-12-31"

    members_at_start = frappe.db.count(
        "Member", filters={"member_since": ["<", start_date], "status": ["!=", "Quit"]}
    )

    if members_at_start == 0:
        return 0

    # Count terminated members by member_end_date to include all terminations
    terminated = frappe.db.count(
        "Member",
        filters={
            "member_end_date": ["between", [start_date, end_date]],
            "status": ["in", ["Quit", "Banned", "Suspended"]],
        },
    )

    return ((members_at_start - terminated) / members_at_start) * 100


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def create_goal(goal_data):
    """Create a new membership goal"""
    if isinstance(goal_data, str):
        goal_data = json.loads(goal_data)

    goal = frappe.get_doc({"doctype": "Membership Goal", **goal_data})

    goal.insert()
    frappe.db.commit()

    return goal.name


@frappe.whitelist()
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def get_segmentation_data(year, period="year", filters: dict | None = None):
    """Get detailed segmentation data"""
    filters = filters or {}

    # Ensure year is an integer
    year = int(year)

    # Apply filters to base query
    filter_conditions, filter_params = build_filter_conditions(filters)

    segmentation = {
        "by_chapter": get_chapter_segmentation(year, filter_conditions),
        "chapter_growth_over_time": get_chapter_growth_over_time(year),
        "by_age": get_age_segmentation(year, filter_conditions, filter_params),
        "volunteer_participation_by_chapter": get_volunteer_participation_by_chapter(
            year, filter_conditions, filter_params
        ),
        "by_join_year": get_join_year_segmentation(year, filter_conditions),
    }

    return segmentation


def build_filter_conditions(filters):
    """Build SQL conditions from filters.

    Returns:
        tuple: (conditions_string, params_list) where conditions_string uses %s placeholders
               and params_list contains the corresponding parameter values.
    """
    conditions = []
    params = []

    if filters.get("chapter"):
        conditions.append(
            "EXISTS (SELECT 1 FROM `tabChapter Member` cm JOIN `tabChapter` c ON c.name = cm.parent WHERE cm.member = m.name AND c.name = %s AND cm.enabled = 1 AND cm.status != 'Pending')"
        )
        params.append(filters["chapter"])

    if filters.get("membership_type"):
        conditions.append(
            "EXISTS (SELECT 1 FROM `tabMembership` ms WHERE ms.member = m.name AND ms.membership_type = %s AND ms.status = 'Active')"
        )
        params.append(filters["membership_type"])

    if filters.get("age_group"):
        age_group_names = get_age_group_member_names(filters["age_group"])
        if age_group_names is not None:
            conditions.append(
                "m.name IN ({})".format(", ".join(["%s"] * len(age_group_names)))
                if age_group_names
                else "1 = 0"
            )
            params.extend(age_group_names)

    if filters.get("region"):
        conditions.append(
            f"EXISTS (SELECT 1 FROM `tabAddress` a WHERE a.name = m.primary_address AND {get_region_condition(filters['region'])})"
        )

    filter_conditions = " AND " + " AND ".join(conditions) if conditions else ""
    return (filter_conditions, params)


# Inclusive (min, max) age per filter band; None is open-ended. The AGE is the owner's.
AGE_FILTER_BANDS = {
    "Under 20": (None, 19),
    "20-25": (20, 25),
    "25-34": (25, 34),
    "35-44": (35, 44),
    "45-54": (45, 54),
    "55-64": (55, 64),
    "65+": (65, None),
}


def get_age_group_member_names(age_group):
    """Names of members in an age filter band, aged by the age owner on the site clock (#3832).

    Returns None for an unknown band (no filter), else a list (possibly empty).
    """
    if age_group not in AGE_FILTER_BANDS:
        return None
    lowest, highest = AGE_FILTER_BANDS[age_group]
    names = []
    for row in frappe.get_all("Member", filters={"birth_date": ["is", "set"]}, fields=["name", "birth_date"]):
        age = calculate_member_age(row.birth_date)
        if age is not None and (lowest is None or age >= lowest) and (highest is None or age <= highest):
            names.append(row.name)
    return names


def get_region_condition(region):
    """Get SQL condition for region based on postal code"""
    regions = {
        "Noord-Holland": "LEFT(pincode, 2) BETWEEN '10' AND '19'",
        "Zuid-Holland": "LEFT(pincode, 2) BETWEEN '20' AND '29'",
        "Utrecht": "LEFT(pincode, 2) BETWEEN '30' AND '39'",
        "Gelderland": "LEFT(pincode, 2) BETWEEN '40' AND '49'",
        "Noord-Brabant": "LEFT(pincode, 2) BETWEEN '50' AND '59'",
        "Limburg": "LEFT(pincode, 2) BETWEEN '60' AND '69'",
        "Zeeland": "LEFT(pincode, 2) BETWEEN '70' AND '79'",
        "Overijssel": "LEFT(pincode, 2) BETWEEN '80' AND '89'",
        "Groningen": "LEFT(pincode, 2) BETWEEN '90' AND '99'",
    }
    return regions.get(region, "1=1")


def get_chapter_segmentation(year, filter_conditions):
    """Get member distribution by chapter for a specific year"""
    from frappe.query_builder import Case, Criterion
    from frappe.query_builder.functions import Avg, Coalesce, Count, Sum
    from pypika import CustomFunction
    from pypika.terms import ValueWrapper

    # Ensure year is an integer
    year = int(year)
    year_start = f"{year}-01-01"
    year_end = f"{year}-12-31"

    Member = frappe.qb.DocType("Member")
    ChapterMember = frappe.qb.DocType("Chapter Member")
    Chapter = frappe.qb.DocType("Chapter")
    Membership = frappe.qb.DocType("Membership")
    MembershipType = frappe.qb.DocType("Membership Type")

    # Custom function for YEAR()
    Year = CustomFunction("YEAR", ["date"])

    # Subquery for membership type minimum amount
    mt_subquery = (
        frappe.qb.from_(Membership)
        .join(MembershipType)
        .on(Membership.membership_type == MembershipType.name)
        .select(MembershipType.minimum_amount)
        .where(Membership.member == Member.name)
        .where(Membership.status == "Active")
        .limit(1)
    )

    # Build the query without ORDER BY first
    query = (
        frappe.qb.from_(Member)
        .left_join(ChapterMember)
        .on(
            (ChapterMember.member == Member.name)
            & (ChapterMember.enabled == 1)
            & (ChapterMember.status != "Pending")
        )
        .left_join(Chapter)
        .on(Chapter.name == ChapterMember.parent)
        .select(
            Coalesce(Chapter.name, "No Chapter").as_("name"),
            Count(Member.name).distinct().as_("total_members"),
            Sum(Case().when(Year(Member.member_since) == year, 1).else_(0)).as_("new_members"),
            Avg(Coalesce(Member.dues_rate, mt_subquery, 0)).as_("avg_fee"),
        )
        .where(Member.member_since <= year_end)
        .where((Member.member_end_date.isnull()) | (Member.member_end_date >= year_start))
        .where(Member.status.notin(["Rejected", "Quit", "Banned", "Deceased"]))
        .groupby(Chapter.name)
    )

    # Execute query and sort in Python instead of SQL
    # This avoids the ORDER BY alias issue with query builder
    results = query.run(as_dict=True)
    results.sort(key=lambda x: x.get("total_members", 0), reverse=True)

    return results


def get_region_segmentation(year, filter_conditions):
    """Get member distribution by region for a specific year"""
    from frappe.query_builder import Case
    from frappe.query_builder.functions import Count, Sum
    from pypika import CustomFunction

    # Ensure year is an integer
    year = int(year)
    year_start = f"{year}-01-01"
    year_end = f"{year}-12-31"

    Member = frappe.qb.DocType("Member")
    Address = frappe.qb.DocType("Address")

    # Custom functions
    Year = CustomFunction("YEAR", ["date"])
    Left = CustomFunction("LEFT", ["string", "length"])

    # Build region case statement
    postal_prefix = Left(Address.pincode, 2)
    region_case = (
        Case()
        .when(postal_prefix.between("10", "19"), "Noord-Holland")
        .when(postal_prefix.between("20", "29"), "Zuid-Holland")
        .when(postal_prefix.between("30", "39"), "Utrecht")
        .when(postal_prefix.between("40", "49"), "Gelderland")
        .when(postal_prefix.between("50", "59"), "Noord-Brabant")
        .when(postal_prefix.between("60", "69"), "Limburg")
        .when(postal_prefix.between("70", "79"), "Zeeland")
        .when(postal_prefix.between("80", "89"), "Overijssel")
        .when(postal_prefix.between("90", "99"), "Groningen")
        .else_("Other")
    )

    query = (
        frappe.qb.from_(Member)
        .left_join(Address)
        .on(Member.primary_address == Address.name)
        .select(
            region_case.as_("name"),
            Count(Member.name).distinct().as_("total_members"),
            Sum(Case().when(Year(Member.member_since) == year, 1).else_(0)).as_("new_members"),
        )
        .where(Member.member_since <= year_end)
        .where((Member.member_end_date.isnull()) | (Member.member_end_date >= year_start))
        .where(Member.status.notin(["Rejected", "Quit", "Banned", "Deceased"]))
        .groupby(region_case)
    )

    results = query.run(as_dict=True)
    results.sort(key=lambda x: x.get("total_members", 0), reverse=True)

    return results


# Inclusive upper bound -> label, in band order. Labels are the page's contract (#4434).
AGE_SEGMENT_BANDS = (
    (14, "<15"),
    (20, "15-20"),
    (25, "21-25"),
    (30, "26-30"),
    (35, "31-35"),
    (40, "36-40"),
    (45, "41-45"),
    (50, "46-50"),
    (55, "51-55"),
    (60, "56-60"),
    (65, "61-65"),
    (70, "66-70"),
)
AGE_SEGMENT_ORDER = [label for _, label in AGE_SEGMENT_BANDS] + [">70", "Unknown"]


def get_age_segment_label(age):
    """Band label for a completed-years age (None -> 'Unknown')."""
    if age is None:
        return "Unknown"
    for highest, label in AGE_SEGMENT_BANDS:
        if age <= highest:
            return label
    return ">70"


def get_age_segmentation(year, filter_conditions, filter_params=None):
    """Get member distribution by age group for a specific year

    Age is calculated as of the end of the specified year, by the age owner
    (member_age_service, #4434, one formula everywhere #672). Members are aged in
    Python, so every member passing the SQL filters is loaded, one row each.
    Uses 5-year age bands from <15 to >70.
    """
    year = int(year)
    year_start = f"{year}-01-01"
    year_end = f"{year}-12-31"

    rows = frappe.db.sql(
        f"""
        SELECT
            m.birth_date,
            COALESCE(m.dues_rate,
                (SELECT minimum_amount FROM `tabMembership Type` mt
                 JOIN `tabMembership` ms ON ms.membership_type = mt.name
                 WHERE ms.member = m.name AND ms.status = 'Active'
                 LIMIT 1), 0) as fee
        FROM `tabMember` m
        WHERE m.member_since <= %s
            AND (m.member_end_date IS NULL OR m.member_end_date >= %s)
            AND m.status NOT IN ('Rejected', 'Quit', 'Banned', 'Deceased')
            AND birth_date IS NOT NULL {filter_conditions}
    """,
        tuple([year_end, year_start] + list(filter_params or [])),
        as_dict=True,
    )

    fees_by_label = {}
    for row in rows:
        age = calculate_member_age(row.birth_date, reference_date=year_end)
        fees_by_label.setdefault(get_age_segment_label(age), []).append(row.fee)

    results = [
        {"name": label, "total_members": len(fees), "avg_fee": sum(fees) / len(fees)}
        for label, fees in fees_by_label.items()
    ]
    results.sort(key=lambda x: AGE_SEGMENT_ORDER.index(x["name"]))

    return results


def get_volunteer_participation_by_chapter(year, filter_conditions, filter_params=None):
    """Get volunteer participation breakdown by chapter"""
    year = int(year)
    year_start = f"{year}-01-01"
    year_end = f"{year}-12-31"

    query = f"""
        SELECT
            COALESCE(cm.parent, 'No Chapter') as chapter,
            SUM(CASE WHEN v.name IS NOT NULL THEN 1 ELSE 0 END) as volunteers,
            SUM(CASE WHEN v.name IS NULL THEN 1 ELSE 0 END) as non_volunteers,
            COUNT(DISTINCT m.name) as total_members
        FROM `tabMember` m
        LEFT JOIN `tabChapter Member` cm ON cm.member = m.name AND cm.enabled = 1
            AND cm.status != 'Pending'
        LEFT JOIN `tabVolunteer` v ON v.member = m.name AND v.status = 'Active'
        WHERE m.member_since <= %s
            AND (m.member_end_date IS NULL OR m.member_end_date >= %s)
            AND m.status NOT IN ('Rejected', 'Quit', 'Banned', 'Deceased') {filter_conditions}
        GROUP BY COALESCE(cm.parent, 'No Chapter')
        ORDER BY total_members DESC
    """

    query_params = [year_end, year_start] + list(filter_params or [])
    results = frappe.db.sql(query, tuple(query_params), as_dict=True)
    return results


def get_payment_method_segmentation(year, filter_conditions):
    """Get member distribution by payment method for a specific year"""
    from frappe.query_builder import Case
    from frappe.query_builder.functions import Coalesce, Count, Sum
    from pypika import CustomFunction

    # Ensure year is an integer
    year = int(year)
    year_start = f"{year}-01-01"
    year_end = f"{year}-12-31"

    Member = frappe.qb.DocType("Member")

    # Custom function for YEAR()
    Year = CustomFunction("YEAR", ["date"])

    query = (
        frappe.qb.from_(Member)
        .select(
            Coalesce(Member.payment_method, "Not Set").as_("name"),
            Count("*").as_("total_members"),
            Sum(Case().when(Year(Member.member_since) == year, 1).else_(0)).as_("new_members"),
        )
        .where(Member.member_since <= year_end)
        .where((Member.member_end_date.isnull()) | (Member.member_end_date >= year_start))
        .where(Member.status.notin(["Rejected", "Quit", "Banned", "Deceased"]))
        .groupby(Member.payment_method)
    )

    results = query.run(as_dict=True)
    results.sort(key=lambda x: x.get("total_members", 0), reverse=True)

    return results


def get_join_year_segmentation(year, filter_conditions):
    """Get member distribution by join year for a specific year

    Shows historical join years for members who were active during the specified year.
    """
    from frappe.query_builder.functions import Avg, Coalesce, Count
    from pypika import CustomFunction

    # Ensure year is an integer
    year = int(year)
    year_start = f"{year}-01-01"
    year_end = f"{year}-12-31"

    Member = frappe.qb.DocType("Member")
    Membership = frappe.qb.DocType("Membership")
    MembershipType = frappe.qb.DocType("Membership Type")

    # Custom SQL functions
    Year = CustomFunction("YEAR", ["date"])
    DateDiff = CustomFunction("DATEDIFF", ["end_date", "start_date"])

    # #946: tenure runs to the SITE's today, not MariaDB's CURDATE() (#908 policy).
    site_today = today()

    # Subquery for membership type minimum amount
    mt_subquery = (
        frappe.qb.from_(Membership)
        .join(MembershipType)
        .on(Membership.membership_type == MembershipType.name)
        .select(MembershipType.minimum_amount)
        .where(Membership.member == Member.name)
        .where(Membership.status == "Active")
        .limit(1)
    )

    join_year = Year(Member.member_since)

    query = (
        frappe.qb.from_(Member)
        .select(
            join_year.as_("name"),
            Count("*").as_("total_members"),
            Avg(DateDiff(site_today, Member.member_since)).as_("avg_tenure_days"),
            Avg(Coalesce(Member.dues_rate, mt_subquery, 0)).as_("avg_fee"),
        )
        .where(Member.member_since <= year_end)
        .where((Member.member_end_date.isnull()) | (Member.member_end_date >= year_start))
        .where(Member.status.notin(["Rejected", "Quit", "Banned", "Deceased"]))
        .where(Member.member_since.isnotnull())
        .groupby(join_year)
    )

    results = query.run(as_dict=True)
    # Sort by join year descending and limit to 10
    results.sort(key=lambda x: x.get("name", 0), reverse=True)

    return results[:10]


def get_chapter_growth_over_time(year):
    """Get chapter growth over time showing member count progression from establishment to selected year

    Returns time series data for each chapter showing how membership grew from the chapter's
    first member to the end of the selected year. Uses the earliest member join date as the
    chapter's establishment date.

    Args:
        year: The target year to track growth up to

    Returns:
        dict: {
            'chapters': list of chapter names,
            'time_series': {
                'chapter_name': [
                    {'date': 'YYYY-MM-DD', 'member_count': int},
                    ...
                ]
            }
        }
    """
    try:
        year = int(year)
        year_end = f"{year}-12-31"

        # Get all active chapters with at least one member
        chapters_query = """
            SELECT DISTINCT
                COALESCE(cm.parent, 'No Chapter') as chapter_name,
                MIN(m.member_since) as establishment_date
            FROM `tabMember` m
            LEFT JOIN `tabChapter Member` cm ON cm.member = m.name AND cm.enabled = 1
            AND cm.status != 'Pending'
            WHERE m.member_since <= %s
                AND m.status NOT IN ('Rejected', 'Quit', 'Banned', 'Deceased')
            GROUP BY COALESCE(cm.parent, 'No Chapter')
            HAVING MIN(m.member_since) IS NOT NULL
            ORDER BY chapter_name
        """

        chapters = frappe.db.sql(chapters_query, (year_end,), as_dict=True)

        frappe.logger().info(f"Found {len(chapters)} chapters for growth tracking")

        time_series = {}
    except Exception as e:
        frappe.log_error(f"Error in get_chapter_growth_over_time: {str(e)}", "Chapter Growth Error")
        return {"chapters": [], "time_series": {}}

    for chapter_info in chapters:
        try:
            chapter_name = chapter_info.chapter_name
            establishment_date = chapter_info.establishment_date

            frappe.logger().info(f"Processing chapter: {chapter_name}, established: {establishment_date}")

            # Get monthly member counts from establishment to selected year
            # For each month, count members who:
            # - Joined on or before that month's end
            # - Either never terminated, or terminated after that month's end
            # - Are part of this chapter

            if chapter_name == "No Chapter":
                # Special handling for members without chapter affiliation
                growth_query = """
                SELECT
                    DATE_FORMAT(dates.month_end, '%%Y-%%m-%%d') as date,
                    COUNT(DISTINCT m.name) as member_count
                FROM (
                    SELECT LAST_DAY(DATE_ADD(%s, INTERVAL seq.n MONTH)) as month_end
                    FROM (
                        SELECT 0 as n UNION ALL SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL
                        SELECT 4 UNION ALL SELECT 5 UNION ALL SELECT 6 UNION ALL SELECT 7 UNION ALL
                        SELECT 8 UNION ALL SELECT 9 UNION ALL SELECT 10 UNION ALL SELECT 11 UNION ALL
                        SELECT 12 UNION ALL SELECT 13 UNION ALL SELECT 14 UNION ALL SELECT 15 UNION ALL
                        SELECT 16 UNION ALL SELECT 17 UNION ALL SELECT 18 UNION ALL SELECT 19 UNION ALL
                        SELECT 20 UNION ALL SELECT 21 UNION ALL SELECT 22 UNION ALL SELECT 23 UNION ALL
                        SELECT 24 UNION ALL SELECT 25 UNION ALL SELECT 26 UNION ALL SELECT 27 UNION ALL
                        SELECT 28 UNION ALL SELECT 29 UNION ALL SELECT 30 UNION ALL SELECT 31 UNION ALL
                        SELECT 32 UNION ALL SELECT 33 UNION ALL SELECT 34 UNION ALL SELECT 35 UNION ALL
                        SELECT 36 UNION ALL SELECT 37 UNION ALL SELECT 38 UNION ALL SELECT 39 UNION ALL
                        SELECT 40 UNION ALL SELECT 41 UNION ALL SELECT 42 UNION ALL SELECT 43 UNION ALL
                        SELECT 44 UNION ALL SELECT 45 UNION ALL SELECT 46 UNION ALL SELECT 47 UNION ALL
                        SELECT 48 UNION ALL SELECT 49 UNION ALL SELECT 50 UNION ALL SELECT 51 UNION ALL
                        SELECT 52 UNION ALL SELECT 53 UNION ALL SELECT 54 UNION ALL SELECT 55 UNION ALL
                        SELECT 56 UNION ALL SELECT 57 UNION ALL SELECT 58 UNION ALL SELECT 59
                    ) as seq
                ) as dates
                LEFT JOIN `tabMember` m ON m.member_since <= dates.month_end
                    AND (m.member_end_date IS NULL OR m.member_end_date > dates.month_end)
                    AND m.status NOT IN ('Rejected', 'Quit', 'Banned', 'Deceased')
                    AND NOT EXISTS (
                        SELECT 1 FROM `tabChapter Member` cm
                        WHERE cm.member = m.name AND cm.enabled = 1 AND cm.status != 'Pending'
                    )
                WHERE dates.month_end <= %s
                GROUP BY dates.month_end
                ORDER BY dates.month_end
                """
                growth_data = frappe.db.sql(growth_query, (establishment_date, year_end), as_dict=True)
            else:
                # Regular chapter with specific affiliation
                growth_query = """
                SELECT
                    DATE_FORMAT(dates.month_end, '%%Y-%%m-%%d') as date,
                    COUNT(DISTINCT m.name) as member_count
                FROM (
                    SELECT LAST_DAY(DATE_ADD(%s, INTERVAL seq.n MONTH)) as month_end
                    FROM (
                        SELECT 0 as n UNION ALL SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL
                        SELECT 4 UNION ALL SELECT 5 UNION ALL SELECT 6 UNION ALL SELECT 7 UNION ALL
                        SELECT 8 UNION ALL SELECT 9 UNION ALL SELECT 10 UNION ALL SELECT 11 UNION ALL
                        SELECT 12 UNION ALL SELECT 13 UNION ALL SELECT 14 UNION ALL SELECT 15 UNION ALL
                        SELECT 16 UNION ALL SELECT 17 UNION ALL SELECT 18 UNION ALL SELECT 19 UNION ALL
                        SELECT 20 UNION ALL SELECT 21 UNION ALL SELECT 22 UNION ALL SELECT 23 UNION ALL
                        SELECT 24 UNION ALL SELECT 25 UNION ALL SELECT 26 UNION ALL SELECT 27 UNION ALL
                        SELECT 28 UNION ALL SELECT 29 UNION ALL SELECT 30 UNION ALL SELECT 31 UNION ALL
                        SELECT 32 UNION ALL SELECT 33 UNION ALL SELECT 34 UNION ALL SELECT 35 UNION ALL
                        SELECT 36 UNION ALL SELECT 37 UNION ALL SELECT 38 UNION ALL SELECT 39 UNION ALL
                        SELECT 40 UNION ALL SELECT 41 UNION ALL SELECT 42 UNION ALL SELECT 43 UNION ALL
                        SELECT 44 UNION ALL SELECT 45 UNION ALL SELECT 46 UNION ALL SELECT 47 UNION ALL
                        SELECT 48 UNION ALL SELECT 49 UNION ALL SELECT 50 UNION ALL SELECT 51 UNION ALL
                        SELECT 52 UNION ALL SELECT 53 UNION ALL SELECT 54 UNION ALL SELECT 55 UNION ALL
                        SELECT 56 UNION ALL SELECT 57 UNION ALL SELECT 58 UNION ALL SELECT 59
                    ) as seq
                ) as dates
                LEFT JOIN `tabMember` m ON m.member_since <= dates.month_end
                    AND (m.member_end_date IS NULL OR m.member_end_date > dates.month_end)
                    AND m.status NOT IN ('Rejected', 'Quit', 'Banned', 'Deceased')
                LEFT JOIN `tabChapter Member` cm ON cm.member = m.name
                    AND cm.parent = %s
                    AND cm.enabled = 1
                    AND cm.status != 'Pending'
                WHERE dates.month_end <= %s
                    AND cm.name IS NOT NULL
                GROUP BY dates.month_end
                ORDER BY dates.month_end
                """
                growth_data = frappe.db.sql(
                    growth_query, (establishment_date, chapter_name, year_end), as_dict=True
                )

            # Only include chapters with meaningful data (at least one non-zero member count)
            if growth_data and any(point.get("member_count", 0) > 0 for point in growth_data):
                time_series[chapter_name] = growth_data
                frappe.logger().info(f"Chapter {chapter_name} has {len(growth_data)} data points")
            else:
                frappe.logger().info(f"Skipping chapter {chapter_name} - no meaningful member data")
        except Exception as e:
            frappe.log_error(f"Error processing chapter {chapter_name}: {str(e)}", "Chapter Growth Error")
            continue

    # Return only chapters that have data in time_series
    included_chapters = [c.chapter_name for c in chapters if c.chapter_name in time_series]
    return {"chapters": included_chapters, "time_series": time_series}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def get_cohort_analysis(year=None, cohort_interval="monthly"):
    """Get cohort retention analysis

    Args:
        year: Ignored - kept for API compatibility
        cohort_interval: 'monthly' or 'yearly' cohort grouping
    """
    # Get the earliest member_since date
    earliest_date = frappe.db.sql(
        """
        SELECT MIN(member_since) as earliest
        FROM `tabMember`
        WHERE member_since IS NOT NULL
        AND status != 'Rejected'
        """,
        as_dict=True,
    )[0].earliest

    if not earliest_date:
        return []

    # Determine cohort periods based on interval
    if cohort_interval == "yearly":
        return _get_yearly_cohorts(earliest_date)
    elif cohort_interval == "quarterly":
        return _get_quarterly_cohorts(earliest_date)
    else:
        return _get_monthly_cohorts(earliest_date)


def _get_monthly_cohorts(earliest_date):
    """Generate monthly cohorts from earliest_date to now"""
    cohorts = []
    current_date = now_datetime()
    cohort_date = datetime(earliest_date.year, earliest_date.month, 1)

    while cohort_date <= current_date:
        # Get initial cohort size
        initial_count = frappe.db.sql(
            """
            SELECT COUNT(*)
            FROM `tabMember`
            WHERE DATE_FORMAT(member_since, '%%Y-%%m') = %s
            AND status != 'Rejected'
            """,
            cohort_date.strftime("%Y-%m"),
        )[0][0]

        if initial_count > 0:
            cohort_data = {
                "cohort": cohort_date.strftime("%b %Y"),
                "initial": initial_count,
                "retention": [],
            }

            # Calculate retention for each subsequent month up to now
            months_since_cohort = (
                (current_date.year - cohort_date.year) * 12 + current_date.month - cohort_date.month
            )

            for month_offset in range(0, min(months_since_cohort + 1, 36)):  # Cap at 36 months
                check_date = add_months(cohort_date, month_offset)

                retained = frappe.db.sql(
                    """
                    SELECT COUNT(*)
                    FROM `tabMember` m
                    WHERE DATE_FORMAT(member_since, '%%Y-%%m') = %s
                    AND status != 'Rejected'
                    AND (member_end_date IS NULL OR member_end_date > %s)
                    """,
                    (cohort_date.strftime("%Y-%m"), check_date),
                )[0][0]

                retention_rate = (retained / initial_count) * 100 if initial_count > 0 else 0
                cohort_data["retention"].append(
                    {"month": month_offset, "rate": retention_rate, "count": retained}
                )

            cohorts.append(cohort_data)

        # Move to next month
        cohort_date = add_months(cohort_date, 1)

    return cohorts


def _get_quarterly_cohorts(earliest_date):
    """Generate quarterly cohorts from earliest_date to now"""
    cohorts = []
    current_date = now_datetime()

    # Start from the beginning of the earliest quarter
    cohort_year = earliest_date.year
    cohort_quarter = (earliest_date.month - 1) // 3 + 1  # 1-4

    while cohort_year < current_date.year or (
        cohort_year == current_date.year and cohort_quarter <= (current_date.month - 1) // 3 + 1
    ):
        # Calculate quarter start date
        quarter_start_month = (cohort_quarter - 1) * 3 + 1
        quarter_start = datetime(cohort_year, quarter_start_month, 1)

        # Get initial cohort size for the quarter
        initial_count = frappe.db.sql(
            """
            SELECT COUNT(*)
            FROM `tabMember`
            WHERE member_since >= %s
            AND member_since < DATE_ADD(%s, INTERVAL 3 MONTH)
            AND status != 'Rejected'
            """,
            (quarter_start, quarter_start),
        )[0][0]

        if initial_count > 0:
            quarter_label = f"Q{cohort_quarter} {cohort_year}"
            cohort_data = {
                "cohort": quarter_label,
                "initial": initial_count,
                "retention": [],
            }

            # Calculate retention for each subsequent quarter
            current_quarter = (current_date.month - 1) // 3 + 1
            quarters_since_cohort = (current_date.year - cohort_year) * 4 + (current_quarter - cohort_quarter)

            for quarter_offset in range(
                0, min(quarters_since_cohort + 1, 12)
            ):  # Cap at 12 quarters (3 years)
                check_quarter = cohort_quarter + quarter_offset
                check_year = cohort_year + (check_quarter - 1) // 4
                check_quarter = ((check_quarter - 1) % 4) + 1

                # End of the check quarter
                check_quarter_month = (check_quarter - 1) * 3 + 3
                end_of_check_quarter = datetime(check_year, check_quarter_month, 1)
                end_of_check_quarter = add_months(end_of_check_quarter, 1)  # Start of next quarter

                retained = frappe.db.sql(
                    """
                    SELECT COUNT(*)
                    FROM `tabMember` m
                    WHERE member_since >= %s
                    AND member_since < DATE_ADD(%s, INTERVAL 3 MONTH)
                    AND status != 'Rejected'
                    AND (member_end_date IS NULL OR member_end_date >= %s)
                    """,
                    (quarter_start, quarter_start, end_of_check_quarter),
                )[0][0]

                retention_rate = (retained / initial_count) * 100 if initial_count > 0 else 0
                cohort_data["retention"].append(
                    {"quarter": quarter_offset, "rate": retention_rate, "count": retained}
                )

            cohorts.append(cohort_data)

        # Move to next quarter
        cohort_quarter += 1
        if cohort_quarter > 4:
            cohort_quarter = 1
            cohort_year += 1

    return cohorts


def _get_yearly_cohorts(earliest_date):
    """Generate yearly cohorts from earliest_date to now"""
    cohorts = []
    current_date = now_datetime()
    cohort_year = earliest_date.year

    while cohort_year <= current_date.year:
        # Get initial cohort size for the year
        initial_count = frappe.db.sql(
            """
            SELECT COUNT(*)
            FROM `tabMember`
            WHERE YEAR(member_since) = %s
            AND status != 'Rejected'
            """,
            cohort_year,
        )[0][0]

        if initial_count > 0:
            cohort_data = {
                "cohort": str(cohort_year),
                "initial": initial_count,
                "retention": [],
            }

            # Calculate retention for each subsequent year
            years_since_cohort = current_date.year - cohort_year

            for year_offset in range(0, min(years_since_cohort + 1, 10)):  # Cap at 10 years
                check_year = cohort_year + year_offset
                end_of_check_year = f"{check_year}-12-31"

                retained = frappe.db.sql(
                    """
                    SELECT COUNT(*)
                    FROM `tabMember` m
                    WHERE YEAR(member_since) = %s
                    AND status != 'Rejected'
                    AND (member_end_date IS NULL OR member_end_date > %s)
                    """,
                    (cohort_year, end_of_check_year),
                )[0][0]

                retention_rate = (retained / initial_count) * 100 if initial_count > 0 else 0
                cohort_data["retention"].append(
                    {"year": year_offset, "rate": retention_rate, "count": retained}
                )

            cohorts.append(cohort_data)

        cohort_year += 1

    return cohorts


@frappe.whitelist()
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def export_dashboard_data(
    year=None,
    period="year",
    format="excel",
    cohort_interval="monthly",
    filters: dict | str | None = None,
):
    """Export the figures of the page, for the same choices, as a file"""
    if format == "pdf":
        # The page opens this in a tab, where an exception shows only "Uncaught Exception".
        return frappe.respond_as_web_page(
            _("PDF export is not available"), _("Choose Excel or CSV."), http_status_code=417
        )

    data = get_dashboard_data(year, period, cohort_interval=cohort_interval, filters=filters)

    if format == "excel":
        return export_to_excel(data)
    elif format == "csv":
        return export_to_csv(data)
    else:
        return data


class _Heading(list):
    """A row of headings in an export: bold."""


class _Percent(float):
    """A share in an export (0.125): a number that Excel shows as 12.5%."""


class _TextWorksheet(Worksheet):
    """Text stays text. xlsxwriter turns "{=1+1}" into a formula and "http://..." into a link."""

    def __init__(self):
        super().__init__()
        self.add_write_handler(str, lambda sheet, *cell: sheet.write_string(*cell))


def export_to_excel(data):
    """Export data to one workbook with four sheets"""
    from io import BytesIO

    import xlsxwriter
    from frappe.utils.xlsxutils import make_xlsx

    sheets = {
        "Summary": prepare_summary_sheet(data),
        "Growth Trend": prepare_growth_sheet(data),
        "Segmentation": prepare_segmentation_sheet(data),
        "Cohort Analysis": prepare_cohort_sheet(data),
    }

    output = BytesIO()
    workbook = xlsxwriter.Workbook(output)
    workbook.worksheet_class = _TextWorksheet
    for name, rows in sheets.items():
        make_xlsx(rows, name, wb=workbook, column_widths=_column_widths(rows), styles=_cell_styles(rows))
    # make_xlsx closes only a workbook that it made itself.
    workbook.close()

    frappe.response["filename"] = f"membership_analytics_{today()}.xlsx"
    frappe.response["filecontent"] = output.getvalue()
    frappe.response["type"] = "binary"


def _column_widths(rows):
    """Widths that fit the text of each column; a title alone on its row may run over."""
    widths = {}
    for row in rows:
        if len(row) > 1:
            for column, value in enumerate(row):
                widths[column] = max(widths.get(column, 12), min(len(str(value)) + 2, 50))
    return list(widths.values())


def _cell_styles(rows):
    """Styles for make_xlsx: bold headings, percentages, and two decimals for amounts (floats)."""
    bold, percent, amount = 0, 1, 2
    cells = {}
    for row_index, row in enumerate(rows):
        for column, value in enumerate(row):
            if isinstance(value, float):
                cells[(row_index, column)] = [percent if isinstance(value, _Percent) else amount]
    return {
        "styles": [{"bold": True}, {"num_format": "0.0%"}, {"num_format": "#,##0.00"}],
        "row_styles": {index: [bold] for index, row in enumerate(rows) if isinstance(row, _Heading)},
        "cell_styles": cells,
    }


def export_to_csv(data):
    """Export the summary and the growth trend to CSV format"""
    import csv
    from io import StringIO

    def cell(value):
        return f"{value:.1%}" if isinstance(value, _Percent) else neutralise_csv_cell(value)

    output = StringIO()
    writer = csv.writer(output)
    for rows in (
        [["Membership Analytics Summary"], ["Generated on", frappe.utils.now()], []],
        prepare_summary_sheet(data),
        [[], ["Growth Trend"]],
        prepare_growth_sheet(data),
    ):
        writer.writerows([cell(value) for value in row] for row in rows)

    frappe.response["filename"] = f"membership_analytics_{today()}.csv"
    frappe.response["filecontent"] = output.getvalue()
    frappe.response["type"] = "download"


def prepare_summary_sheet(data):
    """Rows of the summary: the cards of the page"""
    summary = data.get("summary", {})
    revenue = data.get("current_year_revenue") or {}

    def revenue_figure(key):
        # The page shows "Error" too: a 0 would look like a real figure.
        return "Error" if revenue.get("error") else flt(revenue.get(key), 2)

    return [
        _Heading(["Metric", "Value"]),
        ["Period", summary.get("period")],
        ["Total Members", summary.get("total_members", 0)],
        ["New Members", summary.get("new_members", 0)],
        ["Lost Members", summary.get("lost_members", 0)],
        ["Net Growth", summary.get("net_growth", 0)],
        ["Growth Rate", _Percent(summary.get("growth_rate", 0) / 100)],
        ["Current Year Revenue", revenue_figure("actual_revenue")],
        ["Estimated for Uncovered Periods", revenue_figure("estimated_remaining")],
        ["Projected Revenue (Next Year)", flt(summary.get("projected_revenue"), 2)],
    ]


def prepare_growth_sheet(data):
    """Rows of the growth trend"""
    rows = [_Heading(["Period", "New Members", "Lost Members", "Net Growth"])]

    for item in data.get("growth_trend", []):
        rows.append(
            [
                item.get("period"),
                item.get("new_members", 0),
                item.get("lost_members", 0),
                item.get("net_growth", 0),
            ]
        )

    return rows


def prepare_segmentation_sheet(data):
    """Rows of the segmentation: one table below the other"""
    seg = data.get("segmentation", {})

    rows = [_Heading(["By Chapter"]), _Heading(["Chapter", "Total Members", "New Members", "Avg Fee"])]
    for item in seg.get("by_chapter", []):
        # The database returns sums and averages as Decimal.
        rows.append([item["name"], item["total_members"], cint(item["new_members"]), flt(item["avg_fee"], 2)])

    rows += [[], _Heading(["By Age Group"]), _Heading(["Age", "Total Members", "Avg Fee"])]
    for item in seg.get("by_age", []):
        rows.append([item["name"], item["total_members"], flt(item["avg_fee"], 2)])

    rows += [
        [],
        _Heading(["Volunteer Participation by Chapter"]),
        _Heading(["Chapter", "Volunteers", "Non-Volunteers", "Total Members"]),
    ]
    for item in seg.get("volunteer_participation_by_chapter", []):
        rows.append(
            [item["chapter"], cint(item["volunteers"]), cint(item["non_volunteers"]), item["total_members"]]
        )

    return rows


def prepare_cohort_sheet(data):
    """Rows of the cohort analysis: the share of each cohort that stayed, per period"""
    cohorts = data.get("cohort_analysis", [])

    # Each period is {"month"|"quarter"|"year": 0.., "rate": .., "count": ..}
    longest = max((cohort["retention"] for cohort in cohorts), key=len, default=[])
    unit = next((key for key in ("quarter", "year") if longest and key in longest[0]), "month").title()

    rows = [_Heading(["Cohort", "Initial Count"] + [f"{unit} {i}" for i in range(len(longest))])]
    for cohort in cohorts:
        rows.append(
            [cohort["cohort"], cohort["initial"]] + [_Percent(r["rate"] / 100) for r in cohort["retention"]]
        )

    return rows
