"""Which members a report, chart or dashboard method may read for the calling user.

One rule, the Member list's own: staff and administrators read every member, a chapter board seat the
members of the chapters where it holds an active seat, a member only themselves, anyone else nobody.
`frappe.get_all` and raw SQL skip the Member permission hook, so a report that reads members that way
applies it through the functions below. They add no rule and no quoting of their own: the condition
comes, unchanged, from `scope_condition_for_alias`, the one place that turns a doctype's list rule into
raw SQL. They only give it the two shapes these reports need: a test on a column that holds a Member
name (the report's own table is not Member), and a filter over rows that were already fetched.
"""

import frappe

from verenigingen.utils.security.permission_existence_guard import scope_condition_for_alias


def member_scope_sql(column):
    """An SQL condition limiting `column` (a Member name, e.g. "m.name") to the members the session user
    may read, or "" when the user reads every member. Like every `scope_condition_for_alias` fragment it
    is written for a query that is run WITH a params argument (see the quoting note there)."""
    condition = scope_condition_for_alias("Member", "tabMember")
    if not condition:
        return ""
    return f"{column} IN (SELECT `tabMember`.`name` FROM `tabMember` WHERE {condition})"


def readable_member_names(member_names):
    """The subset of `member_names` (a set) that the session user may read."""
    names = list(member_names)
    if not names:
        return set()
    condition = member_scope_sql("`name`")
    if not condition:
        return set(names)
    return set(
        frappe.db.sql_list(
            f"SELECT `name` FROM `tabMember` WHERE `name` IN %(names)s AND {condition}", {"names": names}
        )
    )


def keep_readable_members(rows, member_key="name"):
    """`rows` (dicts) whose `member_key` names a member the session user may read, in their order."""
    readable = readable_member_names({row[member_key] for row in rows})
    return [row for row in rows if row[member_key] in readable]
