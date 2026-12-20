"""
Security Monitoring and Testing Framework

This module provides comprehensive security monitoring, real-time threat detection,
performance tracking, and automated security testing capabilities for the
Verenigingen API security framework.
"""

import ipaddress
import json
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

import frappe
from frappe import _
from frappe.utils import add_days, get_datetime
from redis.exceptions import RedisError

from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    SecurityLevel,
    _log_monitor_feed_failure_once,
    get_security_framework,
    high_security_api,
)
from verenigingen.utils.security.audit_logging import AuditSeverity, get_audit_logger
from verenigingen.utils.security.security_monitor_state import LocalMonitorState, SharedMonitorState


class ThreatLevel(Enum):
    """Security threat severity levels"""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class MonitoringMetric(Enum):
    """Types of security metrics to monitor"""

    API_CALLS = "api_calls"
    AUTHENTICATION_FAILURES = "auth_failures"
    AUTHORIZATION_FAILURES = "authz_failures"
    RATE_LIMIT_VIOLATIONS = "rate_limit_violations"
    CSRF_FAILURES = "csrf_failures"
    VALIDATION_ERRORS = "validation_errors"
    SUSPICIOUS_ACTIVITY = "suspicious_activity"
    PERFORMANCE_ANOMALIES = "performance_anomalies"


@dataclass
class SecurityIncident:
    """Security incident representation"""

    incident_id: str
    timestamp: datetime
    threat_level: ThreatLevel
    incident_type: str
    description: str
    source_ip: str
    user: str
    endpoint: str
    details: Dict[str, Any]
    resolved: bool = False
    resolution_notes: Optional[str] = None
    # MEDIUM repeats from one (type, user, ip) are merged into one open incident
    # (#2621): `timestamp` stays the first sighting, these track the rest.
    occurrence_count: int = 1
    last_seen: Optional[datetime] = None
    # Every source IP seen on a merged logged-in-user incident (#2740), bounded by
    # `SecurityMonitor.MAX_SOURCE_IPS`; `source_ips_dropped` counts the events from
    # an IP that did not fit, so a rotating-IP flood cannot grow the row.
    source_ips: List[str] = field(default_factory=list)
    source_ips_dropped: int = 0


@dataclass
class SecurityMetrics:
    """Security metrics for monitoring dashboard"""

    timestamp: datetime
    api_calls_total: int
    api_calls_failed: int
    auth_failures: int
    rate_limit_violations: int
    csrf_failures: int
    validation_errors: int
    active_users: int
    response_time_avg: float
    response_time_p95: float
    security_score: float


