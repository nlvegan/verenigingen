"""#3492 (rate-limit slice): the webhook limiter's counters are shared across workers and per site.

They were per-process dicts, so the limit was multiplied by the gunicorn worker count and
nothing was keyed on the site. Real Redis, the real limiter. Injections, both stated:
- "two workers" are two ``WebhookRateLimiter`` instances in one process: all state they keep
  is either on the instance (the old design) or in Redis (the fix), so this is what two
  processes see;
- the "second site" is an in-process relabel of ``frappe.local.conf["db_name"]``, the value
  ``make_key`` prefixes with.
"""

import secrets
from unittest.mock import patch

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.site_relabel_3492 import as_other_site_db
from verenigingen.verenigingen_payments.utils.webhook_rate_limiter import (
    WebhookRateLimiter,
    reset_rate_limiter,
)

OTHER_SITE_DB = "other_site_db_3492_wh"


def _ip():
    return f"2001:db8::{secrets.token_hex(2)}"


class TestWebhookLimiterSharedAndSiteKeyed3492(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        reset_rate_limiter()
        self.addCleanup(self._clear_both_sites)
        self.expectErrorLog("Webhook Rate Limiting", "Webhook DDoS Protection", "Webhook Duplicate Protection")

    def _clear_both_sites(self):
        with as_other_site_db(OTHER_SITE_DB):
            reset_rate_limiter()
        reset_rate_limiter()

    def _limiter(self, ip_limit=3, webhook_id_limit=5, global_limit=1000):
        limiter = WebhookRateLimiter()
        limiter.ip_limit = ip_limit
        limiter.webhook_id_limit = webhook_id_limit
        limiter.global_limit = global_limit
        return limiter

    def test_two_workers_share_one_ip_count(self):
        worker_a, worker_b = self._limiter(), self._limiter()
        ip = _ip()
        self.assertTrue(worker_a.check_rate_limit(ip)[0])
        self.assertTrue(worker_b.check_rate_limit(ip)[0])
        self.assertTrue(worker_a.check_rate_limit(ip)[0])
        allowed, reason = worker_b.check_rate_limit(ip)  # 4th overall, first on worker_b's 2nd
        self.assertFalse(allowed, "per-worker counters would each still be under 3")
        self.assertIn("IP rate limit exceeded", reason)

    def test_two_workers_share_the_webhook_id_and_global_counts(self):
        worker_a, worker_b = self._limiter(webhook_id_limit=2), self._limiter(webhook_id_limit=2)
        wid = f"tr_{secrets.token_hex(6)}"
        self.assertTrue(worker_a.check_rate_limit(_ip(), wid)[0])
        self.assertTrue(worker_b.check_rate_limit(_ip(), wid)[0])
        self.assertFalse(worker_a.check_rate_limit(_ip(), wid)[0])

        reset_rate_limiter()
        worker_a, worker_b = self._limiter(global_limit=2), self._limiter(global_limit=2)
        self.assertTrue(worker_a.check_rate_limit(_ip())[0])
        self.assertTrue(worker_b.check_rate_limit(_ip())[0])
        allowed, reason = worker_a.check_rate_limit(_ip())
        self.assertFalse(allowed)
        self.assertIn("System overloaded", reason)

    def test_the_penalty_is_shared_between_workers(self):
        worker_a, worker_b = self._limiter(ip_limit=4), self._limiter(ip_limit=4)
        ip = _ip()
        for _ in range(4):
            worker_a.check_rate_limit(ip)
        self.assertFalse(worker_a.check_rate_limit(ip)[0])  # raises the penalty to 1
        allowed, reason = worker_b.check_rate_limit(ip)
        self.assertFalse(allowed)
        self.assertIn("penalty: 1x", reason, "the other worker must see the first worker's penalty")

    def test_same_ip_on_another_site_does_not_share_the_counter(self):
        limiter, ip = self._limiter(), _ip()
        for _ in range(3):
            self.assertTrue(limiter.check_rate_limit(ip)[0])
        self.assertFalse(limiter.check_rate_limit(ip)[0])  # control: this site is at the limit
        with as_other_site_db(OTHER_SITE_DB):
            self.assertTrue(limiter.check_rate_limit(ip)[0])

    def test_a_rejected_request_is_not_recorded(self):
        limiter, ip = self._limiter(ip_limit=1), _ip()
        self.assertTrue(limiter.check_rate_limit(ip)[0])
        before = limiter.get_stats()["global_requests_per_minute"]
        for _ in range(3):
            self.assertFalse(limiter.check_rate_limit(ip)[0])
        self.assertEqual(limiter.get_stats()["global_requests_per_minute"], before)

    def test_defaults_are_the_ruled_effective_limits(self):
        with patch.dict(frappe.local.conf, {"webhook_rate_limiting": {}}):
            limiter = WebhookRateLimiter()
        self.assertEqual(
            (limiter.ip_limit, limiter.webhook_id_limit, limiter.global_limit), (180, 5, 1800)
        )

    def test_config_overrides_the_defaults(self):
        conf = {"ip_limit_per_minute": 7, "webhook_id_limit_per_minute": 3, "global_limit_per_minute": 11}
        with patch.dict(frappe.local.conf, {"webhook_rate_limiting": conf}):
            limiter = WebhookRateLimiter()
        self.assertEqual((limiter.ip_limit, limiter.webhook_id_limit, limiter.global_limit), (7, 3, 11))

    def test_every_counter_key_has_a_ttl(self):
        limiter, ip = self._limiter(ip_limit=1), _ip()
        limiter.check_rate_limit(ip, f"tr_{secrets.token_hex(4)}")
        limiter.check_rate_limit(ip)  # rejected: creates the penalty key
        keys = frappe.cache.get_keys("webhook_rate_limit:")
        self.assertGreaterEqual(len(keys), 4, keys)  # global, ip, id, penalty
        for key in keys:
            ttl = frappe.cache.ttl(key)
            self.assertTrue(0 < ttl <= 3600, (key, ttl))

    def test_webhook_counter_gets_a_ttl_after_a_crashed_first_hit(self):
        limiter = self._limiter()
        key = limiter._key("global", "", limiter._window_number())
        # Injection: a first hit that died between INCRBY and EXPIRE leaves count 1 with ttl -1.
        frappe.cache.incrby(key, 1)
        self.assertEqual(frappe.cache.ttl(key), -1, "setup: the seeded counter must have no TTL")
        limiter.check_rate_limit(f"2001:db8::{secrets.token_hex(2)}")
        self.assertTrue(0 < frappe.cache.ttl(key) <= 2 * limiter.time_window, frappe.cache.ttl(key))

    def test_the_undo_of_a_rejected_request_does_not_resurrect_an_expired_key(self):
        limiter, ip = self._limiter(ip_limit=1), _ip()
        self.assertTrue(limiter.check_rate_limit(ip)[0])
        global_key = limiter._key("global", "", limiter._window_number())
        real_check_ip = limiter._check_ip_limit

        def expire_global_then_check(*args, **kwargs):
            frappe.cache.delete(global_key)  # injection: the window key expires mid-request
            return real_check_ip(*args, **kwargs)

        with patch.object(limiter, "_check_ip_limit", side_effect=expire_global_then_check):
            self.assertFalse(limiter.check_rate_limit(ip)[0])  # control: it was rejected, so it was undone
        self.assertEqual(
            frappe.cache.execute_command("EXISTS", global_key),
            0,
            "the undo must not create the expired key at -1 with no TTL",
        )

    def test_the_stored_penalty_is_capped(self):
        limiter, ip = self._limiter(ip_limit=1), _ip()
        limiter.max_penalty_multiplier = 3
        self.assertTrue(limiter.check_rate_limit(ip)[0])
        for _ in range(10):
            self.assertFalse(limiter.check_rate_limit(ip)[0])
        self.assertEqual(limiter._penalty(ip), 3)
        self.assertTrue(0 < frappe.cache.ttl(limiter._penalty_key(ip)) <= 600)
