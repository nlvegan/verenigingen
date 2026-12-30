"""Which members a report, chart or dashboard method may read for the calling user.

One rule, the Member list's own (`permissions.get_member_permission_query`): staff and administrators read
every member, a chapter board seat the members of the chapters where it holds an active seat, a member
only themselves, anyone else nobody. `frappe.get_all` and raw SQL skip the Member permission hook, so a
report that reads members that way applies it through the two functions below instead of keeping a copy
of the rule.
"""

import frappe


def member_scope_sql(column, user=None):
    """An SQL condition limiting `column` (a Member name, e.g. "m.name") to the members `user` may read,
    or "" when the user reads every member. It has no placeholders and is meant for a query that is run
    WITH parameters, so a literal percent sign in a chapter name is doubled."""
    from verenigingen.permissions import get_member_permission_query

    condition = get_member_permission_query(user or frappe.session.user)
    if not condition:
        return ""
    return f"{column} IN (SELECT `tabMember`.`name` FROM `tabMember` WHERE {condition.replace('%', '%%')})"


def readable_member_names(member_names, user=None):
    """The subset of `member_names` (a set) that `user` may read."""
    names = list(member_names)
    if not names:
        return set()
    condition = member_scope_sql("`name`", user)
    if not condition:
        return set(names)
    return set(
        frappe.db.sql_list(
            f"SELECT `name` FROM `tabMember` WHERE `name` IN %(names)s AND {condition}", {"names": names}
        )
    )


def keep_readable_members(rows, member_key="name", user=None):
    """`rows` (dicts) whose `member_key` names a member `user` may read, in their order."""
    readable = readable_member_names({row[member_key] for row in rows}, user)
    return [row for row in rows if row[member_key] in readable]
