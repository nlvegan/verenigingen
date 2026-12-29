"""Give active Lifetime memberships a renewal date that does not end them (#5033).

With "Enforce 1-Year Minimum Period" a Lifetime membership got its start date plus one year, and the daily job
then made it Expired. Active ones get the far date here. Not those with a cancellation: the renewal date is
where that one ends. Memberships that are Expired already are only listed, in the output and in an Error Log
entry: whether such a member is still a member is for the association to say.

A second run finds nothing to change, and lists the Expired ones again.
"""

import frappe
from frappe.utils import add_years, getdate, today

from verenigingen.services.billing.billing_period_calculator import NO_DUES_SCHEDULE_TYPES_SQL
from verenigingen.verenigingen.doctype.membership.membership import LIFETIME_YEARS, get_lifetime_renewal_date

LOG_TITLE = "Expired Lifetime memberships to check (#5033)"


def execute():
    early = _early_active_ones()
    expired = _wrongly_expired_ones()
    print(
        f"#5033: {len(early)} active Lifetime membership(s) with a renewal date that is too early, "
        f"{len(expired)} Expired one(s) to check by hand"
    )

    for row in early:
        frappe.db.set_value(
            "Membership",
            row.name,
            "renewal_date",
            get_lifetime_renewal_date(row.start_date),
            update_modified=False,
        )
        if frappe.db.get_value("Member", row.member, "membership_status") == "Expired":
            frappe.db.set_value("Member", row.member, "membership_status", "Active", update_modified=False)

    if expired:
        lines = [_describe(row) for row in expired]
        for line in lines:
            print(line)
        frappe.log_error(
            title=LOG_TITLE,
            message="These Lifetime memberships became Expired after their first year. They were not changed.\n"
            + "\n".join(lines),
        )


def _early_active_ones():
    # No type but Lifetime comes near half of the 50 years, and a corrected row stays above it.
    limit = add_years(getdate(today()), LIFETIME_YEARS // 2)
    return _lifetime_memberships("Active", "AND renewal_date < %(limit)s", limit=limit)


def _wrongly_expired_ones():
    imported_as_ended = (
        "AND NOT (IFNULL(procurios_membership_id, '') != '' AND renewal_date < DATE(creation))"
        if frappe.db.has_column("Membership", "procurios_membership_id")
        else ""
    )
    return _lifetime_memberships("Expired", imported_as_ended)


def _lifetime_memberships(status, condition, **values):
    return frappe.db.sql(
        f"""
        SELECT name, member, start_date, renewal_date
        FROM `tabMembership`
        WHERE docstatus = 1 AND status = %(status)s AND start_date IS NOT NULL AND cancellation_date IS NULL
          AND membership_type IN {NO_DUES_SCHEDULE_TYPES_SQL} {condition}
        ORDER BY name
        """,
        {"status": status, **values},
        as_dict=True,
    )


def _describe(row):
    others = frappe.get_all(
        "Membership",
        filters={"member": row.member, "docstatus": 1, "status": "Active", "name": ["!=", row.name]},
        pluck="name",
    )
    return (
        f"{row.name}: member {row.member}, member status {frappe.db.get_value('Member', row.member, 'status')}, "
        f"expired after {row.renewal_date}, "
        + (f"other active membership {', '.join(others)}" if others else "no other active membership")
    )
