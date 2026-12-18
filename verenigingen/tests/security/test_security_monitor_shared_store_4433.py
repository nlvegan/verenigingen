"""#4433: the SecurityMonitor keeps its state in a shared (Redis) store, and an oversize request feeds it.

Production runs several gunicorn workers, each with its own `SecurityMonitor` singleton, so a
detector counted one worker's share of the traffic and the dashboard showed whichever worker
answered. "Two workers" here are two `SecurityMonitor` instances over one `SharedMonitorState`
(same namespace), which is exactly what two processes are: separate Python objects, one Redis.

Stated injections (nothing else is faked):
- the audit logger on each monitor is the recording double (a HIGH incident would otherwise hit
  the audit logger's alert recursion, see `security_monitor_test_helpers`);
- the namespace is unique per test, so these tests never touch the real singleton's state;
- the detector thresholds on the monitors are lowered to 3;
- `test_a_redis_failure_...`: `frappe.cache.pipeline` raises `ConnectionError` while the request is
  refused (a Redis outage, injected at the client, not at a business method); a real werkzeug
  request with a real Content-Length header is installed for the oversize tests.
"""

import contextlib
import secrets
from unittest.mock import patch

import frappe
from redis.exceptions import ConnectionError as RedisConnectionError
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.security.security_monitor_test_helpers import RecordingAuditLogger
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.error_handling import ValidationError as VValidationError
from verenigingen.utils.security import (
    api_security_framework as asf,
    security_monitor_state as state_module,
    security_monitoring,
)
from verenigingen.utils.security.api_security_framework import standard_api
from verenigingen.utils.security.security_monitor_state import SharedMonitorState
from verenigingen.utils.security.security_monitoring import MonitoringMetric, SecurityMonitor, ThreatLevel

FAILURE_DEDUP_KEY = "security_monitor_feed_failure_logged:ConnectionError"


def _guarded_endpoint_4433(text=""):
    """Plain endpoint body; the tests decorate it themselves."""
    return {"ok": True}


