# Copyright (c) 2025, Verenigingen and contributors
# For license information, please see license.txt

"""
Unit tests for Advisory Lock Helper.

Tests both MySQL/MariaDB and Redis backends for advisory locking.
"""

import threading
import time
from unittest.mock import MagicMock, patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.db_advisory_lock import (
    AdvisoryLockError,
    advisory_lock,
    advisory_lock_with_backend,
    database_lock_name,
    get_lock,
    get_lock_with_backend,
    is_lock_held,
    release_lock,
    release_lock_with_backend,
    _detect_backend,
    _get_lock_token,
    _is_redis_available,
    _redis_lock_key,
)


class TestAdvisoryLockError(EnhancedTestCase):
    """Test suite for AdvisoryLockError exception."""

    def test_error_with_all_attributes(self):
        """Test AdvisoryLockError with all attributes."""
        error = AdvisoryLockError(
            message="Lock failed",
            error_code="TEST_ERROR",
            lock_name="test_lock",
        )

        self.assertEqual(str(error), "Lock failed")
        self.assertEqual(error.error_code, "TEST_ERROR")
        self.assertEqual(error.lock_name, "test_lock")

    def test_error_with_minimal_attributes(self):
        """Test AdvisoryLockError with only message."""
        error = AdvisoryLockError("Simple error")

        self.assertEqual(str(error), "Simple error")
        self.assertIsNone(error.error_code)
        self.assertIsNone(error.lock_name)


class TestDatabaseAdvisoryLock(EnhancedTestCase):
    """Test suite for MySQL/MariaDB advisory locks."""

    def test_get_lock_acquires_lock(self):
        """Test that get_lock successfully acquires a lock."""
        lock_name = f"test_lock_{frappe.generate_hash(length=8)}"

        result = get_lock(lock_name, timeout=5)

        self.assertTrue(result)
        # Clean up
        release_lock(lock_name)

    def test_release_lock_releases_acquired_lock(self):
        """Test that release_lock releases an acquired lock."""
        lock_name = f"test_lock_{frappe.generate_hash(length=8)}"

        # Acquire lock
        get_lock(lock_name, timeout=5)

        # Release lock
        result = release_lock(lock_name)

        self.assertTrue(result)

    def test_release_lock_on_unacquired_lock(self):
        """Test that release_lock returns False for unacquired lock."""
        lock_name = f"nonexistent_lock_{frappe.generate_hash(length=8)}"

        result = release_lock(lock_name)

        self.assertFalse(result)

    def test_is_lock_held_returns_true_when_held(self):
        """Test is_lock_held returns True when lock is held."""
        lock_name = f"test_lock_{frappe.generate_hash(length=8)}"

        try:
            get_lock(lock_name, timeout=5)
            result = is_lock_held(lock_name)
            self.assertTrue(result)
        finally:
            release_lock(lock_name)

    def test_is_lock_held_returns_false_when_not_held(self):
        """Test is_lock_held returns False when lock is not held."""
        lock_name = f"test_lock_{frappe.generate_hash(length=8)}"

        result = is_lock_held(lock_name)

        self.assertFalse(result)


