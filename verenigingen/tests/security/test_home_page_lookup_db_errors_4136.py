"""#4136: ``auth_hooks.get_default_home_page`` must not read a lock error as "no Member / no Volunteer".

A user who is linked to a Member (or Volunteer) but holds no matching role is routed to
/member_portal ONLY by the identity lookup. If that lookup raises 1213/1205 and the handler
swallows it, the user is silently sent to /app. Lock errors must reach the caller (#958);
an ordinary error still degrades to the role checks but now leaves an Error Log row.

FAULT INJECTION (stated, not a probe shortcut for a flow): the lookups are real, the fault is
injected by patching the name ``auth_hooks`` calls (``get_member_name_for_board_access`` /
``get_volunteer_name_for_user``), because a real 1213 cannot be provoked on demand from one
connection. The Volunteer seam must be patched at auth_hooks, not at ``frappe.db.get_value``:
``get_volunteer_name_for_user`` carries its own swallow (#4042).

PROBE SHORTCUTS: ``Member.user`` / ``Volunteer.user`` are set with ``db.set_value`` (what staff do
through the form field); roles are removed with ``remove_roles``.
"""

from unittest.mock import patch

import frappe

from verenigingen import auth_hooks
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

MEMBER_TITLE = "Home page: Member lookup failed"
VOLUNTEER_TITLE = "Home page: Volunteer lookup failed"


class TestHomePageLookupDbErrors4136(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member_user = self._roleless_user("member")
        member = self.create_test_member(email=self.member_user)
        frappe.db.set_value("Member", member.name, "user", self.member_user, update_modified=False)

        self.volunteer_user = self._roleless_user("vol")
        vol_member = self.create_test_member(email=f"hp4136-volm-{frappe.generate_hash(length=8)}@example.com")
        volunteer = self.create_test_volunteer(member=vol_member)
        frappe.db.set_value("Volunteer", volunteer.name, "user", self.volunteer_user, update_modified=False)

        for user in (self.member_user, self.volunteer_user):
            # the control needs a user whose ONLY route to the portal is the identity lookup
            self.assertFalse(auth_hooks.has_member_role(user), user)
            self.assertFalse(auth_hooks.has_volunteer_role(user), user)

    def _roleless_user(self, tag):
        email = f"hp4136-{tag}-{frappe.generate_hash(length=8)}@example.com"
        self.create_test_user_with_roles(email=email, roles=["Verenigingen Member"])
        frappe.get_doc("User", email).remove_roles("Verenigingen Member")
        return email

    def _error_rows(self, title):
        return frappe.db.count("Error Log", {"method": title})

    # ---- controls: no fault, the linked users are routed to the portal ----

    def test_control_member_linked_user_without_role_routes_to_portal(self):
        self.assertEqual(auth_hooks.get_default_home_page(self.member_user), "/member_portal")

    def test_control_volunteer_linked_user_without_role_routes_to_portal(self):
        self.assertEqual(auth_hooks.get_default_home_page(self.volunteer_user), "/member_portal")

    # ---- lock errors propagate ----

    def test_member_lookup_lock_errors_propagate(self):
        for exc in (frappe.QueryDeadlockError("1213 injected"), frappe.QueryTimeoutError("1205 injected")):
            with patch.object(auth_hooks, "get_member_name_for_board_access", side_effect=exc):
                with self.assertRaises(type(exc)):
                    auth_hooks.get_default_home_page(self.member_user)

    def test_volunteer_lookup_lock_errors_propagate(self):
        for exc in (frappe.QueryDeadlockError("1213 injected"), frappe.QueryTimeoutError("1205 injected")):
            with patch.object(auth_hooks, "get_volunteer_name_for_user", side_effect=exc):
                with self.assertRaises(type(exc)):
                    auth_hooks.get_default_home_page(self.volunteer_user)

    # ---- ordinary errors still degrade, and now leave a trace ----

    def test_member_lookup_ordinary_error_degrades_and_is_logged(self):
        before = self._error_rows(MEMBER_TITLE)
        with patch.object(
            auth_hooks, "get_member_name_for_board_access", side_effect=RuntimeError("boom-4136")
        ):
            route = auth_hooks.get_default_home_page(self.member_user)
        # role checks ran: no member role, and the linked user has no Volunteer, so /app
        self.assertEqual(route, "/app")
        self.assertEqual(self._error_rows(MEMBER_TITLE), before + 1)
        self.assertIn(
            "boom-4136",
            frappe.get_all("Error Log", {"method": MEMBER_TITLE}, "error", order_by="creation desc", limit=1)[0].error,
        )

    def test_volunteer_lookup_ordinary_error_degrades_and_is_logged(self):
        before = self._error_rows(VOLUNTEER_TITLE)
        with patch.object(auth_hooks, "get_volunteer_name_for_user", side_effect=RuntimeError("boom-4136")):
            route = auth_hooks.get_default_home_page(self.volunteer_user)
        self.assertEqual(route, "/app")
        self.assertEqual(self._error_rows(VOLUNTEER_TITLE), before + 1)
