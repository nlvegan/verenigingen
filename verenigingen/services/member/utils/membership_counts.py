"""Who joined, who left and who was a member on a day: one definition for the page Membership
Analytics, its snapshots and forecast, the goals and the alerts.

The status of a member is that of today. What was true on a day in the past comes from the dates: member_since
and member_end_date (#4938). An executed termination fills in the end date, whatever its reason. An import does
not: it only sets the status. Who left without a date is in no figure about the past; see LEFT_WITHOUT_DATE_SQL.

Every condition is on ``tabMember`` with the alias m.
"""

from datetime import timedelta

import frappe
from frappe.utils import getdate

# Two parameters: first and last day. A rejected application is no new member (#4914).
NEW_MEMBER_SQL = "m.status != 'Rejected' AND m.member_since BETWEEN %s AND %s"

# Two parameters: first and last day. Everyone who is no longer a member, also who died.
LOST_MEMBER_SQL = (
    "m.status IN ('Quit', 'Banned', 'Suspended', 'Deceased') AND m.member_end_date BETWEEN %s AND %s"
)

LEFT_SQL = "m.status IN ('Quit', 'Banned', 'Deceased')"
LEFT_WITHOUT_DATE_SQL = f"{LEFT_SQL} AND m.member_end_date IS NULL"


def left_later_sql(day):
    """Condition and parameters: was a member at the end of that day, and has left since.

    Nobody has left later than today: an executed termination ends a membership at once, also with a later date.
    """
    if getdate(day) >= getdate():
        return "1 = 0", []
    return f"({LEFT_SQL} AND m.member_since <= %s AND m.member_end_date > %s)", [day, day]


def member_on_sql(day):
    """Condition and parameters: was a member at the end of that day"""
    left_later, params = left_later_sql(day)
    return (
        "((m.status IN ('Active', 'Suspended') AND m.member_since <= %s"
        f" AND (m.member_end_date IS NULL OR m.member_end_date > %s)) OR {left_later})",
        [day, day, *params],
    )


def count_members(condition, params, filter_conditions="", filter_params=()):
    """Number of members that meet the condition and the filters"""
    return frappe.db.sql(
        f"SELECT COUNT(*) FROM `tabMember` m WHERE {condition}{filter_conditions}",
        [*params, *filter_params],
    )[0][0]


def retention_rate(start_date, end_date, filter_conditions="", filter_params=()):
    """Percentage of the members at the start who did not leave from start_date to end_date.

    None if there were no members at the start.
    """
    at_start, params = member_on_sql(getdate(start_date) - timedelta(days=1))
    members = count_members(at_start, params, filter_conditions, filter_params)
    if not members:
        return None
    lost = count_members(
        f"{at_start} AND {LOST_MEMBER_SQL}",
        [*params, start_date, end_date],
        filter_conditions,
        filter_params,
    )
    return (members - lost) / members * 100


def churn_rate(start_date, end_date):
    """Percentage of the members at the start who left from start_date to end_date, 0 without members"""
    retained = retention_rate(start_date, end_date)
    return 0 if retained is None else 100 - retained


def growth_figures(start_date, end_date, filter_conditions="", filter_params=()):
    """Who joined and left from start_date to end_date, and the growth since the day before"""
    new_members, lost_members = (
        count_members(condition, [start_date, end_date], filter_conditions, filter_params)
        for condition in (NEW_MEMBER_SQL, LOST_MEMBER_SQL)
    )
    at_start = count_members(
        *member_on_sql(getdate(start_date) - timedelta(days=1)), filter_conditions, filter_params
    )
    net_growth = new_members - lost_members
    return {
        "new_members": new_members,
        "lost_members": lost_members,
        "net_growth": net_growth,
        "growth_rate": net_growth / at_start * 100 if at_start else 0,
    }
