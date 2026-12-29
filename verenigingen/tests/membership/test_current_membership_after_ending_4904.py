"""#4904: when a membership ends, the member and the next dues invoice name the membership that is still live.

`Member.current_membership_plan` was only ever set, so after cancelling the newer of two memberships it kept
naming the cancelled one, and the dues generator copied that name to the invoice.
"""

import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.api.termination_api import execute_safe_termination
from verenigingen.mijnrood_sync.field_mapping import get_active_status_ids, get_terminated_status_ids
from verenigingen.mijnrood_sync.services.event_application.termination_sync_service import (
    get_termination_sync_service,
)
from verenigingen.services.billing.dues_schedule_health_manager import DuesScheduleHealthManager
from verenigingen.services.termination import TerminationExecutionService
from verenigingen.tests.membership import test_old_membership_keeps_schedule_4864 as _keeps_schedule_4864
from verenigingen.tests.support.termination_request import create_termination_request, execute_real_termination
from verenigingen.verenigingen.doctype.membership import membership as _membership_module
from verenigingen.verenigingen.doctype.membership.membership import (
    Membership,
    _process_membership_status,
    cancel_membership,
)
from verenigingen.verenigingen_payments.mollie.services.dues_payment_processor import DuesPaymentProcessor

PLAN = "current_membership_plan"
ROUTES, SCHEDULE = _keeps_schedule_4864.ROUTES, _keeps_schedule_4864.SCHEDULE


class _CurrentMembership4904(_keeps_schedule_4864._TwoMemberships4864):
    def _named(self):
        return frappe.db.get_value("Member", self.member.name, PLAN)

    def _draft(self, start_offset_days=500):
        frappe.flags.allow_multiple_memberships = True
        try:
            return self.create_test_membership(
                member=self.member.name,
                membership_type=self.create_test_membership_type().name,
                start_date=add_days(today(), start_offset_days),
            ).name
        finally:
            frappe.flags.allow_multiple_memberships = False

    def _plain_expiry(self, name):
        """Past its renewal date, nobody cancelled it."""
        frappe.db.set_value("Membership", name, "renewal_date", add_days(today(), -1))
        _process_membership_status(name, getdate(today()))


