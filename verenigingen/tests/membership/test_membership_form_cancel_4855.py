"""#4855: the form's Cancel button and `cancel_membership` leave a membership in the same state.

The button cancels the document (docstatus 2) and left status Active, so everything that looks at the
status only took the membership for a live one. Cancelling runs through the form's own endpoint
(`frappe.desk.form.save.cancel`), amending and saving through `savedocs`.
"""

import json
from unittest import mock

import frappe
from frappe.desk.form.save import cancel, discard, savedocs
from frappe.handler import run_doc_method
from frappe.utils import add_days, add_to_date, getdate, today
from rq.timeouts import JobTimeoutException

from verenigingen.patches.v2_2 import set_status_of_cancelled_memberships_4855 as patch
from verenigingen.services.termination.termination_integration import cancel_membership_safe
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.schedule_frequency_fixture import ScheduleFrequencyFixtureMixin
from verenigingen.utils.status_transition_guard import AMENDMENT_FLOW, mark_doc_in_status_flow
from verenigingen.verenigingen.doctype.contribution_amendment_request.contribution_amendment_request import (
    process_pending_amendments,
)
from verenigingen.verenigingen.doctype.membership.membership import cancel_membership
from verenigingen.verenigingen_payments.utils.payment_retry import PaymentRetryManager

STATE = ["status", "cancellation_date", "cancellation_type", "cancellation_reason"]


class _FormCancelCase4855(ScheduleFrequencyFixtureMixin, VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.member = self._create_schedule_test_member("FormCancel")

    def _submitted(self, member=None, start_offset_days=-400, membership_type=None):
        """More than a year old, so the minimum period plays no part; still Active, as if it was paid on."""
        membership = self._submit_membership_via_template(
            member or self.member,
            "Monthly",
            "Monthly",
            start_date=add_days(today(), -30),
            membership_type=membership_type,
        )
        # PROBE SHORTCUT: moved back by a direct write; a submit with this date would make it Expired.
        membership.db_set("start_date", add_days(today(), start_offset_days))
        return membership.name

    def _press_cancel(self, name):
        frappe.local.response = frappe._dict(docs=[])
        cancel("Membership", name)
        return frappe.response.docs[-1]

    def _press_save(self, values, action="Save"):
        frappe.local.response = frappe._dict(docs=[])
        savedocs(json.dumps(values, default=str), action)
        saved = frappe.response.docs[-1]
        self.track_doc("Membership", saved["name"])
        return saved

    def _row_of_membership(self, name, fields=STATE):
        return frappe.db.get_value("Membership", name, fields, as_dict=True)

    def _schedules(self, member=None):
        return frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": (member or self.member).name, "is_template": 0},
            pluck="status",
        )


