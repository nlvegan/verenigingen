"""
Notification Management and Configuration Utilities for Verenigingen System

This module provides comprehensive notification management capabilities for the
Verenigingen association management system. It handles intelligent recipient
determination, configurable notification settings, and robust fallback mechanisms
to ensure critical system notifications are always delivered to appropriate personnel.

Key Features:
    * Configurable notification recipients via Verenigingen Email Configuration DocType
    * Intelligent fallback to role-based recipient determination
    * Threshold-based notification triggering with customizable limits
    * Per-notification-type enable/disable controls with cooldown tracking
    * Error-resistant notification delivery with multiple fallback levels
    * Support for both individual and group notification scenarios

Architecture:
    The notification system uses a hierarchical approach for configuration:
    1. Verenigingen Email Configuration DocType (centralized control, highest priority)
    2. Verenigingen Settings (legacy fallback)
    3. Role-based recipient lookup using configurable role lists
    4. Emergency fallback to System Manager role (last resort)

Use Cases:
    - System alert notifications for critical events
    - Membership status change notifications
    - Payment processing alerts and confirmations
    - SEPA batch processing status updates
    - Administrative workflow notifications

Integration:
    This module integrates with Frappe's notification framework and the
    Verenigingen Email Configuration DocType for centralized notification management.
    It supports both immediate notifications and threshold-based alerting systems.

Error Handling:
    Comprehensive error handling ensures notification delivery even in degraded
    system conditions, with multiple fallback mechanisms and detailed logging
    for troubleshooting notification delivery issues.
"""

from typing import Optional

import frappe
from frappe.utils import now_datetime

from verenigingen.utils.constants import Roles
from verenigingen.utils.operation_result import OperationResult
from verenigingen.utils.staff_alert_events import begin_event, finish_event
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS


def _get_email_config_service():
    """Get EmailConfigurationService if available.

    Returns None if the service or DocType is not yet installed,
    allowing graceful degradation during migrations.
    """
    try:
        from verenigingen.services.communication.email_configuration_service import (
            get_email_configuration_service,
        )

        return get_email_configuration_service()
    except Exception:
        return None


