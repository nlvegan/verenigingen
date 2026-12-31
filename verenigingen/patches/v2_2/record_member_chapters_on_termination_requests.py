"""Record the member's chapters on the termination requests made before the field existed.

A new request records them itself at insert (Membership Termination Request.member_chapters). For
the requests already stored:

- still open (Draft, Pending, Approved): the chapters the member is in now, read as at insert;
- Executed: a chapter is recorded only when the stored facts show the member had been ACCEPTED there.
  The chapter history names the chapters for the day the termination ran, but it closes the entry of a
  chapter the member had only asked to join exactly like a real one. What tells them apart is the
  Chapter Member row: every writer that accepts a member sets `chapter_join_date` (add, approve), a
  join request leaves it empty and a request to come back clears it. The one writer that dates a row
  before acceptance is the membership application, so a chapter is recorded only when the Member's
  application_status says the application was accepted (Approved or Active). A Member made by
  hand without an application reads Pending there; that one is left empty too, on the safe side. (An
  existing Member with an empty status is given Approved by the app at its next save, and a termination
  saves the Member.)
  A chapter that fails any of this is not recorded: its board does not get the request back. Rows written by older versions of
  these writers were not examined;
- Rejected, Cancelled: left empty, they are never executed.

Requests that already carry rows are not touched. Idempotent. The counts are printed.
"""

import frappe
from frappe.utils import getdate, today

REQUEST = "Membership Termination Request"
CHILD = "Membership Termination Request Chapter"
OPEN_STATUSES = ("Draft", "Pending", "Approved")
# Member.application_status values that say the application was accepted. Every other value, an empty
# one included, leaves an executed request empty.
ACCEPTED_APPLICATION = ("Approved", "Active")


def execute():
    filled = executed_left_empty = 0
    for request in _requests_without_chapters():
        chapters = _chapters_for(request)
        _record(request.name, chapters)
        filled += bool(chapters)
        executed_left_empty += request.status == "Executed" and not chapters
    print(
        f"{REQUEST}: member chapters recorded on {filled} request(s); {executed_left_empty} executed "
        "request(s) left empty (no chapter the member is shown to have been accepted in)"
    )


def _requests_without_chapters():
    return frappe.db.sql(
        f"""
        SELECT
            r.name, r.member, r.status, r.execution_date, r.termination_date
        FROM
            `tab{REQUEST}` r
        WHERE
            r.status IN ('Draft', 'Pending', 'Approved', 'Executed')
            AND IFNULL(r.member, '') != ''
            AND NOT EXISTS (
                SELECT 1 FROM `tab{CHILD}` c WHERE c.parent = r.name AND c.parenttype = %s
            )
        """,
        REQUEST,
        as_dict=True,
    )


def _chapters_for(request):
    """The chapters to record: current ones for an open request, proven ones for an executed one."""
    if request.status in OPEN_STATUSES:
        return sorted(
            set(
                frappe.get_all(
                    "Chapter Member",
                    filters={"member": request.member, "enabled": 1, "status": "Active", "parenttype": "Chapter"},
                    pluck="parent",
                )
            )
        )
    from verenigingen.verenigingen.doctype.membership_termination_request.membership_termination_analytics import (
        get_chapters_at_termination,
    )

    if frappe.db.get_value("Member", request.member, "application_status") not in ACCEPTED_APPLICATION:
        return []
    ran_on = (request.execution_date and getdate(request.execution_date)) or request.termination_date or today()
    return [
        chapter
        for chapter in get_chapters_at_termination(request)
        if _was_accepted_by(request.member, chapter, ran_on)
    ]


def _was_accepted_by(member, chapter, ran_on):
    """A Chapter Member row of this chapter with a join date on or before the day the termination ran.
    Compared here and not in the filter: a date filter treats an empty date as the earliest one."""
    join_dates = frappe.get_all(
        "Chapter Member",
        filters={"member": member, "parent": chapter, "parenttype": "Chapter"},
        pluck="chapter_join_date",
    )
    return any(joined and getdate(joined) <= getdate(ran_on) for joined in join_dates)


def _record(request_name, chapters):
    for idx, chapter in enumerate(chapters, start=1):
        frappe.get_doc(
            {
                "doctype": CHILD,
                "parent": request_name,
                "parenttype": REQUEST,
                "parentfield": "member_chapters",
                "idx": idx,
                "chapter": chapter,
            }
        ).db_insert()
