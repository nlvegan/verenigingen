# Copyright (c) 2025, Verenigingen and contributors
# For license information, please see license.txt

import calendar
import json

import frappe
import numpy as np
import pandas as pd
from frappe import _
from frappe.utils import add_months, flt, get_last_day, getdate, now_datetime
from sklearn.linear_model import LinearRegression
from sklearn.preprocessing import PolynomialFeatures

from verenigingen.services.member.utils.membership_counts import (
    NEW_MEMBER_SQL,
    churn_rate,
    count_members,
    member_on_sql,
)
from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import OperationType, standard_api
from verenigingen.verenigingen.page.membership_analytics.membership_analytics import get_membership_types_on

MAX_MONTHS_AHEAD = 36


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_predictive_analytics(months_ahead: int | str = 12):
    """Get predictive analytics for membership trends"""
    # The browser sends the number as text.
    try:
        months_ahead = int(str(months_ahead))
    except ValueError:
        months_ahead = 0
    if not 1 <= months_ahead <= MAX_MONTHS_AHEAD:
        frappe.throw(_("The number of months must be from 1 to {0}.").format(MAX_MONTHS_AHEAD))

    predictions = {
        "member_growth_forecast": forecast_member_growth(months_ahead),
        "revenue_forecast": forecast_revenue(months_ahead),
        "churn_risk_analysis": analyze_churn_risk(),
        "seasonal_patterns": detect_seasonal_patterns(),
        "growth_scenarios": calculate_growth_scenarios(),
        "recommendations": generate_recommendations(),
    }

    return predictions


def forecast_member_growth(months_ahead=12):
    """Forecast member growth using historical data"""
    complete_months = _complete_months(36)

    if len(complete_months) < 12:
        return {
            "error": _(
                "There is no forecast: it needs 12 complete months with members, and there are {0}."
            ).format(len(complete_months))
        }

    # Prepare data for regression
    months = list(range(len(complete_months)))
    member_counts = [count_members(*member_on_sql(get_last_day(month))) for month in complete_months]

    # Convert to numpy arrays
    X = np.array(months).reshape(-1, 1)
    y = np.array(member_counts)

    # Try polynomial regression for better fit
    poly = PolynomialFeatures(degree=2)
    X_poly = poly.fit_transform(X)

    model = LinearRegression()
    model.fit(X_poly, y)

    # Generate forecast
    forecast_months = []
    forecast_values = []
    confidence_intervals = []

    # The current month is not complete. The forecast starts with the month after it.
    current_month_idx = len(months)

    for i in range(1, months_ahead + 1):
        month_idx = current_month_idx + i
        X_pred = poly.transform([[month_idx]])
        prediction = model.predict(X_pred)[0]

        # Calculate confidence interval (simplified)
        std_dev = np.std(y) * (1 + 0.05 * i)  # Increasing uncertainty

        forecast_months.append(add_months(now_datetime(), i).strftime("%B %Y"))
        forecast_values.append(max(0, round(prediction)))
        confidence_intervals.append(
            {"lower": max(0, int(prediction - 1.96 * std_dev)), "upper": int(prediction + 1.96 * std_dev)}
        )

    # Calculate growth metrics
    today = getdate()
    current_members = count_members(*member_on_sql(today))
    forecast_end = forecast_values[-1] if forecast_values else current_members
    growth_rate = ((forecast_end - current_members) / current_members * 100) if current_members > 0 else 0

    return {
        "historical_trend": {
            "months": [month.strftime("%b %Y") for month in complete_months[-12:]]
            + [_("{0} (today)").format(today.strftime("%b %Y"))],
            "values": [*member_counts[-12:], current_members],
        },
        "forecast": {
            "months": forecast_months,
            "values": forecast_values,
            "confidence_intervals": confidence_intervals,
        },
        "metrics": {
            "current_members": int(current_members),
            "forecast_members": int(forecast_end),
            "expected_growth": int(forecast_end - current_members),
            "growth_rate": round(growth_rate, 1),
        },
    }


