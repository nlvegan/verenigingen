"""#3825: the SecurityMonitor is fed by the real rate-limit refusals and input-validation failures.

`SecurityMonitor.record_security_event` had no production caller, so the monitor's detectors,
incidents and dashboard never saw real traffic. These tests drive the REAL framework paths (a
decorated endpoint, `validate_rate_limits`) and read what the monitor recorded.

Stated injections (nothing else is faked):
- the monitor the feed reaches is a fresh isolated `SecurityMonitor`, swapped in as the process
  singleton and restored afterwards (#630: the real singleton must not be polluted);
- the Critical Operation Rule lookup seam (`RateLimitEngine._get_cor_config`) returns a 1-call
  limit, so no COR row is needed; the counter itself is the real Redis counter;
- `frappe.flags.in_test` is cleared and a real werkzeug request installed for the rate-limit
  tests: the engine skips rate limiting under `in_test`, and without a request the context is not
  INTERACTIVE;
- the detector thresholds on the isolated monitor are lowered to 3 so a handful of real
  refusals trips them (the detector code and the incident merge rules are the real ones).
"""

import contextlib
import secrets
from unittest.mock import patch

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.security.security_monitor_test_helpers import make_isolated_security_monitor
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.error_handling import PermissionError as VPermissionError
from verenigingen.utils.error_handling import ValidationError as VValidationError
from verenigingen.utils.security import api_security_framework as asf
from verenigingen.utils.security import security_monitoring
from verenigingen.utils.security.api_security_framework import standard_api
from verenigingen.utils.security.audit_logging import get_audit_logger
from verenigingen.utils.security.rate_limit_engine import get_rate_limit_engine

CLIENT_IP = "203.0.113.7"
FAILURE_DEDUP_KEY = "security_monitor_feed_failure_logged:RuntimeError"
LIMIT_ONE = frappe._dict(rate_limit_calls=1, rate_limit_period_seconds=300, rate_limit_scope="global")


def _guarded_endpoint_3825(text=""):
    """Plain endpoint body; the tests decorate it themselves."""
    return {"ok": True}


def _failing_endpoint_3825(text=""):
    """An endpoint whose OWN logic raises a ValidationError (not a security refusal)."""
    raise frappe.ValidationError("business rule says no")