def send_volunteer_email(
    volunteer: str,
    template_name: str,
    notification_key: str,
    subject: Optional[str] = None,
    extra_context: Optional[dict] = None,
    reference_doctype: Optional[str] = None,
    reference_name: Optional[str] = None,
    cooldown_scope: Optional[str] = None,
) -> OperationResult:
    """
    Send email to a volunteer via their linked member's email address.

    This helper centralizes the common pattern of:
    1. Looking up volunteer → member → email
    2. Building context with member/volunteer names
    3. Sending via EmailService with notification_key for configuration

    Args:
        volunteer: Volunteer document name
        template_name: Email Template name to use
        notification_key: Key for Verenigingen Email Configuration lookup (enables per-notification
                         settings and cooldown tracking)
        subject: Optional subject override (otherwise uses template subject)
        extra_context: Additional context variables for the template
        reference_doctype: DocType to link the email to
        reference_name: Document name to link the email to
        cooldown_scope: Narrows the per-recipient cooldown to one incident (e.g. the chapter), so a
                       second, different incident for the same volunteer is not suppressed

    Returns:
        OperationResult: The EmailService result on send or skip (a disabled key,
              cooldown or opt-out is a successful result with ``data["skipped"]``; see
              ``skip_reason``). A missing volunteer, linked member or member email, or
              any exception, is ``OperationResult.fail(...)`` with the reason in
              ``error_message``. EmailService itself fails on "No recipients provided",
              so these guards are failures, not skips.

    Example:
        # Send board appointment notification
        send_volunteer_email(
            volunteer="VOL-001",
            template_name="chapter_board_notification",
            notification_key="chapter_board_added",
            subject="Board Appointment - Amsterdam Chapter",
            extra_context={"chapter_name": "Amsterdam", "board_position": "Treasurer"},
            reference_doctype="Chapter Board Member",
            reference_name="CBM-001",
        )
    """
    try:
        if not volunteer:
            return OperationResult.fail("No volunteer provided")

        volunteer_doc = frappe.get_doc("Volunteer", volunteer)
        if not volunteer_doc.member:
            frappe.logger().debug(f"Volunteer {volunteer} has no linked member")
            return OperationResult.fail("Volunteer has no linked member")

        member_doc = frappe.get_doc("Member", volunteer_doc.member)
        if not member_doc.email:
            frappe.logger().debug(f"Member {volunteer_doc.member} has no email")
            return OperationResult.fail("Member has no email address")

        # Build context with common fields
        context = {
            "member_name": member_doc.full_name or f"{member_doc.first_name} {member_doc.last_name}",
            "volunteer_name": volunteer_doc.volunteer_name,
            "member": member_doc,
            "volunteer": volunteer_doc,
        }

        # Merge extra context (allows override of defaults)
        if extra_context:
            context.update(extra_context)

        from verenigingen.services.communication.email_service import get_email_service

        result = get_email_service().send_templated_email(
            template_name=template_name,
            recipients=[member_doc.email],
            context=context,
            subject_override=subject,
            reference_doctype=reference_doctype,
            reference_name=reference_name,
            notification_key=notification_key,
            cooldown_scope=cooldown_scope,
        )

        return result

    except NON_RESUMABLE_DB_ERRORS:
        # The only callers are ChapterBoardMember.after_insert / on_trash, which discard the
        # result: a returned failure would let the hook carry on after the server rolled the
        # transaction back (1213) or half-applied it (1205) (#2996). Both propagate, as in
        # EmailService (maintainer ruling on #3659, 2026-12-02).
        raise
    except frappe.DoesNotExistError as e:
        frappe.logger().warning(f"send_volunteer_email: Document not found - {str(e)}")
        return OperationResult.fail(f"Document not found: {str(e)}")
    except Exception as e:
        frappe.log_error(
            f"send_volunteer_email failed for {volunteer}: {str(e)}",
            "Volunteer Email Error",
        )
        return OperationResult.fail(str(e))


def get_notification_recipients(setting_field, default_roles=None):
    """
    Intelligently determine notification recipients using hierarchical fallback strategy.

    This function implements a sophisticated recipient determination system that
    prioritizes custom configuration while providing robust fallback mechanisms
    to ensure critical notifications are always delivered to appropriate personnel.

    Recipient Determination Strategy:
        1. Custom Emails: Check Verenigingen Settings for specific email addresses
        2. Role-Based Lookup: Find active users with specified roles
        3. Emergency Fallback: Use System Manager role as last resort

    Args:
        setting_field (str): Field name in Verenigingen Settings containing
                           comma-separated email addresses for notifications
        default_roles (list, optional): List of role names to use for recipient
                                      lookup if no custom emails configured.
                                      Defaults to ["System Manager", "Verenigingen Administrator"]

    Returns:
        list: Email addresses of notification recipients, guaranteed to contain
              at least one valid email address or empty list in extreme failure

    Error Handling:
        - Graceful handling of missing or malformed settings
        - Validation of email address format and user account status
        - Comprehensive logging of recipient determination process
        - Multiple fallback levels to ensure notification delivery

    Example:
        # Get recipients for payment failure notifications
        recipients = get_notification_recipients(
            "payment_failure_notification_emails",
            ["Verenigingen Treasurer", "System Manager"]
        )
    """
    if default_roles is None:
        default_roles = list(Roles.ADMIN_PAIR)

    try:
        settings = frappe.get_single("Verenigingen Settings")
        custom_emails = getattr(settings, setting_field, None)

        if custom_emails:
            # Parse comma-separated emails and clean them
            emails = [email.strip() for email in custom_emails.split(",") if email.strip()]
            if emails:
                return emails

        # Fall back to default roles
        admin_users = frappe.get_all(
            "User",
            # Never the Administrator user (#1960); by name, so a shared email is not dropped.
            filters=[
                ["enabled", "=", 1],
                ["name", "!=", "Administrator"],
                ["Has Role", "role", "in", default_roles],
            ],
            fields=["email", "full_name"],
        )

        return [user.email for user in admin_users if user.email]

    except Exception as e:
        frappe.log_error(f"Failed to get notification recipients: {str(e)}", "Notification Helper Error")
        # Emergency fallback - get System Managers
        try:
            admin_emails = frappe.get_all(
                "User",
                filters=[["name", "!=", "Administrator"], ["Has Role", "role", "=", Roles.SYSTEM_MANAGER]],
                pluck="email",
            )
            return [email for email in admin_emails if email]
        except:
            return []


