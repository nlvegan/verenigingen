"""#4775: "at most one per member" must hold on every route, not only where a record is created.

Two drafts of one member could both be submitted, and only one endpoint checked for an open disciplinary
termination request: the Member form inserts directly, and an existing request can be changed into one.
The races of the same two checks are in `test_member_check_then_insert_4630`.
"""

import json
from unittest import mock

import frappe
import frappe.client
from frappe.desk.form.save import savedocs
from frappe.utils import add_years, today

from verenigingen.mijnrood_sync.services.event_application import termination_sync_service
from verenigingen.mijnrood_sync.services.event_application.dispatcher import (
    _batch_event_worker,
    get_event_application_service,
)
from verenigingen.services.termination import TerminationExecutionService
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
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

    def test_a_failed_execution_of_a_duplicate_stays_approved_and_records_why(self):
        """The recovery saves the request, and the open duplicate may not refuse that save."""
        _first, second = self._create_duplicates_4775()
        self._set_stored(second, status="Approved")
        with (
            mock.patch.object(
                TerminationExecutionService, "execute_system_updates", side_effect=ValueError("injected 4775")
            ),
            self.assertRaises(frappe.ValidationError),
        ):
            TerminationExecutionService().execute(frappe.get_doc(REQUEST, second))
        self.assertEqual(frappe.db.get_value(REQUEST, second, "status"), "Approved")
        failures = {"parent": second, "action": "Execution Failed"}
        self.assertEqual(frappe.db.count("Termination Audit Entry", failures), 1)

    def test_a_client_cannot_send_the_flag_that_skips_the_check(self):
        first = self._insert_request_4775().name
        flags = {"skip_termination_validation": True}
        self._assert_refused_for(first, lambda: self._insert_request_4775(flags=flags))
        new = self._request_values(flags=flags, __islocal=1, name="new-request-4775")
        self._assert_refused_for(first, lambda: savedocs(frappe.as_json(new), "Save"))

    def test_an_open_request_can_be_closed_after_the_member_has_left(self):
        rejected, cancelled = self._create_duplicates_4775()
        # PROBE SHORTCUT: what an execution of another request leaves behind.
        frappe.db.set_value("Member", self.member, "status", "Quit")
        request = frappe.get_doc(REQUEST, rejected)
        with self.assertRaises(frappe.ValidationError):  # control: it cannot be carried on
            request.submit_for_approval()
        request.reload()
        request.approve_request("rejected", "Already left")
        request = frappe.get_doc(REQUEST, cancelled)
        request.status = "Cancelled"
        request.save()
        self.assertEqual(self._open_requests_4775(), [])

    def test_a_new_closed_request_for_a_member_who_left_is_refused(self):
        """Only closing an existing request passes, not creating one that is closed already."""
        frappe.db.set_value("Member", self.member, "status", "Banned")
        for status in ("Rejected", "Cancelled"):
            with self.subTest(status=status), self.assertRaisesRegex(
                frappe.ValidationError, "Cannot terminate member with status: Banned"
            ):
                self._insert_request_4775(status=status)

    def test_closing_a_request_cannot_move_it_to_a_member_who_left(self):
        request = self._insert_request_4775()
        left = self._new_member_4775("Left")
        frappe.db.set_value("Member", left, "status", "Banned")
        request.status, request.member = "Cancelled", left
        with self.assertRaisesRegex(frappe.ValidationError, "Cannot terminate member with status: Banned"):
            request.save()


