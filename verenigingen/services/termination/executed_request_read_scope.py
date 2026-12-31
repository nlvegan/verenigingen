"""Which executed termination requests a chapter's board may still read.

A termination disables the member's Chapter Member row, so the rule that shows a board the
requests of its chapter's members stops matching the moment the request is executed. The board
keeps READ of that request (not of the Member) for the chapters the member belonged to when
the request was made.

Those chapters are recorded on the request at insert (Membership Termination Request
.member_chapters, written by the request itself and set_only_once). The chapter history on the
Member cannot answer this afterwards: a termination closes the entry of a chapter the member
had only asked to join exactly like the entry of a chapter the member was in.

One condition for the list and for the document.
"""

import frappe

REQUEST_TABLE = "`tabMembership Termination Request`"


def executed_request_condition(chapters, request=REQUEST_TABLE):
    """SQL condition on `request` (table or alias): it is Executed and one of `chapters` is recorded
    on it. "1=0" without chapters. Chapter names are escaped here."""
    if not chapters:
        return "1=0"
    chapter_list = ", ".join(frappe.db.escape(chapter) for chapter in chapters)
    return f"""({request}.status = 'Executed' AND EXISTS (
        SELECT 1 FROM `tabMembership Termination Request Chapter` mtrc
        WHERE mtrc.parent = {request}.name
        AND mtrc.parenttype = 'Membership Termination Request'
        AND mtrc.chapter IN ({chapter_list})
    ))"""


def is_executed_request_of_chapters(request_name, chapters):
    """Whether the stored request `request_name` meets executed_request_condition for `chapters`."""
    if not request_name or not chapters:
        return False
    return bool(
        frappe.db.sql(
            f"SELECT 1 FROM {REQUEST_TABLE} WHERE name = %s AND {executed_request_condition(chapters)} LIMIT 1",
            request_name,
        )
    )