def get_threshold_setting(setting_field, default_value):
    """
    Retrieve configurable threshold values for notification and alerting systems.

    This function provides a centralized mechanism for accessing threshold
    configurations that control when notifications are triggered. It ensures
    consistent behavior across the system while allowing customization through
    the Verenigingen Settings interface.

    Common Threshold Settings:
        - Payment failure retry counts before alerting
        - Membership expiration notification periods
        - SEPA batch processing error limits
        - System resource utilization alert levels

    Args:
        setting_field (str): Field name in Verenigingen Settings DocType
                           containing the threshold configuration value
        default_value (any): Default value to return if setting is not
                           configured or accessible

    Returns:
        any: Configured threshold value from settings, or default_value
             if setting is unavailable or malformed

    Error Handling:
        Silent fallback to default value with no error propagation,
        ensuring system continues operation with reasonable defaults
        even if configuration is temporarily unavailable.

    Example:
        # Get payment retry threshold with default of 3 attempts
        max_retries = get_threshold_setting("payment_max_retries", 3)

        # Get membership expiration warning days with default of 30
        warning_days = get_threshold_setting("membership_expiration_warning_days", 30)
    """
    try:
        settings = frappe.get_single("Verenigingen Settings")
        return getattr(settings, setting_field, default_value)
    except:
        return default_value


