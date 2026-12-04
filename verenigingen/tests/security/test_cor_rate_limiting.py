"""
COR (Critical Operation Rule) Rate Limiting Integration Tests

These tests verify that COR-based rate limiting actually enforces limits.
"""

import contextlib
import sys
from contextlib import contextmanager
from unittest.mock import MagicMock

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.error_handling import PermissionError as VPermissionError
from verenigingen.utils.security.rate_limit_engine import ExecutionContext, get_rate_limit_engine


def _get_fresh_framework():
    """Return a fresh security-framework instance.

    Historically this deleted the api_security_framework module from sys.modules
    and re-imported it. That left the already-imported rate_limit_engine module
    in place while rebinding the framework, so the framework's rate_limiter ended
    up out of sync with the freshly-imported wrapper and silently bypassed the
    engine's force_check path. Resetting the module-level singleton and asking for
    a new instance is sufficient and keeps every component on the same module.
    """
    import importlib

    asf_module = importlib.import_module(
        "verenigingen.utils.security.api_security_framework"
    )
    # Reset the cached singleton so a brand-new framework (and rate limiter) is built.
    asf_module._security_framework = None
    return asf_module.get_security_framework()


def _clear_all_test_rate_limit_counters():
    """Clear all rate limit counters used by tests

    Note: We use delete() instead of delete_value() because setex() uses raw keys
    while delete_value() transforms keys with make_key().
    """
    test_operations = [
        "test_rate_limit_op_1",
        "test_rate_limit_op_3",
        "test_rate_limit_headers",
        "test_global_scope",
        "nonexistent_operation_xyz",
    ]
    site = frappe.local.site
    for op_name in test_operations:
        # Clear per-user counters (use delete() for raw key deletion).
        # Keys are site-namespaced (see RateLimitEngine._build_cache_key).
        frappe.cache().delete(f"cor_rate_limit:{site}:interactive:{op_name}:Administrator")
        # Clear global counters
        frappe.cache().delete(f"cor_rate_limit:{site}:interactive:{op_name}")


@contextmanager
def mock_http_request():
    """Mock an HTTP request context to force INTERACTIVE execution context.

    The rate limiting framework detects execution context based on the presence
    of frappe.local.request. Without an HTTP request, it defaults to BACKGROUND_JOB
    which skips rate limiting for operations without batch limits configured.
    """
    original_request = getattr(frappe.local, "request", None)
    try:
        # Create a mock request object with minimum required attributes
        mock_request = MagicMock()
        mock_request.method = "POST"
        mock_request.environ = {"REMOTE_ADDR": "127.0.0.1"}
        frappe.local.request = mock_request  # Mock justified: Infrastructure - simulated request
        yield
    finally:
        if original_request is None:
            if hasattr(frappe.local, "request"):
                delattr(frappe.local, "request")
        else:
            frappe.local.request = original_request  # Mock justified: Infrastructure - restore


