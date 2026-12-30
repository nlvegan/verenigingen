"""
Team Role Profile Hooks

Hooks for Team DocType events that trigger role profile recalculation.
Detects removed team members by comparing child table state.

Author: Verenigingen Development Team
Last Updated: 2025-10-09
"""

from contextlib import contextmanager

import frappe

from verenigingen.services.member.account.user_role_profile_calculator import (
    RoleProfileWithdrawalError,
    refuse_withdrawal,
)
from verenigingen.utils.flag_restore import restored_flags
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout

_LEAD_HANDLED_FLAG = "team_lead_access_handled_by_caller"


@contextmanager
def lead_access_handled_by_caller(user):
    """Team saves in this block leave the lead's profile and "Team Lead" role to the caller (#4821).

    Only for ``user``; another person who becomes or stops being lead is handled as always.
    """
    with restored_flags(_LEAD_HANDLED_FLAG):
        frappe.flags[_LEAD_HANDLED_FLAG] = user
        yield


def invalidate_team_profile_cache(doc, method):
    """
    Hook called when Team is updated.

    Invalidates profile configuration cache for this team.

    Args:
        doc: Team document
        method: Hook method name
    """
    from verenigingen.utils.user_role_profile_calculator import invalidate_profile_config_cache

    # Invalidate this team's profile config cache
    invalidate_profile_config_cache(entity_type="team", entity_name=doc.name)


def on_team_lead_change(doc, method):
    """
    Hook called when Team is updated.

    Triggers role profile recalculation and Team Lead role sync when team_lead changes.

    Args:
        doc: Team document
        method: Hook method name
    """
    if not doc.has_value_changed("team_lead"):
        return

    # get_db_value() returns the NEW value after save; use _doc_before_save for the old one
    old_lead = doc._doc_before_save.team_lead if getattr(doc, "_doc_before_save", None) else None
    new_lead = doc.team_lead

    from verenigingen.utils.user_role_profile_calculator import (
        auto_sync_on_role_change,
        withdraw_access_sync,
    )

    # The old lead may lose the Team Leader profile and role, the new lead may gain them.
    # A lost seat is a withdrawal: when the roles cannot be taken away the save is refused.
    for user in (old_lead, new_lead):
        if user and user != frappe.flags.get(_LEAD_HANDLED_FLAG):
            if user == old_lead:
                withdraw_access_sync(user, team=doc.name)
            else:
                auto_sync_on_role_change(user)
            _sync_team_lead_role(user)


def team_lead_role_is_right(user):
    """Whether ``user`` holds the "Team Lead" role exactly when they lead a team."""
    leads = frappe.db.exists("Team", {"team_lead": user})
    return bool(leads) == bool(frappe.db.exists("Has Role", {"parent": user, "role": "Team Lead"}))


def _sync_team_lead_role(user):
    """Assign or remove 'Team Lead' Has Role based on current team leadership positions.

    After save, the DB reflects the new state. So checking Team.team_lead == user
    correctly finds OTHER teams (current team already updated) plus the current team
    if the user is the new lead.
    """
    try:
        is_still_leading = frappe.db.exists("Team", {"team_lead": user})
        has_role = frappe.db.exists("Has Role", {"parent": user, "role": "Team Lead"})

        if is_still_leading and not has_role:
            # Not append + save: that rebuilds the roles from the role profiles, which drops every
            # role that was given by hand (#4821), and "Team Lead" itself (#1195).
            from verenigingen.utils.user_role_grant import ensure_role_survives_profile_resync

            ensure_role_survives_profile_resync(user, "Team Lead")
            frappe.logger().info(f"Assigned Team Lead role to {user}")
        elif not is_still_leading and has_role:
            _remove_team_lead_role(user, has_role)
    except (*NON_RESUMABLE_DB_ERRORS, RoleProfileWithdrawalError):
        raise  # #2669: a 1213/1205 here leaves the Team save on a dead/half-applied transaction
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.log_error(
            f"Failed to sync Team Lead role for {user}: {e}",
            "Team Lead Role Sync",
        )


def _remove_team_lead_role(user, has_role):
    """Take the "Team Lead" role away; if that fails the save is refused, as for the profile."""
    try:
        frappe.delete_doc("Has Role", has_role, ignore_permissions=True)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        refuse_withdrawal(user, e)
        return
    frappe.logger().info(f"Removed Team Lead role from {user}")


def on_team_members_change(doc, method):
    """
    Hook called when Team is updated.

    Detects removed team members AND status changes by comparing old vs new state.
    Child table 'after_delete' hooks are unreliable, so we detect changes here.

    Args:
        doc: Team document
        method: Hook method name
    """
    # Only process if team_members changed
    if not doc.has_value_changed("team_members"):
        return

    from verenigingen.utils.user_role_profile_calculator import auto_sync_on_role_change

    # Get old active team member identifiers
    old_active_members = set()
    if hasattr(doc, "_doc_before_save") and doc._doc_before_save:
        for tm in doc._doc_before_save.team_members or []:
            if tm.volunteer and tm.status == "Active":
                old_active_members.add(tm.volunteer)

    # Get current active team member identifiers
    current_active_members = set()
    for tm in doc.team_members or []:
        if tm.volunteer and tm.status == "Active":
            current_active_members.add(tm.volunteer)

    # Detect members who LOST active status (deleted OR status changed from Active)
    members_lost_active = old_active_members - current_active_members

    # Detect members who GAINED active status (added OR status changed to Active)
    members_gained_active = current_active_members - old_active_members

    # Recalculate for members who lost active status. A failure refuses the whole save: the user
    # would otherwise keep the roles of the seat (withdraw_access_sync).
    _withdraw_lost_seats(doc, sorted(members_lost_active))

    # Recalculate for members who gained active status
    if members_gained_active:
        for volunteer_name in members_gained_active:
            try:
                # Get member and user for this volunteer
                member = frappe.db.get_value("Volunteer", volunteer_name, "member")
                if member:
                    user = frappe.db.get_value("Member", member, "user")
                    if user:
                        frappe.logger().info(
                            f"Recalculating role profile for new/reactivated team member: {volunteer_name} (user: {user})"
                        )
                        auto_sync_on_role_change(user)
                    else:
                        frappe.logger().debug(
                            f"Skipping role profile recalculation for {volunteer_name} - no user account"
                        )
                else:
                    frappe.logger().warning(
                        f"Skipping role profile recalculation for {volunteer_name} - no member record"
                    )
            except NON_RESUMABLE_DB_ERRORS:
                raise  # #1888
            except Exception as e:
                frappe.logger().error(
                    f"Error recalculating role profile for new/reactivated team member {volunteer_name}: {str(e)}"
                )
                # Continue processing other members
                continue


def _withdraw_lost_seats(doc, volunteer_names):
    """Withdraw each volunteer's seat. One that cannot be withdrawn refuses the whole save, which
    rolls the others back; the cached roles of those already done stay right (measured)."""
    from verenigingen.utils.user_role_profile_calculator import withdraw_access_sync

    for volunteer_name in volunteer_names:
        member = frappe.db.get_value("Volunteer", volunteer_name, "member")
        user = frappe.db.get_value("Member", member, "user") if member else None
        if user:
            withdraw_access_sync(user, team=doc.name)