def forecast_revenue(months_ahead=12):
    """Forecast revenue based on member projections and historical patterns"""
    member_forecast = forecast_member_growth(months_ahead)

    if "error" in member_forecast:
        return {"error": _("There is no forecast of the revenue without one of the members.")}

    avg_revenue_per_member = calculate_average_revenue_per_member()

    # Apply seasonal adjustments
    seasonal_factors = get_seasonal_revenue_factors()

    # Generate revenue forecast
    revenue_forecast = []
    # Site-tz month: this indexes the seasonal-factor table below, and must name the
    # same month as the `add_months(now_datetime(), i)` labels this forecast is
    # rendered against. (It bounds no SQL -- unlike the year reads elsewhere in this
    # module, which do.) (#637)
    current_month = getdate().month

    for i, member_count in enumerate(member_forecast["forecast"]["values"]):
        forecast_month = (current_month + i) % 12 + 1
        seasonal_factor = seasonal_factors.get(forecast_month, 1.0)

        monthly_revenue = member_count * avg_revenue_per_member * seasonal_factor / 12
        revenue_forecast.append(
            {
                "month": member_forecast["forecast"]["months"][i],
                "revenue": round(monthly_revenue, 2),
                "member_count": member_count,
                "avg_member_value": round(avg_revenue_per_member * seasonal_factor, 2),
            }
        )

    # Calculate cumulative revenue
    cumulative_revenue = []
    total = 0
    for item in revenue_forecast:
        total += item["revenue"]
        cumulative_revenue.append(round(total, 2))

    return {
        "monthly_forecast": revenue_forecast,
        "cumulative_revenue": cumulative_revenue,
        "annual_projection": round(sum(item["revenue"] for item in revenue_forecast[:12]), 2),
        "avg_member_value": round(avg_revenue_per_member, 2),
    }


def _churn_risk_member_scope_sql(member_ref):
    """SQL condition (empty, or an AND clause) to AND onto analyze_churn_risk()'s
    two Member-anchored queries. That function has no gating of its own beyond
    the generic @standard_api(REPORTING) MEDIUM tier and returns member name +
    payment-failure counts / days-inactive, app-wide (#1486) -- the #1329 shape.

    - Roles.ADMIN_ROLES: "" (no restriction).
    - Any other MEDIUM-tier caller ("Verenigingen Chapter Board Member",
      "Verenigingen Volunteer", "Verenigingen Auditor"): scoped to members of the
      chapter(s) the caller holds an ACTIVE board seat on, reusing
      permissions._get_board_chapters_for_member() -- the same helper #1329's
      get_mandate_issues fix reuses -- rather than a new definition of "my
      chapter's members". A caller with no active board seat resolves to no
      chapters, so this returns "AND 1=0": an empty result, not an error or the
      full list.

    Args:
        member_ref: however the caller's query refers to the Member row's
            `name` column (e.g. "m.name" or bare "name").
    """
    if set(frappe.get_roles()) & Roles.ADMIN_ROLES:
        return ""

    from verenigingen.permissions import _get_board_chapters_for_member
    from verenigingen.utils.member_utils import get_member_name_for_board_access

    # #1546: resolved strictly (Member.user only) -- this is a board-access
    # decision (which chapter's members the caller's board seat scopes them to).
    user_member = get_member_name_for_board_access(frappe.session.user)
    board_chapters = _get_board_chapters_for_member(user_member) if user_member else []
    if not board_chapters:
        return "AND 1=0"

    # enabled = 1: remove_member(permanent=False) leaves an enabled=0/Active row that is not a seat. Active is
    # kept: this scopes which members a board member may see (an access gate).
    chapter_list = ",".join(frappe.db.escape(chapter) for chapter in board_chapters)
    return f"""AND {member_ref} IN (
        SELECT cm.member FROM `tabChapter Member` cm
        WHERE cm.parent IN ({chapter_list}) AND cm.enabled = 1 AND cm.status = 'Active'
    )"""


