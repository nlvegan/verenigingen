"""
Chapter Event Subscribers

Background job handlers for chapter status and lifecycle change events.
These handle the actual business logic triggered by chapter status transitions.
"""

import time

import frappe
from frappe import _

from verenigingen.utils.member_scalar_reads import get_member_values
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.utils.user_role_grant import ensure_role_survives_profile_resync
from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config


def handle_board_role_assignments(event_name, event_data, is_bulk_import=False, **kwargs):
    """
    Handle role profile assignments when board membership changes.

    Assigns/removes appropriate role profiles based on board positions.
    """
    try:
        chapter_name = event_data.get("chapter")
        volunteer = event_data.get("volunteer")
        action = event_data.get("action")  # added, removed, role_changed
        role = event_data.get("role")
        old_role = event_data.get("old_role")

        from verenigingen.events.subscribers.subscriber_utils import get_doc_if_exists

        if not chapter_name or not volunteer:
            frappe.logger("events").warning("Missing chapter or volunteer in board role assignment event")
            return

        chapter = get_doc_if_exists("Chapter", chapter_name, "board role assignment")
        if not chapter:
            return

        # All board changes (add, remove, role change) require role profile recalculation
        _sync_board_role_profile(volunteer)

        frappe.logger("events").info(f"Processed board role assignment for {volunteer} in {chapter_name}")

    except NON_RESUMABLE_DB_ERRORS:
        # #1888: fail the job (visible Error Log row; the nightly sync repairs it) instead
        # of logging it as handled. Frappe does NOT retry a QueryDeadlockError job.
        raise
    except Exception as e:
        frappe.log_error(
            f"Failed to handle board role assignment: {str(e)}", "Chapter Board Role Assignment Error"
        )


def handle_board_notifications(event_name, event_data, is_bulk_import=False, **kwargs):
    """
    Handle notification sending for board changes.

    Sends appropriate emails to board members, chapter members, and administrators.
    """
    try:
        # Skip notifications during bulk imports
        if is_bulk_import:
            return

        chapter_name = event_data.get("chapter")
        volunteer = event_data.get("volunteer")
        action = event_data.get("action")
        role = event_data.get("role")

        if not chapter_name or not volunteer:
            return

        from verenigingen.events.subscribers.subscriber_utils import get_doc_if_exists

        chapter = get_doc_if_exists("Chapter", chapter_name, "board notifications")
        if not chapter:
            return

        # Send notifications based on action
        # NOTE: "added" and "removed" notifications are handled directly by
        # ChapterBoardMember.after_insert and ChapterBoardMember.on_trash
        # to avoid duplicate emails. Only role_changed is handled here.
        if action == "role_changed":
            old_role = event_data.get("old_role")
            _send_board_role_changed_notification(chapter, volunteer, old_role, role)
            frappe.logger("events").info(f"Sent role change notification for {volunteer} in {chapter_name}")

    except Exception as e:
        frappe.log_error(f"Failed to send board notifications: {str(e)}", "Chapter Board Notification Error")


def handle_volunteer_sync(event_name, event_data, is_bulk_import=False, **kwargs):
    """
    Handle synchronization with volunteer system when board changes.

    Updates volunteer records and assignment history.

    Args:
        event_name: Name of the event that triggered this handler
        event_data: Dict containing event-specific data
        **kwargs: Additional keyword arguments from background job system (dedupe, delay, etc.)
    """
    try:
        chapter_name = event_data.get("chapter")
        volunteer = event_data.get("volunteer")
        action = event_data.get("action")

        if not chapter_name or not volunteer:
            return

        from verenigingen.events.subscribers.subscriber_utils import get_doc_if_exists

        chapter = get_doc_if_exists("Chapter", chapter_name, "volunteer sync")
        if not chapter:
            return

        # Use the chapter's volunteer integration manager
        if action in ["added", "removed", "role_changed"]:
            chapter.volunteer_integration_manager.sync_board_members_with_volunteer_system()

        frappe.logger("events").info(f"Synced volunteer system for {volunteer} in {chapter_name}")

    except Exception as e:
        frappe.log_error(f"Failed to sync volunteer system: {str(e)}", "Chapter Volunteer Sync Error")


