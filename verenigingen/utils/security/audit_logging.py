"""
Comprehensive Audit Logging System for Verenigingen SEPA Operations

This module provides structured logging, audit trails, and security event
monitoring for all SEPA operations with configurable retention and alerting.
"""

import json
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Union

import frappe
from frappe import _
from frappe.utils import add_days, add_to_date, now, today

from verenigingen.utils.constants import Roles

# Lazy import for email_service to avoid circular dependency
# from verenigingen.services.communication.email_service import get_email_service
from verenigingen.utils.error_handling import log_error
from verenigingen.utils.notification_helpers import resolve_admin_recipients
from verenigingen.utils.security.api_security_framework import high_security_api
from verenigingen.utils.security.client_ip import get_client_ip_or_none
from verenigingen.utils.security.types import AuditEventType, AuditSeverity, OperationType
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, rollback_to_savepoint
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout


def _only_the_audit_row_was_lost(open_writes: int) -> bool:
    """True if a deadlock on the audit row undid no work of the caller.

    ``open_writes`` is Frappe's count of writes since the last COMMIT. Frappe also sets it to 0 at a
    ROLLBACK TO SAVEPOINT, while earlier work is still open, so after one of those the count says nothing.
    """
    if open_writes:
        return False
    status = frappe.db.sql("SHOW SESSION STATUS LIKE 'Com_rollback_to_savepoint'")
    return int(status[0][1]) == 0


# Simple development-only decorator to avoid circular dependency
def _development_only(func):
    """Simple development-only wrapper for audit API endpoints"""
    if hasattr(func, "__name__"):
        func._is_development_only = True
    return func


# Export all public functions for proper module interface
__all__ = [
    "SEPAAuditLogger",
    "AuditEventType",
    "AuditSeverity",
    "get_audit_logger",
    "cleanup_old_audit_logs",
    "log_sepa_event",
    "log_security_event",
    "log_data_access",
    "log_sensitive_operation",  # Critical Security Fix: Export missing function
    "audit_log",
    "search_audit_logs",
    "get_audit_statistics",
    "weekly_security_health_check",
    "setup_audit_logging",
]


# Retention cleanup (#4691). The budget stays well under the 300 s timeout of the queue the daily job
# runs on, so a run normally ends by itself; a batch is what is lost when it is killed anyway.
CLEANUP_BATCH_SIZE = 50
CLEANUP_BUDGET_SECONDS = 240
_monotonic = time.monotonic  # replaced by a fake clock in tests


@dataclass
class _ExpiredLogBacklog:
    """The expired rows of one audit table and severity, and what this run did with them."""

    doctype: str
    severity: str
    cutoff_date: str
    filters: Dict[str, str]
    deleted: int = 0
    failed: int = 0
    error: Optional[str] = None
    finished: bool = False

    @property
    def complete(self) -> bool:
        return self.finished and not self.error


