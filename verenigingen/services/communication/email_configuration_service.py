"""
Verenigingen Email Configuration Service

Service layer for centralized email and notification configuration management.
Provides methods to check if emails are enabled, get notification configurations,
manage cooldowns, and determine recipients.

Usage:
    from verenigingen.services.communication.email_configuration_service import (
        get_email_configuration_service
    )

    config_service = get_email_configuration_service()

    # Check if emails are globally enabled
    if not config_service.is_email_enabled():
        return

    # Check specific notification type
    if config_service.should_send("chapter_assignment", recipient="user@example.com"):
        email_service.send_templated_email(...)
"""

import hashlib
import time
import weakref
from typing import Any, Dict, List, Optional
from weakref import WeakValueDictionary

import frappe
import redis
from frappe.utils import extract_email_id, get_datetime, now_datetime

from verenigingen.utils.constants import Roles
from verenigingen.utils.email_addresses import split_email_addresses
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

# KEYS[1] cooldown key; ARGV: our timestamp, the value we overwrote ("" if none), its remaining ms.
# Acts only while the key still holds OUR timestamp; the stored value is a pickle, hence the find.
_TAKE_BACK_COOLDOWN = """
local current = redis.call('get', KEYS[1])
if not current or not string.find(current, ARGV[1], 1, true) then return 0 end
if ARGV[2] ~= '' and tonumber(ARGV[3]) > 0 then
    redis.call('set', KEYS[1], ARGV[2], 'PX', ARGV[3])
else
    redis.call('del', KEYS[1])
end
return 1
"""


def _take_back_cooldown(cache, redis_key: bytes, sent_at: str, previous: bytes, previous_ttl_ms: int) -> None:
    try:
        cache.eval(_TAKE_BACK_COOLDOWN, 1, redis_key, sent_at, previous, previous_ttl_ms)
        getattr(frappe.local, "cache", {}).pop(redis_key, None)
    except Exception as e:
        frappe.logger().warning(f"Cooldown take-back failed for '{redis_key}': {e}")


class _OpenCooldown:
    """A cooldown whose mail is not committed yet; also its own ``after_commit`` callback (#4644).

    The Redis key is written at once, not after the commit: another worker, or a second send in this
    transaction, must already see it, or the member gets two mails. Redis does not roll back, so the key
    is taken back when the mail is. ``frappe.db.after_commit`` holds the only reference to this object:
    a commit that completes calls it, a full rollback discards it uncalled and the finalizer then acts.
    ``after_rollback`` cannot do this: ``commit()`` clears it BEFORE running the before_commit callbacks,
    any of which may fail first.

    Taking back leaves the key alone when it no longer holds our timestamp. Otherwise it puts back the
    value we read just before writing ours, with the expiry it had then, or deletes the key if there was none.

    Not covered. The mail is gone but the cooldown stays until it expires (mail late or missed):
    - one mail to more than 100 recipients (Frappe queues it from a job and returns no row);
    - a killed process, a lost database connection, a Redis that is down at the rollback, and possibly
      ``frappe.destroy()`` without a rollback;
    - two workers that both pass the check and both roll back, the first writer first: the second puts the
      first's cooldown back;
    - a mail sent from an after_commit callback: it counts as committed at once, although it is not;
    - a before_commit callback after our check fails, and the caller drops the mail but commits anyway
      (swallows a deadlock, or rolls back to a savepoint): the check does not run a second time;
    - ``frappe.connect()`` replaces the connection while a mail is open: the new one has no check queued;
    - for other workers only: a savepoint rollback, until this transaction ends or checks the key again.

    Not covered. The mail is committed but the cooldown is taken back (a second mail is possible):
    - the callbacks are discarded after COMMIT: an earlier after_commit callback rolls back, or the
      ``begin()`` that follows COMMIT fails;
    - another worker writes and commits between our read of the previous value and our write, and we roll
      back: we never saw its value.
    """

    def __init__(self, cache_key: str, sent_at: str, email_queue: str):
        cache = frappe.cache()
        redis_key = cache.make_key(cache_key)
        self.email_queue = email_queue
        self.checked_at_commit = False
        previous, previous_ttl_ms = cache.get(redis_key) or b"", cache.pttl(redis_key)
        self.take_back = weakref.finalize(
            self, _take_back_cooldown, cache, redis_key, sent_at, previous, previous_ttl_ms
        )
        self.take_back.atexit = False

    def __call__(self) -> None:
        self.take_back.detach()