class TestCORRateLimitingEnforcement(EnhancedTestCase):
    """Test that COR rate limiting actually enforces limits"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Force reload module to pick up any code changes
        cls.framework = _get_fresh_framework()

    def setUp(self):
        super().setUp()
        frappe.cache().delete_value("critical_operation_rules")
        self._created_cors = []
        # Clean up leftover test COR records from previous runs
        self._cleanup_test_cors()
        # Clear all rate limit counters
        _clear_all_test_rate_limit_counters()

    def _cleanup_test_cors(self):
        """Clean up any leftover test COR records from previous test runs"""
        test_cor_patterns = [
            "test_rate_limit_op_%",
            "test_global_scope",
            "test_rate_limit_headers",
        ]
        for pattern in test_cor_patterns:
            try:
                existing = frappe.get_all(
                    "Critical Operation Rule",
                    filters={"operation_name": ["like", pattern]},
                    pluck="name",
                )
                for name in existing:
                    frappe.delete_doc("Critical Operation Rule", name, force=True)
                if existing:
                    frappe.db.commit()
            except Exception:
                pass

    def tearDown(self):
        for cor_name in self._created_cors:
            try:
                frappe.delete_doc("Critical Operation Rule", cor_name, force=True)
                frappe.db.commit()
            except Exception:
                pass
        frappe.cache().delete_value("critical_operation_rules")
        super().tearDown()

    def _create_test_cor(
        self,
        operation_name: str,
        rate_limit_calls: int = 3,
        rate_limit_period_seconds: int = 60,
        rate_limit_scope: str = "per_user",
    ) -> str:
        """Create a test COR record and track it for cleanup"""
        cor = frappe.get_doc({
            "doctype": "Critical Operation Rule",
            "operation_name": operation_name,
            "operation_type": "utility",
            "security_level": "low",
            "enabled": 1,
            "rate_limit_calls": rate_limit_calls,
            "rate_limit_period_seconds": rate_limit_period_seconds,
            "rate_limit_scope": rate_limit_scope,
            "audit_level": "minimal",
            "requires_justification": 0,
        })
        cor.flags.ignore_permissions = True
        cor.insert()
        frappe.db.commit()  # Commit to ensure COR is visible to db.get_value
        self._created_cors.append(cor.name)
        frappe.cache().delete_value(f"critical_operation_rule:{operation_name}")
        return cor.name

    def _clear_rate_limit_counter(self, operation_name: str, user: str = "Administrator"):
        """Clear the Redis rate limit counter for a specific operation

        Note: We use delete() instead of delete_value() because setex() uses raw keys
        while delete_value() transforms keys with make_key().
        """
        cache_key = f"cor_rate_limit:{frappe.local.site}:interactive:{operation_name}:{user}"
        frappe.cache().delete(cache_key)

    def test_cor_rate_limit_enforces_after_max_calls(self):
        """Verify that rate limit is enforced after max calls exceeded"""
        operation_name = "test_rate_limit_op_1"
        self._create_test_cor(
            operation_name=operation_name,
            rate_limit_calls=3,
            rate_limit_period_seconds=300,
        )
        self._clear_rate_limit_counter(operation_name)

        with self.set_user("Administrator"):
            original_in_test = getattr(frappe.flags, "in_test", False)
            try:
                frappe.flags.in_test = False  # Mock justified: Infrastructure - context flag

                # Mock HTTP request to force INTERACTIVE context
                with mock_http_request():
                    self._clear_rate_limit_counter(operation_name)
                    interactive = ExecutionContext.INTERACTIVE
                    # First 3 calls should be allowed
                    for i in range(3):
                        result = self.framework.rate_limiter.check_rate_limit(
                            operation_name, context=interactive, force_check=True
                        )
                        self.assertTrue(result.allowed, f"Call {i+1} should succeed")
                        self.assertEqual(result.current_count, i + 1)

                    # 4th call should be rate limited
                    result = self.framework.rate_limiter.check_rate_limit(
                        operation_name, context=interactive, force_check=True
                    )
                    self.assertFalse(result.allowed, "4th call should exceed the limit")
                    self.assertEqual(result.current_count, 4)
                    self.assertEqual(result.max_calls, 3)

            finally:
                frappe.flags.in_test = original_in_test  # Mock justified: Infrastructure - restore

    def test_cor_rate_limit_counter_in_redis(self):
        """Verify that rate limit counters are stored correctly in Redis"""
        operation_name = "test_rate_limit_op_3"
        self._create_test_cor(
            operation_name=operation_name,
            rate_limit_calls=5,
            rate_limit_period_seconds=300,
        )

        with self.set_user("Administrator"):
            self._clear_rate_limit_counter(operation_name)
            cache_key = f"cor_rate_limit:{frappe.local.site}:interactive:{operation_name}:Administrator"

            original_in_test = getattr(frappe.flags, "in_test", False)
            try:
                frappe.flags.in_test = False  # Mock justified: Infrastructure - context flag

                # Mock HTTP request to force INTERACTIVE context
                with mock_http_request():
                    # Make 3 calls through the rate limit engine
                    for _ in range(3):
                        self.framework.rate_limiter.check_rate_limit(
                            operation_name,
                            context=ExecutionContext.INTERACTIVE,
                            force_check=True,
                        )

                    # Counter should be 3
                    current = int(frappe.cache().get(cache_key) or 0)
                    self.assertEqual(current, 3, "Redis counter should be 3 after 3 calls")

            finally:
                frappe.flags.in_test = original_in_test  # Mock justified: Infrastructure - restore

    def test_cor_not_found_raises_error(self):
        """Verify that missing COR configuration raises an error"""
        operation_name = "nonexistent_operation_xyz"

        with self.set_user("Administrator"):
            original_in_test = getattr(frappe.flags, "in_test", False)
            fallback_was_enabled = False

            try:
                frappe.flags.in_test = False  # Mock justified: Infrastructure - context flag

                # Temporarily disable the _generic_api_fallback COR
                fallback_cor = frappe.db.get_value(
                    "Critical Operation Rule",
                    {"operation_name": "_generic_api_fallback"},
                    "name",
                )
                if fallback_cor:
                    fallback_was_enabled = frappe.db.get_value(
                        "Critical Operation Rule", fallback_cor, "enabled"
                    )
                    frappe.db.set_value(
                        "Critical Operation Rule", fallback_cor, "enabled", 0
                    )
                    frappe.db.commit()

                # Mock HTTP request to force INTERACTIVE context
                with mock_http_request():
                    with self.assertRaises(VPermissionError) as context:
                        self.framework.rate_limiter.check_rate_limit(
                            operation_name,
                            context=ExecutionContext.INTERACTIVE,
                            force_check=True,
                        )

                    self.assertIn("No rate limiting configuration found", str(context.exception))

            finally:
                frappe.flags.in_test = original_in_test  # Mock justified: Infrastructure - restore
                # Restore the _generic_api_fallback COR
                if fallback_cor and fallback_was_enabled:
                    frappe.db.set_value(
                        "Critical Operation Rule", fallback_cor, "enabled", 1
                    )
                    frappe.db.commit()

    def test_maintenance_flags_bypass_rate_limit(self):
        """Install/migrate/patch phases must skip the fail-closed COR lookup.

        The COR fixture (_generic_api_fallback) is loaded by sync_fixtures, which
        runs AFTER after_install hooks and after patches. A security-decorated
        function reached from a lifecycle hook or patch would otherwise raise
        "No rate limiting configuration found" and abort the install/migrate.
        With no COR configured, each maintenance flag must yield an allowed
        result rather than raising.
        """
        operation_name = "nonexistent_operation_during_setup"

        with self.set_user("Administrator"):
            original_in_test = getattr(frappe.flags, "in_test", False)
            fallback_cor = None
            fallback_was_enabled = False

            try:
                frappe.flags.in_test = False  # Mock justified: Infrastructure - context flag

                # Disable the generic fallback so the fail-closed branch is the
                # only thing that could stop us.
                fallback_cor = frappe.db.get_value(
                    "Critical Operation Rule",
                    {"operation_name": "_generic_api_fallback"},
                    "name",
                )
                if fallback_cor:
                    fallback_was_enabled = frappe.db.get_value(
                        "Critical Operation Rule", fallback_cor, "enabled"
                    )
                    frappe.db.set_value("Critical Operation Rule", fallback_cor, "enabled", 0)
                    frappe.db.commit()

                for flag in ("in_install", "in_migrate", "in_patch"):
                    with mock_http_request():
                        original_flag = getattr(frappe.flags, flag, False)
                        try:
                            setattr(frappe.flags, flag, True)
                            result = self.framework.rate_limiter.check_rate_limit(
                                operation_name,
                                context=ExecutionContext.INTERACTIVE,
                            )
                            self.assertTrue(
                                result.allowed,
                                f"rate limit should be bypassed while frappe.flags.{flag} is set",
                            )
                        finally:
                            setattr(frappe.flags, flag, original_flag)

            finally:
                frappe.flags.in_test = original_in_test  # Mock justified: Infrastructure - restore
                if fallback_cor and fallback_was_enabled:
                    frappe.db.set_value("Critical Operation Rule", fallback_cor, "enabled", 1)
                    frappe.db.commit()

    def test_cor_rate_limit_headers_generation(self):
        """Verify that rate limit headers are generated correctly"""
        operation_name = "test_rate_limit_headers"
        self._create_test_cor(
            operation_name=operation_name,
            rate_limit_calls=10,
            rate_limit_period_seconds=600,
        )

        with self.set_user("Administrator"):
            self._clear_rate_limit_counter(operation_name)

            headers = self.framework.get_cor_rate_limit_headers(operation_name)

            self.assertIn("X-RateLimit-Limit", headers)
            self.assertIn("X-RateLimit-Remaining", headers)
            self.assertEqual(headers["X-RateLimit-Limit"], "10")


class TestCORRateLimitingScopes(EnhancedTestCase):
    """Test different rate limit scopes"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Force reload module to pick up any code changes
        cls.framework = _get_fresh_framework()

    def setUp(self):
        super().setUp()
        self._created_cors = []
        frappe.cache().delete_value("critical_operation_rules")
        # Clean up leftover test COR records from previous runs
        self._cleanup_test_cors()
        # Clear all rate limit counters
        _clear_all_test_rate_limit_counters()

    def _cleanup_test_cors(self):
        """Clean up any leftover test COR records from previous test runs"""
        test_cor_patterns = ["test_global_scope"]
        for pattern in test_cor_patterns:
            try:
                existing = frappe.get_all(
                    "Critical Operation Rule",
                    filters={"operation_name": pattern},
                    pluck="name",
                )
                for name in existing:
                    frappe.delete_doc("Critical Operation Rule", name, force=True)
                if existing:
                    frappe.db.commit()
            except Exception:
                pass

    def tearDown(self):
        for cor_name in self._created_cors:
            try:
                frappe.delete_doc("Critical Operation Rule", cor_name, force=True)
                frappe.db.commit()
            except Exception:
                pass
        frappe.cache().delete_value("critical_operation_rules")
        super().tearDown()

    def _create_test_cor(self, operation_name: str, **kwargs) -> str:
        defaults = {
            "operation_type": "utility",
            "security_level": "low",
            "enabled": 1,
            "rate_limit_calls": 3,
            "rate_limit_period_seconds": 60,
            "rate_limit_scope": "per_user",
            "audit_level": "minimal",
            "requires_justification": 0,
        }
        defaults.update(kwargs)

        cor = frappe.get_doc({
            "doctype": "Critical Operation Rule",
            "operation_name": operation_name,
            **defaults
        })
        cor.flags.ignore_permissions = True
        cor.insert()
        frappe.db.commit()  # Commit to ensure COR is visible to db.get_value
        self._created_cors.append(cor.name)
        frappe.cache().delete_value(f"critical_operation_rule:{operation_name}")
        return cor.name

    def test_global_scope_shared_across_users(self):
        """Verify that global scope shares counter across all users"""
        operation_name = "test_global_scope"
        self._create_test_cor(
            operation_name=operation_name,
            rate_limit_calls=4,
            rate_limit_scope="global",
        )

        user1 = self.create_test_user("global_user1@test.com", roles=["Verenigingen Staff"])
        user2 = self.create_test_user("global_user2@test.com", roles=["Verenigingen Staff"])

        # Raw delete (not delete_value) to match the raw incrby key written by the
        # engine; keys are site-namespaced. Global scope has no user/ip suffix.
        frappe.cache().delete(f"cor_rate_limit:{frappe.local.site}:interactive:{operation_name}")

        original_in_test = getattr(frappe.flags, "in_test", False)
        try:
            frappe.flags.in_test = False  # Mock justified: Infrastructure - context flag

            # Mock HTTP request to force INTERACTIVE context
            with mock_http_request():
                # User 1 makes 2 calls
                with self.set_user(user1.email):
                    for _ in range(2):
                        r = self.framework.rate_limiter.check_rate_limit(
                            operation_name,
                            context=ExecutionContext.INTERACTIVE,
                            force_check=True,
                        )
                        self.assertTrue(r.allowed)

                # User 2 makes 2 more calls - global scope shares the counter
                with self.set_user(user2.email):
                    r3 = self.framework.rate_limiter.check_rate_limit(
                        operation_name, context=ExecutionContext.INTERACTIVE, force_check=True
                    )
                    self.assertTrue(r3.allowed, "3rd global call should still be allowed")
                    r4 = self.framework.rate_limiter.check_rate_limit(
                        operation_name, context=ExecutionContext.INTERACTIVE, force_check=True
                    )
                    self.assertTrue(r4.allowed, "4th global call should still be allowed")

                    # 5th total call should exceed the shared global limit of 4
                    r5 = self.framework.rate_limiter.check_rate_limit(
                        operation_name, context=ExecutionContext.INTERACTIVE, force_check=True
                    )
                    self.assertFalse(
                        r5.allowed, "5th global call should exceed the shared limit"
                    )
                    self.assertEqual(r5.current_count, 5)

        finally:
            frappe.flags.in_test = original_in_test  # Mock justified: Infrastructure - restore