class TestFormCancel4855(_FormCancelCase4855):
    def test_the_button_records_the_cancellation(self):
        name = self._submitted()

        shown = self._press_cancel(name)

        self.assertEqual(shown["status"], "Cancelled", "what the form shows")
        stored = self._row_of_membership(name, [*STATE, "docstatus"])
        self.assertEqual((stored.docstatus, stored.status), (2, "Cancelled"))
        self.assertEqual(getdate(stored.cancellation_date), getdate(today()))
        self.assertEqual(stored.cancellation_type, "Immediate")
        self.assertFalse(stored.cancellation_reason, "nobody gave a reason")
        self.assertEqual(self._schedules(), ["Cancelled"])

    def _around_the_member(self, member):
        """What hangs on the member, apart from the names of its own records."""
        fields = ["status", "membership_status", "current_membership_plan", "current_dues_schedule"]
        row = frappe.db.get_value("Member", member.name, fields, as_dict=True)
        row.has_plan = bool(row.pop("current_membership_plan"))
        row.has_schedule = bool(row.pop("current_dues_schedule"))
        return {
            **row,
            "schedules": self._schedules(member),
            "chapters": frappe.get_all(
                "Chapter Member", {"member": member.name}, ["parent", "enabled", "status", "leave_reason"]
            ),
            "mandates": frappe.get_all("SEPA Mandate", {"member": member.name}, ["status", "is_active"]),
        }

    def _member_with_everything(self, chapter):
        member = self._create_schedule_test_member("Whole")
        chapter.reload()
        chapter.append(
            "members", {"member": member.name, "enabled": 1, "status": "Active", "chapter_join_date": today()}
        )
        chapter.save()
        self.create_test_sepa_mandate(member=member.name)
        return member

    def test_the_button_and_cancel_membership_end_in_the_same_state(self):
        chapter = self.create_test_chapter()
        states = {}
        for route in ("button", "endpoint"):
            member = self._member_with_everything(chapter)
            name = self._submitted(member)
            before = self._around_the_member(member)
            if route == "button":
                self._press_cancel(name)
            else:
                cancel_membership(name)
            after = self._around_the_member(member)
            self.assertEqual(before["schedules"], ["Active"], "precondition")
            self.assertTrue(before["chapters"], "precondition")
            self.assertEqual([m.status for m in before["mandates"]], ["Active"], "precondition")
            ended = {"schedules": ["Cancelled"], "has_schedule": False}
            self.assertEqual(after, {**before, **ended}, "only the schedule ends with it")
            states[route] = {**self._row_of_membership(name), **after}
        self.assertEqual(states["button"], states["endpoint"])

    def test_a_cancellation_that_was_already_recorded_is_kept(self):
        name = self._submitted()
        cancel_membership(name, add_days(today(), -5), "Moved abroad", "End of Period")

        self._press_cancel(name)

        stored = self._row_of_membership(name)
        self.assertEqual(stored.status, "Cancelled")
        self.assertEqual(getdate(stored.cancellation_date), getdate(add_days(today(), -5)))
        self.assertEqual(
            (stored.cancellation_type, stored.cancellation_reason), ("End of Period", "Moved abroad")
        )

    def test_a_cancellation_planned_for_later_happens_now(self):
        name = self._submitted()
        cancel_membership(name, add_days(today(), 20), "Moves next month", "End of Period")

        self._press_cancel(name)

        stored = self._row_of_membership(name)
        self.assertEqual(getdate(stored.cancellation_date), getdate(today()))
        self.assertEqual(
            (stored.cancellation_type, stored.cancellation_reason), ("Immediate", "Moves next month")
        )

    def test_a_retry_of_a_payment_is_not_linked_to_the_cancelled_membership(self):
        """One of the readers that look at the status only."""
        name = self._submitted()
        # not a membership invoice: with one of those the button is refused (#5083)
        invoice = self.create_test_sales_invoice(customer=self.member.customer, is_membership_invoice=0)
        self._press_cancel(name)

        retry = PaymentRetryManager().get_or_create_retry_record(invoice.name)
        self.track_doc("SEPA Payment Retry", retry.name)

        self.assertEqual(retry.member, self.member.name, "precondition")
        self.assertFalse(retry.membership)

    def test_a_termination_afterwards_finds_nothing_to_cancel(self):
        name = self._submitted()
        self._press_cancel(name)
        before = self._row_of_membership(name, [*STATE, "modified"])

        self.assertTrue(cancel_membership_safe(name, add_days(today(), 1), "Terminated"))

        self.assertEqual(self._row_of_membership(name, [*STATE, "modified"]), before)

    def test_a_discarded_draft_is_not_a_draft_any_more(self):
        draft = self.create_test_membership(
            member=self.member.name, membership_type=self.create_test_membership_type().name
        )
        self.assertEqual((draft.docstatus, draft.status), (0, "Draft"), "precondition")

        discard("Membership", draft.name)

        stored = self._row_of_membership(draft.name, ["docstatus", "status"])
        self.assertEqual((stored.docstatus, stored.status), (2, "Cancelled"))

    def test_cancel_membership_also_stops_a_schedule_linked_to_an_older_membership(self):
        """As the button does since #2134: the new membership took over the schedule of the expired one."""
        first = self._submitted()
        frappe.db.set_value("Membership", first, "status", "Expired")  # PROBE SHORTCUT
        second = self._submitted()
        self.assertEqual(self._schedules(), ["Active"], "precondition: one schedule, taken over")
        self.assertTrue(
            frappe.db.exists("Membership Dues Schedule", {"membership": first, "status": "Active"}),
            "precondition",
        )

        cancel_membership(second)

        self.assertEqual(self._schedules(), ["Cancelled"])


