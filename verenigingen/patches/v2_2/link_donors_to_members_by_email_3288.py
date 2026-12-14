"""Link existing Donors to their Member where the match is unambiguous (#3288).

/manage_donations keys on ``Donor.member`` (a typed e-mail proves nothing), but most Donors were
created by the donate form / website-user flow and carry no link. This links ``Donor.member`` only when
ALL of: exactly one Donor and exactly one Member share the e-mail (compared case-insensitively, after
trimming whitespace), the Donor has no member yet, the Member has a user, and no other Donor is already
linked to that Member (a second link would make Donor.member match two Donors). Everything else is left
alone. Accepted trade-off (maintainer ruling 2): past guest gifts already on such a Donor count as the
member's.

``plan_links()`` is the dry run: it returns the planned (donor, member) pairs and writes nothing.
``execute(dry_run=True)`` does the same; the real run writes with ``set_value`` and does NOT commit (a
commit inside a patch would defeat a dry run and is Frappe's job at the end of the patch). Every link is
logged, with the count. Idempotent: a linked Donor no longer qualifies.
"""

from collections import defaultdict

import frappe


def _norm(email):
    return (email or "").strip().lower()


def plan_links():
    """The (donor_name, member_name) pairs this patch would link. Writes nothing."""
    donors = defaultdict(list)
    already_linked = set()
    for row in frappe.get_all("Donor", fields=["name", "donor_email", "member"], limit_page_length=0):
        if row.member:
            already_linked.add(row.member)
        if _norm(row.donor_email):
            donors[_norm(row.donor_email)].append(row)
    members = defaultdict(list)
    for row in frappe.get_all("Member", fields=["name", "email", "user"], limit_page_length=0):
        if _norm(row.email):
            members[_norm(row.email)].append(row)

    links = []
    for email, donor_rows in donors.items():
        member_rows = members.get(email, [])
        if len(donor_rows) != 1 or len(member_rows) != 1:
            continue
        donor, member = donor_rows[0], member_rows[0]
        if donor.member or not member.user or member.name in already_linked:
            continue
        links.append((donor.name, member.name))
    return sorted(links)


def execute(dry_run=False):
    links = plan_links()
    if not dry_run:
        for donor_name, member_name in links:
            frappe.db.set_value("Donor", donor_name, "member", member_name, update_modified=False)
    verb = "would link" if dry_run else "linked"
    detail = ", ".join(f"{d}->{m}" for d, m in links) or "none"
    print(f"link_donors_to_members_by_email_3288: {verb} {len(links)} Donor(s): {detail}")
    return links