class TestRateLimitKeyNamespacing(EnhancedTestCase):
    """Audit #7: rate-limit counter keys must be namespaced per site.

    The engine reads/writes counters via raw redis ops (incrby/expire/get) that
    bypass RedisWrapper.make_key, so without an explicit site prefix a shared
    Redis would collapse counters across tenants. Guard the key format directly.
    """

    def test_build_cache_key_includes_site(self):
        from verenigingen.utils.security.rate_limit_engine import get_rate_limit_engine

        engine = get_rate_limit_engine()
        site = frappe.local.site

        global_key = engine._build_cache_key("some_op", "global", "interactive")
        self.assertEqual(global_key, f"cor_rate_limit:{site}:interactive:some_op")

        user_key = engine._build_cache_key("some_op", "per_user", "interactive")
        self.assertTrue(user_key.startswith(f"cor_rate_limit:{site}:interactive:some_op:"))
        # The site segment must sit between the prefix and the operation, so two
        # different sites can never produce the same key for the same op/user.
        self.assertIn(f":{site}:", user_key)


@contextmanager
def _guest_request_from_ip(ip: str):
    """Force INTERACTIVE context with a specific REMOTE_ADDR, as a Guest caller.

    Mirrors mock_http_request() above but parameterizes the source IP, so two
    "different visitors" can be simulated by varying only the IP -- both run
    as frappe.session.user == "Guest", which is exactly the case that collapses
    into a single shared bucket under rate_limit_scope "per_user" (#969).
    """
    original_request = getattr(frappe.local, "request", None)
    original_user = frappe.session.user
    try:
        mock_request = MagicMock()
        mock_request.method = "GET"
        mock_request.environ = {"REMOTE_ADDR": ip}
        frappe.local.request = mock_request  # Mock justified: Infrastructure - simulated request
        frappe.set_user("Guest")
        yield
    finally:
        frappe.set_user(original_user)
        if original_request is None:
            if hasattr(frappe.local, "request"):
                delattr(frappe.local, "request")
        else:
            frappe.local.request = original_request  # Mock justified: Infrastructure - restore