class EmailConfigurationService:
    """Service for managing email configuration and notification settings."""

    # Cache timeout for configuration (5 minutes)
    CACHE_TIMEOUT = 300

    def __init__(self):
        """Initialize the service."""
        self._config_cache_key = "email_configuration:singleton"

    def _get_config(self) -> Optional[Any]:
        """Get the Verenigingen Email Configuration document, served from Frappe's document cache.

        A mail reads the configuration 2-3 times (suppression, enabled, user preferences), so this
        must not reload the Single and its notification_types child rows each time (#4258).
        ``frappe.get_cached_doc`` is invalidated by every Frappe writer (``doc.save``,
        ``db.set_single_value``, ``db.set_value``), and again after commit/rollback, so a read
        never sees a value older than a write in the same or a later request. A writer that
        bypasses the API (raw SQL, ``db.set_value`` on a child row) must call
        ``frappe.clear_document_cache`` itself.

        Returns a SHARED, read-only document for the request: do not mutate it (use ``db_set`` or
        ``save`` on a fresh ``frappe.get_doc``).

        A cache (Redis) failure falls back to an uncached read, so the master switch and Paused
        mode are still honoured; only a failure of the read itself yields None.

        Returns:
            Verenigingen Email Configuration document or None if not found.
        """
        try:
            try:
                return frappe.get_cached_doc("Verenigingen Email Configuration")
            except redis.exceptions.RedisError:
                return frappe.get_single("Verenigingen Email Configuration")
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception:
            # Also covers the DocType not existing yet (fresh install, pre-migrate)
            return None

    def is_email_enabled(self) -> bool:
        """Check if emails are globally enabled.

        Checks:
        1. Verenigingen Email Configuration exists
        2. Master email enabled flag
        3. Email mode (Active/Paused)
        4. Pause expiration

        Returns:
            True if emails should be sent, False if disabled.
        """
        config = self._get_config()
        if not config:
            # If no configuration exists, default to enabled
            return True

        return config.is_email_enabled()

    def is_notification_enabled(self, notification_key: str) -> bool:
        """Check if a specific notification type is enabled.

        Args:
            notification_key: Unique identifier for the notification type.

        Returns:
            True if the notification is enabled, False otherwise.
        """
        # First check global enable
        if not self.is_email_enabled():
            return False

        config = self._get_config()
        if not config:
            # If no configuration, default to enabled
            return True

        return config.is_notification_enabled(notification_key)

    def get_notification_config(self, notification_key: str) -> Dict[str, Any]:
        """Get configuration for a specific notification type.

        Args:
            notification_key: Unique identifier for the notification type.

        Returns:
            Dictionary with notification configuration:
            {
                "enabled": bool,
                "label": str,
                "category": str,
                "priority": str,
                "cooldown_minutes": int,
                "email_template": str,
                "frappe_notification": str,
                "recipient_policy": str,
                "fixed_recipients": str,
                "recipient_roles": str,
                "recipient_field": str,
                "description": str
            }
        """
        config = self._get_config()
        if not config:
            return {}

        # Resilience: a misconfigured/corrupted config (e.g. a missing
        # notification_types child table) must not break callers. Return an
        # empty config so the notification falls back to default behaviour.
        try:
            return config.get_notification_config(notification_key)
        except Exception as e:
            frappe.logger().warning(f"Failed to read notification config for '{notification_key}': {e}")
            return {}

    def check_cooldown(self, notification_key: str, recipient: str) -> bool:
        """Check if notification can be sent (not in cooldown).

        Uses Redis cache to track per-recipient, per-notification-type cooldowns.

        Args:
            notification_key: Unique identifier for the notification type.
            recipient: Email address of the recipient.

        Returns:
            True if notification can be sent (not in cooldown), False otherwise.
        """
        notification_config = self.get_notification_config(notification_key)
        cooldown_minutes = notification_config.get("cooldown_minutes", 0)

        if cooldown_minutes <= 0:
            # No cooldown configured
            return True

        cache_key = self._get_cooldown_cache_key(notification_key, recipient)
        self._drop_rolled_back_cooldowns(cache_key)
        # Resilience: a cache (Redis) outage must not block legitimate sends.
        # On any cache read error, allow the send (fail open).
        try:
            last_sent = frappe.cache().get_value(cache_key)
        except Exception as e:
            frappe.logger().warning(f"Cooldown cache read failed for '{cache_key}': {e}")
            return True

        if not last_sent:
            return True

        try:
            last_sent_time = float(last_sent)
            cooldown_seconds = cooldown_minutes * 60
            return (time.time() - last_sent_time) > cooldown_seconds
        except (ValueError, TypeError):
            return True

    def record_send(self, notification_key: str, recipient: str, email_queue: Optional[str] = None) -> None:
        """Record that a notification was sent for cooldown tracking.

        Args:
            notification_key: Unique identifier for the notification type.
            recipient: Email address of the recipient.
            email_queue: Name of the Email Queue row that holds the mail. When given, the cooldown is
                taken back if that row is rolled back (see ``_OpenCooldown``).
        """
        notification_config = self.get_notification_config(notification_key)
        cooldown_minutes = notification_config.get("cooldown_minutes", 60)
        cooldown_seconds = max(cooldown_minutes * 60, 60)  # Minimum 1 minute

        cache_key = self._get_cooldown_cache_key(notification_key, recipient)
        tie_to_mail = email_queue and cooldown_minutes > 0
        # Resilience: a cache (Redis) write failure must not break email
        # sending. Cooldown tracking is best-effort; log and continue.
        try:
            sent_at = str(time.time())
            open_cooldown = _OpenCooldown(cache_key, sent_at, email_queue) if tie_to_mail else None
            frappe.cache().set_value(cache_key, sent_at, expires_in_sec=cooldown_seconds)
        except Exception as e:
            frappe.logger().warning(f"Cooldown cache write failed for '{cache_key}': {e}")
            return

        if open_cooldown:
            open_cooldowns = self._open_cooldowns()
            # An unchecked one means the check is queued already on this connection: a rollback discards both together.
            if all(cooldown.checked_at_commit for cooldown in open_cooldowns.values()):
                frappe.db.before_commit.add(self._drop_rolled_back_cooldowns)
            open_cooldowns[cache_key] = open_cooldown
            frappe.db.after_commit.add(open_cooldown)

    @staticmethod
    def _open_cooldowns() -> "WeakValueDictionary[str, _OpenCooldown]":
        """The cooldowns of the mails queued in the open transaction, by cooldown cache key."""
        if not hasattr(frappe.local, "open_email_cooldowns"):
            frappe.local.open_email_cooldowns = WeakValueDictionary()
        return frappe.local.open_email_cooldowns

    def _drop_rolled_back_cooldowns(self, cache_key: Optional[str] = None) -> None:
        """Take back the open cooldowns (or only ``cache_key``) whose Email Queue row no longer exists.

        For what discards no callback: a savepoint rollback, and a 1213 that the caller swallowed. Before
        the commit, because a read in after_commit would pin the next transaction's snapshot.
        """
        open_cooldowns = self._open_cooldowns()
        if cache_key is None:
            rows = {k: c.email_queue for k, c in open_cooldowns.items() if not c.checked_at_commit}
        else:
            cooldown = open_cooldowns.get(cache_key)
            rows = {cache_key: cooldown.email_queue} if cooldown else {}
        if not rows:
            return
        try:
            still_queued = set(
                frappe.get_all("Email Queue", filters={"name": ["in", list(rows.values())]}, pluck="name")
            )
        except NON_RESUMABLE_DB_ERRORS:
            if cache_key is None:  # this commit fails; one after a swallowed error must check again
                frappe.db.before_commit.add(self._drop_rolled_back_cooldowns)
            raise
        except Exception:
            # Keep the cooldowns: a skipped mail is retried after the window, a double mail is not undone.
            frappe.log_error(title="Email cooldown check failed", message=frappe.get_traceback())
            still_queued = set(rows.values())
        for key, email_queue in rows.items():
            if email_queue not in still_queued:
                open_cooldowns.pop(key).take_back()
            elif cache_key is None:
                open_cooldowns[key].checked_at_commit = True

    def _get_cooldown_cache_key(self, notification_key: str, recipient: str) -> str:
        """Generate cache key for cooldown tracking.

        Args:
            notification_key: Notification type identifier.
            recipient: Email address (will be hashed for privacy).

        Returns:
            Cache key string.
        """
        recipient_hash = hashlib.sha256(recipient.lower().encode()).hexdigest()[:12]
        return f"email_cooldown:{notification_key}:{recipient_hash}"

    def should_send(
        self,
        notification_key: str,
        recipient: Optional[str] = None,
        check_cooldown: bool = True,
    ) -> bool:
        """Combined check for whether a notification should be sent.

        Args:
            notification_key: Unique identifier for the notification type.
            recipient: Email address for cooldown check (optional if check_cooldown=False).
            check_cooldown: Whether to check cooldown (default True).

        Returns:
            True if notification should be sent, False otherwise.
        """
        # Check suppression flags first (bulk imports, etc.)
        if self._is_suppressed():
            return False

        # Check global email enabled
        if not self.is_email_enabled():
            return False

        # Check notification type enabled
        if not self.is_notification_enabled(notification_key):
            return False

        # Check cooldown if recipient provided
        if check_cooldown and recipient:
            if not self.check_cooldown(notification_key, recipient):
                return False

        return True

    def get_frappe_notification_for(self, notification_key: str) -> Optional[str]:
        """Return the linked Frappe Notification name when delegation is enabled.

        When ``use_frappe_notifications`` is True on the configuration AND the
        notification type has a ``frappe_notification`` link configured, the
        email pipeline should hand off to Frappe's native Notification system
        instead of sending directly. This honors Frappe's own subscription,
        unsubscribe, and delivery rules.

        Args:
            notification_key: Notification type identifier.

        Returns:
            Notification document name to delegate to, or None to send directly.
        """
        config = self._get_config()
        if not config or not getattr(config, "use_frappe_notifications", False):
            return None

        notification_config = self.get_notification_config(notification_key)
        notification_name = notification_config.get("frappe_notification")
        if not notification_name:
            return None

        # Defensive: only delegate if the linked Notification still exists and is enabled
        try:
            enabled = frappe.db.get_value("Notification", notification_name, "enabled")
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception:
            return None

        if not enabled:
            return None

        return notification_name

    def filter_recipients_by_preferences(
        self,
        recipients: List[str],
        reference_doctype: Optional[str] = None,
        reference_name: Optional[str] = None,
    ) -> List[str]:
        """Filter out recipients that have opted out via user preferences.

        Honors three sources of opt-out when ``respect_user_preferences`` is True:

        1. Global Email Unsubscribe rows (``global_unsubscribe=1``)
        2. Reference-scoped Email Unsubscribe rows matching
           ``(reference_doctype, reference_name)`` when provided
        3. User-level ``unsubscribed=1`` flag on a User whose ``email`` matches

        Args:
            recipients: Candidate email addresses.
            reference_doctype: Optional DocType the email is about.
            reference_name: Optional document the email is about.

        Returns:
            List of recipients that have not opted out. Returns the input list
            unchanged when ``respect_user_preferences`` is disabled or no
            recipients are provided.
        """
        if not recipients:
            return recipients

        config = self._get_config()
        if not config or not getattr(config, "respect_user_preferences", False):
            return list(recipients)

        candidates = [r for r in recipients if r]
        if not candidates:
            return candidates
        # The database matches any spelling and returns the stored one, so compare in lower case below (#4779).
        addresses = [extract_email_id(r).lower() for r in candidates]

        # 1) Global unsubscribes
        unsubscribed = set(
            frappe.get_all(
                "Email Unsubscribe",
                filters={"email": ["in", addresses], "global_unsubscribe": 1},
                pluck="email",
            )
        )

        # 2) Reference-scoped unsubscribes
        if reference_doctype and reference_name:
            unsubscribed.update(
                frappe.get_all(
                    "Email Unsubscribe",
                    filters={
                        "email": ["in", addresses],
                        "reference_doctype": reference_doctype,
                        "reference_name": reference_name,
                    },
                    pluck="email",
                )
            )

        # 3) User-level unsubscribed flag
        unsubscribed_users = frappe.get_all(
            "User",
            filters={"email": ["in", addresses], "unsubscribed": 1},
            pluck="email",
        )
        unsubscribed.update(unsubscribed_users)

        if not unsubscribed:
            return candidates

        unsubscribed = {email.lower() for email in unsubscribed}
        return [r for r, address in zip(candidates, addresses) if address not in unsubscribed]

    def _is_suppressed(self) -> bool:
        """Check if notifications are suppressed by flags.

        Canonical suppression flags (set via context managers in notification_suppression.py):
        - suppress_notifications: Suppresses ALL notifications (set by suppress_all_notifications())
        - suppress_chapter_notifications: Suppresses chapter-related notifications only
          (set by suppress_chapter_notifications())

        Import-related flags (checked if suppress_during_imports is enabled):
        - in_import: Standard Frappe import flag
        - in_bulk_import: Bulk import operations
        - bulk_member_operations: Member bulk operations

        Returns:
            True if notifications should be suppressed.
        """
        config = self._get_config()
        suppress_during_imports = config.suppress_during_imports if config else True

        if suppress_during_imports:
            if getattr(frappe.flags, "in_import", False):
                return True
            if getattr(frappe.flags, "in_bulk_import", False):
                return True
            if getattr(frappe.flags, "bulk_member_operations", False):
                return True

        # Check explicit suppression flags (set by context managers)
        if getattr(frappe.flags, "suppress_notifications", False):
            return True

        return False

    def get_recipients_for_notification(
        self,
        notification_key: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        """Get recipients for a notification based on its configuration.

        Args:
            notification_key: Unique identifier for the notification type.
            context: Context dictionary containing document references for
                     Document-Field recipient policy.

        Returns:
            List of email addresses.
        """
        notification_config = self.get_notification_config(notification_key)
        if not notification_config:
            return self._get_fallback_recipients()

        policy = notification_config.get("recipient_policy", "Document-Field")

        if policy == "Fixed":
            return self._parse_email_list(notification_config.get("fixed_recipients", ""))

        elif policy == "Role-Based":
            # A present-but-empty Text field comes back as None, not "" (#1997). No roles resolves
            # to [] like Fixed/Custom with nothing configured; notify_administrators then falls
            # back to the admin roles, so the alert is not dropped.
            roles = notification_config.get("recipient_roles") or ""
            role_list = [r.strip() for r in roles.split(",") if r.strip()]
            return self._get_users_with_roles(role_list)

        elif policy == "Document-Field":
            field_path = notification_config.get("recipient_field", "")
            if field_path and context:
                return self._resolve_recipient_field(field_path, context)
            return []

        elif policy == "Custom":
            # Custom policy requires caller to handle recipients
            return []

        return self._get_fallback_recipients()

    def get_category_recipients(self, category: str) -> List[str]:
        """Get default recipients for a notification category.

        Args:
            category: Notification category (Admin, System, Payment, etc.)

        Returns:
            List of email addresses.
        """
        config = self._get_config()
        if not config:
            return self._get_fallback_recipients()

        return config.get_recipients_for_category(category)

    def _get_fallback_recipients(self) -> List[str]:
        """Get fallback recipients when no specific config exists."""
        config = self._get_config()
        fallback_role = Roles.SYSTEM_MANAGER
        if config and config.fallback_admin_role:
            fallback_role = config.fallback_admin_role

        return self._get_users_with_roles([fallback_role])

    def _parse_email_list(self, email_string: str) -> List[str]:
        """Parse a list of addresses, separated by commas or new lines."""
        return split_email_addresses(email_string)

    def _get_users_with_roles(self, roles: List[str]) -> List[str]:
        """Get email addresses of enabled users with specified roles.

        The Administrator user is never included: staff alerts never go to it (maintainer ruling
        2026-11-01, #1960). It is dropped by User NAME, not by email, so a staff user who shares
        Administrator's address is kept.
        """
        if not roles:
            return []

        # Get user names that have any of these roles
        users_with_roles = frappe.get_all(
            "Has Role",
            filters={"role": ["in", roles], "parenttype": "User"},
            pluck="parent",
        )

        if not users_with_roles:
            return []

        # Get emails for enabled users (deduplicated via set)
        return frappe.get_all(
            "User",
            filters={
                "enabled": 1,
                "name": ["in", [u for u in set(users_with_roles) if u != "Administrator"]],
            },
            pluck="email",
        )

    def _resolve_recipient_field(
        self,
        field_path: str,
        context: Dict[str, Any],
    ) -> List[str]:
        """Resolve recipient from document field path.

        Args:
            field_path: Dot-notation path (e.g., "member.email", "owner")
            context: Dictionary with document references

        Returns:
            List of email addresses.
        """
        parts = field_path.split(".")

        if len(parts) == 1:
            # Simple field like "owner" or "email"
            value = context.get(parts[0])
            if value and isinstance(value, str):
                return [value]
            return []

        elif len(parts) == 2:
            # Nested field like "member.email"
            doc_key, field_name = parts
            doc = context.get(doc_key)

            if doc is None:
                return []

            if hasattr(doc, field_name):
                value = getattr(doc, field_name)
                if value and isinstance(value, str):
                    return [value]

        return []

    def clear_cooldown(self, notification_key: str, recipient: str) -> None:
        """Clear cooldown for a specific notification and recipient.

        Useful for testing or manual override.

        Args:
            notification_key: Notification type identifier.
            recipient: Email address.
        """
        cache_key = self._get_cooldown_cache_key(notification_key, recipient)
        # Resilience: a cache (Redis) delete failure must not propagate.
        try:
            frappe.cache().delete_value(cache_key)
        except Exception as e:
            frappe.logger().warning(f"Cooldown cache delete failed for '{cache_key}': {e}")


# Singleton instance
_email_configuration_service = None


def get_email_configuration_service() -> EmailConfigurationService:
    """Get the singleton EmailConfigurationService instance.

    Returns:
        EmailConfigurationService instance.
    """
    global _email_configuration_service
    if _email_configuration_service is None:
        _email_configuration_service = EmailConfigurationService()
    return _email_configuration_service
