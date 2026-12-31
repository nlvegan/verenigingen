"""
Unified Email Service for Verenigingen

Consolidates all email functionality from various modules into a single,
consistent service with proper error handling, logging, and security.
"""

import hashlib
import re
import sys
import time
import warnings
from collections import OrderedDict
from email.utils import getaddresses
from typing import Any, Dict, List, Optional, Tuple, Union

import frappe
from frappe import _
from frappe.email.doctype.email_queue.email_queue import QueueBuilder
from frappe.email.doctype.notification.notification import get_reference_doctype, get_reference_name
from frappe.model.base_document import get_controller
from frappe.model.document import Document
from frappe.translate import print_language
from frappe.utils import (
    extract_email_id,
    get_datetime,
    get_formatted_email,
    split_emails,
    validate_email_address,
)

from verenigingen.services.infrastructure.base_service import StatelessService
from verenigingen.utils.email_utils import get_association_name
from verenigingen.utils.operation_result import OperationResult
from verenigingen.utils.secure_operations import secure_document_operation
from verenigingen.utils.service_error_handler import handle_service_error
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import (
    is_job_timeout,
    reraise_if_job_timeout,
)
from verenigingen.verenigingen_payments.utils.webhook_ack import first_in_window

INVALID_ADDRESS_LOG_TITLE = "Invalid email address left out of a mail"
NOBODY_LEFT_MESSAGE = (
    "Email not queued: nobody is left to mail without the invalid address(es) "
    f"(see the Error Log '{INVALID_ADDRESS_LOG_TITLE}')"
)
NO_RECIPIENTS_REASON = "No recipients provided"
UNSUBSCRIBED_REASON = (
    "Frappe does not mail the remaining recipients (unsubscribed, deceased, .invalid or empty address)"
)
ADDRESS_FIELDS = ("recipients", "cc", "bcc")


class BoundedLRUCache:
    """LRU cache with size limits and TTL expiration."""

    def __init__(self, max_size: int = 100, ttl_seconds: int = 3600):
        self.max_size = max_size
        self.ttl_seconds = ttl_seconds
        self._cache = OrderedDict()
        self._timestamps = {}

    def get(self, key: str) -> Optional[Any]:
        """Get item from cache, None if not found or expired."""
        if key not in self._cache:
            return None

        # Check TTL expiration
        if time.time() - self._timestamps[key] > self.ttl_seconds:
            self._evict(key)
            return None

        # Move to end (mark as recently used)
        self._cache.move_to_end(key)
        return self._cache[key]

    def set(self, key: str, value: Any) -> None:
        """Set item in cache with LRU eviction if needed."""
        current_time = time.time()

        if key in self._cache:
            # Update existing
            self._cache[key] = value
            self._timestamps[key] = current_time
            self._cache.move_to_end(key)
        else:
            # Add new item
            if len(self._cache) >= self.max_size:
                # Evict least recently used
                oldest_key = next(iter(self._cache))
                self._evict(oldest_key)

            self._cache[key] = value
            self._timestamps[key] = current_time

    def _evict(self, key: str) -> None:
        """Remove item from cache."""
        self._cache.pop(key, None)
        self._timestamps.pop(key, None)

    def evict(self, key: str) -> None:
        """Public single-key invalidation (no-op if absent)."""
        self._evict(key)

    def clear(self) -> None:
        """Clear all cached items."""
        self._cache.clear()
        self._timestamps.clear()

    def size(self) -> int:
        """Get current cache size."""
        return len(self._cache)


class CheckedMailNotification:
    """Mixed into Frappe's Notification for one delegated mail (#4804): checks its addresses, records the outcome.

    Frappe refuses the whole mail over one invalid address, misses an unsubscribe spelled with other capitals, and
    swallows every error in ``send``. ``flags.mail`` says what became of the mail. Only the mail is checked: the
    in-app notification takes its users from the same resolver, and there an address is no obstacle.
    """

    def send_an_email(self, doc, context, *args, **kwargs):
        mail = self.flags.mail = frappe._dict(to=[], invalid=[], rows=[])
        try:
            earlier = self._queue_rows_about(doc)
            super().send_an_email(doc, context, *args, **kwargs)
            mail.rows = list(set(self._queue_rows_about(doc)) - set(earlier))
            mail.returned = True  # nothing raised, which is not yet a mail
        finally:
            mail.done = True

    def log_error(self, *args, **kwargs):
        """Frappe calls this wherever it swallows an error of ``send``. A lock error or a job timeout must reach
        the caller instead (#2996, #1919), before Frappe goes on in a transaction that may be gone."""
        error = sys.exc_info()[1]
        if isinstance(error, NON_RESUMABLE_DB_ERRORS) or is_job_timeout(error):
            raise error
        return super().log_error(*args, **kwargs)

    @staticmethod
    def _reference_of(doc) -> Dict[str, str]:
        return {"reference_doctype": get_reference_doctype(doc), "reference_name": get_reference_name(doc)}

    def _queue_rows_about(self, doc) -> List[str]:
        return frappe.get_all("Email Queue", filters=self._reference_of(doc), pluck="name")

    def get_list_of_recipients(self, doc, context):
        resolved = super().get_list_of_recipients(doc, context)
        mail = self.flags.mail
        if not mail or mail.done:
            return resolved

        email_args = self._reference_of(doc)
        for field, addresses in zip(ADDRESS_FIELDS, resolved):
            email_args[field], invalid = EmailService._split_invalid_addresses(addresses)
            mail.invalid += invalid
            if field == "recipients":
                mail.recipient_lost = bool(invalid)
        EmailService._drop_unsubscribed(email_args)
        checked = [email_args[field] for field in ADDRESS_FIELDS]
        if resolved[0] and not checked[0]:  # a copy is not sent without the mail's own recipient (#4778)
            checked = [[], [], []]
        mail.nobody = not any(resolved)
        mail.dropped_all = not mail.nobody and not any(checked)
        mail.to = checked[0] or checked[1] + checked[2]  # a Notification may have copies only
        return tuple(checked)


