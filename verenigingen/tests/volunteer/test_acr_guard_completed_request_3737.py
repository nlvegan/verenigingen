"""#3737: a Completed Account Creation Request must not stop a returning volunteer's re-queue.

``AccountCreationService.create_account_request`` refused whenever ANY Member request existed,
Completed included. Under the #2972 ruling a retired Employee counts as missing, so a returning
volunteer whose account came from an earlier request was never re-queued. The guard now uses the
same semantics as the API layer's ``_find_blocking_request`` (#1614): open requests and Failed
requests with retries left block; Completed, Cancelled and retry-spent Failed do not.

Second defect (same issue): reactivating the reused Employee can raise (here a future
date_of_birth). Phase 1 records that and carries on, so the request ends Completed ("PARTIAL
SUCCESS") with the Employee still retired; relaxing the guard alone would re-queue that member on
every run. A request that already tried and got no Employee therefore still blocks, and says why.

Driven through the real queueing entry and the real pipeline. Probe shortcuts, stated: the
Employee is retired with ``db.set_value`` (as in #2972's test) and the Failed / Cancelled rows
are written with ``db.set_value`` to reach a state, as the sibling #1614 tests do.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.services.account.account_creation_service import AccountCreationService
from verenigingen.services.member.account.account_creation_manager import AccountCreationManager
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.volunteer.test_employee_reuse_active_only_2850 import _ReuseFixture2850

ROLES = ["Verenigingen Volunteer"]


class TestAcrGuardCompletedRequest3737(_ReuseFixture2850, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.email = self._fixture_2850("acr3737")
        self.employee = self._employee_2850(self.email, "Active")

    def _insert_member_acr_3737(self):
        request = frappe.get_doc(
            {
                "doctype": "Account Creation Request",
                "request_type": "Member",
                "source_record": self.member_2850.name,
                "email": self.email,
                "full_name": self.member_2850.full_name,
                "role_profile": "Verenigingen Volunteer",
                "create_employee_record": 1,
                "requested_roles": [{"role": "Verenigingen Volunteer"}, {"role": "Employee"}],
                "business_justification": "#3737",
            }
        ).insert()
        self._track_test_document("Account Creation Request", request.name, priority=3)
        return request

    def _completed_prior_acr_3737(self):
        request = self._insert_member_acr_3737()
        AccountCreationManager(request.name).process_complete_pipeline()
        request.reload()
        self.assertEqual(request.status, "Completed", "premise: a real earlier request completed")
        self.assertEqual(request.created_employee, self.employee, "premise: it linked the Employee")
        return request

    def _retire_employee_3737(self, **extra):
        values = {"status": "Left", "relieving_date": "2024-06-30", **extra}
        frappe.db.set_value("Employee", self.employee, values, update_modified=False)

    def _queue_acr_3737(self):
        member = frappe.get_doc("Member", self.member_2850.name)
        ok, error, result = AccountCreationService().create_account_request(
            member, ROLES, create_employee=True
        )
        if ok and (result or {}).get("request_name"):
            self._track_test_document("Account Creation Request", result["request_name"], priority=3)
        return ok, error, result

    def _acrs_of_member_3737(self):
        return frappe.get_all(
            "Account Creation Request", filters={"source_record": self.member_2850.name}, pluck="name"
        )

    # -- the guard ---------------------------------------------------------------------------

    def test_a_completed_request_does_not_block_a_returning_volunteer(self):
        prior = self._completed_prior_acr_3737()
        self._retire_employee_3737()

        ok, error, result = self._queue_acr_3737()

        self.assertTrue(ok, error)
        self.assertEqual(result["action"], "created")
        self.assertNotEqual(result["request_name"], prior.name)

        AccountCreationManager(result["request_name"]).process_complete_pipeline()
        self.assertEqual(frappe.db.get_value("Employee", self.employee, "status"), "Active")
        self.assertEqual(
            frappe.get_all("Employee", filters={"user_id": self.email}, pluck="name"), [self.employee]
        )

    def test_an_open_request_still_blocks(self):
        self._completed_prior_acr_3737()
        open_request = self._insert_member_acr_3737()  # status Requested
        self._retire_employee_3737()

        ok, error, result = self._queue_acr_3737()

        self.assertFalse(ok)
        self.assertIn(open_request.name, error)
        self.assertIsNone(result)

    def test_a_failed_request_with_retries_left_still_blocks(self):
        self._completed_prior_acr_3737()
        failed = self._insert_member_acr_3737()
        frappe.db.set_value("Account Creation Request", failed.name, {"status": "Failed", "retry_count": 0})
        self._retire_employee_3737()

        ok, error, _result = self._queue_acr_3737()

        self.assertFalse(ok)
        self.assertIn(failed.name, error)

    def test_a_failed_request_with_spent_retries_and_a_cancelled_one_do_not_block(self):
        self._completed_prior_acr_3737()
        spent = self._insert_member_acr_3737()
        frappe.db.set_value("Account Creation Request", spent.name, {"status": "Failed", "retry_count": 3})
        cancelled = self._insert_member_acr_3737()
        frappe.db.set_value("Account Creation Request", cancelled.name, "status", "Cancelled")
        self._retire_employee_3737()

        ok, error, result = self._queue_acr_3737()

        self.assertTrue(ok, error)
        self.assertEqual(result["action"], "created")

    # -- the second defect: a failed reactivation -------------------------------------------

    def test_a_failed_reactivation_is_visible_and_is_not_re_queued_forever(self):
        self._completed_prior_acr_3737()
        # ERPNext refuses to save an Employee born in the future, so the reactivation raises
        self._retire_employee_3737(date_of_birth=add_days(today(), 30))

        ok, error, result = self._queue_acr_3737()
        self.assertTrue(ok, error)
        retry = result["request_name"]
        AccountCreationManager(retry).process_complete_pipeline()

        # visible: the request records what failed, the Employee stays retired
        reason = frappe.db.get_value("Account Creation Request", retry, "failure_reason") or ""
        self.assertIn("Employee creation failed", reason)
        self.assertEqual(frappe.db.get_value("Employee", self.employee, "status"), "Left")
        self.assertFalse(frappe.db.get_value("Account Creation Request", retry, "created_employee"))
        before = set(self._acrs_of_member_3737())

        for _attempt in range(3):
            ok, error, result = self._queue_acr_3737()
            self.assertFalse(ok, "bounded: no further request while the Employee is still retired")
            self.assertIsNone(result)
            self.assertIn(retry, error)
            self.assertIn("Employee creation failed", error, "the refusal says why")
        self.assertEqual(set(self._acrs_of_member_3737()), before, "no new request queued")

    def test_a_completed_request_that_linked_its_employee_is_not_treated_as_stalled(self):
        """Control for the bound: the 'no Employee' marker must not fire for a healthy request."""
        prior = self._completed_prior_acr_3737()
        self.assertTrue(prior.created_employee)
        self._retire_employee_3737()  # no date_of_birth problem: reactivation works

        ok, error, _result = self._queue_acr_3737()

        self.assertTrue(ok, error)

    # -- the bound must not be a dead end (round 2) --------------------------------------------

    def _stall_via_real_pipeline_3737(self, edit_before_run=None):
        """Retire the Employee with an unsaveable date_of_birth, queue a request, run the real
        pipeline: the reactivation raises, the request ends Completed without an Employee."""
        self._completed_prior_acr_3737()
        self._retire_employee_3737(date_of_birth=add_days(today(), 30))
        ok, error, result = self._queue_acr_3737()
        self.assertTrue(ok, error)
        if edit_before_run:
            edit_before_run()
        AccountCreationManager(result["request_name"]).process_complete_pipeline()
        stalled = frappe.db.get_value(
            "Account Creation Request", result["request_name"], ["status", "created_employee"], as_dict=True
        )
        self.assertEqual((stalled.status, stalled.created_employee), ("Completed", None), "premise: stalled")
        ok, _error, _result = self._queue_acr_3737()
        self.assertFalse(ok, "premise: the stall refuses while the Employee is untouched")
        return result["request_name"]

    def _edit_employee_3737(self, **values):
        """A staff edit through the controller (a real save), not a db.set_value."""
        employee = frappe.get_doc("Employee", self.employee)
        employee.update(values)
        employee.save()
        return employee.modified

    def _assert_employee_edit_is_after_request_3737(self, request_name):
        self.assertGreater(
            frappe.db.get_value("Employee", self.employee, "modified"),
            frappe.db.get_value("Account Creation Request", request_name, "modified"),
            "premise: the edit is later than the stalled request (datetime(6), not whole seconds)",
        )

    def test_a_hand_fixed_but_still_retired_employee_lets_one_request_through(self):
        stalled = self._stall_via_real_pipeline_3737()
        before = set(self._acrs_of_member_3737())
        self._edit_employee_3737(date_of_birth="1990-01-01")  # fixed, still Left
        self._assert_employee_edit_is_after_request_3737(stalled)
        self.assertEqual(frappe.db.get_value("Employee", self.employee, "status"), "Left")

        ok, error, result = self._queue_acr_3737()

        self.assertTrue(ok, error)
        self.assertEqual(result["action"], "created")
        AccountCreationManager(result["request_name"]).process_complete_pipeline()
        self.assertEqual(frappe.db.get_value("Employee", self.employee, "status"), "Active")
        self.assertEqual(len(set(self._acrs_of_member_3737()) - before), 1)

    def test_a_fixed_reactivated_then_re_retired_employee_is_not_judged_by_the_old_error(self):
        stalled = self._stall_via_real_pipeline_3737()
        self._edit_employee_3737(date_of_birth="1990-01-01", status="Active", relieving_date=None)
        self._edit_employee_3737(status="Left", relieving_date="2025-06-30")  # returns, leaves again
        self._assert_employee_edit_is_after_request_3737(stalled)

        ok, error, result = self._queue_acr_3737()

        self.assertTrue(ok, error)
        self.assertEqual(result["action"], "created")

    def test_a_second_failure_after_the_one_new_request_binds_again(self):
        stalled = self._stall_via_real_pipeline_3737()
        # a staff edit that does NOT fix the data (the save raises on the future date, so touch
        # `modified` the way an unrelated write would: probe shortcut, db.set_value)
        frappe.db.set_value("Employee", self.employee, "employee_name", "Touched3737")
        ok, error, result = self._queue_acr_3737()
        self.assertTrue(ok, error)
        AccountCreationManager(result["request_name"]).process_complete_pipeline()
        self.assertFalse(
            frappe.db.get_value("Account Creation Request", result["request_name"], "created_employee")
        )
        before = set(self._acrs_of_member_3737())

        for _attempt in range(3):
            ok, error, _result = self._queue_acr_3737()
            self.assertFalse(ok, "no endless loop: the new request is the latest stalled one")
            self.assertIn(result["request_name"], error)
            self.assertNotIn(stalled, error)
        self.assertEqual(set(self._acrs_of_member_3737()), before)

    def test_an_edit_made_before_the_failed_attempt_does_not_supersede_it(self):
        """The Employee is touched after the request is queued but BEFORE its pipeline fails.
        That edit fixed nothing, so the failure stands (a comparison with the request's
        `creation` instead of its `modified` would wrongly let a request through)."""
        touch = lambda: frappe.db.set_value("Employee", self.employee, "employee_name", "Touched3737")
        self._stall_via_real_pipeline_3737(edit_before_run=touch)

    def test_the_refusal_names_the_employee_and_the_override(self):
        stalled = self._stall_via_real_pipeline_3737()
        ok, error, _result = self._queue_acr_3737()
        self.assertFalse(ok)
        self.assertIn(f"Employee {self.employee}", error)
        self.assertIn("Employee creation failed", error)
        self.assertIn("queue_account_creation_for_member", error)
        self.assertIn("who may create Users", error)
        self.assertNotIn("System Manager", error, "the override's gate is User-create, not a role")
        self.assertIn(stalled, error)

    def test_a_stall_with_no_employee_says_so_and_names_only_the_override(self):
        """The Employee step itself failed (Company not configured), so none exists to edit: the
        refusal must not tell staff to edit one. Probe shortcuts, stated: the member's Employee is
        detached with db.set_value, and Verenigingen Settings.company is blanked (restored in a
        finally) so the real pipeline raises "Company not configured"."""
        frappe.db.set_value("Employee", self.employee, "user_id", None, update_modified=False)
        original_company = frappe.db.get_value("Verenigingen Settings", None, "company")
        frappe.db.set_value("Verenigingen Settings", None, "company", "", update_modified=False)
        try:
            ok, error, result = self._queue_acr_3737()
            self.assertTrue(ok, error)
            stalled = result["request_name"]
            AccountCreationManager(stalled).process_complete_pipeline()
        finally:
            frappe.db.set_value(
                "Verenigingen Settings", None, "company", original_company, update_modified=False
            )
        row = frappe.db.get_value(
            "Account Creation Request", stalled, ["status", "created_employee", "failure_reason"], as_dict=True
        )
        self.assertEqual((row.status, row.created_employee), ("Completed", None), "premise: stalled")
        self.assertIn("Company not configured", row.failure_reason or "", "premise: no Employee exists")
        self.assertFalse(frappe.db.exists("Employee", {"user_id": self.email}), "premise: none created")

        ok, error, result = self._queue_acr_3737()

        self.assertFalse(ok)
        self.assertIsNone(result)
        self.assertIn(stalled, error)
        self.assertIn("Company not configured", error, "the refusal quotes the failure reason")
        self.assertIn("No Employee exists", error)
        self.assertIn("queue_account_creation_for_member", error)
        self.assertNotIn("Edit the Employee", error)
        self.assertNotIn("none exists yet", error)
