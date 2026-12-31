"""#5033: a Lifetime membership does not expire; its minimum period of one year stays in commitment_end_date.

Shortcut in these tests: the membership is made and submitted under freeze_time, on its start date. The jobs
and the cancellations run on the real clock, unless a test says otherwise.
"""

from unittest import mock

import frappe
from frappe.utils import add_days, add_months, add_years, getdate, today
from freezegun import freeze_time

from verenigingen.patches.v2_2 import lifetime_membership_renewal_date_5033 as patch
from verenigingen.services.billing.eligibility_checker import EligibilityChecker
from verenigingen.services.member.approval.membership_creation_service import MembershipCreationService
from verenigingen.services.member.core.member_status_service import update_member_membership_status
from verenigingen.setup.role_profile_setup import assign_role_profile_to_user
from verenigingen.templates.pages import member_portal
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.doctype.membership import scheduler
from verenigingen.verenigingen.doctype.membership.membership import (
    cancel_membership,
    process_membership_statuses,
)


class LifetimeCase5033(VereningingenTestCase):
    def _member_5033(self):
        return self.create_test_member(
            first_name="Life",
            last_name=f"Long{frappe.generate_hash(length=4)}",
            email=f"life.{frappe.generate_hash(length=6)}@test.invalid",
            status="Active",
            auto_create_customer=True,
        )

    def _type_5033(self, billing_period="Lifetime", minimum=1):
        return self.create_test_membership_type(
            billing_period=billing_period, enforce_minimum_period=minimum
        ).name

    def _membership_5033(self, start, billing_period="Lifetime", minimum=1, member=None, clock=None, **fields):
        """A submitted membership, made on its start date (or on `clock`)."""
        member = member or self._member_5033()
        membership_type = self._type_5033(billing_period, minimum)
        with freeze_time(getdate(clock or start)):
            membership = frappe.get_doc(
                {
                    "doctype": "Membership",
                    "member": member.name,
                    "membership_type": membership_type,
                    "start_date": start,
                    **fields,
                }
            )
            membership.insert()
            membership.submit()
        self.track_doc("Membership", membership.name)
        return membership

    def _row_5033(self, membership):
        return frappe.db.get_value(
            "Membership", membership.name, ["status", "renewal_date", "commitment_end_date"], as_dict=True
        )

    def assert_far_5033(self, renewal_date):
        self.assertGreaterEqual(getdate(renewal_date), getdate(add_years(today(), 45)))


class TestLifetimeDoesNotExpire5033(LifetimeCase5033):
    def test_the_daily_jobs_leave_it_active_after_the_first_year(self):
        start = add_months(today(), -13)
        for minimum in (1, 0):
            for job in (scheduler.process_expired_memberships, process_membership_statuses):
                with self.subTest(minimum=minimum, job=job.__name__):
                    lifetime = self._membership_5033(start, minimum=minimum)
                    annual = self._membership_5033(start, "Annual", minimum=minimum)
                    job()
                    self.assertEqual(self._row_5033(lifetime).status, "Active")
                    self.assert_far_5033(self._row_5033(lifetime).renewal_date)
                    self.assertEqual(self._row_5033(annual).status, "Expired", "control")

    def test_the_minimum_period_stays_in_commitment_end_date(self):
        start = add_months(today(), -2)
        row = self._row_5033(self._membership_5033(start))
        self.assertEqual(getdate(row.commitment_end_date), getdate(add_months(start, 12)))
        self.assertIsNone(self._row_5033(self._membership_5033(start, minimum=0)).commitment_end_date)

    def test_a_start_date_of_long_ago_does_not_bring_the_end_nearer(self):
        """50 years after 1971 is over; staff can enter such a member today."""
        for minimum in (1, 0):
            row = self._row_5033(self._membership_5033("1971-05-01", minimum=minimum, clock=today()))
            self.assertEqual(row.status, "Active")
            self.assert_far_5033(row.renewal_date)

    def test_a_later_billing_anchor_does_not_bring_the_end_nearer(self):
        membership = self._membership_5033(today())
        anchor = getdate(add_months(today(), 3))
        MembershipCreationService._move_renewal_date_to_anchor(membership, anchor)
        self.assertEqual(
            getdate(self._row_5033(membership).renewal_date), getdate(add_months(anchor, 50 * 12))
        )

    def test_the_portal_names_no_next_payment(self):
        for billing_period, expected in (("Lifetime", None), ("Annual", "renewal_date")):
            membership = self._membership_5033(today(), billing_period)
            member = frappe.get_doc("Member", membership.member)
            member.current_dues_schedule = member.next_invoice_date = None
            status = member_portal.get_payment_status(member, membership)
            self.assertEqual(
                status["next_invoice_date"], membership.get(expected) if expected else None, billing_period
            )


