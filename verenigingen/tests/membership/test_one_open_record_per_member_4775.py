"""#4775: "at most one per member" must hold on every route, not only where a record is created.

Two drafts of one member could both be submitted, and only one endpoint checked for an open disciplinary
termination request: the Member form inserts directly, and an existing request can be changed into one.
The races of the same two checks are in `test_member_check_then_insert_4630`.
"""

from unittest import mock

import frappe
import frappe.client
from frappe.desk.form.save import savedocs
from frappe.utils import add_years, today

from verenigingen.mijnrood_sync.services.event_application import termination_sync_service
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.status_transition_guard import mark_doc_in_status_flow
from verenigingen.verenigingen.doctype.membership_termination_request.membership_termination_request import (
    initiate_disciplinary_termination,
)

REQUEST = "Membership Termination Request"
REFUSED = "already a pending disciplinary termination request"


class _OneOpenRecordCase4775(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self._new_member_4775("Subject")

    def _new_member_4775(self, last_name):
        return self.create_test_member(first_name="One4775", last_name=last_name, status="Active").name


class TestOneActiveMembership4775(_OneOpenRecordCase4775):
    def setUp(self):
        super().setUp()
        self.membership_type = self.create_test_membership_type().name

    def _draft_membership(self, start_date=None):
        return frappe.get_doc(
            {
                "doctype": "Membership",
                "member": self.member,
                "membership_type": self.membership_type,
                "start_date": start_date or today(),
            }
        ).insert()

    def _stored(self, membership):
        return frappe.db.get_value("Membership", membership.name, ["docstatus", "status"])

    def test_the_second_of_two_drafts_cannot_be_submitted(self):
        first, second = self._draft_membership(), self._draft_membership()
        first.submit()
        with self.assertRaises(frappe.ValidationError) as refused:
            second.submit()
        self.assertIn("already has an active membership", str(refused.exception))
        self.assertEqual(self._stored(first), (1, "Active"))
        self.assertEqual(self._stored(second), (0, "Draft"))

    def test_the_flag_still_permits_the_second_submit_and_the_client_field_does_not(self):
        first, second = self._draft_membership(), self._draft_membership()
        first.submit()
        second.allow_multiple_memberships = 1  # a client can send this field
        with self.assertRaises(frappe.ValidationError):
            second.submit()
        second.reload()
        original = frappe.flags.get("allow_multiple_memberships")
        frappe.flags.allow_multiple_memberships = True
        try:
            second.submit()
        finally:
            frappe.flags.allow_multiple_memberships = original
        self.assertEqual(self._stored(second), (1, "Active"))

    def test_a_draft_can_be_submitted_after_the_other_membership_was_cancelled(self):
        first, second = self._draft_membership(), self._draft_membership()
        first.submit()
        first.cancel()
        second.reload()
        second.submit()
        self.assertEqual(self._stored(second), (1, "Active"))

    def test_an_amendment_of_a_cancelled_membership_can_be_submitted(self):
        first = self._draft_membership()
        first.submit()
        first.cancel()
        amended = frappe.copy_doc(first)
        amended.amended_from = first.name
        amended.docstatus = 0
        amended.cancellation_date = None
        amended.insert()
        amended.submit()
        self.assertEqual(self._stored(amended), (1, "Active"))

    def test_a_historical_draft_does_not_become_active_and_is_not_refused(self):
        historical = self._draft_membership(start_date=add_years(today(), -5))
        self._draft_membership().submit()
        historical.submit()
        self.assertEqual(self._stored(historical), (1, "Expired"))


class TestOneOpenDisciplinaryRequest4775(_OneOpenRecordCase4775):
    def _request_values(self, termination_type="Expulsion", member=None, **fields):
        values = {
            "doctype": REQUEST,
            "member": member or self.member,
            "termination_type": termination_type,
            "termination_reason": "Reason 4775",
            "disciplinary_documentation": "Statement",
            "secondary_approver": "Administrator",
            **fields,
        }
        if termination_type == "Voluntary":
            values["member_request_date"] = today()
        return values

    def _insert_request_4775(self, termination_type="Expulsion", member=None, **fields):
        """What the Member form's dialog does."""
        values = self._request_values(termination_type, member, **fields)
        return frappe.get_doc(REQUEST, frappe.client.insert(values).name)

    def _set_stored(self, name, **values):
        # PROBE SHORTCUT: puts the stored row in a state, among others one that older data can have.
        frappe.db.set_value(REQUEST, name, values)

    def _assert_refused_for(self, existing, operation):
        with self.assertRaises(frappe.ValidationError) as refused:
            operation()
        self.assertIn(REFUSED, str(refused.exception))
        self.assertIn(existing, str(refused.exception))

    def _open_requests_4775(self):
        return frappe.get_all(
            REQUEST,
            {
                "member": self.member,
                "termination_type": ["in", ["Policy Violation", "Disciplinary Action", "Expulsion"]],
                "status": ["in", ["Draft", "Pending", "Approved"]],
            },
            pluck="name",
        )

    def test_a_second_direct_insert_is_refused_and_names_the_open_request(self):
        first = self._insert_request_4775().name
        for status in ("Draft", "Pending", "Approved"):
            for termination_type in ("Policy Violation", "Disciplinary Action", "Expulsion"):
                with self.subTest(open=status, new=termination_type):
                    self._set_stored(first, status=status)
                    self._assert_refused_for(first, lambda t=termination_type: self._insert_request_4775(t))
        self.assertEqual(self._open_requests_4775(), [first])

    def test_the_endpoint_names_the_open_request(self):
        first = self._insert_request_4775().name
        result = initiate_disciplinary_termination(self.member, reason="Again", evidence="Statement")
        self.assertFalse(result["success"])
        self.assertIn(REFUSED, result["error"])
        self.assertIn(first, result["error"])

    def test_requests_that_do_not_count_do_not_block(self):
        finished = self._insert_request_4775().name
        for status in ("Rejected", "Executed", "Cancelled"):
            with self.subTest(status=status):
                self._set_stored(finished, status=status)
                new = self._insert_request_4775()
                self._set_stored(new.name, status="Rejected")
        self._insert_request_4775(member=self._new_member_4775("Bystander"))
        # Whether a voluntary and a disciplinary request may exist together is not decided (#4775).
        self._insert_request_4775("Voluntary")
        self._insert_request_4775()

    def test_changing_the_type_on_the_form_is_refused(self):
        voluntary = self._insert_request_4775("Voluntary")
        first = self._insert_request_4775().name
        voluntary.termination_type = "Expulsion"
        self._assert_refused_for(first, lambda: savedocs(voluntary.as_json(), "Save"))
        self.assertEqual(frappe.db.get_value(REQUEST, voluntary.name, "termination_type"), "Voluntary")

    def test_reopening_or_moving_a_request_to_this_member_is_refused(self):
        rejected = self._insert_request_4775()
        self._set_stored(rejected.name, status="Rejected")
        first = self._insert_request_4775().name
        elsewhere = self._insert_request_4775(member=self._new_member_4775("Elsewhere"))
        rejected.reload()
        rejected.status = "Draft"
        self._assert_refused_for(first, rejected.save)
        elsewhere.member = self.member
        self._assert_refused_for(first, elsewhere.save)

    def test_changing_the_type_is_allowed_without_another_open_request(self):
        request = self._insert_request_4775("Voluntary")
        request.termination_type = "Expulsion"
        savedocs(request.as_json(), "Save")
        self.assertEqual(self._open_requests_4775(), [request.name])

    def test_the_only_open_request_goes_through_its_whole_life(self):
        request = self._insert_request_4775()
        request.termination_reason = "Edited"
        request.save()
        request.submit_for_approval()
        request.approve_request("approved", "Agreed")
        request.execute_termination()
        self.assertEqual(frappe.db.get_value(REQUEST, request.name, "status"), "Executed")

    def _create_duplicates_4775(self):
        """Two open requests, as older data can have them."""
        first, second = self._insert_request_4775(), self._insert_request_4775("Voluntary")
        self._set_stored(second.name, termination_type="Expulsion", requires_secondary_approval=1)
        self.assertEqual(len(self._open_requests_4775()), 2, "precondition")
        return first.name, second.name

    def test_existing_duplicates_can_be_edited_rejected_cancelled_and_approved(self):
        first, second = self._create_duplicates_4775()
        request = frappe.get_doc(REQUEST, second)
        request.termination_reason = "Edited"
        request.termination_type = "Policy Violation"  # still an open disciplinary request
        request.save()
        request.submit_for_approval()
        request.approve_request("rejected", "Double")
        self.assertEqual(self._open_requests_4775(), [first])

        request = frappe.get_doc(REQUEST, self._create_second_duplicate_4775())
        request.status = "Cancelled"
        request.save()
        self.assertEqual(self._open_requests_4775(), [first])

        self._create_second_duplicate_4775()
        request = frappe.get_doc(REQUEST, first)
        request.submit_for_approval()
        request.approve_request("approved", "Agreed")
        self.assertEqual(frappe.db.get_value(REQUEST, first, "status"), "Approved")

    def _create_second_duplicate_4775(self):
        name = self._insert_request_4775("Voluntary").name
        self._set_stored(name, termination_type="Expulsion", requires_secondary_approval=1)
        return name

    def test_a_failed_execution_can_put_a_duplicate_back_to_approved(self):
        """The recovery of a failed execution saves Executed -> Approved; refusing that would leave a
        request that was never carried out as Executed."""
        _first, second = self._create_duplicates_4775()
        self._set_stored(second, status="Executed")
        request = frappe.get_doc(REQUEST, second)
        mark_doc_in_status_flow(request, "termination_approval")
        request.status = "Approved"
        request.save()
        self.assertEqual(frappe.db.get_value(REQUEST, second, "status"), "Approved")

    def _apply_sync_termination(self):
        change = {"field": "current_membership_status_id", "old": 1, "new": 4}
        event = frappe._dict(name="EVT-4775", linked_member=self.member)
        # Mock justified: External service configuration (the MijnRood status mapping), not logic.
        with mock.patch.multiple(
            termination_sync_service,
            get_active_status_ids=lambda: {1},
            get_terminated_status_ids=lambda: {4},
            get_termination_type_map=lambda: {4: "Disciplinary Action"},
        ):
            service = termination_sync_service.get_termination_sync_service()
            return service._check_and_handle_termination(event, {}, {"id": 4775}, [change])

    def test_the_mijnrood_sync_is_refused_next_to_an_open_request_and_works_without(self):
        first = self._insert_request_4775().name
        self._assert_refused_for(first, self._apply_sync_termination)
        self._set_stored(first, status="Rejected")
        self.assertTrue(self._apply_sync_termination()["success"])