class TestSecurityMonitorFeed3825(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self._cleanup_test_mocks()  # drops the harness's validate_rate_limits stub (idempotent)
        self.monitor = make_isolated_security_monitor()
        self.monitor.thresholds["rate_limit_violations_per_hour"] = 3
        self.monitor.thresholds["validation_errors_per_minute"] = 3
        original = security_monitoring._security_monitor
        security_monitoring._security_monitor = self.monitor
        self.addCleanup(setattr, security_monitoring, "_security_monitor", original)
        self.framework = asf.get_security_framework()
        self.op_key = f"verenigingen.tests.feed_3825_{secrets.token_hex(4)}"
        self.addCleanup(frappe.cache.delete, f"cor_rate_limit:{frappe.local.site}:interactive:{self.op_key}")

    @contextlib.contextmanager
    def _interactive_request(self, ip=CLIENT_IP):
        """A real werkzeug request from `ip`, with the engine's test bypass off."""
        environ = EnvironBuilder(method="POST", environ_base={"REMOTE_ADDR": ip}).get_environ()
        had_request = hasattr(frappe.local, "request")
        original_request = getattr(frappe.local, "request", None)
        original_in_test = frappe.flags.in_test
        frappe.local.request = Request(environ)  # Mock justified: execution context, a real request
        frappe.flags.in_test = False  # Mock justified: execution context, engine skips under in_test
        try:
            # Mock justified: the COR lookup seam, so no Critical Operation Rule row is committed
            with patch.object(get_rate_limit_engine(), "_get_cor_config", return_value=LIMIT_ONE):
                yield
        finally:
            frappe.flags.in_test = original_in_test  # Mock justified: restore
            if had_request:
                frappe.local.request = original_request  # Mock justified: restore
            else:
                del frappe.local.request

    def _rate_limited_refusals(self, count):
        """Call validate_rate_limits until it has refused `count` times (the first call passes)."""
        profile = self.framework.get_security_profile(asf.SecurityLevel.MEDIUM)
        self.assertTrue(self.framework.validate_rate_limits(profile, self.op_key))
        for _ in range(count):
            with self.assertRaises(VPermissionError):
                self.framework.validate_rate_limits(profile, self.op_key)

    def _window(self, name):
        return list(self.monitor.sliding_windows[name])

    def _incident_types(self):
        return [i.incident_type for i in self.monitor.incidents]

    # ---- rate-limit refusals -------------------------------------------------------------

    def test_a_rate_limit_refusal_is_recorded_as_a_rate_limit_violation(self):
        with self._interactive_request():
            self._rate_limited_refusals(1)
        events = self._window("rate_limit_violations")
        self.assertEqual(len(events), 1, "the one refusal is one event; the allowed call is none")
        self.assertEqual(events[0]["user"], frappe.session.user)
        self.assertEqual(events[0]["endpoint"], self.op_key)
        self.assertEqual(events[0]["ip_address"], CLIENT_IP)
        # Wrong event type (the plausible mis-wiring) would land in another window instead.
        for other in ("auth_failures", "csrf_failures", "validation_errors"):
            self.assertEqual(self._window(other), [], other)

    def test_rate_limit_abuse_incident_forms_at_the_threshold_and_not_before(self):
        with self._interactive_request():
            self._rate_limited_refusals(2)
            self.assertNotIn("rate_limit_abuse", self._incident_types())
            self._rate_limited_refusals_without_the_allowed_call(1)
        self.assertIn("rate_limit_abuse", self._incident_types())
        incident = next(i for i in self.monitor.incidents if i.incident_type == "rate_limit_abuse")
        self.assertEqual(incident.user, frappe.session.user)

    def _rate_limited_refusals_without_the_allowed_call(self, count):
        profile = self.framework.get_security_profile(asf.SecurityLevel.MEDIUM)
        for _ in range(count):
            with self.assertRaises(VPermissionError):
                self.framework.validate_rate_limits(profile, self.op_key)

    def test_a_refusal_through_the_decorator_is_recorded(self):
        endpoint = standard_api(_guarded_endpoint_3825)
        self.op_key = f"{_guarded_endpoint_3825.__module__}.{_guarded_endpoint_3825.__name__}"
        self.addCleanup(frappe.cache.delete, f"cor_rate_limit:{frappe.local.site}:interactive:{self.op_key}")
        frappe.cache.delete(f"cor_rate_limit:{frappe.local.site}:interactive:{self.op_key}")
        with self._interactive_request():
            self.assertEqual(endpoint(), {"ok": True})
            self.assertEqual(self._window("rate_limit_violations"), [], "an allowed call is not an event")
            with self.assertRaises(VPermissionError):
                endpoint()
        events = self._window("rate_limit_violations")
        self.assertEqual([e["endpoint"] for e in events], [self.op_key])

    def _guest_refusal_from(self, ip):
        profile = self.framework.get_security_profile(asf.SecurityLevel.MEDIUM)
        with self._interactive_request(ip):
            with self.assertRaises(VPermissionError):
                self.framework.validate_rate_limits(profile, self.op_key)

    def _as_guest_with_first_call_used(self):
        profile = self.framework.get_security_profile(asf.SecurityLevel.MEDIUM)
        with self._interactive_request():
            self.framework.validate_rate_limits(profile, self.op_key)  # uses the 1-call limit
        frappe.set_user("Guest")
        self.addCleanup(frappe.set_user, "Administrator")

    def test_guests_from_many_ips_hitting_a_limit_are_not_one_abuser(self):
        self._as_guest_with_first_call_used()
        for n in range(3):  # the isolated monitor's threshold is 3
            self._guest_refusal_from(f"203.0.113.{10 + n}")
        self.assertEqual(len(self._window("rate_limit_violations")), 3, "control: all three were fed")
        self.assertNotIn("rate_limit_abuse", self._incident_types())

    def test_one_guest_ip_repeating_refusals_is_still_abuse(self):
        self._as_guest_with_first_call_used()
        for _ in range(3):
            self._guest_refusal_from("203.0.113.50")
        self.assertIn("rate_limit_abuse", self._incident_types())

    # ---- audit rows ----------------------------------------------------------------------

    def _audit_rows(self, event_type):
        return frappe.db.count("API Audit Log", {"event_type": event_type})

    def test_a_rate_limit_refusal_writes_exactly_one_audit_row(self):
        # The real audit logger on the monitor: the double write is only visible in real rows.
        self.monitor.audit_logger = get_audit_logger()
        before = self._audit_rows("rate_limit_exceeded")
        with self._interactive_request():
            self._rate_limited_refusals(1)
        self.assertEqual(self._audit_rows("rate_limit_exceeded") - before, 1)
        self.assertEqual(len(self._window("rate_limit_violations")), 1, "and the monitor still got it")

    def test_a_validation_failure_is_audited_as_validation_failed(self):
        self.monitor.audit_logger = get_audit_logger()
        before = {t: self._audit_rows(t) for t in ("validation_failed", "data_modification")}
        with self.assertRaises(VValidationError):
            standard_api(_guarded_endpoint_3825)(text=self._too_long())
        self.assertEqual(self._audit_rows("validation_failed") - before["validation_failed"], 1)
        self.assertEqual(self._audit_rows("data_modification"), before["data_modification"])

    # ---- input validation failures -------------------------------------------------------

    def _too_long(self):
        return "x" * (self.framework.input_validator.get_max_length(asf.OperationType.REPORTING) + 1)

    def test_an_input_validation_failure_is_recorded_as_a_validation_error(self):
        endpoint = standard_api(_guarded_endpoint_3825)
        with self.assertRaises(VValidationError):
            endpoint(text=self._too_long())
        events = self._window("validation_errors")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["user"], frappe.session.user)
        self.assertEqual(
            events[0]["endpoint"], f"{_guarded_endpoint_3825.__module__}.{_guarded_endpoint_3825.__name__}"
        )
        for other in ("auth_failures", "csrf_failures", "rate_limit_violations"):
            self.assertEqual(self._window(other), [], other)

    def test_input_fuzzing_incident_forms_at_the_threshold_and_not_before(self):
        endpoint = standard_api(_guarded_endpoint_3825)
        for _ in range(2):
            with self.assertRaises(VValidationError):
                endpoint(text=self._too_long())
        self.assertNotIn("input_fuzzing", self._incident_types())
        with self.assertRaises(VValidationError):
            endpoint(text=self._too_long())
        self.assertIn("input_fuzzing", self._incident_types())

    def test_a_valid_call_and_the_endpoints_own_validation_error_are_not_security_events(self):
        self.assertEqual(standard_api(_guarded_endpoint_3825)(text="fine"), {"ok": True})
        with self.assertRaises(frappe.ValidationError):
            standard_api(_failing_endpoint_3825)(text="fine")
        self.assertEqual(self._window("validation_errors"), [])
        self.assertEqual(self.monitor.incidents, [])

    # ---- the feed must never change or break the request it observes ---------------------

    def _channels(self, call):
        """Everything a caller can observe about a refused request."""
        before_log = frappe.db.count("Error Log")
        before_messages = len(frappe.local.message_log)
        with self.assertRaises(Exception) as caught:
            call()
        exc = caught.exception
        return {
            "type": type(exc).__name__,
            "message": str(exc),
            "http_status": getattr(exc, "http_status_code", None),
            "message_log": len(frappe.local.message_log) - before_messages,
            "error_log_rows": frappe.db.count("Error Log") - before_log,
        }

    def test_the_feed_changes_no_response_channel_of_a_refused_request(self):
        endpoint = standard_api(_guarded_endpoint_3825)
        long_text = self._too_long()
        observed = self._channels(lambda: endpoint(text=long_text))
        # Mock justified: an inert monitor is the reference the recording run is compared to
        with patch.object(self.monitor, "record_security_event"):
            reference = self._channels(lambda: endpoint(text=long_text))
        self.assertEqual(observed, reference)
        self.assertEqual(len(self._window("validation_errors")), 1, "the recording run did feed")

    def test_the_rate_limit_refusal_is_identical_with_the_feed_on_and_off(self):
        profile = self.framework.get_security_profile(asf.SecurityLevel.MEDIUM)
        with self._interactive_request():
            self.framework.validate_rate_limits(profile, self.op_key)
            observed = self._channels(lambda: self.framework.validate_rate_limits(profile, self.op_key))
            # Mock justified: an inert monitor is the reference the recording run is compared to
            with patch.object(self.monitor, "record_security_event"):
                reference = self._channels(lambda: self.framework.validate_rate_limits(profile, self.op_key))
        # The counter message names the count, which differs by construction (2/1 vs 3/1).
        observed.pop("message"), reference.pop("message")
        self.assertEqual(observed, reference)
        self.assertEqual(len(self._window("rate_limit_violations")), 1)

    def test_a_monitor_that_raises_does_not_break_the_refusal_and_is_logged_once(self):
        self.expectErrorLog("Security monitor feed failed")
        endpoint = standard_api(_guarded_endpoint_3825)
        frappe.cache.delete_value(FAILURE_DEDUP_KEY)
        self.addCleanup(frappe.cache.delete_value, FAILURE_DEDUP_KEY)
        before = frappe.db.count("Error Log", {"method": "Security monitor feed failed"})
        # Mock justified: the monitor is made to fail (the fault the feed must survive); the
        # log_error spy wraps the real writer and counts how often the feed asks for a row.
        with patch.object(
            self.monitor, "record_security_event", side_effect=RuntimeError("monitor down")
        ) as monitor_call, patch.object(frappe, "log_error", wraps=frappe.log_error) as log_spy:
            for _ in range(2):
                with self.assertRaises(VValidationError) as caught:
                    endpoint(text=self._too_long())
                self.assertIn("Text too long", str(caught.exception), "the ORIGINAL refusal reaches the caller")
        self.assertEqual(monitor_call.call_count, 2, "both refusals reached the (failing) monitor")
        feed_logs = [c for c in log_spy.call_args_list if c.kwargs.get("title") == "Security monitor feed failed"]
        self.assertEqual(len(feed_logs), 1, "logged once per window, not once per refused request")
        self.assertGreaterEqual(frappe.db.count("Error Log", {"method": "Security monitor feed failed"}), before + 1)

    def test_the_feed_adds_no_commit(self):
        endpoint = standard_api(_guarded_endpoint_3825)
        # Mock justified: a spy (wraps the real commit) to count calls
        with patch.object(frappe.db, "commit", wraps=frappe.db.commit) as commit_spy:
            with self.assertRaises(VValidationError):
                endpoint(text=self._too_long())
            with self._interactive_request():
                self._rate_limited_refusals(1)
        self.assertEqual(commit_spy.call_count, 0)
        self.assertEqual(len(self._window("validation_errors")), 1)
        self.assertEqual(len(self._window("rate_limit_violations")), 1)