class TestSecurityMonitorSharedStore4433(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.namespace = f"test4433_{secrets.token_hex(4)}"
        self.state = self._new_state()
        self.addCleanup(self.state.clear)
        self.worker_a = self._worker(self.state)
        self.worker_b = self._worker(self._new_state())

    def _new_state(self):
        return SharedMonitorState(
            SecurityMonitor.WINDOW_SIZES, SecurityMonitor.MAX_METRICS_HISTORY, namespace=self.namespace
        )

    def _worker(self, state):
        monitor = SecurityMonitor(state)
        monitor.audit_logger = RecordingAuditLogger()
        monitor.thresholds["validation_errors_per_minute"] = 3
        monitor.thresholds["csrf_failures_per_minute"] = 3
        return monitor

    def _validation_error(self, monitor, user="alice@example.com", endpoint="ep.one", ip="203.0.113.5"):
        monitor.record_security_event(
            MonitoringMetric.VALIDATION_ERRORS, user=user, endpoint=endpoint, ip_address=ip, audit=False
        )

    # ---- two workers share one monitor ----------------------------------------------------

    def test_two_workers_count_towards_one_detector_threshold(self):
        # Threshold 3 per minute for one user: 2 events on worker A + 1 on worker B trips it.
        self._validation_error(self.worker_a)
        self._validation_error(self.worker_a)
        self.assertEqual(len(self.worker_b.active_threats), 0, "2 events are below the threshold")
        self._validation_error(self.worker_b)
        for worker in (self.worker_a, self.worker_b):
            self.assertEqual(len(worker.sliding_windows["validation_errors"]), 3)
            self.assertEqual([i.incident_type for i in worker.incidents], ["input_fuzzing"])
            self.assertEqual(len(worker.active_threats), 1)

    def test_monitors_built_without_a_state_share_one_store(self):
        # What production builds: `get_security_monitor()` -> `SecurityMonitor()`, one per worker.
        with patch.object(SecurityMonitor, "STATE_NAMESPACE", self.namespace):
            first, second = SecurityMonitor(), SecurityMonitor()
        self.assertIsNot(first, second)
        self._validation_error(first)
        self.assertEqual(len(second.sliding_windows["validation_errors"]), 1)

    def test_incident_changes_wait_for_the_shared_lock_and_fail_open(self):
        self.expectErrorLog("Security monitor feed failed")
        frappe.cache.delete_value("security_monitor_feed_failure_logged:LockError")
        self.addCleanup(frappe.cache.delete_value, "security_monitor_feed_failure_logged:LockError")
        for _ in range(2):
            self._validation_error(self.worker_a)
        other_worker_holds_it = frappe.cache.lock(state_module.shared_site_key(self.namespace, "lock"), timeout=30)
        other_worker_holds_it.acquire()
        try:
            with patch.object(state_module, "LOCK_WAIT_SECONDS", 0.2):
                self._validation_error(self.worker_b)  # the 3rd event: needs the lock to open the incident
            self.assertEqual(len(self.worker_b.incidents), 0, "no incident while another worker holds the lock")
            self.assertEqual(len(self.worker_b.sliding_windows["validation_errors"]), 3, "the event itself is kept")
        finally:
            other_worker_holds_it.release()
        self._validation_error(self.worker_b)
        self.assertEqual(len(self.worker_b.incidents), 1)

    def test_events_of_other_users_do_not_count_towards_the_threshold(self):
        # Control with real rows: the wrong fix (count every event, ignore the user) trips here.
        self._validation_error(self.worker_a, user="alice@example.com")
        self._validation_error(self.worker_a, user="bob@example.com")
        self._validation_error(self.worker_b, user="carol@example.com")
        self.assertEqual(len(self.worker_b.sliding_windows["validation_errors"]), 3, "all three were stored")
        self.assertEqual(len(self.worker_b.incidents), 0)

    def test_a_medium_repeat_on_one_worker_merges_into_the_incident_opened_by_the_other(self):
        for _ in range(3):
            self._validation_error(self.worker_a)  # opens the input_fuzzing incident
        self.assertEqual(len(self.worker_a.active_threats), 1)
        self._validation_error(self.worker_b)  # same user: must merge, not open a second
        self.assertEqual(len(self.worker_b.incidents), 1)
        (incident,) = self.worker_a.active_threats.values()
        self.assertEqual(incident.occurrence_count, 2, "the repeat from B counted on A's incident")

    def test_a_resolve_on_one_worker_is_seen_by_the_other(self):
        for _ in range(3):
            self._validation_error(self.worker_a)
        incident_id = next(iter(self.worker_a.active_threats))
        self.worker_b.resolve_incident(incident_id, "handled")
        self.assertEqual(len(self.worker_a.active_threats), 0)
        (history,) = self.worker_a.incidents[-10:]
        self.assertTrue(history.resolved)
        self.assertEqual(history.resolution_notes, "handled")

    def test_incident_ids_never_repeat_across_workers(self):
        for worker in (self.worker_a, self.worker_b, self.worker_a, self.worker_b):
            worker._create_incident(ThreatLevel.HIGH, "csrf_attack", "d", "203.0.113.5", "u", "e", {})
        ids = [i.incident_id for i in self.worker_a.incidents]
        self.assertEqual(len(ids), 4)
        self.assertEqual(len(set(ids)), 4, f"ids collided: {ids}")

    def test_the_dashboard_of_one_worker_shows_what_the_other_recorded(self):
        for _ in range(3):
            self._validation_error(self.worker_a)
        dashboard = self.worker_b.get_security_dashboard()
        self.assertEqual(dashboard["threat_summary"]["medium"], 1)
        self.assertEqual(dashboard["active_incidents"][0]["incident_type"], "input_fuzzing")

    # ---- bounds hold in the shared store --------------------------------------------------

    def test_a_window_stays_at_its_cap_and_expires(self):
        cap = SecurityMonitor.WINDOW_SIZES["validation_errors"]
        for n in range(cap + 20):
            self._validation_error(self.worker_a, user=f"u{n}@example.com")
        self.assertEqual(len(self.worker_b.sliding_windows["validation_errors"]), cap)
        window_key = self.worker_b.sliding_windows["validation_errors"].key
        ttl = frappe.cache.ttl(window_key)
        self.assertTrue(0 < ttl <= state_module.WINDOW_TTL_SECONDS, f"window key has no TTL: {ttl}")

    def test_incident_history_and_active_set_are_capped_and_expire(self):
        for worker in (self.worker_a, self.worker_b):
            worker.MAX_INCIDENTS = 3
            worker.MAX_ACTIVE_THREATS = 2
        for n in range(5):
            self.worker_a._create_incident(ThreatLevel.HIGH, "csrf_attack", "d", "203.0.113.5", f"u{n}", "e", {})
        self.assertEqual(len(self.worker_b.incidents), 3, "history is capped")
        self.assertEqual(len(self.worker_b.active_threats), 2, "active set is capped")
        bodies = frappe.cache.hlen(self.state._incidents.bodies_key)
        self.assertEqual(bodies, 3, "bodies of trimmed history do not stay behind")
        for key in (self.state._incidents.order_key, self.state._incidents.bodies_key, self.state._incidents.active_key):
            self.assertTrue(0 < frappe.cache.ttl(key) <= state_module.INCIDENT_TTL_SECONDS)

    def test_eviction_keeps_the_critical_incident_over_a_medium_flood(self):
        self.worker_a.MAX_ACTIVE_THREATS = 2
        self.worker_a._create_incident(ThreatLevel.CRITICAL, "brute_force_attack", "d", "203.0.113.5", "x", "e", {})
        for n in range(3):
            self.worker_a._create_incident(ThreatLevel.MEDIUM, "input_fuzzing", "d", "203.0.113.5", f"u{n}", "e", {})
        levels = sorted(i.threat_level.value for i in self.worker_b.active_threats.values())
        self.assertEqual(levels, ["critical", "medium"])

    # ---- keys are site-prefixed -----------------------------------------------------------

    def test_another_site_does_not_see_this_sites_events(self):
        # The SAME monitor object serves two sites in turn (one gunicorn worker, several sites,
        # one process-wide singleton): the site prefix must be applied at use, not at construction.
        self._validation_error(self.worker_a)
        original = frappe.local.conf.get("db_name")
        frappe.local.conf["db_name"] = f"other_{secrets.token_hex(3)}"  # the site prefix is the db name
        try:
            self.assertEqual(len(self.worker_a.sliding_windows["validation_errors"]), 0)
            self._validation_error(self.worker_a)
            self._validation_error(self.worker_a)
            self.assertEqual(len(self.worker_a.sliding_windows["validation_errors"]), 2)
            self.state.clear()
        finally:
            frappe.local.conf["db_name"] = original
        self.assertEqual(len(self.worker_a.sliding_windows["validation_errors"]), 1, "this site is untouched")

    # ---- an oversize request feeds the monitor --------------------------------------------

    @contextlib.contextmanager
    def _request_with_length(self, length):
        headers = {"Content-Length": str(length)}
        environ = EnvironBuilder(method="POST", headers=headers, environ_base={"REMOTE_ADDR": "203.0.113.9"}).get_environ()
        environ["CONTENT_LENGTH"] = str(length)
        had_request = hasattr(frappe.local, "request")
        original = getattr(frappe.local, "request", None)
        frappe.local.request = Request(environ)  # Mock justified: execution context, a real request
        try:
            yield
        finally:
            if had_request:
                frappe.local.request = original  # Mock justified: restore
            else:
                del frappe.local.request

    @contextlib.contextmanager
    def _as_the_process_monitor(self, monitor):
        original = security_monitoring._security_monitor
        security_monitoring._security_monitor = monitor
        try:
            yield
        finally:
            security_monitoring._security_monitor = original

    def _oversize_call(self, framework, profile, operation_key="verenigingen.api.ep"):
        with self.assertRaises(VValidationError):
            framework.validate_request_size(profile, operation_key)

    def test_an_oversize_request_is_visible_to_every_worker(self):
        framework = asf.get_security_framework()
        profile = framework.get_security_profile(asf.SecurityLevel.MEDIUM)
        size = profile.max_request_size + 1
        with self._as_the_process_monitor(self.worker_a), self._request_with_length(size):
            self._oversize_call(framework, profile)
        (event,) = self.worker_b.sliding_windows["validation_errors"]
        self.assertEqual(event["endpoint"], "verenigingen.api.ep")
        self.assertEqual(event["ip_address"], "203.0.113.9")
        self.assertEqual(event["details"]["reason"], "request_too_large")
        self.assertEqual(event["details"]["content_length"], size)
        self.assertEqual(event["details"]["max_request_size"], profile.max_request_size)
        for other in ("auth_failures", "csrf_failures", "rate_limit_violations"):
            self.assertEqual(len(self.worker_b.sliding_windows[other]), 0, other)

    def test_a_request_within_the_limit_is_not_a_security_event(self):
        framework = asf.get_security_framework()
        profile = framework.get_security_profile(asf.SecurityLevel.MEDIUM)
        with self._as_the_process_monitor(self.worker_a), self._request_with_length(profile.max_request_size):
            self.assertTrue(framework.validate_request_size(profile, "verenigingen.api.ep"))
        self.assertEqual(len(self.worker_b.sliding_windows["validation_errors"]), 0)

    def test_oversize_requests_across_workers_open_an_input_fuzzing_incident(self):
        framework = asf.get_security_framework()
        profile = framework.get_security_profile(asf.SecurityLevel.MEDIUM)
        size = profile.max_request_size + 1
        for worker in (self.worker_a, self.worker_b, self.worker_a):
            with self._as_the_process_monitor(worker), self._request_with_length(size):
                self._oversize_call(framework, profile)
        self.assertEqual([i.incident_type for i in self.worker_b.incidents], ["input_fuzzing"])

    def test_the_decorator_names_the_endpoint_for_an_oversize_request(self):
        endpoint = standard_api(_guarded_endpoint_4433)
        framework = asf.get_security_framework()
        size = framework.get_security_profile(asf.SecurityLevel.MEDIUM).max_request_size + 1
        with self._as_the_process_monitor(self.worker_a), self._request_with_length(size):
            with self.assertRaises(VValidationError):
                endpoint()
        (event,) = self.worker_b.sliding_windows["validation_errors"]
        self.assertEqual(
            event["endpoint"], f"{_guarded_endpoint_4433.__module__}.{_guarded_endpoint_4433.__name__}"
        )

    # ---- a store failure never changes the refusal ----------------------------------------

    def _refusal_channels_4433(self, call):
        before_log = frappe.db.count("Error Log")
        with self.assertRaises(Exception) as caught:
            call()
        exc = caught.exception
        return {
            "type": type(exc).__name__,
            "message": str(exc),
            "http_status": getattr(exc, "http_status_code", None),
            "error_log_rows": frappe.db.count("Error Log") - before_log,
        }

    def test_a_redis_failure_never_changes_the_refusal_and_is_logged_visibly(self):
        self.expectErrorLog("Security monitor feed failed")
        framework = asf.get_security_framework()
        profile = framework.get_security_profile(asf.SecurityLevel.MEDIUM)
        size = profile.max_request_size + 1
        frappe.cache.delete_value(FAILURE_DEDUP_KEY)
        self.addCleanup(frappe.cache.delete_value, FAILURE_DEDUP_KEY)
        with self._as_the_process_monitor(self.worker_a), self._request_with_length(size):
            healthy = self._refusal_channels_4433(lambda: framework.validate_request_size(profile, "verenigingen.api.ep"))
            frappe.cache.delete_value(FAILURE_DEDUP_KEY)
            # Mock justified: a Redis outage, injected at the client for the monitor's pipelines only
            with patch.object(frappe.cache, "pipeline", side_effect=RedisConnectionError("redis down")):
                broken = self._refusal_channels_4433(lambda: framework.validate_request_size(profile, "verenigingen.api.ep"))
        self.assertEqual(broken["type"], "ValidationError", "the caller still gets its own refusal")
        self.assertEqual(broken["message"], healthy["message"])
        self.assertEqual(broken["http_status"], healthy["http_status"])
        self.assertEqual(broken["error_log_rows"], 1, "the failure is logged once, not swallowed silently")
        self.assertEqual(healthy["error_log_rows"], 0)
        self.assertIsNotNone(frappe.db.get_value("Error Log", {"method": "Security monitor feed failed"}, "name"))

    def test_a_redis_failure_still_writes_the_audit_row_of_the_refusal(self):
        self.expectErrorLog("Security monitor feed failed")
        frappe.cache.delete_value(FAILURE_DEDUP_KEY)
        self.addCleanup(frappe.cache.delete_value, FAILURE_DEDUP_KEY)
        # Mock justified: a Redis outage, injected at the client
        with patch.object(frappe.cache, "pipeline", side_effect=RedisConnectionError("redis down")):
            self.worker_a.record_security_event(
                MonitoringMetric.VALIDATION_ERRORS, user="alice@example.com", endpoint="ep.one", ip_address="203.0.113.5"
            )
        self.assertEqual([e["event_type"] for e in self.worker_a.audit_logger.events], ["validation_failed"])