class TestCurrentMembership4904(_CurrentMembership4904):
    def test_the_member_names_the_membership_that_is_left(self):
        for route in (*ROUTES, "_plain_expiry"):
            for order in ((0, 1), (1, 0)):
                with self.subTest(route=route, order=order):
                    self._new_member()
                    both = self._two_active(second_period="Annual")
                    self.assertEqual(self._named(), both[1], "precondition")
                    gone, left = both[order[0]], both[order[1]]

                    getattr(self, route)(gone)

                    self.assertEqual(self._named(), left)
                    self.assertEqual(
                        frappe.db.get_value("Member", self.member.name, "current_membership_type"),
                        self._type_of(left),
                    )

                    getattr(self, route)(left)

                    self.assertFalse(self._named())

    def test_the_type_stays_when_the_last_membership_ends(self):
        """The repair of the health check and late Mollie payments still need it."""
        only = self._membership()
        cancel_membership(only)
        self.assertFalse(self._named())
        member = frappe.get_doc("Member", self.member.name)
        member.save()
        self.assertEqual((member.get(PLAN), member.current_membership_type), (None, self._type_of(only)))

    def test_a_late_mollie_payment_keeps_the_type_of_the_membership_that_ended(self):
        only = self._membership()
        cancel_membership(only)
        processor = DuesPaymentProcessor.__new__(DuesPaymentProcessor)  # PROBE SHORTCUT: no Mollie client
        member = frappe.get_doc("Member", self.member.name)
        self.assertEqual(processor._get_membership_type_cached(member), self._type_of(only))

    def test_a_cancellation_at_the_end_of_the_period_changes_nothing_yet(self):
        _old, new = self._two_active()
        cancel_membership(new, cancellation_type="End of Period")
        self.assertEqual(self._named(), new)

    def test_a_draft_is_not_a_current_membership(self):
        only = self._membership()
        self._draft()
        cancel_membership(only)
        self.assertFalse(self._named())

    def test_a_pending_membership_is_named_as_the_schedule_does(self):
        first, second = self._two_active()
        frappe.db.set_value("Membership", first, "status", "Pending")
        cancel_membership(second)
        self.assertEqual((self._named(), self._schedule().membership), (first, first))

    def test_the_member_and_the_schedule_name_the_same_one_of_two_that_are_left(self):
        first, second = self._two_active()
        frappe.db.set_value("Membership", second, "renewal_date", add_days(today(), -40))
        third = self._membership(-10, second=True)
        frappe.db.set_value("Membership", second, "renewal_date", add_days(today(), 200))
        for linked in (first, second):
            with self.subTest(linked=linked):
                frappe.db.set_value("Member", self.member.name, PLAN, third)
                frappe.db.set_value("Membership", third, "status", "Active")
                self._link_as_before(linked, membership_type=self._type_of(linked))
                cancel_membership(third)
                self.assertEqual((self._named(), self._schedule().membership), (linked, linked))

    def test_without_a_link_the_current_one_wins_over_one_that_starts_later(self):
        first, future = self._two_active()
        ended = self._membership(-10, second=True)
        frappe.db.set_value("Membership", future, "start_date", add_days(today(), 30))
        self._link_as_before(None)
        cancel_membership(ended)
        self.assertEqual((self._named(), self._schedule().membership), (first, first))

    def test_the_sync_tool_names_the_one_that_the_schedule_bills(self):
        for linked in (0, 1):
            with self.subTest(linked=linked):
                self._new_member()
                both = self._two_active()
                right, wrong = both[linked], both[1 - linked]
                self._link_as_before(right, membership_type=self._type_of(right))
                for named in (wrong, right):
                    frappe.db.set_value("Member", self.member.name, PLAN, named)
                    manager = DuesScheduleHealthManager()
                    manager.sync_member_fields(self.member.name)
                    self.assertEqual((self._named(), manager.results["errors"]), (right, []))
                self.assertEqual(
                    frappe.db.get_value("Member", self.member.name, "current_membership_type"),
                    self._type_of(right),
                )

    def test_the_sync_tool_corrects_the_name_beside_a_pending_membership(self):
        ended, pending = self._expired_and_active()
        frappe.db.set_value("Membership", pending, "status", "Pending")
        frappe.db.set_value("Member", self.member.name, PLAN, ended)
        DuesScheduleHealthManager().sync_member_fields(self.member.name)
        self.assertEqual(self._named(), pending)

    def test_a_name_that_was_already_wrong_is_corrected_by_the_next_ending(self):
        ended = self._membership(-90)
        frappe.db.set_value("Membership", ended, "status", "Cancelled")  # as before: the name stayed
        old, new = self._two_active()
        frappe.db.set_value("Member", self.member.name, PLAN, ended)
        cancel_membership(old)
        self.assertEqual(self._named(), new)

    def test_deleting_a_draft_that_the_member_names(self):
        """The repair of the health check writes the name of a draft."""
        active = self._membership()
        for discard in (False, True):
            with self.subTest(discard=discard):
                draft = self._draft()
                frappe.db.set_value("Member", self.member.name, PLAN, draft)
                if discard:
                    frappe.get_doc("Membership", draft).discard()
                else:
                    frappe.delete_doc("Membership", draft)
                self.assertEqual(self._named(), active)

    def test_a_termination_and_a_new_membership_after_it(self):
        only = self._membership()
        frappe.db.set_value("Membership", only, "commitment_end_date", add_days(today(), -60))
        execute_real_termination(self, self.member.name, today())
        self.assertEqual(frappe.db.get_value("Membership", only, "status"), "Cancelled", "precondition")
        self.assertFalse(self._named())

        frappe.db.set_value("Member", self.member.name, {"status": "Active", "member_end_date": None})
        again = self._membership(0)
        self.assertEqual(self._named(), again)

    def test_a_termination_that_is_rolled_back_leaves_the_name(self):
        only = self._membership()
        frappe.db.savepoint("undone_4904")
        cancel_membership(only)
        self.assertFalse(self._named())
        frappe.db.rollback(save_point="undone_4904")
        self.assertEqual(self._named(), only)


