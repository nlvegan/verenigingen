"""#4535 remainder: ``set_member_user_modules`` must not swallow a 1213/1205.

The service caught ``Exception`` around its ``user.save()`` and logged, and the ACR wrapper
``AccountCreationManager._set_member_user_modules`` caught ``Exception`` again, so a lock error in the module
restriction step ended the role-assignment subtask as if it had worked: the pipeline went on to mark the request
Completed against a transaction a 1213 had already rolled back (#4485 / #3002 ruling: phase-1 subtasks re-raise).

Fault injection: the shared driver-level fixture (``verenigingen.tests.fixtures.driver_lock_fault``) raises the
MariaDB error from MySQLdb's cursor, below ``frappe.db.sql``; no business method is mocked. The 1213 fault runs no
real ROLLBACK (it would discard this class's fixtures). Each site has an ordinary-error control (1264) that keeps
today's "log and carry on" behaviour.
"""

import frappe

from verenigingen.services.member.account.account_creation_manager import AccountCreationManager
from verenigingen.services.member.account.member_role_service import get_member_role_service
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.utils.account_job_hold import hold_account_creation_jobs
from verenigingen.tests.utils.base import VereningingenTestCase

LOCK_FAULTS_4535B = ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError))
ORDINARY_CODE_4535B = 1264
MODULES_FRAME_4535B = {"set_member_user_modules"}


class TestMemberUserModulesLockErrors4535(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        hold_account_creation_jobs(self)

    def _user_for_4535b(self):
        h = frappe.generate_hash(length=6)
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": f"modules4535.{h}@test.invalid",
                "first_name": "Modules4535",
                "send_welcome_email": 0,
            }
        ).insert()
        self.track_doc("User", user.name)
        return user.name

    def _acr_for_4535b(self):
        h = frappe.generate_hash(length=6)
        member = self.create_test_member(
            first_name="Modules4535", last_name=h, email=f"modules4535.{h}@test.invalid", status="Active"
        )
        request = frappe.get_doc(
            {
                "doctype": "Account Creation Request",
                "create_employee_record": 0,
                "request_type": "Member",
                "source_record": member.name,
                "email": member.email,
                "full_name": member.full_name,
                "priority": "Normal",
                "role_profile": "Verenigingen Member",
                "business_justification": "test",
                "requested_roles": [{"role": "Verenigingen Member"}],
            }
        )
        request.insert()
        self.track_doc("Account Creation Request", request.name)
        return request

    # --- the service itself (also called from member_user_account_service) ------------------------

    def test_service_lets_a_lock_error_escape(self):
        user_name = self._user_for_4535b()
        for code, exc in LOCK_FAULTS_4535B:
            with self.subTest(code=code):
                with driver_fault(code, frames=MODULES_FRAME_4535B, write_only=True, match="`tabUser`") as fired:
                    with self.assertRaises(exc):
                        get_member_role_service().set_member_user_modules(user_name)
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")

    def test_service_still_swallows_an_ordinary_error(self):
        user_name = self._user_for_4535b()
        self.expectErrorLog("Error setting module restrictions")
        with driver_fault(
            ORDINARY_CODE_4535B, frames=MODULES_FRAME_4535B, write_only=True, match="`tabUser`"
        ) as fired:
            self.assertIsNone(get_member_role_service().set_member_user_modules(user_name))
        self.assertTrue(fired, "the control fault never fired")

    # --- the real ACR pipeline --------------------------------------------------------------------

    def test_pipeline_ends_requested_with_one_retry_on_a_lock_error(self):
        self.expectErrorLog("Account Creation Request failed")
        for code, exc in LOCK_FAULTS_4535B:
            with self.subTest(code=code):
                request = self._acr_for_4535b()
                with driver_fault(code, frames=MODULES_FRAME_4535B, write_only=True, match="`tabUser`") as fired:
                    with self.assertRaises(exc):
                        AccountCreationManager(request.name).process_complete_pipeline()
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")
                self.assertEqual(len(fired), 1)
                row = frappe.db.get_value(
                    "Account Creation Request", request.name, ["status", "retry_count"], as_dict=True
                )
                self.assertEqual((row.status, row.retry_count), ("Requested", 1))

    def test_pipeline_still_completes_on_an_ordinary_module_error(self):
        self.expectErrorLog("Error setting module restrictions")
        request = self._acr_for_4535b()
        with driver_fault(
            ORDINARY_CODE_4535B, frames=MODULES_FRAME_4535B, write_only=True, match="`tabUser`"
        ) as fired:
            AccountCreationManager(request.name).process_complete_pipeline()
        self.assertTrue(fired, "the control fault never fired")
        self.assertEqual(frappe.db.get_value("Account Creation Request", request.name, "status"), "Completed")
