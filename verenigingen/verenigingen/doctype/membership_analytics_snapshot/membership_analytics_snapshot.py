# Copyright (c) 2025, Verenigingen and contributors
# For license information, please see license.txt

import json
from collections import Counter
from datetime import timedelta

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, add_months, flt, getdate, today

from verenigingen.services.member.utils.member_age_service import calculate_plausible_age
from verenigingen.services.member.utils.membership_counts import (
    churn_rate,
    count_members,
    growth_figures,
    member_on_sql,
    retention_rate,
)
from verenigingen.utils.dutch_provinces import region_of
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api
from verenigingen.verenigingen.page.membership_analytics.membership_analytics import (
    SnapshotPeriod,
    calculate_projected_revenue,
    get_chapter_segmentation,
    get_cohort_analysis,
    get_everybody_by_type_on,
    get_join_year_segmentation,
    get_membership_types_on,
)


class MembershipAnalyticsSnapshot(Document):
    pass


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def create_snapshot(snapshot_type="Daily", specific_date=None):
    """Create analytics snapshot for the specified type and date"""
    # Always coerce to a date object: calculate_period() calls date methods like
    # .replace(month=...)/.strftime() on it. today() returns a str, so use getdate()
    # (getdate() with no arg returns today's date) for the no-specific_date case.
    snapshot_date = getdate(specific_date) if specific_date else getdate()

    # Check if snapshot already exists
    existing = frappe.db.exists(
        "Membership Analytics Snapshot", {"snapshot_date": snapshot_date, "snapshot_type": snapshot_type}
    )

    if existing:
        frappe.throw(f"Snapshot for {snapshot_date} ({snapshot_type}) already exists")

    # Calculate period based on snapshot type
    period = calculate_period(snapshot_type, snapshot_date)

    # Create snapshot document
    snapshot = frappe.get_doc(
        {
            "doctype": "Membership Analytics Snapshot",
            "snapshot_date": snapshot_date,
            "snapshot_type": snapshot_type,
            "period": period["label"],
            "counted_from_dates": 1,
        }
    )

    # Calculate and store metrics
    calculate_member_metrics(snapshot, period)
    calculate_financial_metrics(snapshot, period)
    calculate_segmentation_data(snapshot, period)
    calculate_cohort_data(snapshot, period)

    # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
    from verenigingen.utils.secure_operations import secure_document_operation

    snapshot_result = secure_document_operation(
        operation="insert",
        doc=snapshot,
        justification=f"Create {snapshot_type} analytics snapshot for {snapshot_date}",
        required_permissions=["Membership Analytics Snapshot:create"],
    )

    if not snapshot_result.success:
        frappe.logger().error(f"Failed to create analytics snapshot: {'; '.join(snapshot_result.errors)}")
        frappe.throw(_("Failed to create analytics snapshot: {0}").format("; ".join(snapshot_result.errors)))
    frappe.db.commit()

    return snapshot.name


def calculate_period(snapshot_type, snapshot_date):
    """Calculate period start and end dates based on snapshot type"""
    if snapshot_type == "Daily":
        start_date = snapshot_date
        end_date = snapshot_date
        label = snapshot_date.strftime("%Y-%m-%d")
    elif snapshot_type == "Weekly":
        # Week starts on Monday
        start_date = snapshot_date - timedelta(days=snapshot_date.weekday())
        end_date = start_date + timedelta(days=6)
        label = f"Week {start_date.strftime('%Y-%W')}"
    elif snapshot_type == "Monthly":
        start_date = snapshot_date.replace(day=1)
        end_date = add_months(start_date, 1) - timedelta(days=1)
        label = snapshot_date.strftime("%B %Y")
    elif snapshot_type == "Quarterly":
        quarter = (snapshot_date.month - 1) // 3 + 1
        start_month = (quarter - 1) * 3 + 1
        start_date = snapshot_date.replace(month=start_month, day=1)
        end_date = add_months(start_date, 3) - timedelta(days=1)
        label = f"Q{quarter} {snapshot_date.year}"
    else:  # Yearly
        start_date = snapshot_date.replace(month=1, day=1)
        end_date = snapshot_date.replace(month=12, day=31)
        label = str(snapshot_date.year)

    return {"start_date": start_date, "end_date": end_date, "label": label}


def _last_day(period):
    """The day for which a snapshot counts the members: the end of its period, but not later than today"""
    return min(getdate(period["end_date"]), getdate())


def calculate_member_metrics(snapshot, period):
    """Members at the end of the period, and who joined and left in it, as on the page"""
    start_date, end_date = period["start_date"], period["end_date"]
    member_on, params = member_on_sql(_last_day(period))

    snapshot.total_members = count_members(member_on, params)
    # A suspension has no date: who is suspended now counts as suspended in the past too.
    snapshot.active_members = count_members(f"{member_on} AND m.status != 'Suspended'", params)
    snapshot.update(growth_figures(start_date, end_date))
    snapshot.retention_rate = retention_rate(start_date, end_date) or 0
    snapshot.churn_rate = churn_rate(start_date, end_date)