@contextlib.contextmanager
def _wsgi_request(remote_addr: str, forwarded_for: str = None, user: str = "Guest"):
    """A real werkzeug request (not a stub) from ``remote_addr``, as ``user``.

    Real environ so the engine's get_client_ip() runs unmodified. ``frappe.local.request_ip``
    is set the way frappe.auth does (leftmost X-Forwarded-For, else the peer), so a fix that
    wrongly reads it sees the spoofable value.
    """
    from werkzeug.test import EnvironBuilder

    headers = {"X-Forwarded-For": forwarded_for} if forwarded_for else {}
    request = EnvironBuilder(environ_base={"REMOTE_ADDR": remote_addr}, headers=headers).get_request()
    original = (
        getattr(frappe.local, "request", None),
        getattr(frappe.local, "request_ip", None),
        frappe.session.user,
    )
    try:
        frappe.local.request = request  # Mock justified: Infrastructure - execution context
        frappe.local.request_ip = (forwarded_for or remote_addr).split(",")[0].strip()  # Mock justified: Infrastructure - execution context
        frappe.set_user(user)
        yield
    finally:
        # Mock justified: Infrastructure - restores the execution context patched above
        frappe.local.request, frappe.local.request_ip = original[0], original[1]
        frappe.set_user(original[2])


