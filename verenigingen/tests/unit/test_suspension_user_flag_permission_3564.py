"""A refused User save must not be reported as a suspension / reactivation (#3564).

`suspend_member_safe` and `unsuspend_member_safe` swallowed a PermissionError from
`user_doc.save()` (recording it in `errors`) and then set `user_suspended` /
`user_unsuspended` True and appended "User account suspended" / "reactivated" anyway.

Drives the REAL helpers; the failure is injected below them (`User.save`). Probe shortcuts,
stated: `Member.user` is linked with `db.set_value`; the unsuspend test reaches the disabled
user through the real `suspend_member_safe`.
"""

import frappe

from verenigingen.tests.unit.test_termination_safe_helpers_report_failures_2517 import _Base


class TestUserFlagOnPermissionError3564(_Base):
    def _link_user_3564(self):
        email = f"flag3564-{frappe.generate_hash(length=8)}@example.com"
        user = frappe.get_doc(
            {"doctype": "User", "email": email, "first_name": "Flag3564", "enabled": 1, "send_welcome_email": 0}
        )
        user.append("roles", {"role": "Verenigingen Member"})
        user.insert(ignore_permissions=True)
        frappe.db.set_value("Member", self.member.name, "user", email)
        return email

    def _enabled_3564(self, email):
        frappe.clear_cache(user=email)
        return frappe.db.get_value("User", email, "enabled")

    def _refuse_user_save_3564(self, email):
        from frappe.core.doctype.user.user import User

        return self._failing_save_for(User, {email}, frappe.PermissionError("no user write"))

    def test_a_refused_user_save_is_not_reported_as_a_suspension(self):
        from verenigingen.services.termination.termination_integration import suspend_member_safe

        email = self._link_user_3564()
        with self._refuse_user_save_3564(email):
            results = suspend_member_safe(self.member.name, "policy", suspend_teams=False)

        self.assertTrue(results["member_suspended"])
        self.assertFalse(results["user_suspended"], results)
        self.assertFalse(any("User account suspended" in a for a in results["actions_taken"]), results)
        self.assertTrue(any("Permission denied for user suspension" in e for e in results["errors"]), results)
        self.assertEqual(self._enabled_3564(email), 1)

    def test_control_a_permitted_user_save_is_still_reported(self):
        from verenigingen.services.termination.termination_integration import suspend_member_safe

        email = self._link_user_3564()
        results = suspend_member_safe(self.member.name, "policy", suspend_teams=False)

        self.assertTrue(results["user_suspended"], results)
        self.assertTrue(any("User account suspended" in a for a in results["actions_taken"]), results)
        self.assertFalse(results["errors"], results)
        self.assertEqual(self._enabled_3564(email), 0)

    def test_a_refused_user_save_is_not_reported_as_a_reactivation(self):
        from verenigingen.services.termination.termination_integration import (
            suspend_member_safe,
            unsuspend_member_safe,
        )

        email = self._link_user_3564()
        suspend_member_safe(self.member.name, "policy", suspend_teams=False)
        self.assertEqual(self._enabled_3564(email), 0)

        with self._refuse_user_save_3564(email):
            results = unsuspend_member_safe(self.member.name, "appeal", restore_teams=False)

        self.assertTrue(results["member_unsuspended"])
        self.assertFalse(results["user_unsuspended"], results)
        self.assertFalse(any("User account reactivated" in a for a in results["actions_taken"]), results)
        self.assertTrue(any("Permission denied for user reactivation" in e for e in results["errors"]), results)
        self.assertEqual(self._enabled_3564(email), 0)

    def test_control_a_permitted_reactivation_is_still_reported(self):
        from verenigingen.services.termination.termination_integration import (
            suspend_member_safe,
            unsuspend_member_safe,
        )

        email = self._link_user_3564()
        suspend_member_safe(self.member.name, "policy", suspend_teams=False)
        results = unsuspend_member_safe(self.member.name, "appeal", restore_teams=False)

        self.assertTrue(results["user_unsuspended"], results)
        self.assertTrue(any("User account reactivated" in a for a in results["actions_taken"]), results)
        self.assertEqual(self._enabled_3564(email), 1)
