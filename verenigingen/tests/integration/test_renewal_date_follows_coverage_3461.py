# -*- coding: utf-8 -*-
"""
#3461: Membership.renewal_date was set once (start + one period) and never moved, so the expiry job expired
the Membership of a member whose dues were paid for a later period, and the dues schedule then refused to
invoice them (eligibility needs an Active membership). Ruling: when a membership invoice is submitted,
renewal_date = max(renewal_date, custom_coverage_end_date + 1).

Real flow: submit_short_application -> confirm -> approve_application (year-1 invoice) -> the dues
schedule's own generate_invoice() (year-2 invoice) -> the real expiry job. Stated shortcut: the clock is
patched in scheduler.today (the expiry job's own binding) to stand in for a year passing; no invoice is
fabricated.
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.tests.integration.test_fixed_date_billing_3450 import FixedDateCase
from verenigingen.verenigingen.doctype.membership import membership as membership_module, scheduler

SCHEDULER_TODAY = "verenigingen.verenigingen.doctype.membership.scheduler.today"


class TestRenewalDateFollowsCoverage(FixedDateCase):
    def _member_paid_for_year_one(self):
        """A member approved with the anchor 45 days back: the year-1 invoice is paid-for coverage
        anchor -> anchor + 1 year - 1 day, the renewal date a year from approval."""
        anchor = self._anchor_in(-45)
        door, template = self._fixed_door(anchor)
        _application, result = self._apply_and_approve(door, template)
        self.assertFalse(result["invoice_failed"], result)
        membership = self._membership_of(result["member"])
        return result["member"], anchor, membership

    def _membership_of(self, member):
        return frappe.get_doc("Membership", frappe.db.get_value("Member", member, "current_membership_plan"))

    def _renewal_of(self, membership_name):
        return getdate(frappe.db.get_value("Membership", membership_name, "renewal_date"))

    def _membership_status_of(self, membership_name):
        return frappe.db.get_value("Membership", membership_name, "status")

    def _year_two_invoice(self, member):
        schedule = self._fixed_schedule(member)
        invoice = schedule.generate_invoice()
        self.assertTrue(invoice, "the schedule generated no year-2 invoice")
        self.track_doc("Sales Invoice", invoice.name)
        return frappe.get_doc("Sales Invoice", invoice.name)

    def _expire_as_of(self, day):
        # The job commits; suppressed, as a future "today" would expire every membership on the site.
        with patch(SCHEDULER_TODAY, return_value=str(day)), patch.object(frappe.db, "commit"):
            return scheduler._process_expired_memberships_impl()

    # -- the defect ----------------------------------------------------------------------------------

    def test_a_paid_year_two_keeps_the_membership_active_past_the_old_renewal_date(self):
        member, _anchor, membership = self._member_paid_for_year_one()
        old_renewal = getdate(membership.renewal_date)
        invoice = self._year_two_invoice(member)
        self.assertEqual(invoice.docstatus, 1)
        paid_until = getdate(invoice.custom_coverage_end_date)
        self.assertGreater(paid_until, old_renewal, "fixture: year 2 must reach beyond the old renewal date")

        self.assertEqual(self._renewal_of(membership.name), add_days(paid_until, 1))

        self._expire_as_of(add_days(old_renewal, 1))
        self.assertEqual(self._membership_status_of(membership.name), "Active", "paid coverage must not expire")
        schedule = self._fixed_schedule(member)
        self.assertTrue(schedule.validate_member_eligibility_for_invoice(), "year 3 must stay billable")

    def test_the_membership_does_expire_once_paid_coverage_has_run_out(self):
        member, _anchor, membership = self._member_paid_for_year_one()
        invoice = self._year_two_invoice(member)

        self._expire_as_of(add_days(getdate(invoice.custom_coverage_end_date), 2))

        self.assertEqual(self._membership_status_of(membership.name), "Expired")

    # -- controls ------------------------------------------------------------------------------------

    def test_without_a_further_invoice_the_membership_expires_at_its_renewal_date(self):
        member, _anchor, membership = self._member_paid_for_year_one()
        renewal = self._renewal_of(membership.name)

        self._expire_as_of(add_days(renewal, 1))

        self.assertEqual(self._membership_status_of(membership.name), "Expired")

    def test_an_invoice_covering_less_than_the_renewal_date_does_not_shorten_it(self):
        """The approval invoice's coverage ends BEFORE the renewal date (anchor 45 days back): a real row
        for the wrong 'plain assignment' fix to shorten."""
        member, _anchor, membership = self._member_paid_for_year_one()
        [invoice] = self._fixed_invoices(member)

        self.assertLess(add_days(getdate(invoice.custom_coverage_end_date), 1), getdate(membership.renewal_date))
        self.assertEqual(self._renewal_of(membership.name), getdate(membership.renewal_date))
        self.assertEqual(getdate(membership.renewal_date), getdate(frappe.db.get_value("Membership", membership.name, "renewal_date")))

    def test_a_cancelled_invoice_is_not_rolled_back_or_counted_twice(self):
        """Characterisation only: the ruling names no rollback rule, so cancelling year 2 leaves the extended date."""
        member, _anchor, membership = self._member_paid_for_year_one()
        invoice = self._year_two_invoice(member)
        extended = self._renewal_of(membership.name)
        invoice.cancel()
        self.assertEqual(self._renewal_of(membership.name), extended)

    # -- End-of-Period cancellation uses renewal_date as its end -------------------------------------

    def test_an_end_of_period_cancellation_runs_to_the_paid_coverage_end(self):
        member, _anchor, membership = self._member_paid_for_year_one()
        invoice = self._year_two_invoice(member)
        paid_until = getdate(invoice.custom_coverage_end_date)

        membership_module.cancel_membership(
            membership.name, today(), "moving", "End of Period"
        )

        self.assertEqual(self._membership_status_of(membership.name), "Active")
        self.assertEqual(self._renewal_of(membership.name), add_days(paid_until, 1))

    def test_a_pending_end_of_period_cancellation_still_ends_at_the_old_renewal_date(self):
        """Cancel FIRST, then the schedule invoices year 2 anyway (#3598 is that, separately): the invoice
        must not push out the date the cancellation ends at, or the membership never ends."""
        member, _anchor, membership = self._member_paid_for_year_one()
        old_renewal = self._renewal_of(membership.name)
        membership_module.cancel_membership(membership.name, today(), "moving", "End of Period")

        invoice = self._year_two_invoice(member)

        self.assertGreater(add_days(getdate(invoice.custom_coverage_end_date), 1), old_renewal)
        self.assertEqual(self._renewal_of(membership.name), old_renewal)
        self._expire_as_of(add_days(old_renewal, 1))
        self.assertEqual(self._membership_status_of(membership.name), "Expired")

    # -- which membership ----------------------------------------------------------------------------

    def test_an_invoice_without_a_membership_link_extends_the_members_single_active_membership(self):
        from verenigingen.services.billing.sales_invoice_hooks import extend_membership_renewal_on_submit

        member, _anchor, membership = self._member_paid_for_year_one()
        invoice = self._year_two_invoice(member)
        old_renewal = getdate(membership.renewal_date)
        frappe.db.set_value("Membership", membership.name, "renewal_date", old_renewal)
        invoice.membership = None  # in memory: the link the dues generator only sets when the member has a plan

        extend_membership_renewal_on_submit(invoice)

        self.assertEqual(self._renewal_of(membership.name), add_days(getdate(invoice.custom_coverage_end_date), 1))

    def test_an_expired_membership_is_not_revived_by_a_late_invoice(self):
        from verenigingen.services.billing.sales_invoice_hooks import extend_membership_renewal_on_submit

        member, _anchor, membership = self._member_paid_for_year_one()
        invoice = self._year_two_invoice(member)
        old_renewal = getdate(membership.renewal_date)
        frappe.db.set_value("Membership", membership.name, {"renewal_date": old_renewal, "status": "Expired"})

        extend_membership_renewal_on_submit(invoice)

        self.assertEqual(self._renewal_of(membership.name), old_renewal)

    # -- skip paths: guards, ambiguity, a non-live link ----------------------------------------------

    def _extend_with(self, invoice, **overrides):
        """Run the hook on the year-2 invoice (in memory altered) with renewal_date back at its old value;
        return (old renewal, renewal afterwards)."""
        from verenigingen.services.billing.sales_invoice_hooks import extend_membership_renewal_on_submit

        membership = invoice.membership
        old = self._reset_renewal(membership)
        for key, value in overrides.items():
            invoice.set(key, value)
        extend_membership_renewal_on_submit(invoice)
        return old, self._renewal_of(membership)

    def _reset_renewal(self, membership_name):
        member = frappe.db.get_value("Membership", membership_name, "member")
        start = frappe.db.get_value("Membership", membership_name, "start_date")
        old = getdate(frappe.utils.add_months(start, 12))
        frappe.db.set_value("Membership", membership_name, "renewal_date", old, update_modified=False)
        self.assertTrue(member)
        return old

    def _second_membership(self, membership, status="Active"):
        """A second submitted Membership of the same member (inserted directly: the controller refuses a second live one)."""
        copy = frappe.copy_doc(membership)
        copy.name = f"{membership.name}-2-{frappe.generate_hash(length=4)}"
        copy.docstatus = 1
        copy.status = status
        copy.db_insert()
        self.track_doc("Membership", copy.name)
        return copy.name

    def _logged_for(self, invoice):
        return frappe.get_all(
            "Error Log", {"method": ["like", f"Membership renewal not extended for {invoice.name}%"]}, pluck="name"
        )

    def test_a_non_membership_invoice_extends_nothing(self):
        member, _a, membership = self._member_paid_for_year_one()
        invoice = self._year_two_invoice(member)
        old, after = self._extend_with(invoice, is_membership_invoice=0)
        self.assertEqual(after, old)

    def test_a_credit_note_extends_nothing(self):
        member, _a, membership = self._member_paid_for_year_one()
        invoice = self._year_two_invoice(member)
        old, after = self._extend_with(invoice, is_return=1)
        self.assertEqual(after, old)

    def test_an_invoice_without_coverage_extends_nothing(self):
        member, _a, membership = self._member_paid_for_year_one()
        invoice = self._year_two_invoice(member)
        old, after = self._extend_with(invoice, custom_coverage_end_date=None)
        self.assertEqual(after, old)

    def test_several_active_memberships_and_no_link_extend_none_of_them_and_say_so(self):
        self.expectErrorLog("Membership renewal not extended")
        member, _a, membership = self._member_paid_for_year_one()
        invoice = self._year_two_invoice(member)
        other = self._second_membership(membership)
        invoice.membership = membership.name  # _extend_with reads it, then the link is dropped
        old, after = self._extend_with(invoice, membership=None)
        # the second row is a copy, so it carries the same renewal date as the reset one
        self.assertEqual(after, old)
        self.assertEqual(self._renewal_of(other), getdate(frappe.db.get_value("Membership", other, "renewal_date")))
        self.assertLess(self._renewal_of(other), add_days(getdate(invoice.custom_coverage_end_date), 1))
        self.assertTrue(self._logged_for(invoice))

    def test_an_invoice_linked_to_an_expired_membership_leaves_the_members_live_one_alone_and_says_so(self):
        self.expectErrorLog("Membership renewal not extended")
        member, _a, membership = self._member_paid_for_year_one()
        invoice = self._year_two_invoice(member)
        expired = self._second_membership(membership, status="Expired")
        old = self._reset_renewal(membership.name)
        frappe.db.set_value("Membership", expired, "renewal_date", old, update_modified=False)
        invoice.membership = expired
        from verenigingen.services.billing.sales_invoice_hooks import extend_membership_renewal_on_submit

        extend_membership_renewal_on_submit(invoice)

        self.assertEqual(self._renewal_of(membership.name), old, "the live membership is not the one invoiced")
        self.assertEqual(self._renewal_of(expired), old)
        self.assertTrue(self._logged_for(invoice))