class TestInvoiceNamesMembership4904(_CurrentMembership4904):
    def _next_invoice_4904(self):
        invoice = frappe.get_doc(SCHEDULE, self._schedule().name).generate_invoice()
        self.assertIsNotNone(invoice)
        self.assertEqual(invoice.docstatus, 1)
        return frappe.db.get_value("Sales Invoice", invoice.name, "membership")

    def _two_of_one_type(self):
        """PROBE SHORTCUT: a plain expiry does not hand the schedule over, and another type stops the invoice."""
        first, second = self._two_active()
        frappe.db.set_value("Membership", second, "membership_type", self._type_of(first))
        frappe.db.set_value(SCHEDULE, self._schedule().name, "membership_type", self._type_of(first))
        return first, second

    def test_the_next_invoice_names_the_membership_that_is_left(self):
        for route in ("_button", "_endpoint", "_plain_expiry"):
            for order in ((0, 1), (1, 0)):
                with self.subTest(route=route, order=order):
                    self._new_member()
                    both = self._two_of_one_type()
                    getattr(self, route)(both[order[0]])
                    self.assertEqual(self._next_invoice_4904(), both[order[1]])

    def test_the_invoice_follows_the_schedule_and_not_the_member(self):
        first, second = self._two_of_one_type()
        self._link_as_before(first)
        self.assertEqual(self._named(), second, "precondition")
        self.assertEqual(self._next_invoice_4904(), first)

    def test_an_old_link_of_the_schedule_is_not_copied(self):
        """Before #4864 a schedule that was taken over kept the link to the membership that had ended."""
        old, new = self._expired_and_active()
        for linked in (old, None):
            with self.subTest(linked=linked):
                self._link_as_before(linked)
                frappe.db.savepoint("before_invoice_4904")
                self.assertEqual(self._next_invoice_4904(), new)
                frappe.db.rollback(save_point="before_invoice_4904")