class _AmendmentCase4855(_FormCancelCase4855):
    def setUp(self):
        super().setUp()
        # The queue edge: a running worker would pick up the Mollie sync of a member that is already removed.
        queue = mock.patch(f"{process_pending_amendments.__module__}.enqueue_deduplicated")
        queue.start()
        self.addCleanup(queue.stop)

    def _new_member(self):
        self.member = self._create_schedule_test_member("Amend")
        return self.member

    def _fee_change(self, membership, amount, status, **changes):
        request = frappe.get_doc(
            {
                "doctype": "Contribution Amendment Request",
                "member": self.member.name,
                "membership": membership,
                "amendment_type": "Fee Change",
                "requested_amount": amount,
                "reason": "Change 4855",
                "effective_date": today(),
            }
        ).insert()
        self.track_doc("Contribution Amendment Request", request.name)
        # PROBE SHORTCUT: the approval itself has its own tests; a date passes by waiting.
        frappe.db.set_value(request.doctype, request.name, {"status": status, **changes})
        return request.name

    def _request(self, name):
        return frappe.get_doc("Contribution Amendment Request", name)

    def _rates(self):
        schedules = frappe.get_all(
            "Membership Dues Schedule",
            {"member": self.member.name, "is_template": 0, "status": "Active"},
            pluck="dues_rate",
        )
        return [frappe.db.get_value("Member", self.member.name, "dues_rate"), *schedules]