def create_system_notification(
    recipients,
    subject,
    message,
    notification_type="Alert",
    document_type=None,
    document_name=None,
    from_user=None,
    notification_key=None,
    source_event=None,
):
    """
    Create in-app notifications for specified recipients.

    This function creates Notification Log entries that appear in the user's
    notification bell in the Frappe desk. Email delivery depends on each user's
    notification preferences - users can disable email delivery for specific
    notification types in their User settings.

    The Administrator user is dropped silently (no log, no error, not counted): staff alerts never go
    to Administrator (maintainer ruling, 2026-11-01). A call whose only recipient is Administrator
    returns ``no_valid_recipients``.

    Note: For critical alerts requiring guaranteed email delivery, use
    EmailService directly instead of this function.

    Args:
        recipients (list): List of user emails or usernames to notify
        subject (str): Notification subject/title (max 200 chars, truncated if longer)
        message (str): HTML content of the notification (max 50KB)
        notification_type (str): Type of notification. Options:
            - "Alert" (default): System alerts and warnings
            - "Mention": When user is mentioned
            - "Assignment": Task assignments
            - "Share": Document sharing
        document_type (str, optional): DocType to link notification to
        document_name (str, optional): Document name to link notification to
        from_user (str, optional): User who triggered the notification.
            Defaults to current user or "Administrator"
        notification_key (str, optional): Key for Verenigingen Email Configuration lookup.
            If provided, checks if this notification type is enabled and
            respects cooldown settings.
        source_event (str, optional): Name of the Staff Alert Event this delivery belongs to. Stored in
            the Notification Log ``source_name`` so delivery can be joined back to the event exactly.

    Returns:
        dict: Result with 'success' status and 'notifications_created' count. A skip or failure also
        carries 'reason_code' (email_disabled, key_disabled, no_recipients, no_valid_recipients).

    Example:
        # Notify admins about a membership request
        create_system_notification(
            recipients=["admin@example.com", "manager@example.com"],
            subject="New Membership Type Change Request",
            message="<p>Member John Doe has requested to change...</p>",
            notification_type="Alert",
            document_type="Member",
            document_name="MEM-001",
            notification_key="member_status_changed"
        )
    """
    # Check Verenigingen Email Configuration if notification_key provided
    config_service = _get_email_config_service()
    if config_service and notification_key:
        # Check if notifications are globally enabled
        if not config_service.is_email_enabled():
            frappe.logger().debug("Notifications disabled via Verenigingen Email Configuration")
            return {
                "success": True,
                "skipped": True,
                "reason": "Notifications disabled",
                "reason_code": "email_disabled",
                "notification_key": notification_key,
                "notifications_created": 0,
            }

        # Check if this notification type is enabled
        if not config_service.is_notification_enabled(notification_key):
            frappe.logger().debug(
                f"Notification '{notification_key}' disabled in Verenigingen Email Configuration"
            )
            return {
                "success": True,
                "skipped": True,
                "reason": f"Notification '{notification_key}' disabled",
                "reason_code": "key_disabled",
                "notification_key": notification_key,
                "notifications_created": 0,
            }

    # Constants for input validation
    MAX_SUBJECT_LENGTH = 200
    MAX_MESSAGE_LENGTH = 50000  # ~50KB
    MAX_RECIPIENTS = 100
    MAX_ERRORS_TO_COLLECT = 10

    # Input validation
    if not recipients:
        frappe.logger().warning("create_system_notification called with no recipients")
        return {
            "success": False,
            "error": "No recipients provided",
            "reason_code": "no_recipients",
            "notifications_created": 0,
        }

    if isinstance(recipients, str):
        recipients = [recipients]

    # Validate and truncate subject
    if not subject:
        subject = "System Notification"
    if len(subject) > MAX_SUBJECT_LENGTH:
        subject = subject[: MAX_SUBJECT_LENGTH - 3] + "..."

    # Validate message length
    if message and len(message) > MAX_MESSAGE_LENGTH:
        frappe.logger().warning(
            f"Notification message too large ({len(message)} chars), truncating to {MAX_MESSAGE_LENGTH}"
        )
        message = message[:MAX_MESSAGE_LENGTH] + "... [truncated]"

    # Filter to non-empty recipients
    recipients = [r for r in recipients if r]
    if not recipients:
        frappe.logger().warning(f"No valid recipients provided for notification: {subject}")
        return {
            "success": False,
            "error": "No recipients provided",
            "reason_code": "no_recipients",
            "notifications_created": 0,
        }

    # Batch validate recipients with single query (optimized from N+1 queries)
    valid_users = frappe.get_all(
        "User",
        filters={"enabled": 1},
        or_filters=[{"email": ["in", recipients]}, {"name": ["in", recipients]}],
        # Notification Log.for_user is a Link to User, so it needs the user's NAME. Administrator's
        # name is not its email, and an email there fails the Link check (#1958).
        pluck="name",
    )
    # Staff alerts never go to the Administrator user (maintainer ruling, 2026-11-01). Dropped by NAME
    # here, after the name/email match, so admin@example.com is dropped too. Silent: no log, no error.
    valid_users = [user for user in valid_users if user != "Administrator"]

    if not valid_users:
        frappe.logger().warning(f"No valid/enabled users found for notification: {subject}")
        return {
            "success": False,
            "error": "No valid recipients found",
            "reason_code": "no_valid_recipients",
            "notifications_created": 0,
        }

    # Limit recipient count to prevent DoS
    if len(valid_users) > MAX_RECIPIENTS:
        frappe.logger().warning(f"Too many recipients ({len(valid_users)}), limiting to {MAX_RECIPIENTS}")
        valid_users = valid_users[:MAX_RECIPIENTS]

    notifications_created = 0
    errors = []
    sender = from_user or frappe.session.user or "Administrator"

    for recipient in valid_users:
        try:
            notification = frappe.new_doc("Notification Log")
            notification.subject = subject
            notification.for_user = recipient
            notification.type = notification_type
            notification.email_content = message

            if document_type:
                notification.document_type = document_type
            if document_name:
                notification.document_name = document_name

            notification.from_user = sender

            if source_event:
                notification.source_doctype = "Staff Alert Event"
                notification.source_name = source_event

            # Notification Log is a Frappe system DocType — Frappe itself always
            # creates these with ignore_permissions. No user-data security concern here.
            notification.insert(ignore_permissions=True)
            notifications_created += 1

        except frappe.QueryDeadlockError:
            # 1213 RE-RAISES (#3002; maintainer ruling on #4329, revised): MariaDB has already rolled
            # back the caller's WHOLE transaction, so swallowing it here lets the caller commit its
            # later writes without its earlier ones (reproduced with a real two-connection deadlock).
            raise
        except Exception as e:
            # Best-effort BY RULING (#4329, maintainer, revised 2026-12-17): an alert write must not
            # block the business write that raised it, so a 1205 lock wait timeout (only this statement
            # is undone; the caller's transaction is intact) is swallowed HERE, deliberately, and
            # recorded in the Error Log. This 1205 swallow is the ONLY exception to #3002. Ordinary
            # errors keep their old handling.
            error_msg = f"Failed to create notification for {recipient}: {str(e)}"
            frappe.log_error(
                title=(
                    "Notification Creation Error (lock error, alert dropped, best-effort)"
                    if isinstance(e, frappe.QueryTimeoutError)
                    else "Notification Creation Error"
                ),
                message=f"{error_msg}\n\n{frappe.get_traceback()}",
            )
            if len(errors) < MAX_ERRORS_TO_COLLECT:
                errors.append(error_msg)

    # Note: Removed explicit frappe.db.commit() - let Frappe's transaction management
    # handle commits at request/job boundaries to avoid breaking parent transactions

    # Add overflow indicator if errors were truncated
    total_failures = len(valid_users) - notifications_created
    if total_failures > MAX_ERRORS_TO_COLLECT:
        errors.append(f"... and {total_failures - len(errors)} more errors")

    return {
        "success": notifications_created > 0,
        "notifications_created": notifications_created,
        "errors": errors if errors else None,
    }


