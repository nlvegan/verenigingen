"""The audit entries of a termination request must reach the database (#4781).

Four of them were appended to the document after its last save, so they existed only in memory.
Every assertion here therefore reads the stored child rows, never the document that was acted on.
"""

from unittest.mock import patch

import frappe
from frappe.utils import today

from verenigingen.services.termination import TerminationExecutionService
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.doctype.membership_termination_request.membership_termination_request import (
    MembershipTerminationRequest,
    initiate_disciplinary_termination,
)

REQUEST = "Membership Termination Request"


class TestTerminationAuditTrailStored4781(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(first_name="Audit4781", last_name="Trail", status="Active")

    def _insert_request_4781(self, **values):
        request = frappe.get_doc(
            {
                "doctype": REQUEST,
                "member": self.member.name,
                "termination_type": "Voluntary",
                "termination_reason": "Audit trail 4781",
                "member_request_date": today(),
                **values,
            }
        ).insert()
        self.track_doc(REQUEST, request.name)
        return request

    def _stored_details(self, request_name, action):
        return frappe.get_all(
            "Termination Audit Entry",
            filters={"parent": request_name, "parenttype": REQUEST, "action": action},
            pluck="details",
            order_by="idx asc",
        )

    def test_request_created_is_stored(self):
        request = self._insert_request_4781()
        self.assertEqual(self._stored_details(request.name, "Request Created"), ["Termination type: Voluntary"])

        request.reload()
        request.save()
        self.assertEqual(len(self._stored_details(request.name, "Request Created")), 1, "only for the insert")

    def test_disciplinary_procedure_initiated_is_stored(self):
        result = initiate_disciplinary_termination(
            member=self.member.name, reason="Incident 4781", evidence="Statement"
        )
        self.assertTrue(result["success"], result)
        name = result["termination_request"]
        self.track_doc(REQUEST, name)

        self.assertEqual(
            self._stored_details(name, "Disciplinary Procedure Initiated"),
            [f"Disciplinary termination initiated by {frappe.session.user}. Reason: Incident 4781"],
        )
        self.assertEqual(len(self._stored_details(name, "Request Created")), 1)
        self.assertEqual(self._stored_details(name, "Document Updated"), ["Status: Draft"], "saved once")

    def test_submitted_for_approval_is_stored_with_the_resulting_status(self):
        disciplinary = {
            "termination_type": "Policy Violation",
            "member_request_date": None,
            "disciplinary_documentation": "Statement",
            "secondary_approver": "Administrator",
        }
        for values, status in (({}, "Approved"), (disciplinary, "Pending")):
            with self.subTest(status):
                request = self._insert_request_4781(**values)

                request.submit_for_approval()

                self.assertEqual(
                    self._stored_details(request.name, "Submitted for Approval"), [f"Status changed to {status}"]
                )
                self.assertEqual(
                    self._stored_details(request.name, "Document Updated"),
                    ["Status: Draft", f"Status: {status}"],
                    "one save, so the hooks ran once",
                )

    def test_termination_executed_is_stored(self):
        request = self._insert_request_4781()
        request.submit_for_approval()

        request.execute_termination()

        actions = self._stored_details(request.name, "System Update")
        self.assertTrue(actions, "precondition: the termination did something")
        self.assertEqual(
            self._stored_details(request.name, "Termination Executed"),
            [f"System updates completed: {len(actions)} actions"],
        )
        self.assertEqual(
            self._stored_details(request.name, "Document Updated").count("Status: Executed"),
            1,
            "one save, so the hooks ran once",
        )

    def test_a_failed_execution_stores_no_termination_executed(self):
        """The request's own save fails after its rows were written; the retry then succeeds."""
        request = self._insert_request_4781()
        request.submit_for_approval()
        real_post_save = MembershipTerminationRequest.run_post_save_methods
        stored_at_failure = []

        def fail_when_executed(doc):
            if doc.status == "Executed":
                stored_at_failure.extend(self._stored_details(doc.name, "Termination Executed"))
                raise frappe.ValidationError("post-save failure 4781")
            return real_post_save(doc)

        with patch.object(MembershipTerminationRequest, "run_post_save_methods", fail_when_executed):
            with self.assertRaises(frappe.ValidationError):
                TerminationExecutionService().execute(request)

        self.assertEqual(len(stored_at_failure), 1, "precondition: the entry was written before the failure")
        self.assertEqual(self._stored_details(request.name, "Termination Executed"), [])
        self.assertEqual(
            self._stored_details(request.name, "Execution Failed"), ["Error: post-save failure 4781"]
        )
        self.assertEqual(frappe.db.get_value(REQUEST, request.name, "status"), "Approved")

        request.reload()
        TerminationExecutionService().execute(request)
        self.assertEqual(len(self._stored_details(request.name, "Termination Executed")), 1)

    def _assert_lock_error_keeps_the_real_execution(self, name, second_attempt):
        with patch.object(
            TerminationExecutionService,
            "_check_idempotency_with_lock",
            side_effect=frappe.QueryDeadlockError("injected 4781"),
        ):
            with self.assertRaises(frappe.QueryDeadlockError):
                TerminationExecutionService().execute(second_attempt)

        self.assertEqual(len(self._stored_details(name, "Execution Failed")), 1, "precondition: recovery ran")
        self.assertEqual(len(self._stored_details(name, "Termination Executed")), 1)
        self.assertEqual(frappe.db.get_value(REQUEST, name, "status"), "Executed")

    def test_a_second_attempt_loaded_before_the_execution_does_not_undo_it(self):
        request = self._insert_request_4781()
        request.submit_for_approval()
        stale = frappe.get_doc(REQUEST, request.name)
        TerminationExecutionService().execute(request)
        self._assert_lock_error_keeps_the_real_execution(request.name, stale)

    def test_a_second_attempt_loaded_after_the_execution_does_not_undo_it(self):
        request = self._insert_request_4781()
        request.submit_for_approval()
        TerminationExecutionService().execute(request)
        fresh = frappe.get_doc(REQUEST, request.name)
        self._assert_lock_error_keeps_the_real_execution(request.name, fresh)