class TestAmendmentOfEndedMembership4855(_AmendmentCase4855):
    """A fee change needs a live membership; one that waits when the membership ends must be closable."""

    def _rejoin_after(self, end_membership):
        first = self._submitted()
        old = self._fee_change(first, 42, "Approved")
        end_membership(first)
        process_pending_amendments()
        self.assertNotEqual(self._rates(), [42], "nothing is applied to the member that left")

        # The same type: for another one staff decide about the dues first (#4908)
        same_type = frappe.db.get_value("Membership", first, "membership_type")
        new = self._fee_change(self._submitted(membership_type=same_type), 20, "Approved")
        process_pending_amendments()
        self.assertEqual(self._request(new).status, "Applied", "precondition")
        self.assertEqual(self._rates(), [20, 20], "precondition")
        process_pending_amendments()

        self.assertEqual(self._rates(), [20, 20], "the change of the ended membership came back")
        closed = self._request(old)
        self.assertEqual((closed.status, closed.applied_date), ("Cancelled", None))
        self.assertIn(first, closed.internal_notes)

    def test_an_old_change_does_not_come_back_after_a_rejoin_button(self):
        self._rejoin_after(self._press_cancel)

    def test_an_old_change_does_not_come_back_after_a_rejoin_endpoint(self):
        self._rejoin_after(cancel_membership)

    def test_an_approved_change_is_closed_after_its_date_as_well(self):
        name = self._submitted()
        request = self._fee_change(name, 42, "Approved", effective_date=add_days(today(), -3))
        self._press_cancel(name)

        result = process_pending_amendments()

        self.assertEqual(result["errors"], 0, "closing it is no failure")
        self.assertEqual(self._request(request).status, "Cancelled")

    def test_a_planned_change_of_an_expired_membership_is_closed_at_once(self):
        """Apply closes it instead of answering that it waits for its date."""
        name = self._submitted()
        request = self._fee_change(name, 42, "Approved", effective_date=add_days(today(), 20))
        frappe.db.set_value("Membership", name, "status", "Expired")  # PROBE SHORTCUT

        self.assertEqual(self._request(request).apply_amendment()["status"], "cancelled")

        self.assertEqual(self._request(request).status, "Cancelled")

    def test_a_change_whose_date_has_passed_is_applied_once(self):
        """The hourly job was down on the day itself. The save refused the date after the rate was written."""
        request = self._fee_change(
            self._submitted(), 42, "Approved", effective_date=add_days(today(), -3)
        )

        process_pending_amendments()

        self.assertEqual(self._request(request).status, "Applied")
        self.assertEqual(self._rates(), [42, 42])

    def test_a_change_that_cannot_be_saved_as_applied_writes_nothing(self):
        request = self._fee_change(self._submitted(), 42, "Approved")
        before = self._rates()
        # PROBE SHORTCUT: below the minimum fee, as after the minimum was raised.
        frappe.db.set_value("Contribution Amendment Request", request, "requested_amount", 1)
        doc = self._request(request)

        self.assertEqual(doc.apply_amendment()["status"], "error")

        self.assertEqual(self._rates(), before)
        self.assertEqual((doc.status, self._request(request).status), ("Approved", "Approved"))

    def test_a_pending_change_can_only_be_rejected(self):
        name = self._submitted()
        request = self._fee_change(name, 42, "Pending Approval")
        self._press_cancel(name)

        with self.assertRaisesRegex(frappe.ValidationError, "Active or Inactive memberships"):
            self._request(request).approve_amendment()
        frappe.db.set_value("Contribution Amendment Request", request, "effective_date", add_days(today(), -3))
        self._request(request).reject_amendment("Membership ended")

        self.assertEqual(self._request(request).status, "Rejected")

    def test_a_newer_change_cancels_the_planned_one_of_the_ended_membership(self):
        name = self._submitted()
        old = self._fee_change(name, 42, "Approved", effective_date=add_days(today(), 20))
        self._press_cancel(name)
        rejoined = self._submitted()
        self.assertEqual(self._request(old).status, "Approved", "precondition")

        self._fee_change(rejoined, 20, "Approved")  # approved by itself on insert, which cancels the others

        self.assertEqual(self._request(old).status, "Cancelled")

    def test_a_new_request_for_an_ended_membership_is_refused_with_any_status(self):
        name = self._submitted()
        self._press_cancel(name)
        # A type change: nothing saves it a second time, so only the check of the insert can refuse it.
        other_type = self.create_test_membership_type().name
        for status in ("Draft", "Rejected", "Cancelled"):
            request = frappe.get_doc(
                {
                    "doctype": "Contribution Amendment Request",
                    "member": self.member.name,
                    "membership": name,
                    "amendment_type": "Membership Type Change",
                    "requested_membership_type": other_type,
                    "reason": "Change 4855",
                    "effective_date": today(),
                    "status": status,
                }
            )
            mark_doc_in_status_flow(request, AMENDMENT_FLOW)
            with self.assertRaisesRegex(frappe.ValidationError, "Active or Inactive memberships"):
                request.insert()