class SEPAAuditLogger:
    """
    Comprehensive audit logging system for SEPA operations and general API security events

    Provides structured logging with retention policies, alerting,
    and security event monitoring. Routes events to appropriate audit tables:
    - SEPA-specific events go to SEPA Audit Log
    - General API/security events go to API Audit Log
    """

    # The values API Audit Log.severity accepts. Derived from the enum so the two
    # cannot drift apart silently; both are info/warning/error/critical.
    _SEVERITY_VALUES = frozenset(level.value for level in AuditSeverity)

    # SEPA-specific event types that should go to SEPA Audit Log
    SEPA_EVENT_TYPES = {
        "sepa_batch_created",
        "sepa_batch_validated",
        "sepa_batch_processed",
        "sepa_batch_cancelled",
        "sepa_xml_generated",
        "sepa_invoice_loaded",
        "sepa_mandate_validated",
        "mandate_creation",
        "batch_generation",
        "bank_submission",
        "payment_processing",
        # Refusal/failure/read events of the SEPA batch UI endpoints (#3128). They were literals in
        # neither this set nor the API Audit Log Select, so the audit write was refused. SEPA Audit
        # Log.action is a free Data field and process_type falls back to "Batch Generation".
        "sepa_batch_creation_validation_failed",
        "sepa_batch_creation_duplicate_date",
        "sepa_batch_creation_invoice_validation_failed",
        "sepa_batch_creation_system_error",
        "sepa_invoice_validation_json_error",
        "sepa_validation_constraints_retrieved",
    }

    # User-input refusals of the SEPA batch UI (a bad date, a duplicate batch date, an invalid invoice
    # list). The refusal worked as designed, so these are recorded "Compliant" whatever their log
    # severity: "Exception" would raise the HIGH "Critical Security Events" dashboard alert
    # (security_monitoring_dashboard._get_active_security_alerts) for an ordinary user typo (#3128).
    # "Compliant" here means the validation control worked, NOT that a batch was created.
    SEPA_USER_REFUSAL_EVENT_TYPES = frozenset(
        {
            "sepa_batch_creation_validation_failed",
            "sepa_batch_creation_duplicate_date",
            "sepa_batch_creation_invoice_validation_failed",
        }
    )

    # Retention policies (days)
    RETENTION_POLICIES = {
        AuditSeverity.INFO: 30,
        AuditSeverity.WARNING: 90,
        AuditSeverity.ERROR: 365,
        AuditSeverity.CRITICAL: 2555,  # 7 years for critical events
    }

    # Alert thresholds
    ALERT_THRESHOLDS = {
        AuditEventType.CSRF_VALIDATION_FAILED: {"count": 5, "window_minutes": 15},
        AuditEventType.RATE_LIMIT_EXCEEDED: {"count": 10, "window_minutes": 60},
        AuditEventType.UNAUTHORIZED_ACCESS_ATTEMPT: {"count": 3, "window_minutes": 5},
        AuditEventType.FAILED_LOGIN_ATTEMPT: {"count": 5, "window_minutes": 30},
        AuditEventType.SUSPICIOUS_ACTIVITY: {"count": 1, "window_minutes": 1},
    }

    def __init__(self):
        """Initialize audit logger"""
        self.logger = frappe.logger("sepa_audit", allow_site=True, file_count=50)

    def _safe_get_request_header(self, header_name: str) -> str:
        """Safely get request header, handling cases where there's no request context"""
        try:
            return frappe.get_request_header(header_name) or ""
        except (RuntimeError, AttributeError):
            # No request context available (e.g., when using bench execute)
            return ""

    def _is_sepa_event(self, event_type: str) -> bool:
        """Determine if event should be stored in SEPA Audit Log"""
        return event_type in self.SEPA_EVENT_TYPES

    @classmethod
    def _normalise_severity(cls, severity) -> str:
        """Coerce a severity to one of the values the Select actually offers.

        log_event() advertises ``Union[AuditSeverity, str]`` but only ever converted the
        enum, so a caller passing the level as a string in any other case produced a
        value API Audit Log.severity rejects. Because the insert is wrapped in a broad
        ``except`` that logs and continues, the cost was a silently missing audit row
        while the caller saw success. Two other paths read this value expecting
        lowercase and quietly misbehave otherwise: _map_severity_for_sepa() falls
        through to "Pending Review" instead of the mapped status, and the escalation in
        _log_to_file() compares against "critical"/"error"/"warning" and so skips
        straight to info-level logging.

        Reads ``.value`` off anything that has one rather than isinstance-checking
        AuditSeverity, because a second AuditSeverity enum exists at
        verenigingen_payments.core.compliance.audit_trail and an isinstance check
        against this one does not recognise its members.

        An unrecognised value is recorded as "warning" rather than passed through: the
        audit row is the thing being protected, and discarding an event because its
        label was unfamiliar is the worse failure.
        """
        text = str(getattr(severity, "value", severity)).strip().lower()
        if text in cls._SEVERITY_VALUES:
            return text
        frappe.logger().warning(f"Unrecognised audit severity {severity!r}; recording the event as 'warning'")
        return "warning"

    def _map_severity_for_sepa(self, severity: str) -> str:
        """Map severity to SEPA Audit Log compliance_status options"""
        severity_mapping = {
            "info": "Compliant",
            "warning": "Exception",
            "error": "Failed",
            "critical": "Pending Review",
        }
        return severity_mapping.get(severity, "Pending Review")

    def _sepa_compliance_status(self, event_type: str, severity: str) -> str:
        if event_type in self.SEPA_USER_REFUSAL_EVENT_TYPES:
            return "Compliant"
        return self._map_severity_for_sepa(severity)

    def _map_event_to_sepa_process_type(self, event_type: str) -> str:
        """Map event type to SEPA Audit Log process_type options"""
        process_type_mapping = {
            "mandate_creation": "Mandate Creation",
            "sepa_mandate_validated": "Mandate Creation",
            "batch_generation": "Batch Generation",
            "sepa_batch_created": "Batch Generation",
            "sepa_batch_validated": "Batch Generation",
            "bank_submission": "Bank Submission",
            "sepa_xml_generated": "Bank Submission",
            "payment_processing": "Payment Processing",
            "sepa_batch_processed": "Payment Processing",
            "sepa_invoice_loaded": "Payment Processing",
            # #3128: explicit, so the batch UI's refusal/failure/read events are a deliberate choice
            "sepa_batch_creation_validation_failed": "Batch Generation",
            "sepa_batch_creation_duplicate_date": "Batch Generation",
            "sepa_batch_creation_invoice_validation_failed": "Batch Generation",
            "sepa_batch_creation_system_error": "Batch Generation",
            "sepa_invoice_validation_json_error": "Batch Generation",
            "sepa_validation_constraints_retrieved": "Batch Generation",
        }
        return process_type_mapping.get(event_type, "Batch Generation")

    def log_event(
        self,
        event_type: Union[AuditEventType, str],
        severity: Union[AuditSeverity, str] = AuditSeverity.INFO,
        user: str = None,
        ip_address: str = None,
        details: Dict[str, Any] = None,
        sensitive_data: bool = False,
        check_alerts: bool = True,
        include_session_id: bool = True,
    ) -> str:
        """
        Log an audit event

        Args:
            event_type: Type of event (AuditEventType enum or string)
            severity: Event severity (AuditSeverity enum or string)
            user: User email (defaults to current user)
            ip_address: IP address (defaults to current request IP)
            details: Additional event details
            sensitive_data: Whether event contains sensitive data
            check_alerts: Run threshold-alert checking after storing the event.
                The threshold-alert path itself logs a SUSPICIOUS_ACTIVITY
                meta-event; it passes check_alerts=False so that meta-event does
                not re-enter alert checking and recurse infinitely (the
                SUSPICIOUS_ACTIVITY threshold is count=1/window=1, which would
                otherwise self-trigger on every alert).
            include_session_id: Store the live session id with the event. An event that is kept for
                years and read by many people can leave it out.

        Returns:
            Event ID for tracking
        """
        # Convert enums to strings
        if isinstance(event_type, AuditEventType):
            event_type = event_type.value
        severity = self._normalise_severity(severity)

        # Get default values
        if not user:
            user = getattr(frappe.session, "user", "System")
        if not ip_address:
            ip_address = get_client_ip_or_none() or "unknown"

        # Generate unique event ID
        event_id = f"audit_{int(time.time() * 1000)}_{hash(f'{user}{event_type}{time.time()}') % 100000:05d}"

        # Build audit event
        audit_event = {
            "event_id": event_id,
            "timestamp": now(),
            "event_type": event_type,
            "severity": severity,
            "user": user,
            "ip_address": ip_address,
            "user_agent": self._safe_get_request_header("User-Agent") or "unknown",
            "referer": self._safe_get_request_header("Referer") or "",
            "session_id": getattr(frappe.session, "sid", "unknown") if include_session_id else "",
            "site": getattr(frappe.local, "site", "unknown"),
            "details": self._redact_sensitive_details(details or {}),
            "sensitive_data": sensitive_data,
        }

        # Add user context if available
        if user and user != "Guest":
            try:
                user_roles = frappe.get_roles(user)
                audit_event["user_roles"] = user_roles
            except frappe.DoesNotExistError:
                frappe.log_error(
                    message=f"User {user} does not exist while getting roles for audit logging",
                    title="Security Audit - User Not Found",
                    reference_doctype="User",
                    reference_name=user,
                )
                audit_event["user_roles"] = []
            except Exception as e:
                frappe.log_error(
                    message=f"Failed to get user roles for {user} during audit logging: {str(e)}",
                    title="Security Audit - Role Retrieval Failed",
                    reference_doctype="User",
                    reference_name=user,
                )
                audit_event["user_roles"] = []
                # Distinguish "role lookup failed" from "user has no roles" (#733).
                # In details because that is what both audit doctypes persist.
                audit_event["details"]["user_roles_error"] = str(e)

        open_writes = frappe.db.transaction_writes
        try:
            # Store in audit log table
            self._store_audit_event(audit_event)

            # Log to file system
            self._log_to_file(audit_event)

            # Check for alert conditions (skipped for alert meta-events to
            # prevent infinite recursion — see check_alerts docstring)
            if check_alerts:
                self._check_alert_conditions(audit_event)

            return event_id

        except frappe.QueryDeadlockError as e:
            if not _only_the_audit_row_was_lost(open_writes):
                raise
            # The caller's work is committed: an error would only invite a repeat of it (#4846)
            frappe.log_error(
                title="Audit Database Error",
                message=f"Audit event lost in a deadlock: {str(e)}\nEvent: {json.dumps(audit_event, default=str)}",
            )
            return f"failed_{int(time.time())}"
        except NON_RESUMABLE_DB_ERRORS:
            # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as e:  # swallow-ok: false-positive - truthy failed_<ts> id, not a falsy swallow
            reraise_if_job_timeout(e)
            # Fallback logging if audit system fails
            frappe.log_error(f"Audit logging failed for event {event_type}: {str(e)}", "Audit System Error")
            return f"failed_{int(time.time())}"

    # Substrings that mark a details key as carrying sensitive material that
    # must never be persisted in cleartext in the audit log.
    _SENSITIVE_KEY_SUBSTRINGS = (
        "iban",
        "bsn",
        "rsin",
        "password",
        "passwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "private_key",
        "signature",
        "cvv",
        "card_number",
    )

    @classmethod
    def _redact_sensitive_details(cls, details: Any, _depth: int = 0) -> Any:
        """Recursively mask values under sensitive-looking keys.

        Audit details can include validation/violation payloads echoing raw user
        input (e.g. an IBAN or token that failed a check). Masking by key name
        keeps the audit trail useful without persisting PII/secrets in
        cleartext. Depth-bounded to avoid pathological nesting; on hitting the
        limit we truncate rather than pass through, so a sensitive key buried
        below the limit can never bypass redaction (fail-safe).
        """
        if _depth > 6:
            return "***TRUNCATED:depth_limit***"
        if isinstance(details, dict):
            redacted = {}
            for key, value in details.items():
                key_l = str(key).lower()
                if any(sub in key_l for sub in cls._SENSITIVE_KEY_SUBSTRINGS):
                    redacted[key] = "***REDACTED***"
                else:
                    redacted[key] = cls._redact_sensitive_details(value, _depth + 1)
            return redacted
        if isinstance(details, (list, tuple)):
            return [cls._redact_sensitive_details(v, _depth + 1) for v in details]
        return details

    def _store_audit_event(self, audit_event: Dict[str, Any]):
        """Store audit event in appropriate database table"""
        try:
            event_type = audit_event["event_type"]

            if self._is_sepa_event(event_type):
                # Store SEPA-specific events in SEPA Audit Log
                self._store_sepa_audit_event(audit_event)
            else:
                # Store general API/security events in API Audit Log
                self._store_api_audit_event(audit_event)

        except frappe.QueryDeadlockError:
            # A 1213 undid the caller's work too, so the caller must not report success (#4846)
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            # If database storage fails, log to error log
            frappe.log_error(
                f"Failed to store audit event in database: {str(e)}\nEvent: {json.dumps(audit_event, default=str)}",
                "Audit Database Error",
            )

    def _store_sepa_audit_event(self, audit_event: Dict[str, Any]):
        """Store SEPA-specific audit event in SEPA Audit Log"""
        try:
            audit_doc = frappe.new_doc("SEPA Audit Log")
            audit_doc.update(
                {
                    "event_id": audit_event["event_id"],
                    "timestamp": audit_event["timestamp"],
                    "process_type": self._map_event_to_sepa_process_type(audit_event["event_type"]),
                    "action": audit_event["event_type"],
                    "compliance_status": self._sepa_compliance_status(
                        audit_event["event_type"], audit_event["severity"]
                    ),
                    "user": audit_event["user"],
                    "details": json.dumps(audit_event["details"], default=str),
                    "sensitive_data": audit_event["sensitive_data"],
                }
            )

            # Security: Audit log creation requires ignore_permissions.
            # Audit logs must be created regardless of user permissions to ensure
            # complete audit trail. The audit service itself enforces who can
            # trigger auditable events through the security decorator framework.
            audit_doc.insert(ignore_permissions=True)
            # Intentionally NO frappe.db.commit() here. log_event runs synchronously
            # inside the caller's operation; committing the shared transaction would
            # prematurely persist the caller's in-flight work and clear ALL of its
            # savepoints (this is exactly what broke MT940 import's per-batch
            # savepoint). Mirror Frappe core's own durable logger — frappe.log_error
            # inserts the Error Log without committing — and let the request-level
            # transaction persist this row. The file-system audit sink (_log_to_file)
            # records every event independently, so the trail survives even a caller
            # rollback that discards this DB row.

        except frappe.QueryDeadlockError:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            frappe.log_error(
                f"Failed to store SEPA audit event: {str(e)}\nEvent: {json.dumps(audit_event, default=str)}",
                "SEPA Audit Database Error",
            )

    def _store_api_audit_event(self, audit_event: Dict[str, Any]):
        """Store general API/security audit event in API Audit Log"""
        try:
            # Validate user exists before storing (user field is a Link to User)
            # If user doesn't exist, store None and put the email in details
            user_value = audit_event.get("user")
            if user_value and not frappe.db.exists("User", user_value):
                # User doesn't exist - store email in details and clear user field
                # This handles test environments with fake users gracefully
                if "details" not in audit_event or not isinstance(audit_event["details"], dict):
                    audit_event["details"] = {}
                audit_event["details"]["original_user_email"] = user_value
                user_value = None

            audit_doc = frappe.new_doc("API Audit Log")
            audit_doc.update(
                {
                    "event_id": audit_event["event_id"],
                    "timestamp": audit_event["timestamp"],
                    "event_type": audit_event["event_type"],
                    "severity": audit_event["severity"],
                    "user": user_value,
                    "ip_address": audit_event["ip_address"],
                    "user_agent": audit_event["user_agent"],
                    "session_id": audit_event["session_id"],
                    "referer": audit_event["referer"],
                    "details": json.dumps(audit_event["details"], default=str),
                    "sensitive_data": audit_event["sensitive_data"],
                }
            )

            # Security: Audit log creation requires ignore_permissions.
            # API audit logs capture security events and must be recorded
            # regardless of user permissions to maintain compliance trail.
            audit_doc.insert(ignore_permissions=True)
            # Intentionally NO frappe.db.commit() here. log_event runs synchronously
            # inside the caller's operation; committing the shared transaction would
            # prematurely persist the caller's in-flight work and clear ALL of its
            # savepoints (this is exactly what broke MT940 import's per-batch
            # savepoint). Mirror Frappe core's own durable logger — frappe.log_error
            # inserts the Error Log without committing — and let the request-level
            # transaction persist this row. The file-system audit sink (_log_to_file)
            # records every event independently, so the trail survives even a caller
            # rollback that discards this DB row.

        except frappe.QueryDeadlockError:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            frappe.log_error(
                f"Failed to store API audit event: {str(e)}\nEvent: {json.dumps(audit_event, default=str)}",
                "API Audit Database Error",
            )

    def _log_to_file(self, audit_event: Dict[str, Any]):
        """Log audit event to file system"""
        try:
            # Format log message
            log_message = (
                f"AUDIT: {audit_event['event_type']} | {audit_event['user']} | {audit_event['ip_address']}"
            )

            # Add details if not sensitive
            if not audit_event["sensitive_data"] and audit_event["details"]:
                details_str = json.dumps(audit_event["details"], default=str)[:200]
                log_message += f" | {details_str}"

            # Log based on severity
            if audit_event["severity"] == "critical":
                self.logger.critical(log_message, extra=audit_event)
            elif audit_event["severity"] == "error":
                self.logger.error(log_message, extra=audit_event)
            elif audit_event["severity"] == "warning":
                self.logger.warning(log_message, extra=audit_event)
            else:
                self.logger.info(log_message, extra=audit_event)

        except Exception as e:
            # Even file logging failed - use frappe's error log as last resort
            frappe.log_error(
                f"File audit logging failed: {str(e)}\nEvent: {json.dumps(audit_event, default=str)}",
                "Audit File Error",
            )

    def _check_alert_conditions(self, audit_event: Dict[str, Any]):
        """Check if event triggers alert conditions"""
        try:
            event_type = audit_event["event_type"]

            # Check if this event type has alert thresholds
            if event_type not in [et.value for et in AuditEventType]:
                return

            event_enum = AuditEventType(event_type)
            if event_enum not in self.ALERT_THRESHOLDS:
                return

            threshold_config = self.ALERT_THRESHOLDS[event_enum]

            # Count recent events of this type
            recent_events = self._count_recent_events(event_type, threshold_config["window_minutes"])

            # Check if threshold exceeded
            if recent_events >= threshold_config["count"]:
                self._trigger_security_alert(event_type, recent_events, threshold_config)

        except NON_RESUMABLE_DB_ERRORS:
            # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as e:
            frappe.log_error(f"Alert checking failed: {str(e)}", "Audit Alert Error")

    def _count_recent_events(self, event_type: str, window_minutes: int) -> int:
        """Count recent events of specific type from both audit tables"""
        try:
            # NOTE: frappe.utils.add_days(date, days) takes only those two args.
            # The previous add_days(now(), hours=0, minutes=-window) raised
            # TypeError, which the bare except below swallowed -> this method
            # always returned 0, silently disabling ALL security alert thresholds.
            cutoff_time = add_to_date(now(), minutes=-window_minutes)
            total_count = 0

            if self._is_sepa_event(event_type):
                # Count from SEPA Audit Log using action field
                count = frappe.db.count(
                    "SEPA Audit Log", filters={"action": event_type, "timestamp": [">", cutoff_time]}
                )
                total_count += count
            else:
                # Count from API Audit Log using event_type field
                count = frappe.db.count(
                    "API Audit Log", filters={"event_type": event_type, "timestamp": [">", cutoff_time]}
                )
                total_count += count

            return total_count

        except Exception:
            return 0

    def _trigger_security_alert(self, event_type: str, count: int, threshold: Dict[str, Any]):
        """Trigger security alert"""
        try:
            # Create security alert
            alert_message = _(
                "Security Alert: {0} events of type '{1}' in {2} minutes (threshold: {3})"
            ).format(count, event_type, threshold["window_minutes"], threshold["count"])

            # Log critical alert. check_alerts=False: this SUSPICIOUS_ACTIVITY
            # meta-event must not re-enter alert checking, or it would recurse
            # infinitely (SUSPICIOUS_ACTIVITY threshold is count=1/window=1).
            self.log_event(
                AuditEventType.SUSPICIOUS_ACTIVITY,
                AuditSeverity.CRITICAL,
                details={
                    "alert_type": "threshold_exceeded",
                    "triggered_event_type": event_type,
                    "event_count": count,
                    "threshold": threshold,
                    "alert_message": alert_message,
                },
                check_alerts=False,
            )

            # Send notification to administrators
            self._send_security_notification(alert_message, event_type, count)

        except NON_RESUMABLE_DB_ERRORS:
            # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as e:
            frappe.log_error(f"Security alert failed: {str(e)}", "Security Alert Error")

    def _send_security_notification(self, message: str, event_type: str, count: int):
        """Send security notification to administrators"""
        try:
            # Lazy import to avoid circular dependency
            from verenigingen.services.communication.email_service import get_email_service

            # Get users with security roles via direct query (avoids loading all users)
            # The key's own recipients first, then enabled admin-role holders; never Administrator (#2095).
            admin_emails = resolve_admin_recipients(
                notification_key="audit_alert",
                default_roles=list(Roles.ADMIN_PAIR),
                exclude_users=("Administrator",),
                key_first=True,
            )

            if admin_emails:
                # Send email notification
                email_service = get_email_service()
                email_service.send_simple_email(
                    recipients=admin_emails,
                    subject=f"Security Alert: {event_type}",
                    message=f"""
                    <h3>Security Alert Triggered</h3>
                    <p><strong>Event Type:</strong> {event_type}</p>
                    <p><strong>Count:</strong> {count}</p>
                    <p><strong>Message:</strong> {message}</p>
                    <p><strong>Time:</strong> {now()}</p>
                    <p><strong>Site:</strong> {frappe.local.site}</p>

                    <p>Please review the audit logs for more details.</p>
                    """,
                    now=True,
                    notification_key="audit_alert",
                    # Per event type: the key's per-recipient cooldown would otherwise let one event
                    # type's alert silence every other type's for an hour (#2310).
                    cooldown_scope=event_type,
                )

        except NON_RESUMABLE_DB_ERRORS:
            # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as e:
            frappe.log_error(f"Security notification failed: {str(e)}", "Security Notification Error")

    def search_audit_logs(
        self,
        event_types: List[str] = None,
        users: List[str] = None,
        start_date: str = None,
        end_date: str = None,
        severity: str = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """
        Search audit logs with filters from both SEPA and API audit tables

        Args:
            event_types: List of event types to filter
            users: List of users to filter
            start_date: Start date for search
            end_date: End date for search
            severity: Severity level to filter
            limit: Maximum number of results

        Returns:
            List of audit log entries from both tables
        """
        try:
            all_logs = []

            # Separate SEPA and API event types
            sepa_event_types = []
            api_event_types = []

            if event_types:
                for event_type in event_types:
                    if self._is_sepa_event(event_type):
                        sepa_event_types.append(event_type)
                    else:
                        api_event_types.append(event_type)
            else:
                # If no specific event types, search both tables
                sepa_event_types = None
                api_event_types = None

            # Search SEPA Audit Log
            if sepa_event_types or event_types is None:
                sepa_logs = self._search_sepa_audit_logs(
                    sepa_event_types, users, start_date, end_date, severity, limit // 2
                )
                all_logs.extend(sepa_logs)

            # Search API Audit Log
            if api_event_types or event_types is None:
                api_logs = self._search_api_audit_logs(
                    api_event_types, users, start_date, end_date, severity, limit // 2
                )
                all_logs.extend(api_logs)

            # Sort by timestamp and limit results
            all_logs.sort(key=lambda x: x["timestamp"], reverse=True)
            return all_logs[:limit]

        except Exception as e:
            log_error(e, context={"filters": locals()}, module="verenigingen.utils.security.audit_logging")
            return []

    def _search_sepa_audit_logs(self, event_types, users, start_date, end_date, severity, limit):
        """Search SEPA Audit Log table"""
        try:
            filters = {}

            if event_types:
                filters["action"] = ["in", event_types]
            if users:
                filters["user"] = ["in", users]
            if start_date:
                filters["timestamp"] = [">=", start_date]
            if end_date:
                if "timestamp" in filters:
                    filters["timestamp"] = ["between", [filters["timestamp"][1], end_date]]
                else:
                    filters["timestamp"] = ["<=", end_date]
            if severity:
                filters["compliance_status"] = self._map_severity_for_sepa(severity)

            logs = frappe.get_all(
                "SEPA Audit Log",
                filters=filters,
                fields=[
                    "event_id",
                    "timestamp",
                    "process_type",
                    "action",
                    "user",
                    "compliance_status",
                    "details",
                    "sensitive_data",
                ],
                order_by="timestamp desc",
                limit=limit,
            )

            # Normalize field names and parse details
            for log in logs:
                log["event_type"] = log["action"]  # Normalize field name
                log["severity"] = self._unmap_severity_from_sepa(log["compliance_status"])
                try:
                    log["details"] = json.loads(log["details"]) if log["details"] else {}
                except (json.JSONDecodeError, TypeError, ValueError):
                    log["details"] = {}
                log["source_table"] = "SEPA Audit Log"

            return logs

        except Exception as e:
            frappe.log_error(f"Failed to search SEPA audit logs: {str(e)}", "SEPA Audit Search Error")
            return []

    def _search_api_audit_logs(self, event_types, users, start_date, end_date, severity, limit):
        """Search API Audit Log table"""
        try:
            filters = {}

            if event_types:
                filters["event_type"] = ["in", event_types]
            if users:
                filters["user"] = ["in", users]
            if start_date:
                filters["timestamp"] = [">=", start_date]
            if end_date:
                if "timestamp" in filters:
                    filters["timestamp"] = ["between", [filters["timestamp"][1], end_date]]
                else:
                    filters["timestamp"] = ["<=", end_date]
            if severity:
                filters["severity"] = severity

            logs = frappe.get_all(
                "API Audit Log",
                filters=filters,
                fields=[
                    "event_id",
                    "timestamp",
                    "event_type",
                    "severity",
                    "user",
                    "ip_address",
                    "user_agent",
                    "details",
                    "sensitive_data",
                ],
                order_by="timestamp desc",
                limit=limit,
            )

            # Parse details and add source table
            for log in logs:
                try:
                    log["details"] = json.loads(log["details"]) if log["details"] else {}
                except (json.JSONDecodeError, TypeError, ValueError):
                    log["details"] = {}
                log["source_table"] = "API Audit Log"

            return logs

        except Exception as e:
            frappe.log_error(f"Failed to search API audit logs: {str(e)}", "API Audit Search Error")
            return []

    def _unmap_severity_from_sepa(self, compliance_status: str) -> str:
        """Reverse map SEPA compliance_status to severity"""
        reverse_mapping = {
            "Compliant": "info",
            "Exception": "warning",
            "Failed": "error",
            "Pending Review": "critical",
        }
        return reverse_mapping.get(compliance_status, "info")

    def cleanup_old_logs(self):
        """Delete the audit rows that are past their retention period, in committed batches (#4691).

        The backlogs take turns, one batch each, so a large INFO backlog cannot starve the severities
        after it. Whatever does not fit in the budget is left for the next run. A job timeout, a
        1213 or a 1205 propagates; the batches committed before it stay deleted and are still recorded.
        """
        backlogs = self._expired_log_backlogs()
        pending = deque(backlogs)
        deadline = _monotonic() + CLEANUP_BUDGET_SECONDS
        try:
            while pending and _monotonic() < deadline:
                backlog = pending.popleft()
                self._delete_batch_or_give_up(backlog)
                if not backlog.finished:
                    pending.append(backlog)
        finally:
            # Only an interrupted batch is still uncommitted here.
            frappe.db.rollback()
            self._record_cleanup(backlogs)
            frappe.db.commit()

    def _expired_log_backlogs(self) -> List[_ExpiredLogBacklog]:
        backlogs = []
        for severity, retention_days in self.RETENTION_POLICIES.items():
            level, cutoff = severity.value, add_days(today(), -retention_days)
            status = self._map_severity_for_sepa(level)
            backlogs.append(
                _ExpiredLogBacklog("SEPA Audit Log", level, cutoff, {"compliance_status": status})
            )
            backlogs.append(_ExpiredLogBacklog("API Audit Log", level, cutoff, {"severity": level}))
        return backlogs

    def _delete_batch_or_give_up(self, backlog: _ExpiredLogBacklog):
        """Delete one batch; an unexpected error ends this backlog's run, not the other backlogs'."""
        try:
            self._delete_batch(backlog)
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            frappe.db.rollback()
            backlog.error = backlog.error or frappe.get_traceback()
            backlog.finished = True

    def _delete_batch(self, backlog: _ExpiredLogBacklog):
        """Delete and commit the oldest CLEANUP_BATCH_SIZE expired rows of one backlog."""
        names = frappe.get_all(
            backlog.doctype,
            filters={**backlog.filters, "timestamp": ["<", backlog.cutoff_date]},
            pluck="name",
            order_by="timestamp asc, name asc",
            # Rows that failed earlier in this run are still there, and are the oldest ones left.
            offset=backlog.failed,
            limit=CLEANUP_BATCH_SIZE,
        )
        deleted = sum(self._delete_expired_log(backlog, name) for name in names)
        frappe.db.commit()
        backlog.deleted += deleted
        backlog.finished = len(names) < CLEANUP_BATCH_SIZE

    def _delete_expired_log(self, backlog: _ExpiredLogBacklog, name: str) -> bool:
        """Delete one row whole or not at all; a row that fails is counted, and the others go on."""
        savepoint = "audit_log_cleanup"
        frappe.db.savepoint(savepoint)
        try:
            # Security: Audit log cleanup is a system maintenance operation.
            # Only logs past retention period are deleted. Cleanup is triggered
            # by scheduled job, not user action. Preserves compliance requirements.
            # delete_doc and not a bulk DELETE: it keeps a Deleted Document of every audit row
            # and runs the on_trash guard of SEPA Audit Log.
            return frappe.delete_doc(backlog.doctype, name, ignore_permissions=True) is not False
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            rollback_to_savepoint(savepoint)
            backlog.failed += 1
            backlog.error = backlog.error or f"{name}\n{frappe.get_traceback()}"
            return False

    def _record_cleanup(self, backlogs: List[_ExpiredLogBacklog]):
        """One audit event per severity that had something to do, one Error Log per failing backlog."""
        for sepa, api in zip(backlogs[::2], backlogs[1::2]):
            complete = sepa.complete and api.complete
            if sepa.deleted or api.deleted or not complete:
                self.log_event(
                    "configuration_change",
                    AuditSeverity.INFO,
                    details={
                        "operation": "audit_log_cleanup",
                        "severity": api.severity,
                        "sepa_deleted_count": sepa.deleted,
                        "api_deleted_count": api.deleted,
                        "total_deleted": sepa.deleted + api.deleted,
                        "failed_count": sepa.failed + api.failed,
                        "complete": complete,
                        "cutoff_date": str(api.cutoff_date),
                    },
                )

        for backlog in backlogs:
            if backlog.error:
                frappe.log_error(
                    title=f"{backlog.doctype} cleanup failed",
                    message=f"Severity {backlog.severity}: {backlog.deleted} expired rows deleted, "
                    f"{backlog.failed} could not be deleted. First error:\n{backlog.error}",
                )


# Global audit logger instance
_audit_logger = None


def get_audit_logger() -> SEPAAuditLogger:
    """Get global audit logger instance"""
    global _audit_logger
    if _audit_logger is None:
        _audit_logger = SEPAAuditLogger()
    return _audit_logger


# Standalone functions for hooks and scheduled tasks
def cleanup_old_audit_logs():
    """Wrapper function for scheduled cleanup of old audit logs"""
    return get_audit_logger().cleanup_old_logs()


# Convenience functions for common audit events
def log_sepa_event(event_type: str, details: Dict[str, Any] = None, severity: str = "info"):
    """Log SEPA-specific audit event"""
    logger = get_audit_logger()
    return logger.log_event(event_type, severity, details=details)


def log_security_event(event_type: str, details: Dict[str, Any] = None, severity: str = "warning"):
    """Log security-related audit event"""
    logger = get_audit_logger()
    return logger.log_event(event_type, severity, details=details)


def log_data_access(resource: str, action: str, details: Dict[str, Any] = None):
    """Log data access event"""
    logger = get_audit_logger()
    return logger.log_event(
        AuditEventType.SENSITIVE_DATA_ACCESS,
        AuditSeverity.INFO,
        details={"resource": resource, "action": action, **(details or {})},
        sensitive_data=True,
    )


def log_sensitive_operation(
    operation: str, resource: str, details: Dict[str, Any] = None, severity: str = "warning"
):
    """
    Log sensitive operations for security compliance

    Args:
        operation: Type of sensitive operation (e.g., 'data_export', 'batch_creation', 'payment_processing')
        resource: Resource being accessed (e.g., 'member_data', 'financial_data', 'sepa_batch')
        details: Additional operation details
        severity: Severity level (info, warning, error, critical)

    Returns:
        Event ID for tracking
    """
    logger = get_audit_logger()

    # Map SEPA operations to event types that actually exist in
    # SEPAAuditLogger.SEPA_EVENT_TYPES (so they route to the SEPA Audit Log and
    # have process_type mappings). The previous ``f"sepa_{operation}"`` produced
    # names in NEITHER SEPA_EVENT_TYPES nor the API Audit Log Select options
    # (e.g. "sepa_batch_creation", and the double-prefixed
    # "sepa_sepa_xml_generation"), so EVERY SEPA sensitive-operation audit was
    # silently rejected and dropped (only an Error Log remained).
    sepa_operation_event_types = {
        "batch_creation": "sepa_batch_created",
        "batch_processing": "sepa_batch_processed",
        "sepa_xml_generation": "sepa_xml_generated",
        "mandate_validation": "sepa_mandate_validated",
        "payment_processing": "payment_processing",
        "bank_submission": "bank_submission",
    }

    if operation in sepa_operation_event_types:
        event_type = sepa_operation_event_types[operation]
    else:
        event_type = AuditEventType.SENSITIVE_DATA_ACCESS

    return logger.log_event(
        event_type,
        severity,
        details={
            "operation": operation,
            "resource": resource,
            "operation_timestamp": frappe.utils.now(),
            "user_ip": (get_client_ip_or_none() or "unknown"),
            **(details or {}),
        },
        sensitive_data=True,
    )


# Decorator for automatic audit logging
def audit_log(event_type: str, severity: str = "info", capture_args: bool = False):
    """
    Decorator to automatically log function calls

    Usage:
        @audit_log("sepa_batch_created", "info", capture_args=True)
        def create_sepa_batch(**kwargs):
            # Function implementation
    """

    def decorator(func):
        from functools import wraps

        @wraps(func)
        def wrapper(*args, **kwargs):
            start_time = time.time()
            logger = get_audit_logger()

            # Prepare audit details
            details = {"function": func.__name__, "module": func.__module__, "start_time": start_time}

            # Capture arguments if requested (be careful with sensitive data)
            if capture_args:
                details["args_count"] = len(args)
                details["kwargs_keys"] = list(kwargs.keys())
                # Don't capture actual values to avoid logging sensitive data

            try:
                result = func(*args, **kwargs)

                # Log successful execution
                execution_time = time.time() - start_time
                details.update({"status": "success", "execution_time_ms": round(execution_time * 1000, 2)})

                logger.log_event(event_type, severity, details=details)

                return result

            except Exception as e:
                # Log failed execution
                execution_time = time.time() - start_time
                details.update(
                    {
                        "status": "error",
                        "error_type": type(e).__name__,
                        "error_message": str(e),
                        "execution_time_ms": round(execution_time * 1000, 2),
                    }
                )

                logger.log_event(event_type, "error", details=details)

                # Re-raise the exception
                raise

        return wrapper

    return decorator


# API endpoints for audit log management
@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
@_development_only
def search_audit_logs(**filters):
    """
    API endpoint to search audit logs

    Returns:
        List of audit log entries
    """
    # Require admin permission
    if Roles.SYSTEM_MANAGER not in frappe.get_roles():
        frappe.throw(_("Only System Managers can access audit logs"), frappe.PermissionError)

    try:
        logger = get_audit_logger()
        logs = logger.search_audit_logs(**filters)

        return {"success": True, "logs": logs, "count": len(logs)}

    except Exception as e:
        log_error(e, context={"filters": filters}, module="verenigingen.utils.security.audit_logging")

        return {"success": False, "error": _("Failed to search audit logs"), "message": str(e)}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
@_development_only
def get_audit_statistics(days: int = 7):
    """
    Get audit log statistics from both SEPA and API audit tables

    Args:
        days: Number of days to analyze

    Returns:
        Dictionary with statistics
    """
    # Require admin permission
    if Roles.SYSTEM_MANAGER not in frappe.get_roles():
        frappe.throw(_("Only System Managers can access audit statistics"), frappe.PermissionError)

    try:
        start_date = add_days(today(), -days)

        # Get event type counts from both tables
        sepa_event_counts = frappe.db.sql(
            """
            SELECT action as event_type, COUNT(*) as count, 'SEPA' as source
            FROM `tabSEPA Audit Log`
            WHERE timestamp >= %s
            GROUP BY action
        """,
            [start_date],
            as_dict=True,
        )

        api_event_counts = frappe.db.sql(
            """
            SELECT event_type, COUNT(*) as count, 'API' as source
            FROM `tabAPI Audit Log`
            WHERE timestamp >= %s
            GROUP BY event_type
        """,
            [start_date],
            as_dict=True,
        )

        # Combine and sort event counts
        all_event_counts = sepa_event_counts + api_event_counts
        all_event_counts.sort(key=lambda x: x["count"], reverse=True)

        # Get severity counts (normalize SEPA compliance_status to severity)
        sepa_severity_counts = frappe.db.sql(
            """
            SELECT
                CASE compliance_status
                    WHEN 'Compliant' THEN 'info'
                    WHEN 'Exception' THEN 'warning'
                    WHEN 'Failed' THEN 'error'
                    WHEN 'Pending Review' THEN 'critical'
                    ELSE 'info'
                END as severity,
                COUNT(*) as count,
                'SEPA' as source
            FROM `tabSEPA Audit Log`
            WHERE timestamp >= %s
            GROUP BY compliance_status
        """,
            [start_date],
            as_dict=True,
        )

        api_severity_counts = frappe.db.sql(
            """
            SELECT severity, COUNT(*) as count, 'API' as source
            FROM `tabAPI Audit Log`
            WHERE timestamp >= %s
            GROUP BY severity
        """,
            [start_date],
            as_dict=True,
        )

        # Combine severity counts
        all_severity_counts = sepa_severity_counts + api_severity_counts

        # Get user activity from both tables
        sepa_user_activity = frappe.db.sql(
            """
            SELECT user, COUNT(*) as count, 'SEPA' as source
            FROM `tabSEPA Audit Log`
            WHERE timestamp >= %s AND user != 'System'
            GROUP BY user
        """,
            [start_date],
            as_dict=True,
        )

        api_user_activity = frappe.db.sql(
            """
            SELECT user, COUNT(*) as count, 'API' as source
            FROM `tabAPI Audit Log`
            WHERE timestamp >= %s AND user != 'System'
            GROUP BY user
        """,
            [start_date],
            as_dict=True,
        )

        # Combine and aggregate user activity
        user_activity_dict = {}
        for activity in sepa_user_activity + api_user_activity:
            user = activity["user"]
            if user not in user_activity_dict:
                user_activity_dict[user] = {"user": user, "count": 0}
            user_activity_dict[user]["count"] += activity["count"]

        user_activity = sorted(user_activity_dict.values(), key=lambda x: x["count"], reverse=True)[:10]

        # Get daily activity from both tables
        sepa_daily_activity = frappe.db.sql(
            """
            SELECT DATE(timestamp) as date, COUNT(*) as sepa_count
            FROM `tabSEPA Audit Log`
            WHERE timestamp >= %s
            GROUP BY DATE(timestamp)
        """,
            [start_date],
            as_dict=True,
        )

        api_daily_activity = frappe.db.sql(
            """
            SELECT DATE(timestamp) as date, COUNT(*) as api_count
            FROM `tabAPI Audit Log`
            WHERE timestamp >= %s
            GROUP BY DATE(timestamp)
        """,
            [start_date],
            as_dict=True,
        )

        # Combine daily activity
        daily_activity_dict = {}
        for activity in sepa_daily_activity:
            date = activity["date"]
            daily_activity_dict[date] = {
                "date": date,
                "sepa_count": activity["sepa_count"],
                "api_count": 0,
                "total_count": activity["sepa_count"],
            }

        for activity in api_daily_activity:
            date = activity["date"]
            if date not in daily_activity_dict:
                daily_activity_dict[date] = {
                    "date": date,
                    "sepa_count": 0,
                    "api_count": activity["api_count"],
                    "total_count": activity["api_count"],
                }
            else:
                daily_activity_dict[date]["api_count"] = activity["api_count"]
                daily_activity_dict[date]["total_count"] += activity["api_count"]

        daily_activity = sorted(daily_activity_dict.values(), key=lambda x: x["date"])

        return {
            "success": True,
            "period_days": days,
            "event_types": all_event_counts,
            "severity_levels": all_severity_counts,
            "user_activity": user_activity,
            "daily_activity": daily_activity,
            "table_summary": {
                "sepa_events": len(sepa_event_counts),
                "api_events": len(api_event_counts),
                "total_events": len(all_event_counts),
            },
        }

    except Exception as e:
        log_error(e, context={"days": days}, module="verenigingen.utils.security.audit_logging")

        return {"success": False, "error": _("Failed to get audit statistics"), "message": str(e)}


def weekly_security_health_check():
    """Weekly security system health check - called by scheduler"""
    try:
        log_security_event(
            event_type="other",
            details={
                "check_type": "weekly_health_check",
                "system_status": "operational",
                "timestamp": frappe.utils.now_datetime().isoformat(),
            },
            severity="info",
        )
    except Exception as e:
        frappe.log_error(f"Error in weekly security health check: {str(e)}", "Security Health Check")


def setup_audit_logging():
    """
    Setup audit logging during app initialization
    """
    # Initialize global audit logger
    global _audit_logger
    _audit_logger = SEPAAuditLogger()

    # Log setup completion
    _audit_logger.log_event(
        "audit_system_initialized",
        AuditSeverity.INFO,
        details={
            "retention_policies": {k.value: v for k, v in _audit_logger.RETENTION_POLICIES.items()},
            "alert_thresholds": {k.value: v for k, v in _audit_logger.ALERT_THRESHOLDS.items()},
        },
    )
