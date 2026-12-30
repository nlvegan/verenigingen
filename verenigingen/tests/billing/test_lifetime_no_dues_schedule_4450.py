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
from frappe.utils import add_years, today

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule import (
    MembershipDuesSchedule,
)


class TestLifetimeNoDuesSchedule4450(VereningingenTestCase):
    def _member_4450(self):
        member = self.create_test_member(
            first_name="Life",
            last_name=f"Time{frappe.generate_hash(length=4)}",
            email=f"life.{frappe.generate_hash(length=6)}@test.invalid",
            status="Active",
            auto_create_customer=True,
        )
        member.reload()
        return member

    def _type_4450(self, billing_period, **kwargs):
        return self.create_test_membership_type(is_active=1, billing_period=billing_period, **kwargs)

    def _live_4450(self, member):
        return frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member.name, "is_template": 0, "status": ["!=", "Cancelled"]},
            fields=["name", "billing_frequency", "membership_type", "status"],
        )

    def _submitted_4450(self, member, membership_type, with_schedule_hook=True):
        membership = self.create_test_membership(member=member.name, membership_type=membership_type.name)
        membership.flags.skip_dues_schedule_creation = not with_schedule_hook
        membership.submit()
        return membership

    def _bare_member_4450(self, billing_period):
        member = self._member_4450()
        membership_type = self._type_4450(billing_period)
        self._submitted_4450(member, membership_type, with_schedule_hook=False)
        self.assertEqual(self._live_4450(member), [], "precondition: no schedule")
        return member, membership_type

    def _bare_mixed_member_4450(self):
        """Active Annual AND Lifetime memberships, no schedule (probe shortcut: schedule hook skipped)."""
        member = self._member_4450()
        frappe.flags.allow_multiple_memberships = True
        try:
            self._submitted_4450(member, self._type_4450("Lifetime"), with_schedule_hook=False)
            self._submitted_4450(member, self._type_4450("Annual"), with_schedule_hook=False)
        finally:
            frappe.flags.allow_multiple_memberships = False
        self.assertEqual(self._live_4450(member), [], "precondition: no schedule")
        return member

    def _lifetime_draft_after_an_annual_term_4450(self):
        """The member's Annual term has ended (probe shortcut: status written directly) and a Lifetime
        membership waits as a draft. Returns (draft membership name, running schedule name)."""
        member = self._member_4450()
        first = self._submitted_4450(member, self._type_4450("Annual"))
        running = self._live_4450(member)[0].name
        frappe.db.set_value("Membership", first.name, "status", "Expired")
        draft = self.create_test_membership(
            member=member.name, membership_type=self._type_4450("Lifetime").name
        )
        return draft.name, running

    # ------------------------------------------------------------ Membership.on_submit
    def test_submitting_a_lifetime_membership_creates_no_schedule(self):
        member = self._member_4450()
        self._submitted_4450(member, self._type_4450("Lifetime"))
        self.assertEqual(self._live_4450(member), [])

    def test_other_billing_periods_still_get_the_schedule_their_type_template_describes(self):
        # The hook builds the schedule from the type's template (its frequency is not derived from
        # billing_period: that is a separate, existing behaviour), so read the expectation from it.
        for billing_period in ("Daily", "Monthly", "Quarterly", "Biannual", "Annual"):
            member = self._member_4450()
            membership_type = self._type_4450(billing_period)
            template_frequency = frappe.db.get_value(
                "Membership Dues Schedule", membership_type.dues_schedule_template, "billing_frequency"
            )
            self._submitted_4450(member, membership_type)
            schedules = self._live_4450(member)
            self.assertEqual(len(schedules), 1, billing_period)
            self.assertEqual(schedules[0].membership_type, membership_type.name, billing_period)
            self.assertEqual(schedules[0].billing_frequency, template_frequency, billing_period)

    def test_custom_billing_period_still_gets_a_schedule(self):
        member = self._member_4450()
        self._submitted_4450(member, self._type_4450("Custom", billing_period_in_months=3))
        self.assertEqual(len(self._live_4450(member)), 1)

    def test_a_type_with_no_billing_period_still_gets_a_schedule(self):
        member = self._member_4450()
        self._submitted_4450(member, self._type_4450(""))
        self.assertEqual(len(self._live_4450(member)), 1)

    def test_the_membership_own_type_decides_not_the_default_type(self):
        # Exclusive default (server-enforced): an Annual default and a Lifetime membership, then the reverse.
        self._type_4450("Annual", default_for_new_members=1)
        lifetime_member = self._member_4450()
        self._submitted_4450(lifetime_member, self._type_4450("Lifetime"))
        self.assertEqual(self._live_4450(lifetime_member), [])

        self._type_4450("Lifetime", default_for_new_members=1)
        annual_member = self._member_4450()
        self._submitted_4450(annual_member, self._type_4450("Annual"))
        self.assertEqual(len(self._live_4450(annual_member)), 1)

    # ------------------------------------------------------------ the one shared backstop
    def test_a_direct_attempt_to_create_a_schedule_for_a_lifetime_type_says_why(self):
        member, membership_type = self._bare_member_4450("Lifetime")
        with self.assertRaises(frappe.ValidationError) as caught:
            MembershipDuesSchedule.create_from_template(member.name, membership_type=membership_type.name)
        self.assertIn("Lifetime", str(caught.exception))
        self.assertIn("Nothing needs to be done", str(caught.exception), "the message names the next step")
        self.assertEqual(self._live_4450(member), [])

    def test_the_same_direct_attempt_for_an_annual_type_creates_one(self):
        member, membership_type = self._bare_member_4450("Annual")
        name = MembershipDuesSchedule.create_from_template(member.name, membership_type=membership_type.name)
        self.assertEqual([s.name for s in self._live_4450(member)], [name])

    def test_a_legacy_lifetime_schedule_is_left_alone_when_saved_again(self):
        # Probe shortcut: the row is moved onto a Lifetime type in the DB, standing in for a
        # schedule that predates the rule. Saving it must keep working (no patch, no refusal).
        member = self._member_4450()
        self._submitted_4450(member, self._type_4450("Annual"))
        schedule_name = self._live_4450(member)[0].name
        lifetime = self._type_4450("Lifetime")
        frappe.db.set_value("Membership Dues Schedule", schedule_name, "membership_type", lifetime.name)
        schedule = frappe.get_doc("Membership Dues Schedule", schedule_name)
        schedule.notes = "saved again"
        schedule.save()
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule_name, "status"), "Active")

    def test_moving_a_live_schedule_onto_a_lifetime_type_is_refused(self):
        member = self._member_4450()
        self._submitted_4450(member, self._type_4450("Annual"))
        schedule = frappe.get_doc("Membership Dues Schedule", self._live_4450(member)[0].name)
        schedule.membership_type = self._type_4450("Lifetime").name
        with self.assertRaises(frappe.ValidationError):
            schedule.save()

    # ------------------------------------------------------------ the approval flow
    def test_approving_a_lifetime_applicant_makes_the_membership_and_first_invoice_but_no_schedule(self):
        from verenigingen.services.member.approval.membership_creation_service import (
            MembershipCreationService,
        )

        membership_type = self._type_4450("Lifetime", amount=24.0)
        member = self.create_test_member(
            first_name="Appr",
            last_name=f"Oved{frappe.generate_hash(length=4)}",
            email=f"appr.{frappe.generate_hash(length=6)}@test.invalid",
            selected_membership_type=membership_type.name,
        )
        membership = MembershipCreationService().create_membership_on_approval(member, create_invoice=True)
        self.track_doc("Membership", membership.name)

        self.assertEqual(membership.status, "Active")
        self.assertEqual(self._live_4450(member), [])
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

        membership_type = self._type_4450("Annual", amount=24.0)
        member = self.create_test_member(
            first_name="Appr",
            last_name=f"Annual{frappe.generate_hash(length=4)}",
            email=f"appr.{frappe.generate_hash(length=6)}@test.invalid",
            selected_membership_type=membership_type.name,
        )
        membership = MembershipCreationService().create_membership_on_approval(member, create_invoice=False)
        self.track_doc("Membership", membership.name)
        self.assertEqual(len(self._live_4450(member)), 1)

    # ------------------------------------------------------------ the auto-creator and its lists
    def test_auto_creator_lists_the_annual_member_and_not_the_lifetime_one(self):
        from verenigingen.services.billing import dues_schedule_auto_creator as creator

        lifetime_member, _lt = self._bare_member_4450("Lifetime")
        annual_member, _at = self._bare_member_4450("Annual")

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

        member, _type_doc = self._bare_member_4450("Lifetime")
        result = creator.create_dues_schedules_for_members(frappe.as_json([member.name]))
        self.assertEqual(result["error_count"], 0, result)
        self.assertEqual(result["created_count"], 0)
        self.assertEqual(len(result["skipped"]), 1)
        self.assertIn("Lifetime", result["skipped"][0])
        self.assertEqual(self._live_4450(member), [])

    def test_the_create_button_still_creates_for_an_annual_member(self):
        from verenigingen.services.billing import dues_schedule_auto_creator as creator

        member, _type_doc = self._bare_member_4450("Annual")
        result = creator.create_dues_schedules_for_members(frappe.as_json([member.name]))
        self.assertEqual(result["created_count"], 1, result)
        self.assertEqual(len(self._live_4450(member)), 1)

    # ------------------------------------------------------------ health check, MijnRood, report
    def test_health_check_does_not_reconstruct_or_complain_for_a_lifetime_member(self):
        from verenigingen.services.billing.dues_schedule_health_manager import DuesScheduleHealthManager

        member, _type_doc = self._bare_member_4450("Lifetime")
        manager = DuesScheduleHealthManager()
        self.assertIsNone(manager.reconstruct_dues_schedule(member.name))
        self.assertEqual(manager.results["errors"], [])
        self.assertEqual(self._live_4450(member), [])

    def test_mijnrood_backfill_skips_a_lifetime_membership(self):
        from verenigingen.mijnrood_sync.services.event_application.related_records_orchestrator import (
            MijnRoodRelatedRecordsOrchestrator,
        )

        member, membership_type = self._bare_member_4450("Lifetime")
        membership_name = frappe.db.get_value("Membership", {"member": member.name, "docstatus": 1}, "name")
        message = MijnRoodRelatedRecordsOrchestrator()._backfill_dues_schedule(member, membership_name, {})
        self.assertIsNone(message)
        self.assertEqual(self._live_4450(member), [])

    def test_the_report_does_not_list_a_lifetime_member_as_missing_a_schedule(self):
        from verenigingen.verenigingen.report.members_without_dues_schedule import (
            members_without_dues_schedule as report,
        )

        lifetime_member, _lt = self._bare_member_4450("Lifetime")
        annual_member, _at = self._bare_member_4450("Annual")
        listed = {row["member_id"] for row in report.get_data({})}
        self.assertIn(annual_member.name, listed, "control: a member who lacks a schedule is still listed")
        self.assertNotIn(lifetime_member.name, listed)

    def test_the_report_still_lists_a_member_with_a_lifetime_and_an_annual_membership(self):
        from verenigingen.verenigingen.report.members_without_dues_schedule import (
            members_without_dues_schedule as report,
        )

        mixed_member = self._bare_mixed_member_4450()
        listed = {row["member_id"] for row in report.get_data({})}
        self.assertIn(mixed_member.name, listed, "the Annual membership still needs its schedule")

    # ------------------------------------------------------------ changing type
    def test_a_lifetime_membership_ends_the_running_schedule_of_the_earlier_type(self):
        # Probe shortcut: the first membership is set to Expired directly, standing in for
        # the end of the earlier term, so that only the Lifetime membership is Active.
        member = self._member_4450()
        first = self._submitted_4450(member, self._type_4450("Annual"))
        running = self._live_4450(member)[0].name
        frappe.db.set_value("Membership", first.name, "status", "Expired")

        self._submitted_4450(member, self._type_4450("Lifetime"))

        self.assertEqual(self._live_4450(member), [])
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", running, "status"), "Cancelled")

    def _earlier_term_ended_4450(self, member, billing_period="Annual"):
        """The member's first membership is Expired (probe shortcut: status written directly) so only the
        Lifetime membership submitted next is Active. Returns (membership type, schedule name)."""
        membership_type = self._type_4450(billing_period)
        first = self._submitted_4450(member, membership_type)
        frappe.db.set_value("Membership", first.name, "status", "Expired")
        return membership_type, self._live_4450(member)[0].name

    def test_a_legacy_lifetime_schedule_is_not_ended_by_a_new_lifetime_membership(self):
        # The member pays on schedule S under type T (Annual then). T later becomes Lifetime (probe
        # shortcut: billing_period written directly) and the member renews with T: S is a legacy Lifetime
        # schedule and stays.
        member = self._member_4450()
        membership_type, schedule = self._earlier_term_ended_4450(member)
        frappe.db.set_value("Membership Type", membership_type.name, "billing_period", "Lifetime")

        self._submitted_4450(member, membership_type)

        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule, "status"), "Active")

    def test_every_live_status_of_the_earlier_schedule_is_ended(self):
        # Probe shortcut: the status is written directly (Grace Period and Suspended are reached by SEPA
        # dunning, which is not what is under test).
        for status in ("Paused", "Grace Period", "Suspended"):
            member = self._member_4450()
            _type, schedule = self._earlier_term_ended_4450(member)
            frappe.db.set_value("Membership Dues Schedule", schedule, "status", status)

            self._submitted_4450(member, self._type_4450("Lifetime"))

            self.assertEqual(
                frappe.db.get_value("Membership Dues Schedule", schedule, "status"), "Cancelled", status
            )

    def test_a_payment_plan_active_schedule_is_ended_and_the_plan_keeps_its_instalments(self):
        # Chosen like the termination of a membership, which cancels every status but Cancelled: the
        # schedule ends; the Payment Plan is not touched, keeps its instalments, and cancelling it later
        # does not bring the schedule back (it only revives a schedule still "Payment Plan Active").
        member = self._member_4450()
        first = self._submitted_4450(member, self._type_4450("Annual"))
        schedule = self._live_4450(member)[0].name
        plan = frappe.new_doc("Payment Plan")
        plan.member = member.name
        plan.membership_dues_schedule = schedule
        plan.plan_type = "Equal Installments"
        plan.total_amount = 90.0
        plan.number_of_installments = 3
        plan.frequency = "Monthly"
        plan.start_date = today()
        plan.status = "Draft"
        plan.reason = "4450"
        plan.payment_method = "Bank Transfer"
        plan.insert()
        self.track_doc("Payment Plan", plan.name)
        self.assertTrue(plan.activate_plan())
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule, "status"), "Payment Plan Active")
        instalments = len(plan.installments)
        self.assertEqual(instalments, 3, "precondition: the plan has its instalments")
        frappe.db.set_value("Membership", first.name, "status", "Expired")  # probe shortcut: the term ends

        self._submitted_4450(member, self._type_4450("Lifetime"))

        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule, "status"), "Cancelled")
        plan.reload()
        self.assertEqual(plan.status, "Active")
        self.assertEqual(len(plan.installments), instalments)
        plan.cancel_plan("test")
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule, "status"), "Cancelled")

    def test_amending_to_lifetime_ends_a_schedule_in_any_live_status(self):
        member = self._member_4450()
        membership = self._submitted_4450(member, self._type_4450("Annual"))
        schedule = self._live_4450(member)[0].name
        frappe.db.set_value("Membership Dues Schedule", schedule, "status", "Grace Period")  # probe shortcut

        self._amend_type_4450(member, membership, self._type_4450("Lifetime"))

        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule, "status"), "Cancelled")

    # ------------------------------------------------------------ retry service, counts, amendment guard
    def test_the_retry_service_creates_nothing_for_a_lifetime_membership_and_says_why(self):
        from verenigingen.services.billing.dues_schedule_creation_service import DuesScheduleCreationService

        member, membership_type = self._bare_member_4450("Lifetime")
        membership_name = frappe.db.get_value("Membership", {"member": member.name, "docstatus": 1}, "name")
        result = DuesScheduleCreationService().create_schedule_with_retry(
            member.name, membership_name, membership_type.name
        )
        self.assertTrue(result.success, result)
        self.assertIn("Lifetime", result.metadata["reason"])
        self.assertEqual(self._live_4450(member), [])

    def test_the_retry_service_still_creates_for_an_annual_membership(self):
        from verenigingen.services.billing.dues_schedule_creation_service import DuesScheduleCreationService

        member, membership_type = self._bare_member_4450("Annual")
        membership_name = frappe.db.get_value("Membership", {"member": member.name, "docstatus": 1}, "name")
        result = DuesScheduleCreationService().create_schedule_with_retry(
            member.name, membership_name, membership_type.name
        )
        self.assertTrue(result.success, result)
        self.assertEqual(len(self._live_4450(member)), 1)

    def test_the_admin_page_and_workflow_counts_leave_out_a_lifetime_member(self):
        from verenigingen.api.dues_invoice_workflow import _member_dues_status
        from verenigingen.templates.pages.dues_schedule_admin import get_dues_schedule_stats

        def counts():
            summary = _member_dues_status().data["summary"]
            return (
                get_dues_schedule_stats()["members_without_schedules"],
                summary["members_without_schedule"],
            )

        before = counts()
        self._bare_member_4450("Lifetime")
        self.assertEqual(counts(), before, "a Lifetime member is not missing a schedule")
        self._bare_member_4450("Annual")
        after = counts()
        self.assertEqual(after, (before[0] + 1, before[1] + 1), "control: an Annual member is counted")
        self._bare_mixed_member_4450()
        self.assertEqual(
            counts(), (after[0] + 1, after[1] + 1), "a member with a Lifetime AND an Annual membership is missing one"
        )

    def test_an_amendment_that_would_create_a_lifetime_schedule_is_refused_before_cancelling(self):
        from verenigingen.services.approval import ContributionAmendmentApprovalService

        member = self._member_4450()
        membership = self._submitted_4450(member, self._type_4450("Annual"))
        running = self._live_4450(member)[0].name
        amendment = frappe.get_doc(
            {
                "doctype": "Contribution Amendment Request",
                "membership": membership.name,
                "member": member.name,
                "amendment_type": "Membership Type Change",
                "requested_membership_type": self._type_4450("Lifetime").name,
                "requested_amount": 20.0,
                "reason": "test amendment",
                "effective_date": today(),
            }
        )
        amendment.insert()
        self.track_doc("Contribution Amendment Request", amendment.name)
        with self.assertRaises(frappe.ValidationError):
            ContributionAmendmentApprovalService(amendment).create_dues_schedule_for_amendment()
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", running, "status"), "Active")

    # ------------------------------------------------------------ orphan mail, board member, health check
    def test_the_daily_orphaned_records_mail_leaves_out_lifetime_memberships(self):
        from verenigingen.verenigingen.doctype.membership.scheduler import _get_orphaned_records_data

        member, _lt = self._bare_member_4450("Lifetime")
        annual_member, _at = self._bare_member_4450("Annual")
        lifetime_membership = frappe.db.get_value("Membership", {"member": member.name, "docstatus": 1})
        annual_membership = frappe.db.get_value("Membership", {"member": annual_member.name, "docstatus": 1})

        listed = {row["document"] for row in _get_orphaned_records_data()}

        self.assertIn(annual_membership, listed, "control: a billable membership without a schedule is listed")
        self.assertNotIn(lifetime_membership, listed)

    def test_a_schedule_that_cannot_be_ended_blocks_the_submit_of_a_lifetime_membership(self):
        from unittest.mock import patch

        from verenigingen.repositories.dues_schedule_repository import CancellationResult, DuesScheduleRepository

        draft, running = self._lifetime_draft_after_an_annual_term_4450()
        failed = CancellationResult(
            success=False,
            schedule_name=running,
            message="write refused",
            method_used="none",
            errors=["write refused"],
        )
        frappe.db.savepoint("lifetime_4450")  # a request would roll back on the raise; stand in for it
        try:
            with patch.object(DuesScheduleRepository, "cancel_schedule", return_value=failed):
                with self.assertRaises(frappe.ValidationError) as caught:
                    frappe.get_doc("Membership", draft).submit()
        finally:
            frappe.db.rollback(save_point="lifetime_4450")
        self.assertIn(running, str(caught.exception))
        self.assertEqual(frappe.db.get_value("Membership", draft, "docstatus"), 0)
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", running, "status"), "Active")

    def test_the_health_check_builds_the_schedule_from_the_billable_membership_of_a_mixed_member(self):
        from verenigingen.services.billing.dues_schedule_health_manager import DuesScheduleHealthManager

        member = self._bare_mixed_member_4450()
        # The Lifetime membership is the older one: a "first Active membership wins" pick lands on it.
        lifetime_membership = frappe.db.get_value(
            "Membership", {"member": member.name, "docstatus": 1}, "name", order_by="creation asc"
        )
        self.assertTrue(
            frappe.db.get_value("Membership", lifetime_membership, "membership_type")
            in frappe.get_all("Membership Type", {"billing_period": "Lifetime"}, pluck="name"),
            "precondition: the older membership is the Lifetime one",
        )
        # Rate source for the rebuild. The standard amount: of any other one nobody knows how often it is
        # due, and then staff decide (#4903).
        annual = frappe.db.get_value(
            "Membership",
            {"member": member.name, "docstatus": 1, "name": ["!=", lifetime_membership]},
            "membership_type",
        )
        template = frappe.db.get_value("Membership Type", annual, "dues_schedule_template")
        standard = frappe.db.get_value("Membership Dues Schedule", template, "suggested_amount")
        frappe.db.set_value("Member", member.name, "dues_rate", standard)

        schedule = DuesScheduleHealthManager().reconstruct_dues_schedule(member.name)

        self.assertTrue(schedule, "the Annual membership gets its schedule")
        self.assertEqual(len(self._live_4450(member)), 1)
        annual_type = frappe.db.get_value("Membership Dues Schedule", schedule, "membership_type")
        self.assertEqual(frappe.db.get_value("Membership Type", annual_type, "billing_period"), "Annual")

    # ------------------------------------------------------------ the coverage report
    def test_the_coverage_report_proposes_nothing_for_a_lifetime_member_after_the_first_year(self):
        from verenigingen.verenigingen.report.membership_dues_coverage_analysis import (
            membership_dues_coverage_analysis as coverage,
        )

        long_ago = add_years(today(), -3)
        lifetime_member = self._member_4450()
        annual_member = self._member_4450()
        for member, billing_period in ((lifetime_member, "Lifetime"), (annual_member, "Annual")):
            membership = self.create_test_membership(
                member=member.name,
                membership_type=self._type_4450(billing_period).name,
                start_date=long_ago,
            )
            membership.submit()

        self.assertEqual(coverage.get_membership_periods(lifetime_member.name), [])
        self.assertEqual(coverage.calculate_coverage_timeline(lifetime_member.name)["gaps"], [])
        self.assertTrue(
            coverage.get_membership_periods(annual_member.name),
            "control: an Annual membership still has its period analysed",
        )

    def test_a_lifetime_membership_does_not_end_the_schedule_of_another_active_billable_membership(self):
        member = self._member_4450()
        self._submitted_4450(member, self._type_4450("Annual"))
        running = self._live_4450(member)[0].name

        frappe.flags.allow_multiple_memberships = True
        try:
            self._submitted_4450(member, self._type_4450("Lifetime"))
        finally:
            frappe.flags.allow_multiple_memberships = False

        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", running, "status"), "Active")

    def _amend_type_4450(self, member, membership, new_type):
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
        member = self._member_4450()
        membership = self._submitted_4450(member, self._type_4450("Annual"))
        running = self._live_4450(member)[0].name
        invoices_before = frappe.get_all(
            "Sales Invoice", filters={"member": member.name}, fields=["name", "docstatus"]
        )

        self._amend_type_4450(member, membership, self._type_4450("Lifetime"))

        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", running, "status"), "Cancelled")
        self.assertEqual(self._live_4450(member), [])
        self.assertEqual(
            frappe.get_all("Sales Invoice", filters={"member": member.name}, fields=["name", "docstatus"]),
            invoices_before,
            "the schedule ends; invoices it made stay as they are",
        )

    def test_amending_lifetime_to_annual_starts_a_schedule(self):
        member = self._member_4450()
        membership = self._submitted_4450(member, self._type_4450("Lifetime"))
        self.assertEqual(self._live_4450(member), [])
        annual = self._type_4450("Annual")

        self._amend_type_4450(member, membership, annual)

        schedules = self._live_4450(member)
        self.assertEqual(len(schedules), 1)
        self.assertEqual(schedules[0].membership_type, annual.name)
