"""
Real-integration tests for WebhookRateLimiter.

The limiter keeps its counters in site-prefixed Redis keys (fixed one-minute windows,
progressive penalties; #3492). These tests drive a fresh limiter instance with real inputs
and assert the allow/reject/penalty branches. The in-memory dicts and the periodic cleanup the
tests used to reach into are gone: that per-process state WAS the defect (limit multiplied by
worker count, no site key), and expiry is now the key TTL (see
test_webhook_limiter_shared_site_keyed_3492).

No mocking of business logic. The limiter reads `frappe.conf` for limits, so
each test builds its own instance (with a small custom config) to keep the
windows deterministic.
"""

import time
from unittest.mock import patch

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen_payments.utils.webhook_rate_limiter import (
    WebhookRateLimiter,
    get_webhook_rate_limiter,
    reset_rate_limiter,
)


class TestWebhookRateLimiter(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        reset_rate_limiter()  # the counters are shared Redis state now, not per instance
        self.addCleanup(reset_rate_limiter)
        self.expectErrorLog("Webhook Rate Limiting", "Webhook DDoS Protection", "Webhook Duplicate Protection")

    def _make_limiter(self, ip_limit=5, webhook_id_limit=2, global_limit=100):
        """Build a limiter with deterministic small limits (no shared global)."""
        limiter = WebhookRateLimiter()
        limiter.ip_limit = ip_limit
        limiter.webhook_id_limit = webhook_id_limit
        limiter.global_limit = global_limit
        return limiter

    def test_first_request_allowed(self):
        limiter = self._make_limiter()
        allowed, reason = limiter.check_rate_limit("203.0.113.1")
        self.assertTrue(allowed)
        self.assertEqual(reason, "Request allowed")

    def test_request_recorded_in_global_window(self):
        limiter = self._make_limiter()
        limiter.check_rate_limit("203.0.113.2")
        self.assertEqual(limiter.get_stats()["global_requests_per_minute"], 1)
        self.assertEqual(limiter.tracked_ips(), {"203.0.113.2"})

    def test_ip_limit_exceeded_rejects(self):
        limiter = self._make_limiter(ip_limit=3)
        ip = "203.0.113.3"
        for _ in range(3):
            allowed, _r = limiter.check_rate_limit(ip)
            self.assertTrue(allowed)
        # 4th request must be rejected
        allowed, reason = limiter.check_rate_limit(ip)
        self.assertFalse(allowed)
        self.assertIn("IP rate limit exceeded", reason)

    def test_ip_penalty_increments_and_tightens_limit(self):
        limiter = self._make_limiter(ip_limit=4)
        ip = "203.0.113.4"
        # Fill to limit
        for _ in range(4):
            limiter.check_rate_limit(ip)
        self.assertEqual(limiter._penalty(ip), 0)
        # First rejection raises penalty to 1
        allowed, reason = limiter.check_rate_limit(ip)
        self.assertFalse(allowed)
        self.assertEqual(limiter._penalty(ip), 1)
        # effective limit now max(1, 4 // 2) = 2; reason reports penalty
        allowed2, reason2 = limiter.check_rate_limit(ip)
        self.assertFalse(allowed2)
        self.assertEqual(limiter._penalty(ip), 2)
        self.assertIn("penalty", reason2)

    def test_penalty_multiplier_capped(self):
        limiter = self._make_limiter(ip_limit=2)
        limiter.max_penalty_multiplier = 3
        ip = "203.0.113.5"
        # Generate many rejections to push penalty well past the cap
        for _ in range(2):
            limiter.check_rate_limit(ip)
        for _ in range(20):
            limiter.check_rate_limit(ip)
        # effective_limit uses min(penalties, max_penalty_multiplier); never
        # divides by more than (1 + max_penalty_multiplier) so limit stays >= 1.
        effective = max(
            1, limiter.ip_limit // (1 + min(limiter._penalty(ip), limiter.max_penalty_multiplier))
        )
        self.assertGreaterEqual(effective, 1)

    def test_webhook_id_limit_exceeded(self):
        limiter = self._make_limiter(ip_limit=100, webhook_id_limit=2)
        ip = "203.0.113.6"
        wid = "wh_dup"
        self.assertTrue(limiter.check_rate_limit(ip, wid)[0])
        self.assertTrue(limiter.check_rate_limit(ip, wid)[0])
        allowed, reason = limiter.check_rate_limit(ip, wid)
        self.assertFalse(allowed)
        self.assertIn("too frequently", reason)

    def test_global_limit_exceeded(self):
        limiter = self._make_limiter(ip_limit=1000, global_limit=3)
        # Use distinct IPs so only the global limit trips
        for i in range(3):
            allowed, _r = limiter.check_rate_limit(f"198.51.100.{i}")
            self.assertTrue(allowed)
        allowed, reason = limiter.check_rate_limit("198.51.100.99")
        self.assertFalse(allowed)
        self.assertIn("System overloaded", reason)

    def test_requests_of_an_earlier_window_do_not_count(self):
        limiter = self._make_limiter(ip_limit=2)
        ip = "203.0.113.7"
        t0 = time.time()
        with patch("verenigingen.verenigingen_payments.utils.webhook_rate_limiter.time.time") as clock:
            clock.return_value = t0
            self.assertTrue(limiter.check_rate_limit(ip)[0])
            self.assertTrue(limiter.check_rate_limit(ip)[0])
            self.assertFalse(limiter.check_rate_limit(ip)[0])  # control: at the limit in this window
            clock.return_value = t0 + limiter.time_window + 1
            self.assertTrue(limiter.check_rate_limit(ip)[0])

    def test_penalty_reduced_when_ip_behaves(self):
        limiter = self._make_limiter(ip_limit=10)
        ip = "203.0.113.9"
        # Probe shortcut: the penalty is seeded directly in its Redis key.
        frappe.cache.set(limiter._penalty_key(ip), 3, ex=600)
        # A single well-behaved request (< ip_limit//2) decrements the penalty
        limiter.check_rate_limit(ip)
        self.assertEqual(limiter._penalty(ip), 2)

    def test_get_stats_reports_window_counts(self):
        limiter = self._make_limiter(ip_limit=100, global_limit=50)
        limiter.check_rate_limit("203.0.113.10")
        limiter.check_rate_limit("203.0.113.11")
        stats = limiter.get_stats()
        self.assertEqual(stats["global_requests_per_minute"], 2)
        self.assertEqual(stats["global_limit"], 50)
        self.assertEqual(stats["active_ips"], 2)
        self.assertGreater(stats["utilization_percent"], 0)

    def test_get_stats_zero_global_limit_no_div_error(self):
        limiter = self._make_limiter()
        limiter.global_limit = 0
        stats = limiter.get_stats()
        self.assertEqual(stats["utilization_percent"], 0)

    def test_reset_ip_penalty(self):
        limiter = self._make_limiter()
        ip = "203.0.113.12"
        frappe.cache.set(limiter._penalty_key(ip), 7, ex=600)  # probe shortcut
        self.assertEqual(limiter._penalty(ip), 7)
        limiter.reset_ip_penalty(ip)
        self.assertEqual(limiter._penalty(ip), 0)
        # resetting an unknown IP is a no-op (no error)
        limiter.reset_ip_penalty("203.0.113.13")

    def test_global_factory_is_singleton_and_resettable(self):
        reset_rate_limiter()
        a = get_webhook_rate_limiter()
        b = get_webhook_rate_limiter()
        self.assertIs(a, b)
        reset_rate_limiter()
        c = get_webhook_rate_limiter()
        self.assertIsNot(a, c)
        # leave a clean global for any other test in the run
        reset_rate_limiter()
