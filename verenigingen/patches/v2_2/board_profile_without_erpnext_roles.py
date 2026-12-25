"""A chapter board seat is not an ERPNext accountant: the board profile drops three roles.

The "Verenigingen Chapter Board Member" Role Profile no longer lists Accounts User, Sales User and
Purchase User. A fixture import rewrites the profile, but a user keeps its stored roles until its next
save (or the queued `update_all_users` job), so this patch takes them off at deploy time.

Runs in post_model_sync, BEFORE the fixture sync, so the profile's own rows are removed here as well (the
fixture writes the same list afterwards).

A role is removed from a holder of the board profile only when no OTHER profile of that user supplies it:
a user who is also on the Staff profile keeps what Staff gives. A role given by hand is not protected: the
next User save drops it anyway, because Frappe rebuilds a profile user's roles from its profiles. Direct
writes, no User save, so no hooks and no `modified` rewrite. Idempotent: a second run finds nothing.
"""

import frappe

PROFILE = "Verenigingen Chapter Board Member"
ROLES = ("Accounts User", "Sales User", "Purchase User")


def execute():
    if not frappe.db.exists("Role Profile", PROFILE):
        return
    holders = _users_on_the_profile()
    frappe.db.delete("Has Role", {"parenttype": "Role Profile", "parent": PROFILE, "role": ["in", ROLES]})
    frappe.clear_document_cache("Role Profile", PROFILE)
    for user in holders:
        _drop_unsupplied_roles(user)


def _users_on_the_profile():
    return frappe.get_all(
        "User Role Profile",
        filters={"role_profile": PROFILE, "parenttype": "User"},
        pluck="parent",
        distinct=True,
    )


def _drop_unsupplied_roles(user):
    supplied = _roles_of_other_profiles(user)
    stale = [role for role in ROLES if role not in supplied]
    if not stale:
        return
    frappe.db.delete("Has Role", {"parenttype": "User", "parent": user, "role": ["in", stale]})
    frappe.clear_cache(user=user)


def _roles_of_other_profiles(user):
    others = frappe.get_all(
        "User Role Profile",
        filters={"parent": user, "parenttype": "User", "role_profile": ["!=", PROFILE]},
        pluck="role_profile",
    )
    if not others:
        return set()
    return set(
        frappe.get_all(
            "Has Role",
            filters={"parenttype": "Role Profile", "parent": ["in", others], "role": ["in", ROLES]},
            pluck="role",
        )
    )