def analyze_churn_risk():
    """Identify members at risk of churning"""

    # Get at-risk members
    at_risk_members = []

    # Payment failures
    payment_failures = frappe.db.sql(
        """
        SELECT
            m.name,
            m.full_name,
            COUNT(DISTINCT si.name) as failed_payments
        FROM `tabMember` m
        JOIN `tabSales Invoice` si ON si.member = m.name
        WHERE m.status = 'Active'
        AND si.status = 'Overdue'
        AND si.due_date < CURDATE()
        {scope}
        GROUP BY m.name
        HAVING failed_payments > 0
    """.format(
            scope=_churn_risk_member_scope_sql("m.name")
        ),
        as_dict=True,
    )

    for member in payment_failures:
        risk_score = min(member.failed_payments * 0.3, 0.9)
        at_risk_members.append(
            {
                "member": member.name,
                "member_name": member.full_name,
                "risk_score": risk_score,
                "risk_factors": ["Payment failures"],
                "recommended_action": "Contact for payment arrangement",
            }
        )

    # No recent activity (simplified - would need activity tracking)
    inactive_members = frappe.db.sql(
        """
        SELECT
            name,
            full_name,
            DATEDIFF(CURDATE(), modified) as days_inactive
        FROM `tabMember`
        WHERE status = 'Active'
        AND DATEDIFF(CURDATE(), modified) > 90
        {scope}
        LIMIT 20
    """.format(
            scope=_churn_risk_member_scope_sql("name")
        ),
        as_dict=True,
    )

    for member in inactive_members:
        risk_score = min(member.days_inactive / 365 * 0.5, 0.7)
        existing = next((m for m in at_risk_members if m["member"] == member.name), None)
        if existing:
            existing["risk_score"] = min(existing["risk_score"] + risk_score * 0.2, 0.95)
            existing["risk_factors"].append("No recent activity")
        else:
            at_risk_members.append(
                {
                    "member": member.name,
                    "member_name": member.full_name,
                    "risk_score": risk_score,
                    "risk_factors": ["No recent activity"],
                    "recommended_action": "Engagement campaign",
                }
            )

    # Sort by risk score
    at_risk_members.sort(key=lambda x: x["risk_score"], reverse=True)

    # Calculate statistics
    total_active = frappe.db.count("Member", {"status": "Active"})
    high_risk_count = len([m for m in at_risk_members if m["risk_score"] > 0.7])
    medium_risk_count = len([m for m in at_risk_members if 0.4 <= m["risk_score"] <= 0.7])

    return {
        "high_risk_members": at_risk_members[:10],  # Top 10
        "statistics": {
            "total_at_risk": len(at_risk_members),
            "high_risk": high_risk_count,
            "medium_risk": medium_risk_count,
            "low_risk": len(at_risk_members) - high_risk_count - medium_risk_count,
            "risk_percentage": round(len(at_risk_members) / total_active * 100, 1) if total_active > 0 else 0,
        },
        "risk_distribution": {"payment_issues": len(payment_failures), "inactive": len(inactive_members)},
    }


def detect_seasonal_patterns():
    """Detect seasonal patterns in membership and revenue"""
    # Whole years, so that every calendar month counts the same
    months = _complete_months(36)
    months = months[len(months) % 12 :]
    if not months:
        return {"error": _("There are no seasons: they need 12 complete months with members.")}

    months_data = {}
    for month, new_members in zip(months, _new_members_per_month(months)):
        months_data.setdefault(month.month, []).append(new_members)

    # Nothing to compare, and nothing to divide by (#1503)
    if not any(any(counts) for counts in months_data.values()):
        return {"error": _("There are no seasons: nobody joined in the last three years.")}

    seasonal_indices = {}
    # Calculate average for each month
    overall_avg = sum(sum(counts) for counts in months_data.values()) / sum(
        len(counts) for counts in months_data.values()
    )

    # From January to December
    for month, counts in sorted(months_data.items()):
        month_avg = sum(counts) / len(counts)
        seasonal_indices[month] = month_avg / overall_avg

    # Identify peak and low seasons
    sorted_months = sorted(seasonal_indices.items(), key=lambda x: x[1], reverse=True)
    peak_months = sorted_months[:3]
    low_months = sorted_months[-3:]

    return {
        "seasonal_indices": {calendar.month_name[k]: round(v, 2) for k, v in seasonal_indices.items()},
        "peak_seasons": [{"month": calendar.month_name[m[0]], "index": round(m[1], 2)} for m in peak_months],
        "low_seasons": [{"month": calendar.month_name[m[0]], "index": round(m[1], 2)} for m in low_months],
        "insights": generate_seasonal_insights(seasonal_indices),
    }