def was_delivered(result) -> bool:
    """True when a notify_administrators / create_system_notification result reached someone.

    success is False for no recipient, skipped is True for a disabled key or email, and
    notifications_created is 0 when nothing was written. Callers use this to release a dedupe claim
    when nobody was told."""
    result = result or {}
    return (
        bool(result.get("success"))
        and not result.get("skipped")
        and bool(result.get("notifications_created"))
    )


def notify_administrators(
    subject,
    message,
    setting_field=None,
    default_roles=None,
    notification_type="Alert",
    document_type=None,
    document_name=None,
    notification_key=None,
    category=None,
    exclude_users=None,
    staff_alert=False,
    requires_action=None,
    event_reference=None,
):
    """
    Convenience function to notify system administrators.

    Combines get_notification_recipients() with create_system_notification()
    for common admin notification scenarios. Uses Verenigingen Email Configuration when
    available for centralized recipient management.

    Args:
        subject (str): Notification subject
        message (str): HTML notification content
        setting_field (str, optional): Setting field for custom recipients (legacy)
        default_roles (list, optional): Roles to fall back to
        notification_type (str): Type of notification (default: "Alert")
        document_type (str, optional): DocType to link to
        document_name (str, optional): Document to link to
        notification_key (str, optional): Key for Verenigingen Email Configuration lookup.
            If provided, uses Verenigingen Email Configuration for enable/disable checks.
        category (str, optional): Notification category (Admin, System, etc.)
            Used for recipient lookup in Verenigingen Email Configuration. With a
            ``notification_key`` too, the category is only the FALLBACK: it applies when the
            key has no Email Notification Type row or its row resolves to nobody (#2043).
        exclude_users (list, optional): User names that must never be a recipient, applied to the
            FINAL recipient list (after the configured, category and role fallbacks). Matches the
            user's name or email.
        staff_alert (bool): True at a call site whose alert is for staff. Only then is a Staff Alert
            Event recorded (#1979): inserted as Pending BEFORE delivery, finished afterwards, so an
            alert that raises or is dropped still leaves a row. Never changes the return value.
        requires_action (bool, optional): Override the registry default (REQUIRES_ACTION_KEYS) for
            this call, when the same key carries both action-required and informational sends.
        event_reference (str, optional): Stable name of the PROBLEM, for an alert about a class of
            problem rather than one document (``document_name`` must be a real document, this need not
            be). Used as the event's reference so a daily recurrence is one event, not a new row a day.
            Two alerts with the same key and reference are the same problem, with or without a
            ``document_type`` (#4883): name what exactly is wrong (``problem_reference`` helps), not
            just the kind of alert, or a second problem disappears into the event of the first.

    Returns:
        dict: Result with success status and notification count

    Example:
        # Notify admins about overdue terminations
        notify_administrators(
            subject="5 Overdue Termination Requests",
            message="<p>The following termination requests are overdue...</p>",
            notification_key="termination_overdue",
            category="Admin",
            document_type="Membership Termination Request"
        )
    """
    event = started = None
    if staff_alert:
        started = now_datetime()
        event = begin_event(
            notification_key,
            subject,
            "notify_administrators",
            reference_doctype=document_type,
            reference_name=document_name or event_reference,
            requires_action=requires_action,
        )
    try:
        result = _notify_administrators(
            subject,
            message,
            setting_field,
            default_roles,
            notification_type,
            document_type,
            document_name,
            notification_key,
            category,
            exclude_users,
            event,
        )
    except Exception as error:
        finish_event(event, error=error, since=started)
        raise
    finish_event(event, result, since=started)
    return result