class TestAdvisoryLockContextManager(EnhancedTestCase):
    """Test suite for advisory_lock context manager."""

    def test_context_manager_acquires_and_releases_lock(self):
        """Test that context manager properly acquires and releases lock."""
        lock_name = f"test_lock_{frappe.generate_hash(length=8)}"

        with advisory_lock(lock_name, timeout=5) as acquired:
            self.assertTrue(acquired)
            # Lock should be held
            self.assertTrue(is_lock_held(lock_name))

        # Lock should be released after context exits
        self.assertFalse(is_lock_held(lock_name))

    def test_context_manager_releases_on_exception(self):
        """Test that lock is released even when exception occurs."""
        lock_name = f"test_lock_{frappe.generate_hash(length=8)}"

        try:
            with advisory_lock(lock_name, timeout=5):
                self.assertTrue(is_lock_held(lock_name))
                raise ValueError("Test exception")
        except ValueError:
            pass

        # Lock should be released despite exception
        self.assertFalse(is_lock_held(lock_name))

    def test_context_manager_with_raise_on_timeout_true_mocked(self):
        """Test that context manager raises on timeout when lock unavailable."""
        lock_name = f"test_lock_{frappe.generate_hash(length=8)}"

        # Mock get_lock to simulate timeout (since MySQL locks are re-entrant in same session)
        with patch(
            "verenigingen.utils.db_advisory_lock.get_lock",
            return_value=False,
        ):
            with self.assertRaises(AdvisoryLockError) as context:
                with advisory_lock(lock_name, timeout=0, raise_on_timeout=True):
                    pass

            self.assertIn(lock_name, str(context.exception))

    def test_context_manager_with_raise_on_timeout_false_mocked(self):
        """Test that context manager yields False on timeout when configured."""
        lock_name = f"test_lock_{frappe.generate_hash(length=8)}"

        # Mock get_lock to simulate timeout (since MySQL locks are re-entrant in same session)
        with patch(
            "verenigingen.utils.db_advisory_lock.get_lock",
            return_value=False,
        ):
            with advisory_lock(lock_name, timeout=0, raise_on_timeout=False) as acquired:
                self.assertFalse(acquired)

    def test_mysql_lock_is_reentrant_in_same_session(self):
        """Test that MySQL GET_LOCK is re-entrant within same session.

        This is expected MySQL behavior - a session can re-acquire its own lock.
        This test documents this behavior.
        """
        lock_name = f"test_lock_{frappe.generate_hash(length=8)}"

        # Acquire lock first
        first_acquired = get_lock(lock_name, timeout=5)
        self.assertTrue(first_acquired)

        try:
            # Same session can re-acquire the lock (MySQL re-entrancy)
            second_acquired = get_lock(lock_name, timeout=0)
            self.assertTrue(second_acquired)  # MySQL allows this!
        finally:
            release_lock(lock_name)


class TestBackendDetection(EnhancedTestCase):
    """Test suite for backend detection."""

    def test_detect_backend_returns_database_when_redis_unavailable(self):
        """Test that _detect_backend returns 'database' when Redis unavailable."""
        with patch(
            "verenigingen.utils.db_advisory_lock._is_redis_available",
            return_value=False,
        ):
            result = _detect_backend()
            self.assertEqual(result, "database")

    def test_detect_backend_returns_redis_when_available(self):
        """Test that _detect_backend returns 'redis' when Redis available."""
        with patch(
            "verenigingen.utils.db_advisory_lock._is_redis_available",
            return_value=True,
        ):
            result = _detect_backend()
            self.assertEqual(result, "redis")

    def test_is_redis_available_returns_false_without_config(self):
        """Test that _is_redis_available returns False without Redis config."""
        # Store original value and temporarily remove redis_cache
        original_value = frappe.conf.get("redis_cache")
        try:
            frappe.conf["redis_cache"] = None
            result = _is_redis_available()
            self.assertFalse(result)
        finally:
            # Restore original value
            if original_value is not None:
                frappe.conf["redis_cache"] = original_value


