"""#4864: cancelling an old membership leaves the dues schedule of the member's live membership alone.

One schedule bills the member. A new membership takes it over, but it kept its link to the old one, and
cancelling the old one cancelled every schedule linked to it: an active member then got no more invoices.
The other half must stay true: with the last live membership the schedule ends, whatever its link says.

Cancelling runs through the form's endpoint, `cancel_membership`, the expiry jobs and the terminations.
"""

import re
import threading
from itertools import product
from unittest import mock

import frappe
from frappe.desk.form.save import cancel
from frappe.utils import add_days, getdate, today

from verenigingen.api.termination_api import execute_safe_termination
from verenigingen.services.member.approval.membership_creation_service import get_membership_creation_service
from verenigingen.services.termination.termination_operations import (
    CancelDuesSchedulesOperation,
    TerminationResults,
)
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.membership.test_member_check_then_insert_4630 import WAIT, _Session4630
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.schedule_frequency_fixture import ScheduleFrequencyFixtureMixin
from verenigingen.verenigingen.doctype.membership import membership as membership_module
from verenigingen.verenigingen.doctype.membership import scheduler
from verenigingen.verenigingen.doctype.membership.membership import (
    Membership,
    _process_membership_status,
    cancel_membership,
)

SCHEDULE = "Membership Dues Schedule"
FIELDS = ["name", "status", "membership", "membership_type", "dues_rate", "billing_frequency"]


