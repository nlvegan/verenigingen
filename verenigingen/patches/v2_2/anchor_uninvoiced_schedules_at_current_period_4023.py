"""Keep members who were never invoiced from being billed for past years (#4023).

The first invoice now starts at the membership start date. A member imported with a start date years
back, and not invoiced since, would therefore be billed every period since. This patch gives each
such schedule a coverage_anchor_date at the start of the running period (on the member's own grid)
that contains today, so only that period is billed.

Scope: non-template schedules that are not Cancelled, with no anchor and a billing frequency, whose
member has no submitted invoice with coverage dates, and whose earliest active membership started
before today. An invoice is the member's own when it names the member or when the member is the only
one on its customer; on a customer shared with another member an invoice with no member is not
proven to be theirs (the rule the coverage report applies). Imported members and members whose approval invoice failed cannot be told
apart in the data (Member.import_source_type exists only for imports made since #1777), so both are
treated the same way: nothing earlier than the current period is billed. A schedule whose period
grid cannot be worked out (a start too far back, an unknown frequency) is anchored at today instead,
so it is not billed for the past either, and is written to the Error Log. A schedule with an anchor
is skipped; one that was anchored is not touched by a second run.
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
            AND (si.member = d.member
                 OR (SELECT COUNT(*) FROM `tabMember` sharer WHERE sharer.customer = m.customer) = 1)
      )
    GROUP BY d.name
    HAVING MIN(ms.start_date) < %s
"""


def execute():
    if not frappe.db.exists("DocType", "Membership Dues Schedule"):
        return
    on_date = getdate(today())
    anchored, problems = 0, []
    for row in frappe.db.sql(UNINVOICED_SCHEDULES, (on_date,), as_dict=True):
        if _anchor_row(row, on_date, problems):
            anchored += 1
    print(f"anchor_uninvoiced_schedules_4023: {anchored} anchored, {len(problems)} with a problem")
    if problems:
        # One bad row must not stop the migrate, and must not pass unseen: it is written to the Error Log.
        frappe.log_error(
            title="Dues schedules left unanchored by the 4023 patch",
            message="The period grid of these schedules could not be worked out. Each is anchored at "
            "today where it says so, and is not billed for the past; one that says 'left unanchored' "
            "would bill from the membership start:\n" + "\n".join(problems),
        )


def _anchor_row(row, on_date, problems) -> bool:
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
        return _anchor_at_today(row, on_date, f"{row.name}: {type(e).__name__}: {e}", problems)


def _anchor_at_today(row, on_date, problem, problems) -> bool:
    """Safe fallback for a row whose grid cannot be worked out: nothing before today is billed."""
    savepoint = f"anchor_4023_{frappe.generate_hash(length=8)}"
    frappe.db.savepoint(savepoint)
    try:
        frappe.db.set_value(
            "Membership Dues Schedule", row.name, "coverage_anchor_date", on_date, update_modified=False
        )
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        rollback_to_savepoint(savepoint)
        problems.append(f"{problem} (left unanchored: {type(e).__name__}: {e})")
        return False
    problems.append(f"{problem} (anchored at {on_date})")
    return True
