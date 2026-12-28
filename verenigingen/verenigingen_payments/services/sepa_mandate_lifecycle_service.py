"""
SEPA Mandate Lifecycle Service

This service handles SEPA mandate lifecycle management and status transitions.
Extracted from SEPA Mandate controller for better separation of concerns.

Phase 3 enhancements:
- Full member integration via sepa_mandate_member_integration_service
- Cache invalidation for lifecycle manager
- Operational metrics for monitoring mandate status changes
"""

import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from threading import Lock
from typing import Any, Dict, List, Optional

import frappe
from frappe import _
from frappe.utils import getdate, today

from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import OperationType, critical_api, standard_api
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.utils.mandate_candidates import mandate_past_end_date

# =============================================================================
# Operational Metrics
# =============================================================================


@dataclass
class MandateMetrics:
    """Operational metrics for SEPA mandate lifecycle operations"""

    status_transitions: Dict[str, int] = field(default_factory=lambda: defaultdict(int))
    expired_use_count: int = 0
    fnal_issued_count: int = 0
    activation_count: int = 0
    cancellation_count: int = 0
    errors: List[Dict[str, Any]] = field(default_factory=list)
    last_reset: float = field(default_factory=time.time)


class SEPAMandateMetricsCollector:
    """
    Collects and reports operational metrics for SEPA mandate lifecycle.

    Tracks:
    - Status transition counts
    - EXPIRED_USE occurrences (audit finding - high numbers indicate problems)
    - FNAL issuance (audit finding - indicates mandate terminations)
    - Error rates and types
    """

    _instance = None
    _lock = Lock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialize()
        return cls._instance

    def _initialize(self):
        """Initialize the metrics collector"""
        self.metrics = MandateMetrics()
        self._metrics_lock = Lock()

    def record_status_transition(self, old_status: str, new_status: str) -> None:
        """Record a status transition for monitoring"""
        with self._metrics_lock:
            transition_key = f"{old_status or 'None'}->{new_status}"
            self.metrics.status_transitions[transition_key] += 1

            # Track specific transitions of interest
            if new_status == "Active":
                self.metrics.activation_count += 1
            elif new_status == "Cancelled":
                self.metrics.cancellation_count += 1

    def record_expired_use(self, mandate_id: str, reason: str) -> None:
        """
        Record an EXPIRED_USE occurrence.

        High numbers indicate potential issues with mandate management:
        - Too many mandates expiring due to non-use
        - FNAL being sent incorrectly
        - Renewal processes not working
        """
        with self._metrics_lock:
            self.metrics.expired_use_count += 1

            # Log for monitoring (will trigger alerts at threshold)
            if self.metrics.expired_use_count % 10 == 0:
                frappe.logger().warning(
                    f"SEPA Mandate EXPIRED_USE threshold: {self.metrics.expired_use_count} "
                    f"occurrences since {datetime.fromtimestamp(self.metrics.last_reset)}"
                )

    def record_fnal_issued(self, mandate_id: str) -> None:
        """
        Record when FNAL sequence type is issued.

        FNAL terminates a mandate - tracking helps detect:
        - Unexpected terminations
        - Patterns requiring investigation
        """
        with self._metrics_lock:
            self.metrics.fnal_issued_count += 1

    def record_error(self, operation: str, error: str, mandate_id: str = None) -> None:
        """Record an error for operational monitoring"""
        with self._metrics_lock:
            self.metrics.errors.append(
                {
                    "timestamp": time.time(),
                    "operation": operation,
                    "error": error[:200],  # Truncate for storage
                    "mandate_id": mandate_id,
                }
            )
            # Keep only last 100 errors
            if len(self.metrics.errors) > 100:
                self.metrics.errors = self.metrics.errors[-100:]

    def _build_metrics_summary(self) -> Dict[str, Any]:
        """Build a metrics summary snapshot.

        The caller MUST already hold ``self._metrics_lock``. This helper exists so
        both ``get_metrics_summary`` (which takes the lock) and ``reset_metrics``
        (which already holds it) can produce the summary without re-acquiring the
        non-reentrant lock — re-acquiring it within the same thread would deadlock.
        """
        return {
            "status_transitions": dict(self.metrics.status_transitions),
            "expired_use_count": self.metrics.expired_use_count,
            "fnal_issued_count": self.metrics.fnal_issued_count,
            "activation_count": self.metrics.activation_count,
            "cancellation_count": self.metrics.cancellation_count,
            "recent_errors": self.metrics.errors[-10:],
            "error_count": len(self.metrics.errors),
            "metrics_since": datetime.fromtimestamp(self.metrics.last_reset).isoformat(),
        }

    def get_metrics_summary(self) -> Dict[str, Any]:
        """Get current metrics summary for monitoring/alerting"""
        with self._metrics_lock:
            return self._build_metrics_summary()

    def reset_metrics(self) -> Dict[str, Any]:
        """Reset metrics and return final summary"""
        with self._metrics_lock:
            # Build the snapshot while holding the lock; do NOT call
            # get_metrics_summary() here, it would re-acquire the same
            # non-reentrant Lock and deadlock.
            summary = self._build_metrics_summary()
            self.metrics = MandateMetrics()
            return summary

    def check_thresholds(self) -> List[Dict[str, Any]]:
        """
        Check metrics against alert thresholds.

        Returns list of alerts that should be triggered.
        """
        alerts = []
        with self._metrics_lock:
            # Alert if too many EXPIRED_USE (indicates mandate management issues)
            if self.metrics.expired_use_count > 50:
                alerts.append(
                    {
                        "type": "high_expired_use",
                        "severity": "warning",
                        "count": self.metrics.expired_use_count,
                        "message": f"High EXPIRED_USE count: {self.metrics.expired_use_count}. "
                        "Check mandate renewal processes.",
                    }
                )

            # Alert if too many errors
            if len(self.metrics.errors) > 20:
                alerts.append(
                    {
                        "type": "high_error_rate",
                        "severity": "error",
                        "count": len(self.metrics.errors),
                        "message": f"High error rate in mandate lifecycle: {len(self.metrics.errors)} errors.",
                    }
                )

            # Alert if cancellations > activations (unusual pattern)
            if (
                self.metrics.cancellation_count > self.metrics.activation_count
                and self.metrics.cancellation_count > 10
            ):
                alerts.append(
                    {
                        "type": "high_cancellation_rate",
                        "severity": "warning",
                        "cancellations": self.metrics.cancellation_count,
                        "activations": self.metrics.activation_count,
                        "message": "More cancellations than activations - investigate trends.",
                    }
                )

        return alerts


