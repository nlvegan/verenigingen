#!/usr/bin/env python3
"""
Email Group Synchronization
Phase 2 Implementation - Email Group Management

This module handles the creation and synchronization of Email Groups
for newsletter distribution to various member segments.

Known limits of the unsubscribe handling (#4731):

- Subscribers added by hand are still removed: nothing on the row tells them apart.
- An address that is already in the group is not checked against the member's earlier
  addresses, so an unsubscribe does not follow someone who moves to such an address (two
  members who swap addresses, or an address that was added by hand).
- An address changed with frappe.db.set_value leaves no Version, so there is no history to follow.
- When another member now has the earlier address, the date decides whose unsubscribe it is.
  For a group row that is `modified`, which a later edit of the row moves forward.
- An unsubscribed row stays after its member is deleted or anonymised.
- Deleting an Email Campaign also deletes its Email Unsubscribe rows. Someone who clicked its link
  when the group row was already gone is then added again.
- An unsubscribe through a campaign link during a running sync can be missed: the row is added as
  subscribed, and the next sync does not correct a row that is already there.
- Some people are kept out although they could be added: someone whom staff subscribed again after a
  campaign unsubscribe, once they leave and return; someone whose earlier address was taken over by
  a member who unsubscribed and has since moved on as well; and someone who briefly had an address
  that an earlier holder had unsubscribed. The result names them in `kept_out`; adding the row by
  hand solves it.
"""

from typing import Dict, List, Optional

import frappe
from frappe import _

from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import OperationType, standard_api
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS


@frappe.whitelist()
@standard_api(operation_type=OperationType.ADMIN)
def create_initial_email_groups():
    """
    Create basic email group structure for the organization
    This should be run during initial setup or migration
    """
    # Check permissions (matches sync_email_groups_manually / get_email_group_stats below)
    if not (Roles.SYSTEM_MANAGER in frappe.get_roles() or Roles.VERENIGINGEN_STAFF in frappe.get_roles()):
        frappe.throw(_("You don't have permission to create email groups"))

    created_groups = []

    # Organization-wide groups
    org_groups = [
        ("verenigingen-all-members", "All Organization Members", "All members of the organization"),
        ("verenigingen-active", "Active Members", "Currently active members"),
        ("verenigingen-volunteers", "All Volunteers", "All registered volunteers"),
        ("verenigingen-board", "All Board Members", "Board members across all chapters"),
        ("verenigingen-donors", "Donors", "All donors and supporters"),
    ]

    for group_name, title, description in org_groups:
        if not frappe.db.exists("Email Group", {"title": title}):
            try:
                email_group = frappe.get_doc(
                    {
                        "doctype": "Email Group",
                        "title": title,
                        "email_group": group_name,
                        "description": description,
                        "confirmation_email_template": None,  # No confirmation needed for internal groups
                        "welcome_email_template": None,
                    }
                )
                # Security: Email group creation is a system setup operation.
                # Called by administrators to initialize newsletter infrastructure.
                # API endpoint is protected by @standard_api(ADMIN) decorator.
                email_group.insert(ignore_permissions=True)
                created_groups.append(title)
                print(f"✅ Created email group: {title}")
            except Exception as e:
                print(f"❌ Error creating group {title}: {str(e)}")

    # Create chapter-specific groups
    chapters = frappe.get_all("Chapter", fields=["name"])
    for chapter in chapters:
        chapter_name = chapter.name  # Chapter uses 'name' field as the display name
        chapter_groups = [
            (
                f"chapter-{chapter.name.lower().replace(' ', '-')}-members",
                f"{chapter_name} - All Members",
                f"All members of {chapter_name}",
            ),
            (
                f"chapter-{chapter.name.lower().replace(' ', '-')}-board",
                f"{chapter_name} - Board",
                f"Board members of {chapter_name}",
            ),
            (
                f"chapter-{chapter.name.lower().replace(' ', '-')}-volunteers",
                f"{chapter_name} - Volunteers",
                f"Volunteers of {chapter_name}",
            ),
        ]

        for group_name, title, description in chapter_groups:
            if not frappe.db.exists("Email Group", {"title": title}):
                try:
                    email_group = frappe.get_doc(
                        {
                            "doctype": "Email Group",
                            "title": title,
                            "email_group": group_name,
                            "description": description,
                            "confirmation_email_template": None,
                            "welcome_email_template": None,
                        }
                    )
                    # Security: Same pattern - chapter email group creation.
                    email_group.insert(ignore_permissions=True)
                    created_groups.append(title)
                    print(f"✅ Created email group: {title}")
                except Exception as e:
                    print(f"❌ Error creating group {title}: {str(e)}")

    frappe.db.commit()

    return {"success": True, "created_count": len(created_groups), "created_groups": created_groups}