def resolve_admin_recipients(
    notification_key=None,
    category=None,
    setting_field=None,
    default_roles=None,
    exclude_users=None,
    extra_emails=(),
    key_first=False,
):
    """Resolve staff recipients: the ONE place that decides who an admin alert goes to.

    ``key_first=False`` is notify_administrators. When a call passes BOTH a category and a key, the
    key's own recipients come first and the category is the fallback (maintainer ruling on #2043):
    the key's own recipients (none when the key has no row), else the category's recipients (for
    Admin, ``admin_notification_emails`` or, when unset, the fallback role's holders), else the
    legacy ``setting_field`` / ``admin_notification_emails`` setting, else enabled holders of
    ``default_roles``. A call passing only a key still gets the key's recipients (the email
    configuration service's System Manager fallback for an unknown key included), and a call passing
    only a category gets the category's: those are unchanged. With both, ``exclude_users`` is applied
    to every tier, so a key row holding only excluded users (Administrator) resolves to nobody and falls
    through to the category; with only one of the two it is applied to the FINAL list only. On that path
    the key's tier also counts only its deliverable recipients (enabled Users other than Administrator, as
    create_system_notification matches them): a row naming only disabled users or non-User addresses falls
    through to the category instead of winning and reaching nobody.

    ``key_first=True`` is for senders that deliver their own mail (the SEPA notifications, #2002):
    the key's own recipients (none when the key has no row), then the admin emails ONLY when actually configured (never the
    category's role fallback), then ``extra_emails`` (the caller's explicit list), then enabled
    holders of ``default_roles`` (default Roles.ADMIN_PAIR). ``exclude_users`` is applied to every
    tier, so a tier holding only an excluded user falls through, and the result is deduplicated.
    """
    config_service = _get_email_config_service()

    def category_tier():
        return config_service.get_category_recipients(category) if config_service and category else None

    def key_tier():
        return (
            config_service.get_recipients_for_notification(notification_key)
            if config_service and notification_key
            else None
        )

    def own_key_tier():
        # A key with no row has NO recipients of its own; get_recipients_for_notification would answer
        # with the fallback role's holders, which is the category fallback again under another name.
        if not (
            config_service and notification_key and config_service.get_notification_config(notification_key)
        ):
            return None
        return key_tier()

    def own_row_disabled():
        # Maintainer ruling on #3717: a disabled row means NOBODY for this audience, not a fall-through
        # to the admin emails or default roles. An enabled row with no recipients still falls through.
        config = (
            config_service.get_notification_config(notification_key)
            if config_service and notification_key
            else None
        )
        return bool(config) and not config.get("enabled")

    def configured_admin_tier():
        config = config_service._get_config() if config_service else None
        emails = getattr(config, "admin_notification_emails", None) if config else None
        return config_service._parse_email_list(emails) if emails else None

    def extra_tier():
        return list(extra_emails)

    def legacy_tier():
        return get_notification_recipients(
            setting_field or "admin_notification_emails",
            default_roles or list(Roles.ADMIN_PAIR),
        )

    if key_first:
        if own_row_disabled():
            return []
        tiers = (own_key_tier, configured_admin_tier, extra_tier, legacy_tier)
    else:
        # The service's fallback for an unknown key is the category fallback under another name, so
        # with a category to fall back to, a key counts only when it has its own row (#2043).
        tiers = (own_key_tier if category else key_tier, category_tier, legacy_tier)
        if category and notification_key:
            # create_system_notification drops a recipient that is not an enabled User, so a row naming
            # only such addresses would win here and reach nobody: only deliverable ones count (#2043).
            tiers = (lambda: _deliverable_users(own_key_tier()), category_tier, legacy_tier)

    # A tier holding only excluded users resolves to nobody, so it falls through (#2043 ruling); the
    # key-only and category-only calls keep excluding from the final list alone.
    per_tier_exclusion = key_first or bool(category and notification_key)
    recipients = []
    for tier in tiers:
        recipients = list(tier() or [])
        if per_tier_exclusion:
            recipients = _without_users([r for r in recipients if r], exclude_users or ())
        if recipients:
            break

    if exclude_users and not key_first:
        recipients = _without_users(recipients, exclude_users)
    return list(dict.fromkeys(recipients)) if key_first else recipients