def handle_membership_notifications(event_name, event_data, is_bulk_import=False, **kwargs):
    """
    Handle notifications for chapter membership changes.

    Sends welcome/farewell messages to members and chapter administrators.
    """
    try:
        # Skip notifications during bulk imports
        # Check BOTH the parameter (reliable cross-process) AND flags (backwards compatibility)
        if is_bulk_import or frappe.flags.in_import or frappe.flags.in_bulk_import:
            return

        chapter_name = event_data.get("chapter")
        member = event_data.get("member")
        action = event_data.get("action")  # joined, left
        reason = event_data.get("reason")

        if not chapter_name or not member:
            return

        # Check if member still exists before sending notifications
        if not frappe.db.exists("Member", member):
            frappe.logger("events").warning(
                f"Cannot send membership notification - Member {member} no longer exists"
            )
            return

        from verenigingen.events.subscribers.subscriber_utils import get_doc_if_exists

        chapter = get_doc_if_exists("Chapter", chapter_name, "membership notification")
        if not chapter:
            return

        if not _membership_event_still_holds(chapter_name, member, action):
            return

        chapter = frappe.get_doc("Chapter", chapter_name)
        member_doc = frappe.get_doc("Member", member)

        # Send notifications based on action
        if action == "joined":
            # A disabled row (a non-Active member, written so by add_member) is not a join:
            # the member is hidden from the roster, so no welcome (#1842).
            if _member_row_is_enabled(chapter_name, member):
                _send_member_welcome_notification(chapter, member_doc)
        elif action == "left":
            _send_member_farewell_notification(chapter, member_doc, reason)
        else:
            _report_unknown_chapter_action("Chapter Membership Notification", action, chapter_name, member)
            return

        frappe.logger("events").info(f"Sent membership notifications for {member} in {chapter_name}")

    except Exception:
        # Log production errors with full traceback for audit trail
        # Bulk import skip already handled above, so this is a real error
        frappe.log_error(
            title=f"Chapter Membership Notification Error: {event_data.get('chapter')}",
            message=frappe.get_traceback(),
        )


def handle_member_role_updates(event_name, event_data, is_bulk_import=False, **kwargs):
    """
    Handle member role updates when chapter membership changes.

    Updates member permissions and access levels.

    Args:
        event_name: Name of the event that triggered this handler
        event_data: Dict containing event-specific data
        **kwargs: Additional keyword arguments from background job system (dedupe, delay, etc.)
    """
    try:
        chapter_name = event_data.get("chapter")
        member = event_data.get("member")
        action = event_data.get("action")

        if not chapter_name or not member:
            return

        # Check if member still exists before trying to update roles
        # (member may have been deleted between event queuing and processing)
        if not frappe.db.exists("Member", member):
            frappe.logger("events").info(
                f"Skipping chapter member role update: Member {member} no longer exists"
            )
            return

        if not _membership_event_still_holds(chapter_name, member, action):
            return

        member_doc = frappe.get_doc("Member", member)

        # Update member's chapter-related permissions
        if action == "joined":
            _grant_chapter_member_permissions(chapter_name, member_doc)
        elif action == "left":
            _revoke_chapter_member_permissions(chapter_name, member_doc)
        else:
            _report_unknown_chapter_action("Chapter Member Role Update", action, chapter_name, member)
            return

        frappe.logger("events").info(f"Updated member roles for {member} in {chapter_name}")

    except frappe.DoesNotExistError:
        # Member was deleted between existence check and get_doc call
        frappe.logger("events").info(
            f"Skipping chapter member role update: Member {member} was deleted during processing"
        )
    except Exception as e:
        frappe.log_error(f"Failed to update member roles: {str(e)}", "Chapter Member Role Update Error")