@frappe.whitelist()
@standard_api(operation_type=OperationType.ADMIN)
def sync_email_groups_manually():
    """
    Manual sync that can be triggered by admins
    Synchronizes member data with email groups
    """
    # Check permissions
    if not (Roles.SYSTEM_MANAGER in frappe.get_roles() or Roles.VERENIGINGEN_STAFF in frappe.get_roles()):
        frappe.throw(_("You don't have permission to sync email groups"))

    sync_stats = {"added": 0, "removed": 0, "errors": []}
    opt_outs = _OptOuts()

    # Sync all active members to the active members group
    try:
        active_group = frappe.get_doc("Email Group", {"title": "Active Members"})

        # Get active members from database
        active_members = frappe.db.sql_list(
            """
            SELECT DISTINCT email FROM `tabMember`
            WHERE status = 'Active'
                AND email IS NOT NULL
                AND email != ''
                AND accepts_optional_communications = 1
        """
        )

        _reconcile_group(active_group.name, active_members, sync_stats, opt_outs)

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        sync_stats["errors"].append(f"Active Members group: {str(e)}")

    # Sync chapter members
    chapters = frappe.get_all("Chapter", fields=["name"])
    for chapter in chapters:
        try:
            # Sync chapter members
            group_title = f"{chapter.name} - All Members"
            if frappe.db.exists("Email Group", {"title": group_title}):
                chapter_group = frappe.get_doc("Email Group", {"title": group_title})

                # Get chapter members
                chapter_members = frappe.db.sql_list(
                    """
                    SELECT DISTINCT m.email
                    FROM `tabChapter Member` cm
                    INNER JOIN `tabMember` m ON cm.member = m.name
                    WHERE cm.parent = %s
                        AND cm.enabled = 1
                        AND cm.status != 'Pending'
                        AND m.status = 'Active'
                        AND m.email IS NOT NULL
                        AND m.email != ''
                        AND m.accepts_optional_communications = 1
                """,
                    chapter.name,
                )

                _reconcile_group(chapter_group.name, chapter_members, sync_stats, opt_outs)

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            sync_stats["errors"].append(f"{chapter.name}: {str(e)}")

    # Sync volunteers
    try:
        volunteer_group = frappe.get_doc("Email Group", {"title": "All Volunteers"})

        # Get all volunteers
        volunteers = frappe.db.sql_list(
            """
            SELECT DISTINCT m.email
            FROM `tabVolunteer` v
            INNER JOIN `tabMember` m ON v.member = m.name
            WHERE v.status = 'Active'
                AND m.email IS NOT NULL
                AND m.email != ''
                AND m.accepts_optional_communications = 1
        """
        )

        _reconcile_group(volunteer_group.name, volunteers, sync_stats, opt_outs)

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        sync_stats["errors"].append(f"Volunteers group: {str(e)}")

    frappe.db.commit()

    message = f"Added {sync_stats['added']} members, removed {sync_stats['removed']} members"
    if opt_outs.kept_out:
        kept_out_members = {entry["member"] for entry in opt_outs.kept_out}
        message += f", {len(kept_out_members)} not added (unsubscribed, now or under an earlier address)"
        frappe.logger().info(f"Email group sync: not added, unsubscribed: {opt_outs.kept_out}")

    return {
        "success": len(sync_stats["errors"]) == 0,
        "added": sync_stats["added"],
        "removed": sync_stats["removed"],
        "errors": sync_stats["errors"],
        "kept_out": opt_outs.kept_out,
        "message": message,
    }


def _reconcile_group(email_group: str, wanted_emails: List[str], sync_stats: Dict, opt_outs: "_OptOuts"):
    """Add the wanted addresses that are missing and remove the others"""
    rows = frappe.get_all(
        "Email Group Member", filters={"email_group": email_group}, fields=["email", "unsubscribed"]
    )
    current = {_address_key(row.email) for row in rows}
    wanted = {_address_key(email) for email in wanted_emails}

    changes = [
        ("added", add_to_email_group, (email, email_group, opt_outs))
        for email in wanted_emails
        if _address_key(email) not in current
    ]
    # This also removes subscribers that were added by hand (see the known limits above).
    changes += [
        ("removed", remove_from_email_group, (row.email, email_group))
        for row in rows
        if _address_key(row.email) not in wanted and not row.unsubscribed
    ]
    for counter, change, args in changes:
        try:
            if change(*args):
                sync_stats[counter] += 1
        except NON_RESUMABLE_DB_ERRORS:
            raise  # a deadlock undid the earlier changes too: nothing after it may be committed
        except Exception as e:
            # One address must not stop the others
            sync_stats["errors"].append(f"{email_group}: {str(e)}")
            frappe.log_error(title="Email Group Sync", message=frappe.get_traceback())


