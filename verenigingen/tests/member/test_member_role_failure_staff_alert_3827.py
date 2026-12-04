# Copyright (c) 2026, Veganisme.org and contributors
# For license information, please see license.txt

"""#3827 (maintainer ruling 2026-12-04): when adding the member profile to a linked account is refused
or fails, the link/approval still goes ahead, but staff get a message AND one staff alert naming the
account. Never a silent success (same pattern as #1294's disabled-account warning).

Real flows, no mock of the code under test: the failure is a caller outside the critical tier (a plain
member session, refused by #3828's gate) linking an existing user, and the #3217 Administrator refusal.
"""

import frappe

from verenigingen.services.member.account.member_role_service import MemberRoleService
from verenigingen.services.member.account.member_user_account_service import (
    MemberUserAccountService,
    create_secure_user_account_for_member,
)
from verenigingen.tests.utils.base import VereningingenTestCase

EVENT_3827 = "Staff Alert Event"


class TestMemberRoleFailureStaffAlert3827(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.tag_3827 = frappe.generate_hash(length=6)
        self.svc_3827 = MemberUserAccountService()
        self.member_3827 = self.create_test_member(
            first_name="Fail",
            last_name=f"Alert{self.tag_3827}",
            email=f"fail3827.{self.tag_3827}@test.invalid",
            status="Active",
        )
        # Staff can save a Member but is outside the critical tier and not System Manager: #3828's gate refuses it.
        self.plain_3827 = self.create_test_user(
            f"plain-3827-{self.tag_3827}@example.com", roles=["Verenigingen Staff"]
        )
        frappe.local.message_log = []
        # The event for "Administrator" is a fixed key: a row left by an earlier run would satisfy the
        # alert assertions without this test's alert. Start clean and leave clean.
        self._clear_events_3827()
        self.addCleanup(self._clear_events_3827)

    def _clear_events_3827(self):
        frappe.db.delete(EVENT_3827, {"reference_doctype": "User", "reference_name": "Administrator"})
        frappe.db.delete(
            EVENT_3827, {"reference_doctype": "User", "reference_name": ["like", f"%{self.tag_3827}%"]}
        )

    def _events_3827(self, user_name):
        return frappe.get_all(
            EVENT_3827,
            filters={"reference_doctype": "User", "reference_name": user_name},
            fields=["notification_key", "requires_action", "subject"],
        )

    def _told_3827(self, user_name):
        return [m for m in frappe.local.message_log if "could not be added" in str(m) and user_name in str(m)]

    def _assert_told_and_alerted_3827(self, user_name):
        self.assertTrue(self._told_3827(user_name), frappe.local.message_log)
        events = self._events_3827(user_name)
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0].notification_key, "system_alert")
        self.assertEqual(events[0].requires_action, 1)
        self.assertIn(user_name, events[0].subject)

    def _assert_silent_3827(self, user_name):
        self.assertEqual(self._told_3827(user_name), [])
        self.assertEqual(self._events_3827(user_name), [])

    def _gate_admits_3827(self, user_name):
        with self.as_user(user_name):
            return MemberRoleService()._caller_may_modify_user_roles()

    @staticmethod
    def _roles_3827(user_name):
        return set(frappe.get_all("Has Role", filters={"parent": user_name, "parenttype": "User"}, pluck="role"))

    def test_own_email_link_refused_tells_staff_and_alerts(self):
        victim = self.create_test_user(self.member_3827.email, roles=["Accounts User"])
        self.assertFalse(self._gate_admits_3827(self.plain_3827.name))  # control: really refused

        with self.as_user(self.plain_3827.name):
            name, action = self.svc_3827.create_user_for_member(self.member_3827, silent=True)

        self.assertEqual((name, action), (victim.name, "linked_existing"))  # the link goes ahead
        self.assertNotIn("Verenigingen Member", self._roles_3827(victim.name))
        self._assert_told_and_alerted_3827(victim.name)

    def test_org_link_refused_tells_staff_and_alerts(self):
        victim = self.create_test_user(f"org3827.{self.tag_3827}@test.invalid", roles=["Accounts User"])
        self.assertFalse(self._gate_admits_3827(self.plain_3827.name))  # control

        with self.as_user(self.plain_3827.name):
            name, action = self.svc_3827.create_organization_user_for_member(
                self.member_3827, email=victim.name, first_name="Org"
            )

        self.assertEqual((name, action), (victim.name, "linked_existing"))
        self._assert_told_and_alerted_3827(victim.name)

    def test_approval_path_refused_tells_staff_and_alerts(self):
        victim = self.create_test_user(self.member_3827.email, roles=["Accounts User"])
        self.assertFalse(self._gate_admits_3827(self.plain_3827.name))  # control

        with self.as_user(self.plain_3827.name):
            result = create_secure_user_account_for_member(self.member_3827)

        self.assertTrue(result["success"], result)
        self._assert_told_and_alerted_3827(victim.name)

    def test_administrator_refusal_tells_staff_and_is_one_alert_for_two_calls(self):
        self.assertEqual(self._events_3827("Administrator"), [])  # control: nothing left over
        for _attempt in range(2):
            with self.assertErrorLog("Member roles NOT applied"):
                MemberUserAccountService._add_member_roles_or_tell_staff("Administrator", linked_existing=True)
        self.expectErrorLog("Member roles NOT applied")
        self.assertTrue(self._told_3827("Administrator"))
        self.assertEqual(len(self._events_3827("Administrator")), 1)  # one event for one account

    def test_success_emits_neither_message_nor_alert(self):
        victim = self.create_test_user(self.member_3827.email, roles=["Accounts User"])
        manager = self.create_test_user(f"sm-3827-{self.tag_3827}@example.com", roles=["System Manager"])
        self.assertTrue(self._gate_admits_3827(manager.name))  # control: this caller is admitted

        with self.as_user(manager.name):
            name, action = self.svc_3827.create_user_for_member(self.member_3827, silent=True)

        self.assertEqual((name, action), (victim.name, "linked_existing"))
        self.assertIn("Verenigingen Member", self._roles_3827(victim.name))  # it really succeeded
        self._assert_silent_3827(victim.name)
