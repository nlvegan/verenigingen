"""#4437: a 1213/1205 under the ACR status writes or the link phase must reach the job's caller unchanged.

Ruling #3002: a lock error is re-raised, not wrapped and not swallowed. Before the fix
``AccountCreationRequest.mark_processing`` / ``mark_completed`` re-wrapped it as a plain
``frappe.ValidationError`` and ``_link_records_phase`` absorbed it into its partial-success list.

Fault injection: ``db_fault_below`` (the #3758 injector, reused) raises the error at the MySQLdb cursor, below
``frappe.db.sql``; no business method is mocked. The real pipeline is driven through
``AccountCreationManager.process_complete_pipeline`` (what ``_run_account_creation_job`` calls). The job wrapper
itself is #4398's file and PR; it is not exercised here. The 1213 fault runs no real ROLLBACK (that would discard
the fixtures this class cleans up); the assertion is on propagation.

Each site has an ordinary-error control (code 1264) at the same statement that must keep today's handling.
"""

import frappe

from verenigingen.services.member.account.account_creation_manager import AccountCreationManager
from verenigingen.tests.services.event_application._db_fault_3758 import db_fault_below
from verenigingen.tests.utils.account_job_hold import hold_account_creation_jobs
from verenigingen.tests.utils.base import VereningingenTestCase

LOCK_FAULTS_4437 = ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError))
ORDINARY_CODE_4437 = 1264


class TestAcrStatusWritesReraiseLockErrors4437(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        hold_account_creation_jobs(self)

    def _fresh_request_4437(self, with_employee=False, with_volunteer=False):
        h = frappe.generate_hash(length=6)
        member = self.create_test_member(
            first_name="Mark4437", last_name=h, email=f"mark4437.{h}@test.invalid", status="Active"
        )
        if with_volunteer:
            self.create_test_volunteer(member=member.name, email=member.email)
            # Creating the Volunteer queued its own request, which would refuse a second one.
            for name in frappe.get_all(
                "Account Creation Request", filters={"source_record": member.name}, pluck="name"
            ):
                frappe.delete_doc("Account Creation Request", name, ignore_permissions=True, force=True)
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
        return request, member

    def _run_pipeline_4437(self, _holder=None, **fixture):
        request, member = self._fresh_request_4437(**fixture)
        if _holder is not None:
            _holder["name"] = request.name
        manager = AccountCreationManager(request.name)
        manager.process_complete_pipeline()
        return request.name, member.name

    def _assert_lock_errors_escape_4437(self, frames, fixture=None, link_state=False, **fault):
        """``fault`` goes to the injector. ``link_state``: the failed request must be back to Requested with a
        retry counted; before the fix the same fault left it Completed (a partial success)."""
        self.expectErrorLog("Account Creation Request failed")
        for code, exc in LOCK_FAULTS_4437:
            with self.subTest(code=code):
                holder = {}
                with db_fault_below(frames, code=code, **fault) as fired:
                    with self.assertRaises(exc) as ctx:
                        self._run_pipeline_4437(_holder=holder, **(fixture or {}))
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")
                self.assertIn(str(code), str(ctx.exception))
                if link_state:
                    row = frappe.db.get_value(
                        "Account Creation Request", holder["name"], ["status", "retry_count"], as_dict=True
                    )
                    self.assertEqual((row.status, row.retry_count), ("Requested", 1))

    def test_mark_processing_lock_error_escapes(self):
        self._assert_lock_errors_escape_4437({"mark_processing"})

    def test_mark_completed_lock_error_escapes(self):
        self._assert_lock_errors_escape_4437({"mark_completed"})

    def test_link_1_user_lock_error_escapes(self):
        self._assert_lock_errors_escape_4437({"_link_records_phase"}, link_state=True, match="`user`")

    def test_link_2_employee_lock_error_escapes(self):
        self._assert_lock_errors_escape_4437(
            {"_link_records_phase"},
            fixture={"with_employee": True},
            link_state=True,
            match="SET `employee`",
        )

    def test_link_3_contact_lock_error_escapes(self):
        self._assert_lock_errors_escape_4437(
            {"_link_records_phase"}, link_state=True, match="SET `contact`"
        )

    def test_link_4_volunteer_user_lock_error_escapes(self):
        self._assert_lock_errors_escape_4437(
            {"_link_records_phase"},
            fixture={"with_volunteer": True},
            link_state=True,
            match="`tabVolunteer` SET `user`",
        )

    def test_link_5_volunteer_employee_lock_error_escapes(self):
        self._assert_lock_errors_escape_4437(
            {"_link_records_phase"},
            fixture={"with_volunteer": True, "with_employee": True},
            link_state=True,
            match="`tabVolunteer` SET `employee_id`",
        )

    def test_volunteer_lookup_lock_error_escapes(self):
        """The outer find/link-Volunteer handler: the lookup itself (a read) hits the lock error."""
        self._assert_lock_errors_escape_4437(
            {"_link_records_phase"},
            fixture={"with_volunteer": True},
            link_state=True,
            write_only=False,
            match="FROM `tabVolunteer`",
        )

    def test_mark_processing_ordinary_error_is_still_a_validation_error(self):
        self.expectErrorLog("Account Creation Request failed")
        with db_fault_below({"mark_processing"}, code=ORDINARY_CODE_4437) as fired:
            with self.assertRaises(frappe.ValidationError) as ctx:
                self._run_pipeline_4437()
        self.assertTrue(fired, "the control fault never fired")
        self.assertIn("Failed to mark request as processing", str(ctx.exception))

    def test_mark_completed_ordinary_error_is_still_a_validation_error(self):
        self.expectErrorLog("Account Creation Request failed")
        with db_fault_below({"mark_completed"}, code=ORDINARY_CODE_4437) as fired:
            with self.assertRaises(frappe.ValidationError) as ctx:
                self._run_pipeline_4437()
        self.assertTrue(fired, "the control fault never fired")
        self.assertIn("Failed to mark request as completed", str(ctx.exception))

    def test_link_phase_ordinary_error_is_still_a_partial_success(self):
        """An ordinary error on the Member.user link is recorded and the request still completes."""
        with db_fault_below({"_link_records_phase"}, code=ORDINARY_CODE_4437, match="`user`") as fired:
            name, _member = self._run_pipeline_4437()
        self.assertTrue(fired, "the control fault never fired")
        row = frappe.db.get_value(
            "Account Creation Request", name, ["status", "failure_reason"], as_dict=True
        )
        self.assertEqual(row.status, "Completed")
        self.assertIn("PARTIAL SUCCESS", row.failure_reason or "")