def get_member_mail_language(member) -> str:
    """Language a member's mail renders in (#3757 ruling): the linked User's language,
    else the site default (System Settings language), else English. Deliberately skips
    ``frappe.local.lang`` in the fallback: that is the acting user's language, not the member's."""
    user = member.get("user") if member else None
    language = frappe.db.get_value("User", user, "language") if user else None
    return language or frappe.get_system_settings("language") or "en"


class EmailService(StatelessService):
    """
    Centralized email service that replaces scattered email implementations.

    Features:
    - Template-based emails with context rendering
    - Bulk email handling with rate limiting
    - Communication record creation for audit trails
    - Error handling and retry logic
    - Security validation and permission checking
    """

    def __init__(self):
        super().__init__(service_name="EmailService")
        self.settings = self._load_email_settings()
        # Bounded cache with max 50 templates, 1 hour TTL
        self.template_cache = BoundedLRUCache(max_size=50, ttl_seconds=3600)

    def send_templated_email(
        self,
        template_name: str,
        recipients: Union[str, List[str]],
        context: Dict[str, Any] = None,
        subject_override: str = None,
        reference_doctype: str = None,
        reference_name: str = None,
        create_communication: bool = True,
        notification_key: str = None,
        language: str = None,
        **options,
    ) -> OperationResult:
        """
        Send email using a template with context variables.

        Args:
            template_name: Name of the email template
            recipients: Email addresses (string or list)
            context: Variables for template rendering
            subject_override: Override template subject
            reference_doctype: Link to specific DocType
            reference_name: Link to specific document
            create_communication: Whether to create Communication record
            notification_key: Optional key for Verenigingen Email Configuration lookup.
                             Enables per-notification settings and cooldown tracking.
            language: Optional language code; subject and body render under it
                      (see get_member_mail_language). None keeps the current language.
            **options: Additional email options

        Returns:
            OperationResult with success status and details
        """
        try:
            # Check Verenigingen Email Configuration early - before any template loading
            # This prevents template-not-found errors when email is disabled
            config_service = self._get_config_service()
            is_enabled = config_service.is_email_enabled() if config_service else True
            if config_service and not is_enabled:
                self.logger.info(
                    "Email sending disabled via Verenigingen Email Configuration - skipping templated email"
                )
                return OperationResult.ok({"skipped": True, "reason": "Email disabled in configuration"})

            # Normalize recipients to list
            if isinstance(recipients, str):
                recipients = [recipients]

            # Load and validate template
            template = self._get_template(template_name)
            if not template:
                # Structured code so callers can detect a missing template without
                # substring-matching this (translatable) message.
                return OperationResult.fail(
                    f"Email template '{template_name}' not found", error_code="TEMPLATE_NOT_FOUND"
                )

            # Prepare context with validation
            if context is None:
                email_context = {}
            elif isinstance(context, dict):
                email_context = context.copy()
            else:
                # Invalid context type - log warning and use empty dict
                self.logger.warning(
                    f"Invalid context type {type(context)}, expected dict. Using empty context."
                )
                email_context = {}

            email_context.update(self._get_default_context())

            # Render template
            with print_language(language):
                rendered_content = self._render_template(template, email_context)
            subject = subject_override or rendered_content.get(
                "subject", f"Message from {self.settings.get('organization_name') or 'Your Organization'}"
            )

            # Send email
            result = self._send_email_internal(
                recipients=recipients,
                subject=subject,
                content=rendered_content.get("content", ""),
                reference_doctype=reference_doctype,
                reference_name=reference_name,
                create_communication=create_communication,
                notification_key=notification_key,
                **options,
            )

            if result.success:
                # Preserve "skipped" results (notification disabled, in cooldown,
                # opted out, delegated to Frappe Notification, etc.) — wrapping
                # them as a generic success would mask why no email went out.
                if isinstance(result.data, dict) and result.data.get("skipped"):
                    return result
                return OperationResult.ok(
                    {
                        "template": template_name,
                        # A Frappe Notification on another channel than Email carries no count.
                        "recipients_count": result.data.get("recipients_count", len(recipients))
                        if isinstance(result.data, dict)
                        else len(recipients),
                        "queued": result.data.get("queued", False)
                        if isinstance(result.data, dict)
                        else False,
                        "message": "Email queued successfully",
                    },
                    **result.metadata,
                )
            else:
                return OperationResult.fail(
                    result.error_message or "Email queueing failed",
                    errors=result.errors,
                    **result.metadata,
                )

        # A deadlock (1213) has rolled the whole transaction back and a lock timeout (1205) has
        # half-applied the unit of work: returning a failure result lets the caller carry on and
        # commit it (#2996). The maintainer ruled on #3659 (2026-12-02) that 1205 propagates too,
        # the uniform #3002 rule. Every `except Exception` on the send path below carries the
        # same clause.
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            handle_service_error(
                e,
                "EmailService",
                "Send templated email",
                {
                    "template": template_name,
                    "recipients_count": len(recipients) if isinstance(recipients, list) else 1,
                },
                raise_error=False,
            )
            return OperationResult.from_exception(e)

    def send_notification(
        self, notification_type: str, recipients: Union[str, List[str]], data: Dict[str, Any], **options
    ) -> OperationResult:
        """
        Send system notifications using predefined templates.

        .. deprecated:: 2.0
            This method uses hardcoded template mappings and will be removed in a future version.
            Use Frappe's native Notification DocType instead, which provides:
            - UI-configurable notifications without code changes
            - Document-triggered events (New, Save, Value Change, etc.)
            - Role-based and field-based recipient selection
            - Condition-based filtering

            See: Setup > Email > Notification in Frappe Desk

        Args:
            notification_type: Type of notification (approval, suspension, etc.)
            recipients: Email addresses
            data: Notification data
            **options: Additional options

        Returns:
            OperationResult with success status and details
        """
        warnings.warn(
            "EmailService.send_notification() is deprecated. "
            "Use Frappe's native Notification DocType for document-triggered notifications. "
            "Configure via Setup > Email > Notification in Frappe Desk.",
            DeprecationWarning,
            stacklevel=2,
        )
        try:
            # Map notification types to templates. Every value must be an Email Template a
            # fixture ships (#2019): suspension/termination mail is sent by
            # MemberStatusNotificationService, the SEPA/board entries had no caller.
            template_mapping = {
                "member_approval": "membership_application_approved",
                "chapter_membership_approval": "chapter_membership_approved",
                "member_rejection": "membership_application_rejected",
                "payment_failure": "Payment Failure Notification",
            }

            # Map notification types to notification keys for Verenigingen Email Configuration control
            key_mapping = {
                "member_approval": "member_application_approved",
                "chapter_membership_approval": "chapter_membership_approved",
                "member_rejection": "member_application_rejected",
                "payment_failure": "payment_failure",
            }

            template_name = template_mapping.get(notification_type)
            if not template_name:
                return OperationResult.fail(f"Unknown notification type: {notification_type}")

            # Get the notification key for configuration-based control
            notification_key = key_mapping.get(notification_type)

            return self.send_templated_email(
                template_name=template_name,
                recipients=recipients,
                context=data,
                notification_key=notification_key,
                **options,
            )

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            handle_service_error(
                e,
                "EmailService",
                "Send notification",
                {"notification_type": notification_type},
                raise_error=False,
            )
            return OperationResult.from_exception(e)

    def send_bulk_emails(
        self,
        email_batch: List[Dict[str, Any]],
        batch_size: int = 50,
        delay_between_batches: float = 1.0,
        **options,
    ) -> OperationResult:
        """
        Send multiple emails efficiently with rate limiting.

        Args:
            email_batch: List of email configurations
            batch_size: Number of emails per batch
            delay_between_batches: Seconds to wait between batches
            **options: Additional options

        Returns:
            OperationResult with batch results
        """
        try:
            import time

            # Check Verenigingen Email Configuration early - before processing any emails
            config_service = self._get_config_service()
            if config_service and not config_service.is_email_enabled():
                self.logger.info(
                    f"Email sending disabled via Verenigingen Email Configuration - skipping batch of {len(email_batch)} emails"
                )
                return OperationResult.ok(
                    {
                        "skipped": True,
                        "reason": "Email disabled in configuration",
                        "total_emails": len(email_batch),
                        "skipped_count": len(email_batch),
                    }
                )

            total_emails = len(email_batch)
            sent_count = 0
            failed_count = 0
            results = []

            # Process in batches
            for i in range(0, total_emails, batch_size):
                batch = email_batch[i : i + batch_size]

                for email_config in batch:
                    try:
                        result = self.send_templated_email(**email_config)
                        if result.success:
                            sent_count += 1
                        else:
                            failed_count += 1
                        results.append(result)

                    except NON_RESUMABLE_DB_ERRORS:
                        raise
                    except Exception as e:
                        failed_count += 1
                        results.append({"success": False, "errors": [str(e)], "email_config": email_config})

                # Rate limiting delay
                if i + batch_size < total_emails:
                    time.sleep(delay_between_batches)

            return OperationResult.ok(
                {
                    "total_emails": total_emails,
                    "sent_count": sent_count,
                    "failed_count": failed_count,
                    "success_rate": (sent_count / total_emails) * 100 if total_emails > 0 else 0,
                    "results": results,
                }
            )

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            handle_service_error(
                e,
                "EmailService",
                "Send bulk emails",
                {"batch_size": len(email_batch)},
                raise_error=False,
            )
            return OperationResult.from_exception(e)

    def send_simple_email(
        self,
        recipients: Union[str, List[str]],
        subject: str,
        message: str,
        reference_doctype: str = None,
        reference_name: str = None,
        notification_key: str = None,
        **options,
    ) -> OperationResult:
        """
        Send simple non-templated email for system notifications and alerts.

        Use this for:
        - System alerts and monitoring notifications
        - Error notifications
        - Administrative messages
        - Any email that doesn't require a template

        Args:
            recipients: Email address(es)
            subject: Email subject
            message: Email content (plain text or HTML)
            reference_doctype: Optional DocType reference for tracking
            reference_name: Optional document name for tracking
            notification_key: Optional key for Verenigingen Email Configuration lookup.
                             Enables per-notification settings and cooldown tracking.
            **options: Additional options (sender, cc, bcc, ...). ``delayed`` is not one of them: every
                       send is queued (#2336).

        Returns:
            OperationResult with success status and details
        """
        try:
            # Normalize recipients
            if isinstance(recipients, str):
                recipients = [recipients]

            return self._send_email_internal(
                recipients=recipients,
                subject=subject,
                content=message,
                reference_doctype=reference_doctype,
                reference_name=reference_name,
                notification_key=notification_key,
                **options,
            )

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            handle_service_error(
                e,
                "EmailService",
                "Send simple email",
                {
                    "subject": subject,
                    "recipient_count": len(recipients) if isinstance(recipients, list) else 1,
                },
                raise_error=False,
            )
            return OperationResult.from_exception(e)

    def _send_email_internal(
        self,
        recipients: List[str],
        subject: str,
        content: str,
        reference_doctype: str = None,
        reference_name: str = None,
        create_communication: bool = True,  # Deprecated - kept for backward compatibility
        notification_key: str = None,
        cooldown_scope: str = None,
        bypass_cooldown: bool = False,
        ignore_preferences: bool = False,
        **options,
    ) -> OperationResult:
        """
        Internal email sending using Frappe's Email Queue system.

        Uses Frappe's Email Queue system instead of direct sendmail() to prevent
        broken pipe errors from SMTP subprocess failures. Emails are queued and
        sent asynchronously via background workers.

        Note: Tracking is handled by Email Queue records, not Communication records.
        Use Email Queue reports for delivery status and audit trails.

        Args:
            notification_key: Optional key for Verenigingen Email Configuration lookup. If provided,
                             checks per-notification-type settings and cooldown.
            cooldown_scope: Optional. Narrows the per-recipient cooldown to this scope (e.g. a
                            chapter), so one recipient can get the same notification once per scope.
            bypass_cooldown: Optional. Skips ONLY the cooldown check, for an urgent send. The enable
                             switch and user opt-outs still apply. It does not record the cooldown
                             either, so it never uses up a rate-limited sender's slot.
            ignore_preferences: Optional. Mails a user who opted out of mail (``User.unsubscribed``) all the
                             same. Meant ONLY for a warning to staff that money is at stake, such as an
                             invoice left out of a SEPA file. The enable switch and a global Email
                             Unsubscribe still apply.

        An invalid address (also in cc or bcc) is left out and the rest is mailed; ``metadata
        ["invalid_recipients"]`` of the result names it. With no valid recipient left it is a failure (#4778).
        A key handed to a Frappe Notification is treated the same, for the recipients which that resolves (#4804).
        """
        try:
            # Check Verenigingen Email Configuration if available
            config_service = self._get_config_service()
            if config_service:
                # Check master email enable
                if not config_service.is_email_enabled():
                    self.logger.info("Email sending disabled via Verenigingen Email Configuration")
                    return OperationResult.ok({"skipped": True, "reason": "Email disabled in configuration"})

                # Check notification-specific settings if key provided
                if notification_key:
                    # Validate notification_key exists in registry
                    self._validate_notification_key(notification_key)

                    if not config_service.is_notification_enabled(notification_key):
                        self.logger.info(
                            f"Notification '{notification_key}' disabled in Verenigingen Email Configuration"
                        )
                        return OperationResult.ok(
                            {"skipped": True, "reason": f"Notification '{notification_key}' disabled"}
                        )

                    # Delegate to Frappe's native Notification when configured
                    frappe_notification = config_service.get_frappe_notification_for(notification_key)
                    if frappe_notification:
                        delegate_result = self._delegate_to_frappe_notification(
                            frappe_notification,
                            reference_doctype,
                            reference_name,
                            notification_key,
                        )
                        if delegate_result is not None:
                            return delegate_result
                        # delegate_result is None when we couldn't resolve a doc;
                        # fall through to direct sending so the email still goes out.

            if recipients is None:
                return OperationResult.fail(NO_RECIPIENTS_REASON)

            # Frappe refuses the whole mail when one address in it is invalid (#4778).
            recipients, invalid = self._split_invalid_addresses(recipients)
            recipients = [recipient for recipient in recipients if recipient]  # an empty entry is nobody
            recipient_lost = bool(invalid)  # an invalid copy does not make a skipped mail a failure
            for field in ("cc", "bcc"):
                if field in options:
                    options[field], invalid_copies = self._split_invalid_addresses(options[field])
                    invalid += invalid_copies
            left_out = {"invalid_recipients": invalid} if invalid else {}
            nobody_left = OperationResult.fail(NOBODY_LEFT_MESSAGE, **left_out)
            if invalid:
                self._log_invalid_addresses(invalid, notification_key, reference_doctype, reference_name)
                if recipient_lost and not recipients:
                    return nobody_left

            if config_service:
                if not recipients:
                    return OperationResult.ok({"skipped": True, "reason": NO_RECIPIENTS_REASON}, **left_out)

                if notification_key:
                    # Check cooldown for each recipient
                    recipients_to_send = []
                    for recipient in recipients:
                        if bypass_cooldown or config_service.check_cooldown(
                            notification_key, self._cooldown_id(recipient, cooldown_scope)
                        ):
                            recipients_to_send.append(recipient)
                        else:
                            self.logger.debug(f"Skipping {recipient} for '{notification_key}' - in cooldown")

                    if not recipients_to_send:
                        return OperationResult.ok(
                            {"skipped": True, "reason": "All recipients in cooldown"}, **left_out
                        )
                    if len(recipients_to_send) < len(recipients):
                        recipient_lost = False  # one had the mail already
                    recipients = recipients_to_send

                # Honor user-level opt-outs (Email Unsubscribe + User.unsubscribed)
                filtered = recipients
                if not ignore_preferences:
                    filtered = config_service.filter_recipients_by_preferences(
                        recipients,
                        reference_doctype=reference_doctype,
                        reference_name=reference_name,
                    )
                if len(filtered) != len(recipients):
                    skipped = set(recipients) - set(filtered)
                    self.logger.info(
                        f"Skipping {len(skipped)} recipient(s) due to user preferences: {sorted(skipped)}"
                    )
                if not filtered:
                    if recipient_lost:
                        return nobody_left
                    return OperationResult.ok(
                        {"skipped": True, "reason": "All recipients opted out via user preferences"},
                        **left_out,
                    )
                recipients = filtered

            # Input validation
            if not recipients:
                return OperationResult.fail(NO_RECIPIENTS_REASON)

            if not subject or not content:
                return OperationResult.fail("Subject and content are required")

            # Check if email account is configured
            has_account = self._has_active_email_account()
            if not has_account:
                self.logger.warning(
                    f"No active email account configured. Email not queued.\n"
                    f"Recipients: {recipients}\n"
                    f"Subject: {subject[:50]}..."
                )
                return OperationResult.fail(
                    "No active email account configured. Please configure an email account in Settings."
                )

            # EmailService ALWAYS queues (maintainer ruling on #2336): "delayed" is hardcoded True and is
            # deliberately not in supported_keys, so a caller's delayed=False is ignored. Do not pass it.
            # This queues the email for background processing by RQ workers
            email_args = {
                "recipients": recipients,
                "subject": subject,
                "message": content,
                "reference_doctype": reference_doctype,
                "reference_name": reference_name,
                "send_priority": 1,  # Normal priority
                "delayed": True,  # Queue for background sending (default)
            }

            # Add any additional options (but filter out unsupported ones)
            supported_keys = {
                "sender",
                "cc",
                "bcc",
                "reply_to",
                "attachments",
                "template",
                "args",
                "header",
                "with_container",
            }
            filtered_options = {k: v for k, v in options.items() if k in supported_keys}
            email_args.update(filtered_options)

            self._drop_unsubscribed(email_args)
            mailed = email_args["recipients"]
            if not mailed:  # a cc or bcc alone is not the mail the caller asked for
                if recipient_lost:
                    return nobody_left
                return OperationResult.ok({"skipped": True, "reason": UNSUBSCRIBED_REASON}, **left_out)

            # Queue the email via frappe.sendmail
            queued = frappe.sendmail(**email_args)

            # [] means no mail at all: an invalid sender or reply-to makes Frappe refuse it for everybody.
            # None does not: a job queues a mail to more than 100 recipients (#4752).
            if queued == []:
                return OperationResult.fail(
                    "Email not queued: the sender, reply-to or a recipient is an invalid address "
                    "(see the Error Log 'Invalid email address')",
                    **left_out,
                )

            # NOTE: We don't create Communication records for queued emails because:
            # 1. Frappe's Email Queue system creates its own "Email Queue" records with proper status tracking
            # 2. Communication records would stay "Queued" forever (no automatic status updates)
            # 3. Email Queue records provide better observability (retries, failures, etc.)
            # For audit trails, use Email Queue reports instead of Communication records.

            # sendmail returns no row for >100 recipients (a job queues those mails) (#4644)
            email_queue = queued.name if isinstance(queued, Document) else None

            # Record cooldown for sent emails
            # A bypassing send does not take the rate-limited sends' slot (#2003).
            if notification_key and not bypass_cooldown:
                self._record_cooldown(notification_key, mailed, cooldown_scope, email_queue)

            message = f"Email queued for {len(mailed)} recipient(s)"
            if invalid:
                message += f"; {len(invalid)} invalid address(es) left out"
            return OperationResult.ok(
                {
                    "queued": True,
                    "recipients_count": len(mailed),
                    "message": message,
                    "email_queue": email_queue,
                    "tracking": "Check Email Queue for delivery status",
                },
                **left_out,
            )

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            self.logger.error(
                f"Email queueing failed: {str(e)}\n"
                f"Recipients: {recipients}\n"
                f"Subject: {subject[:50] if subject else 'None'}..."
            )
            return OperationResult.fail(f"Failed to queue email: {str(e)}")

    @staticmethod
    def _split_invalid_addresses(addresses: Union[str, List[str], None]) -> Tuple[List[str], List[str]]:
        """``(usable, invalid)``. Invalid is what makes ``frappe.sendmail`` refuse the whole mail (#4778).

        An entry may hold several addresses, separated by commas or newlines; each is judged by itself.
        Empty entries and Administrator/Guest are Frappe's own to drop.
        """
        usable, invalid = [], []
        for entry in [addresses] if isinstance(addresses, str) else addresses or []:
            parts = [entry]
            if isinstance(entry, str) and re.search(r"[,\r\n]", entry):
                lines = re.split(r"[\r\n]+", entry)  # split_emails takes a newline for a space
                parts = [part for line in lines for part in split_emails(line)] or [entry]
            for address in parts:
                if (
                    not address
                    or address in frappe.STANDARD_USERS
                    # The validator skips an invalid part, so the entry must hold nothing but the one address.
                    or (validate_email_address(address) and len(getaddresses([address])) == 1)
                ):
                    usable.append(address)
                elif address not in invalid:
                    invalid.append(address)
        return usable, invalid

    @staticmethod
    def _log_invalid_addresses(
        invalid: List[str],
        notification_key: str = None,
        reference_doctype: str = None,
        reference_name: str = None,
    ) -> None:
        """One Error Log row for the addresses not reported yet for this notification in the last 24 hours.

        Not one per mail: the error rate alert counts these rows and is itself mailed through here, so an
        invalid address among its recipients would keep it going.
        """
        new = []
        for address in invalid:
            digest = hashlib.sha256(address.lower().encode()).hexdigest()[:12]
            if first_in_window(f"invalid_email_address:{notification_key or ''}:{digest}", 86400):
                new.append(address)
        if not new:
            return
        about = f"{reference_doctype} {reference_name}" if reference_doctype else "-"
        frappe.log_error(
            title=INVALID_ADDRESS_LOG_TITLE,
            message=f"Not an email address: {'; '.join(new)}\n"
            f"Notification: {notification_key or '-'}\nAbout: {about}\n\n"
            "Valid recipients still get the mail. Correct the address where it is stored: in Verenigingen Email "
            "Configuration (the Fixed Recipients of this notification, or an address list there), in the Frappe "
            "Notification linked to it there, in Verenigingen Settings or Verenigingen Payments Settings, or on the "
            "person's own record (Member, Volunteer, Chapter Board Member, Donor, User).\n"
            "Reported at most once a day per address and notification.",
            reference_doctype=reference_doctype,
            reference_name=reference_name,
        )

    @staticmethod
    def _drop_unsubscribed(email_args: Dict[str, Any]) -> None:
        """Take the addresses Frappe does not mail (unsubscribed, ``.invalid``) out of ``email_args``, and those
        of members who have died (#5051): every mail of this service passes here.

        ``frappe.sendmail`` drops them too, but only when the unsubscribe is spelled with the same capitals
        (#4779). The database matches any spelling; it also matches accents, hence the comparison here.
        """
        builder = QueueBuilder(
            **{key: email_args.get(key) for key in (*ADDRESS_FIELDS, "reference_doctype", "reference_name")}
        )
        unsubscribed = {address.lower() for address in builder.get_unsubscribed_user_emails()}
        everybody = [
            address for field in ADDRESS_FIELDS for address in email_args.get(field) or [] if address
        ]
        unsubscribed |= EmailService._of_the_deceased({extract_email_id(a).lower() for a in everybody})
        for field in ADDRESS_FIELDS:
            if field in email_args:
                email_args[field] = [
                    address
                    for address in email_args[field]
                    if address and extract_email_id(address).lower() not in unsubscribed
                ]

    @staticmethod
    def _of_the_deceased(addresses: set) -> set:
        """Which of these addresses belong to deceased members only (#5051).

        Not an address that a living member has too, nor the one of a colleague who filled in their own.
        """
        from verenigingen.services.termination.termination_utils import has_died

        wanted = ["in", list(addresses)]
        members = frappe.get_all(
            "Member", or_filters={"email": wanted, "user": wanted}, fields=["name", "email", "user"]
        )
        alive, died = set(), set()
        for member in members:
            own = {(address or "").lower() for address in (member.email, member.user)} & addresses
            (died if has_died(member.name) else alive).update(own)
        logins_of_members = {(member.user or "").lower() for member in members}
        colleagues = frappe.get_all(
            "User",
            filters={
                "name": ["in", list(died - logins_of_members)],
                "enabled": 1,
                "user_type": "System User",
            },
            pluck="name",
        )
        return died - alive - {name.lower() for name in colleagues}

    def _create_communication_record(
        self,
        recipients: List[str],
        subject: str,
        content: str,
        reference_doctype: str = None,
        reference_name: str = None,
        status: str = "Queued",
    ) -> Optional[str]:
        """
        Create Communication record for audit trail.

        Args:
            recipients: List of email addresses
            subject: Email subject
            content: Email content
            reference_doctype: Linked DocType
            reference_name: Linked document name
            status: Communication status ("Queued", "Sent", "Failed")
                    Default is "Queued" since emails are sent asynchronously

        Returns:
            Communication document name if created, None otherwise
        """
        try:
            communication_data = {
                "doctype": "Communication",
                "communication_type": "Communication",
                "communication_medium": "Email",
                "subject": subject,
                "content": content,
                "status": status,  # Use provided status (default "Queued")
                "recipients": "\n".join(recipients),
                "sent_or_received": "Sent",
                "sender": get_formatted_email(frappe.session.user),
            }

            if reference_doctype and reference_name:
                communication_data.update(
                    {"reference_doctype": reference_doctype, "reference_name": reference_name}
                )

            result = secure_document_operation(
                operation="insert",
                doc=frappe.get_doc(communication_data),
                justification="Email service communication record creation",
                required_permissions=["Communication:create"],
            )

            if result.success:
                return result.doc_name
            else:
                self.logger.warning(f"Failed to create communication record: {'; '.join(result.errors)}")
                return None

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            self.logger.error(f"Communication record creation failed: {str(e)}")
            return None

    def _get_config_service(self):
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
            # Configuration service not available - continue without it
            return None

    def _delegate_to_frappe_notification(
        self,
        notification_name: str,
        reference_doctype: Optional[str],
        reference_name: Optional[str],
        notification_key: str = None,
    ) -> Optional[OperationResult]:
        """Send via Frappe's native Notification system.

        Returns:
            - OperationResult.ok(...) with ``queued`` when the mail was queued, or as a skip
              when the Notification addresses nobody or only people who unsubscribed. For a
              Notification on another channel than Email it only means that nothing raised.
            - OperationResult.fail(...) when the Notification queued no mail for another reason.
            - None when delegation could not be attempted (e.g., no reference
              document provided). Callers should fall back to direct sending.

        A Frappe Notification is always evaluated against a document — without
        one we cannot resolve recipients via the Notification's own rules, so
        we signal "fall through" rather than skip the email entirely.
        """
        if not reference_doctype or not reference_name:
            self.logger.debug(
                f"Cannot delegate to Frappe Notification '{notification_name}' without "
                f"reference_doctype/reference_name; falling back to direct send."
            )
            return None

        try:
            doc = frappe.get_doc(reference_doctype, reference_name)
            # A subclass for this one object, on top of whatever controller the site uses.
            controller = type(
                "CheckedNotification", (CheckedMailNotification, get_controller("Notification")), {}
            )
            alert = controller("Notification", notification_name)
            alert.send(doc)
            delegated = {
                "delegated_to_frappe_notification": notification_name,
                "reference_doctype": reference_doctype,
                "reference_name": reference_name,
            }
            if alert.channel != "Email":
                return OperationResult.ok(delegated)
            return self._delegated_mail_result(
                delegated, alert.flags.mail or frappe._dict(to=[], invalid=[], rows=[]), notification_key
            )
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            self.logger.error(f"Frappe Notification delegation failed ({notification_name}): {str(e)}")
            return OperationResult.fail(f"Frappe Notification delegation failed: {str(e)}")

    def _delegated_mail_result(
        self, delegated: Dict[str, Any], mail: Dict[str, Any], notification_key: str = None
    ) -> OperationResult:
        """What became of the mail of a Frappe Notification; ``mail`` is ``CheckedMailNotification``'s record."""
        left_out = {"invalid_recipients": mail.invalid} if mail.invalid else {}
        if mail.invalid:
            self._log_invalid_addresses(
                mail.invalid, notification_key, delegated["reference_doctype"], delegated["reference_name"]
            )
        name = delegated["delegated_to_frappe_notification"]
        if mail.nobody:
            return OperationResult.ok(
                {**delegated, "skipped": True, "reason": f"Frappe Notification '{name}' has no recipients"}
            )
        if mail.dropped_all:
            if mail.recipient_lost:
                return OperationResult.fail(NOBODY_LEFT_MESSAGE, **left_out)
            return OperationResult.ok(
                {**delegated, "skipped": True, "reason": UNSUBSCRIBED_REASON}, **left_out
            )

        if mail.rows:
            queued_to = frappe.get_all(
                "Email Queue Recipient", filters={"parent": ["in", mail.rows]}, pluck="recipient"
            )
            count = len({a.strip() for a in mail.to} & {a.strip() for a in queued_to})
        elif mail.returned and len(mail.to) > 100:
            # No row yet: a job queues those mails after the commit (#4752).
            count = len(mail.to)
        else:
            return OperationResult.fail(
                f"Frappe Notification '{name}' queued no mail (see the Error Log)", **left_out
            )
        return OperationResult.ok({**delegated, "queued": True, "recipients_count": count}, **left_out)

    @staticmethod
    def _cooldown_id(recipient: str, scope: str = None) -> str:
        """The per-recipient cooldown identity: the address alone, or address + scope."""
        return f"{recipient}|{scope}" if scope else recipient

    def _record_cooldown(
        self,
        notification_key: str,
        recipients: List[str],
        cooldown_scope: str = None,
        email_queue: str = None,
    ) -> None:
        """Record send timestamp for cooldown tracking.

        Args:
            notification_key: The notification type key.
            recipients: List of recipients that were sent to.
            email_queue: The Email Queue row; if it is rolled back, so is the cooldown.
        """
        try:
            config_service = self._get_config_service()
            if config_service and notification_key:
                # Once per address: a duplicate would take the first's cooldown for an older one, and put
                # it back on a rollback (#4644). Lower case, like the cooldown key.
                for recipient in {r.lower(): r for r in recipients}.values():
                    config_service.record_send(
                        notification_key, self._cooldown_id(recipient, cooldown_scope), email_queue
                    )
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            self.logger.debug(f"Cooldown recording failed: {e}")

    def _validate_notification_key(self, notification_key: str) -> bool:
        """Validate that a notification_key exists in the registry.

        Logs a warning if the key is not found but does not raise an exception.
        The caller then drops the mail, because a key with no registry entry has no
        Verenigingen Email Configuration row and so counts as disabled (#1999).

        Args:
            notification_key: The notification type key to validate.

        Returns:
            True if key exists in registry, False otherwise.
        """
        try:
            from verenigingen.notification_registry import NOTIFICATION_KEYS

            if notification_key not in NOTIFICATION_KEYS:
                self.logger.warning(
                    f"notification_key '{notification_key}' not found in NOTIFICATION_KEYS registry. "
                    f"Add it to verenigingen/notification_registry.py. "
                    f"The email is skipped as disabled unless a configuration row for this key was added by hand."
                )
                return False
            return True
        except ImportError:
            # Registry module not available - skip validation
            return True

    def _get_template(self, template_name: str) -> Optional[Dict[str, Any]]:
        """Load email template with bounded caching."""
        # Check bounded cache first
        cached_template = self.template_cache.get(template_name)
        if cached_template:
            return cached_template

        try:
            if frappe.db.exists("Email Template", template_name):
                template_doc = frappe.get_doc("Email Template", template_name)
                template_data = {
                    "subject": template_doc.subject,
                    "content": template_doc.response_html if template_doc.use_html else template_doc.response,
                    "doc": template_doc,
                }
                # Store in bounded cache
                self.template_cache.set(template_name, template_data)
                return template_data
            return None

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            self.logger.error(f"Template loading failed for {template_name}: {str(e)}")
            return None

    def _render_template(self, template: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, str]:
        """Render template with context variables."""
        try:
            rendered_subject = frappe.render_template(template["subject"], context)
            rendered_content = frappe.render_template(template["content"], context)

            return {"subject": rendered_subject, "content": rendered_content}
        except Exception as e:
            self.logger.error(f"Template rendering failed: {str(e)}")
            raise e

    def _get_default_context(self) -> Dict[str, Any]:
        """Get default context variables for all emails.

        Includes organization info and brand settings for template styling.
        Brand colors are provided for inline style fallbacks in templates
        (CSS classes from email_brand.css are preferred when available).
        """
        try:
            settings = frappe.get_single("Verenigingen Settings")
            brand = frappe.get_single("Brand Settings")

            return {
                # Organization info
                "organization_name": get_association_name(settings),
                "contact_email": getattr(settings, "contact_email", ""),
                "website_url": getattr(settings, "website_url", ""),
                # Absolute site URL for links; templates read {{ base_url }} (#2020)
                "base_url": frappe.utils.get_url(),
                "current_date": get_datetime(),
                "current_year": get_datetime().year,
                # Brand assets for templates
                "brand_logo": getattr(brand, "logo", None),
                "brand_primary_color": getattr(brand, "primary_color", "#007bff"),
                "brand_secondary_color": getattr(brand, "secondary_color", "#6c757d"),
            }
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception:
            return {
                "organization_name": "",
                "base_url": frappe.utils.get_url(),
                "current_date": get_datetime(),
                "current_year": get_datetime().year,
            }

    def _load_email_settings(self) -> Dict[str, Any]:
        """Load email configuration settings."""
        try:
            settings = frappe.get_single("Verenigingen Settings")
            return {
                "organization_name": get_association_name(settings),
                "default_sender": getattr(settings, "default_email_sender", "noreply@verenigingen.org"),
                "contact_email": getattr(settings, "contact_email", ""),
            }
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception:
            return {
                "organization_name": "",
                "default_sender": "noreply@verenigingen.org",
            }

    def _has_active_email_account(self) -> bool:
        """Check if there's at least one active email account configured."""
        try:
            # Check for any enabled email accounts
            active_accounts = frappe.get_all(
                "Email Account", filters={"enable_outgoing": 1, "default_outgoing": 1}, limit=1
            )
            return len(active_accounts) > 0
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            self.logger.error(f"Error checking email accounts: {str(e)}")
            return False


# Singleton instance for easy access
_email_service_instance = None


def get_email_service() -> EmailService:
    """Get singleton EmailService instance."""
    global _email_service_instance
    if _email_service_instance is None:
        _email_service_instance = EmailService()
    return _email_service_instance


def invalidate_template_cache(template_name: str) -> None:
    """Evict a single template from the EmailService singleton's cache.

    The cache is in-process, so this only invalidates the current worker's copy;
    other workers' caches still expire via the TTL. That is acceptable because
    Email Templates change rarely, but it means an edit takes effect immediately
    only on the worker that performed it.
    """
    if _email_service_instance is not None:
        _email_service_instance.template_cache.evict(template_name)


def on_email_template_change(doc, method=None) -> None:
    """doc_event handler: invalidate the cached copy when an Email Template is
    saved or deleted, so edits/deletions are not masked by the process cache."""
    invalidate_template_cache(doc.name)
