"""A chapter board seat is not an ERPNext accountant: the board profile drops three roles.

The "Verenigingen Chapter Board Member" Role Profile no longer lists Accounts User, Sales User and
Purchase User. A fixture import rewrites the profile, but a user keeps its stored roles until its next
save (or the queued `update_all_users` job), so this patch takes them off at deploy time.

Runs in post_model_sync, BEFORE the fixture sync, so the profile's own rows are removed here as well (the
fixture writes the same list afterwards).

A role is removed from a holder of the board profile only when no OTHER profile of that user supplies it:
a user who is also on the Staff profile keeps what Staff gives. A role given by hand is not protected: the
next User save drops it anyway, because Frappe rebuilds a profile user's roles from its profiles. Each
user who loses a role gets a comment on the User naming the roles (names stay in the site, not the repo). Direct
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
    """Holders by the role_profiles table and by the deprecated role_profile_name field (Frappe moves a
    value written there directly into the table only at the next save). A row whose User is gone is
    skipped: there is nobody to leave a note on."""
    in_table = frappe.get_all(
        "User Role Profile",
        filters={"role_profile": PROFILE, "parenttype": "User"},
        pluck="parent",
        distinct=True,
    )
    legacy = frappe.get_all("User", filters={"role_profile_name": PROFILE}, pluck="name")
    return [user for user in dict.fromkeys(in_table + legacy) if frappe.db.exists("User", user)]


def _drop_unsupplied_roles(user):
    supplied = _roles_of_other_profiles(user)
    held = set(frappe.get_all("Has Role", {"parenttype": "User", "parent": user, "role": ["in", ROLES]}, pluck="role"))
    stale = [role for role in ROLES if role in held and role not in supplied]
    if not stale:
        return
    frappe.db.delete("Has Role", {"parenttype": "User", "parent": user, "role": ["in", stale]})
    frappe.clear_cache(user=user)
    _leave_note(user, stale)


def _leave_note(user, roles):
    """A role given by hand (a treasurer who keeps the books, say) goes here as well, and would go at the
    next save anyway. Say so on the User, where an administrator sees who lost what and can grant the role
    through a profile that is meant to carry it."""
    frappe.get_doc("User", user).add_comment(
        "Info",
        "The chapter board profile no longer carries the ERPNext accounting roles, so these were removed: "
        + ", ".join(roles)
        + ". If this person needs one of them, give it through a role profile that carries it.",
    )


def _roles_of_other_profiles(user):
    others = frappe.get_all(
        "User Role Profile",
        filters={"parent": user, "parenttype": "User", "role_profile": ["!=", PROFILE]},
        pluck="role_profile",
    )
    legacy = frappe.db.get_value("User", user, "role_profile_name")
    if legacy and legacy != PROFILE:
        others.append(legacy)
    if not others:
        return set()
    return set(
        frappe.get_all(
            "Has Role",
            filters={"parenttype": "Role Profile", "parent": ["in", others], "role": ["in", ROLES]},
            pluck="role",
        )
    )