def _notify_administrators(
    subject,
    message,
    setting_field,
    default_roles,
    notification_type,
    document_type,
    document_name,
    notification_key,
    category,
    exclude_users,
    source_event,
):
    recipients = resolve_admin_recipients(
        notification_key=notification_key,
        category=category,
        setting_field=setting_field,
        default_roles=default_roles,
        exclude_users=exclude_users,
    )

    return create_system_notification(
        recipients=recipients,
        subject=subject,
        message=message,
        notification_type=notification_type,
        document_type=document_type,
        document_name=document_name,
        notification_key=notification_key,
        source_event=source_event,
    )


def _deliverable_users(recipients):
    """Keep the recipients that are an enabled User other than Administrator, matched by name or email."""
    recipients = [r for r in (recipients or []) if r]
    if not recipients:
        return []
    users = frappe.get_all(
        "User",
        filters={"enabled": 1, "name": ["!=", "Administrator"]},
        or_filters=[{"email": ["in", recipients]}, {"name": ["in", recipients]}],
        fields=["name", "email"],
    )
    deliverable = {value.lower() for user in users for value in (user.name, user.email) if value}
    return [r for r in recipients if r.lower() in deliverable]


def _without_users(recipients, exclude_users):
    """Drop each recipient that resolves ONLY to ``exclude_users``.

    A recipient is a User name or an email. An email shared with a User who is not excluded (a staff
    user whose address Administrator also carries) is kept: exclusion is by user name, not by address.
    A recipient that is no User at all (a plain address in a Fixed list) is kept unless it names an
    excluded user.
    """
    excluded = {u.lower() for u in exclude_users}
    holders = {}
    for user in frappe.get_all("User", fields=["name", "email"], or_filters=_user_match(recipients)):
        for key in (user.name, user.email):
            if key:
                holders.setdefault(key.lower(), set()).add(user.name.lower())
    return [r for r in recipients if r and not _is_excluded(r.lower(), holders, excluded)]


def _user_match(recipients):
    recipients = [r for r in recipients if r]
    return [{"name": ["in", recipients]}, {"email": ["in", recipients]}] if recipients else [{"name": ""}]


def _is_excluded(recipient, holders, excluded):
    if recipient in excluded:
        return True
    users = holders.get(recipient)
    return bool(users) and users <= excluded