class TestGuestPerUserScopeKeysOnClientIp(EnhancedTestCase):
    """#1034: a per_user rule keyed every anonymous caller on the literal "Guest", so all
    visitors (and the payment webhooks) shared ONE bucket per endpoint and call 101 from
    anyone was refused before any signature check ran. A Guest is now keyed on the hardened
    client IP; authenticated users stay per-user."""

    OP = "zz_unruled_guest_probe_1034"  # no rule of its own -> _generic_api_fallback, per_user

    def setUp(self):
        super().setUp()
        self.engine = get_rate_limit_engine()
        self._clear()

    def tearDown(self):
        self._clear()
        super().tearDown()

    def _clear(self):
        # Raw redis keys: frappe.cache.delete_keys (site-prefixing) would not match them.
        for key in frappe.cache.keys(f"cor_rate_limit:{frappe.local.site}:*{self.OP}*"):
            frappe.cache.delete(key)

    def _key(self, scope="per_user"):
        return self.engine._build_cache_key(self.OP, scope, "interactive")

    def _check(self):
        return self.engine.check_rate_limit(self.OP, force_check=True)

    def test_the_probe_operation_really_is_on_the_per_user_fallback(self):
        """Control for every test below: they only mean something if this holds."""
        cfg = self.engine._get_cor_config(self.OP)
        self.assertEqual(cfg["rate_limit_scope"], "per_user")
        self.assertEqual(cfg["rate_limit_calls"], 100)

    def test_guests_from_different_ips_get_different_keys(self):
        with _wsgi_request("198.51.100.1"):
            first = self._key()
        with _wsgi_request("198.51.100.2"):
            second = self._key()
        self.assertNotEqual(first, second)
        self.assertIn("198.51.100.1", first)
        self.assertIn("198.51.100.2", second)

    def test_one_guest_ip_exhausting_its_budget_does_not_refuse_another(self):
        limit = self.engine._get_cor_config(self.OP)["rate_limit_calls"]
        with _wsgi_request("198.51.100.1"):
            for _ in range(limit):
                self.assertTrue(self._check().allowed)
            refused = self._check()
            self.assertFalse(refused.allowed)  # the limiter is live for this IP
            self.assertEqual(refused.current_count, limit + 1)
        with _wsgi_request("198.51.100.2"):
            fresh = self._check()
        self.assertTrue(fresh.allowed, fresh.reason)
        self.assertEqual(fresh.current_count, 1)

    def test_the_same_guest_ip_still_shares_one_bucket(self):
        with _wsgi_request("198.51.100.1"):
            self.assertEqual(self._check().current_count, 1)
            self.assertEqual(self._check().current_count, 2)

    def test_a_spoofed_forwarded_for_does_not_mint_a_new_bucket(self):
        """No trusted proxy is configured, so XFF is attacker data. frappe.local.request_ip
        (leftmost XFF) is the spoofable value that must NOT be used."""
        with _wsgi_request("198.51.100.1", forwarded_for="203.0.113.7"):
            first = self._key()
        with _wsgi_request("198.51.100.1", forwarded_for="203.0.113.8"):
            second = self._key()
        self.assertEqual(first, second)
        self.assertIn("198.51.100.1", first)

    def test_behind_the_bench_proxy_guests_are_keyed_on_the_forwarded_client(self):
        """Production shape here: gunicorn sees nginx (127.0.0.1) and nginx overwrites
        X-Forwarded-For with the real peer. Loopback is a trusted proxy by default."""
        with _wsgi_request("127.0.0.1", forwarded_for="203.0.113.7"):
            first = self._key()
        with _wsgi_request("127.0.0.1", forwarded_for="203.0.113.8"):
            second = self._key()
        self.assertNotEqual(first, second)
        self.assertTrue(first.endswith(":Guest:203.0.113.7"), first)

    def test_authenticated_users_stay_keyed_per_user_not_per_ip(self):
        with _wsgi_request("198.51.100.1", user="Administrator"):
            at_ip_1 = self._key()
        with _wsgi_request("198.51.100.2", user="Administrator"):
            at_ip_2 = self._key()
        self.assertEqual(at_ip_1, at_ip_2, "a logged-in user keeps one budget wherever they connect from")
        self.assertTrue(at_ip_1.endswith(":Administrator"))
        with _wsgi_request("198.51.100.1", user="Administrator"):
            admin = self._key()
        with _wsgi_request("198.51.100.1", user="Guest"):
            guest = self._key()
        self.assertNotEqual(admin, guest, "two callers on one IP, one logged in, must not share a bucket")

    def test_per_ip_and_global_scopes_are_unchanged_for_a_guest(self):
        with _wsgi_request("198.51.100.1"):
            per_ip_1, global_1 = self._key("per_ip"), self._key("global")
        with _wsgi_request("198.51.100.2"):
            per_ip_2, global_2 = self._key("per_ip"), self._key("global")
        self.assertNotEqual(per_ip_1, per_ip_2)
        self.assertEqual(global_1, global_2)
        self.assertTrue(per_ip_1.endswith(":198.51.100.1"))

    def test_a_guest_with_no_determinable_ip_shares_one_labelled_bucket(self):
        """Conscious choice: when get_client_ip() has nothing ("unknown" / no request) the Guest
        falls back to ONE shared bucket, still limited (fail closed), not unlimited. The key says
        so, so it is greppable and cannot collide with a real IP."""
        with _wsgi_request(""):  # a peer address of "" is what get_client_ip calls unknown
            blank = self._key()
        with _wsgi_request("198.51.100.1"):
            frappe.local.request = None  # Mock justified: Infrastructure - no HTTP request at all
            no_request = self._key()
        self.assertTrue(blank.endswith(":Guest:unknown"), blank)
        self.assertTrue(no_request.endswith(":Guest:test_environment"), no_request)

    def test_ipv6_guests_in_one_slash_64_share_one_counter_1766(self):
        """#1766: a /128 key let a client holding a /64 rotate addresses for free. Real
        requests from two addresses of one /64 must hit ONE counter through the real limiter."""
        with _wsgi_request("2001:db8:1::1"):
            self.assertEqual(self._check().current_count, 1)
            first = self._key()
        with _wsgi_request("2001:db8:1:0:ffff:ffff:ffff:ffff"):
            second = self._check()
            self.assertEqual(second.current_count, 2, "same /64 must share one counter")
            self.assertEqual(self._key(), first)

    def test_ipv6_guests_in_different_slash_64s_keep_separate_budgets_1766(self):
        """Control: /64 neighbours (differing in the 4th hextet) must NOT collapse, which a
        /48 or wider mask would do."""
        with _wsgi_request("2001:db8:1:0::1"):
            self.assertEqual(self._check().current_count, 1)
            first = self._key()
        with _wsgi_request("2001:db8:1:1::1"):
            other = self._check()
            self.assertEqual(other.current_count, 1)
            self.assertNotEqual(self._key(), first)

    def test_ipv6_normalisation_leaves_ipv4_keys_verbatim_1766(self):
        """Control: IPv4 is not masked (a /24 mask would merge these two)."""
        with _wsgi_request("198.51.100.1"):
            first = self._key()
        with _wsgi_request("198.51.100.2"):
            second = self._key()
        self.assertNotEqual(first, second)
        self.assertTrue(first.endswith(":Guest:198.51.100.1"), first)

    def test_ipv4_mapped_guest_shares_the_plain_ipv4_bucket_but_distinct_ipv4s_stay_apart_1766(self):
        """A dual-stack client seen as ::ffff:a.b.c.d and as a.b.c.d is ONE client (one budget);
        a /64 mask applied to mapped addresses would instead merge every IPv4 client."""
        with _wsgi_request("::ffff:198.51.100.1"):
            mapped = self._key()
        with _wsgi_request("198.51.100.1"):
            plain = self._key()
        with _wsgi_request("::ffff:198.51.100.2"):
            other = self._key()
        self.assertEqual(mapped, plain)
        self.assertNotEqual(mapped, other)

    def test_headers_read_the_same_key_the_check_writes(self):
        limit = self.engine._get_cor_config(self.OP)["rate_limit_calls"]
        with _wsgi_request("198.51.100.1"):
            for _ in range(3):
                self._check()
            self.assertEqual(self.engine.get_rate_limit_headers(self.OP)["X-RateLimit-Remaining"], str(limit - 3))
        with _wsgi_request("198.51.100.2"):
            self.assertEqual(self.engine.get_rate_limit_headers(self.OP)["X-RateLimit-Remaining"], str(limit))


