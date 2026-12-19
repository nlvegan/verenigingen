"""#4485: a 1213/1205 inside an ACR phase-1 subtask (user, roles, employee) must reach the pipeline.

Ruling 2026-12-18 (on top of #3002 / #4437): the subtasks do not re-wrap a lock error as a ValidationError,
do not record it as a partial success, and role assignment / employee creation are no longer retried in place
by ``execute_with_deadlock_retry`` (a 1213 has already rolled the transaction back). The pipeline's outer
handler then ends the request Requested with one retry counted, exactly as for the #4437 link phase.

Fault injection: ``db_fault_below`` (the #3758 injector) raises the error at the MySQLdb cursor, below
``frappe.db.sql``; no business method is mocked. The real pipeline is driven through
``AccountCreationManager.process_complete_pipeline``. The 1213 fault runs no real ROLLBACK (that would
discard the fixtures this class cleans up); the assertions are on propagation and on the request's end state.

Each site has an ordinary-error control (code 1264) at the same statement that keeps today's partial success.
"""

import frappe

from verenigingen.services.member.account.account_creation_manager import AccountCreationManager
from verenigingen.tests.services.event_application._db_fault_3758 import db_fault_below
from verenigingen.tests.utils.account_job_hold import hold_account_creation_jobs
from verenigingen.tests.utils.base import VereningingenTestCase

LOCK_FAULTS_4485 = ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError))
ORDINARY_CODE_4485 = 1264
ACR_TABLE_4485 = "`tabAccount Creation Request`"