class TestBackendAwareLocking(EnhancedTestCase):
    """Test suite for backend-aware locking functions."""

    def test_get_lock_with_database_backend(self):
        """Test get_lock_with_backend using database backend."""
        lock_name = f"test_lock_{frappe.generate_hash(length=8)}"

        try:
            result = get_lock_with_backend(lock_name, timeout=5, backend="database")
            self.assertTrue(result)
            self.assertTrue(is_lock_held(lock_name, backend="database"))
        finally:
            release_lock_with_backend(lock_name, backend="database")

    def test_release_lock_with_database_backend(self):
        """Test release_lock_with_backend using database backend."""
        lock_name = f"test_lock_{frappe.generate_hash(length=8)}"

        get_lock_with_backend(lock_name, timeout=5, backend="database")
        result = release_lock_with_backend(lock_name, backend="database")

        self.assertTrue(result)
        self.assertFalse(is_lock_held(lock_name, backend="database"))

    def test_advisory_lock_with_database_backend(self):
        """Test advisory_lock_with_backend using database backend."""
        lock_name = f"test_lock_{frappe.generate_hash(length=8)}"

        with advisory_lock_with_backend(
            lock_name, timeout=5, backend="database"
        ) as acquired:
            self.assertTrue(acquired)
            self.assertTrue(is_lock_held(lock_name, backend="database"))

        self.assertFalse(is_lock_held(lock_name, backend="database"))

    def test_advisory_lock_with_auto_backend(self):
        """Test advisory_lock_with_backend with auto backend detection."""
        lock_name = f"test_lock_{frappe.generate_hash(length=8)}"

        # Force database backend for predictable test
        with patch(
            "verenigingen.utils.db_advisory_lock._detect_backend",
            return_value="database",
        ):
            with advisory_lock_with_backend(
                lock_name, timeout=5, backend="auto"
            ) as acquired:
                self.assertTrue(acquired)


class TestRedisBackendMocked(EnhancedTestCase):
    """Test suite for Redis backend with mocked Redis client."""

    def setUp(self):
        """Set up test fixtures."""
        super().setUp()
        self.mock_redis = MagicMock()
        self.mock_redis.ping.return_value = True
        self.mock_redis.set.return_value = True
        self.mock_redis.delete.return_value = 1
        self.mock_redis.exists.return_value = False

    def test_redis_lock_acquisition_mocked(self):
        """Test Redis lock acquisition with mocked client stores token."""
        with patch(
            "verenigingen.utils.db_advisory_lock._get_redis_client",
            return_value=self.mock_redis,
        ):
            from verenigingen.utils.db_advisory_lock import (
                _clear_lock_token,
                _get_lock_token,
                _get_redis_lock,
            )

            # Clear any existing token
            _clear_lock_token("test_lock")

            result = _get_redis_lock("test_lock", timeout=5, ttl=60)

            self.assertTrue(result)
            self.mock_redis.set.assert_called()

            # Verify token was stored
            token = _get_lock_token("test_lock")
            self.assertIsNotNone(token)
            self.assertEqual(len(token), 36)  # UUID format

            # Cleanup
            _clear_lock_token("test_lock")

    def test_redis_lock_release_mocked(self):
        """Test Redis lock release uses Lua script with token."""
        # Set up mock to return 1 (success) from eval
        self.mock_redis.eval.return_value = 1

        with patch(
            "verenigingen.utils.db_advisory_lock._get_redis_client",
            return_value=self.mock_redis,
        ):
            from verenigingen.utils.db_advisory_lock import (
                _release_redis_lock,
                _set_lock_token,
            )

            # Set a token as if we acquired the lock
            test_token = "test-uuid-token-12345"
            _set_lock_token("test_lock", test_token)

            result = _release_redis_lock("test_lock")

            self.assertTrue(result)
            # Verify Lua script was called with correct arguments
            self.mock_redis.eval.assert_called_once()
            call_args = self.mock_redis.eval.call_args
            self.assertIn(f"advisory_lock:{frappe.conf['db_name']}:test_lock", call_args[0])
            self.assertIn(test_token, call_args[0])

    def test_redis_lock_release_without_token_fails(self):
        """Test Redis lock release fails if we don't have ownership token."""
        with patch(
            "verenigingen.utils.db_advisory_lock._get_redis_client",
            return_value=self.mock_redis,
        ):
            from verenigingen.utils.db_advisory_lock import (
                _clear_lock_token,
                _release_redis_lock,
            )

            # Ensure no token exists
            _clear_lock_token("test_lock_no_token")

            result = _release_redis_lock("test_lock_no_token")

            # Should fail because we don't have a token
            self.assertFalse(result)
            # Should NOT have called eval (the Lua script)
            self.mock_redis.eval.assert_not_called()

    def test_redis_lock_release_with_wrong_token_fails(self):
        """Test Redis lock release fails if token doesn't match (lock was re-acquired by another worker)."""
        # Set up mock to return 0 (token mismatch) from eval
        self.mock_redis.eval.return_value = 0

        with patch(
            "verenigingen.utils.db_advisory_lock._get_redis_client",
            return_value=self.mock_redis,
        ):
            from verenigingen.utils.db_advisory_lock import (
                _release_redis_lock,
                _set_lock_token,
            )

            # Set a token (but Redis has a different value - simulating TTL expiry and re-acquisition)
            _set_lock_token("test_lock_mismatch", "our-old-token")

            result = _release_redis_lock("test_lock_mismatch")

            # Should fail because token doesn't match
            self.assertFalse(result)
            # Lua script was called, but returned 0
            self.mock_redis.eval.assert_called_once()

    def test_redis_is_lock_held_mocked(self):
        """Test Redis lock check with mocked client."""
        self.mock_redis.exists.return_value = True

        with patch(
            "verenigingen.utils.db_advisory_lock._get_redis_client",
            return_value=self.mock_redis,
        ):
            from verenigingen.utils.db_advisory_lock import _is_redis_lock_held

            result = _is_redis_lock_held("test_lock")

            self.assertTrue(result)
            self.mock_redis.exists.assert_called_with(
                f"advisory_lock:{frappe.conf['db_name']}:test_lock", shared=True
            )

    def test_redis_lock_timeout_returns_false(self):
        """Test Redis lock returns False on timeout."""
        # Simulate lock already held
        self.mock_redis.set.return_value = False

        with patch(
            "verenigingen.utils.db_advisory_lock._get_redis_client",
            return_value=self.mock_redis,
        ):
            from verenigingen.utils.db_advisory_lock import _get_redis_lock

            # Short timeout for fast test
            result = _get_redis_lock("test_lock", timeout=0.1, ttl=60)

            self.assertFalse(result)


