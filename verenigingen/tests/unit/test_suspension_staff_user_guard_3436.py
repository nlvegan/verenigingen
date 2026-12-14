"""A suspension must never disable a staff user (#3436, sibling of #3219).

`suspend_member_safe(suspend_user=True)` set `enabled = 0` on the member's linked User with no
staff check. Ruling (maintainer, 2026-12-01): apply the #3219 termination guard as it is. A staff
user (`MemberRoleService._is_staff_account`) is skipped and the refusal is recorded exactly as in
#3219 (Error Log + one ToDo per enabled Verenigingen Administrator, fallback Administrator);
the member and team suspension proceed; unsuspend is unchanged.

Drives the REAL staff endpoint `suspension_api.suspend_member`. Probe shortcuts, stated:
`Member.user` is set with `db.set_value` to link the fixture user (linking flows are #3217's
territory); the fail-closed test patches `MemberRoleService._is_staff_account` to raise.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.unit.test_termination_safe_helpers_report_failures_2517 import _Base

STAFF_TITLE = "Suspension: staff user account NOT disabled"
FAILED_CHECK_TITLE = "Suspension: user account NOT disabled, staff check failed"


class TestSuspensionStaffUserGuard3436(_Base):
    def setUp(self):
        super().setUp()
        self.expectErrorLog(STAFF_TITLE, FAILED_CHECK_TITLE)
        self._log_base_3436 = frappe.db.count("Error Log", {"method": STAFF_TITLE})

    def _link_user_3436(self, roles):
        email = f"susp3436-{frappe.generate_hash(length=8)}@example.com"
        user = frappe.get_doc(
            {"doctype": "User", "email": email, "first_name": "Guard3436", "enabled": 1, "send_welcome_email": 0}
        )
        for role in roles:
            user.append("roles", {"role": role})
        user.insert(ignore_permissions=True)
        frappe.db.set_value("Member", self.member.name, "user", email)
        return email

    def _enabled_3436(self, email):
        frappe.clear_cache(user=email)
        return frappe.db.get_value("User", email, "enabled")

    def _suspend_3436(self):
        from verenigingen.api.suspension_api import suspend_member

        result = suspend_member(self.member.name, "policy")
        return result.to_dict() if hasattr(result, "to_dict") else result

    def _todos_3436(self):
        return frappe.get_all(
            "ToDo",
            filters={"reference_type": "Member", "reference_name": self.member.name},
            fields=["description", "allocated_to", "status"],
        )

    def test_a_system_manager_user_stays_enabled_and_the_refusal_is_recorded(self):
        email = self._link_user_3436(("System Manager", "Verenigingen Member"))
        log_before = frappe.db.count("Error Log", {"method": STAFF_TITLE})

        body = self._suspend_3436()

        self.assertEqual(self._enabled_3436(email), 1, "a staff user's account was disabled")
        self.assertEqual(frappe.db.count("Error Log", {"method": STAFF_TITLE}), log_before + 1)
        todos = self._todos_3436()
        self.assertTrue(todos, "no ToDo alerts staff to the refusal")
        self.assertTrue(all(email in t.description and t.status == "Open" for t in todos))
        self.assertTrue(all(t.allocated_to != email for t in todos))
        # The member and the team suspension still proceed; the skipped step is reported.
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "status"), "Suspended")
        self.assertEqual(self._team_row_state().is_active, 0)
        data = body.get("data") or {}
        self.assertTrue(data.get("partial"), body)
        self.assertTrue(any(email in e and "NOT disabled" in e for e in data["errors"]), data)
        self.assertFalse(any("User account suspended" in a for a in data.get("actions_taken", [])), data)

    def test_it_fails_closed_when_the_staff_check_errors(self):
        """Fault injected: the classifier raises. An ordinary user is used on purpose, so only
        the fail-closed branch can keep it enabled."""
        email = self._link_user_3436(("Verenigingen Member",))
        from verenigingen.services.member.account.member_role_service import MemberRoleService

        with patch.object(MemberRoleService, "_is_staff_account", side_effect=RuntimeError("db hiccup")):
            self._suspend_3436()

        self.assertEqual(self._enabled_3436(email), 1)
        self.assertTrue(frappe.db.count("Error Log", {"method": FAILED_CHECK_TITLE}) > 0)
        self.assertTrue(self._todos_3436())
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "status"), "Suspended")

    def test_control_an_ordinary_member_user_is_still_disabled(self):
        email = self._link_user_3436(("Verenigingen Member",))

        body = self._suspend_3436()

        self.assertEqual(self._enabled_3436(email), 0)
        self.assertFalse(self._todos_3436())
        self.assertFalse((body.get("data") or {}).get("partial"), body)
        self.assertEqual(self._team_row_state().is_active, 0)

    def test_a_second_suspension_does_not_duplicate_the_alert(self):
        email = self._link_user_3436(("System Manager",))

        self._suspend_3436()
        self._suspend_3436()

        self.assertEqual(self._enabled_3436(email), 1)
        self.assertEqual(frappe.db.count("Error Log", {"method": STAFF_TITLE}) - self._log_base_3436, 1)
        self.assertEqual(len(self._todos_3436()), len({t.allocated_to for t in self._todos_3436()}))

    def test_unsuspend_still_re_enables_a_disabled_user(self):
        """Unsuspend is unchanged: it re-enables whatever suspension disabled (ordinary user here)."""
        from verenigingen.services.termination.termination_integration import unsuspend_member_safe

        email = self._link_user_3436(("Verenigingen Member",))
        self._suspend_3436()
        self.assertEqual(self._enabled_3436(email), 0)

        unsuspend_member_safe(self.member.name, "appeal", restore_teams=False)

        self.assertEqual(self._enabled_3436(email), 1)