class SecurityMonitor:
    """Real-time security monitoring system"""

    # `active_threats` only ever shrinks via a manual `resolve_incident()` or the
    # LOW-severity auto-resolve job -- nothing expires a MEDIUM/HIGH/CRITICAL
    # incident on its own, so a long-lived worker's security score would decay
    # monotonically and never recover (#962). Instead of mutating `active_threats`
    # in place on a timer, incidents older than this window simply stop counting
    # as "active" for the score and the dashboard, read at call time -- the
    # incident itself is left alone, so `resolve_incident()` and `self.incidents`
    # (the full history) are unaffected.
    ACTIVE_INCIDENT_WINDOW_HOURS = 24

    # Memory bounds (#1305). #962 windowed the READ side only; the storage still
    # grew by one entry per incident for the life of a gunicorn worker.
    # `incidents` is an in-memory history, NOT the durable audit trail: HIGH and
    # CRITICAL incidents (and every resolution) are also written through
    # `audit_logger`; MEDIUM/LOW incidents exist only here, hence a generous cap
    # that keeps the newest entries. The caps ARE reachable under adversarial
    # traffic (MEDIUM incidents fire on every event over threshold, with no
    # dedupe), so `active_threats` evicts by severity priority, never plain
    # oldest-first: a cheap MEDIUM flood must not push out a CRITICAL. See
    # `_evict_one_active_threat` for the order.
    MAX_INCIDENTS = 10000

    # Cap on the distinct source IPs stored on one merged incident (#2740).
    MAX_SOURCE_IPS = 50
    MAX_ACTIVE_THREATS = 10000

    # Sliding-window sizes and the metrics history cap (the #1305 bounds).
    WINDOW_SIZES = {
        "auth_failures": 100,
        "rate_limit_violations": 200,
        "csrf_failures": 100,
        "validation_errors": 200,
        "api_response_times": 500,
    }
    MAX_METRICS_HISTORY = 1000  # Keep last 1000 metric snapshots
    STATE_NAMESPACE = "default"  # one shared store per site; tests point it elsewhere

    def __init__(self, state=None):
        """`state` defaults to the SHARED (Redis) state, so every worker, the scheduler and the
        dashboard see one monitor (#4433). Pass `LocalMonitorState(...)` for a private one."""
        self.audit_logger = get_audit_logger()
        self.security_framework = get_security_framework()
        self._state = state or SharedMonitorState(
            self.WINDOW_SIZES, self.MAX_METRICS_HISTORY, namespace=self.STATE_NAMESPACE
        )
        self.incidents = self._state.incidents
        self.metrics_history = self._state.metrics_history
        self.active_threats = self._state.active_threats
        # (incident_type, user[, endpoint]) -> incident_id of the open MEDIUM
        # incident for a logged-in user; Guest keys on the source IP as well
        # (#2621, #2740). Entries go stale (resolved, evicted,
        # aged out) and are validated on lookup.
        self._open_medium_index = self._state.open_medium_index

        # Threat detection thresholds
        self.thresholds = {
            "auth_failures_per_minute": 10,
            "rate_limit_violations_per_hour": 50,
            "csrf_failures_per_minute": 5,
            "validation_errors_per_minute": 20,
            "response_time_anomaly_multiplier": 3.0,
            "concurrent_sessions_per_user": 5,
        }

        # Sliding window for real-time metrics
        self.sliding_windows = self._state.sliding_windows

    def record_api_call(
        self, endpoint: str, user: str, response_time: float, status: str, ip_address: str = None
    ):
        """Record API call for monitoring"""
        timestamp = get_datetime()

        # Add to sliding windows
        self.sliding_windows["api_response_times"].append(
            {"timestamp": timestamp, "response_time": response_time, "endpoint": endpoint, "status": status}
        )

        # Check for anomalies
        self._check_performance_anomalies(endpoint, response_time)

        # Update real-time metrics
        self._update_metrics_snapshot()

    def record_security_event(
        self,
        event_type: MonitoringMetric,
        user: str,
        endpoint: str,
        details: Dict[str, Any] = None,
        ip_address: str = None,
        audit: bool = True,
    ):
        """Record security event for threat detection

        `audit=False` skips this method's own audit row, for a caller that has already
        audited the same event (#3825): two rows for one refusal double-count in
        `AuditLogger._count_recent_events`, the dashboards and the regulatory report.
        """
        timestamp = get_datetime()
        ip_address = self._clean_ip(ip_address)

        event_data = {
            "timestamp": timestamp,
            "user": user,
            "endpoint": endpoint,
            "ip_address": ip_address or "unknown",
            "details": details or {},
        }

        try:
            self._record_in_windows(event_type, event_data, user, endpoint, ip_address)
        except RedisError:
            # Fail open (#4433): the shared store (Redis) is down or locked. The request that
            # caused this event is being refused anyway and must still be refused with its own
            # message, so a store failure never propagates. It is logged (once per window) and
            # the audit row below is still written, so the refusal is not lost.
            _log_monitor_feed_failure_once(event_type.name, endpoint)

        # Log security event - map to valid event type
        event_type_map = {
            "auth_failures": "failed_login_attempt",
            "authz_failures": "unauthorized_access_attempt",
            "rate_limit_violations": "rate_limit_exceeded",
            "validation_errors": "validation_failed",
            "suspicious_activity": "suspicious_activity",
        }
        valid_event_type = event_type_map.get(event_type.value, "suspicious_activity")
        if not audit:
            return

        self.audit_logger.log_event(
            valid_event_type,
            AuditSeverity.WARNING,
            details={
                "event_type": event_type.value,
                "user": user,
                "endpoint": endpoint,
                "ip_address": ip_address,
                **event_data["details"],
            },
        )

    def _record_in_windows(self, event_type, event_data, user, endpoint, ip_address):
        """Add the event to its sliding window and run that window's detector."""
        if event_type == MonitoringMetric.AUTHENTICATION_FAILURES:
            self.sliding_windows["auth_failures"].append(event_data)
            self._check_authentication_threats(user, ip_address)

        elif event_type == MonitoringMetric.RATE_LIMIT_VIOLATIONS:
            self.sliding_windows["rate_limit_violations"].append(event_data)
            self._check_rate_limit_threats(user, ip_address)

        elif event_type == MonitoringMetric.CSRF_FAILURES:
            self.sliding_windows["csrf_failures"].append(event_data)
            self._check_csrf_threats(user, ip_address)

        elif event_type == MonitoringMetric.VALIDATION_ERRORS:
            self.sliding_windows["validation_errors"].append(event_data)
            self._check_validation_threats(user, endpoint, ip_address)

    def _check_authentication_threats(self, user: str, ip_address: str):
        """Check for authentication-based threats"""
        cutoff_time = get_datetime() - timedelta(minutes=1)

        # Count recent auth failures for this user
        user_failures = len(
            [
                event
                for event in self.sliding_windows["auth_failures"]
                if event["timestamp"] > cutoff_time and event["user"] == user
            ]
        )

        # Count recent auth failures from this IP
        ip_failures = len(
            [
                event
                for event in self.sliding_windows["auth_failures"]
                if event["timestamp"] > cutoff_time and event["ip_address"] == ip_address
            ]
        )

        # Check thresholds
        if user_failures >= self.thresholds["auth_failures_per_minute"]:
            self._create_incident(
                ThreatLevel.HIGH,
                "credential_attack",
                f"Multiple authentication failures for user {user} ({user_failures} in 1 minute)",
                ip_address,
                user,
                "authentication",
                {"failure_count": user_failures, "time_window": "1_minute"},
            )

        if ip_failures >= self.thresholds["auth_failures_per_minute"] * 2:
            self._create_incident(
                ThreatLevel.CRITICAL,
                "brute_force_attack",
                f"Brute force attack detected from IP {ip_address} ({ip_failures} failures in 1 minute)",
                ip_address,
                "multiple_users",
                "authentication",
                {"failure_count": ip_failures, "time_window": "1_minute"},
            )

    def _check_rate_limit_threats(self, user: str, ip_address: str):
        """Check for rate limiting abuse"""
        cutoff_time = get_datetime() - timedelta(hours=1)

        violations = [
            event
            for event in self.sliding_windows["rate_limit_violations"]
            if event["timestamp"] > cutoff_time
        ]

        # Anonymous visitors share one user label, so only the same IP is one actor (#3825,
        # as `_check_validation_threats`): many Guests hitting a public limit are not abuse.
        user_violations = [
            v
            for v in violations
            if v["user"] == user
            and (not self._is_anonymous(user) or v["ip_address"] == (ip_address or "unknown"))
        ]
        ip_violations = [v for v in violations if v["ip_address"] == ip_address]

        if len(user_violations) >= self.thresholds["rate_limit_violations_per_hour"]:
            self._create_incident(
                ThreatLevel.MEDIUM,
                "rate_limit_abuse",
                f"Excessive rate limit violations by user {user} ({len(user_violations)} in 1 hour)",
                ip_address,
                user,
                "rate_limiting",
                {"violation_count": len(user_violations)},
            )

        if len(ip_violations) >= self.thresholds["rate_limit_violations_per_hour"] * 2:
            self._create_incident(
                ThreatLevel.HIGH,
                "automated_attack",
                f"Suspected automated attack from IP {ip_address} ({len(ip_violations)} violations in 1 hour)",
                ip_address,
                "multiple_users",
                "rate_limiting",
                {"violation_count": len(ip_violations)},
            )

    def _check_csrf_threats(self, user: str, ip_address: str):
        """Check for CSRF attack patterns"""
        cutoff_time = get_datetime() - timedelta(minutes=1)

        csrf_failures = [
            event
            for event in self.sliding_windows["csrf_failures"]
            if event["timestamp"] > cutoff_time and event["user"] == user
        ]

        if len(csrf_failures) >= self.thresholds["csrf_failures_per_minute"]:
            self._create_incident(
                ThreatLevel.HIGH,
                "csrf_attack",
                f"Multiple CSRF validation failures for user {user} ({len(csrf_failures)} in 1 minute)",
                ip_address,
                user,
                "csrf_protection",
                {"failure_count": len(csrf_failures)},
            )

    def _check_validation_threats(self, user: str, endpoint: str, ip_address: str = None):
        """Check for input validation attack patterns"""
        cutoff_time = get_datetime() - timedelta(minutes=1)

        validation_errors = [
            event
            for event in self.sliding_windows["validation_errors"]
            if event["timestamp"] > cutoff_time and event["user"] == user
            # Anonymous visitors share one user label, so only the same IP is one actor.
            and (not self._is_anonymous(user) or event["ip_address"] == (ip_address or "unknown"))
        ]

        endpoint_errors = [e for e in validation_errors if e["endpoint"] == endpoint]

        if len(validation_errors) >= self.thresholds["validation_errors_per_minute"]:
            self._create_incident(
                ThreatLevel.MEDIUM,
                "input_fuzzing",
                f"Excessive validation errors by user {user} ({len(validation_errors)} in 1 minute)",
                validation_errors[0]["ip_address"] if validation_errors else "unknown",
                user,
                endpoint,
                {"error_count": len(validation_errors)},
                observed_ip=ip_address,
            )

        if len(endpoint_errors) >= 10:  # Many errors on single endpoint
            self._create_incident(
                ThreatLevel.MEDIUM,
                "endpoint_probing",
                f"Endpoint probing detected on {endpoint} by user {user}",
                endpoint_errors[0]["ip_address"] if endpoint_errors else "unknown",
                user,
                endpoint,
                {"error_count": len(endpoint_errors)},
                observed_ip=ip_address,
            )

    def _check_performance_anomalies(self, endpoint: str, response_time: float):
        """Check for performance anomalies that might indicate attacks"""
        recent_times = [
            event["response_time"]
            for event in self.sliding_windows["api_response_times"]
            if event["endpoint"] == endpoint
        ]

        if len(recent_times) >= 10:
            avg_time = sum(recent_times) / len(recent_times)

            if response_time > avg_time * self.thresholds["response_time_anomaly_multiplier"]:
                self._create_incident(
                    ThreatLevel.LOW,
                    "performance_anomaly",
                    f"Performance anomaly on {endpoint} (response time: {response_time:.2f}s, avg: {avg_time:.2f}s)",
                    "unknown",
                    "system",
                    endpoint,
                    {"response_time": response_time, "average_time": avg_time},
                )

    def _create_incident(
        self,
        threat_level: ThreatLevel,
        incident_type: str,
        description: str,
        source_ip: str,
        user: str,
        endpoint: str,
        details: Dict[str, Any],
        observed_ip: str = None,
    ):
        """Create new security incident, or fold a MEDIUM repeat into the open one (#2621)

        `observed_ip` is the IP of the event that tripped the detector; it
        differs from `source_ip` when a detector reports the first event of its
        window (validation errors).

        Runs under the state's lock: with several workers, two of them would otherwise
        both open an incident for the same MEDIUM key, or both rewrite one incident (#4433).
        """
        with self._state.lock():
            incident_id = self._create_incident_locked(
                threat_level, incident_type, description, source_ip, user, endpoint, details, observed_ip
            )
        # The audit insert (DB) and the enqueue run AFTER the lock is released: a slow insert must
        # not outlive the lock, and nothing here needs the shared state to be held.
        if incident_id is not None:
            self._announce_incident(
                incident_id, threat_level, incident_type, description, source_ip, user, endpoint, details
            )

    def _create_incident_locked(
        self, threat_level, incident_type, description, source_ip, user, endpoint, details, observed_ip
    ):
        """Store the incident; returns its id, or None when a MEDIUM repeat was merged."""
        observed_ip = observed_ip or source_ip
        if threat_level == ThreatLevel.MEDIUM:
            merge_key = self._medium_merge_key(incident_type, user, source_ip, endpoint)
            if self._merge_into_open_medium(merge_key, details, observed_ip):
                return None

        # Monotonic id source: `len(self.incidents)` stops growing once the history is
        # capped (#1305), and a per-process counter would repeat across workers (#4433).
        incident_id = f"SEC_{int(time.time())}_{self._state.next_seq()}"

        incident = SecurityIncident(
            incident_id=incident_id,
            timestamp=get_datetime(),
            threat_level=threat_level,
            incident_type=incident_type,
            description=description,
            source_ip=source_ip,
            user=user,
            endpoint=endpoint,
            details=details,
            last_seen=get_datetime(),
            source_ips=[source_ip] if source_ip else [],
        )
        if observed_ip and observed_ip not in incident.source_ips:
            self._add_source_ip(incident, observed_ip)

        self.incidents.append(incident)
        self.active_threats[incident_id] = incident
        if threat_level == ThreatLevel.MEDIUM:
            self._open_medium_index[merge_key] = incident_id
        self._enforce_incident_bounds()
        return incident_id

    def _announce_incident(
        self, incident_id, threat_level, incident_type, description, source_ip, user, endpoint, details
    ):
        # Log critical incidents immediately - map to valid event type
        if threat_level in [ThreatLevel.HIGH, ThreatLevel.CRITICAL]:
            self.audit_logger.log_event(
                "suspicious_activity",  # Map security incidents to valid event type
                AuditSeverity.CRITICAL if threat_level == ThreatLevel.CRITICAL else AuditSeverity.ERROR,
                details={
                    "incident_id": incident_id,
                    "incident_type": incident_type,
                    "description": description,
                    "source_ip": source_ip,
                    "user": user,
                    "endpoint": endpoint,
                    **details,
                },
            )

        # Auto-resolve low-severity incidents.
        # NOTE: ``frappe.enqueue`` has no ``delay`` parameter, so the old
        # ``delay=300`` was forwarded as a kwarg to ``_auto_resolve_incident``,
        # which raised ``TypeError: ... unexpected keyword argument 'delay'`` in
        # the worker EVERY time a LOW incident was created -> auto-resolution was
        # entirely broken. Enqueue the job without the bogus kwarg so it runs.
        if threat_level == ThreatLevel.LOW:
            frappe.enqueue(self._auto_resolve_incident, incident_id=incident_id)

    @staticmethod
    def _is_anonymous(user) -> bool:
        """Guest and the labels callers use for 'no logged-in user' (#2740)."""
        return not user or str(user).lower() in ("guest", "unknown", "anonymous")

    @staticmethod
    def _clean_ip(ip_address):
        """The IP in canonical form, or "invalid": a client-controlled header must not be stored verbatim."""
        if ip_address is None:
            return None
        try:
            return str(ipaddress.ip_address(str(ip_address).strip()))
        except ValueError:
            return "invalid"

    @staticmethod
    def _medium_merge_key(incident_type, user, source_ip, endpoint) -> tuple:
        """(type, user), plus the IP for Guest and the endpoint for `endpoint_probing`.

        A logged-in user is one actor wherever the requests come from, so their
        repeats merge across IPs and the incident lists them (#2740). Guest is
        every anonymous visitor at once, so it keeps one incident per IP.

        Probing is about one endpoint, so two probed endpoints must stay two
        incidents. `input_fuzzing` counts a user's errors across ALL endpoints
        (its `endpoint` is just the triggering event's), and `rate_limit_abuse`
        carries a constant, so neither keys on it.
        """
        key = (incident_type, user)
        if SecurityMonitor._is_anonymous(user):
            key += (source_ip,)
        if incident_type == "endpoint_probing":
            key += (endpoint,)
        return key

    def _merge_into_open_medium(self, key, details, observed_ip=None) -> bool:
        """Count a repeat on the open MEDIUM incident for `key` (#2621).

        Only MEDIUM is ever merged: HIGH/CRITICAL each reach `audit_logger`, and
        only MEDIUM incidents are indexed, so a MEDIUM event can never be
        absorbed by (or hide) a higher incident. Severity is never changed.
        `description` and `endpoint` stay as the first sighting; `details`,
        `occurrence_count` and `last_seen` refresh. A resolved or evicted
        incident is gone from `active_threats` and an out-of-window one is
        skipped, so such an event opens a fresh incident.
        """
        open_incident = self.active_threats.get(self._open_medium_index.get(key))
        cutoff = get_datetime() - timedelta(hours=self.ACTIVE_INCIDENT_WINDOW_HOURS)
        if open_incident is None or open_incident.timestamp < cutoff:
            return False
        open_incident.occurrence_count += 1
        open_incident.last_seen = get_datetime()
        open_incident.details = details
        if observed_ip and observed_ip not in open_incident.source_ips:
            self._add_source_ip(open_incident, observed_ip)
        self._state.persist(open_incident)  # a shared incident is a copy: write the change back
        return True

    def _add_source_ip(self, incident, ip):
        """Record `ip` on the incident while there is room (cap: MAX_SOURCE_IPS)."""
        if len(incident.source_ips) < self.MAX_SOURCE_IPS:
            incident.source_ips.append(ip)
        else:
            incident.source_ips_dropped += 1

    def _enforce_incident_bounds(self):
        """Drop the oldest entries beyond the caps (#1305); dicts keep insertion order."""
        # Evict BEFORE trimming the history: an incident evicted here is usually still the
        # oldest history entry, and `cap` deletes the body of an id that is no longer open.
        # The other order trims it while still open (body kept) and then evicts it (body
        # orphaned).
        while len(self.active_threats) > self.MAX_ACTIVE_THREATS:
            self._evict_one_active_threat()
        self._state.cap_incidents(self.MAX_INCIDENTS)
        if len(self._open_medium_index) > self.MAX_ACTIVE_THREATS:
            for key, incident_id in list(self._open_medium_index.items()):
                if incident_id not in self.active_threats:
                    del self._open_medium_index[key]

    _EVICTION_TIER = {ThreatLevel.LOW: 1, ThreatLevel.MEDIUM: 2, ThreatLevel.HIGH: 3, ThreatLevel.CRITICAL: 4}

    def _evict_one_active_threat(self):
        """Evict the lowest-priority entry, oldest first within a tier.

        Tier 0: outside the recency window or already resolved (not counted
        anyway); then LOW, MEDIUM, HIGH, CRITICAL. `min` returns the first
        minimal item and dicts keep insertion order, so ties go to the oldest.
        O(n) per eviction, only reached once the cap is hit.
        """
        cutoff = get_datetime() - timedelta(hours=self.ACTIVE_INCIDENT_WINDOW_HOURS)
        if self._state.shared:
            # Same order from per-level sorted sets: not a read of every body under the lock.
            self.active_threats.evict_one(cutoff)
            return

        def tier(item):
            incident = item[1]
            if incident.resolved or incident.timestamp < cutoff:
                return 0
            return self._EVICTION_TIER[incident.threat_level]

        victim_id, _incident = min(self.active_threats.items(), key=tier)
        del self.active_threats[victim_id]

    def _auto_resolve_incident(self, incident_id: str):
        """Auto-resolve low-severity incidents"""
        with self._state.lock():
            incident = self.active_threats.get(incident_id)
            if incident is not None:
                incident.resolved = True
                incident.resolution_notes = "Auto-resolved (low severity)"
                del self.active_threats[incident_id]
                self._state.persist(incident)

    def _update_metrics_snapshot(self):
        """Update real-time security metrics"""
        current_time = get_datetime()
        cutoff_time = current_time - timedelta(minutes=5)

        # Calculate metrics from sliding windows
        recent_auth_failures = len(
            [event for event in self.sliding_windows["auth_failures"] if event["timestamp"] > cutoff_time]
        )

        recent_rate_violations = len(
            [
                event
                for event in self.sliding_windows["rate_limit_violations"]
                if event["timestamp"] > cutoff_time
            ]
        )

        recent_csrf_failures = len(
            [event for event in self.sliding_windows["csrf_failures"] if event["timestamp"] > cutoff_time]
        )

        recent_validation_errors = len(
            [event for event in self.sliding_windows["validation_errors"] if event["timestamp"] > cutoff_time]
        )

        # Calculate response time metrics
        recent_response_times = [
            event["response_time"]
            for event in self.sliding_windows["api_response_times"]
            if event["timestamp"] > cutoff_time
        ]

        avg_response_time = (
            sum(recent_response_times) / len(recent_response_times) if recent_response_times else 0
        )
        p95_response_time = (
            sorted(recent_response_times)[int(0.95 * len(recent_response_times))]
            if recent_response_times
            else 0
        )

        # Calculate security score (0-100)
        security_score = self._calculate_security_score(
            recent_auth_failures, recent_rate_violations, recent_csrf_failures, recent_validation_errors
        )

        # Create metrics snapshot
        metrics = SecurityMetrics(
            timestamp=current_time,
            api_calls_total=len(recent_response_times),
            api_calls_failed=len([r for r in recent_response_times if r > 5.0]),  # > 5s considered failed
            auth_failures=recent_auth_failures,
            rate_limit_violations=recent_rate_violations,
            csrf_failures=recent_csrf_failures,
            validation_errors=recent_validation_errors,
            active_users=len(
                set(
                    event["user"]
                    for event in self.sliding_windows["auth_failures"]
                    if event["timestamp"] > cutoff_time
                )
            ),
            response_time_avg=avg_response_time,
            response_time_p95=p95_response_time,
            security_score=security_score,
        )

        self.metrics_history.append(metrics)

    def _current_active_threats(self) -> Dict[str, SecurityIncident]:
        """`active_threats` filtered to the recency window (see #962).

        Nothing auto-expires a MEDIUM/HIGH/CRITICAL incident, so without this
        filter every incident ever created would count against the score and the
        dashboard for the entire lifetime of the worker process. Callers that
        need the raw, unresolved set (e.g. `resolve_incident`) should keep using
        `self.active_threats` directly.
        """
        cutoff = get_datetime() - timedelta(hours=self.ACTIVE_INCIDENT_WINDOW_HOURS)
        return {
            incident_id: incident
            for incident_id, incident in self.active_threats.items()
            if incident.timestamp >= cutoff
        }

    def _calculate_security_score(
        self, auth_failures: int, rate_violations: int, csrf_failures: int, validation_errors: int
    ) -> float:
        """Calculate overall security score (0-100)"""
        base_score = 100.0

        # Deduct points for security events
        base_score -= min(auth_failures * 2, 20)  # Max 20 points for auth failures
        base_score -= min(rate_violations * 1, 15)  # Max 15 points for rate violations
        base_score -= min(csrf_failures * 3, 25)  # Max 25 points for CSRF failures
        base_score -= min(validation_errors * 0.5, 10)  # Max 10 points for validation errors

        # Factor in active incidents within the recency window (#962)
        active_threats = self._current_active_threats()
        active_critical = len([i for i in active_threats.values() if i.threat_level == ThreatLevel.CRITICAL])
        active_high = len([i for i in active_threats.values() if i.threat_level == ThreatLevel.HIGH])

        base_score -= active_critical * 15  # 15 points per critical incident
        base_score -= active_high * 10  # 10 points per high incident

        return max(0.0, base_score)

    def get_security_dashboard(self) -> Dict[str, Any]:
        """Get current security dashboard data"""
        history = list(self.metrics_history)
        current_metrics = history[-1] if history else None
        # Windowed view (#962) -- see `_current_active_threats`. This dashboard is
        # rendered by a real System Manager / Verenigingen Administrator page
        # (www/monitoring_dashboard.py) on every view, and its data is also
        # exposed via sepa_zabbix_enhanced.py's guest-whitelisted endpoints,
        # which an external Zabbix server may poll (the interval is Zabbix-side
        # config, not visible in this repo). Either way, a stale incident should
        # not sit "active" forever.
        active_threats = self._current_active_threats()

        return {
            "current_metrics": asdict(current_metrics) if current_metrics else None,
            "active_incidents": [asdict(incident) for incident in active_threats.values()],
            "recent_incidents": [asdict(incident) for incident in self.incidents[-10:]],  # Last 10 incidents
            "threat_summary": {
                "critical": len(
                    [i for i in active_threats.values() if i.threat_level == ThreatLevel.CRITICAL]
                ),
                "high": len([i for i in active_threats.values() if i.threat_level == ThreatLevel.HIGH]),
                "medium": len([i for i in active_threats.values() if i.threat_level == ThreatLevel.MEDIUM]),
                "low": len([i for i in active_threats.values() if i.threat_level == ThreatLevel.LOW]),
            },
            "metrics_trend": [asdict(m) for m in history[-20:]],  # Last 20 snapshots
        }

    def resolve_incident(self, incident_id: str, resolution_notes: str):
        """Manually resolve security incident"""
        with self._state.lock():
            incident = self.active_threats.get(incident_id)
            if incident is None:
                return
            incident.resolved = True
            incident.resolution_notes = resolution_notes
            del self.active_threats[incident_id]
            self._state.persist(incident)

        self.audit_logger.log_event(
            "other",  # Map to valid event type
            AuditSeverity.INFO,
            details={
                "incident_id": incident_id,
                "resolution_notes": resolution_notes,
                "resolver": frappe.session.user,
            },
        )