class TestConcurrentLockAcquisition(EnhancedTestCase):
    """Test suite for concurrent lock acquisition scenarios."""

    def test_lock_contention_code_path_mocked(self):
        """Test that lock contention returns False via the backend-aware function.

        Note: MySQL GET_LOCK is session-scoped, so we mock the behavior
        to test the code path where lock is held by another session.
        """
        lock_name = f"test_lock_{frappe.generate_hash(length=8)}"

        # Mock at the point where get_lock_with_backend calls get_lock internally
        with patch(
            "verenigingen.utils.db_advisory_lock.get_lock",
            return_value=False,
        ):
            # Use get_lock_with_backend which calls the patched get_lock internally
            acquired = get_lock_with_backend(lock_name, timeout=0, backend="database")
            self.assertFalse(acquired)

    def test_lock_released_after_context_allows_reacquisition(self):
        """Test that lock can be reacquired after context manager exits."""
        lock_name = f"test_lock_{frappe.generate_hash(length=8)}"

        # First acquisition
        with advisory_lock(lock_name, timeout=5) as acquired:
            self.assertTrue(acquired)

        # Second acquisition should succeed
        with advisory_lock(lock_name, timeout=5) as acquired:
            self.assertTrue(acquired)

    def test_lock_held_check_after_release(self):
        """Test that is_lock_held returns False after lock release."""
        lock_name = f"test_lock_{frappe.generate_hash(length=8)}"

        # Acquire and release
        get_lock(lock_name, timeout=5)
        release_lock(lock_name)

        # Should no longer be held
        self.assertFalse(is_lock_held(lock_name))


class TestLockNameValidation(EnhancedTestCase):
    """Test suite for lock name handling."""

    def test_long_lock_name_handling(self):
        """Test that a name of MySQL's 64 character limit still works once the site is added."""
        long_name = "a" * 64

        try:
            result = get_lock(long_name, timeout=5)
            self.assertTrue(result)
        finally:
            release_lock(long_name)

    def test_special_characters_in_lock_name(self):
        """Test lock names with special characters."""
        lock_name = f"test:lock:with:colons:{frappe.generate_hash(length=8)}"

        try:
            result = get_lock(lock_name, timeout=5)
            self.assertTrue(result)
        finally:
            release_lock(lock_name)


