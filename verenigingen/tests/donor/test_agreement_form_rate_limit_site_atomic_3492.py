"""#3492 (rate-limit slice): the agreement-form counter is site-scoped and atomic.

Raw ``frappe.cache().get/set`` keys carry no site prefix, so one user name on two sites of a
bench shared a counter; and get-then-set lost a count when two submissions read the same state.
Real Redis, real functions. Two injections, both stated:
- the "second site" is an in-process relabel of ``frappe.local.conf["db_name"]`` (what the
  framework's ``make_key`` prefixes with), as #1935's tests relabel the site;
- the lost-update is forced deterministically by making raw ``get`` return a stale value, the
  state two concurrent submissions both read.
"""

from unittest.mock import patch

import frappe
from frappe.utils.redis_wrapper import RedisWrapper

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.web_form.periodic_donation_agreement_form.periodic_donation_agreement_form import (
    RATE_LIMIT_CACHE_PREFIX,
    RATE_LIMIT_SUBMISSIONS_PER_HOUR,
    check_rate_limit,
    increment_rate_limit,
)

OTHER_SITE_DB = "other_site_db_3492"


class TestAgreementFormRateLimitSiteAndAtomic3492(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.user = frappe.session.user
        self.addCleanup(self._clear_both_sites)
        self._clear_both_sites()

    def _clear_both_sites(self):
        real_db = frappe.local.conf.get("db_name")
        for db in (real_db, OTHER_SITE_DB):
            with self._as_site(db):
                frappe.cache.delete(self._key())
        # the pre-fix unprefixed key, so a failing run does not leak into the next
        frappe.cache.delete(f"{RATE_LIMIT_CACHE_PREFIX}:{self.user}")

    def _key(self):
        return frappe.cache.make_key(f"{RATE_LIMIT_CACHE_PREFIX}:{self.user}")

    def _as_site(self, db_name):
        return patch.dict(frappe.local.conf, {"db_name": db_name})

    def _count(self):
        # execute_command, not .get: test_atomic patches .get and must still read the truth
        raw = frappe.cache.execute_command("GET", self._key())
        return int(raw or 0)

    def test_same_user_on_another_site_does_not_share_the_counter(self):
        for _ in range(RATE_LIMIT_SUBMISSIONS_PER_HOUR):
            increment_rate_limit()
        self.expectErrorLog("Agreement Form Rate Limit")
        with self.assertRaises(frappe.RateLimitExceededError):
            check_rate_limit()  # control: this site really is at the limit

        with self._as_site(OTHER_SITE_DB):
            self.assertTrue(check_rate_limit())  # same user name, other site: untouched
            increment_rate_limit()
            self.assertEqual(self._count(), 1)

    def test_increment_counts_every_call_even_from_a_stale_read(self):
        increment_rate_limit()
        increment_rate_limit()
        stale = b"2"
        with patch.object(RedisWrapper, "get", return_value=stale):
            increment_rate_limit()  # both "concurrent" submissions saw 2
            increment_rate_limit()
        self.assertEqual(self._count(), 4)

    def test_counter_expires_within_the_hour(self):
        increment_rate_limit()
        ttl = frappe.cache.ttl(self._key())
        self.assertTrue(0 < ttl <= 3600, ttl)
