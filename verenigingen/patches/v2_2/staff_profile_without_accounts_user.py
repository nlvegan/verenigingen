"""Staff read the accounts and do not book in them: the Staff profile drops the ERPNext role Accounts User and gets
the role "Verenigingen Staff Accounts" (read) in its place.

A fixture import rewrites the profile, but a user keeps its stored roles until its next save (or the queued
`update_all_users` job), so this patch changes the users at deploy time. It is the Staff half of
`board_profile_without_erpnext_roles`, which left Accounts User on a user of both profiles because Staff still
gave it: such a user loses it here.

Runs in post_model_sync, BEFORE the fixture sync, so the role and the profile's own rows are written here as well
(the fixtures write the same afterwards).

A holder of the Staff profile keeps Accounts User only when ANOTHER profile of that user supplies it. A role given
by hand is not protected: the next User save drops it anyway, because Frappe rebuilds a profile user's roles from
its profiles. A user without any profile, whose roles were set by hand, is not touched. Each user who loses the
role gets a comment on the User. Direct writes, no User save, so no hooks and no `modified` rewrite. Idempotent: a
second run finds nothing.
"""

import frappe

PROFILE = "Verenigingen Staff"
ROLE = "Accounts User"
READING_ROLE = "Verenigingen Staff Accounts"


def execute():
    if not frappe.db.exists("Role Profile", PROFILE):
        return
    if not frappe.db.exists("Role", READING_ROLE):
        frappe.get_doc({"doctype": "Role", "role_name": READING_ROLE, "desk_access": 1}).insert(
            ignore_permissions=True
        )
    frappe.db.delete("Has Role", {"parenttype": "Role Profile", "parent": PROFILE, "role": ROLE})
    _give_the_reading_role("Role Profile", PROFILE)
    frappe.clear_document_cache("Role Profile", PROFILE)
    supplying = frappe.get_all("Has Role", {"parenttype": "Role Profile", "role": ROLE}, pluck="parent")
    keep_the_role = _users_on(supplying)
    for user in _users_on([PROFILE]):
        # A row whose User is gone is skipped
        if not frappe.db.exists("User", user):
            continue
        given = _give_the_reading_role("User", user)
        taken = user not in keep_the_role and _take_the_role_from(user)
        if given or taken:
            frappe.clear_cache(user=user)


def _users_on(profiles):
    """Users of any of `profiles`, by the role_profiles table and by the deprecated role_profile_name field
    (Frappe moves a value written there directly into the table only at the next save)."""
    if not profiles:
        return set()
    in_table = frappe.get_all(
        "User Role Profile", {"role_profile": ["in", profiles], "parenttype": "User"}, pluck="parent"
    )
    legacy = frappe.get_all("User", {"role_profile_name": ["in", profiles]}, pluck="name")
    return set(in_table) | set(legacy)


def _give_the_reading_role(parenttype, parent):
    row = {"parenttype": parenttype, "parent": parent, "role": READING_ROLE}
    if frappe.db.exists("Has Role", row):
        return False
    frappe.get_doc({"doctype": "Has Role", "parentfield": "roles", **row}).db_insert()
    return True


def _take_the_role_from(user):
    held = {"parenttype": "User", "parent": user, "role": ROLE}
    if not frappe.db.exists("Has Role", held):
        return False
    frappe.db.delete("Has Role", held)
    frappe.get_doc("User", user).add_comment(
        "Info",
        f"The Staff profile no longer carries the ERPNext role {ROLE}, so it was removed. Staff read the accounts "
        "and process Mollie payments on the Mollie payments page. If this person must book by hand, give the role "
        "through a role profile that carries it.",
    )
    return True
