"""Record the member's chapters on the termination requests made before the field existed.

A new request records them itself at insert (Membership Termination Request.member_chapters). For
the requests already stored:

- still open (Draft, Pending, Approved): the chapters the member is in now, read as at insert;
- Executed: the chapter the Member's chapter history names for the day the termination ran, but only
  when it names exactly ONE. With several the history cannot tell a chapter the member was in from one
  the member had only asked to join (the termination closed both entries alike), so those requests are
  left empty and counted in the log: their board does not get the request back;
- Rejected, Cancelled: left empty, they are never executed.

Requests that already carry rows are not touched. Idempotent.
"""

import frappe

REQUEST = "Membership Termination Request"
CHILD = "Membership Termination Request Chapter"
OPEN_STATUSES = ("Draft", "Pending", "Approved")


def execute():
    filled = ambiguous = 0
    for request in _requests_without_chapters():
        chapters = _chapters_for(request)
        if chapters is None:
            ambiguous += 1
            continue
        _record(request.name, chapters)
        filled += bool(chapters)
    frappe.logger("patches").info(
        f"{REQUEST}: member chapters recorded on {filled} request(s); {ambiguous} executed request(s) "
        "left empty because the history names several chapters"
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
    """The chapters to record; None when an executed request's history names several."""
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

    chapters = get_chapters_at_termination(request)
    return None if len(chapters) > 1 else chapters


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
