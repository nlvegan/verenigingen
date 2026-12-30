"""Staff read the accounts and do not book in them: the Staff profile drops the ERPNext role Accounts User.

The "Verenigingen Staff" Role Profile no longer lists the role. A fixture import rewrites the profile, but a user
keeps its stored roles until its next save (or the queued `update_all_users` job), so this patch takes the role
off at deploy time. It is the Staff half of `board_profile_without_erpnext_roles`, which left the role on a user
of both profiles because Staff still gave it: such a user loses it here.

Runs in post_model_sync, BEFORE the fixture sync, so the profile's own row is removed here as well (the fixture
writes the same list afterwards).

A holder of the Staff profile keeps the role only when ANOTHER profile of that user supplies it. A role given by
hand is not protected: the next User save drops it anyway, because Frappe rebuilds a profile user's roles from its
profiles. Each user who loses the role gets a comment on the User. Direct writes, no User save, so no hooks and no
`modified` rewrite. Idempotent: a second run finds nothing.
"""

import frappe

PROFILE = "Verenigingen Staff"
ROLE = "Accounts User"


def execute():
    if not frappe.db.exists("Role Profile", PROFILE):
        return
    frappe.db.delete("Has Role", {"parenttype": "Role Profile", "parent": PROFILE, "role": ROLE})
    frappe.clear_document_cache("Role Profile", PROFILE)
    supplying = frappe.get_all("Has Role", {"parenttype": "Role Profile", "role": ROLE}, pluck="parent")
    for user in _users_on([PROFILE]) - _users_on(supplying):
        _take_the_role_from(user)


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


def _take_the_role_from(user):
    held = {"parenttype": "User", "parent": user, "role": ROLE}
    # A row whose User is gone is skipped: there is nobody to leave a note on
    if not (frappe.db.exists("Has Role", held) and frappe.db.exists("User", user)):
        return
    frappe.db.delete("Has Role", held)
    frappe.clear_cache(user=user)
    frappe.get_doc("User", user).add_comment(
        "Info",
        f"The Staff profile no longer carries the ERPNext role {ROLE}, so it was removed. Staff read the accounts "
        "and book Mollie payments on the Mollie payments page. If this person must book by hand, give the role "
        "through a role profile that carries it.",
    )