def calculate_growth_scenarios():
    """Calculate different growth scenarios"""
    current_members = count_members(*member_on_sql(getdate()))
    current_revenue = calculate_current_annual_revenue()

    # Base growth rate from historical data
    base_growth_rate = calculate_historical_growth_rate()
    current_state = {
        "members": current_members,
        "annual_revenue": round(current_revenue, 2),
        "growth_rate": None if base_growth_rate is None else round(base_growth_rate, 1),
    }
    if base_growth_rate is None:
        months = len(_complete_months(24))
        if months < 24:
            error = _(
                "There are no scenarios: they need 24 complete months with members, and there are {0}."
            ).format(months)
        else:
            error = _("There are no scenarios: nobody joined in the year before the last 12 complete months.")
        return {"error": error, "current_state": current_state}

    # Also when fewer people join, a better scenario has the higher rate. Nobody loses more than everyone.
    half_as_much = abs(base_growth_rate) * 0.5

    scenarios = {
        "conservative": {
            "name": "Conservative",
            "growth_rate": max(-100, base_growth_rate - half_as_much),
            "description": "Assumes reduced growth due to market conditions",
        },
        "moderate": {
            "name": "Moderate",
            "growth_rate": base_growth_rate,
            "description": "Maintains current growth trajectory",
        },
        "optimistic": {
            "name": "Optimistic",
            "growth_rate": base_growth_rate + half_as_much,
            "description": "Assumes successful growth initiatives",
        },
        "aggressive": {
            "name": "Aggressive",
            "growth_rate": base_growth_rate + 2 * half_as_much,
            "description": "Requires significant investment and campaigns",
        },
    }

    # Calculate projections for each scenario
    for key, scenario in scenarios.items():
        growth_rate = scenario["growth_rate"] / 100

        # 1-year projection
        year1_members = int(current_members * (1 + growth_rate))
        year1_revenue = current_revenue * (1 + growth_rate)

        # 3-year projection
        year3_members = int(current_members * (1 + growth_rate) ** 3)
        year3_revenue = current_revenue * (1 + growth_rate) ** 3

        scenario["projections"] = {
            "year_1": {
                "members": year1_members,
                "revenue": round(year1_revenue, 2),
                "new_members": year1_members - current_members,
            },
            "year_3": {
                "members": year3_members,
                "revenue": round(year3_revenue, 2),
                "total_new_members": year3_members - current_members,
            },
        }

        # Calculate required resources
        scenario["requirements"] = calculate_scenario_requirements(scenario["growth_rate"])

    return {
        "current_state": current_state,
        "scenarios": scenarios,
    }


def generate_recommendations():
    """Generate actionable recommendations based on analytics"""
    recommendations = []

    # Analyze current state
    growth_rate = calculate_historical_growth_rate()
    current_churn = calculate_current_churn_rate()
    revenue_per_member = calculate_average_revenue_per_member()

    # Growth recommendations
    if growth_rate is not None and growth_rate < 5:
        recommendations.append(
            {
                "category": "Growth",
                "priority": "High",
                "recommendation": "Implement targeted acquisition campaigns",
                "impact": "Could increase new member acquisition by 20-30%",
                "actions": [
                    "Launch referral program with incentives",
                    "Partner with aligned organizations",
                    "Increase social media presence",
                ],
            }
        )

    # Retention recommendations
    if current_churn > 10:
        saved = int(count_members(*member_on_sql(getdate())) * 0.02)
        recommendations.append(
            {
                "category": "Retention",
                "priority": "Critical",
                "recommendation": "Focus on member retention programs",
                "impact": _(
                    "Bringing churn down by two percentage points, from {0}% to {1}%, would keep {2} a year"
                ).format(
                    f"{current_churn:.1f}",
                    f"{current_churn - 2:.1f}",
                    _("about {0} more members").format(saved) if saved else _("less than 1 more member"),
                ),
                "actions": [
                    "Implement member engagement scoring",
                    "Create re-engagement campaigns for at-risk members",
                    "Improve member benefits and communication",
                ],
            }
        )

    # Revenue recommendations
    if revenue_per_member < 100:  # Adjust threshold as needed
        recommendations.append(
            {
                "category": "Revenue",
                "priority": "Medium",
                "recommendation": "Optimize membership pricing and value",
                "impact": "10% increase in average member value could generate additional revenue",
                "actions": [
                    "Review and adjust membership tiers",
                    "Introduce premium benefits",
                    "Implement dynamic pricing strategies",
                ],
            }
        )

    # Operational recommendations
    payment_failure_rate = calculate_payment_failure_rate()
    if payment_failure_rate > 5:
        recommendations.append(
            {
                "category": "Operations",
                "priority": "High",
                "recommendation": "Improve payment processing",
                "impact": f"Reducing payment failures could recover {int(payment_failure_rate * 0.5)}% of revenue",
                "actions": [
                    "Implement payment retry logic",
                    "Send payment reminder notifications",
                    "Offer alternative payment methods",
                ],
            }
        )

    # Seasonal recommendations
    seasonal_patterns = detect_seasonal_patterns()
    peak_months = [m["month"] for m in seasonal_patterns.get("peak_seasons", [])]
    if peak_months:
        recommendations.append(
            {
                "category": "Seasonal",
                "priority": "Medium",
                "recommendation": f"Prepare for peak seasons in {', '.join(peak_months[:2])}",
                "impact": "Proper preparation could maximize conversion during high-traffic periods",
                "actions": [
                    "Increase marketing budget 1 month before peak",
                    "Ensure adequate support staff",
                    "Prepare targeted campaigns",
                ],
            }
        )

    return sorted(
        recommendations, key=lambda x: {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}.get(x["priority"], 4)
    )