def handle_cache_invalidation(event_name, event_data, is_bulk_import=False, **kwargs):
    """
    Handle cache invalidation for chapter changes.

    Clears relevant caches when chapter data changes.

    Args:
        event_name: Name of the event that triggered this handler
        event_data: Dict containing event-specific data
        **kwargs: Additional keyword arguments from background job system (dedupe, delay, etc.)
    """
    try:
        chapter_name = event_data.get("chapter")

        if not chapter_name:
            return

        # Clear chapter-specific caches
        frappe.cache().delete_keys(f"chapter_*_{chapter_name}")
        frappe.cache().delete_keys("chapter_list_*")
        frappe.cache().delete_keys("member_chapters_*")

        # Clear global chapter statistics cache
        frappe.cache().delete_key("chapter_statistics")

        frappe.logger("events").info(f"Cleared caches for chapter {chapter_name}")

    except Exception as e:
        frappe.log_error(f"Failed to clear caches: {str(e)}", "Chapter Cache Invalidation Error")


def handle_settings_notifications(event_name, event_data, is_bulk_import=False, **kwargs):
    """
    Handle notifications for chapter settings changes.

    Notifies relevant parties about configuration updates.
    """
    try:
        chapter_name = event_data.get("chapter")
        changed_fields = event_data.get("changed_fields", [])

        if not chapter_name or not changed_fields:
            return

        from verenigingen.events.subscribers.subscriber_utils import get_doc_if_exists

        chapter = get_doc_if_exists("Chapter", chapter_name, "settings notifications")
        if not chapter:
            return

        # Notify board members about significant setting changes
        important_fields = ["published", "enable_board_role_specific_profiles", "default_board_role_profile"]

        if any(field in changed_fields for field in important_fields):
            _send_settings_change_notification(chapter, changed_fields)

        frappe.logger("events").info(f"Sent settings notifications for {chapter_name}")

    except Exception as e:
        frappe.log_error(
            f"Failed to send settings notifications: {str(e)}", "Chapter Settings Notification Error"
        )


def handle_permissions_updates(event_name, event_data, is_bulk_import=False, **kwargs):
    """
    Handle permission updates when chapter settings change.

    Updates user permissions based on new configuration.
    """
    try:
        chapter_name = event_data.get("chapter")
        changed_fields = event_data.get("changed_fields", [])

        if not chapter_name:
            return

        # Update permissions if role-related settings changed
        role_fields = [
            "enable_board_role_specific_profiles",
            "default_board_role_profile",
            "board_role_specific_profiles",
        ]

        if any(field in changed_fields for field in role_fields):
            _update_chapter_permissions(chapter_name)

        frappe.logger("events").info(f"Updated permissions for chapter {chapter_name}")

    except NON_RESUMABLE_DB_ERRORS:
        raise  # #1888: _update_chapter_permissions re-raises; do not absorb it here
    except Exception as e:
        frappe.log_error(f"Failed to update permissions: {str(e)}", "Chapter Permissions Update Error")


def handle_website_updates(event_name, event_data, is_bulk_import=False, **kwargs):
    """
    Handle website updates when chapter settings change.

    Updates public website content and visibility.
    """
    try:
        chapter_name = event_data.get("chapter")
        changed_fields = event_data.get("changed_fields", [])

        if not chapter_name:
            return

        # Update website if public-facing fields changed
        website_fields = ["published", "introduction", "image", "route"]

        if any(field in changed_fields for field in website_fields):
            _update_chapter_website(chapter_name)

        frappe.logger("events").info(f"Updated website for chapter {chapter_name}")

    except Exception as e:
        frappe.log_error(f"Failed to update website: {str(e)}", "Chapter Website Update Error")


# Helper functions for specific operations


def _report_unknown_chapter_action(handler_label, action, chapter_name, member):
    """Record a job whose action no branch handles, instead of logging it as done (#680)."""
    frappe.log_error(
        title=f"{handler_label}: Unknown Action",
        message=f"Unhandled action {action!r} for {member} in {chapter_name}; nothing was done.",
    )


