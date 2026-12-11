"""#4145: ``auth_hooks.has_member_role`` / ``has_volunteer_role`` must not read a lock error as "no role".

``frappe.get_roles`` is cached per user (``cache.hget``), but a cold cache runs a real
``Has Role`` query, so 1213/1205 are reachable there. Swallowing them returned False, and
``get_default_home_page`` then sent a role-holder with no linked Member/Volunteer to /app (#958).

FAULT INJECTION (stated): a real 1213 cannot be provoked on demand from one connection, so
``frappe.get_roles`` (the one DB-touching call inside each ``try``) is patched to raise. The
checks are driven both directly and through the real caller ``get_default_home_page``.
"""

from unittest.mock import patch

import frappe

from verenigingen import auth_hooks
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

MEMBER_TITLE = "Role check: Member role lookup failed"
VOLUNTEER_TITLE = "Role check: Volunteer role lookup failed"
LOCK_ERRORS = (frappe.QueryDeadlockError("1213 injected"), frappe.QueryTimeoutError("1205 injected"))


class TestRoleCheckDbErrors4145(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member_user = self._user(["Verenigingen Member"])
        self.volunteer_user = self._user(["Verenigingen Volunteer"])
        self.plain_user = self._user([])

    def _user(self, roles):
        email = f"rc4145-{frappe.generate_hash(length=8)}@example.com"
        self.create_test_user_with_roles(email=email, roles=roles or ["Verenigingen Member"])
        if not roles:
            frappe.get_doc("User", email).remove_roles("Verenigingen Member")
        return email

    def _rows(self, title):
        return frappe.db.count("Error Log", {"method": title})

    # ---- controls: a real role holder gets True, a non-holder False ----

    def test_control_role_holders_get_true_and_others_false(self):
        self.assertTrue(auth_hooks.has_member_role(self.member_user))
        self.assertTrue(auth_hooks.has_volunteer_role(self.volunteer_user))
        self.assertFalse(auth_hooks.has_member_role(self.plain_user))
        self.assertFalse(auth_hooks.has_volunteer_role(self.plain_user))

    def test_control_home_page_routes_role_holders_to_portal(self):
        self.assertEqual(auth_hooks.get_default_home_page(self.member_user), "/member_portal")
        self.assertEqual(auth_hooks.get_default_home_page(self.volunteer_user), "/member_portal")

    # ---- lock errors propagate, directly and through the real caller ----

    def test_lock_errors_propagate_from_both_checks(self):
        for exc in LOCK_ERRORS:
            for check in (auth_hooks.has_member_role, auth_hooks.has_volunteer_role):
                with self.subTest(check=check.__name__, exc=type(exc).__name__):
                    with patch.object(frappe, "get_roles", side_effect=exc):
                        with self.assertRaises(type(exc)):
                            check(self.member_user)

    def test_lock_error_propagates_through_get_default_home_page(self):
        for exc in LOCK_ERRORS:
            with self.subTest(exc=type(exc).__name__):
                with patch.object(frappe, "get_roles", side_effect=exc):
                    with self.assertRaises(type(exc)):
                        auth_hooks.get_default_home_page(self.member_user)

    # ---- ordinary errors still degrade to False and leave a trace ----

    def test_ordinary_error_degrades_to_false_and_is_logged(self):
        for check, title in (
            (auth_hooks.has_member_role, MEMBER_TITLE),
            (auth_hooks.has_volunteer_role, VOLUNTEER_TITLE),
        ):
            with self.subTest(check=check.__name__):
                before = self._rows(title)
                with patch.object(frappe, "get_roles", side_effect=RuntimeError("boom-4145")):
                    self.assertFalse(check(self.member_user))
                self.assertEqual(self._rows(title), before + 1)
                logged = frappe.get_all(
                    "Error Log", {"method": title}, "error", order_by="creation desc", limit=1
                )[0].error
                self.assertIn("boom-4145", logged)
