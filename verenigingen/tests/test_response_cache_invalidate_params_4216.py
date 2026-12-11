"""#4216: ResponseCache.invalidate must use the same params hash as the cache key."""

from frappe.tests import UnitTestCase

from verenigingen.verenigingen_payments.core.response_cache import ResponseCache


class TestResponseCacheInvalidateParams4216(UnitTestCase):
    def setUp(self):
        self.cache = ResponseCache()

    def test_empty_dict_params_invalidate_the_cached_entry(self):
        self.cache.set("ep4216", {}, "M", "v")
        self.assertEqual(self.cache.get("ep4216", {}, "M"), "v")
        self.assertEqual(self.cache.invalidate("ep4216", {}), 1)
        self.assertIsNone(self.cache.get("ep4216", {}, "M"))

    def test_none_and_empty_dict_are_the_same_entry(self):
        self.cache.set("ep4216", None, "M", "v")
        self.assertEqual(self.cache.get("ep4216", {}, "M"), "v")
        self.assertEqual(self.cache.invalidate("ep4216", {}), 1)
        self.assertIsNone(self.cache.get("ep4216", None, "M"))

    def test_empty_dict_invalidate_leaves_other_params_variant(self):
        # control: a real row for the wrong behaviour (invalidate-everything) to find
        self.cache.set("ep4216", {}, "M", "empty")
        self.cache.set("ep4216", {"a": 1}, "M", "with")
        self.assertEqual(self.cache.invalidate("ep4216", {}), 1)
        self.assertEqual(self.cache.get("ep4216", {"a": 1}, "M"), "with")

    def test_none_params_still_invalidates_every_variant(self):
        self.cache.set("ep4216", {}, "M", "empty")
        self.cache.set("ep4216", {"a": 1}, "M", "with")
        self.assertEqual(self.cache.invalidate("ep4216"), 2)

    def test_nonempty_params_and_key_order(self):
        self.cache.set("ep4216", {"a": 1, "b": 2}, "M", "v")
        self.cache.set("ep4216", {}, "M", "empty")
        self.assertEqual(self.cache.invalidate("ep4216", {"b": 2, "a": 1}), 1)
        self.assertIsNone(self.cache.get("ep4216", {"a": 1, "b": 2}, "M"))
        self.assertEqual(self.cache.get("ep4216", {}, "M"), "empty")

    def test_key_and_invalidate_share_one_hash_helper(self):
        for params in (None, {}, {"a": 1}, {"b": 2, "a": 1}):
            key = self.cache._generate_cache_key("ep4216", params, "M")
            self.assertEqual(key, f"ep4216:{self.cache._params_hash(params)}:M")