def _membership_event_still_holds(chapter_name, member, action):
    """Whether the join/leave this job was queued for is still true (#2137).

    A rollback to a savepoint (assign_with_cleanup #1793, the MijnRood sync #2067) undoes
    the Chapter Member row but not a job queued for it, so the job checks the row.
    Row EXISTENCE, not `enabled`: whether a disabled row (a non-Active member) counts as
    membership is #1842's product call, so this keeps develop's behaviour for it.
    An unknown action is left to the caller's own branches.
    """
    row_exists = bool(
        frappe.db.exists(
            "Chapter Member", {"parent": chapter_name, "parenttype": "Chapter", "member": member}
        )
    )
    if action == "joined":
        return row_exists
    if action == "left":
        return not row_exists
    return True


def _member_row_is_enabled(chapter_name, member):
    """Whether the member's Chapter Member row is enabled (read at job time, after commit)."""
    return bool(
        frappe.db.get_value(
            "Chapter Member",
            {"parent": chapter_name, "parenttype": "Chapter", "member": member},
            "enabled",
        )
    )


def _sync_board_role_profile(volunteer):
    """Recalculate role profile for a volunteer's user after any board change."""
    from verenigingen.utils.user_role_profile_calculator import auto_sync_on_role_change

    volunteer_doc = frappe.get_doc("Volunteer", volunteer)
    if volunteer_doc.member:
        member_doc = get_member_values(volunteer_doc.member, ["user"])  # #1748
        if member_doc.user:
            auto_sync_on_role_change(member_doc.user)


# NOTE: _send_board_member_added_notification and _send_board_member_removed_notification
# were removed as dead code. These notifications are now handled directly by
# ChapterBoardMember.after_insert and ChapterBoardMember.on_trash respectively.


def _send_board_role_changed_notification(chapter, volunteer, old_role, new_role):
    """Send notification when board member role changes"""
    volunteer_doc = frappe.get_doc("Volunteer", volunteer)
    if volunteer_doc.member:
        member_doc = get_member_values(
            volunteer_doc.member, ["email", "full_name", "first_name", "last_name"]
        )  # #1748

        if member_doc.email:
            # MIGRATED: Use unified EmailService with professional template
            from verenigingen.services.communication.email_service import get_email_service

            email_service = get_email_service()
            context = {
                "member_name": member_doc.full_name or f"{member_doc.first_name} {member_doc.last_name}",
                "chapter_name": chapter.name,
                "change_type": "Board Role Update",
                "board_position": new_role,
                "effective_date": frappe.utils.today(),
                "additional_message": f"Your role has been updated from {old_role} to {new_role}.",
                "company": get_mollie_config().get_default_company(),
            }

            email_service.send_templated_email(
                template_name="chapter_board_notification",
                recipients=[member_doc.email],
                context=context,
                subject_override=f"Board Role Update - {chapter.name}",
                reference_doctype="Chapter",
                reference_name=chapter.name,
                notification_key="chapter_board_role_changed",
                cooldown_scope=f"{chapter.name}:{new_role}",
            )


def _send_member_welcome_notification(chapter, member_doc):
    """Send welcome notification to new chapter member"""
    if member_doc.email:
        # MIGRATED: Use unified EmailService with professional template
        from verenigingen.services.communication.email_service import get_email_service

        email_service = get_email_service()
        context = {
            "member_name": member_doc.full_name or f"{member_doc.first_name} {member_doc.last_name}",
            "chapter_name": chapter.name,
            "change_type": "Chapter Welcome",
            "effective_date": frappe.utils.today(),
            "additional_message": f"Welcome to {chapter.name}! We're excited to have you as part of our chapter.\n\n{chapter.introduction or ''}",
            "company": get_mollie_config().get_default_company(),
        }

        email_service.send_templated_email(
            template_name="chapter_member_notification",
            recipients=[member_doc.email],
            context=context,
            subject_override=f"Welcome to {chapter.name}",
            reference_doctype="Chapter",
            reference_name=chapter.name,
            notification_key="chapter_member_joined",
            cooldown_scope=chapter.name,
        )