class TestRetryPaymentRateLimitScope(EnhancedTestCase):
    """#969 review finding: retry_payment shipped with no dedicated Critical
    Operation Rule, so it fell back to _generic_api_fallback's per_user scope.
    For a Guest caller frappe.session.user is the literal string "Guest" for
    every anonymous visitor, so per_user collapsed into ONE shared bucket for
    the whole site -- weak against a patient attacker guessing donor_email
    (see the ownership check added in the same fix) and a live DoS vector
    against every legitimate donor retrying a failed payment.

    verenigingen/fixtures/critical_operation_rule.json now ships a dedicated
    per_ip-scoped record for retry_payment (and its donate_/api_ naming
    variants); a patch seeds it onto already-migrated sites. These tests
    verify the record's shape and that per_ip genuinely separates Guest
    callers by IP rather than sharing one bucket.
    """

    OPERATION_KEY = "verenigingen.templates.pages.donate.retry_payment"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.framework = _get_fresh_framework()

    def setUp(self):
        super().setUp()
        # Idempotent: creates the fixture-defined records if a given site's
        # patches haven't run yet, no-ops (skips) if they're already present.
        # Real, permanent app configuration -- not a test fixture -- so this
        # is never torn down.
        from verenigingen.setup.critical_operation_rules_setup import (
            add_missing_critical_operation_rules,
        )

        add_missing_critical_operation_rules()
        frappe.cache().delete_value("critical_operation_rules")
        for ip in ("203.0.113.10", "203.0.113.20", "2001:db8:7::/64", "2001:db8:7:1::/64"):
            frappe.cache().delete(
                f"cor_rate_limit:{frappe.local.site}:interactive:{self.OPERATION_KEY}:{ip}"
            )

    def test_retry_payment_has_a_dedicated_per_ip_cor_record(self):
        """retry_payment must no longer inherit the per_user generic fallback."""
        record = frappe.db.get_value(
            "Critical Operation Rule",
            {"operation_name": "retry_payment", "enabled": 1},
            ["rate_limit_scope", "rate_limit_calls", "rate_limit_period_seconds"],
            as_dict=True,
        )
        self.assertIsNotNone(record, "retry_payment must have its own Critical Operation Rule")
        self.assertEqual(
            record.rate_limit_scope,
            "per_ip",
            "retry_payment must NOT use per_user scope -- for a Guest caller that "
            "scope collapses into one shared bucket for every anonymous visitor",
        )
        # Distinct from _generic_api_fallback's 100/hour -- proves a dedicated
        # record is actually being read, not the fallback under a new name.
        self.assertLess(record.rate_limit_calls, 100)

    def test_guest_callers_from_different_ips_get_separate_buckets(self):
        """Two anonymous visitors (same session user "Guest", different IPs)
        must not share one rate-limit counter.

        Before the fix, both of these calls would collide on the identical
        cache key cor_rate_limit:<site>:interactive:retry_payment:Guest.
        """
        max_calls = frappe.db.get_value(
            "Critical Operation Rule", {"operation_name": "retry_payment"}, "rate_limit_calls"
        )

        with _guest_request_from_ip("203.0.113.10"):
            self.assertEqual(frappe.session.user, "Guest")
            for i in range(max_calls):
                result = self.framework.rate_limiter.check_rate_limit(
                    self.OPERATION_KEY, context=ExecutionContext.INTERACTIVE, force_check=True
                )
                self.assertTrue(result.allowed, f"IP 1 call {i + 1}/{max_calls} should succeed")
            # IP 1 has now exhausted its own bucket.
            exhausted = self.framework.rate_limiter.check_rate_limit(
                self.OPERATION_KEY, context=ExecutionContext.INTERACTIVE, force_check=True
            )
            self.assertFalse(exhausted.allowed, "IP 1 must be refused once its own bucket is exhausted")

        # A second Guest visitor from a DIFFERENT IP must still have a fresh
        # budget -- if scope were per_user (or global-by-accident for Guest),
        # this call would already be denied because "Guest" was exhausted above.
        with _guest_request_from_ip("203.0.113.20"):
            self.assertEqual(frappe.session.user, "Guest")
            fresh = self.framework.rate_limiter.check_rate_limit(
                self.OPERATION_KEY, context=ExecutionContext.INTERACTIVE, force_check=True
            )
            self.assertTrue(
                fresh.allowed,
                "A different Guest visitor (different IP) must not inherit IP 1's exhausted budget",
            )
            self.assertEqual(fresh.current_count, 1)

    def test_per_ip_rule_buckets_ipv6_by_slash_64_1766(self):
        """The per_ip scope shares the Guest bucket's /128 hole: two addresses of one /64 must hit
        ONE counter on the real retry_payment per_ip rule; another /64 keeps its own."""
        with _guest_request_from_ip("2001:db8:7::1"):
            first = self.framework.rate_limiter.check_rate_limit(
                self.OPERATION_KEY, context=ExecutionContext.INTERACTIVE, force_check=True
            )
        with _guest_request_from_ip("2001:db8:7:0:aaaa::2"):
            second = self.framework.rate_limiter.check_rate_limit(
                self.OPERATION_KEY, context=ExecutionContext.INTERACTIVE, force_check=True
            )
        with _guest_request_from_ip("2001:db8:7:1::1"):
            other_64 = self.framework.rate_limiter.check_rate_limit(
                self.OPERATION_KEY, context=ExecutionContext.INTERACTIVE, force_check=True
            )
        self.assertEqual((first.current_count, second.current_count), (1, 2))
        self.assertEqual(other_64.current_count, 1)


