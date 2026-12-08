"""#2895: coverage for the ``__wrapped__`` branch of
``FrappeWhitelistAdapter.get_allowed_http_methods``.

Uses the REAL ``frappe.whitelist`` registry and real ``functools.wraps``
wrappers (which set ``__wrapped__``), not a mock of the registry. The branch
matters because a non-re-registering outer decorator (plain ``@wraps``) can sit
between a security decorator and the whitelisted function: the branch stops the
wrapper falling back to the POST-only default and keeps the inner function's
registered methods. A GET-only method list is used here only because it is
distinguishable from that default; no production endpoint is GET-only today
(the ~21 production functions that reach this branch, e.g. in
sepa_reconciliation and dd_batch_*, all carry Frappe's default four methods).
"""

import functools

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.utils.security.frappe_whitelist_adapter import FrappeWhitelistAdapter


def _plain_wrap_2895(inner):
    """A decorator that wraps WITHOUT registering (like handle_api_error)."""

    @functools.wraps(inner)
    def outer(*args, **kwargs):
        return inner(*args, **kwargs)

    return outer


class TestWhitelistAdapterWrappedMethods2895(FrappeTestCase):
    def setUp(self):
        super().setUp()
        self.adapter = FrappeWhitelistAdapter()
        self._added = []

    def tearDown(self):
        for fn in self._added:
            frappe.whitelisted.discard(fn)
            frappe.allowed_http_methods_for_whitelisted_func.pop(fn, None)
        super().tearDown()

    def _untrack_on_teardown_2895(self, *fns):
        self._added.extend(fns)

    def _whitelisted_get_only(self):
        @frappe.whitelist(methods=["GET"])
        def inner_2895():
            return 1

        self._untrack_on_teardown_2895(inner_2895)
        return inner_2895

    def _assert_get_only_2895(self, methods):
        """GET-only, not the POST default. frappe registers a tuple and, since version-16, adds QUERY after
        GET (#3823), so the fixture's own registration is the reference, not a hard-coded ["GET"]."""
        self.assertIn("GET", methods)
        self.assertNotIn("POST", methods)

    def test_wrapped_registered_inner_methods_are_returned(self):
        inner = self._whitelisted_get_only()
        outer = _plain_wrap_2895(inner)
        self._untrack_on_teardown_2895(outer)

        self.assertIs(outer.__wrapped__, inner)
        self.assertNotIn(outer, frappe.allowed_http_methods_for_whitelisted_func)
        self.assertEqual(
            self.adapter.get_allowed_http_methods(outer), frappe.allowed_http_methods_for_whitelisted_func[inner]
        )
        self._assert_get_only_2895(self.adapter.get_allowed_http_methods(outer))

    def test_wrapped_unregistered_inner_returns_none(self):
        def bare_2895():
            return 1

        outer = _plain_wrap_2895(bare_2895)
        self.assertIs(outer.__wrapped__, bare_2895)
        self.assertIsNone(self.adapter.get_allowed_http_methods(outer))

    def test_direct_registration_wins_over_wrapped(self):
        inner = self._whitelisted_get_only()
        outer = _plain_wrap_2895(inner)
        frappe.allowed_http_methods_for_whitelisted_func[outer] = ["PUT"]
        self._untrack_on_teardown_2895(outer)

        self.assertEqual(self.adapter.get_allowed_http_methods(outer), ["PUT"])

    def test_register_wrapper_keeps_inner_get_restriction_not_post_default(self):
        inner = self._whitelisted_get_only()
        outer = _plain_wrap_2895(inner)
        self._untrack_on_teardown_2895(outer)

        def security_wrapper_2895():
            pass

        self._untrack_on_teardown_2895(security_wrapper_2895)
        self.adapter.register_http_methods(security_wrapper_2895, outer)

        registered = frappe.allowed_http_methods_for_whitelisted_func[security_wrapper_2895]
        self.assertEqual(registered, frappe.allowed_http_methods_for_whitelisted_func[inner])
        self._assert_get_only_2895(registered)