class TestLeavingALifetimeMembership5033(LifetimeCase5033):
    def _staff_5033(self):
        """May cancel (by role profile), but is no System Manager, who only gets a warning."""
        user = self.create_test_user(
            f"staff.{frappe.generate_hash(length=6)}@test.invalid", roles=["Verenigingen Administrator"]
        ).name
        assign_role_profile_to_user(user, "Verenigingen Treasurer")
        self.assertNotIn("System Manager", frappe.get_roles(user))
        return user

    def test_staff_cannot_cancel_in_the_first_year_and_can_after_it(self):
        young = self._membership_5033(add_months(today(), -2))
        old = self._membership_5033(add_months(today(), -13))
        with self.as_user(self._staff_5033()):
            for kind in ("Immediate", "End of Period"):
                with self.assertRaisesRegex(frappe.ValidationError, "minimum membership period of 1 year"):
                    cancel_membership(young.name, today(), "5033", kind)
            cancel_membership(old.name, today(), "5033", "Immediate")
        self.assertEqual(self._row_5033(young).status, "Active")
        self.assertEqual(self._row_5033(old).status, "Cancelled")

    def test_a_termination_in_the_first_year_is_refused_until_the_commitment_ends(self):
        membership = self._membership_5033(add_months(today(), -2))
        request = frappe.new_doc("Membership Termination Request")
        request.member = membership.member
        request.termination_date = today()
        with self.assertRaisesRegex(frappe.ValidationError, "commitment period"):
            request.validate_commitment_period()
        request.termination_date = add_months(membership.start_date, 12)
        request.validate_commitment_period()

    def test_an_end_of_period_cancellation_ends_at_the_minimum_year_as_before(self):
        start = add_months(today(), -2)
        membership = self._membership_5033(start)
        cancel_membership(membership.name, today(), "5033", "End of Period")
        end = getdate(add_months(start, 12))
        self.assertEqual(self._row_5033(membership).status, "Active")
        self.assertEqual(getdate(self._row_5033(membership).renewal_date), end)
        with freeze_time(end):
            scheduler.process_expired_memberships()
        self.assertEqual(self._row_5033(membership).status, "Active")
        with freeze_time(add_days(end, 1)):
            scheduler.process_expired_memberships()
        self.assertEqual(self._row_5033(membership).status, "Expired")

    def test_an_end_of_period_cancellation_after_the_minimum_ends_on_its_own_date(self):
        """There is no later period to wait for: without this it would run on for 50 years."""
        for minimum, months in ((1, 13), (0, 2)):
            membership = self._membership_5033(add_months(today(), -months), minimum=minimum)
            cancel_membership(membership.name, add_days(today(), 5), "5033", "End of Period")
            self.assertEqual(
                getdate(self._row_5033(membership).renewal_date), getdate(add_days(today(), 5)), minimum
            )

    def test_an_end_of_period_cancellation_of_another_type_keeps_its_date(self):
        membership = self._membership_5033(add_months(today(), -2), "Annual")
        paid_until = getdate(add_months(today(), 22))  # an invoice moves it (#3461)
        frappe.db.set_value("Membership", membership.name, "renewal_date", paid_until)
        cancel_membership(membership.name, today(), "5033", "End of Period")
        self.assertEqual(getdate(self._row_5033(membership).renewal_date), paid_until)

    def test_a_cancelled_one_does_not_keep_the_member_active(self):
        membership = self._membership_5033(add_months(today(), -13))
        cancel_membership(membership.name, today(), "5033", "Immediate")
        member = frappe.get_doc("Member", membership.member)
        self.assertEqual(update_member_membership_status(member), "Expired")

        self._membership_5033(today(), "Annual", member=member)
        self.assertEqual(update_member_membership_status(member), "Active", "the new membership counts")

    def test_a_cancelled_one_of_another_type_counts_until_its_renewal_date_as_before(self):
        membership = self._membership_5033(add_months(today(), -2), "Annual")
        cancel_membership(membership.name, today(), "5033", "Immediate")
        member = frappe.get_doc("Member", membership.member)
        self.assertEqual(update_member_membership_status(member), "Active")


