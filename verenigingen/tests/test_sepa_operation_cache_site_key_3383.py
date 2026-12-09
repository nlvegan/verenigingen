"""#3383: the in-memory SEPA idempotency marker must carry the site in its key.

``sepa_duplicate_prevention._operation_cache`` is a module dict, so it outlives the
request and is shared by every site one worker serves. The key is
sha256(bank_transaction:batch:operation), document names only. Autoname series
restart per site, so site A's marker for "payment_ACC-SINV-1 on batch B-1" is read
on site B as "already done", and site B's payment entry is silently skipped.
The Redis backend is NOT site-prefixed either: this module uses the raw
``frappe.cache().get/set/delete``, which store the key verbatim (only
``get_value/set_value/delete_value`` add the ``db_name|`` prefix). Both backends
are covered below. Same keying shape as #3399 / #3382.

What the cache is: a second line behind the DB overpayment check in
``create_payment_entry_with_duplicate_check``, and the only replay guard for a
retried call. A site-blind hit therefore skips real work rather than doubling it.

SITE SWAP (stated, not hidden): one DB connection, so "site B" is a relabelled
``frappe.local.site``. This proves the key carries the site, not a real second
connection.
"""

import os
import shutil
import unittest
import uuid

import frappe

import verenigingen.api.sepa_duplicate_prevention as sdp

# Site A is the real site; site B is an invented name. The security decorators call
# frappe.logger(), whose per-site file handler opens sites/<site>/logs/<file>, so a
# relabelled site needs that directory to exist (it does not on a CI runner, where
# only the real site has one). setUpModule creates B's and tearDownModule removes it,
# together with the logger frappe caches per "<module>-<site>" name.
SITE_A = None
SITE_B = None
_B_DIR_CREATED = False


def setUpModule():
    global SITE_A, SITE_B, _B_DIR_CREATED
    SITE_A = frappe.local.site
    SITE_B = f"{SITE_A}-relabel-3383"
    b_dir = os.path.join(frappe.local.sites_path, SITE_B)
    _B_DIR_CREATED = not os.path.exists(b_dir)
    os.makedirs(os.path.join(b_dir, "logs"), exist_ok=True)


def tearDownModule():
    for name in [n for n in frappe.loggers if n.endswith(f"-{SITE_B}")]:
        logger = frappe.loggers.pop(name)
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)
    if _B_DIR_CREATED:
        shutil.rmtree(os.path.join(frappe.local.sites_path, SITE_B), ignore_errors=True)


class TestOperationCacheIsSiteScoped(unittest.TestCase):
    def setUp(self):
        original = frappe.local.site
        self.addCleanup(setattr, frappe.local, "site", original)
        orig_conf = frappe.conf.get("use_redis_idempotency_cache")
        frappe.conf.pop("use_redis_idempotency_cache", None)
        if orig_conf is not None:
            self.addCleanup(frappe.conf.__setitem__, "use_redis_idempotency_cache", orig_conf)
        # Same document names on both sites -> the same idempotency key.
        self.key = sdp.generate_idempotency_key(
            f"BT-{uuid.uuid4().hex[:8]}", "BATCH-1", "payment_ACC-SINV-0001"
        )
        self.addCleanup(self._purge)
        self.runs = []

    def _purge(self):
        for site in (SITE_A, SITE_B):
            frappe.local.site = site
            sdp._clear_cached_result(self.key)

    def _op_for(self, site):
        def op():
            self.runs.append(site)
            return {"success": True, "payment_entry": f"PE-of-{site}"}

        return op

    def test_site_b_operation_is_not_skipped_by_site_a_marker(self):
        frappe.local.site = SITE_A
        sdp.execute_idempotent_operation(self.key, self._op_for(SITE_A), ttl=60)
        frappe.local.site = SITE_B
        result = sdp.execute_idempotent_operation(self.key, self._op_for(SITE_B), ttl=60)
        self.assertEqual(self.runs, [SITE_A, SITE_B], "site B's operation must run, not be skipped")
        self.assertEqual(result["payment_entry"], f"PE-of-{SITE_B}")

    def test_same_site_still_replays_the_marker(self):
        """Control: the marker still works within one site (kills a get/set key mismatch)."""
        frappe.local.site = SITE_A
        sdp.execute_idempotent_operation(self.key, self._op_for(SITE_A), ttl=60)
        second = sdp.execute_idempotent_operation(self.key, self._op_for(SITE_A), ttl=60)
        self.assertEqual(self.runs, [SITE_A])
        self.assertEqual(second["payment_entry"], f"PE-of-{SITE_A}")

    def test_clear_removes_this_sites_marker_and_only_this_sites(self):
        for site in (SITE_A, SITE_B):
            frappe.local.site = site
            sdp._set_cached_result(self.key, {"success": True}, ttl=60)
        frappe.local.site = SITE_A
        sdp._clear_cached_result(self.key)
        self.assertFalse(sdp._get_cached_result(self.key, ttl=60)[0], "A's marker must be cleared")
        frappe.local.site = SITE_B
        self.assertTrue(sdp._get_cached_result(self.key, ttl=60)[0], "B's marker must survive A's clear")


class TestRedisOperationCacheIsSiteScoped(TestOperationCacheIsSiteScoped):
    """Same tests on the Redis backend (``use_redis_idempotency_cache``).

    The raw ``frappe.cache().set`` stores the key verbatim, so without a site in
    the key site B read site A's marker and its operation was skipped.
    """

    def setUp(self):
        super().setUp()
        frappe.conf["use_redis_idempotency_cache"] = True
        self.addCleanup(frappe.conf.pop, "use_redis_idempotency_cache", None)
        orig_in_test = frappe.flags.in_test
        frappe.flags.in_test = True  # _check_redis_required skips under the harness
        self.addCleanup(setattr, frappe.flags, "in_test", orig_in_test)

    def test_the_marker_really_lives_in_redis(self):
        """Control: this class exercises Redis, not the dict."""
        frappe.local.site = SITE_A
        sdp._set_cached_result(self.key, {"success": True}, ttl=60)
        self.assertNotIn(sdp._memory_cache_key(self.key), sdp._operation_cache)
        self.assertTrue(sdp._get_cached_result(self.key, ttl=60)[0])