# Helper functions
def _complete_months(limit):
    """First day of the last complete months, oldest first; not from before the first member joined"""
    this_month = getdate().replace(day=1)
    first_joined = frappe.db.sql(
        f"SELECT MIN(m.member_since) FROM `tabMember` m WHERE {NEW_MEMBER_SQL}",
        ["1000-01-01", getdate()],
    )[0][0]
    if not first_joined:
        return []
    months = [getdate(add_months(this_month, -back)) for back in range(limit, 0, -1)]
    return [month for month in months if month >= first_joined.replace(day=1)]


def _new_members_per_month(months):
    """Number of new members in each of these consecutive months, also 0"""
    joined = dict(
        frappe.db.sql(
            f"""
        SELECT DATE_FORMAT(m.member_since, '%%Y-%%m') as month, COUNT(*)
        FROM `tabMember` m
        WHERE {NEW_MEMBER_SQL}
        GROUP BY month
    """,
            [months[0], get_last_day(months[-1])],
        )
    )
    return [joined.get(month.strftime("%Y-%m"), 0) for month in months]


def get_seasonal_revenue_factors():
    """Get seasonal adjustment factors for revenue"""
    # This would ideally be calculated from historical data
    # For now, using typical patterns
    return {
        1: 1.1,  # January - New Year resolutions
        2: 1.05,
        3: 1.0,
        4: 0.95,
        5: 0.9,
        6: 0.9,
        7: 0.85,  # Summer low
        8: 0.85,
        9: 1.05,  # Back to routine
        10: 1.1,
        11: 1.05,
        12: 0.95,  # Holiday season
    }


def calculate_historical_growth_rate():
    """Percentage more (or fewer) new members in the last 12 complete months than in the 12 before.

    None with less than 24 complete months, or without new members to compare with.
    """
    months = _complete_months(24)
    if len(months) < 24:
        return None
    new_members = _new_members_per_month(months)
    before, last = sum(new_members[:12]), sum(new_members[12:])
    return (last - before) / before * 100 if before else None


def calculate_current_churn_rate():
    """Percentage of the members of twelve months ago who left since"""
    return churn_rate(add_months(getdate(), -12), getdate())


def calculate_average_revenue_per_member():
    """Calculate average annual revenue per member"""
    memberships = sum(row["count"] for row in get_membership_types_on(getdate()))
    return calculate_current_annual_revenue() / memberships if memberships else 0


def calculate_current_annual_revenue():
    """Calculate current annual revenue from all members"""
    return sum(flt(row.revenue) for row in get_membership_types_on(getdate()))


def calculate_payment_failure_rate():
    """Calculate payment failure rate"""
    total_invoices = frappe.db.count(
        "Sales Invoice",
        {"member": ["!=", ""], "docstatus": 1, "posting_date": [">=", add_months(getdate(), -12)]},
    )

    failed_invoices = frappe.db.count(
        "Sales Invoice",
        {"member": ["!=", ""], "status": "Overdue", "posting_date": [">=", add_months(getdate(), -12)]},
    )

    return (failed_invoices / total_invoices * 100) if total_invoices > 0 else 0


def calculate_scenario_requirements(growth_rate):
    """Calculate resource requirements for a growth scenario"""
    # Simplified calculation - would be more complex in reality
    if growth_rate < 5:
        return {
            "marketing_budget_increase": "10%",
            "staff_requirements": "Maintain current",
            "technology_investment": "Minor upgrades",
        }
    elif growth_rate < 10:
        return {
            "marketing_budget_increase": "25%",
            "staff_requirements": "+1-2 FTE",
            "technology_investment": "Automation tools",
        }
    elif growth_rate < 20:
        return {
            "marketing_budget_increase": "50%",
            "staff_requirements": "+3-5 FTE",
            "technology_investment": "Platform scaling",
        }
    else:
        return {
            "marketing_budget_increase": "100%+",
            "staff_requirements": "+5-10 FTE",
            "technology_investment": "Major infrastructure",
        }


def generate_seasonal_insights(seasonal_indices):
    """Generate insights from seasonal patterns"""
    insights = []

    # Find the highest and lowest months
    max_month = max(seasonal_indices.items(), key=lambda x: x[1])
    min_month = min(seasonal_indices.items(), key=lambda x: x[1])

    variance = max_month[1] - min_month[1]

    if variance > 0.5:
        insights.append("Strong seasonal variation detected - consider seasonal staffing")

    if max_month[1] > 1.3:
        insights.append(
            f"Peak season in {calendar.month_name[max_month[0]]} shows {int((max_month[1] - 1) * 100)}% higher activity"
        )

    if min_month[1] < 0.7:
        insights.append(f"Low season in {calendar.month_name[min_month[0]]} requires retention focus")

    return insights
