"""Keep members who were never invoiced from being billed for past years (#4023).

The first invoice now starts at the membership start date. A member imported with a start date years
back, and not invoiced since, would therefore be billed every period since. This patch gives each
such schedule a coverage_anchor_date at the start of the running period (on the member's own grid)
that contains today, so only that period is billed.

Scope: non-template schedules that are not Cancelled, with no anchor and a billing frequency, whose
earliest active membership (an ordinary one before a Lifetime one) started before today and whose
member was never invoiced. "Invoiced" is decided by `never_invoiced_rule.has_own_submitted_invoice`, the rule the coverage report uses: a
submitted invoice with coverage dates; a draft or a cancelled invoice is not a bill; on a customer
shared with another member only an invoice that names the member is theirs. Imported members and
members whose approval invoice failed cannot be told apart in the data (Member.import_source_type
exists only for imports made since #1777), so both are treated the same way: nothing earlier than the
current period is billed.

A schedule whose period cannot be worked out (a start too far back, an unknown frequency) is anchored
at today instead, so it is not billed for the past either, and is written to the Error Log.

All or nothing. A schedule whose anchor cannot be WRITTEN (a database error) is left unanchored,
because a wrong anchor would move the member's own period dates for good. The patch goes through ALL
schedules and then raises one error that names every such schedule, with the reason and what to do.
Frappe runs a patch in one transaction and rolls it back when it raises, so on that failure NONE of
this run's anchors and no Error Log row are kept, and the next migrate does every schedule again. That
is intended: the migrate stops, and the daily run does not bill anybody for the past in between. The
patch is listed in the `never_skip_patches` hook so `migrate --skip-failing` cannot let it through
either. A lock or deadlock error is raised at once. A schedule that has an anchor (also one set by hand
after a failure) is skipped; a run that finds nothing to do changes nothing.
"""

import frappe
from frappe.utils import getdate, today

from verenigingen.services.billing.billing_period_calculator import NO_DUES_SCHEDULE_TYPES_SQL
from verenigingen.services.billing.never_invoiced_rule import has_own_submitted_invoice
from verenigingen.services.billing.running_period_anchor import running_period_start_containing
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, rollback_to_savepoint

# Candidates only. Whether a candidate was ever invoiced is decided by the same Python rule the
# coverage report uses (never_invoiced_rule), so the two cannot differ.
# The grid is the ordinary membership's: a Lifetime membership has no periods (#4450). Its start counts
# only for a member who has nothing else, whose older schedule must not bill the past either.
FIRST_START = f"""COALESCE(
        MIN(CASE WHEN ms.membership_type NOT IN {NO_DUES_SCHEDULE_TYPES_SQL} THEN ms.start_date END),
        MIN(ms.start_date))"""
CANDIDATE_SCHEDULES = f"""
    SELECT d.name, d.member, m.customer, d.billing_frequency, d.custom_frequency_number,
           d.custom_frequency_unit, {FIRST_START} AS start_date
    FROM `tabMembership Dues Schedule` d
    JOIN `tabMember` m ON m.name = d.member
    JOIN `tabMembership` ms ON ms.member = d.member AND ms.status = 'Active' AND ms.docstatus = 1
    WHERE d.is_template = 0 AND d.status != 'Cancelled'
      AND d.coverage_anchor_date IS NULL
      AND IFNULL(d.billing_frequency, '') != ''
    GROUP BY d.name
    HAVING {FIRST_START} < %s
"""


def execute():
    if not frappe.db.exists("DocType", "Membership Dues Schedule"):
        return
    on_date = getdate(today())
    anchored, problems, failed = 0, [], []
    for row in frappe.db.sql(CANDIDATE_SCHEDULES, (on_date,), as_dict=True):
        if has_own_submitted_invoice(row.member, row.customer):
            continue
        if _anchor_row(row, on_date, problems, failed):
            anchored += 1
    print(f"anchor_uninvoiced_schedules_4023: {anchored} anchored, {len(problems) + len(failed)} with a problem")
    if failed:
        # Frappe rolls the whole patch back on this error: no anchor and no Error Log row of this run
        # is kept, so everything the staff need is in the message (the problems too).
        raise frappe.ValidationError(_failure_message(failed, problems))
    if problems:
        # A row that could not be worked out is anchored at today, so it is safe; it is written to the Error Log.
        frappe.log_error(
            title="Dues schedules left unanchored by the 4023 patch",
            message="The periods of these schedules could not be worked out, so each was anchored at "
            "today (as the line says) and is not billed for the past:\n" + "\n".join(problems),
        )


def _failure_message(failed, problems) -> str:
    text = (
        "The 4023 patch could not write the anchor of these dues schedules, so the migrate stops and "
        "this run's anchors are rolled back (all or nothing). Without an anchor the daily run would bill "
        "these members from their membership start.\n"
        + "\n".join(failed)
        + "\nFor each schedule: fix the cause (the error above), or set its 'Coverage Anchor Date' by hand "
        "to the first day of the member's current running period (the member's own day of the month, "
        "in the period that contains today), then run the migrate again. A schedule that has an "
        "anchor is skipped."
    )
    if problems:
        text += (
            "\nSchedules whose periods could not be worked out (they would be anchored at today):\n"
            + "\n".join(problems)
        )
    return text


def _anchor_row(row, on_date, problems, failed) -> bool:
    try:
        anchor = running_period_start_containing(
            row.start_date,
            on_date,
            row.billing_frequency,
            row.custom_frequency_number,
            row.custom_frequency_unit,
        )
    except Exception as e:
        # The period cannot be worked out: nothing before today is billed, and the row is logged.
        return _write_anchor(
            row, on_date, problems, failed, f"{row.name}: {type(e).__name__}: {e}", "anchored at today"
        )
    if anchor <= getdate(row.start_date):
        return False
    return _write_anchor(row, anchor, problems, failed)


def _write_anchor(row, anchor, problems, failed, problem=None, outcome=None) -> bool:
    """Write the anchor. A write error leaves the row unanchored (a wrong anchor would move the member's
    own periods for good) and the row goes on the list the patch raises at its end. A lock error is raised."""
    savepoint = f"anchor_4023_{frappe.generate_hash(length=8)}"
    frappe.db.savepoint(savepoint)
    try:
        frappe.db.set_value(
            "Membership Dues Schedule", row.name, "coverage_anchor_date", anchor, update_modified=False
        )
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        rollback_to_savepoint(savepoint)
        failed.append(
            f"{problem or row.name} (left unanchored, write failed: {type(e).__name__}: {e}; "
            f"member {row.member})"
        )
        return False
    if problem:
        problems.append(f"{problem} ({outcome} {anchor})")
    return True