class TestAcrPhase1SubtasksReraiseLockErrors4485(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        hold_account_creation_jobs(self)

    def _acr_for_4485(self, with_employee=False):
        h = frappe.generate_hash(length=6)
        member = self.create_test_member(
            first_name="Phase4485", last_name=h, email=f"phase4485.{h}@test.invalid", status="Active"
        )
        request = frappe.get_doc(
            {
                "doctype": "Account Creation Request",
                "create_employee_record": 1 if with_employee else 0,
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

    def _run_4485(self, holder, with_employee=False):
        request = self._acr_for_4485(with_employee=with_employee)
        holder["name"] = request.name
        AccountCreationManager(request.name).process_complete_pipeline()

    def _assert_lock_errors_escape_4485(self, frames, with_employee=False, codes=LOCK_FAULTS_4485, **fault):
        """The error escapes unchanged and the request ends Requested with one retry (never Completed)."""
        self.expectErrorLog("Account Creation Request failed")
        for code, exc in codes:
            with self.subTest(code=code):
                holder = {}
                with db_fault_below(frames, code=code, **fault) as fired:
                    with self.assertRaises(exc) as ctx:
                        self._run_4485(holder, with_employee=with_employee)
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")
                self.assertEqual(len(fired), 1, "fired more than once: an in-place retry re-ran the subtask")
                self.assertIn(str(code), str(ctx.exception))
                row = frappe.db.get_value(
                    "Account Creation Request", holder["name"], ["status", "retry_count"], as_dict=True
                )
                self.assertEqual((row.status, row.retry_count), ("Requested", 1))

    def _assert_ordinary_error_is_partial_success_4485(self, frames, stage_text, with_employee=False, **fault):
        holder = {}
        with db_fault_below(frames, code=ORDINARY_CODE_4485, **fault) as fired:
            self._run_4485(holder, with_employee=with_employee)
        self.assertTrue(fired, "the control fault never fired")
        row = frappe.db.get_value(
            "Account Creation Request", holder["name"], ["status", "failure_reason"], as_dict=True
        )
        self.assertEqual(row.status, "Completed")
        self.assertIn("PARTIAL SUCCESS", row.failure_reason or "")
        self.assertIn(stage_text, row.failure_reason or "")

    # --- subtask 2: role assignment -------------------------------------------------------------

    def test_role_assignment_mark_processing_lock_error_escapes(self):
        """The mark_processing call at the top of assign_roles_and_profile (the #4437 review's addition)."""
        self._assert_lock_errors_escape_4485({"assign_roles_and_profile"}, match=ACR_TABLE_4485)

    def test_role_assignment_user_save_lock_error_escapes(self):
        self._assert_lock_errors_escape_4485({"assign_roles_and_profile"}, match="`tabUser`")

    def test_role_assignment_ordinary_error_is_still_a_partial_success(self):
        self._assert_ordinary_error_is_partial_success_4485(
            {"assign_roles_and_profile"}, "Role assignment failed", match="`tabUser`"
        )

    # --- subtask 3: employee creation -----------------------------------------------------------

    def test_employee_creation_mark_processing_lock_error_escapes(self):
        self._assert_lock_errors_escape_4485(
            {"create_employee_record"}, with_employee=True, match=ACR_TABLE_4485
        )

    def test_employee_insert_lock_error_escapes(self):
        self._assert_lock_errors_escape_4485(
            {"_insert_employee_for_created_user"}, with_employee=True, match="`tabEmployee`"
        )

    def test_employee_creation_ordinary_error_is_still_a_partial_success(self):
        self._assert_ordinary_error_is_partial_success_4485(
            {"_insert_employee_for_created_user"},
            "Employee creation failed",
            with_employee=True,
            match="`tabEmployee`",
        )

    # --- subtask 1: user creation ---------------------------------------------------------------

    def test_user_creation_lock_errors_escape(self):
        """1213 and 1205 on the User insert escape unchanged and fire once: no in-place retry (#4535)."""
        self._assert_lock_errors_escape_4485({"create_user_account"}, match="`tabUser`")

    def test_user_creation_ordinary_error_is_still_a_validation_error(self):
        self.expectErrorLog("Account Creation Request failed")
        self.expectErrorLog("User Creation Failed")
        with db_fault_below({"create_user_account"}, code=ORDINARY_CODE_4485, match="`tabUser`") as fired:
            with self.assertRaises(frappe.ValidationError) as ctx:
                self._run_4485({})
        self.assertTrue(fired, "the control fault never fired")
        self.assertIn("User account creation failed", str(ctx.exception))

    # --- username-conflict fallback (#4535) -----------------------------------------------------

    def _manager_for_conflict_4535(self):
        request = self._acr_for_4485()
        manager = AccountCreationManager(request.name)
        manager.request = request
        user_data = {
            "doctype": "User",
            "email": request.email,
            "first_name": "Phase4485",
            "send_welcome_email": 0,
        }
        return manager, request, user_data

    def test_username_conflict_fallback_lets_a_lock_error_escape_even_if_the_user_exists(self):
        """The fallback's broad ``except Exception`` must not turn a 1213/1205 into "user already existed"."""
        for code, exc in LOCK_FAULTS_4485:
            with self.subTest(code=code):
                manager, request, user_data = self._manager_for_conflict_4535()
                existing = frappe.get_doc(dict(user_data)).insert()
                self.track_doc("User", existing.name)
                with db_fault_below({"_handle_username_conflict"}, code=code, match="`tabUser`") as fired:
                    with self.assertRaises(exc):
                        manager._handle_username_conflict(frappe.get_doc(dict(user_data)), dict(user_data))
                self.assertEqual(len(fired), 1)
                self.assertFalse(manager.created_user, "a lock error was swallowed as 'user already existed'")

    def test_username_conflict_fallback_still_adopts_a_user_created_concurrently(self):
        manager, request, user_data = self._manager_for_conflict_4535()
        existing = frappe.get_doc(dict(user_data)).insert()
        self.track_doc("User", existing.name)
        result = manager._handle_username_conflict(frappe.get_doc(dict(user_data)), dict(user_data))
        self.assertIsNone(result)
        self.assertEqual(manager.created_user, request.email)

    def test_username_conflict_fallback_inserts_with_the_email_prefix_username(self):
        manager, request, user_data = self._manager_for_conflict_4535()
        user = manager._handle_username_conflict(frappe.get_doc(dict(user_data)), dict(user_data))
        self.track_doc("User", user.name)
        self.assertEqual(user.username, request.email.split("@")[0])