class TestInitiatePaymentRateLimitScope(EnhancedTestCase):
    """#1048 review finding: verenigingen_payments.hooks.api.initiate_payment
    shipped guest-reachable with no dedicated Critical Operation Rule, so it
    fell back to _generic_api_fallback's per_user scope -- the same defect
    fixed for donate.py's retry_payment in #969 (see
    TestRetryPaymentRateLimitScope above). For a Guest caller
    frappe.session.user is the literal string "Guest" for every anonymous
    visitor, so per_user collapsed into ONE shared bucket for the whole site.

    verenigingen/fixtures/critical_operation_rule.json now ships a dedicated
    per_ip-scoped record for initiate_payment; a patch seeds it onto
    already-migrated sites. These tests verify the record's shape and that
    per_ip genuinely separates Guest callers by IP rather than sharing one
    bucket, mirroring TestRetryPaymentRateLimitScope's assertions.
    """

    OPERATION_KEY = "verenigingen.verenigingen_payments.hooks.api.initiate_payment"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.framework = _get_fresh_framework()

    def setUp(self):
        super().setUp()
        # Idempotent: creates the fixture-defined record if a given site's
        # patches haven't run yet, no-ops (skips) if it's already present.
        # Real, permanent app configuration -- not a test fixture -- so this
        # is never torn down.
        from verenigingen.setup.critical_operation_rules_setup import (
            add_missing_critical_operation_rules,
        )

        add_missing_critical_operation_rules()
        frappe.cache().delete_value("critical_operation_rules")
        for ip in ("203.0.113.30", "203.0.113.40"):
            frappe.cache().delete(
                f"cor_rate_limit:{frappe.local.site}:interactive:{self.OPERATION_KEY}:{ip}"
            )

    def test_initiate_payment_has_a_dedicated_per_ip_cor_record(self):
        """initiate_payment must no longer inherit the per_user generic fallback."""
        record = frappe.db.get_value(
            "Critical Operation Rule",
            {"operation_name": "initiate_payment", "enabled": 1},
            ["rate_limit_scope", "rate_limit_calls", "rate_limit_period_seconds"],
            as_dict=True,
        )
        self.assertIsNotNone(record, "initiate_payment must have its own Critical Operation Rule")
        self.assertEqual(
            record.rate_limit_scope,
            "per_ip",
            "initiate_payment must NOT use per_user scope -- for a Guest caller that "
            "scope collapses into one shared bucket for every anonymous visitor",
        )
        # Distinct from _generic_api_fallback's 100/hour -- proves a dedicated
        # record is actually being read, not the fallback under a new name.
        self.assertLess(record.rate_limit_calls, 100)

    def test_guest_callers_from_different_ips_get_separate_buckets(self):
        """Two anonymous visitors (same session user "Guest", different IPs)
        must not share one rate-limit counter.

        Before the fix, both of these calls would collide on the identical
        cache key cor_rate_limit:<site>:interactive:initiate_payment:Guest.
        """
        max_calls = frappe.db.get_value(
            "Critical Operation Rule", {"operation_name": "initiate_payment"}, "rate_limit_calls"
        )

        with _guest_request_from_ip("203.0.113.30"):
            self.assertEqual(frappe.session.user, "Guest")
            for i in range(max_calls):
                result = self.framework.rate_limiter.check_rate_limit(
                    self.OPERATION_KEY, context=ExecutionContext.INTERACTIVE, force_check=True
                )
                self.assertTrue(result.allowed, f"IP 1 call {i + 1}/{max_calls} should succeed")
            # IP 1 has now exhausted its own bucket.
            exhausted = self.framework.rate_limiter.check_rate_limit(
                self.OPERATION_KEY, context=ExecutionContext.INTERACTIVE, force_check=True
            )
            self.assertFalse(exhausted.allowed, "IP 1 must be refused once its own bucket is exhausted")

        # A second Guest visitor from a DIFFERENT IP must still have a fresh
        # budget -- if scope were per_user (or global-by-accident for Guest),
        # this call would already be denied because "Guest" was exhausted above.
        with _guest_request_from_ip("203.0.113.40"):
            self.assertEqual(frappe.session.user, "Guest")
            fresh = self.framework.rate_limiter.check_rate_limit(
                self.OPERATION_KEY, context=ExecutionContext.INTERACTIVE, force_check=True
            )
            self.assertTrue(
                fresh.allowed,
                "A different Guest visitor (different IP) must not inherit IP 1's exhausted budget",
            )
            self.assertEqual(fresh.current_count, 1)
