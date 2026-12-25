"""
Backward Compatibility Layer for Email Services

Provides compatibility wrappers for existing email implementations
while gradually migrating them to use the unified EmailService.

ERROR HANDLING PATTERN: OperationResult Pattern
===============================================
All compatibility wrappers return OperationResult[Dict] with type-safe error handling.
Never throw exceptions - all errors returned as OperationResult.fail().

Public API Functions:
- send_sepa_email: Returns OperationResult[Dict] (SEPA email results)
- send_member_notification: Returns OperationResult[Dict] (member notification results)
- send_chapter_email: Returns OperationResult[Dict] (chapter email results)

Migration Status: ✅ COMPLETE (2025-11-24)
- All compatibility wrappers migrated from dict-based to OperationResult pattern
- EmailService integration preserved
- Type-safe error handling with comprehensive metadata

See: docs/patterns/OPERATION_RESULT_PATTERN.md
"""

import logging
import re
from typing import Any, Dict, List, Optional, Union

import frappe
from frappe import _

from verenigingen.utils.operation_result import OperationResult
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, reraise_if_connection_lost
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout

from .email_service import get_email_service

logger = logging.getLogger(__name__)


def _get_sepa_html_template(template: str) -> Optional[str]:
    """The shipped html for `template`, unless an Email Template row of that name exists.

    A staff-edited Email Template row keeps precedence. The name is code-supplied, but this
    wrapper is public, so only plain identifiers are looked up on disk.
    """
    if not re.fullmatch(r"[a-z0-9_]+", template) or frappe.db.exists("Email Template", template):
        return None
    from verenigingen.verenigingen_payments.utils.sepa_notifications import SEPAMandateNotificationManager

    return SEPAMandateNotificationManager()._get_template(template)


# Compatibility wrapper for SEPA notifications
def send_sepa_email(
    recipients: Union[str, List[str]],
    subject: str,
    template: str = None,
    context: Dict[str, Any] = None,
    member: str = None,
    end_of_run_errors: bool = False,
    **kwargs,
) -> OperationResult[Dict[str, Any]]:
    """
    Backward compatibility wrapper for SEPA email sending.

    Replaces the various _send_email methods in SEPA modules.

    `end_of_run_errors=True` is for a job that sends many mails: a lock error, a lost connection and a
    job timeout are then raised, because the job must not go on after them (#4927).

    Returns:
        OperationResult[Dict]: Email sending result

    Note:
        - Never throws exceptions (returns failed OperationResult), unless `end_of_run_errors`
        - Compatibility wrapper for gradual migration
    """
    try:
        email_service = get_email_service()

        # Imports and bulk jobs must not mail members. The single path passes no
        # notification_key, so EmailService never reaches the suppression check on its own.
        config_service = email_service._get_config_service()
        if config_service and config_service._is_suppressed():
            return OperationResult.ok({"skipped": True, "reason": "Notifications suppressed"})

        file_html = _get_sepa_html_template(template) if template else None
        if file_html is not None:
            # No Email Template row: render the shipped html file, the same source the
            # SEPA batch path renders (#4129), so there is one copy of each mail's text.
            from verenigingen.verenigingen_payments.utils.sepa_notifications import (
                SEPAMandateNotificationManager,
            )

            body = frappe.render_template(
                file_html, SEPAMandateNotificationManager()._prepare_context(dict(context or {}))
            )
            result = email_service._send_email_internal(
                recipients=recipients if isinstance(recipients, list) else [recipients],
                subject=subject,
                content=body,
                reference_doctype="Member" if member else None,
                reference_name=member,
                **kwargs,
            )
        elif template:
            # Use template-based sending
            result = email_service.send_templated_email(
                template_name=template,
                recipients=recipients,
                context=context or {},
                subject_override=subject,
                reference_doctype="Member" if member else None,
                reference_name=member,
                **kwargs,
            )
        else:
            # Use direct email sending
            result = email_service._send_email_internal(
                recipients=recipients if isinstance(recipients, list) else [recipients],
                subject=subject,
                content=context.get("message", "") if context else "",
                reference_doctype="Member" if member else None,
                reference_name=member,
                **kwargs,
            )

        # Convert dict result to OperationResult
        if isinstance(result, dict):
            if result.get("success"):
                return OperationResult.ok(result, message=result.get("message", "Email sent successfully"))
            else:
                return OperationResult.fail(
                    result.get("message", "Email sending failed"), errors=result.get("errors", [])
                )
        return result  # Already OperationResult

    except Exception as e:
        if end_of_run_errors:
            if isinstance(e, NON_RESUMABLE_DB_ERRORS):
                raise
            reraise_if_job_timeout(e)
            reraise_if_connection_lost(e)
        logger.error(f"SEPA email compatibility failed: {str(e)}")
        return OperationResult.fail(f"SEPA email failed: {str(e)}", errors=[str(e)])