def _on_another_connection_4631(work, db_name=None):
    """Run `work` in a thread with its own frappe context and its own real DB connection.

    `db_name` gives that context another site's identity: MariaDB lock names and this Redis are shared by
    every site on the server, so only the name the helper derives from the site can keep two sites apart.
    """
    site, sites_path = frappe.local.site, frappe.local.sites_path
    results, errors = [], []

    def other_worker():
        try:
            frappe.init(site=site, sites_path=sites_path, force=True)
            frappe.connect()
            if db_name:
                frappe.local.conf["db_name"] = db_name
            results.append(work())
        except BaseException as e:
            errors.append(e)
        finally:
            frappe.destroy()

    thread = threading.Thread(target=other_worker)
    thread.start()
    thread.join(60)
    if errors:
        raise errors[0]
    if not results:
        raise AssertionError("the other connection did not finish within 60s")
    return results[0]


class TestLocksAreScopedToTheSite4631(EnhancedTestCase):
    """#4631: GET_LOCK names are server-wide and Redis lock keys are shared by the whole bench."""

    OTHER_SITE_DB = "_other_site_4631"
    BACKENDS = ("database", "redis")

    def setUp(self):
        super().setUp()
        self.assertTrue(_is_redis_available(), "these tests need the bench's real Redis")

    def tearDown(self):
        # The framework caches its own keys under the made-up site identity.
        stray = frappe.cache.get_keys(f"{self.OTHER_SITE_DB}|", shared=True)
        frappe.cache.delete_value(stray, make_keys=False)
        super().tearDown()

    def _name_4631(self, length=0):
        return f"lock4631_{frappe.generate_hash(length=10)}".ljust(length, "x")

    def _try_lock_elsewhere(self, lock_name, backend, db_name=None):
        """Non-blocking attempt from another connection; releases what it got. Returns (acquired, seen held)."""

        def attempt():
            held = is_lock_held(lock_name, backend)
            acquired = get_lock_with_backend(lock_name, timeout=0, backend=backend, ttl=60)
            if acquired:
                release_lock_with_backend(lock_name, backend)
            return bool(acquired), bool(held)

        return _on_another_connection_4631(attempt, db_name)

    def test_another_site_can_take_the_same_name(self):
        for backend in self.BACKENDS:
            for length in (0, 150):  # 150: the hashed form must carry the site too
                with self.subTest(backend=backend, length=length):
                    lock_name = self._name_4631(length)
                    with advisory_lock_with_backend(lock_name, timeout=0, backend=backend, ttl=60):
                        self.assertEqual(
                            self._try_lock_elsewhere(lock_name, backend, self.OTHER_SITE_DB), (True, False)
                        )
                        # The other site's release must not have freed ours.
                        self.assertEqual(self._try_lock_elsewhere(lock_name, backend), (False, True))

    def test_a_redis_release_without_a_site_context_keeps_the_original_error(self):
        lock_name = self._name_4631()
        self.addCleanup(frappe.cache.delete, _redis_lock_key(lock_name))  # nobody can release it: TTL only

        def fails_after_destroy():
            with advisory_lock_with_backend(lock_name, timeout=0, backend="redis", ttl=60):
                frappe.destroy()
                raise ValueError("the original error")

        with self.assertRaisesRegex(ValueError, "the original error"):
            _on_another_connection_4631(fails_after_destroy)

    def test_a_token_left_by_a_failed_release_cannot_free_the_next_owners_lock(self):
        lock_name = self._name_4631()
        key = _redis_lock_key(lock_name)
        self.addCleanup(frappe.cache.delete, key)  # the next owner never releases
        self.assertTrue(get_lock_with_backend(lock_name, timeout=0, backend="redis", ttl=60))
        with patch(
            "verenigingen.utils.db_advisory_lock._get_redis_client", side_effect=ConnectionError("4631")
        ):
            self.assertFalse(release_lock_with_backend(lock_name, "redis"))
        left_over = _get_lock_token(lock_name)
        self.assertEqual(frappe.cache.get(key), left_over.encode(), "control: we still own the key")

        frappe.cache.delete(key)  # stands in for the TTL
        self.assertTrue(
            _on_another_connection_4631(lambda: get_lock_with_backend(lock_name, 0, "redis", 60))
        )
        next_owner = frappe.cache.get(key)
        self.assertNotEqual(next_owner, left_over.encode())

        self.assertEqual(_get_lock_token(lock_name), left_over, "control: the release has a token to use")
        self.assertFalse(release_lock_with_backend(lock_name, "redis"))
        self.assertEqual(frappe.cache.get(key), next_owner)

    def test_the_same_site_is_still_excluded_until_release(self):
        for backend in self.BACKENDS:
            for length in (0, 64, 150):
                with self.subTest(backend=backend, length=length):
                    lock_name = self._name_4631(length)
                    with advisory_lock_with_backend(lock_name, timeout=0, backend=backend, ttl=60):
                        self.assertEqual(self._try_lock_elsewhere(lock_name, backend), (False, True))
                    self.assertEqual(self._try_lock_elsewhere(lock_name, backend), (True, False))

    def test_a_nested_database_lock_is_held_until_the_outer_release(self):
        lock_name = self._name_4631()
        with advisory_lock(lock_name, timeout=0):
            with advisory_lock(lock_name, timeout=0):
                pass
            self.assertEqual(self._try_lock_elsewhere(lock_name, "database"), (False, True))
        self.assertEqual(self._try_lock_elsewhere(lock_name, "database"), (True, False))

    def test_long_names_that_differ_only_at_the_end_stay_two_locks(self):
        for length in (64, 150, 300):
            with self.subTest(length=length):
                stem = self._name_4631(length - 1)
                with advisory_lock(stem + "a", timeout=0):
                    self.assertEqual(self._try_lock_elsewhere(stem + "b", "database"), (True, False))
                    self.assertEqual(self._try_lock_elsewhere(stem + "a", "database"), (False, True))

    def test_the_server_side_name_fits_64_characters(self):
        """MySQL refuses more than 64; MariaDB 11.8 takes 192."""
        for length in (0, 40, 64, 150, 300):
            self.assertLessEqual(len(database_lock_name(self._name_4631(length))), 64)

    def test_clearing_the_site_cache_does_not_free_a_redis_lock(self):
        """frappe.clear_cache() deletes every `<db_name>|*` key, so the lock key must not have that shape."""
        lock_name = self._name_4631()
        with advisory_lock_with_backend(lock_name, timeout=0, backend="redis", ttl=60):
            frappe.cache.set_value("control4631", 1)
            frappe.clear_cache()
            self.assertIsNone(frappe.cache.get_value("control4631"), "control: clear_cache cleared nothing")
            self.assertEqual(self._try_lock_elsewhere(lock_name, "redis"), (False, True))

    def test_one_thread_serving_two_sites_releases_each_redis_lock_with_its_own_token(self):
        lock_name = self._name_4631()

        def both_sites():
            own_db = frappe.local.conf["db_name"]
            got = [get_lock_with_backend(lock_name, 0, "redis", 60)]
            frappe.local.conf["db_name"] = self.OTHER_SITE_DB
            got.append(get_lock_with_backend(lock_name, 0, "redis", 60))
            frappe.local.conf["db_name"] = own_db
            got.append(release_lock_with_backend(lock_name, "redis"))
            frappe.local.conf["db_name"] = self.OTHER_SITE_DB
            got.append(release_lock_with_backend(lock_name, "redis"))
            return got

        self.assertEqual(_on_another_connection_4631(both_sites), [True, True, True, True])