def _send_member_farewell_notification(chapter, member_doc, reason):
    """Send farewell notification to departing chapter member"""
    if member_doc.email:
        # MIGRATED: Use unified EmailService with professional template
        from verenigingen.services.communication.email_service import get_email_service

        email_service = get_email_service()
        farewell_message = (
            f"We're sorry to see you leave {chapter.name}. Thank you for being part of our community."
        )
        if reason:
            farewell_message += f"\n\nReason: {reason}"
        farewell_message += "\n\nYou're always welcome back!"

        context = {
            "member_name": member_doc.full_name or f"{member_doc.first_name} {member_doc.last_name}",
            "chapter_name": chapter.name,
            "change_type": "Chapter Departure",
            "effective_date": frappe.utils.today(),
            "additional_message": farewell_message,
            "company": get_mollie_config().get_default_company(),
        }

        email_service.send_templated_email(
            template_name="chapter_member_notification",
            recipients=[member_doc.email],
            context=context,
            subject_override=f"Farewell from {chapter.name}",
            reference_doctype="Chapter",
            reference_name=chapter.name,
            notification_key="chapter_member_left",
            cooldown_scope=chapter.name,
        )


def _grant_chapter_member_permissions(chapter_name, member_doc):
    """Grant chapter-related access to a new member.

    Chapter-scoped row-level security is implemented by per-doctype
    permission_query_conditions (verenigingen/permissions.py
    get_volunteer_permission_query, get_member_permission_query, etc.) which
    join Chapter Member / Chapter Board Member directly. We do NOT create a
    User Permission(allow=Chapter, for_value=...) here — those rows would
    cascade through every Link-to-Chapter on every doctype (Frappe's default
    apply_to_all_doctypes=1) and silently restrict admin-managed doctypes
    that have nothing to do with chapter scoping. They're also redundant
    with the per-doctype hooks for the cases that DO need scoping.

    This function only assigns the Chapter Member role.
    """
    try:
        if not member_doc.user:
            return

        # Add basic chapter member role if not present
        user_doc = frappe.get_doc("User", member_doc.user)
        user_roles = [role.role for role in user_doc.roles]
        if "Chapter Member" not in user_roles:
            user_doc.append("roles", {"role": "Chapter Member"})
            user_doc.save()
            # #1195: the append above is silently defeated by User.validate()'s
            # role-profile re-derivation whenever member_doc.user carries a Role
            # Profile that doesn't include "Chapter Member" (none of this app's
            # shipped profiles do) -- verify and fall back to a direct Has Role
            # insert.
            ensure_role_survives_profile_resync(member_doc.user, "Chapter Member")

        frappe.logger("events").info(f"Granted Chapter Member role to {member_doc.user} for {chapter_name}")

    except Exception as e:
        frappe.logger("events").warning(f"Failed to grant chapter permissions: {str(e)}")


def cleanup_chapter_user_permissions_for_admins(doc, method=None):
    """Defensive net: remove Chapter User Permission rows from any user save.

    Chapter-scoped access is enforced by per-doctype permission_query_conditions
    (see verenigingen/permissions.py and chapter_permission_service.py), not by
    User Permission rows. The chapter_subscribers no longer creates UPs, but we
    still scan on User saves to clean up rows that may have been added manually,
    by stale fixtures, or by patches that haven't run yet. Without this, a
    leftover row would silently restrict the user on every doctype that links
    Chapter (Frappe's default apply_to_all_doctypes=1), and Frappe hardcodes
    create=0 for users scoped by any User Permission (frappe/permissions.py:256).
    """
    if doc.name in ("Administrator", "Guest"):
        return

    rows = frappe.get_all("User Permission", filters={"user": doc.name, "allow": "Chapter"}, pluck="name")
    for name in rows:
        # Security: defensive cleanup runs from the User on_update hook to
        # remove redundant chapter UPs that no production code path creates
        # anymore (per-doctype permission_query_conditions enforce scoping).
        # Standard delete would fail without User Permission delete perm.
        frappe.delete_doc("User Permission", name, ignore_permissions=True)