# Compatibility wrapper for member notifications
def send_member_notification(
    member_name: str, notification_type: str, context: Dict[str, Any] = None, **kwargs
) -> OperationResult[Dict[str, Any]]:
    """
    Backward compatibility wrapper for member notification sending.

    Replaces the notification methods in member_subscribers.py.

    Returns:
        OperationResult[Dict]: Notification sending result

    Note:
        - Never throws exceptions (returns failed OperationResult)
        - Compatibility wrapper for gradual migration
    """
    try:
        member = frappe.get_doc("Member", member_name)
        if not member.email:
            return OperationResult.fail(
                "Member has no email address", errors=["No email"], member=member_name
            )

        email_service = get_email_service()

        # Map old notification types to new system
        notification_mapping = {
            "approval": "member_approval",
        }

        mapped_type = notification_mapping.get(notification_type, notification_type)

        notification_context = context or {}
        notification_context.update(
            {"member_name": member.full_name, "membership_number": member.name, "member": member}
        )

        result = email_service.send_notification(
            notification_type=mapped_type,
            recipients=[member.email],
            data=notification_context,
            reference_doctype="Member",
            reference_name=member_name,
            **kwargs,
        )

        # Convert dict result to OperationResult
        if isinstance(result, dict):
            if result.get("success"):
                return OperationResult.ok(
                    result, message=result.get("message", "Notification sent successfully")
                )
            else:
                return OperationResult.fail(
                    result.get("message", "Notification sending failed"),
                    errors=result.get("errors", []),
                    member=member_name,
                )
        return result  # Already OperationResult

    except Exception as e:
        logger.error(f"Member notification compatibility failed: {str(e)}")
        return OperationResult.fail(
            f"Member notification failed: {str(e)}", errors=[str(e)], member=member_name
        )


# Compatibility wrapper for chapter communications
def send_chapter_email(
    chapter_name: str,
    recipients: List[str],
    subject: str,
    content: str = None,
    template: str = None,
    context: Dict[str, Any] = None,
    communication_type: str = "Email",
    **kwargs,
) -> OperationResult[Dict[str, Any]]:
    """
    Backward compatibility wrapper for chapter communication sending.

    Replaces CommunicationManager._send_templated_email.

    Returns:
        OperationResult[Dict]: Email sending result

    Note:
        - Never throws exceptions (returns failed OperationResult)
        - Compatibility wrapper for gradual migration
    """
    try:
        email_service = get_email_service()

        if template:
            result = email_service.send_templated_email(
                template_name=template,
                recipients=recipients,
                context=context or {},
                subject_override=subject,
                reference_doctype="Chapter",
                reference_name=chapter_name,
                **kwargs,
            )
        else:
            result = email_service._send_email_internal(
                recipients=recipients,
                subject=subject,
                content=content or "",
                reference_doctype="Chapter",
                reference_name=chapter_name,
                **kwargs,
            )

        # Convert dict result to OperationResult
        if isinstance(result, dict):
            if result.get("success"):
                return OperationResult.ok(
                    result, message=result.get("message", "Chapter email sent successfully")
                )
            else:
                return OperationResult.fail(
                    result.get("message", "Chapter email sending failed"),
                    errors=result.get("errors", []),
                    chapter=chapter_name,
                )
        return result  # Already OperationResult

    except Exception as e:
        logger.error(f"Chapter email compatibility failed: {str(e)}")
        return OperationResult.fail(f"Chapter email failed: {str(e)}", errors=[str(e)], chapter=chapter_name)


# Function aliases for gradual migration
send_email_notification = send_member_notification  # Alias for member notifications
send_templated_chapter_email = send_chapter_email  # Alias for chapter communications
