# Copyright (c) 2026, Veganisme.org and contributors
# For license information, please see license.txt

"""#4573: ``MemberRoleService.add_member_roles_to_user`` must not swallow a 1213/1205 into #3827's "None + staff
alert". A lock error is not "member access could not be added, carry on": after a 1213 the transaction is gone and
the flow goes on to ``set_member_user_modules`` / ``member.save()`` against lost state (#4535, #4485, #3002).
#3827's None + alert stays for ORDINARY failures; each flow has a control for that.

Real flows (``create_user_for_member`` and ``create_organization_user_for_member``, each for a new and an existing
account). Fault injection: the shared driver-level fixture raises the MariaDB error from MySQLdb's cursor, below
``frappe.db.sql``, while ``add_member_roles_to_user`` is on the stack; no business method is mocked. The 1213 fault
runs no real ROLLBACK (it would discard this class's fixtures).
"""

import frappe

from verenigingen.services.member.account.member_user_account_service import MemberUserAccountService
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.utils.account_job_hold import hold_account_creation_jobs
from verenigingen.tests.utils.base import VereningingenTestCase

LOCK_FAULTS_4573 = ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError))
ORDINARY_CODE_4573 = 1264
ROLES_FRAME_4573 = {"add_member_roles_to_user"}
EVENT_4573 = "Staff Alert Event"


class TestMemberRolesLockErrors4573(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        hold_account_creation_jobs(self)
        self.svc_4573 = MemberUserAccountService()

    def _case_4573(self, flow, existing):
        """A fresh member (and, for "linked", an already existing account) per case, so no flow starts from
        the state a previous one left. Returns (call, account email)."""
        tag = frappe.generate_hash(length=6)
        member = self.create_test_member(
            first_name="Roles", last_name=f"Lock{tag}", email=f"roles4573.{tag}@test.invalid", status="Active"
        )
        email = member.email if flow == "own" else f"org4573.{tag}@test.invalid"
        if existing:
            self.create_test_user(email, roles=["Accounts User"])
        else:
            self.addCleanup(self._drop_user_4573, email)
        if flow == "own":
            call = lambda: self.svc_4573.create_user_for_member(member, send_welcome_email=False, silent=True)
        else:
            call = lambda: self.svc_4573.create_organization_user_for_member(
                member, email=email, first_name="Org", send_welcome_email=False
            )
        self.addCleanup(self._drop_events_4573, email)
        frappe.local.message_log = []
        return call, email

    def _drop_user_4573(self, email):
        if frappe.db.exists("User", email):
            self.track_doc("User", email)

    @staticmethod
    def _drop_events_4573(email):
        frappe.db.delete(EVENT_4573, {"reference_doctype": "User", "reference_name": email})

    @staticmethod
    def _events_4573(email):
        return frappe.get_all(
            EVENT_4573,
            filters={"reference_doctype": "User", "reference_name": email},
            fields=["notification_key", "subject"],
        )

    @staticmethod
    def _told_4573(email):
        return [m for m in frappe.local.message_log if "could not be added" in str(m) and email in str(m)]

    def test_a_lock_error_escapes_every_flow(self):
        for flow in ("own", "org"):
            for existing in (False, True):
                for code, exc in LOCK_FAULTS_4573:
                    with self.subTest(flow=flow, existing=existing, code=code):
                        call, email = self._case_4573(flow, existing)
                        with driver_fault(code, frames=ROLES_FRAME_4573, write_only=True) as fired:
                            with self.assertRaises(exc):
                                call()
                        self.assertTrue(fired, "the fault never fired: the test would prove nothing")
                        self.assertEqual(self._told_4573(email), [], "reported as 'could not be added'")
                        self.assertEqual(self._events_4573(email), [], "raised a #3827 staff alert")

    def test_an_ordinary_error_still_returns_none_and_alerts_staff(self):
        for flow in ("own", "org"):
            for existing in (False, True):
                with self.subTest(flow=flow, existing=existing):
                    call, email = self._case_4573(flow, existing)
                    with driver_fault(ORDINARY_CODE_4573, frames=ROLES_FRAME_4573, write_only=True) as fired:
                        _user, action = call()
                    self.assertTrue(fired, "the control fault never fired")
                    self.assertEqual(action, "linked_existing" if existing else "created_new")  # #3827: goes ahead
                    self.assertTrue(self._told_4573(email), frappe.local.message_log)
                    events = self._events_4573(email)
                    self.assertEqual(len(events), 1, events)
                    self.assertEqual(events[0].notification_key, "system_alert")