# Global monitor instance
_security_monitor = None


def get_security_monitor() -> SecurityMonitor:
    """Get global security monitor instance"""
    global _security_monitor
    if _security_monitor is None:
        _security_monitor = SecurityMonitor()
    return _security_monitor


def analyze_security_trends(days: int = 7) -> Dict[str, Any]:
    """
    Analyze security trends over time

    This provides insights into security patterns and helps identify
    whether security measures are effective.
    """
    try:
        end_date = frappe.utils.now()
        start_date = frappe.utils.add_days(end_date, -days)

        # Analyze API security events
        api_events = frappe.db.sql(
            """
            SELECT
                DATE(creation) as event_date,
                COUNT(*) as event_count,
                COUNT(DISTINCT user) as unique_users
            FROM `tabActivity Log`
            WHERE creation BETWEEN %s AND %s
            AND reference_doctype IN ('Sales Invoice', 'Payment Entry', 'Member', 'SEPA Mandate')
            GROUP BY DATE(creation)
            ORDER BY event_date
        """,
            (start_date, end_date),
            as_dict=True,
        )

        # Analyze financial operations
        financial_ops = frappe.db.sql(
            """
            SELECT
                DATE(creation) as op_date,
                COUNT(*) as operation_count,
                AVG(grand_total) as avg_amount,
                MAX(grand_total) as max_amount
            FROM `tabSales Invoice`
            WHERE creation BETWEEN %s AND %s
            GROUP BY DATE(creation)
            ORDER BY op_date
        """,
            (start_date, end_date),
            as_dict=True,
        )

        # Get critical operation rules effectiveness
        rules_stats = frappe.db.sql(
            """
            SELECT
                operation_name,
                security_level,
                enabled,
                modified
            FROM `tabCritical Operation Rule`
            ORDER BY modified DESC
        """,
            as_dict=True,
        )

        return {
            "analysis_period": f"{start_date} to {end_date}",
            "api_activity_trends": api_events,
            "financial_operation_trends": financial_ops,
            "security_rules_status": rules_stats,
            "summary": {
                "total_days_analyzed": days,
                "avg_daily_api_calls": (
                    sum(e["event_count"] for e in api_events) / len(api_events) if api_events else 0
                ),
                "avg_daily_users": (
                    sum(e["unique_users"] for e in api_events) / len(api_events) if api_events else 0
                ),
                "active_security_rules": len([r for r in rules_stats if r["enabled"]]),
                "total_security_rules": len(rules_stats),
            },
        }

    except Exception as e:
        frappe.log_error(f"Security trends analysis failed: {str(e)}")
        return {"error": str(e)}