class TestOrderOfAmendments4855(_AmendmentCase4855):
    """What was approved last counts, also when an older request is applied later."""

    def _applied(self, membership, amount):
        name = self._fee_change(membership, amount, "Approved")
        self.assertEqual(self._request(name).apply_amendment()["status"], "success", "precondition")
        return name

    def _closed_as_older(self, old, new):
        closed = self._request(old)
        self.assertEqual((closed.status, closed.applied_date), ("Cancelled", None))
        self.assertIn(new, closed.internal_notes)
        self.assertIn("Enter this change again", closed.internal_notes)
        self.assertEqual(self._rates(), [20, 20])

    def test_an_older_change_does_not_undo_a_newer_one(self):
        """On the day itself, and one that was left behind on an earlier day."""
        for days in (0, -3):
            membership = self._submitted(self._new_member())
            old = self._fee_change(membership, 42, "Approved", effective_date=add_days(today(), days))
            new = self._applied(membership, 20)

            result = process_pending_amendments()

            self._closed_as_older(old, new)
            self.assertEqual((result["closed"], result["errors"]), ([old], 0))
            self.assertIn(old, result["message"])

    def test_an_older_type_change_is_closed_too(self):
        membership = self._submitted()
        old = self._fee_change(membership, 42, "Approved")
        frappe.db.set_value(
            "Contribution Amendment Request",
            old,
            {
                "amendment_type": "Membership Type Change",
                "requested_membership_type": self.create_test_membership_type().name,
            },
        )
        before = frappe.db.get_value("Membership", membership, "membership_type")
        new = self._applied(membership, 20)

        process_pending_amendments()

        self._closed_as_older(old, new)
        self.assertEqual(frappe.db.get_value("Membership", membership, "membership_type"), before)

    def test_a_change_approved_after_the_applied_one_goes_through(self):
        membership = self._submitted()
        self._applied(membership, 20)
        planned = self._fee_change(membership, 42, "Approved")

        process_pending_amendments()

        self.assertEqual(self._request(planned).status, "Applied")
        self.assertEqual(self._rates(), [42, 42])

    def test_two_approvals_at_the_same_moment_count_in_order_of_entry(self):
        moment = add_to_date(None, hours=-1, as_datetime=True).replace(microsecond=0)
        for first, second, expected in ((42, 20, "Cancelled"), (20, 42, "Applied")):
            membership = self._submitted(self._new_member())
            names = [self._fee_change(membership, amount, "Approved") for amount in (first, second)]
            for name in names:
                frappe.db.set_value("Contribution Amendment Request", name, "approved_date", moment)
            waiting, applied = names if expected == "Cancelled" else reversed(names)
            self.assertEqual(self._request(applied).apply_amendment()["status"], "success", "precondition")

            process_pending_amendments()

            self.assertEqual(self._request(waiting).status, expected)

    def test_a_request_without_approval_date_counts_from_its_creation(self):
        membership = self._submitted()
        old = self._fee_change(membership, 42, "Approved", approved_date=None)
        new = self._applied(membership, 20)
        later = self._fee_change(membership, 30, "Approved", approved_date=None)

        self.assertEqual(self._request(old).apply_amendment()["status"], "cancelled")
        self._closed_as_older(old, new)
        self.assertEqual(self._request(later).apply_amendment()["status"], "success")

    def test_an_applied_request_without_approval_date_closes_nothing(self):
        """The limit: nobody can tell which of the two is newer."""
        membership = self._submitted()
        old = self._fee_change(membership, 42, "Approved")
        new = self._applied(membership, 20)
        frappe.db.set_value("Contribution Amendment Request", new, "approved_date", None)

        self.assertEqual(self._request(old).apply_amendment()["status"], "success")

    def test_another_members_change_plays_no_part(self):
        old = self._fee_change(self._submitted(), 42, "Approved")
        self._applied(self._submitted(self._new_member()), 20)

        self.assertEqual(self._request(old).apply_amendment()["status"], "success")