def calculate_financial_metrics(snapshot, period):
    """Income of a year, from the fees of the members at the end of the period"""
    day = _last_day(period)
    membership_types = get_membership_types_on(day)
    memberships = sum(row["count"] for row in membership_types)

    snapshot.total_revenue = sum(flt(row.revenue) for row in membership_types)
    snapshot.average_member_value = snapshot.total_revenue / memberships if memberships else 0
    snapshot.projected_annual_revenue = calculate_projected_revenue(day.year)


def _snapshot_age_band(age):
    """Snapshot band label for an age; the age itself is the owner's (#3832)."""
    if age is None:
        return "Unknown"
    if age < 25:
        return "Under 25"
    if age >= 65:
        return "65+"
    lower = 25 + (age - 25) // 10 * 10
    return f"{lower}-{lower + 9}"


def calculate_segmentation_data(snapshot, period):
    """Calculate segmentation breakdowns"""
    day = _last_day(period)
    snapshot_period = SnapshotPeriod(period["start_date"], period["end_date"], day)

    snapshot.by_chapter = json.dumps(
        [
            {"chapter": row.name, "member_count": row.total_members, "new_members": row.new_members}
            for row in get_chapter_segmentation(day.year, "", snapshot=snapshot_period)
        ]
    )
    snapshot.by_membership_type = json.dumps(
        [
            {"membership_type": row.membership_type, "member_count": row["count"], "revenue": row.revenue}
            for row in get_everybody_by_type_on(day)
        ]
    )
    snapshot.by_join_year = json.dumps(
        [
            {"join_year": row.name, "member_count": row.total_members, "avg_fee": row.avg_fee}
            for row in get_join_year_segmentation(day.year, "", snapshot=snapshot_period)
        ]
    )

    member_on, params = member_on_sql(day)
    members = frappe.db.sql(
        f"""
        SELECT m.birth_date, m.payment_method, a.pincode, a.country
        FROM `tabMember` m
        LEFT JOIN `tabAddress` a ON m.primary_address = a.name
        WHERE {member_on}
    """,
        params,
        as_dict=True,
    )

    def count_by(label, values):
        return json.dumps([{label: value, "member_count": count} for value, count in Counter(values).items()])

    # From the postcode. A snapshot from before #4938 keeps the wrong regions of its time.
    snapshot.by_region = count_by("region", (region_of(row.pincode, row.country) for row in members))
    snapshot.by_payment_method = count_by(
        "payment_method", (row.payment_method or "Not Set" for row in members)
    )
    # The age comes from the age owner (site clock), not MariaDB's CURDATE() (#3832)
    snapshot.by_age_group = count_by(
        "age_group",
        (_snapshot_age_band(calculate_plausible_age(row.birth_date, day)) for row in members),
    )


def calculate_cohort_data(snapshot, period):
    """Retention of who joined in the last 12 months, up to the end of the period, as on the page"""
    last_month = _last_day(period).replace(day=1)
    page_cohorts = {row["cohort"]: row for row in get_cohort_analysis(cohort_interval="monthly")}

    cohort_data = []
    for months_back in range(12):
        cohort_month = getdate(add_months(last_month, -months_back))
        cohort = page_cohorts.get(cohort_month.strftime("%b %Y"))
        if cohort:
            row = {"cohort": cohort_month.strftime("%Y-%m"), "initial": cohort["initial"]}
            for step in cohort["retention"][1 : months_back + 1]:
                row[f"month_{step['month']}"] = {"count": step["count"], "percentage": step["rate"]}
            cohort_data.append(row)

    snapshot.cohort_data = json.dumps(cohort_data)


def _last_days_of_ended_periods(today_date):
    """Type and last day of the periods that have just ended. For days also the one before: the job can miss one."""
    yesterday = add_days(today_date, -1)
    ended = [("Daily", add_days(yesterday, -1)), ("Daily", yesterday)]
    for snapshot_type in ("Weekly", "Monthly", "Quarterly", "Yearly"):
        # The day before the period of today began
        start_date = calculate_period(snapshot_type, today_date)["start_date"]
        ended.append((snapshot_type, add_days(start_date, -1)))
    return ended


def create_scheduled_snapshots():
    """Create the snapshots of the periods that have just ended (called by scheduler, every day)"""
    # A snapshot that is already there is skipped, so a second or a later run makes what is missing.
    for snapshot_type, last_day in _last_days_of_ended_periods(getdate(today())):
        if frappe.db.exists(
            "Membership Analytics Snapshot", {"snapshot_date": last_day, "snapshot_type": snapshot_type}
        ):
            continue
        try:
            create_snapshot(snapshot_type, last_day)
        except Exception:
            # create_snapshot commits, so this undoes only the type that failed.
            frappe.db.rollback()
            frappe.log_error(
                title=f"Analytics snapshot not made: {snapshot_type} {last_day}",
                message=frappe.get_traceback(),
            )
            frappe.db.commit()