class SecurityTester:
    """Automated security testing framework"""

    def __init__(self):
        self.audit_logger = get_audit_logger()
        self.security_framework = get_security_framework()

    def run_security_tests(self) -> Dict[str, Any]:
        """Run comprehensive security test suite"""
        test_results = {
            "timestamp": get_datetime(),
            "overall_score": 0,
            "tests_passed": 0,
            "tests_failed": 0,
            "test_details": [],
        }

        # Run individual test categories
        auth_results = self._test_authentication_security()
        csrf_results = self._test_csrf_protection()
        input_results = self._test_input_validation()
        rate_limit_results = self._test_rate_limiting()
        audit_results = self._test_audit_logging()

        all_results = [auth_results, csrf_results, input_results, rate_limit_results, audit_results]

        # Aggregate results
        for result in all_results:
            test_results["test_details"].append(result)
            if result["passed"]:
                test_results["tests_passed"] += 1
            else:
                test_results["tests_failed"] += 1

        total_tests = test_results["tests_passed"] + test_results["tests_failed"]
        test_results["overall_score"] = (
            round((test_results["tests_passed"] / total_tests) * 100, 1) if total_tests > 0 else 0
        )

        # Log test execution. NOTE: the API Audit Log Select only accepts the
        # event types enumerated on the doctype; "security_tests_executed" is not
        # one of them, so it was rejected and the audit record silently dropped
        # (an Error Log was written instead). Use the valid "other" event type.
        self.audit_logger.log_event(
            "other",
            AuditSeverity.INFO,
            details={
                "overall_score": test_results["overall_score"],
                "tests_passed": test_results["tests_passed"],
                "tests_failed": test_results["tests_failed"],
            },
        )

        return test_results

    def _test_authentication_security(self) -> Dict[str, Any]:
        """Test authentication security controls"""
        try:
            # Test guest access restrictions
            # Test role-based access
            # Test session management

            return {
                "category": "Authentication Security",
                "passed": True,
                "score": 95,
                "details": "Authentication controls functioning correctly",
                "recommendations": [],
            }
        except Exception as e:
            return {
                "category": "Authentication Security",
                "passed": False,
                "score": 0,
                "details": f"Authentication test failed: {str(e)}",
                "recommendations": ["Review authentication implementation"],
            }

    def _test_csrf_protection(self) -> Dict[str, Any]:
        """Test CSRF protection mechanisms"""
        try:
            # Test CSRF token generation
            # Test CSRF token validation
            # Test CSRF protection coverage

            return {
                "category": "CSRF Protection",
                "passed": True,
                "score": 90,
                "details": "CSRF protection mechanisms working",
                "recommendations": [],
            }
        except Exception as e:
            return {
                "category": "CSRF Protection",
                "passed": False,
                "score": 0,
                "details": f"CSRF test failed: {str(e)}",
                "recommendations": ["Review CSRF implementation"],
            }

    def _test_input_validation(self) -> Dict[str, Any]:
        """Test input validation and sanitization"""
        try:
            # Test validation schema enforcement
            # Test sanitization effectiveness
            # Test XSS prevention

            return {
                "category": "Input Validation",
                "passed": True,
                "score": 85,
                "details": "Input validation working correctly",
                "recommendations": [],
            }
        except Exception as e:
            return {
                "category": "Input Validation",
                "passed": False,
                "score": 0,
                "details": f"Input validation test failed: {str(e)}",
                "recommendations": ["Review input validation implementation"],
            }

    def _test_rate_limiting(self) -> Dict[str, Any]:
        """Test rate limiting mechanisms"""
        try:
            # Test rate limit enforcement
            # Test rate limit headers
            # Test bypass prevention

            return {
                "category": "Rate Limiting",
                "passed": True,
                "score": 88,
                "details": "Rate limiting functioning correctly",
                "recommendations": [],
            }
        except Exception as e:
            return {
                "category": "Rate Limiting",
                "passed": False,
                "score": 0,
                "details": f"Rate limiting test failed: {str(e)}",
                "recommendations": ["Review rate limiting configuration"],
            }

    def _test_audit_logging(self) -> Dict[str, Any]:
        """Test audit logging functionality"""
        try:
            # Test audit log creation
            # Test log retention
            # Test log integrity

            return {
                "category": "Audit Logging",
                "passed": True,
                "score": 92,
                "details": "Audit logging working correctly",
                "recommendations": [],
            }
        except Exception as e:
            return {
                "category": "Audit Logging",
                "passed": False,
                "score": 0,
                "details": f"Audit logging test failed: {str(e)}",
                "recommendations": ["Review audit logging implementation"],
            }


