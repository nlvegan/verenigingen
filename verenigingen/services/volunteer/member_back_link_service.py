"""Keep Member.volunteer_record equal to the reverse of Volunteer.member (#868).

Volunteer.member is unique and authoritative; Member.volunteer_record is its stored mirror,
read by field_sync_service, the member merge and the VIP import. Written with set_value (no
Member hooks), like the other writers of the pair.
"""

import frappe
from frappe.model.delete_doc import get_dynamic_linked_docs, get_linked_docs


def sync_member_back_link(volunteer) -> None:
    """Point the member at this volunteer; release the member it was moved away from."""
    previous = volunteer.get_doc_before_save()
    old_member = previous.get("member") if previous else None
    if old_member and old_member != volunteer.member:
        _clear_if_pointing_at(old_member, volunteer.name)
    if volunteer.member:
        frappe.db.set_value(
            "Member", volunteer.member, "volunteer_record", volunteer.name, update_modified=False
        )


def clear_member_back_link(volunteer) -> None:
    if volunteer.member:
        _clear_if_pointing_at(volunteer.member, volunteer.name)


def release_member_back_link_on_trash(volunteer) -> None:
    """Clear the pointer so it does not block the delete, unless something else will.

    on_trash runs BEFORE Frappe's link check. If another link refuses the delete, clearing
    here would leave a surviving volunteer with no back-link (the write outlives the
    refusal outside a web request), so clear only when the member is the sole blocker.
    A forced delete skips the check; after_delete clears it then.
    """
    if not volunteer.member:
        return
    if _other_blockers(volunteer):
        return
    clear_member_back_link(volunteer)


def _other_blockers(volunteer) -> list:
    blockers = get_linked_docs(volunteer, "Delete") + get_dynamic_linked_docs(volunteer, "Delete")
    return [
        b
        for b in blockers
        if not (b["reference_doctype"] == "Member" and b["reference_docname"] == volunteer.member)
    ]


def _clear_if_pointing_at(member_name: str, volunteer_name: str) -> None:
    if frappe.db.get_value("Member", member_name, "volunteer_record") == volunteer_name:
        frappe.db.set_value("Member", member_name, "volunteer_record", None, update_modified=False)