class _TwoMemberships4864(ScheduleFrequencyFixtureMixin, VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.member = self._create_schedule_test_member("Old4864")

    def _membership(self, start_offset_days=-30, period="Monthly", second=False, membership_type=None):
        frappe.flags.allow_multiple_memberships = second  # what "Create Anyway" sets
        try:
            membership = self._submit_membership_via_template(
                self.member,
                period,
                period,
                start_date=add_days(today(), start_offset_days),
                membership_type=membership_type,
            )
        finally:
            frappe.flags.allow_multiple_memberships = False
        # PROBE SHORTCUT: more than a year old, so that the minimum period plays no part.
        membership.db_set("start_date", add_days(today(), start_offset_days - 400))
        return membership.name

    def _expired_and_active(self):
        old = self._membership(-60)
        frappe.db.set_value("Membership", old, "status", "Expired")  # PROBE SHORTCUT: time passes
        return old, self._membership()

    def _two_active(self, second_period="Monthly"):
        first = self._membership(-60)
        # PROBE SHORTCUT: the periods may not overlap.
        frappe.db.set_value("Membership", first, "renewal_date", add_days(today(), -40))
        second = self._membership(period=second_period, second=True)
        frappe.db.set_value("Membership", first, "renewal_date", add_days(today(), 200))
        return first, second

    def _schedules(self):
        return frappe.get_all(SCHEDULE, {"member": self.member.name, "is_template": 0}, FIELDS)

    def _schedule(self):
        schedules = self._schedules()
        self.assertEqual(len(schedules), 1, schedules)
        return schedules[0]

    def _link_as_before(self, membership, **values):
        """Existing data: the schedule still names a membership that it no longer belongs to."""
        name = self._schedule().name
        frappe.db.set_value(SCHEDULE, name, {"membership": membership, **values})
        return name

    def _endpoint(self, name):
        cancel_membership(name)

    def _button(self, name):
        frappe.local.response = frappe._dict(docs=[])
        cancel("Membership", name)

    def _end_of_period(self, name):
        frappe.db.set_value(
            "Membership",
            name,
            {
                "status": "Active",
                "cancellation_date": add_days(today(), -20),
                "cancellation_type": "End of Period",
                "renewal_date": add_days(today(), -1),
            },
        )

    def _expiry_job(self, name):
        self._end_of_period(name)
        _process_membership_status(name, getdate(today()))

    def _expiry_scheduler(self, name):
        self._end_of_period(name)
        real = frappe.get_all

        def only_this_one(doctype, *args, **kwargs):
            if doctype == "Membership" and kwargs.get("limit_page_length"):
                return [frappe._dict(name=name)]
            return real(doctype, *args, **kwargs)

        # Mock justified: keeps the site's other memberships out of the batch; the real code runs.
        with mock.patch.object(scheduler.frappe, "get_all", only_this_one):
            self.assertEqual(scheduler._process_expired_memberships_impl(), 1)

    def _messages_4864(self):
        return " ".join(str(m.get("message")) for m in frappe.get_message_log())

    def _assert_billed(self, membership):
        schedule = self._schedule()
        self.assertEqual((schedule.status, schedule.membership), ("Active", membership))
        self.assertEqual(
            schedule.membership_type, frappe.db.get_value("Membership", membership, "membership_type")
        )
        self.assertEqual(
            frappe.db.get_value("Member", self.member.name, "current_dues_schedule"), schedule.name
        )
        doc = frappe.get_doc(SCHEDULE, schedule.name)
        allowed, reason = doc.can_generate_invoice()
        self.assertTrue(allowed, reason)
        return schedule


ROUTES = ("_button", "_endpoint", "_expiry_job", "_expiry_scheduler")


class TestOldMembershipKeepsSchedule4864(_TwoMemberships4864):
    def _new_member(self):
        self.member = self._create_schedule_test_member("Old4864")

    def test_a_new_membership_takes_over_the_link_of_the_schedule(self):
        old, new = self._expired_and_active()
        self.assertNotEqual(old, new)
        self._assert_billed(new)

    def test_cancelling_the_old_membership_keeps_the_schedule(self):
        for route in ROUTES:
            for legacy_link in (False, True):
                with self.subTest(route=route, legacy_link=legacy_link):
                    self._new_member()
                    old, new = self._expired_and_active()
                    if legacy_link:
                        self._link_as_before(old)
                    before = self._schedule()

                    getattr(self, route)(old)

                    after = self._assert_billed(new)
                    self.assertEqual(after, {**before, "membership": new}, "nothing else changes")

    def test_the_schedule_goes_with_the_second_of_two_active_memberships(self):
        for route in ROUTES:
            for legacy_link in (False, True):
                for order in ((0, 1), (1, 0)):
                    with self.subTest(route=route, legacy_link=legacy_link, order=order):
                        self._new_member()
                        both = self._two_active()
                        if legacy_link:
                            self._link_as_before(both[0], membership_type=self._type_of(both[0]))
                        gone, left = both[order[0]], both[order[1]]

                        getattr(self, route)(gone)
                        self._assert_billed(left)

                        getattr(self, route)(left)
                        self.assertEqual(self._schedule().status, "Cancelled")
                        self.assertFalse(
                            frappe.db.get_value("Member", self.member.name, "current_dues_schedule")
                        )

    def test_the_remaining_membership_gets_its_next_invoice(self):
        for route in ("_button", "_endpoint"):
            for order in ((0, 1), (1, 0)):
                with self.subTest(route=route, order=order):
                    self._new_member()
                    both = self._two_active(second_period="Annual")
                    gone, left = both[order[0]], both[order[1]]

                    getattr(self, route)(gone)

                    invoice = frappe.get_doc(SCHEDULE, self._schedule().name).generate_invoice()
                    self.assertIsNotNone(invoice)
                    self.assertEqual(
                        (invoice.member, invoice.grand_total), (self.member.name, self._assert_schedule_follows(left))
                    )

    def _assert_schedule_follows(self, membership):
        schedule = self._schedule()
        self.assertEqual((schedule.status, schedule.membership), ("Active", membership))
        return schedule.dues_rate

    def _type_of(self, membership):
        return frappe.db.get_value("Membership", membership, "membership_type")

    def test_staff_read_what_happened_to_the_schedule(self):
        for route in ("_button", "_endpoint"):
            with self.subTest(route=route):
                self._new_member()
                old, new = self._expired_and_active()
                frappe.db.set_value(SCHEDULE, self._schedule().name, "dues_rate", 17.35)
                frappe.clear_messages()

                getattr(self, route)(old)

                message = self._messages_4864()
                for part in (self._schedule().name, new, "17.35", "Monthly", "different types"):
                    self.assertIn(part, message)

    def test_no_message_about_a_schedule_that_ends(self):
        only = self._membership()
        frappe.clear_messages()
        self._button(only)
        self.assertNotIn(self._schedule().name, self._messages_4864())

    def test_the_amount_stays_when_the_remaining_membership_has_another_type(self):
        """The newer one, of another type, is cancelled: the schedule follows the older one again."""
        first, second = self._two_active(second_period="Annual")
        name = self._schedule().name
        frappe.db.set_value(SCHEDULE, name, "dues_rate", 31)
        frappe.db.set_value("Member", self.member.name, "dues_rate", 31)
        before = self._schedule()
        self.assertEqual(before.membership_type, self._type_of(second), "precondition")

        self._button(second)

        after = self._assert_billed(first)
        self.assertEqual((after.dues_rate, after.billing_frequency), (31, before.billing_frequency))
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "dues_rate"), 31)

    def test_a_schedule_that_was_stopped_stays_stopped(self):
        """Dunning, a pause or a payment plan: kept as it is, not started again."""
        for status in ("Paused", "Grace Period", "Suspended", "Payment Plan Active"):
            with self.subTest(status=status):
                self._new_member()
                old, new = self._expired_and_active()
                self._link_as_before(old, status=status)

                self._endpoint(old)

                schedule = self._schedule()
                self.assertEqual((schedule.status, schedule.membership), (status, new))

                self._endpoint(new)
                self.assertEqual(self._schedule().status, "Cancelled")

    def test_a_pending_membership_keeps_the_schedule(self):
        """Every submitted membership that is not Cancelled or Expired is live."""
        old, new = self._expired_and_active()
        self._link_as_before(old)
        frappe.db.set_value("Membership", new, "status", "Pending")
        self._endpoint(old)
        schedule = self._schedule()
        self.assertEqual((schedule.status, schedule.membership), ("Active", new))

    def test_a_membership_that_is_not_live_does_not_keep_the_schedule(self):
        """Control: a draft, an expired one, a cancelled one, and a live one of somebody else."""
        for values in (
            {"docstatus": 0, "status": "Draft"},
            {"docstatus": 1, "status": "Expired"},
            {"docstatus": 1, "status": "Cancelled"},
            {"docstatus": 2, "status": "Active"},
            {"member": self._create_schedule_test_member("Bystander4864").name},
        ):
            with self.subTest(values=values):
                self._new_member()
                old, other = self._expired_and_active()
                self._link_as_before(old)
                frappe.db.set_value("Membership", other, values)

                self._endpoint(old)

                self.assertEqual(self._schedule().status, "Cancelled")

    def test_the_schedule_of_the_old_membership_ends_if_the_live_one_has_its_own(self):
        """PROBE SHORTCUT: no flow here makes two; an old amendment could."""
        old, new = self._expired_and_active()
        own = self._schedule().name
        extra = frappe.copy_doc(frappe.get_doc(SCHEDULE, own))
        extra.update({"schedule_name": f"Extra {frappe.generate_hash(length=6)}", "membership": old})
        extra.flags.from_amendment = True
        extra.insert()

        self._button(old)

        self.assertEqual({s.name: s.status for s in self._schedules()}, {own: "Active", extra.name: "Cancelled"})

    def test_deleting_the_cancelled_old_membership_keeps_the_schedule(self):
        old, new = self._expired_and_active()
        self._link_as_before(old)
        self._button(old)
        frappe.delete_doc("Membership", old)
        self._assert_billed(new)

    def test_a_rejoin_after_both_ended_reuses_the_schedule(self):
        first, second = self._two_active()
        self._endpoint(second)
        self._endpoint(first)
        name = self._schedule().name

        # The same type: for another one staff decide about the dues first (#4908)
        third = self._membership(0, membership_type=self._type_of(first))

        self.assertEqual(self._schedule().name, name)
        self.assertEqual((self._schedule().status, self._schedule().membership), ("Active", third))

    def test_an_approval_takes_over_the_link(self):
        """Approval submits without the schedule step and finds the schedule itself; an import does the same."""
        for from_application in (True, False):
            with self.subTest(from_application=from_application):
                self._new_member()
                old, new = self._expired_and_active()
                self._link_as_before(old)
                membership = frappe.get_doc("Membership", new)

                get_membership_creation_service()._ensure_dues_schedule_exists(
                    frappe.get_doc("Member", self.member.name),
                    membership,
                    frappe.get_doc("Membership Type", membership.membership_type),
                    from_application=from_application,
                )

                self._assert_billed(new)

    def _with_lifetime(self):
        """(ordinary, Lifetime): both active; the schedule belongs to the ordinary one (#4450)."""
        ordinary = self._membership(-60)
        # PROBE SHORTCUT: the periods may not overlap.
        frappe.db.set_value("Membership", ordinary, "renewal_date", add_days(today(), -40))
        lifetime_type = self.create_test_membership_type(billing_period="Lifetime").name
        frappe.flags.allow_multiple_memberships = True
        try:
            lifetime = self.create_test_membership(member=self.member.name, membership_type=lifetime_type)
            lifetime.submit()
        finally:
            frappe.flags.allow_multiple_memberships = False
        frappe.db.set_value("Membership", ordinary, "renewal_date", add_days(today(), 200))
        self._assert_schedule_follows(ordinary)
        return ordinary, lifetime.name

    def test_a_lifetime_membership_does_not_keep_the_schedule(self):
        """It is paid once: the schedule of the other membership would bill it every period."""
        for route in ROUTES:
            with self.subTest(route=route):
                self._new_member()
                ordinary, lifetime = self._with_lifetime()
                frappe.clear_messages()

                getattr(self, route)(ordinary)

                self.assertEqual(self._schedule().status, "Cancelled")
                self.assertNotIn(self._schedule().name, self._messages_4864())
                self.assertEqual(frappe.db.get_value("Membership", lifetime, "status"), "Active")

    def test_cancelling_the_lifetime_membership_keeps_the_schedule_of_the_other_one(self):
        ordinary, lifetime = self._with_lifetime()
        before = self._schedule()
        self._button(lifetime)
        self.assertEqual(self._schedule(), before)

    def test_an_old_schedule_of_a_lifetime_membership_is_left_alone(self):
        """PROBE SHORTCUT: made before #4450; nothing makes one now."""
        ordinary, lifetime = self._with_lifetime()
        name = self._link_as_before(lifetime, membership_type=self._type_of(lifetime))
        self._button(ordinary)
        self.assertEqual((self._schedule().name, self._schedule().status), (name, "Active"))

    def _with_an_unfit_type(self, fault):
        """Two active memberships; the type of the first cannot take the schedule of the second over."""
        first, second = self._two_active(second_period="Annual")
        template = frappe.db.get_value("Membership Type", self._type_of(first), "dues_schedule_template")
        if fault == "free":
            frappe.db.set_value(SCHEDULE, template, {"suggested_amount": 0, "dues_rate": 0, "minimum_amount": 0})
        else:  # the member pays less than this type allows
            frappe.db.set_value("Membership Type", self._type_of(first), "minimum_amount", 90)
            frappe.db.set_value(
                SCHEDULE, template, {"minimum_amount": 90, "suggested_amount": 90, "dues_rate": 90}
            )
        return first, second

    def test_a_schedule_that_cannot_follow_is_stopped_and_the_membership_ends(self):
        """A free type, or one with a higher minimum: a fault of the other membership stops nothing."""
        for fault in ("free", "minimum"):
            for route in ROUTES:
                with self.subTest(fault=fault, route=route):
                    self._new_member()
                    first, second = self._with_an_unfit_type(fault)
                    before = self._schedule()
                    frappe.clear_messages()

                    getattr(self, route)(second)

                    status = frappe.db.get_value("Membership", second, "status")
                    self.assertIn(status, ("Cancelled", "Expired"))
                    self.assertEqual(self._schedule(), {**before, "status": "Paused"}, "nothing else changes")
                    self.assertFalse(frappe.get_doc(SCHEDULE, before.name).can_generate_invoice()[0])
                    comment = frappe.db.get_value(
                        "Comment", {"reference_name": before.name, "comment_type": "Comment"}, "content"
                    )
                    for text in (self._messages_4864(), comment):
                        self.assertIn(first, text)
                        self.assertIn("set the status to Active", text)
                    reason = "no suggested amount" if fault == "free" else "cannot be less than"
                    self.assertEqual(self._messages_4864().count(reason), 1, "the refusal is not shown on its own")

                    getattr(self, route)(first)
                    self.assertEqual(self._schedule().status, "Cancelled")

    def test_staff_can_do_what_the_message_says(self):
        first, second = self._with_an_unfit_type("minimum")
        self._button(second)
        schedule = frappe.get_doc(SCHEDULE, self._schedule().name)
        schedule.update(
            {"membership": first, "membership_type": self._type_of(first), "dues_rate": 95, "status": "Active"}
        )
        schedule.save()
        self.assertEqual(self._assert_billed(first).dues_rate, 95)

    def test_a_dunned_schedule_that_cannot_follow_keeps_its_status(self):
        _first, second = self._with_an_unfit_type("free")
        frappe.db.set_value(SCHEDULE, self._schedule().name, "status", "Suspended")
        self._button(second)
        self.assertEqual(self._schedule().status, "Suspended")

    def test_a_takeover_that_is_refused_moves_nothing(self):
        """On submit: the link does not go ahead of the type."""
        old = self._membership(-60)
        frappe.db.set_value("Membership", old, "status", "Expired")
        before = self._schedule()
        real = membership_module._follow_membership_type

        def refuse(schedule, membership_type):
            real(schedule, membership_type)
            raise frappe.ValidationError("refused after the save")

        # Mock justified: the real code runs; only the refusal comes at the worst moment.
        with mock.patch.object(membership_module, "_follow_membership_type", refuse):
            self.expectErrorLog("Dues Schedule Update")
            self._membership()

        self.assertEqual(self._schedule(), before)

    def test_the_schedule_goes_to_the_newest_active_membership(self):
        """Several remain: an Active one goes before a Pending one, then the newest."""
        for pending_newest in (False, True):
            with self.subTest(pending_newest=pending_newest):
                self._new_member()
                names = [self._membership(-90)]
                for offset in (-60, -30, 0):
                    frappe.db.set_value("Membership", names[-1], "renewal_date", add_days(today(), offset - 1))
                    names.append(self._membership(offset, second=True))
                if pending_newest:
                    frappe.db.set_value("Membership", names[2], "status", "Pending")
                self._link_as_before(names[3])

                self._endpoint(names[3])

                self.assertEqual(self._schedule().membership, names[1] if pending_newest else names[2])

    def test_no_warning_about_types_that_are_the_same(self):
        first, second = self._two_active()
        frappe.db.set_value("Membership", first, "membership_type", self._type_of(second))
        frappe.clear_messages()
        self._button(second)
        self.assertIn("was not cancelled", self._messages_4864())
        self.assertNotIn("different types", self._messages_4864())

    def test_a_lock_error_while_handing_over_reaches_the_caller(self):
        for code, error in ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError)):
            with self.subTest(code=code, step="cancel"):
                self._new_member()
                old, _new = self._expired_and_active()
                self._link_as_before(old)
                with driver_fault(code, match="UPDATE `tabMembership Dues Schedule`") as fired:
                    with self.assertRaises(error):
                        self._endpoint(old)
                self.assertTrue(fired)
            with self.subTest(code=code, step="submit"):
                self._new_member()
                old = self._membership(-60)
                frappe.db.set_value("Membership", old, "status", "Expired")
                with driver_fault(code, match="UPDATE `tabMembership Dues Schedule`", frames={"on_submit"}) as fired:
                    with self.assertRaises(error):
                        self._membership()
                self.assertTrue(fired)