def _address_key(email: str) -> str:
    """The database compares addresses without regard to case; comparisons in Python must do the same"""
    return (email or "").strip().lower()


class _OptOuts:
    """
    Who unsubscribed, read once per sync

    An unsubscribe is stored per address, so it is also looked up under the earlier addresses of
    the member(s) with an address. Those come from the Member's change history (Version).
    """

    def __init__(self, email: Optional[str] = None):
        """Read the history of every member, or only of the member(s) with this address"""
        self.kept_out = []  # [{member, email_group}] of everyone who was refused
        self._per_group = {}
        self._earlier = {}  # address -> [{member, email, left}]
        members = frappe.get_all(
            "Member", filters={"email": email or ["is", "set"]}, fields=["name", "email"]
        )
        current = {member.name: _address_key(member.email) for member in members}
        self._holder = {address: member for member, address in current.items()}
        filters = {"ref_doctype": "Member", "data": ["like", '%"email"%']}
        if email:
            filters["docname"] = ["in", list(current)]
        unreadable = []
        for version in frappe.get_all(
            "Version", filters=filters, fields=["name", "docname", "data", "creation"]
        ):
            if version.docname not in current:
                continue
            try:
                changed = frappe.parse_json(version.data).get("changed") or []
                old_emails = [_address_key(old) for field, old, _new in changed if field == "email" and old]
            except (ValueError, TypeError, AttributeError):
                unreadable.append(version.name)
                continue
            for old in old_emails:
                self._earlier.setdefault(current[version.docname], []).append(
                    frappe._dict(member=version.docname, email=old, left=version.creation)
                )
        if unreadable:
            frappe.log_error(
                title="Email Group Sync",
                message=f"Skipped Version rows that cannot be read; an earlier address may be missed: {unreadable}",
            )

    def _unsubscribed_at(self, email_group: str) -> Dict:
        """{address: first moment} of the unsubscribes that count for this group"""
        if email_group not in self._per_group:
            campaigns = frappe.get_all(
                "Email Campaign",
                filters={"email_campaign_for": "Email Group", "recipient": email_group},
                pluck="name",
            )
            found = frappe.get_all(
                "Email Group Member",
                filters={"email_group": email_group, "unsubscribed": 1},
                fields=["email", "modified as at"],
            )
            # A campaign link marks the group row only if there still is one, so its own record counts too
            for source in (
                {"global_unsubscribe": 1},
                {"reference_doctype": "Email Campaign", "reference_name": ["in", campaigns]},
            ):
                found += frappe.get_all(
                    "Email Unsubscribe", filters=source, fields=["email", "creation as at"]
                )
            first = self._per_group[email_group] = {}
            for row in found:
                key = _address_key(row.email)
                first[key] = min(row.at, first.get(key, row.at))
        return self._per_group[email_group]

    def blocks(self, email: str, email_group: str) -> bool:
        """Whether the person behind this address unsubscribed from the group, or from all email"""
        unsubscribed_at = self._unsubscribed_at(email_group)
        key = _address_key(email)
        if key in unsubscribed_at:
            self.kept_out.append({"member": self._holder.get(key), "email_group": email_group})
            return True
        for earlier in self._earlier.get(key, []):
            at = unsubscribed_at.get(earlier.email)
            # After the member left the address it is still theirs (a click in an old mail),
            # unless someone else has the address now.
            if at and (at <= earlier.left or not frappe.db.exists("Member", {"email": earlier.email})):
                self.kept_out.append({"member": earlier.member, "email_group": email_group})
                return True
        return False


def add_to_email_group(email: str, email_group: str, opt_outs: Optional[_OptOuts] = None) -> bool:
    """
    Add an email to an email group if not already present and not unsubscribed

    Args:
        email: Email address to add
        email_group: Name of the email group
        opt_outs: The unsubscribes, when the caller already read them

    Returns:
        True if a row was added
    """
    if frappe.db.exists("Email Group Member", {"email": email, "email_group": email_group}):
        return False
    if (opt_outs or _OptOuts(email)).blocks(email, email_group):
        return False
    member = frappe.get_doc(
        {
            "doctype": "Email Group Member",
            "email": email,
            "email_group": email_group,
            "unsubscribed": 0,
        }
    )
    # Security: Email group membership sync is triggered by member hooks.
    # Adding members to email groups based on their chapter/status is a
    # system-managed operation, not a user-initiated action.
    member.insert(ignore_permissions=True)
    return True