class TestAmendmentAllOrNothing4855(_AmendmentCase4855):
    def _lock_on_request(self, name):
        """A real 1205 undoes only its own statement: the schedule and the member stay written."""
        return driver_fault(1205, write_only=True, match=name, predicate=self._writes_the_request)

    def _writes_the_request(self, text, _args):
        return text.lower().startswith("update `tabcontribution amendment request`")

    def test_a_lock_error_in_the_hourly_job_applies_nothing_and_is_retried(self):
        ended = self._submitted()
        closed = self._fee_change(ended, 30, "Approved")
        self._press_cancel(ended)
        request = self._fee_change(self._submitted(self._new_member()), 42, "Approved")
        before = self._rates()

        with self._lock_on_request(request) as fired:
            result = process_pending_amendments()

        self.assertTrue(fired, "the fault never fired")
        self.assertEqual(self._rates(), before)
        self.assertEqual(self._request(request).status, "Approved")
        self.assertEqual((result["closed"], result["errors"]), ([closed], 1))
        self.assertEqual(self._request(closed).status, "Cancelled", "what was done before it is kept")

        process_pending_amendments()
        self.assertEqual(self._rates(), [42, 42])

    def test_a_lock_error_reaches_the_caller(self):
        """The caller has to end the transaction, so it must not look like an ordinary refusal."""
        request = self._fee_change(self._submitted(), 42, "Approved")

        with self._lock_on_request(request) as fired, self.assertRaises(frappe.QueryTimeoutError):
            self._request(request).apply_amendment()

        self.assertTrue(fired, "the fault never fired")

    def test_a_job_timeout_reaches_the_caller_and_applies_nothing(self):
        """RQ raises it once: swallowed, the job would run on without a time limit."""

        class _DriverTimeout4855(JobTimeoutException):
            def __init__(self, *args):
                super().__init__(str(args))

        request = self._fee_change(self._submitted(), 42, "Approved")
        before = self._rates()

        with (
            driver_fault(error_class=_DriverTimeout4855, match=request, predicate=self._writes_the_request) as fired,
            self.assertRaises(JobTimeoutException),
        ):
            self._request(request).apply_amendment()

        self.assertTrue(fired, "the fault never fired")
        self.assertEqual(self._rates(), before)
        self.assertEqual(self._request(request).status, "Approved")

    def test_an_applied_request_stays_applied(self):
        """Set to another status, it would no longer count as the newer one, and an older change came back."""
        membership = self._submitted()
        old = self._fee_change(membership, 42, "Approved")
        new = self._fee_change(membership, 20, "Approved")
        self._request(new).apply_amendment()
        for status in ("Rejected", "Cancelled", "Draft", "Pending Approval", "Approved"):
            doc = self._request(new)
            doc.status = status
            with self.assertRaisesRegex(frappe.ValidationError, "already applied"):
                doc.save()

        process_pending_amendments()

        self.assertEqual(self._rates(), [20, 20])
        self.assertEqual(self._request(old).status, "Cancelled")

    def test_an_applied_request_keeps_what_was_applied(self):
        request = self._fee_change(self._submitted(), 42, "Approved")
        self._request(request).apply_amendment()
        for field, value in {
            "requested_amount": 20,
            "amendment_type": "Billing Interval Change",
            "requested_membership_type": self.create_test_membership_type().name,
            "effective_date": add_days(today(), 5),
            "approved_date": add_days(today(), -5),
            "applied_date": add_days(today(), -5),
        }.items():
            doc = self._request(request)
            doc.set(field, value)
            with self.assertRaisesRegex(frappe.ValidationError, "already applied"):
                doc.save()

        # PROBE SHORTCUT: applying it made the current amount equal, which every later save refuses.
        frappe.db.set_value("Contribution Amendment Request", request, "current_amount", 15)
        doc = self._request(request)
        doc.internal_notes = "Checked"
        doc.save()
        self.assertEqual(self._request(request).internal_notes, "Checked")

    def test_a_request_that_is_not_approved_in_the_database_changes_nothing(self):
        membership = self._submitted()
        user = self.create_test_user(f"own-4855-{frappe.generate_hash(length=8)}@example.org", ["Verenigingen Member"])
        frappe.db.set_value("Member", self.member.name, {"user": user.name, "email": user.name})
        before = self._rates()
        with self.set_user(user.name):
            request = frappe.get_doc(
                {
                    "doctype": "Contribution Amendment Request",
                    "member": self.member.name,
                    "membership": membership,
                    "amendment_type": "Fee Change",
                    "requested_amount": 42,
                    "reason": "Change 4855",
                    "effective_date": today(),
                }
            ).insert()
            self.track_doc("Contribution Amendment Request", request.name)
            self.assertEqual(self._request(request.name).status, "Pending Approval", "precondition")
            sent = {**self._request(request.name).as_dict(), "status": "Approved", "requested_amount": 20}

            for flags in ({}, {"ignore_permissions": True}):
                run_doc_method("apply_amendment", docs=json.dumps({**sent, "flags": flags}, default=str))

        self.assertEqual(self._rates(), before)
        stored = self._request(request.name)
        self.assertEqual((stored.status, stored.requested_amount), ("Pending Approval", 42))

    def _apply_as_staff(self, name, **changes):
        user = self.create_test_user(
            f"staff-4855-{frappe.generate_hash(length=8)}@example.org",
            ["System Manager", "Verenigingen Administrator"],
        )
        # The endpoint lets nobody but Administrator act for another member.
        frappe.db.set_value("Member", self.member.name, "user", user.name)
        sent = {**self._request(name).as_dict(), **changes}
        with self.set_user(user.name):
            self.assertTrue(frappe.has_permission("Contribution Amendment Request", "write", name))
            run_doc_method("apply_amendment", docs=json.dumps(sent, default=str))

    def test_staff_apply_the_stored_request(self):
        name = self._fee_change(self._submitted(), 42, "Pending Approval")
        before = self._rates()

        self._apply_as_staff(name, status="Approved")

        self.assertEqual(self._rates(), before)
        self.assertEqual(self._request(name).status, "Pending Approval")

        frappe.db.set_value("Contribution Amendment Request", name, "status", "Approved")
        self._apply_as_staff(name, requested_amount=20, effective_date=add_days(today(), -9))

        stored = self._request(name)
        self.assertEqual((stored.status, stored.requested_amount), ("Applied", 42))
        self.assertEqual(getdate(stored.effective_date), getdate(today()))
        self.assertEqual(self._rates(), [42, 42])

    def test_the_request_is_locked_before_it_is_applied(self):
        """Two callers at once: the second waits, and then sees what the first one stored."""
        name = self._fee_change(self._submitted(), 42, "Approved")
        before = self._rates()

        with (
            driver_fault(
                1205,
                match=name,
                predicate=lambda text, _args: "for update" in text.lower()
                and "`tabcontribution amendment request`" in text.lower(),
            ) as fired,
            self.assertRaises(frappe.QueryTimeoutError),
        ):
            self._request(name).apply_amendment()

        self.assertTrue(fired, "the request was not locked")
        self.assertEqual(self._rates(), before)