class TestNoLiveScheduleAfterLeaving4864(_TwoMemberships4864):
    """A schedule that dunning, a pause or a payment plan stopped can start again: it must go as well."""

    STATUSES = ("Active", "Paused", "Grace Period", "Suspended", "Payment Plan Active")

    def _member_with(self, status):
        self.member = self._create_schedule_test_member("Left4864")
        old, _new = self._expired_and_active()
        self._link_as_before(old, status=status)

    def test_the_termination_step_cancels_every_live_schedule(self):
        for status in self.STATUSES:
            with self.subTest(status=status):
                self._member_with(status)
                results = TerminationResults()
                request = frappe._dict(name="TERM-4864", termination_date=today())

                CancelDuesSchedulesOperation(self.member.name, request).execute(results)

                self.assertEqual(self._schedule().status, "Cancelled")
                self.assertEqual((results.dues_schedules_cancelled, results.errors), (1, []))

    def test_a_test_schedule_is_left_alone(self):
        """Control: it bills nobody and is not a live one (#4015)."""
        self._member_with("Test")
        CancelDuesSchedulesOperation(self.member.name, frappe._dict(name="TERM-4864")).execute(TerminationResults())
        self.assertEqual(self._schedule().status, "Test")

    def test_the_termination_endpoint_cancels_every_live_schedule(self):
        for status in self.STATUSES:
            with self.subTest(status=status):
                self._member_with(status)

                result = execute_safe_termination(self.member.name, "Voluntary", today())

                self.assertTrue(result["success"], result)
                self.assertEqual(self._schedule().status, "Cancelled")