def remove_from_email_group(email: str, email_group: str) -> bool:
    """
    Remove an email from an email group, unless it unsubscribed

    A row with `unsubscribed = 1` gets no mail and may be the only record of that unsubscribe.
    Without it add_to_email_group() could subscribe the address again (#4731).

    Args:
        email: Email address to remove
        email_group: Name of the email group

    Returns:
        True if a row was removed
    """
    # Locked, so that an unsubscribe cannot arrive between this read and the delete.
    member = frappe.db.get_value(
        "Email Group Member",
        {"email": email, "email_group": email_group},
        ["name", "unsubscribed"],
        as_dict=True,
        for_update=True,
    )
    if not member or member.unsubscribed:
        return False
    # Security: Removing members from email groups when they leave chapter
    # or change status. System-managed cleanup operation.
    frappe.delete_doc("Email Group Member", member.name, ignore_permissions=True)
    return True


@frappe.whitelist()
@standard_api(operation_type=OperationType.ADMIN)
def get_email_group_stats():
    """
    Get statistics about email groups

    Returns:
        Dict with group statistics
    """
    # Check permissions
    if not frappe.has_permission("Email Group", "read"):
        frappe.throw(_("You don't have permission to view email group statistics"))

    stats = []

    # Get all email groups
    groups = frappe.get_all("Email Group", fields=["name", "title"])

    for group in groups:
        # Count members
        member_count = frappe.db.count("Email Group Member", {"email_group": group.name, "unsubscribed": 0})

        # Count unsubscribed
        unsubscribed_count = frappe.db.count(
            "Email Group Member", {"email_group": group.name, "unsubscribed": 1}
        )

        stats.append(
            {
                "name": group.name,
                "title": group.title,
                "description": group.description,
                "member_count": member_count,
                "unsubscribed_count": unsubscribed_count,
                "total_count": member_count + unsubscribed_count,
            }
        )

    return {"success": True, "groups": stats, "total_groups": len(stats)}


def sync_member_on_change(doc, method=None):
    """
    Sync a specific member's email group memberships when their data changes
    Called from Member DocType hooks

    Args:
        doc: The Member document object
        method: The hook method name (optional)
    """
    try:
        member = doc

        if not member.email:
            return {"success": True, "message": "No email address"}

        # Check if member should be in active group
        if member.status == "Active" and member.get("accepts_optional_communications"):
            # Add to active members group
            active_group = frappe.db.get_value("Email Group", {"title": "Active Members"}, "name")
            if active_group:
                add_to_email_group(member.email, active_group)
        else:
            # Remove from active members group
            active_group = frappe.db.get_value("Email Group", {"title": "Active Members"}, "name")
            if active_group:
                remove_from_email_group(member.email, active_group)

        # Sync chapter memberships
        # Every enabled row is visited so a Pending one is REMOVED from the chapter group; a
        # suspended (Inactive) row still counts until terminated (#1536).
        chapter_memberships = frappe.get_all(
            "Chapter Member", filters={"member": member.name, "enabled": 1}, fields=["parent", "status"]
        )

        for membership in chapter_memberships:
            # The Chapter's name IS the Chapter Member row's parent; no need to load the doc (#2909)
            group_title = f"{membership.parent} - All Members"

            if frappe.db.exists("Email Group", {"title": group_title}):
                chapter_group = frappe.db.get_value("Email Group", {"title": group_title}, "name")

                if (
                    member.status == "Active"
                    and membership.status != "Pending"
                    and member.get("accepts_optional_communications")
                ):
                    add_to_email_group(member.email, chapter_group)
                else:
                    remove_from_email_group(member.email, chapter_group)

        return {"success": True, "message": "Email groups updated"}

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.log_error(f"Error syncing member {member.name}: {str(e)}", "Email Group Sync")
        return {"success": False, "error": str(e)}


# Scheduled job for automatic sync
def scheduled_email_group_sync():
    """
    Scheduled job to sync email groups
    Add this to hooks.py scheduler_events
    """
    # Only run if feature is enabled
    if frappe.db.get_single_value("Verenigingen Settings", "enable_email_group_sync"):
        sync_email_groups_manually()