class TestTypeChange5033(LifetimeCase5033):
    def _amend_5033(self, membership, billing_period, minimum=1):
        amendment = frappe.get_doc(
            {
                "doctype": "Contribution Amendment Request",
                "membership": membership.name,
                "member": membership.member,
                "amendment_type": "Membership Type Change",
                "requested_membership_type": self._type_5033(billing_period, minimum),
                "requested_amount": 20.0,
                "reason": "test 5033",
                "effective_date": today(),
            }
        ).insert()
        self.track_doc("Contribution Amendment Request", amendment.name)
        if amendment.status == "Pending Approval":
            amendment.approve_amendment("approved in test")
            amendment.reload()
        amendment._force_apply = True
        result = amendment.apply_amendment()
        self.assertEqual(result["status"], "success", result)
        return self._row_5033(membership)

    def _staff_edit_5033(self, membership, billing_period, minimum=1):
        """Staff change the type on the submitted membership and save, as in the form."""
        doc = frappe.get_doc("Membership", membership.name)
        doc.membership_type = self._type_5033(billing_period, minimum)
        doc.save()
        stored = self._row_5033(membership)
        self.assertEqual(getdate(doc.renewal_date), getdate(stored.renewal_date), "the form shows it at once")
        return stored

    def _live_schedules_5033(self, membership):
        return frappe.get_all(
            "Membership Dues Schedule",
            {"member": membership.member, "is_template": 0, "status": ["!=", "Cancelled"]},
            pluck="name",
        )

    def test_an_edit_by_staff_to_lifetime_gets_the_far_date(self):
        membership = self._membership_5033(add_months(today(), -11), "Annual")
        [schedule] = self._live_schedules_5033(membership)
        row = self._staff_edit_5033(membership, "Lifetime")
        self.assert_far_5033(row.renewal_date)
        self.assertEqual(getdate(row.commitment_end_date), getdate(membership.commitment_end_date))
        # The old schedule is of another type than the membership now, so it makes no invoice.
        checker = EligibilityChecker(frappe.get_doc("Membership Dues Schedule", schedule))
        member = frappe.get_doc("Member", membership.member)
        self.assertFalse(checker.check_membership_type_consistency(member).can_generate)
        with freeze_time(add_months(today(), 3)):
            scheduler.process_expired_memberships()
        self.assertEqual(self._row_5033(membership).status, "Active")

    def test_an_edit_by_staff_from_lifetime_gets_one_period_from_today(self):
        for billing_period, minimum, months in (("Annual", 1, 12), ("Monthly", 0, 1)):
            membership = self._membership_5033(add_months(today(), -26))
            row = self._staff_edit_5033(membership, billing_period, minimum)
            self.assertEqual(getdate(row.renewal_date), getdate(add_months(today(), months)))
            with freeze_time(add_days(add_months(today(), months), 1)):
                scheduler.process_expired_memberships()
            self.assertEqual(self._row_5033(membership).status, "Expired", "not Active until 2076")

    def test_an_edit_by_staff_keeps_the_end_of_a_pending_cancellation(self):
        for old, new in (("Annual", "Lifetime"), ("Lifetime", "Annual")):
            membership = self._membership_5033(add_months(today(), -2), old)
            cancel_membership(membership.name, today(), "5033", "End of Period")
            end = self._row_5033(membership).renewal_date
            self.assertEqual(self._staff_edit_5033(membership, new).renewal_date, end)

    def test_an_edit_of_a_membership_that_has_ended_changes_no_date(self):
        """A date ahead would make the member Active again."""
        membership = self._membership_5033(add_months(today(), -13), "Annual")
        scheduler.process_expired_memberships()
        row = self._staff_edit_5033(membership, "Lifetime")
        self.assertEqual((row.status, row.renewal_date), ("Expired", getdate(membership.renewal_date)))

    def test_other_edits_by_staff_change_no_date(self):
        membership = self._membership_5033(add_months(today(), -2))
        date = add_years(today(), 30)
        frappe.db.set_value("Membership", membership.name, "renewal_date", date)
        frappe.get_doc("Membership", membership.name).save()
        self.assertEqual(self._row_5033(membership).renewal_date, getdate(date))

    def test_to_lifetime_gets_the_far_date_and_keeps_its_commitment(self):
        membership = self._membership_5033(add_months(today(), -2), "Annual")
        self.assertEqual(len(self._live_schedules_5033(membership)), 1)
        row = self._amend_5033(membership, "Lifetime")
        self.assert_far_5033(row.renewal_date)
        self.assertEqual(self._live_schedules_5033(membership), [], "the schedule ended (#5002)")
        self.assertEqual(getdate(row.commitment_end_date), getdate(membership.commitment_end_date))

    def test_from_lifetime_gets_one_period_of_the_new_type_from_today(self):
        """Not from the start date: after two years that is in the past, and the daily job would end it."""
        start = add_months(today(), -26)
        for billing_period, minimum, months in (
            ("Annual", 1, 12),
            ("Monthly", 1, 12),
            ("Monthly", 0, 1),
        ):
            with self.subTest(billing_period=billing_period, minimum=minimum):
                membership = self._membership_5033(start)
                row = self._amend_5033(membership, billing_period, minimum)
                self.assertEqual(getdate(row.renewal_date), getdate(add_months(today(), months)))
                self.assertEqual(len(self._live_schedules_5033(membership)), 1, "a schedule started")
                self.assertEqual(getdate(row.commitment_end_date), getdate(membership.commitment_end_date))
                scheduler.process_expired_memberships()
                self.assertEqual(self._row_5033(membership).status, "Active")

    def test_between_two_other_types_the_date_stays(self):
        membership = self._membership_5033(add_months(today(), -2), "Annual")
        row = self._amend_5033(membership, "Monthly", minimum=0)
        self.assertEqual(getdate(row.renewal_date), getdate(membership.renewal_date))

    def test_a_pending_end_of_period_cancellation_keeps_its_end(self):
        membership = self._membership_5033(add_months(today(), -2), "Annual")
        cancel_membership(membership.name, today(), "5033", "End of Period")
        row = self._amend_5033(membership, "Lifetime")
        self.assertEqual(getdate(row.renewal_date), getdate(membership.renewal_date))


