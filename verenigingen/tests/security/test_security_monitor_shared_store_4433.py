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
import json
import os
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
from verenigingen.utils.security.security_monitor_state import SharedMonitorState, shared_site_key
from verenigingen.utils.security.security_monitoring import (
    MonitoringMetric,
    SecurityIncident,
    SecurityMonitor,
    ThreatLevel,
)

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
        # The broad except in `_feed_security_monitor` alone would also give the same refusal; what
        # only the monitor's own fail-open does is still write the audit row of the broken run.
        self.assertEqual(
            [e["event_type"] for e in self.worker_a.audit_logger.events],
            ["validation_failed", "validation_failed"],
            "one audit row for the healthy refusal and one for the refusal during the outage",
        )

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

    # ---- review round: second commit ------------------------------------------------------

    def _open(self, worker, level, user, **fields):
        worker._create_incident(level, "csrf_attack", "d", "203.0.113.5", user, "e", {})
        return list(worker.incidents)[-1].incident_id

    # 1. history cap below the active cap
    def test_r2_trimming_history_keeps_the_body_of_an_incident_that_is_still_open(self):
        for worker in (self.worker_a, self.worker_b):
            worker.MAX_INCIDENTS = 3
            worker.MAX_ACTIVE_THREATS = 10
        self._open(self.worker_a, ThreatLevel.CRITICAL, "first")
        for n in range(3):
            self._open(self.worker_a, ThreatLevel.MEDIUM, f"m{n}")
        levels = sorted(i.threat_level.value for i in self.worker_b.active_threats.values())
        self.assertEqual(levels, ["critical", "medium", "medium", "medium"])
        self.assertEqual(self.worker_b.get_security_dashboard()["threat_summary"]["critical"], 1)
        self.assertEqual(len(self.worker_b.incidents), 3, "the history itself is still capped")

    # ---- round 3: the life of an incident body is exact -----------------------------------

    def _small_caps(self, history, active):
        for worker in (self.worker_a, self.worker_b):
            worker.MAX_INCIDENTS = history
            worker.MAX_ACTIVE_THREATS = active

    def _body_ids(self):
        from verenigingen.utils.security.security_monitor_state import _pipeline_run

        store = self.state._incidents
        return {b.decode() for b in _pipeline_run(lambda p: p.hkeys(store.bodies_key))[0]}

    def _referenced_ids(self):
        from verenigingen.utils.security.security_monitor_state import _pipeline_run

        store = self.state._incidents
        history = _pipeline_run(lambda p: p.lrange(store.order_key, 0, -1))[0]
        active = _pipeline_run(lambda p: p.hkeys(store.active_key))[0]
        return {i.decode() for i in history} | {i.decode() for i in active}

    def test_r3_a_flood_at_equal_caps_leaves_no_unreferenced_body(self):
        self._small_caps(3, 3)
        for n in range(30):
            self._open(self.worker_a, ThreatLevel.HIGH, f"flood{n}")
        bodies = self._body_ids()
        self.assertLessEqual(len(bodies), 3, f"bodies beyond MAX_INCIDENTS: {len(bodies)}")
        self.assertEqual(bodies - self._referenced_ids(), set(), "every body is in history or active")
        self.assertEqual(len(self.worker_b.incidents), 3)
        self.assertEqual(len(self.worker_b.active_threats), 3)

    def test_r3_a_flood_with_a_history_below_the_active_cap_keeps_open_bodies_only_while_open(self):
        self._small_caps(3, 2)
        for n in range(30):
            self._open(self.worker_a, ThreatLevel.HIGH, f"flood{n}")
        self.assertEqual(self._body_ids() - self._referenced_ids(), set())
        self.assertLessEqual(len(self._body_ids()), 3)

    def test_r3_resolving_an_incident_trimmed_from_history_deletes_its_body(self):
        self._small_caps(3, 10)
        first = self._open(self.worker_a, ThreatLevel.HIGH, "first")
        for n in range(3):
            self._open(self.worker_a, ThreatLevel.MEDIUM, f"m{n}")
        self.assertIn(first, self._body_ids(), "still open, so its body is kept after the trim")
        self.worker_b.resolve_incident(first, "done")
        self.assertNotIn(first, self._body_ids(), "trimmed from history and now closed")
        self.assertEqual(self._body_ids() - self._referenced_ids(), set())

    def test_r3_resolving_an_incident_still_in_history_keeps_its_body_resolved(self):
        self._small_caps(10, 10)
        incident = self._open(self.worker_a, ThreatLevel.HIGH, "kept")
        self.worker_b.resolve_incident(incident, "done")
        history = {i.incident_id: i for i in self.worker_a.incidents}
        self.assertTrue(history[incident].resolved, "control: the history still shows it, resolved")
        self.assertIn(incident, self._body_ids())

    # a decode failure and a feed failure of the same exception type do not mask each other
    def test_r3_a_decode_error_does_not_mask_a_feed_failure_of_the_same_type(self):
        from verenigingen.utils.security.api_security_framework import _log_monitor_feed_failure_once

        self.expectErrorLog("Security monitor feed failed")
        self.expectErrorLog("Security monitor unreadable entry")
        dedup = ("security_monitor_feed_failure_logged:TypeError", "security_monitor_feed_failure_logged:Security monitor unreadable entry:TypeError")
        for key in dedup:
            frappe.cache.delete_value(key)
            self.addCleanup(frappe.cache.delete_value, key)
        before = lambda title: frappe.db.count("Error Log", {"method": title})
        feed0, decode0 = before("Security monitor feed failed"), before("Security monitor unreadable entry")
        try:
            raise TypeError("decode")
        except TypeError:
            _log_monitor_feed_failure_once("unreadable shared monitor entry", "x", title="Security monitor unreadable entry")
        try:
            raise TypeError("feed")
        except TypeError:
            _log_monitor_feed_failure_once("VALIDATION_ERRORS", "ep")
        self.assertEqual(before("Security monitor unreadable entry"), decode0 + 1)
        self.assertEqual(before("Security monitor feed failed"), feed0 + 1, "the real feed failure is logged")

    # 2. unreadable bodies
    UNREADABLE_DEDUP_KEY = "security_monitor_feed_failure_logged:Security monitor unreadable entry:JSONDecodeError"

    def _reset_unreadable_dedup(self):
        frappe.cache.delete_value(self.UNREADABLE_DEDUP_KEY)
        self.addCleanup(frappe.cache.delete_value, self.UNREADABLE_DEDUP_KEY)

    def _raw_put(self, key, field, raw):
        from verenigingen.utils.security.security_monitor_state import _pipeline_run

        _pipeline_run(lambda p: p.hset(key, field, raw))

    def test_r2_an_unreadable_body_neither_breaks_writes_nor_reads(self):
        from verenigingen.utils.security.security_monitor_state import _pipeline_run

        self.expectErrorLog("Security monitor unreadable entry")
        self._reset_unreadable_dedup()
        good = self._open(self.worker_a, ThreatLevel.HIGH, "good")
        store = self.state._incidents
        body = json.loads(_pipeline_run(lambda p: p.hget(store.bodies_key, good))[0])
        body["field_from_a_newer_version"] = 1  # another version's dataclass
        self._raw_put(store.bodies_key, good, json.dumps(body))
        self._raw_put(store.bodies_key, "SEC_corrupt", "{not json")
        self._raw_put(store.active_key, "SEC_corrupt", 1)
        _pipeline_run(lambda p: p.rpush(self.worker_a.sliding_windows["validation_errors"].key, "{not json"))
        self._validation_error(self.worker_b)  # must not raise
        dashboard = self.worker_a.get_security_dashboard()
        self.assertEqual([i["incident_id"] for i in dashboard["active_incidents"]], [good])
        self.assertEqual(dashboard["active_incidents"][0]["user"], "good", "the newer body is still read")
        self.assertEqual(len(list(self.worker_a.sliding_windows["validation_errors"])), 1, "the corrupt event is skipped")

    def test_r2_an_unreadable_entry_does_not_stop_the_audit_row(self):
        self.expectErrorLog("Security monitor unreadable entry")
        self._reset_unreadable_dedup()
        from verenigingen.utils.security.security_monitor_state import _pipeline_run

        _pipeline_run(lambda p: p.rpush(self.worker_a.sliding_windows["validation_errors"].key, "{not json"))
        self.worker_a.record_security_event(
            MonitoringMetric.VALIDATION_ERRORS, user="u@example.com", endpoint="e", ip_address="203.0.113.5"
        )
        self.assertEqual([e["event_type"] for e in self.worker_a.audit_logger.events], ["validation_failed"])

    # 3. eviction does not read the bodies
    def test_r2_eviction_at_the_cap_reads_no_incident_body(self):
        for n in range(5):
            self._open(self.worker_a, ThreatLevel.LOW, f"l{n}")
        self.worker_a.MAX_ACTIVE_THREATS = 5
        store = self.state._incidents
        with patch.object(type(store), "bodies", side_effect=AssertionError("bodies read")):
            self.worker_a._create_incident(ThreatLevel.HIGH, "csrf_attack", "d", "203.0.113.5", "h", "e", {})
        self.assertEqual(len(self.worker_b.active_threats), 5)
        levels = sorted(i.threat_level.value for i in self.worker_b.active_threats.values())
        self.assertEqual(levels, ["high", "low", "low", "low", "low"], "a LOW went, the HIGH stayed")

    def test_r2_an_out_of_window_incident_is_evicted_before_an_in_window_low(self):
        from datetime import timedelta

        from frappe.utils import get_datetime

        self.worker_a.MAX_ACTIVE_THREATS = 2
        stale = SecurityIncident(
            incident_id="SEC_old_1",
            timestamp=get_datetime() - timedelta(hours=SecurityMonitor.ACTIVE_INCIDENT_WINDOW_HOURS + 5),
            threat_level=ThreatLevel.CRITICAL,
            incident_type="brute_force_attack",
            description="d",
            source_ip="203.0.113.5",
            user="old",
            endpoint="e",
            details={},
        )
        self.worker_a.incidents.append(stale)
        self.worker_a.active_threats[stale.incident_id] = stale
        fresh_low = self._open(self.worker_a, ThreatLevel.LOW, "l")
        fresh_high = self._open(self.worker_a, ThreatLevel.HIGH, "h")
        self.assertEqual(sorted(self.worker_b.active_threats.keys()), sorted([fresh_low, fresh_high]))

    # 4. nothing slow runs while the lock is held
    def test_r2_audit_and_enqueue_run_after_the_lock_is_released(self):
        lock_key = shared_site_key(self.namespace, "lock")
        seen = {}

        class LockAwareAudit(RecordingAuditLogger):
            def log_event(inner, *args, **kwargs):
                seen["audit_while_locked"] = frappe.cache.get(lock_key) is not None
                return super().log_event(*args, **kwargs)

        self.worker_a.audit_logger = LockAwareAudit()
        self._open(self.worker_a, ThreatLevel.CRITICAL, "c")
        self.assertIs(seen["audit_while_locked"], False)

        def fake_enqueue(*args, **kwargs):
            seen["enqueue_while_locked"] = frappe.cache.get(lock_key) is not None

        with patch.object(frappe, "enqueue", fake_enqueue):  # Mock justified: no RQ job is wanted
            self.worker_a._create_incident(ThreatLevel.LOW, "performance_anomaly", "d", "u", "s", "e", {})
        self.assertIs(seen["enqueue_while_locked"], False)

    def test_r2_a_slow_audit_insert_cannot_outlive_the_lock(self):
        import time

        class SlowAudit(RecordingAuditLogger):
            def log_event(inner, *args, **kwargs):
                time.sleep(1.6)  # longer than the 1s lock timeout patched below
                return super().log_event(*args, **kwargs)

        self.worker_a.audit_logger = SlowAudit()
        with patch.object(state_module, "LOCK_TIMEOUT_SECONDS", 1):
            self._open(self.worker_a, ThreatLevel.HIGH, "u")  # raised LockNotOwnedError before the fix
        self.assertEqual(len(self.worker_a.audit_logger.events), 1)
        self.assertEqual(len(self.worker_b.active_threats), 1)

    # 5. a TTL on every key
    def test_r2_every_key_the_module_writes_has_a_ttl(self):
        for metric in MonitoringMetric:
            if metric.value in ("auth_failures", "rate_limit_violations", "csrf_failures", "validation_errors"):
                for n in range(3):
                    self.worker_a.record_security_event(
                        metric, user="t@example.com", endpoint="e", ip_address="203.0.113.5", audit=False
                    )
        self.worker_a.record_api_call("e", "t@example.com", 0.1, "ok")
        for level in ThreatLevel:
            self.worker_a._create_incident(level, "x", "d", "203.0.113.5", f"u-{level.value}", "e", {})
        self.worker_a._create_incident(ThreatLevel.MEDIUM, "input_fuzzing", "d", "203.0.113.5", "m", "e", {})
        keys = frappe.cache.keys(shared_site_key(self.namespace, "*"))
        self.assertGreaterEqual(len(keys), 14, f"expected every key kind to exist: {keys}")
        self.assertEqual({k: frappe.cache.ttl(k) for k in keys if not 0 < frappe.cache.ttl(k)}, {})

    # 6. dict facades
    def test_r2_the_mapping_facades_work_with_dict_and_clear(self):
        incident_id = self._open(self.worker_a, ThreatLevel.HIGH, "u")
        self.assertEqual(list(dict(self.worker_b.active_threats)), [incident_id])
        self._validation_error(self.worker_a)
        window = self.worker_b.sliding_windows["validation_errors"]
        window.clear()
        self.assertEqual(len(window), 0)

    # 8. real processes
    def test_r2_concurrent_processes_open_exactly_one_incident(self):
        processes, per_process = 6, 12
        site, sites_path = frappe.local.site, frappe.local.sites_path
        namespace = self.namespace
        gate = os.pipe()
        children = []
        for n in range(processes):
            pid = os.fork()
            if pid == 0:  # child: own frappe context, own Redis connection, no database
                code = 1
                try:
                    os.close(gate[1])
                    frappe.init(site, sites_path=sites_path)
                    monitor = SecurityMonitor(
                        SharedMonitorState(
                            SecurityMonitor.WINDOW_SIZES, SecurityMonitor.MAX_METRICS_HISTORY, namespace
                        )
                    )
                    monitor.audit_logger = RecordingAuditLogger()
                    monitor.thresholds["validation_errors_per_minute"] = 3
                    os.read(gate[0], 1)  # released together
                    for k in range(per_process):
                        monitor.record_security_event(
                            MonitoringMetric.VALIDATION_ERRORS,
                            user="race@example.com",
                            endpoint=f"e{n}-{k}",  # distinct, so no endpoint_probing incident
                            ip_address="203.0.113.5",
                            audit=False,
                        )
                    code = 0
                finally:
                    os._exit(code)
            children.append(pid)
        os.close(gate[0])
        os.write(gate[1], b"x" * processes)
        os.close(gate[1])
        codes = [os.waitpid(pid, 0)[1] for pid in children]
        self.assertEqual(codes, [0] * processes, "every child finished")
        total = processes * per_process
        incidents = list(self.worker_a.incidents)
        self.assertEqual([i.incident_type for i in incidents], ["input_fuzzing"], "one incident, not one per process")
        (incident,) = self.worker_a.active_threats.values()
        self.assertTrue(total - 2 <= incident.occurrence_count <= total, incident.occurrence_count)