class TestAmendAfterFormCancel4855(_FormCancelCase4855):
    def _amended_values(self, name, **changes):
        """What the form sends: with Amend, `frappe.model.copy_doc` copies the no_copy fields too."""
        source = frappe.get_doc("Membership", name).as_dict()
        for field in ("name", "creation", "modified", "modified_by", "owner", "docstatus", "idx"):
            source.pop(field)
        return {
            **source,
            "docstatus": 0,
            "__islocal": 1,
            "__unsaved": 1,
            "name": "new-membership-4855",
            "amended_from": name,
            **changes,
        }

    def _cancelled(self):
        name = self._submitted()
        cancel_membership(name, add_days(today(), -2), "By mistake", "Immediate")
        self._press_cancel(name)
        return name

    def test_an_amended_draft_starts_as_a_new_membership(self):
        source = self._cancelled()

        draft = self._press_save(self._amended_values(source))

        stored = self._row_of_membership(draft["name"])
        self.assertEqual(stored.status, "Draft")
        self.assertIsNone(stored.cancellation_date)
        self.assertIsNone(stored.cancellation_reason)
        self.assertEqual(self._row_of_membership(source).cancellation_reason, "By mistake", "the original is kept")

    def test_an_amended_draft_becomes_active_with_a_live_schedule(self):
        draft = self._press_save(self._amended_values(self._cancelled(), start_date=today()))

        submitted = self._press_save(draft, "Submit")

        self.assertEqual((submitted["docstatus"], submitted["status"]), (1, "Active"))
        self.assertEqual(self._schedules(), ["Active"])

    def test_an_amended_draft_can_start_after_the_old_renewal_date(self):
        source = self._submit_membership_via_template(self.member, "Monthly", "Monthly", today()).name
        self._press_cancel(source)
        old = self._row_of_membership(source, ["renewal_date", "commitment_end_date"])
        start = add_days(old.renewal_date, 40)

        draft = self._press_save(self._amended_values(source, start_date=start))

        dates = self._row_of_membership(draft["name"], ["renewal_date", "commitment_end_date"])
        self.assertGreater(getdate(dates.renewal_date), getdate(start))
        self.assertGreater(getdate(dates.commitment_end_date), getdate(start))

    def test_a_cancellation_that_staff_enter_in_the_amendment_is_kept(self):
        draft = self._press_save(
            self._amended_values(
                self._cancelled(), cancellation_date=add_days(today(), 90), cancellation_reason="Agreed"
            )
        )

        stored = self._row_of_membership(draft["name"])
        self.assertEqual(getdate(stored.cancellation_date), getdate(add_days(today(), 90)))
        self.assertEqual(stored.cancellation_reason, "Agreed")