def _revoke_chapter_member_permissions(chapter_name, member_doc):
    """Revoke Chapter Member role when member leaves their last chapter.

    No User Permission deletion — see _grant_chapter_member_permissions for why
    chapter UPs are no longer created. The Chapter Member role is removed only
    when the user has no remaining active chapter memberships.
    """
    try:
        if not member_doc.user:
            return

        # Check if user has other chapter memberships
        other_chapters = frappe.db.sql(
            """
            SELECT COUNT(*) as count
            FROM `tabChapter Member` cm
            WHERE cm.member = %s AND cm.enabled = 1 AND cm.parent != %s
        """,
            (member_doc.name, chapter_name),
            as_dict=True,
        )

        # If no other chapter memberships, remove Chapter Member role
        if not other_chapters or other_chapters[0].count == 0:
            user_doc = frappe.get_doc("User", member_doc.user)
            user_doc.roles = [role for role in user_doc.roles if role.role != "Chapter Member"]
            user_doc.save()

        frappe.logger("events").info(
            f"Revoked Chapter Member role for {member_doc.user} (left {chapter_name})"
        )

    except Exception as e:
        frappe.logger("events").warning(f"Failed to revoke chapter permissions: {str(e)}")


def _send_settings_change_notification(chapter, changed_fields):
    """Send notification about chapter settings changes to board members"""
    board_members = chapter.get_board_members()

    # MIGRATED: Use unified EmailService with professional template
    from verenigingen.services.communication.email_service import get_email_service

    email_service = get_email_service()

    for board_member in board_members:
        if board_member.get("email"):
            context = {
                "member_name": board_member.get("name", "Board Member"),
                "chapter_name": chapter.name,
                "change_type": "Settings Update",
                "additional_message": f"The following settings have been updated: {', '.join(changed_fields)}. Please review the changes in the chapter administration panel.",
                "company": get_mollie_config().get_default_company(),
            }

            email_service.send_templated_email(
                template_name="chapter_board_notification",
                recipients=[board_member.get("email")],
                context=context,
                subject_override=f"Chapter Settings Updated - {chapter.name}",
                reference_doctype="Chapter",
                reference_name=chapter.name,
                notification_key="chapter_settings_changed",
            )


def _update_chapter_permissions(chapter_name):
    """Update chapter permissions based on new settings"""
    try:
        from verenigingen.events.subscribers.subscriber_utils import get_doc_if_exists

        chapter = get_doc_if_exists("Chapter", chapter_name, "chapter permissions")
        if not chapter:
            return

        # Update board member role profiles based on new settings
        for board_member in chapter.board_members or []:
            if board_member.is_active and board_member.volunteer:
                volunteer_doc = frappe.get_doc("Volunteer", board_member.volunteer)
                if volunteer_doc.member:
                    member_doc = frappe.get_doc("Member", volunteer_doc.member)
                    if member_doc.user:
                        # Re-assign role profiles based on new chapter configuration
                        _sync_board_role_profile(board_member.volunteer)

        frappe.logger("events").info(f"Updated chapter permissions for {chapter_name}")

    except NON_RESUMABLE_DB_ERRORS:
        raise  # #1888
    except Exception as e:
        frappe.logger("events").warning(f"Failed to update chapter permissions: {str(e)}")


def _update_chapter_website(chapter_name):
    """Update chapter website content"""
    try:
        # Clear website cache for this chapter
        frappe.cache().delete_keys(f"website_*{chapter_name}*")
        frappe.cache().delete_keys("chapters_*")

        from verenigingen.events.subscribers.subscriber_utils import get_doc_if_exists

        chapter = get_doc_if_exists("Chapter", chapter_name, "chapter website update")
        if not chapter:
            return

        # Trigger website rebuild if needed
        chapter = frappe.get_doc("Chapter", chapter_name)
        if chapter.published:
            chapter.clear_cache()

            # Update website route if needed
            if hasattr(chapter, "route") and chapter.route:
                from frappe.website.utils import clear_cache

                clear_cache(chapter.route)

        frappe.logger("events").info(f"Updated website for chapter {chapter_name}")

    except Exception as e:
        frappe.logger("events").warning(f"Failed to update website for {chapter_name}: {str(e)}")