class TestPatch5033(LifetimeCase5033):
    """The rows of before the fix are made by writing the old dates and statuses in the database."""

    def _old_row_5033(self, start, status="Active", renewal=None, billing_period="Lifetime", **fields):
        membership = self._membership_5033(start, billing_period, **fields)
        values = {"renewal_date": renewal or add_months(start, 12), "status": status}
        frappe.db.set_value("Membership", membership.name, values)
        return membership

    def _run_5033(self):
        """Run the patch; returns what it printed."""
        with mock.patch.object(patch, "print", create=True) as printed:
            patch.execute()
        return "\n".join(str(call.args[0]) for call in printed.call_args_list)

    def test_active_ones_get_the_far_date_and_the_member_status_follows(self):
        young = self._old_row_5033(add_months(today(), -2))
        overdue = self._old_row_5033(add_months(today(), -13))  # the job has not come by yet
        frappe.db.set_value("Member", overdue.member, "membership_status", "Expired")
        modified = frappe.db.get_value("Membership", young.name, "modified")

        self._run_5033()

        for membership in (young, overdue):
            row = self._row_5033(membership)
            self.assert_far_5033(row.renewal_date)
            self.assertEqual(row.status, "Active")
            self.assertEqual(getdate(row.commitment_end_date), getdate(membership.commitment_end_date))
        self.assertEqual(frappe.db.get_value("Member", overdue.member, "membership_status"), "Active")
        self.assertEqual(frappe.db.get_value("Membership", young.name, "modified"), modified)

    def test_the_membership_status_of_a_member_changes_only_from_expired(self):
        start = add_months(today(), -2)
        for status, kept in (("Active", "Active"), ("Suspended", "Suspended")):
            membership = self._old_row_5033(start)
            frappe.db.set_value("Member", membership.member, "membership_status", status)
            self._run_5033()
            self.assert_far_5033(self._row_5033(membership).renewal_date)
            self.assertEqual(frappe.db.get_value("Member", membership.member, "membership_status"), kept)

    def test_a_member_who_has_left_gets_no_far_date(self):
        """Their membership should have been cancelled. With the far date they would be Active for 50 years."""
        for status in ("Quit", "Banned", "Deceased"):
            membership = self._old_row_5033(add_months(today(), -13))
            frappe.db.set_value("Member", membership.member, {"status": status, "membership_status": "Expired"})
            before = self._row_5033(membership)
            printed = self._run_5033()
            self.assertEqual(self._row_5033(membership), before, status)
            self.assertEqual(frappe.db.get_value("Member", membership.member, "membership_status"), "Expired")
            self.assertIn(f"{membership.name}: not changed, member {membership.member} is {status}", printed)

    def test_a_row_that_fails_is_reported_and_the_others_go_on(self):
        before, broken, after = (self._old_row_5033(add_months(today(), -2)) for _ in range(3))
        # 50 years after this is past the last date that Python knows
        frappe.db.set_value("Membership", broken.name, "start_date", "9990-01-01")
        old = self._row_5033(broken)
        printed = self._run_5033()
        for membership in (before, after):
            self.assert_far_5033(self._row_5033(membership).renewal_date)
        self.assertEqual(self._row_5033(broken), old)
        self.assertIn(f"{broken.name}: not changed, error", printed)
        self.assertTrue(frappe.db.exists("Error Log", {"method": ["like", f"%{broken.name}%"]}))

    def test_a_lock_error_stops_the_patch(self):
        self._old_row_5033(add_months(today(), -2))
        for error in (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
            with mock.patch.object(patch, "get_lifetime_renewal_date", side_effect=error):
                with self.assertRaises(error):
                    self._run_5033()

    def test_it_leaves_everything_else_alone(self):
        start = add_months(today(), -2)
        pending = self._old_row_5033(start)
        cancel = {"cancellation_date": today(), "cancellation_type": "End of Period"}
        frappe.db.set_value("Membership", pending.name, cancel)
        annual = self._old_row_5033(start, billing_period="Annual")
        cancelled = self._old_row_5033(start, status="Cancelled")
        far = self._membership_5033(add_months(today(), -30), minimum=0)
        rows = (pending, annual, cancelled, far)
        before = [self._row_5033(m) for m in rows]
        self._run_5033()
        self.assertEqual([self._row_5033(m) for m in rows], before)

    def test_expired_ones_are_listed_and_not_changed(self):
        expired = self._old_row_5033(add_months(today(), -13), status="Expired")
        renewed = self._old_row_5033(add_months(today(), -20), status="Expired")
        new = self._membership_5033(
            add_months(today(), -1), "Annual", member=frappe.get_doc("Member", renewed.member)
        )
        gone = self._old_row_5033(add_months(today(), -20), status="Expired")
        frappe.db.set_value("Member", gone.member, "status", "Quit")
        cancelled = self._old_row_5033(add_months(today(), -20), status="Expired")
        frappe.db.set_value("Membership", cancelled.name, "cancellation_date", add_months(today(), -9))
        ended = self._old_row_5033("2018-01-01", status="Expired", clock=today())
        frappe.db.set_value("Membership", ended.name, "procurios_membership_id", "9005033")
        rows = (expired, renewed, new, gone, cancelled, ended)
        before = [self._row_5033(m) for m in rows]

        lines = self._run_5033().splitlines()

        self.assertEqual([self._row_5033(m) for m in rows], before)

        def line(membership):
            return next((text for text in lines if membership.name in text), None)

        self.assertIn("member status Active", line(expired))
        self.assertIn("no other active membership", line(expired))
        self.assertIn(new.name, line(renewed))
        self.assertIn("member status Quit", line(gone))
        self.assertIsNone(line(cancelled), "that one ended because of a cancellation")
        self.assertIsNone(line(ended), "the import file said that it had ended")
        logged = frappe.get_all("Error Log", {"method": patch.LOG_TITLE}, pluck="error")
        self.assertTrue(any(expired.name in text for text in logged), "the list can be found later")

    def test_counts_come_first_and_a_second_run_changes_nothing(self):
        membership = self._old_row_5033(add_months(today(), -2))
        first = self._run_5033().splitlines()
        self.assertRegex(first[0], r"^#5033: [1-9]\d* active Lifetime membership\(s\) with a renewal date")
        date = self._row_5033(membership).renewal_date
        second = self._run_5033().splitlines()
        self.assertRegex(second[0], r"^#5033: 0 active Lifetime")
        self.assertEqual(self._row_5033(membership).renewal_date, date)
