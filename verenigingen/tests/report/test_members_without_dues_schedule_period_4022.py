"""
#4022: the Members Without Dues Schedule "create schedule" action copied
Membership Type.billing_period straight into the schedule's billing_frequency.

Maintainer ruling (2026-12-17, on the issue thread):
  * Lifetime membership type -> NO dues schedule is created and the result
    says which member was skipped and why.
  * Biannual -> the schedule's "Semi-Annual" frequency.

Everything runs through the real whitelisted action ``fix_member_schedule_issues``
against real rows. The default Membership Type is real too: creating a type with
``default_for_new_members=1`` makes it the exclusive default (server-enforced).
"""

import frappe

from verenigingen.services.billing.billing_period_calculator import BILLING_PERIOD_TO_FREQUENCY
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.report.members_without_dues_schedule import (
    members_without_dues_schedule as report,
)


class TestCreateScheduleBillingPeriod4022(VereningingenTestCase):
    def _bare_active_member(self):
        member = self.create_test_member(
            first_name="Per",
            last_name=f"Iod{frappe.generate_hash(length=4)}",
            email=f"period.{frappe.generate_hash(length=6)}@test.invalid",
            status="Active",
            auto_create_customer=True,
        )
        member.reload()
        self.assertTrue(member.customer, "the action refuses a member without a customer")
        return member

    def _membership_without_schedule(self, member, membership_type):
        """Submit an Active membership for ``member`` WITHOUT its auto-created schedule.

        Probe shortcut: ``flags.skip_dues_schedule_creation`` (the same flag the
        membership's own on_submit honours) stands in for "the schedule is gone",
        e.g. cancelled or never created. It is the state the report lists. Without
        it the membership hook beats the action to the schedule and the action's
        own creation branch never runs.
        """
        membership = self.create_test_membership(member=member.name, membership_type=membership_type.name)
        membership.flags.skip_dues_schedule_creation = True
        membership.submit()
        self.track_doc("Membership", membership.name)
        return membership

    def _active_schedule_of(self, member):
        return frappe.db.get_value(
            "Membership Dues Schedule",
            {"member": member.name, "status": "Active", "is_template": 0},
            ["name", "billing_frequency", "membership_type"],
            as_dict=True,
        )

    def _run_action(self, member):
        result = report.fix_member_schedule_issues([member.name])
        self.assertTrue(result["success"], result)
        return next(r for r in result["results"] if r["member"] == member.name)

    def _fix_member_under_default_type(self, billing_period, bare=False):
        """Run the real action for a member whose Active membership has no schedule.

        ``billing_period`` is the exclusive default type's period. ``bare=True``
        leaves the member without a membership too.
        """
        membership_type = self.create_test_membership_type(
            is_active=1, billing_period=billing_period, default_for_new_members=1
        )
        member = self._bare_active_member()
        if not bare:
            self._membership_without_schedule(member, membership_type)
        self.assertIsNone(self._active_schedule_of(member), "precondition: the member has no schedule")
        entry = self._run_action(member)
        return member, membership_type, entry, self._active_schedule_of(member)

    # ---------------------------------------------------------------- Lifetime

    def test_lifetime_default_type_gets_no_schedule_and_reports_the_skip(self):
        member, membership_type, entry, schedule = self._fix_member_under_default_type("Lifetime")

        self.assertIsNone(schedule, "a Lifetime membership must not get a dues schedule")
        self.assertEqual(entry["member"], member.name)
        self.assertTrue(entry.get("skipped"), entry)
        self.assertIn("Lifetime", entry["message"])
        self.assertIn("no dues schedule", entry["message"].lower())

    def test_lifetime_default_type_still_gets_its_membership(self):
        member, membership_type, entry, schedule = self._fix_member_under_default_type("Lifetime")

        self.assertTrue(
            frappe.db.exists(
                "Membership",
                {"member": member.name, "membership_type": membership_type.name, "docstatus": 1},
            ),
            "only the schedule is skipped; the member still gets the Lifetime membership",
        )

    def test_bare_member_under_lifetime_default_gets_membership_but_no_schedule(self):
        # No membership yet: the action creates and submits one, and the membership's
        # own on_submit hook would create a schedule from the template.
        member, membership_type, entry, schedule = self._fix_member_under_default_type("Lifetime", bare=True)

        self.assertIsNone(schedule, "the membership hook must not hand a Lifetime member a schedule")
        self.assertTrue(entry.get("skipped"), entry)
        self.assertTrue(
            frappe.db.exists("Membership", {"member": member.name, "docstatus": 1}),
            "the Lifetime membership itself is still created",
        )

    def test_lifetime_membership_under_a_non_lifetime_default_still_gets_no_schedule(self):
        lifetime_type = self.create_test_membership_type(is_active=1, billing_period="Lifetime")
        self.create_test_membership_type(is_active=1, billing_period="Monthly", default_for_new_members=1)
        member = self._bare_active_member()
        self._membership_without_schedule(member, lifetime_type)

        entry = self._run_action(member)

        self.assertIsNone(self._active_schedule_of(member))
        self.assertTrue(entry.get("skipped"), entry)
        self.assertIn(member.name, entry["message"] + entry["member"])

    def test_draft_monthly_membership_under_a_lifetime_default_still_gets_a_schedule(self):
        # The membership the action submits is the member's own Monthly draft; the
        # Lifetime default is a type the member does not hold.
        self.create_test_membership_type(is_active=1, billing_period="Lifetime", default_for_new_members=1)
        monthly_type = self.create_test_membership_type(is_active=1, billing_period="Monthly")
        member = self._bare_active_member()
        draft = self.create_test_membership(member=member.name, membership_type=monthly_type.name)
        self.assertEqual(frappe.db.get_value("Membership", draft.name, "docstatus"), 0)

        entry = self._run_action(member)

        self.assertFalse(entry.get("skipped"), entry)
        self.assertEqual(frappe.db.get_value("Membership", draft.name, "docstatus"), 1)
        self.assertIsNotNone(
            self._active_schedule_of(member), "an Active membership must not end up without a schedule"
        )

    def test_draft_lifetime_membership_under_a_non_lifetime_default_gets_no_schedule(self):
        lifetime_type = self.create_test_membership_type(is_active=1, billing_period="Lifetime")
        self.create_test_membership_type(is_active=1, billing_period="Monthly", default_for_new_members=1)
        member = self._bare_active_member()
        draft = self.create_test_membership(member=member.name, membership_type=lifetime_type.name)
        self.assertEqual(frappe.db.get_value("Membership", draft.name, "docstatus"), 0)

        entry = self._run_action(member)

        self.assertTrue(entry.get("skipped"), entry)
        self.assertIn(lifetime_type.name, entry["message"])
        self.assertIsNone(self._active_schedule_of(member))

    # ------------------------------------------- #4451: schedule from the member's own type

    def _set_template_rate_4451(self, membership_type, rate):
        """Give the type's own template a rate, so two types cannot share one by accident."""
        template = frappe.db.get_value("Membership Type", membership_type.name, "dues_schedule_template")
        frappe.db.set_value(
            "Membership Dues Schedule", template, {"suggested_amount": rate, "dues_rate": rate}
        )
        return rate

    def _schedule_of_4451(self, member):
        return frappe.db.get_value(
            "Membership Dues Schedule",
            {"member": member.name, "status": "Active", "is_template": 0},
            ["name", "schedule_name", "billing_frequency", "membership_type", "dues_rate", "membership"],
            as_dict=True,
        )

    def _assert_schedule_is_of_type_4451(self, member, membership, own_type, expected_rate, built_by_action=True):
        """``built_by_action=False``: the membership's own on_submit hook built the schedule
        (draft and brand-new memberships). Its name and frequency are the hook's business
        and not under test here; only that the type and membership are the right ones.
        """
        schedule = self._schedule_of_4451(member)
        self.assertIsNotNone(schedule, "the member's Active membership must end up with a schedule")
        self.assertEqual(schedule.membership_type, own_type.name)
        self.assertEqual(schedule.membership, membership.name)
        if not built_by_action:
            return
        self.assertEqual(schedule.billing_frequency, BILLING_PERIOD_TO_FREQUENCY[own_type.billing_period])
        self.assertEqual(float(schedule.dues_rate), float(expected_rate))
        self.assertIn(schedule.billing_frequency, schedule.schedule_name)
        self.assertNotIn("None", schedule.schedule_name)

    def test_active_monthly_membership_under_a_lifetime_default_gets_a_monthly_schedule(self):
        self.create_test_membership_type(is_active=1, billing_period="Lifetime", default_for_new_members=1)
        monthly_type = self.create_test_membership_type(is_active=1, billing_period="Monthly")
        monthly_rate = self._set_template_rate_4451(monthly_type, 7.5)
        member = self._bare_active_member()
        membership = self._membership_without_schedule(member, monthly_type)

        entry = self._run_action(member)

        self.assertTrue(entry["success"], entry)
        self.assertFalse(entry.get("skipped"), entry)
        self._assert_schedule_is_of_type_4451(member, membership, monthly_type, monthly_rate)

    def test_active_annual_membership_under_a_monthly_default_gets_an_annual_schedule(self):
        default_type = self.create_test_membership_type(
            is_active=1, billing_period="Monthly", default_for_new_members=1
        )
        self._set_template_rate_4451(default_type, 11.0)
        annual_type = self.create_test_membership_type(is_active=1, billing_period="Annual")
        annual_rate = self._set_template_rate_4451(annual_type, 42.0)
        member = self._bare_active_member()
        membership = self._membership_without_schedule(member, annual_type)

        entry = self._run_action(member)

        self.assertTrue(entry["success"], entry)
        self._assert_schedule_is_of_type_4451(member, membership, annual_type, annual_rate)

    def test_draft_annual_membership_under_a_monthly_default_gets_an_annual_schedule(self):
        # The draft path is the other "existing membership" the action uses.
        default_type = self.create_test_membership_type(
            is_active=1, billing_period="Monthly", default_for_new_members=1
        )
        self._set_template_rate_4451(default_type, 11.0)
        annual_type = self.create_test_membership_type(is_active=1, billing_period="Annual")
        annual_rate = self._set_template_rate_4451(annual_type, 42.0)
        member = self._bare_active_member()
        draft = self.create_test_membership(member=member.name, membership_type=annual_type.name)

        self._run_action(member)

        # Submitting the draft fires the membership's own on_submit hook, which builds
        # the schedule from the membership's type; the action's later "already exists"
        # entry is not what this test is about, the schedule is.
        self._assert_schedule_is_of_type_4451(
            member, draft, annual_type, annual_rate, built_by_action=False
        )

    def test_member_without_any_membership_still_gets_the_default_types_schedule(self):
        # Control: a NEW membership is created of the default type, so the default decides.
        default_type = self.create_test_membership_type(
            is_active=1, billing_period="Quarterly", default_for_new_members=1
        )
        default_rate = self._set_template_rate_4451(default_type, 19.0)
        member = self._bare_active_member()

        self._run_action(member)

        membership = frappe.get_doc("Membership", {"member": member.name, "docstatus": 1})
        self.assertEqual(membership.membership_type, default_type.name)
        self._assert_schedule_is_of_type_4451(
            member, membership, default_type, default_rate, built_by_action=False
        )

    # ---------------------------------------------------------------- Biannual

    def test_biannual_default_type_gets_a_semi_annual_schedule(self):
        member, membership_type, entry, schedule = self._fix_member_under_default_type("Biannual")

        self.assertTrue(entry["success"], entry)
        self.assertIsNotNone(schedule, "a Biannual membership gets a schedule")
        self.assertEqual(schedule.billing_frequency, "Semi-Annual")
        self.assertEqual(schedule.membership_type, membership_type.name)

    # ---------------------------------------------------------------- controls

    def test_annual_and_monthly_default_types_keep_their_frequency(self):
        for billing_period in ("Annual", "Monthly"):
            with self.subTest(billing_period=billing_period):
                member, membership_type, entry, schedule = self._fix_member_under_default_type(
                    billing_period
                )
                self.assertTrue(entry["success"], entry)
                self.assertFalse(entry.get("skipped"), entry)
                self.assertIsNotNone(schedule)
                self.assertEqual(schedule.billing_frequency, billing_period)

    # ------------------------------------------------------- one canonical map

    def test_every_membership_type_period_is_mapped_except_lifetime(self):
        """The DocType is the authority: a new billing_period option must be mapped here."""
        options = frappe.get_meta("Membership Type").get_field("billing_period").options
        periods = [opt for opt in (options or "").split("\n") if opt.strip()]
        self.assertGreaterEqual(len(periods), 7)

        self.assertEqual([p for p in periods if p != "Lifetime" and p not in BILLING_PERIOD_TO_FREQUENCY], [])
        self.assertNotIn("Lifetime", BILLING_PERIOD_TO_FREQUENCY)

        frequency_options = frappe.get_meta("Membership Dues Schedule").get_field("billing_frequency").options
        valid = [opt for opt in frequency_options.split("\n") if opt.strip()]
        for period, frequency in BILLING_PERIOD_TO_FREQUENCY.items():
            self.assertIn(frequency, valid, f"{period} maps to {frequency}, not a schedule frequency")
        self.assertEqual(BILLING_PERIOD_TO_FREQUENCY["Biannual"], "Semi-Annual")
