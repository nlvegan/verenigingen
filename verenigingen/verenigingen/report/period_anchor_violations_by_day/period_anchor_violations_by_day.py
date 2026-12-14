"""
Period Anchor Violations by Day
===============================

By-day count of the Error Log rows written by the running-period invariant guard
(``InvoiceGenerator._check_period_anchor``, #882). The guard is non-blocking by
design, so these rows are its only output; this report makes the number, and its
trend, visible (#930). Once the catch-up violations (#884/#890) are fixed the
count should fall to near zero.

Rows are keyed on the Error Log ``method`` column, which is where
``frappe.log_error(title=...)`` stores the title. The guard's internal-failure
rows ("Period Anchor Guard Failed - ...") are counted in their own column: a
guard that errors out writes no violation row, so a falling violation count
only means something while that column stays at zero.
"""

import frappe
from frappe import _
from frappe.utils import add_days, getdate, today

# Must match the titles in InvoiceGenerator._check_period_anchor.
VIOLATION_TITLE_PREFIX = "Period Anchor Violation - "
GUARD_FAILED_TITLE_PREFIX = "Period Anchor Guard Failed - "


def execute(filters=None):
    filters = filters or {}
    from_date, to_date = _get_date_range(filters)
    data = get_data(from_date, to_date)
    return get_columns(), data, None, get_chart(data)


def _get_date_range(filters):
    to_date = getdate(filters.get("to_date") or today())
    from_date = getdate(filters.get("from_date") or add_days(to_date, -30))
    if from_date > to_date:
        frappe.throw(_("From Date cannot be after To Date"))
    return from_date, to_date


def get_columns():
    return [
        {"fieldname": "day", "label": _("Date"), "fieldtype": "Date", "width": 120},
        {"fieldname": "violations", "label": _("Period Anchor Violations"), "fieldtype": "Int", "width": 190},
        {"fieldname": "guard_failures", "label": _("Guard Failures"), "fieldtype": "Int", "width": 140},
    ]


def get_data(from_date, to_date):
    # Error Log is read directly through the query builder, so check the
    # permission explicitly rather than relying on the report roles alone.
    frappe.has_permission("Error Log", "read", throw=True)

    error_log = frappe.qb.DocType("Error Log")
    day = frappe.qb.functions("DATE", error_log.creation)
    is_violation = (
        frappe.qb.terms.Case().when(error_log.method.like(VIOLATION_TITLE_PREFIX + "%"), 1).else_(0)
    )
    is_failure = (
        frappe.qb.terms.Case().when(error_log.method.like(GUARD_FAILED_TITLE_PREFIX + "%"), 1).else_(0)
    )

    return (
        frappe.qb.from_(error_log)
        .select(
            day.as_("day"),
            frappe.qb.functions("SUM", is_violation).as_("violations"),
            frappe.qb.functions("SUM", is_failure).as_("guard_failures"),
        )
        .where(error_log.creation >= from_date)
        .where(error_log.creation < add_days(to_date, 1))
        .where(
            error_log.method.like(VIOLATION_TITLE_PREFIX + "%")
            | error_log.method.like(GUARD_FAILED_TITLE_PREFIX + "%")
        )
        .groupby(day)
        .orderby(day)
        .run(as_dict=True)
    )


def get_chart(data):
    if not data:
        return None
    return {
        "data": {
            "labels": [str(row["day"]) for row in data],
            "datasets": [{"name": _("Violations"), "values": [int(row["violations"]) for row in data]}],
        },
        "type": "line",
    }
