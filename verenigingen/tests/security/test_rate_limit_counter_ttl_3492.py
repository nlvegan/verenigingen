"""#3492: a rate-limit counter must always carry a TTL, even after a crashed first hit.

``INCRBY`` followed by a separate ``EXPIRE`` (only when the count is 1) leaves a counter with
no TTL if the process dies in between; the next hits never set one, and a limiter reading it
blocks that key forever once the limit is reached. Real Redis, the real limiters (the webhook limiter's case is in
test_webhook_limiter_shared_site_keyed_3492). Injection,
stated: the crashed first hit is simulated by a bare raw ``incrby`` on the counter's key
(a counter with ttl -1), exactly the state the crash leaves.
"""

import secrets
from unittest.mock import patch

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.security.atomic_counter import decr_if_present, incr_with_ttl
from verenigingen.utils.security.rate_limit_engine import get_rate_limit_engine
from verenigingen.utils.security.types import ExecutionContext
from verenigingen.verenigingen.web_form.periodic_donation_agreement_form.periodic_donation_agreement_form import (
    _rate_limit_key,
    increment_rate_limit,
)


class TestRateLimitCounterTtl3492(VereningingenTestCase):
    def _crashed_counter(self, key):
        """A counter whose first hit died between INCRBY and EXPIRE: count 1, no TTL."""
        frappe.cache.delete(key)
        frappe.cache.incrby(key, 1)
        self.addCleanup(frappe.cache.delete, key)
        self.assertEqual(frappe.cache.ttl(key), -1, "setup: the seeded counter must have no TTL")

    def test_form_counter_gets_a_ttl_after_a_crashed_first_hit(self):
        key = _rate_limit_key(frappe.session.user)
        self._crashed_counter(key)
        increment_rate_limit()
        self.assertTrue(0 < frappe.cache.ttl(key) <= 3600, frappe.cache.ttl(key))

    def test_engine_counter_gets_a_ttl_after_a_crashed_first_hit(self):
        engine = get_rate_limit_engine()
        op = f"test_ttl_{secrets.token_hex(4)}"
        cor = frappe._dict(rate_limit_calls=5, rate_limit_period_seconds=300, rate_limit_scope="global")
        key = engine._build_cache_key(op, "global", "interactive")
        self._crashed_counter(key)
        # Mock justified: the COR lookup seam, so no Critical Operation Rule row is needed
        with patch.object(engine, "_get_cor_config", return_value=cor):
            result = engine.check_rate_limit(op, context=ExecutionContext.INTERACTIVE, force_check=True)
        self.assertEqual(result.current_count, 2)
        self.assertTrue(0 < frappe.cache.ttl(key) <= 300, frappe.cache.ttl(key))

    def test_the_window_is_fixed_not_extended_by_later_hits(self):
        key = frappe.cache.make_key(f"ttl_3492_probe:{secrets.token_hex(4)}")
        self.addCleanup(frappe.cache.delete, key)
        incr_with_ttl(key, 3600)
        frappe.cache.expire(key, 100)  # time has passed: 100s of the window remain
        self.assertEqual(incr_with_ttl(key, 3600), 2)
        self.assertLessEqual(frappe.cache.ttl(key), 100)

    def test_decr_if_present_undoes_a_count_but_never_creates_a_key(self):
        key = frappe.cache.make_key(f"ttl_3492_probe:{secrets.token_hex(4)}")
        self.addCleanup(frappe.cache.delete, key)
        incr_with_ttl(key, 3600)
        incr_with_ttl(key, 3600)
        self.assertEqual(decr_if_present(key), 1)
        frappe.cache.delete(key)  # expired
        decr_if_present(key)
        self.assertEqual(frappe.cache.exists(key), 0)
