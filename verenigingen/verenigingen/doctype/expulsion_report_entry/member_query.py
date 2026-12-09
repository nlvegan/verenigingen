"""Link query for the Expulsion Report Entry `member_id` field (#3824)."""

from typing import Optional

import frappe


@frappe.whitelist(methods=["POST"])
def get_members_with_executed_termination(
    doctype: str, txt, searchfield, start, page_len, filters: Optional[dict | list] = None, **kwargs
):
    """Members that have an Executed Membership Termination Request.

    The form's `member_id` filter used to name `frappe.client.get_list`, whose signature
    is not a link query's, so the dropdown raised instead of listing anyone (#3824).
    Scoped like the doctype: only a user who may create an Expulsion Report Entry gets
    rows; everyone else gets an empty list (the Member list is otherwise their own
    business). Whitelisted because `search_widget` checks `is_whitelisted` on a custom query
    (frappe/desk/search.py).
    """
    if not frappe.has_permission("Expulsion Report Entry", "create"):
        return []

    termination = frappe.qb.DocType("Membership Termination Request")
    executed_members = (
        frappe.qb.from_(termination).select(termination.member).where(termination.status == "Executed")
    )
    member = frappe.qb.DocType("Member")
    query = (
        frappe.qb.from_(member)
        .select(member.name, member.full_name)
        .where(member.name.isin(executed_members))
        .orderby(member.name)
        .limit(int(page_len))
        .offset(int(start))
    )
    if txt:
        pattern = f"%{txt}%"
        query = query.where((member.name.like(pattern)) | (member.full_name.like(pattern)))
    return query.run()
