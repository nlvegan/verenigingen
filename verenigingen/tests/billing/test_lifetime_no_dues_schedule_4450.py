"""
#4450: a membership whose type has billing period Lifetime gets NO dues schedule,
on every path that makes or activates one (maintainer ruling on #4022, 2026-12-17).

Everything goes through the real flows (Membership submit, the approval service, the
auto-creator, the amendment flow) against real rows. Controls use the other billing
periods, with the expected frequency read from the same map the code uses.

Probe shortcuts, named where used: ``flags.skip_dues_schedule_creation`` stands in for
"the member has a membership but no schedule" (the state the lists look for).
"""

import frappe
from frappe.utils import today

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule import (
    MembershipDuesSchedule,
)


class TestLifetimeNoDuesSchedule4450(VereningingenTestCase):
    def _member(self):
        member = self.create_test_member(
            first_name="Life",
            last_name=f"Time{frappe.generate_hash(length=4)}",
            email=f"life.{frappe.generate_hash(length=6)}@test.invalid",
            status="Active",
            auto_create_customer=True,
        )
        member.reload()
        return member

    def _type(self, billing_period, **kwargs):
        return self.create_test_membership_type(is_active=1, billing_period=billing_period, **kwargs)

    def _live_schedules(self, member):
        return frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member.name, "is_template": 0, "status": ["!=", "Cancelled"]},
            fields=["name", "billing_frequency", "membership_type", "status"],
        )

    def _submitted_membership(self, member, membership_type, with_schedule_hook=True):
        membership = self.create_test_membership(member=member.name, membership_type=membership_type.name)
        membership.flags.skip_dues_schedule_creation = not with_schedule_hook
        membership.submit()
        return membership

    def _member_with_membership_but_no_schedule(self, billing_period):
        member = self._member()
        membership_type = self._type(billing_period)
        self._submitted_membership(member, membership_type, with_schedule_hook=False)
        self.assertEqual(self._live_schedules(member), [], "precondition: no schedule")
        return member, membership_type

    # ------------------------------------------------------------ Membership.on_submit
    def test_submitting_a_lifetime_membership_creates_no_schedule(self):
        member = self._member()
        self._submitted_membership(member, self._type("Lifetime"))
        self.assertEqual(self._live_schedules(member), [])

    def test_other_billing_periods_still_get_the_schedule_their_type_template_describes(self):
        # The hook builds the schedule from the type's template (its frequency is not derived from
        # billing_period: that is a separate, existing behaviour), so read the expectation from it.
        for billing_period in ("Daily", "Monthly", "Quarterly", "Biannual", "Annual"):
            member = self._member()
            membership_type = self._type(billing_period)
            template_frequency = frappe.db.get_value(
                "Membership Dues Schedule", membership_type.dues_schedule_template, "billing_frequency"
            )
            self._submitted_membership(member, membership_type)
            schedules = self._live_schedules(member)
            self.assertEqual(len(schedules), 1, billing_period)
            self.assertEqual(schedules[0].membership_type, membership_type.name, billing_period)
            self.assertEqual(schedules[0].billing_frequency, template_frequency, billing_period)

    def test_custom_billing_period_still_gets_a_schedule(self):
        member = self._member()
        self._submitted_membership(member, self._type("Custom", billing_period_in_months=3))
        self.assertEqual(len(self._live_schedules(member)), 1)

    def test_a_type_with_no_billing_period_still_gets_a_schedule(self):
        member = self._member()
        self._submitted_membership(member, self._type(""))
        self.assertEqual(len(self._live_schedules(member)), 1)

    def test_the_membership_own_type_decides_not_the_default_type(self):
        # Exclusive default (server-enforced): an Annual default and a Lifetime membership, then the reverse.
        self._type("Annual", default_for_new_members=1)
        lifetime_member = self._member()
        self._submitted_membership(lifetime_member, self._type("Lifetime"))
        self.assertEqual(self._live_schedules(lifetime_member), [])

        self._type("Lifetime", default_for_new_members=1)
        annual_member = self._member()
        self._submitted_membership(annual_member, self._type("Annual"))
        self.assertEqual(len(self._live_schedules(annual_member)), 1)

    # ------------------------------------------------------------ the one shared backstop
    def test_a_direct_attempt_to_create_a_schedule_for_a_lifetime_type_says_why(self):
        member, membership_type = self._member_with_membership_but_no_schedule("Lifetime")
        with self.assertRaises(frappe.ValidationError) as caught:
            MembershipDuesSchedule.create_from_template(member.name, membership_type=membership_type.name)
        self.assertIn("Lifetime", str(caught.exception))
        self.assertEqual(self._live_schedules(member), [])

    def test_the_same_direct_attempt_for_an_annual_type_creates_one(self):
        member, membership_type = self._member_with_membership_but_no_schedule("Annual")
        name = MembershipDuesSchedule.create_from_template(member.name, membership_type=membership_type.name)
        self.assertEqual([s.name for s in self._live_schedules(member)], [name])

    def test_a_legacy_lifetime_schedule_is_left_alone_when_saved_again(self):
        # Probe shortcut: the row is moved onto a Lifetime type in the DB, standing in for a
        # schedule that predates the rule. Saving it must keep working (no patch, no refusal).
        member = self._member()
        self._submitted_membership(member, self._type("Annual"))
        schedule_name = self._live_schedules(member)[0].name
        lifetime = self._type("Lifetime")
        frappe.db.set_value("Membership Dues Schedule", schedule_name, "membership_type", lifetime.name)
        schedule = frappe.get_doc("Membership Dues Schedule", schedule_name)
        schedule.notes = "saved again"
        schedule.save()
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule_name, "status"), "Active")

    def test_moving_a_live_schedule_onto_a_lifetime_type_is_refused(self):
        member = self._member()
        self._submitted_membership(member, self._type("Annual"))
        schedule = frappe.get_doc("Membership Dues Schedule", self._live_schedules(member)[0].name)
        schedule.membership_type = self._type("Lifetime").name
        with self.assertRaises(frappe.ValidationError):
            schedule.save()

    # ------------------------------------------------------------ the approval flow
    def test_approving_a_lifetime_applicant_makes_the_membership_and_first_invoice_but_no_schedule(self):
        from verenigingen.services.member.approval.membership_creation_service import (
            MembershipCreationService,
        )

        membership_type = self._type("Lifetime", amount=24.0)
        member = self.create_test_member(
            first_name="Appr",
            last_name=f"Oved{frappe.generate_hash(length=4)}",
            email=f"appr.{frappe.generate_hash(length=6)}@test.invalid",
            selected_membership_type=membership_type.name,
        )
        membership = MembershipCreationService().create_membership_on_approval(member, create_invoice=True)
        self.track_doc("Membership", membership.name)

        self.assertEqual(membership.status, "Active")
        self.assertEqual(self._live_schedules(member), [])
        self.assertTrue(
            frappe.db.exists(
                "Sales Invoice", {"member": member.name, "docstatus": 1, "is_membership_invoice": 1}
            ),
            "a Lifetime member still pays once, at the start (today's behaviour, kept)",
        )
        member.reload()
        self.assertFalse(member.current_dues_schedule)

    def test_approving_an_annual_applicant_still_creates_the_schedule(self):
        from verenigingen.services.member.approval.membership_creation_service import (
            MembershipCreationService,
        )

        membership_type = self._type("Annual", amount=24.0)
        member = self.create_test_member(
            first_name="Appr",
            last_name=f"Annual{frappe.generate_hash(length=4)}",
            email=f"appr.{frappe.generate_hash(length=6)}@test.invalid",
            selected_membership_type=membership_type.name,
        )
        membership = MembershipCreationService().create_membership_on_approval(member, create_invoice=False)
        self.track_doc("Membership", membership.name)
        self.assertEqual(len(self._live_schedules(member)), 1)

    # ------------------------------------------------------------ the auto-creator and its lists
    def test_auto_creator_lists_the_annual_member_and_not_the_lifetime_one(self):
        from verenigingen.services.billing import dues_schedule_auto_creator as creator

        lifetime_member, _lt = self._member_with_membership_but_no_schedule("Lifetime")
        annual_member, _at = self._member_with_membership_but_no_schedule("Annual")

        preview = creator.auto_create_missing_dues_schedules_enhanced(preview_mode=True, send_emails=False)
        previewed = {row["member"] for row in preview["created_schedules"]}
        self.assertIn(annual_member.name, previewed, "control: the Annual member is still found")
        self.assertNotIn(lifetime_member.name, previewed)

        listed = {row.name for row in creator.get_members_without_dues_schedules()}
        self.assertIn(annual_member.name, listed)
        self.assertNotIn(lifetime_member.name, listed)

        shown = {row.get("name") for row in creator.preview_missing_dues_schedules()}
        self.assertNotIn(lifetime_member.name, shown)

    def test_the_create_button_skips_a_lifetime_member_with_a_message_and_no_error(self):
        from verenigingen.services.billing import dues_schedule_auto_creator as creator

        member, _type_doc = self._member_with_membership_but_no_schedule("Lifetime")
        result = creator.create_dues_schedules_for_members(frappe.as_json([member.name]))
        self.assertEqual(result["error_count"], 0, result)
        self.assertEqual(result["created_count"], 0)
        self.assertEqual(len(result["skipped"]), 1)
        self.assertIn("Lifetime", result["skipped"][0])
        self.assertEqual(self._live_schedules(member), [])

    def test_the_create_button_still_creates_for_an_annual_member(self):
        from verenigingen.services.billing import dues_schedule_auto_creator as creator

        member, _type_doc = self._member_with_membership_but_no_schedule("Annual")
        result = creator.create_dues_schedules_for_members(frappe.as_json([member.name]))
        self.assertEqual(result["created_count"], 1, result)
        self.assertEqual(len(self._live_schedules(member)), 1)

    # ------------------------------------------------------------ health check, MijnRood, report
    def test_health_check_does_not_reconstruct_or_complain_for_a_lifetime_member(self):
        from verenigingen.services.billing.dues_schedule_health_manager import DuesScheduleHealthManager

        member, _type_doc = self._member_with_membership_but_no_schedule("Lifetime")
        manager = DuesScheduleHealthManager()
        self.assertIsNone(manager.reconstruct_dues_schedule(member.name))
        self.assertEqual(manager.results["errors"], [])
        self.assertEqual(self._live_schedules(member), [])

    def test_mijnrood_backfill_skips_a_lifetime_membership(self):
        from verenigingen.mijnrood_sync.services.event_application.related_records_orchestrator import (
            MijnRoodRelatedRecordsOrchestrator,
        )

        member, membership_type = self._member_with_membership_but_no_schedule("Lifetime")
        membership_name = frappe.db.get_value("Membership", {"member": member.name, "docstatus": 1}, "name")
        message = MijnRoodRelatedRecordsOrchestrator()._backfill_dues_schedule(member, membership_name, {})
        self.assertIsNone(message)
        self.assertEqual(self._live_schedules(member), [])

    def test_the_report_does_not_list_a_lifetime_member_as_missing_a_schedule(self):
        from verenigingen.verenigingen.report.members_without_dues_schedule import (
            members_without_dues_schedule as report,
        )

        lifetime_member, _lt = self._member_with_membership_but_no_schedule("Lifetime")
        annual_member, _at = self._member_with_membership_but_no_schedule("Annual")
        listed = {row["member_id"] for row in report.get_data({})}
        self.assertIn(annual_member.name, listed, "control: a member who lacks a schedule is still listed")
        self.assertNotIn(lifetime_member.name, listed)

    # ------------------------------------------------------------ changing type
    def test_a_lifetime_membership_ends_the_running_schedule_of_the_earlier_type(self):
        # Probe shortcut: the first membership is set to Expired directly, standing in for
        # the end of the earlier term, so that only the Lifetime membership is Active.
        member = self._member()
        first = self._submitted_membership(member, self._type("Annual"))
        running = self._live_schedules(member)[0].name
        frappe.db.set_value("Membership", first.name, "status", "Expired")

        self._submitted_membership(member, self._type("Lifetime"))

        self.assertEqual(self._live_schedules(member), [])
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", running, "status"), "Cancelled")

    def test_a_lifetime_membership_does_not_end_the_schedule_of_another_active_billable_membership(self):
        member = self._member()
        self._submitted_membership(member, self._type("Annual"))
        running = self._live_schedules(member)[0].name

        frappe.flags.allow_multiple_memberships = True
        try:
            self._submitted_membership(member, self._type("Lifetime"))
        finally:
            frappe.flags.allow_multiple_memberships = False

        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", running, "status"), "Active")

    def _amend_type(self, member, membership, new_type):
        amendment = frappe.get_doc(
            {
                "doctype": "Contribution Amendment Request",
                "membership": membership.name,
                "member": member.name,
                "amendment_type": "Membership Type Change",
                "requested_membership_type": new_type.name,
                "requested_amount": 20.0,
                "reason": "test amendment",
                "effective_date": today(),
            }
        )
        amendment.insert()
        self.track_doc("Contribution Amendment Request", amendment.name)
        if amendment.status == "Pending Approval":
            amendment.approve_amendment("approved in test")
            amendment.reload()
        amendment._force_apply = True
        result = amendment.apply_amendment()
        self.assertEqual(result["status"], "success", result)
        amendment.reload()
        return amendment

    def test_amending_annual_to_lifetime_ends_the_schedule_and_keeps_its_invoices(self):
        member = self._member()
        membership = self._submitted_membership(member, self._type("Annual"))
        running = self._live_schedules(member)[0].name
        invoices_before = frappe.get_all(
            "Sales Invoice", filters={"member": member.name}, fields=["name", "docstatus"]
        )

        self._amend_type(member, membership, self._type("Lifetime"))

        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", running, "status"), "Cancelled")
        self.assertEqual(self._live_schedules(member), [])
        self.assertEqual(
            frappe.get_all("Sales Invoice", filters={"member": member.name}, fields=["name", "docstatus"]),
            invoices_before,
            "the schedule ends; invoices it made stay as they are",
        )

    def test_amending_lifetime_to_annual_starts_a_schedule(self):
        member = self._member()
        membership = self._submitted_membership(member, self._type("Lifetime"))
        self.assertEqual(self._live_schedules(member), [])
        annual = self._type("Annual")

        self._amend_type(member, membership, annual)

        schedules = self._live_schedules(member)
        self.assertEqual(len(schedules), 1)
        self.assertEqual(schedules[0].membership_type, annual.name)