class TestDuplicate4855(_FormCancelCase4855):
    def test_the_cancellation_is_not_copied(self):
        """The form's Duplicate leaves out what is `no_copy`; Amend copies that as well.

        Read from the file: the meta of a site is as old as its last migrate.
        """
        path = frappe.get_app_path(
            "verenigingen", "verenigingen", "doctype", "membership", "membership.json"
        )
        fields = {field["fieldname"]: field for field in frappe.get_file_json(path)["fields"]}
        for fieldname in ("cancellation_date", "cancellation_reason", "cancellation_type"):
            self.assertEqual(fields[fieldname].get("no_copy"), 1, fieldname)


class TestExistingRowsPatch4855(_FormCancelCase4855):
    def _old_row(self, status):
        """What the button left behind before the fix. PROBE SHORTCUT: the code cannot make it any more."""
        name = self._submitted(self._create_schedule_test_member("Old"))
        frappe.db.set_value("Membership", name, {"docstatus": 2, "status": status}, update_modified=False)
        return name

    def test_only_the_status_of_cancelled_documents_changes(self):
        old = [self._old_row("Active"), self._old_row("Expired")]
        frappe.db.sql("UPDATE `tabMembership` SET status = NULL WHERE name = %s", self._old_row("Active"))
        live = self._submitted()
        fields = ["*"]
        before = {name: self._row_of_membership(name, fields) for name in (*old, live)}

        patch.execute()

        for name in old:
            self.assertEqual(self._row_of_membership(name, fields), {**before[name], "status": "Cancelled"})
        self.assertEqual(self._row_of_membership(live, fields), before[live])
        self.assertFalse(
            frappe.db.sql("SELECT name FROM `tabMembership` WHERE docstatus = 2 AND NOT status <=> 'Cancelled'")
        )

        patch.execute()  # a second run changes nothing
        self.assertEqual(self._row_of_membership(live, fields), before[live])

    def test_the_patch_is_registered(self):
        from frappe.modules import patch_handler

        from verenigingen.setup import patch_fragments

        patch_fragments.install()
        self.assertIn(
            "verenigingen.patches.v2_2.set_status_of_cancelled_memberships_4855",
            patch_handler.get_patches_from_app("verenigingen"),
        )