class TestTwoSessions4864(_TwoMemberships4864):
    """Real sessions with real commits. One of the two may be refused (a lock error, a changed document) and
    is then done again; at no moment may a live membership be left without a schedule, or the reverse.
    `innodb_snapshot_isolation` OFF is MariaDB 10.6 (CI), ON is the default since 11.6."""

    REFUSALS = (frappe.QueryDeadlockError, frappe.QueryTimeoutError, frappe.ValidationError)

    def setUp(self):
        super().setUp()
        self.members = []

    def tearDown(self):
        self._cleanup_committed_4864()
        super().tearDown()

    def _cleanup_committed_4864(self):
        frappe.db.rollback()
        for member in self.members:
            for name in frappe.get_all(SCHEDULE, {"member": member}, pluck="name"):
                frappe.db.set_value("Member", member, "current_dues_schedule", None)
                frappe.delete_doc("Membership Dues Schedule", name, force=True, ignore_permissions=True)
            frappe.db.set_value("Member", member, "current_membership_plan", None)
            for name in frappe.get_all("Membership", {"member": member}, pluck="name"):
                frappe.db.set_value("Membership", name, "docstatus", 2, update_modified=False)
                frappe.delete_doc("Membership", name, force=True, ignore_permissions=True)
        frappe.db.commit()

    def _create_committed_4864(self, make):
        """The other sessions only see what is committed."""
        result = make()
        frappe.db.commit()
        return result

    def _each_mode(self):
        known = frappe.db.sql("SHOW SESSION VARIABLES LIKE 'innodb_snapshot_isolation'")
        return ("OFF", "ON") if known else (None,)

    def _race_member(self):
        self.member = self._create_schedule_test_member("Race4864")
        self.members.append(self.member.name)

    def _old_and_draft(self):
        """The old membership is Expired and submitted, the new one still a draft."""
        self._race_member()
        old = self._membership(-60)
        frappe.db.set_value("Membership", old, "status", "Expired")
        draft = self.create_test_membership(
            member=self.member.name, membership_type=frappe.db.get_value("Membership", old, "membership_type")
        )
        return old, draft.name

    def _submit(self, name):
        frappe.get_doc("Membership", name).submit()

    def _run_paused(self, first, second, mode, owner, method):
        """`first` pauses after `owner.method`, before its commit; `second`, with a snapshot of before, runs until it is
        done or has waited for two seconds; then `first` goes on."""
        paused, resume, ready = threading.Event(), threading.Event(), threading.Event()
        real = getattr(owner, method)

        def pausing(*args, **kwargs):
            result = real(*args, **kwargs)
            if threading.current_thread() is a and not paused.is_set():
                paused.set()
                resume.wait(WAIT)
            return result

        def run_first(_session):
            ready.wait(WAIT)
            first()

        def run_second(_session):
            frappe.db.get_value("Member", self.member.name, "docstatus")  # fixes the snapshot
            ready.set()
            paused.wait(WAIT)
            second()

        a = _Session4630(frappe.local.site, run_first, mode)
        b = _Session4630(frappe.local.site, run_second, mode)
        # Mock justified: call-through spy that only pauses one session; the real code runs.
        with mock.patch.object(owner, method, pausing):
            b.start()
            a.start()
            self.assertTrue(paused.wait(WAIT), repr(a.error))
            b.join(2)
            resume.set()
            self._join_sessions_4864(a, b)
        return a, b

    def _run_stale(self, first, second, mode):
        """`first` runs and commits after `second` fixed its snapshot."""
        ready, done = threading.Event(), threading.Event()

        def run_second(_session):
            frappe.db.get_value("Member", self.member.name, "docstatus")
            ready.set()
            done.wait(WAIT)
            second()

        a = _Session4630(frappe.local.site, lambda _s: first(), mode)
        b = _Session4630(frappe.local.site, run_second, mode)
        b.start()
        self.assertTrue(ready.wait(WAIT), repr(b.error))
        a.start()
        self._join_sessions_4864(a)
        done.set()
        self._join_sessions_4864(b)
        return a, b

    def _join_sessions_4864(self, *sessions):
        for session in sessions:
            session.join(WAIT)
            self.assertFalse(session.is_alive(), "a session hangs")

    def _assert_consistent(self):
        frappe.db.rollback()  # a fresh snapshot
        live = frappe.get_all(
            "Membership", {"member": self.member.name, "docstatus": 1, "status": "Active"}, pluck="name"
        )
        schedules = [s.membership for s in self._schedules() if s.status == "Active"]
        self.assertEqual(len(schedules), min(len(live), 1), (live, self._schedules()))
        self.assertLessEqual(set(schedules), set(live))

    def _finish(self, *steps):
        """What was refused is done again."""
        for session, step in steps:
            if session.error:
                self.assertIsInstance(session.error, self.REFUSALS, repr(session.error))
                self._assert_consistent()
                self._create_committed_4864(step)
        self._assert_consistent()

    def _cancel_and_submit(self, race):
        for mode in self._each_mode():
            for route in ("_button", "_endpoint"):
                for submit_first in (True, False):
                    with self.subTest(mode=mode, route=route, submit_first=submit_first):
                        old, draft = self._create_committed_4864(self._old_and_draft)

                        def cancelling(old=old, route=route):
                            getattr(self, route)(old)

                        def submitting(draft=draft):
                            self._submit(draft)

                        steps = (submitting, cancelling) if submit_first else (cancelling, submitting)
                        sessions = race(steps, mode, submit_first)
                        self.assertFalse(all(s.error for s in sessions), [s.error for s in sessions])
                        self._finish(*zip(sessions, steps, strict=True))
                        self._assert_billed(draft)

    def _three_neighbours(self):
        """Three members next to each other in the indexes on `member`, one membership and schedule each."""
        rows = []
        for _i in range(3):
            self._race_member()
            membership = self._membership()
            rows.append((self.member.name, membership, self._schedule().name))
        self.assertEqual(rows, sorted(rows), "fixture: the middle one has a neighbour on both sides")
        return rows

    def _second_connection(self):
        conf = frappe.conf
        return frappe.database.get_db(
            socket=conf.db_socket,
            host=conf.db_host,
            port=conf.db_port,
            user=conf.db_user or conf.db_name,
            password=conf.db_password,
            cur_db_name=conf.db_name,
        )

    def _hold_rows(self, rows):
        """A second session that holds the membership and the schedule of these members."""
        other = self._second_connection()
        for _member, membership, schedule in rows:
            other.sql("select name from `tabMembership` where name = %s for update", membership)
            other.sql("select name from `tabMembership Dues Schedule` where name = %s for update", schedule)
        return other

    def test_leaving_does_not_wait_for_the_rows_of_other_members(self):
        """A locking read that runs through an index backwards, or over a range, also locks a neighbour's row:
        the expiry job then fails on the wrong membership."""
        waits = frappe.db.sql("SELECT @@session.innodb_lock_wait_timeout")[0][0]
        self.addCleanup(frappe.db.sql, f"SET SESSION innodb_lock_wait_timeout = {waits}")
        for route in ("_button", "_endpoint", "_expiry_scheduler"):
            with self.subTest(route=route):
                before, own, after = self._create_committed_4864(self._three_neighbours)
                self.member = frappe.get_doc("Member", own[0])
                other = self._hold_rows((before, after))
                try:
                    frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 3")
                    getattr(self, route)(own[1])
                    self.assertEqual(self._schedule().status, "Cancelled")
                finally:
                    frappe.db.rollback()
                    other.rollback()
                    other.close()

    def test_every_lock_on_a_membership_or_schedule_is_by_name_or_over_the_member_index(self):
        """Which rows another locking read takes depends on its plan, and so on the indexes of the site and
        the number of rows: the test above can pass on one database and fail on another."""
        tables = ("`tabMembership`", "`tabMembership Dues Schedule`")
        for route in ("_button", "_endpoint", "_expiry_scheduler"):
            with self.subTest(route=route):
                _before, own, _after = self._create_committed_4864(self._three_neighbours)
                self.member = frappe.get_doc("Member", own[0])
                locking = []
                real = frappe.db.sql

                def recording(query, *args, **kwargs):
                    result = real(query, *args, **kwargs)
                    text = str(frappe.db.last_query)
                    if "FOR UPDATE" in text and any(f"FROM {table}" in text for table in tables):
                        locking.append(text)
                    return result

                # Mock justified: call-through, it only records what the database was asked.
                with mock.patch.object(frappe.db, "sql", recording):
                    getattr(self, route)(own[1])
                frappe.db.rollback()
                self.assertTrue(locking)
                by_name = re.compile(r"WHERE `name` ?= ?'[^']+'( LIMIT 1)? FOR UPDATE$")
                self.assertEqual(
                    [q for q in locking if not (by_name.search(q) or "FORCE INDEX (`member_index`)" in q)], []
                )

    def test_no_schedule_can_be_added_while_a_member_without_one_is_locked(self):
        self._create_committed_4864(self._race_member)
        other = self._second_connection()
        try:
            self.assertEqual(
                membership_module._lock_rows_of_member(SCHEDULE, self.member.name, ["name"]), []
            )
            other.sql("SET SESSION innodb_lock_wait_timeout = 1")
            with self.assertRaises(frappe.QueryTimeoutError):
                other.sql(
                    f"INSERT INTO `tab{SCHEDULE}` (name, member, is_template) VALUES ('_gap 4864', %s, 0)",
                    self.member.name,
                )
        finally:
            frappe.db.rollback()
            other.rollback()
            other.close()

    def test_a_membership_added_after_the_cancellation_took_its_snapshot_is_not_overlooked(self):
        for mode in self._each_mode():
            with self.subTest(mode=mode):
                self._race_member()
                old = self._create_committed_4864(self._membership)

                def add(old=old):
                    frappe.flags.allow_multiple_memberships = True
                    other = frappe.copy_doc(frappe.get_doc("Membership", old))
                    other.start_date = add_days(today(), -2000)  # does not overlap the live one
                    other.renewal_date = None
                    other.insert()

                def cancelling(old=old):
                    self._button(old)

                added, cancelled = self._run_stale(add, cancelling, mode)

                self.assertIsNone(added.error)
                self.assertIsInstance(cancelled.error, self.REFUSALS, repr(cancelled.error))
                frappe.db.rollback()  # a fresh snapshot
                self._create_committed_4864(cancelling)
                self.assertEqual([s.status for s in self._schedules()], ["Cancelled"])

    def test_an_old_one_is_cancelled_while_a_new_one_is_submitted(self):
        submitted = (Membership, "create_or_update_dues_schedule")
        cancelled = (membership_module, "_cancel_linked_dues_schedule")
        self._cancel_and_submit(
            lambda steps, mode, submit_first: self._run_paused(
                *steps, mode, *(submitted if submit_first else cancelled)
            )
        )

    def test_one_of_the_two_works_from_an_old_snapshot(self):
        self._cancel_and_submit(lambda steps, mode, _submit_first: self._run_stale(*steps, mode))

    def test_an_approval_from_an_old_snapshot_is_refused(self):
        """Approval submits without the schedule step and takes the schedule over by itself."""
        for mode in self._each_mode():
            with self.subTest(mode=mode):
                old, draft = self._create_committed_4864(self._old_and_draft)

                def approve(draft=draft):
                    membership = frappe.get_doc("Membership", draft)
                    membership.flags.skip_dues_schedule_creation = True
                    membership.submit()
                    get_membership_creation_service()._ensure_dues_schedule_exists(
                        frappe.get_doc("Member", self.member.name),
                        membership,
                        frappe.get_doc("Membership Type", membership.membership_type),
                    )

                cancelled, approved = self._run_stale(lambda old=old: self._button(old), approve, mode)

                self.assertIsNone(cancelled.error)
                self.assertIsInstance(approved.error, self.REFUSALS)
                self._assert_consistent()

    def test_two_active_memberships_cancelled_at_once_leave_no_schedule(self):
        for mode in self._each_mode():
            for route in ("_button", "_endpoint"):
                with self.subTest(mode=mode, route=route):
                    self._race_member()
                    both = self._create_committed_4864(self._two_active)
                    steps = [lambda name=name, route=route: getattr(self, route)(name) for name in both]

                    self._finish(*zip(self._run_stale(*steps, mode), steps, strict=True))

                    self.assertEqual(self._schedule().status, "Cancelled")

    def test_two_people_who_cancel_both_memberships_do_not_deadlock(self):
        """The second waits for the first, also when the first has just locked its own membership."""
        moments = (
            ("_button", Membership, "before_cancel"),
            ("_button", membership_module, "_cancel_linked_dues_schedule"),
            ("_endpoint", membership_module, "_cancel_linked_dues_schedule"),
        )
        for mode in self._each_mode():
            for (route, owner, method), order in product(moments, (1, -1)):
                with self.subTest(mode=mode, route=route, method=method, order=order):
                    self._race_member()
                    both = self._create_committed_4864(self._two_active)
                    both = both[::order]
                    steps = [lambda name=name, route=route: getattr(self, route)(name) for name in both]

                    a, b = self._run_paused(*steps, mode, owner, method)

                    self.assertIsNone(a.error)
                    if mode == "ON":  # it waited and then finds its snapshot out of date: 1020, no deadlock
                        self.assertIn("1020", str(b.error))
                    else:
                        self.assertIsNone(b.error)
                    self._finish((a, steps[0]), (b, steps[1]))
                    self.assertEqual(self._schedule().status, "Cancelled")

    def _replace_schedule(self):
        """What an amendment does: the schedule is Cancelled and another one takes its place."""
        old = frappe.get_doc(SCHEDULE, self._schedule().name)
        replacement = frappe.copy_doc(old)
        replacement.schedule_name = f"Replacement {frappe.generate_hash(length=6)}"
        replacement.flags.from_amendment = True
        old.db_set("status", "Cancelled")
        replacement.insert()

    def test_a_schedule_that_was_replaced_after_the_cancellation_took_its_snapshot(self):
        """It is seen, or refused and done again; the new schedule ends only with the last live membership."""
        for mode in self._each_mode():
            for route in ("_button", "_endpoint"):
                for memberships, left in ((self._membership, []), (self._expired_and_active, ["Active"])):
                    with self.subTest(mode=mode, route=route, left=left):
                        self._race_member()
                        made = self._create_committed_4864(memberships)
                        old = made if isinstance(made, str) else made[0]

                        def cancelling(old=old, route=route):
                            getattr(self, route)(old)

                        replaced, cancelled = self._run_stale(self._replace_schedule, cancelling, mode)

                        self.assertIsNone(replaced.error)
                        frappe.db.rollback()  # a fresh snapshot
                        # ON: 1020. OFF: the last locking read sees a schedule the snapshot did not have.
                        self.assertIsInstance(cancelled.error, self.REFUSALS, repr(cancelled.error))
                        self._create_committed_4864(cancelling)
                        self.assertEqual([s.status for s in self._schedules() if s.status != "Cancelled"], left)


class TestMemberIndexStays4864(VereningingenTestCase):
    def _create_schema_as_a_custom_field_does(self, doctype):
        """What Frappe does after a Custom Field is added. A schema change commits; nothing was made before it."""
        frappe.db.updatedb(doctype)

    def test_a_schema_sync_as_after_a_custom_field_keeps_the_index_that_the_locks_force(self):
        """Frappe drops a single-column index that the field does not ask for; a later migrate does not remake it."""
        from verenigingen.verenigingen.doctype.membership import membership
        from verenigingen.verenigingen.doctype.membership_dues_schedule import membership_dues_schedule

        for module, doctype in ((membership, "Membership"), (membership_dues_schedule, SCHEDULE)):
            with self.subTest(doctype=doctype):
                self.addCleanup(module.on_doctype_update)
                module.on_doctype_update()

                self._create_schema_as_a_custom_field_does(doctype)

                self.assertTrue(frappe.db.has_index(f"tab{doctype}", "member_index"))
