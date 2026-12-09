"""One "member has a live schedule" predicate for the schedule creators (#4015, slice A).

A member in Grace Period / Suspended / Paused / Payment Plan Active still has a schedule that
defines how they are billed; the daily auto-creator and the uniqueness validator used to test
``status = 'Active'`` only, so a second Active schedule was created next to it.

Real flows used: Grace Period and Suspended are reached through the SEPA return dunning path
(``process_individual_return``), Paused through ``DuesScheduleLifecycleService.pause_schedule``,
Cancelled through ``cancel_schedule``; the creator is the real
``auto_create_missing_dues_schedules_enhanced``; Payment Plan Active through a real Payment Plan
and ``activate_plan()``. No field is written directly to reach a state.
"""

import frappe
from frappe.utils import today

from verenigingen.services.billing.dues_schedule_auto_creator import (
    auto_create_missing_dues_schedules_enhanced,
    get_members_without_dues_schedules,
)
from verenigingen.services.billing.dues_schedule_lifecycle_service import DuesScheduleLifecycleService
from verenigingen.tests.payment.test_sepa_reconciliation import ReconBase
from verenigingen.tests.sepa import test_sepa_return_dunning_3347 as dunning_3347

_Dunning = dunning_3347.TestSepaReturnDunning3347


class TestLiveSchedulePredicate4015(ReconBase):
    # Borrow the real dunning builders by assignment instead of subclassing the dunning test
    # class: a subclass would re-run all of its (slow) tests here, and a def would clone them.
    _collect = _Dunning._collect
    _return = _Dunning._return
    _fail_once = _Dunning._fail_once
    _schedule = _Dunning._schedule
    _settings = _Dunning._settings

    def setUp(self):
        super().setUp()
        self.it = self._make_member_with_invoice(first_name="Live4015", grand_total=31.0)
        self.member_id = frappe.db.get_value("Member", self.it["member"].name, "member_id")
        self.schedule = self.sepa.create_test_membership_dues_schedule(member=self.it["member"].name).name
        self._amount = 31.0

    def _live_schedules(self):
        return frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": self.it["member"].name, "is_template": 0},
            fields=["name", "status"],
        )

    def _run_daily_creator(self):
        return auto_create_missing_dues_schedules_enhanced(preview_mode=False, send_emails=False)

    def _created_for_member(self, result):
        return [c for c in result["created_schedules"] if c["member"] == self.it["member"].name]

    def _assert_member_untouched(self, expected_status, real_run=False):
        """``real_run=False`` previews: same candidate query, without inserting a schedule for
        every other member on the site (a real run takes ~1 min here)."""
        if real_run:
            result = self._run_daily_creator()
        else:
            result = auto_create_missing_dues_schedules_enhanced(preview_mode=True, send_emails=False)
        self.assertEqual(self._created_for_member(result), [], msg=result)
        rows = self._live_schedules()
        self.assertEqual(
            [(r.name, r.status) for r in rows], [(self.schedule, expected_status)], msg=rows
        )
        self.assertNotIn(
            self.it["member"].name,
            [m.member_name for m in get_members_without_dues_schedules()],
        )

    # ---- the member HAS a schedule in a non-Active live state: no second one ----

    def test_grace_period_member_gets_no_second_schedule(self):
        self._settings(auto_apply=1, days=12)
        self._fail_once()
        self.assertEqual(self._schedule().status, "Grace Period")
        self._assert_member_untouched("Grace Period", real_run=True)

    def test_suspended_member_gets_no_second_schedule(self):
        self._settings(auto_apply=1)
        for _ in range(3):
            self._fail_once()
        self.assertEqual(self._schedule().status, "Suspended")
        self._assert_member_untouched("Suspended")

    def test_paused_member_gets_no_second_schedule(self):
        schedule = frappe.get_doc("Membership Dues Schedule", self.schedule)
        DuesScheduleLifecycleService().pause_schedule(schedule, reason="4015")
        self._assert_member_untouched("Paused")

    def test_payment_plan_active_member_gets_no_second_schedule(self):
        plan = frappe.new_doc("Payment Plan")
        plan.member = self.it["member"].name
        plan.membership_dues_schedule = self.schedule
        plan.plan_type = "Equal Installments"
        plan.total_amount = 90.0
        plan.number_of_installments = 3
        plan.frequency = "Monthly"
        plan.start_date = today()
        plan.status = "Draft"
        plan.reason = "4015"
        plan.payment_method = "Bank Transfer"
        plan.insert()
        self.assertTrue(plan.activate_plan())
        self.assertEqual(self._schedule().status, "Payment Plan Active")
        self._assert_member_untouched("Payment Plan Active", real_run=True)

    # ---- Membership submit: the member's live schedule is updated in place ----

    def test_membership_type_change_updates_a_suspended_schedule_in_place(self):
        """create_or_update_dues_schedule() (what Membership submit calls) finds the Suspended
        schedule and updates it. Without the live lookup it finds nothing, tries to create a
        second schedule, the validator refuses, and the retry service absorbs the failure: still
        one row, so the row count alone proves nothing. The Error Log is what discriminates."""
        self._settings(auto_apply=1)
        for _ in range(3):
            self._fail_once()
        before = frappe.db.get_value(
            "Membership Dues Schedule", self.schedule, ["status", "membership_type", "next_invoice_date"],
            as_dict=True,
        )
        self.assertEqual(before.status, "Suspended")
        other_type = self.factory.create_test_membership_type(amount=40.0)
        membership = frappe.get_doc("Membership", self.it["membership"].name)
        self.assertNotEqual(other_type.name, before.membership_type)
        membership.membership_type = other_type.name

        with self.assertNoErrorLog():
            membership.create_or_update_dues_schedule()

        rows = self._live_schedules()
        self.assertEqual([(r.name, r.status) for r in rows], [(self.schedule, "Suspended")], msg=rows)
        after = frappe.db.get_value(
            "Membership Dues Schedule", self.schedule, ["membership_type", "next_invoice_date"], as_dict=True
        )
        self.assertEqual(after.membership_type, other_type.name)
        self.assertEqual(after.next_invoice_date, before.next_invoice_date)

    # ---- controls: a real row for the wrong behaviour (over-exclusion) to find ----

    def test_control_member_with_no_schedule_still_gets_one(self):
        frappe.db.delete("Membership Dues Schedule", {"name": self.schedule})
        result = self._run_daily_creator()
        created = self._created_for_member(result)
        self.assertEqual(len(created), 1, msg=result)
        self.assertEqual([r.status for r in self._live_schedules()], ["Active"])

    def test_control_member_with_only_a_cancelled_schedule_still_gets_one(self):
        schedule = frappe.get_doc("Membership Dues Schedule", self.schedule)
        DuesScheduleLifecycleService().cancel_schedule(schedule, reason="4015 control")
        self.assertEqual(self._schedule().status, "Cancelled")
        result = self._run_daily_creator()
        self.assertEqual(len(self._created_for_member(result)), 1, msg=result)
        self.assertEqual(sorted(r.status for r in self._live_schedules()), ["Active", "Cancelled"])

    # ---- the validator: a second live schedule is refused for every live state ----

    def _new_active_schedule(self):
        doc = frappe.copy_doc(frappe.get_doc("Membership Dues Schedule", self.schedule))
        doc.schedule_name = f"TEST-4015-{frappe.generate_hash(length=8)}"
        doc.status = "Active"
        return doc

    def test_validator_refuses_second_active_next_to_grace_period(self):
        self._settings(auto_apply=1, days=12)
        self._fail_once()
        with self.assertRaises(frappe.ValidationError):
            self._new_active_schedule().insert()

    def test_validator_refuses_second_active_next_to_paused(self):
        """Red on develop: its validator looked for an ACTIVE sibling only, so a new Active row
        was accepted next to a Paused one."""
        schedule = frappe.get_doc("Membership Dues Schedule", self.schedule)
        DuesScheduleLifecycleService().pause_schedule(schedule, reason="4015")
        with self.assertRaises(frappe.ValidationError) as ctx:
            self._new_active_schedule().insert()
        # Cited by the #2507 test in test_amendment_keeps_billing_frequency: the pair it builds
        # needs flags.from_amendment because this refusal is what a plain insert gets.
        self.assertIn("already has a live dues schedule", str(ctx.exception))

    def test_validator_allows_a_cancelled_row_beside_a_live_row(self):
        other = self._new_active_schedule()
        other.flags.from_amendment = True
        other.insert()
        row = frappe.get_doc("Membership Dues Schedule", self.schedule)
        DuesScheduleLifecycleService().cancel_schedule(row, reason="4015 control")
        self.assertEqual(self._schedule().status, "Cancelled")

    def test_validator_allows_a_new_active_when_only_cancelled_exists(self):
        schedule = frappe.get_doc("Membership Dues Schedule", self.schedule)
        DuesScheduleLifecycleService().cancel_schedule(schedule, reason="4015 control")
        self._new_active_schedule().insert()

    # ---- the predicate itself ----

    def test_live_statuses_exclude_cancelled_and_test(self):
        """A PIN of the status set, not behaviour: the behavioural tests above fail if a status
        is wrongly added or dropped; this one names the intended set."""
        from verenigingen.services.billing.dues_schedule_lifecycle_service import LIVE_SCHEDULE_STATUSES

        self.assertEqual(
            set(LIVE_SCHEDULE_STATUSES),
            {"Active", "Paused", "Grace Period", "Suspended", "Payment Plan Active"},
        )


# Not a module-level TestCase: the loader would collect it and run all of its tests.
del _Dunning