class TestTwoSessionsCurrentMembership4904(_keeps_schedule_4864.TestTwoSessions4864, _CurrentMembership4904):
    """Real sessions with real commits, as in #4864: afterwards the member names a live membership or none."""

    def _assert_consistent(self):
        super()._assert_consistent()
        live = frappe.get_all(
            "Membership", {"member": self.member.name, "docstatus": 1, "status": "Active"}, pluck="name"
        )
        self.assertEqual(bool(self._named()), bool(live), live)
        if live:
            self.assertIn(self._named(), live)

    def test_a_new_one_is_submitted_from_a_snapshot_of_before_the_cancellation(self):
        """PROBE SHORTCUT: the flag stands for a schedule that cannot be made (a free type). Nothing else then
        writes the Member in the submit, which would read its old version and be refused by its own save."""

        def submitting(name):
            membership = frappe.get_doc("Membership", name)
            membership.flags.skip_dues_schedule_creation = True
            membership.submit()

        for mode in self._each_mode():
            with self.subTest(mode=mode):

                def make():
                    self._race_member()
                    only = self._membership()
                    frappe.db.set_value(SCHEDULE, self._schedule().name, "status", "Cancelled")
                    return only, self._draft()

                only, draft = self._create_committed_4864(make)
                steps = (lambda only=only: cancel_membership(only), lambda draft=draft: submitting(draft))
                sessions = self._run_stale(*steps, mode)
                if mode != "ON":
                    self.assertIsNone(sessions[1].error)
                self._finish_steps(*zip(sessions, steps, strict=True))
                self.assertEqual(self._named(), draft)

    def test_two_memberships_that_end_at_once_without_a_cancellation(self):
        """The plain expiry has no other step that locks the memberships. The first pauses with its own row
        written: without the lock before that, both would wait for the row of the other one."""
        for mode in self._each_mode():
            for method in ("db_update", "on_update_after_submit"):
                for order in (1, -1):
                    with self.subTest(mode=mode, method=method, order=order):
                        self._race_member()
                        both = self._create_committed_4864(self._two_active)[::order]
                        steps = [lambda name=name: self._expire_now(name) for name in both]
                        a, b = self._run_paused(*steps, mode, Membership, method)
                        self.assertIsNone(a.error)
                        if mode != "ON":
                            self.assertIsNone(b.error)
                        self._finish_steps((a, steps[0]), (b, steps[1]))
                        self.assertFalse(self._named())

    def test_the_name_changed_after_the_ending_took_its_snapshot(self):
        """PROBE SHORTCUT: the write stands for a repair that names the one that is about to end."""
        for mode in self._each_mode():
            with self.subTest(mode=mode):
                self._race_member()
                gone, left = self._create_committed_4864(self._two_active)
                steps = (
                    lambda gone=gone: frappe.db.set_value("Member", self.member.name, PLAN, gone),
                    lambda gone=gone: self._expire_now(gone),
                )
                sessions = self._run_stale(*steps, mode)
                self.assertIsNone(sessions[0].error)
                self._finish_steps((sessions[1], steps[1]))
                self.assertEqual(self._named(), left)

    def _terminate_by_endpoint(self, _request):
        result = execute_safe_termination(self.member.name, "Voluntary", today())
        self.assertTrue(result["success"], result)

    def _terminate_by_request(self, request):
        TerminationExecutionService().execute(frappe.get_doc("Membership Termination Request", request))
        self.assertIn("executed successfully", self._messages())  # not "executed with 1 warnings"

    def _terminate_by_mijnrood(self, _request):
        change = {
            "field": "current_membership_status_id",
            "old": min(get_active_status_ids()),
            "new": min(get_terminated_status_ids()),
        }
        event = frappe._dict(name="EVT-4904", linked_member=self.member.name)
        result = get_termination_sync_service()._check_and_handle_termination(event, {}, {"id": "4904"}, [change])
        self.assertTrue(result["success"], result)
        self.assertIn("executed successfully", self._messages())

    def _delete_requests_of_the_sync(self, request):
        extra = {"member": self.member.name, "name": ["!=", request]}
        for name in frappe.get_all("Membership Termination Request", extra, pluck="name"):
            frappe.delete_doc("Membership Termination Request", name, force=True, ignore_permissions=True)

    def test_a_termination_waits_for_a_cancellation_and_the_reverse(self):
        """Both lock the memberships before the Member; the reverse order gave a deadlock (1213)."""
        moments = (
            (_membership_module, "_cancel_linked_dues_schedule", False),
            (Membership, "db_update", False),
            (Membership, "db_update", True),
        )
        for mode in self._each_mode():
            for route in ("_terminate_by_endpoint", "_terminate_by_request", "_terminate_by_mijnrood"):
                for owner, method, termination_first in moments:
                    with self.subTest(mode=mode, route=route, method=method, first=termination_first):
                        self._race_member()

                        def make():
                            both = self._two_active()
                            for name in both:
                                long_ago = add_days(today(), -60)
                                frappe.db.set_value("Membership", name, "commitment_end_date", long_ago)
                            request = create_termination_request(self, self.member.name, "#4904").name
                            approved = {"status": "Approved", "approved_by": frappe.session.user}
                            frappe.db.set_value("Membership Termination Request", request, approved)
                            return both, request

                        both, request = self._create_committed_4864(make)
                        steps = [
                            lambda both=both: cancel_membership(both[1]),
                            lambda route=route, request=request: getattr(self, route)(request),
                        ]
                        if termination_first:
                            steps.reverse()
                        sessions = self._run_paused(*steps, mode, owner, method)
                        for session in sessions:
                            self.assertNotIn("1213", repr(session.error))
                        self.assertIsNone(sessions[0].error)
                        frappe.db.rollback()
                        if sessions[1].error:
                            self.assertIsInstance(sessions[1].error, self.REFUSALS, repr(sessions[1].error))
                            if not termination_first:
                                self._create_committed_4864(steps[1])
                        frappe.db.rollback()
                        self.assertFalse(self._named())
                        left = {"member": self.member.name, "status": "Active", "docstatus": 1}
                        self.assertFalse(frappe.get_all("Membership", left))
                        self._create_committed_4864(lambda: self._delete_requests_of_the_sync(request))

    def _expire_now(self, name):
        doc = frappe.get_doc("Membership", name)
        doc.status = "Expired"
        doc.flags.ignore_validate_update_after_submit = True
        doc.save()

    def _finish_steps(self, *steps):
        for session, step in steps:
            if session.error:
                self.assertIsInstance(session.error, self.REFUSALS, repr(session.error))
                frappe.db.rollback()
                self._create_committed_4864(step)
        frappe.db.rollback()