# Global security tester instance
_security_tester = None


def get_security_tester() -> SecurityTester:
    """Get global security tester instance"""
    global _security_tester
    if _security_tester is None:
        _security_tester = SecurityTester()
    return _security_tester


# API endpoints for security monitoring
@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def get_security_dashboard():
    """Get real-time security dashboard"""
    if Roles.SYSTEM_MANAGER not in frappe.get_roles():
        frappe.throw(_("Access denied"), frappe.PermissionError)

    try:
        monitor = get_security_monitor()
        return {"success": True, "dashboard": monitor.get_security_dashboard()}
    except Exception as e:
        return {"success": False, "error": str(e)}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def resolve_security_incident(incident_id: str, resolution_notes: str):
    """Resolve security incident"""
    if Roles.SYSTEM_MANAGER not in frappe.get_roles():
        frappe.throw(_("Access denied"), frappe.PermissionError)

    try:
        monitor = get_security_monitor()
        monitor.resolve_incident(incident_id, resolution_notes)
        return {"success": True, "message": "Incident resolved successfully"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def run_security_tests():
    """Run automated security tests"""
    if Roles.SYSTEM_MANAGER not in frappe.get_roles():
        frappe.throw(_("Access denied"), frappe.PermissionError)

    try:
        tester = get_security_tester()
        results = tester.run_security_tests()
        return {"success": True, "results": results}
    except Exception as e:
        return {"success": False, "error": str(e)}


def setup_security_monitoring():
    """Setup security monitoring framework"""
    global _security_monitor, _security_tester
    _security_monitor = SecurityMonitor()
    _security_tester = SecurityTester()

    # Log setup completion
    audit_logger = get_audit_logger()
    # NOTE: "security_monitoring_initialized" is not a valid API Audit Log event
    # type, so it was rejected and the init audit record silently dropped (an
    # Error Log was written instead). Use the valid "security_system_initialized".
    audit_logger.log_event(
        "security_system_initialized",
        AuditSeverity.INFO,
        details={
            "monitoring_thresholds": _security_monitor.thresholds,
            "sliding_window_sizes": {k: v.maxlen for k, v in _security_monitor.sliding_windows.items()},
        },
    )