# Singleton metrics collector
def get_mandate_metrics_collector() -> SEPAMandateMetricsCollector:
    """Get the singleton metrics collector instance"""
    return SEPAMandateMetricsCollector()


class SEPAMandateLifecycleService:
    """Service for SEPA mandate lifecycle management and status transitions"""

    def __init__(self):
        pass

    def set_status_based_on_dates(self, mandate_doc) -> str:
        """
        Set mandate status based on validity dates and current date.

        Date-derived status changes (e.g. expiry -> Expired) are EXEMPT from the
        transition map (maintainer ruling 2026-11-24, #3179): the map is enforced
        only on the status a user or caller requests (see
        ``SEPAMandate.validate_status_transition``); what this method derives from
        the dates always applies.

        Args:
            mandate_doc: SEPA Mandate document

        Returns:
            Calculated status based on dates
        """
        try:
            current_date = getdate()

            # If no dates are set, keep current status or default to Draft
            if not mandate_doc.sign_date and not mandate_doc.expiry_date:
                return mandate_doc.status or "Draft"

            # A future sign date keeps the mandate where it is (Draft by default).
            # Pending is not a SEPA Mandate status option (ruling 2026-11-24).
            if mandate_doc.sign_date and getdate(mandate_doc.sign_date) > current_date:
                return mandate_doc.status or "Draft"

            # An explicit Cancelled is final: do not re-derive Expired over it (#3266)
            if mandate_doc.status == "Cancelled":
                return "Cancelled"

            # Check if mandate has expired
            if mandate_doc.expiry_date and getdate(mandate_doc.expiry_date) < current_date:
                return "Expired"

            # If we're within the valid period, only auto-activate if status is currently None/empty
            # Preserve explicitly set statuses like Draft, Suspended, etc.
            if not mandate_doc.status:
                return "Active"

            # For terminal states, don't change them
            if mandate_doc.status in ["Cancelled", "Expired"]:
                return mandate_doc.status

            # For other statuses (Draft, Suspended, etc.), preserve them
            # unless they need to be auto-expired
            return mandate_doc.status

        except Exception as e:
            frappe.log_error(
                title="SEPA Mandate Lifecycle", message=f"Error in set_status_based_on_dates: {str(e)}"
            )
            return mandate_doc.status or "Draft"

    def sync_status_and_active_flag(self, mandate_doc) -> None:
        """
        Synchronize status and is_active flag for consistency.

        Args:
            mandate_doc: SEPA Mandate document
        """
        try:
            # Ensure is_active flag matches status
            if mandate_doc.status == "Active":
                mandate_doc.is_active = 1
            else:
                mandate_doc.is_active = 0

        except Exception as e:
            frappe.log_error(
                title="SEPA Mandate Lifecycle", message=f"Error in sync_status_and_active_flag: {str(e)}"
            )

    def handle_status_transition(self, mandate_doc, old_status: Optional[str] = None) -> Dict[str, any]:
        """
        Handle status transitions with business rule validation.

        Args:
            mandate_doc: SEPA Mandate document
            old_status: Previous status for transition validation

        Returns:
            Dictionary with transition results
        """
        transition_result = {"success": True, "warnings": [], "errors": [], "notifications_sent": []}
        metrics = get_mandate_metrics_collector()

        try:
            new_status = mandate_doc.status

            # Validate transition is allowed. A passed end date makes a Draft or Suspended mandate Expired
            # too: what the dates decide is exempt from the map (#3179), here as in the save itself (#4927).
            by_end_date = (
                new_status == "Expired"
                and old_status in ("Draft", "Suspended")
                and mandate_past_end_date(mandate_doc.expiry_date)
            )
            if (
                old_status
                and not by_end_date
                and not self._is_valid_status_transition(old_status, new_status)
            ):
                transition_result["errors"].append(
                    _("Invalid status transition from {0} to {1}").format(old_status, new_status)
                )
                transition_result["success"] = False
                metrics.record_error(
                    "status_transition",
                    f"Invalid transition: {old_status} -> {new_status}",
                    mandate_doc.mandate_id,
                )
                return transition_result

            # Record the status transition for monitoring
            metrics.record_status_transition(old_status, new_status)

            # Handle specific status transitions
            if new_status == "Active":
                self._handle_activation(mandate_doc, transition_result)
            elif new_status == "Cancelled":
                self._handle_cancellation(mandate_doc, transition_result)
            elif new_status == "Expired":
                self._handle_expiration(mandate_doc, transition_result)

            # Sync flags
            self.sync_status_and_active_flag(mandate_doc)

            return transition_result

        except NON_RESUMABLE_DB_ERRORS:
            # 1213 rolled the transaction back, 1205 left it half-applied: report-and-continue
            # would let the caller claim success (#2869, rule from #2700).
            raise
        except Exception as e:
            frappe.log_error(
                title="SEPA Mandate Lifecycle", message=f"Error in handle_status_transition: {str(e)}"
            )
            transition_result["errors"].append(f"Status transition error: {str(e)}")
            transition_result["success"] = False
            metrics.record_error("status_transition", str(e), mandate_doc.mandate_id)
            return transition_result

    def process_mandate_cancellation(self, mandate_doc, reason: str = None) -> Dict[str, any]:
        """
        Process mandate cancellation with proper workflow.

        Args:
            mandate_doc: SEPA Mandate document
            reason: Optional cancellation reason

        Returns:
            Dictionary with cancellation results
        """
        cancellation_result = {"success": True, "warnings": [], "errors": [], "notifications_sent": []}

        try:
            # Validate cancellation is allowed. Expired -> Cancelled is the one allowed exit
            # from Expired (maintainer ruling 2026-11-25, #3266), so only Cancelled is a no-op.
            if mandate_doc.status == "Cancelled":
                cancellation_result["warnings"].append(
                    _("Mandate is already {0}").format(mandate_doc.status.lower())
                )
                return cancellation_result

            # Set cancellation fields
            mandate_doc.status = "Cancelled"
            mandate_doc.is_active = 0
            mandate_doc.cancelled_date = today()
            if reason:
                mandate_doc.cancellation_reason = reason

            # Handle member integration
            sync_failed = self._record_member_sync_errors(
                cancellation_result, self._update_member_mandate_status(mandate_doc, "Cancelled")
            )

            # Send notifications if configured
            try:
                from verenigingen.verenigingen_payments.utils.sepa_notifications import (
                    SEPAMandateNotificationManager,
                )

                notification_manager = SEPAMandateNotificationManager()
                notification_manager.send_mandate_cancelled_notification(mandate_doc, reason)
                cancellation_result["notifications_sent"].append("status_change")
            except NON_RESUMABLE_DB_ERRORS:
                # 1213 rolled the transaction back, 1205 left it half-applied: report-and-continue
                # would let the caller claim success (#2869, rule from #2700).
                raise
            except Exception as e:
                cancellation_result["warnings"].append(f"Failed to send notification: {str(e)}")

            if not sync_failed:
                cancellation_result["warnings"].append(_("Mandate cancelled successfully"))
            return cancellation_result

        except NON_RESUMABLE_DB_ERRORS:
            # 1213 rolled the transaction back, 1205 left it half-applied: report-and-continue
            # would let the caller claim success (#2869, rule from #2700).
            raise
        except Exception as e:
            frappe.log_error(
                title="SEPA Mandate Lifecycle", message=f"Error in process_mandate_cancellation: {str(e)}"
            )
            cancellation_result["errors"].append(f"Cancellation error: {str(e)}")
            cancellation_result["success"] = False
            return cancellation_result

    def _is_valid_status_transition(self, old_status: str, new_status: str) -> bool:
        """
        Validate if status transition is allowed.

        Args:
            old_status: Current status
            new_status: Target status

        Returns:
            True if transition is valid
        """
        # Define valid status transitions
        valid_transitions = {
            "Draft": ["Active", "Cancelled"],
            "Active": ["Suspended", "Cancelled", "Expired"],
            # Maintainer ruling 2026-11-24 (#3138): Draft cannot be suspended
            "Suspended": ["Active", "Cancelled"],
            "Cancelled": [],  # Terminal state
            "Expired": ["Cancelled"],  # Can only be cancelled after expiration
        }

        allowed_statuses = valid_transitions.get(old_status, [])
        return new_status in allowed_statuses

    def _handle_activation(self, mandate_doc, result: Dict) -> None:
        """Handle mandate activation workflow"""
        try:
            # Ensure required fields are present. Report ALL missing requirements
            # in one pass (rather than failing on the first) so the caller sees
            # the complete list of what must be supplied before activation.
            if not mandate_doc.mandate_id:
                result["errors"].append(_("Mandate ID is required for activation"))
                result["success"] = False

            if not mandate_doc.iban:
                result["errors"].append(_("IBAN is required for activation"))
                result["success"] = False

            if not result["success"]:
                return

            # Update member integration
            if self._record_member_sync_errors(
                result, self._update_member_mandate_status(mandate_doc, "Active")
            ):
                return

            result["warnings"].append(_("Mandate activated successfully"))

        except NON_RESUMABLE_DB_ERRORS:
            # 1213 rolled the transaction back, 1205 left it half-applied: report-and-continue
            # would let the caller claim success (#2869, rule from #2700).
            raise
        except Exception as e:
            result["errors"].append(f"Activation error: {str(e)}")
            result["success"] = False

    def _handle_cancellation(self, mandate_doc, result: Dict) -> None:
        """Handle mandate cancellation workflow"""
        try:
            # Set cancellation date if not already set
            if not mandate_doc.cancelled_date:
                mandate_doc.cancelled_date = today()

            # Update member integration
            if self._record_member_sync_errors(
                result, self._update_member_mandate_status(mandate_doc, "Cancelled")
            ):
                return

            result["warnings"].append(_("Mandate cancelled successfully"))

        except NON_RESUMABLE_DB_ERRORS:
            # 1213 rolled the transaction back, 1205 left it half-applied: report-and-continue
            # would let the caller claim success (#2869, rule from #2700).
            raise
        except Exception as e:
            result["errors"].append(f"Cancellation error: {str(e)}")
            result["success"] = False

    def _handle_expiration(self, mandate_doc, result: Dict) -> None:
        """Handle mandate expiration workflow"""
        try:
            # Update member integration
            if self._record_member_sync_errors(
                result, self._update_member_mandate_status(mandate_doc, "Expired")
            ):
                return

            result["warnings"].append(_("Mandate expired"))

        except NON_RESUMABLE_DB_ERRORS:
            # 1213 rolled the transaction back, 1205 left it half-applied: report-and-continue
            # would let the caller claim success (#2869, rule from #2700).
            raise
        except Exception as e:
            result["errors"].append(f"Expiration error: {str(e)}")
            result["success"] = False

    def _record_member_sync_errors(self, result: Dict, errors: list) -> bool:
        """Copy a failed member sync into a handler's result; True when there was one."""
        if errors:
            result["errors"].extend(errors)
            result["success"] = False
        return bool(errors)

    def _update_member_mandate_status(self, mandate_doc, status: str) -> list:
        """
        Update mandate status in member's mandate table and invalidate caches.

        Phase 3 enhancement: Uses integration service for actual updates
        and invalidates lifecycle manager cache for consistency.

        Args:
            mandate_doc: SEPA Mandate document
            status: New status to set

        Returns:
            The errors of a failed sync (empty list on success). A failure is both written
            to the Error Log and returned, so the handlers can report it instead of claiming
            success (#3101). `frappe.logger()` output is not readable in CI/production.
        """
        metrics = get_mandate_metrics_collector()
        errors = []

        try:
            if not mandate_doc.member:
                return errors

            # Use the integration service for actual member updates
            from verenigingen.verenigingen_payments.services.sepa_mandate_member_integration_service import (
                sepa_mandate_member_integration_service,
            )

            result = sepa_mandate_member_integration_service.update_member_mandate_relationship(mandate_doc)

            if not result["success"]:
                errors = list(result.get("errors") or ["Member mandate update failed"])
                for error in errors:
                    metrics.record_error("member_mandate_update", error, mandate_doc.mandate_id)
                self._log_member_sync_failure(mandate_doc, status, errors)
                return errors

            # Log the status change
            frappe.logger().info(
                f"Mandate {mandate_doc.name} status changed to {status} for member {mandate_doc.member}"
            )
            return errors

        except NON_RESUMABLE_DB_ERRORS:
            # 1213 rolled the transaction back, 1205 left it half-applied: report-and-continue
            # would let the caller claim success (#2869, rule from #2700).
            raise
        except Exception as e:
            metrics.record_error("member_mandate_update", str(e), mandate_doc.mandate_id)
            errors = [str(e)]
            self._log_member_sync_failure(mandate_doc, status, errors)
            return errors

    def _log_member_sync_failure(self, mandate_doc, status: str, errors: list) -> None:
        frappe.log_error(
            title="SEPA Mandate Lifecycle",
            message=(
                f"Member mandate link sync to {status} failed for {mandate_doc.name} "
                f"(member {mandate_doc.member}): {errors}"
            ),
        )

    def handle_mandate_creation(self, mandate_doc) -> Dict[str, any]:
        """
        Handle mandate creation event with notifications.

        Args:
            mandate_doc: SEPA Mandate document

        Returns:
            Dictionary with event handling results
        """
        event_result = {"success": True, "notifications_sent": [], "errors": []}

        try:
            # Update member's SEPA mandates child table first
            from verenigingen.verenigingen_payments.services.sepa_mandate_member_integration_service import (
                sepa_mandate_member_integration_service,
            )

            member_result = sepa_mandate_member_integration_service.update_member_mandate_relationship(
                mandate_doc
            )
            if not member_result["success"]:
                event_result["errors"].extend(member_result["errors"])
                event_result["success"] = False

            # Send notifications if mandate is active
            if mandate_doc.status == "Active":
                try:
                    from verenigingen.verenigingen_payments.utils.sepa_notifications import (
                        SEPAMandateNotificationManager,
                    )

                    notification_manager = SEPAMandateNotificationManager()
                    notification_manager.send_mandate_created_notification(mandate_doc)
                    event_result["notifications_sent"].append("mandate_created")
                except NON_RESUMABLE_DB_ERRORS:
                    # 1213 rolled the transaction back, 1205 left it half-applied: report-and-continue
                    # would let the caller claim success (#2869, rule from #2700).
                    raise
                except Exception as e:
                    event_result["errors"].append(f"Notification failed: {str(e)}")

            return event_result

        except NON_RESUMABLE_DB_ERRORS:
            # 1213 rolled the transaction back, 1205 left it half-applied: report-and-continue
            # would let the caller claim success (#2869, rule from #2700).
            raise
        except Exception as e:
            frappe.log_error(
                title="SEPA Mandate Lifecycle", message=f"Error handling mandate creation: {str(e)}"
            )
            event_result["errors"].append(str(e))
            event_result["success"] = False
            return event_result

    def handle_mandate_update(self, mandate_doc) -> Dict[str, any]:
        """
        Handle mandate update event with status change detection.

        Args:
            mandate_doc: SEPA Mandate document

        Returns:
            Dictionary with event handling results
        """
        event_result = {"success": True, "notifications_sent": [], "status_changed": False, "errors": []}

        try:
            # Check for status changes
            if mandate_doc.has_value_changed("status"):
                old_status = (
                    mandate_doc.get_doc_before_save().status if mandate_doc.get_doc_before_save() else None
                )
                event_result["status_changed"] = True

                # Handle status transition
                transition_result = self.handle_status_transition(mandate_doc, old_status)
                if not transition_result["success"]:
                    event_result["errors"].extend(transition_result["errors"])

                # Send notifications based on status changes
                try:
                    from verenigingen.verenigingen_payments.utils.sepa_notifications import (
                        SEPAMandateNotificationManager,
                    )

                    notification_manager = SEPAMandateNotificationManager()

                    # Frappe runs on_update on insert too, with no doc-before-save, so a new doc
                    # reads as None -> Active; after_insert (handle_mandate_creation) has already
                    # mailed that case (#4257). Only a real transition mails here.
                    if mandate_doc.status == "Active" and old_status not in (None, "Active"):
                        # Mandate activated
                        notification_manager.send_mandate_created_notification(mandate_doc)
                        event_result["notifications_sent"].append("mandate_activated")
                    elif mandate_doc.status == "Cancelled" and old_status not in (None, "Cancelled"):
                        # Mandate cancelled. A mandate inserted as Cancelled (old_status None)
                        # was never cancelled, so it mails nothing (#4259, ruling 2026-12-16).
                        reason = mandate_doc.cancellation_reason or "Cancelled by member request"
                        notification_manager.send_mandate_cancelled_notification(mandate_doc, reason)
                        event_result["notifications_sent"].append("mandate_cancelled")
                except NON_RESUMABLE_DB_ERRORS:
                    # 1213 rolled the transaction back, 1205 left it half-applied: report-and-continue
                    # would let the caller claim success (#2869, rule from #2700).
                    raise
                except Exception as e:
                    event_result["errors"].append(f"Notification failed: {str(e)}")

            # Always update member's SEPA mandates child table when mandate is updated
            if mandate_doc.member:
                from verenigingen.verenigingen_payments.services.sepa_mandate_member_integration_service import (
                    sepa_mandate_member_integration_service,
                )

                member_result = sepa_mandate_member_integration_service.update_member_mandate_relationship(
                    mandate_doc
                )
                if not member_result["success"]:
                    event_result["errors"].extend(member_result["errors"])
                    event_result["success"] = False

            # The integration runs in the transition and again here, so one failure can
            # arrive twice; report it once.
            event_result["errors"] = list(dict.fromkeys(event_result["errors"]))
            return event_result

        except NON_RESUMABLE_DB_ERRORS:
            # 1213 rolled the transaction back, 1205 left it half-applied: report-and-continue
            # would let the caller claim success (#2869, rule from #2700).
            raise
        except Exception as e:
            frappe.log_error(
                title="SEPA Mandate Lifecycle", message=f"Error handling mandate update: {str(e)}"
            )
            event_result["errors"].append(str(e))
            event_result["success"] = False
            return event_result


# Singleton instance for global use
sepa_mandate_lifecycle_service = SEPAMandateLifecycleService()


# =============================================================================
# API Endpoints for Metrics
# =============================================================================


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_mandate_lifecycle_metrics() -> Dict[str, Any]:
    """
    API endpoint to retrieve SEPA mandate lifecycle metrics.

    Requires System Manager or Accounts Manager role.

    Returns:
        Dictionary with current metrics summary and any active alerts
    """
    frappe.only_for([Roles.SYSTEM_MANAGER, "Accounts Manager"])

    metrics = get_mandate_metrics_collector()

    return {
        "metrics": metrics.get_metrics_summary(),
        "alerts": metrics.check_thresholds(),
    }


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def reset_mandate_lifecycle_metrics() -> Dict[str, Any]:
    """
    API endpoint to reset SEPA mandate lifecycle metrics.

    Requires System Manager role. Returns final metrics before reset.

    Returns:
        Dictionary with final metrics summary before reset
    """
    frappe.only_for([Roles.SYSTEM_MANAGER])

    metrics = get_mandate_metrics_collector()

    return {
        "final_metrics": metrics.reset_metrics(),
        "message": "Metrics have been reset",
    }
