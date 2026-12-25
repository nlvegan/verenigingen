"""Keep members who were never invoiced from being billed for past years (#4023).

The first invoice now starts at the membership start date. A member imported with a start date years
back, and not invoiced since, would therefore be billed every period since. This patch gives each
such schedule a coverage_anchor_date at the start of the running period (on the member's own grid)
that contains today, so only that period is billed.

Scope: non-template schedules that are not Cancelled, with no anchor and a billing frequency, whose
member's customer has no submitted invoice with coverage dates, and whose earliest active membership
started before today. Imported members and members whose approval invoice failed cannot be told
apart in the data (Member.import_source_type exists only for imports made since #1777), so both are
treated the same way: nothing earlier than the current period is billed. Idempotent: a schedule with
an anchor is skipped.
"""

import frappe
from frappe.utils import getdate, today

from verenigingen.services.billing.running_period_anchor import running_period_start_containing
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, rollback_to_savepoint

UNINVOICED_SCHEDULES = """
    SELECT d.name, d.billing_frequency, d.custom_frequency_number, d.custom_frequency_unit,
           MIN(ms.start_date) AS start_date
    FROM `tabMembership Dues Schedule` d
    JOIN `tabMember` m ON m.name = d.member
    JOIN `tabMembership` ms ON ms.member = d.member AND ms.status = 'Active' AND ms.docstatus = 1
    WHERE d.is_template = 0 AND d.status != 'Cancelled'
      AND d.coverage_anchor_date IS NULL
      AND IFNULL(d.billing_frequency, '') != ''
      AND NOT EXISTS (
          SELECT 1 FROM `tabSales Invoice` si
          WHERE si.customer = m.customer AND si.docstatus = 1 AND si.custom_coverage_end_date IS NOT NULL
      )
    GROUP BY d.name
    HAVING MIN(ms.start_date) < %s
"""


def execute():
    if not frappe.db.exists("DocType", "Membership Dues Schedule"):
        return
    on_date = getdate(today())
    anchored, failed = 0, []
    for row in frappe.db.sql(UNINVOICED_SCHEDULES, (on_date,), as_dict=True):
        if _anchor_row(row, on_date, failed):
            anchored += 1
    print(f"anchor_uninvoiced_schedules_4023: {anchored} anchored, {len(failed)} left unanchored")
    if failed:
        # One bad row must not stop the migrate, and must not pass unseen: it stays unanchored (so it
        # is NOT protected from past billing) and is written to the Error Log for staff.
        frappe.log_error(
            title="Dues schedules left unanchored by the 4023 patch",
            message="These schedules could not be anchored and would bill from the membership start:\n"
            + "\n".join(failed),
        )


def _anchor_row(row, on_date, failed) -> bool:
    savepoint = f"anchor_4023_{frappe.generate_hash(length=8)}"
    frappe.db.savepoint(savepoint)
    try:
        anchor = running_period_start_containing(
            row.start_date,
            on_date,
            row.billing_frequency,
            row.custom_frequency_number,
            row.custom_frequency_unit,
        )
        if anchor <= getdate(row.start_date):
            return False
        frappe.db.set_value(
            "Membership Dues Schedule", row.name, "coverage_anchor_date", anchor, update_modified=False
        )
        return True
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        rollback_to_savepoint(savepoint)
        failed.append(f"{row.name}: {type(e).__name__}: {e}")
        return False