class TestSyncNextToAnOpenRequest4775(_OneOpenRecordCase4775):
    """MijnRood decides: a member who was expelled there also leaves here, whatever request is open."""

    def setUp(self):
        super().setUp()
        self.membership_type = self.create_test_membership_type().name
        # Mock justified: External service configuration (the MijnRood status mapping), not logic.
        mapping = mock.patch.multiple(
            termination_sync_service,
            get_active_status_ids=lambda: {1},
            get_terminated_status_ids=lambda: {4},
            get_termination_type_map=lambda: {4: "Disciplinary Action"},
        )
        mapping.start()
        self.addCleanup(mapping.stop)

    def _active_member_4775(self, last_name):
        member = self._new_member_4775(last_name)
        frappe.get_doc(
            {
                "doctype": "Membership",
                "member": member,
                "membership_type": self.membership_type,
                "start_date": today(),
            }
        ).insert().submit()
        self.assertEqual(self._live_dues(member), 1, "precondition")
        return member

    def _live_dues(self, member):
        return frappe.db.count("Membership Dues Schedule", {"member": member, "status": "Active"})

    def _open_request_4775(self, member):
        return (
            frappe.get_doc(
                {
                    "doctype": REQUEST,
                    "member": member,
                    "termination_type": "Expulsion",
                    "termination_reason": "Reason 4775",
                    "disciplinary_documentation": "Statement",
                }
            )
            .insert()
            .name
        )

    def _expelled_event_4775(self, member):
        change = {"field": "current_membership_status_id", "old": 1, "new": 4}
        return (
            frappe.get_doc(
                {
                    "doctype": "MijnRood Sync Event",
                    "event_type": "Changed",
                    "status": "Approved",
                    "mijnrood_table": "admin_member",
                    "mijnrood_row_id": 4775,
                    "linked_member": member,
                    "old_data": "{}",
                    "new_data": json.dumps({"id": 4775}),
                    "changed_fields": json.dumps([change]),
                }
            )
            .insert()
            .name
        )

    def _assert_left(self, member, event):
        self.assertEqual(frappe.db.get_value("MijnRood Sync Event", event, "status"), "Applied")
        self.assertEqual(frappe.db.get_value("Member", member, "status"), "Quit")
        self.assertEqual(frappe.get_all("Membership", {"member": member}, pluck="status"), ["Cancelled"])
        self.assertEqual(self._live_dues(member), 0)

    def _warning(self, event):
        return frappe.db.get_value("MijnRood Sync Event", event, "error_message") or ""

    def test_a_batch_applies_every_event_and_names_the_request_that_stays_open(self):
        members = [self._active_member_4775(name) for name in ("First", "Blocked", "Last")]
        still_open = self._open_request_4775(members[1])
        events = [self._expelled_event_4775(member) for member in members]
        _batch_event_worker(events, "b4775")
        for member, event in zip(members, events, strict=True):
            with self.subTest(member=member):
                self._assert_left(member, event)
        self.assertIn(still_open, self._warning(events[1]))
        self.assertEqual([self._warning(events[0]), self._warning(events[2])], ["", ""])
        self.assertEqual(frappe.db.get_value(REQUEST, still_open, "status"), "Draft")

    def test_the_leftover_of_a_failed_run_does_not_block_the_same_event(self):
        member = self._active_member_4775("Retry")
        event = self._expelled_event_4775(member)
        self.expectErrorLog("MijnRood Termination Execution Failed")
        # Mock justified: fault injection; everything around the failing step is real.
        with mock.patch.object(
            TerminationExecutionService, "execute_system_updates", side_effect=ValueError("injected 4775")
        ):
            self.assertFalse(get_event_application_service().apply_event(event)["success"])
        leftover = frappe.db.get_value(REQUEST, {"member": member, "status": "Approved"})
        self.assertTrue(leftover, "precondition: the failed run left its request")

        result = get_event_application_service().apply_event(event)
        self.assertTrue(result["success"], result)
        self.assertIn(leftover, result["message"])
        self._assert_left(member, event)
        self.assertIn(leftover, self._warning(event))

    def test_the_warning_says_what_is_possible_for_the_status(self):
        """The Reject button exists only for Pending; the other two are closed with the status field."""
        reject, cancel = "Reject (an approver): {0}", "set the status to Cancelled (an administrator): {0}"
        for status, expected, other in (
            ("Draft", cancel, "Reject"),
            ("Pending", reject, "Cancelled"),
            ("Approved", cancel, "Reject"),
        ):
            with self.subTest(status=status):
                member = self._active_member_4775(status)
                still_open = self._open_request_4775(member)
                # PROBE SHORTCUT: the state only, not the road to it.
                frappe.db.set_value(REQUEST, still_open, "status", status)
                event = self._expelled_event_4775(member)
                self.assertTrue(get_event_application_service().apply_event(event)["success"])
                self.assertIn(expected.format(still_open), self._warning(event))
                self.assertNotIn(other, self._warning(event))

                request = frappe.get_doc(REQUEST, still_open)  # and what it says works
                if status == "Pending":
                    request.approve_request("rejected", "Already left")
                else:
                    request.status = "Cancelled"
                    request.save()
                self.assertIn(frappe.db.get_value(REQUEST, still_open, "status"), ("Rejected", "Cancelled"))
