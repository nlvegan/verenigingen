# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""Stopping a dues schedule never fails on a minimum that was raised later (#4965).

Each member pays 8.00 through a real application and approval; then the minimum of the type and of its
template goes from 5.00 to 10.00. Setting a rate, and starting again, are still checked.
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, flt, today

from verenigingen.repositories.dues_schedule_repository import DuesScheduleRepository
from verenigingen.services.billing import sepa_return_dunning_service as dunning
from verenigingen.services.billing.dues_schedule_lifecycle_service import get_dues_schedule_lifecycle_service
from verenigingen.services.termination.termination_utils import validate_termination_readiness
from verenigingen.tests.integration.test_rejoin_keeps_price_per_period_4908 import SCHEDULE, Rejoin4908
from verenigingen.tests.support.termination_request import execute_real_termination
from verenigingen.utils.exceptions import InvalidStatusTransitionError
from verenigingen.verenigingen.doctype.membership.membership import (
    cancel_dues_schedule_if_end_of_period_cancelled,
    cancel_membership,
)

BELOW = r"Dues rate \(€8.00\) cannot be less than minimum amount \(€10.00\). Enter a dues rate of at least €10.00"
STOPPED = ("Paused", "Suspended", "Grace Period", "Payment Plan Active")


class StopSchedule4965(Rejoin4908):
    def _pays_eight_4965(self, status="Active", **values):
        """Returns (member, membership, schedule); the schedule is below the minimum of today."""
        self.email = self._fresh_applicant_email()
        self.monthly = self._type_4908("Monthly 4965", "Monthly", 15, minimum=5)
        member = self._approve_as(self._apply_4908(self.monthly, 8))["member"]
        self.raise_minimum_4908(self.monthly)
        schedule = frappe.db.get_value(SCHEDULE, {"member": member, "is_template": 0})
        # Shortcut: stopped before the minimum was raised, or broken data
        frappe.db.set_value(SCHEDULE, schedule, {"status": status, **values})
        return member, frappe.db.get_value("Membership", {"member": member, "docstatus": 1}), schedule

    def _save_4965(self, schedule, user=None, **values):
        """Staff on the form of the schedule."""
        with self.as_user(user or self.admin_user.email):
            doc = frappe.get_doc(SCHEDULE, schedule)
            doc.update(values)
            doc.save()

    def assert_schedule_4965(self, schedule, status, rate=8):
        row = frappe.db.get_value(SCHEDULE, schedule, ["status", "dues_rate"], as_dict=True)
        self.assertEqual((row.status, flt(row.dues_rate)), (status, rate))


class TestStopping4965(StopSchedule4965):
    def test_a_membership_can_be_cancelled(self):
        def staff(membership):
            cancel_membership(membership, today(), "asked by phone", "Immediate")

        def cancel_button(membership):
            frappe.get_doc("Membership", membership).cancel()

        def daily_job_after_the_period(membership):
            ended = {"cancellation_type": "End of Period", "cancellation_date": add_days(today(), -1)}
            frappe.db.set_value("Membership", membership, {**ended, "renewal_date": add_days(today(), -1)})
            cancel_dues_schedule_if_end_of_period_cancelled(frappe.get_doc("Membership", membership))

        for route in (staff, cancel_button, daily_job_after_the_period):
            with self.subTest(route=route.__name__):
                member, membership, schedule = self._pays_eight_4965()
                route(membership)
                self.assert_schedule_4965(schedule, "Cancelled")
                self.assertFalse(frappe.get_doc(SCHEDULE, schedule).can_generate_invoice()[0])
                self.assertEqual(frappe.db.count("Sales Invoice", {"member": member}), 0)

    def test_a_termination_stops_the_schedule(self):
        for status in ("Active", *STOPPED):
            with self.subTest(status=status):
                member, membership, schedule = self._pays_eight_4965(status)
                self._leave_4908(member)
                self.assert_schedule_4965(schedule, "Cancelled")
                self.assertEqual(frappe.db.get_value("Membership", membership, "status"), "Cancelled")

    def test_a_termination_stops_it_also_after_the_membership_expired(self):
        for status in ("Active", *STOPPED):
            with self.subTest(status=status):
                member, membership, schedule = self._pays_eight_4965(status)
                # Shortcut: what the daily job writes at the end of the period
                ended = {"status": "Expired", "commitment_end_date": add_days(today(), -60)}
                frappe.db.set_value("Membership", membership, ended)
                impact = validate_termination_readiness(member)["impact"]
                self.assertEqual(impact["active_dues_schedules"], 1, "the dialog ticks the box from this")
                execute_real_termination(self, member, today())
                self.assert_schedule_4965(schedule, "Cancelled")
                self.assertEqual(frappe.db.get_value("Member", member, "status"), "Quit")

    def test_staff_can_stop_it_on_the_form(self):
        for status in (*STOPPED, "Cancelled"):
            with self.subTest(status=status):
                schedule = self._pays_eight_4965()[2]
                self._save_4965(schedule, status=status)
                self.assert_schedule_4965(schedule, status)

    def test_the_services_can_stop_it(self):
        lifecycle = get_dues_schedule_lifecycle_service()
        routes = {
            "Paused": lambda name: lifecycle.pause_schedule(frappe.get_doc(SCHEDULE, name), "a break"),
            "Cancelled": lambda name: lifecycle.cancel_schedule(frappe.get_doc(SCHEDULE, name), "left"),
        }
        for status, route in routes.items():
            with self.subTest(status=status):
                schedule = self._pays_eight_4965()[2]
                route(schedule)
                self.assert_schedule_4965(schedule, status)
        schedule = self._pays_eight_4965()[2]
        self.assertTrue(DuesScheduleRepository().pause_schedule(schedule, reason="a break").success)
        self.assert_schedule_4965(schedule, "Paused")

    def test_a_returned_collection_is_counted_and_stops_it(self):
        schedule = self._pays_eight_4965()[2]
        for number in (1, 2):
            self.assertEqual(dunning._count_failure(schedule, f"return {number}", "MS03"), dunning.COUNTED)
        self.assert_schedule_4965(schedule, "Grace Period")
        self.assertEqual(frappe.db.get_value(SCHEDULE, schedule, "consecutive_failures"), 2)

    def test_other_faults_do_not_keep_it_running_either(self):
        faults = {
            "dates": {"last_invoice_date": today(), "next_invoice_date": add_days(today(), -3)},
            "custom frequency": {"billing_frequency": "Custom", "custom_frequency_number": 0},
        }
        for fault, values in faults.items():
            for status in ("Paused", "Cancelled"):
                with self.subTest(fault=fault, status=status):
                    schedule = self._pays_eight_4965(**values)[2]
                    self._save_4965(schedule, status=status)
                    self.assert_schedule_4965(schedule, status)
        with self.subTest(fault="no active membership"):
            membership, schedule = self._pays_eight_4965()[1:]
            frappe.db.set_value("Membership", membership, "status", "Expired")
            self._save_4965(schedule, status="Suspended")
            self.assert_schedule_4965(schedule, "Suspended")

    def test_two_running_schedules_with_different_frequencies_can_be_stopped(self):
        _member, membership, schedule = self._pays_eight_4965()
        extra = frappe.copy_doc(frappe.get_doc(SCHEDULE, schedule))
        extra.update({"schedule_name": f"Extra 4965 {schedule}", "status": "Cancelled", "dues_rate": 12})
        extra.insert()
        # Shortcut: two that run at the same time are data from before the check
        frappe.db.set_value(SCHEDULE, extra.name, {"status": "Active", "billing_frequency": "Annual"})
        self._save_4965(schedule, status="Paused")
        cancel_membership(membership, today(), "asked by phone", "Immediate")
        self.assert_schedule_4965(schedule, "Cancelled")
        self.assert_schedule_4965(extra.name, "Cancelled", 12)


class TestStillChecked4965(StopSchedule4965):
    def test_a_rate_below_the_minimum_is_refused(self):
        for values in ({"dues_rate": 7}, {"dues_rate": 7, "status": "Paused"}):
            with self.subTest(values=values):
                schedule = self._pays_eight_4965()[2]
                with self.assertRaisesRegex(frappe.ValidationError, "at least €10.00"):
                    self._save_4965(schedule, **values)
                self.assert_schedule_4965(schedule, "Active")

    def test_another_agreement_is_checked_also_while_stopping(self):
        for values in ({"membership_type": self.yearly.name}, {"billing_frequency": "Custom"}, {"member": None}):
            with self.subTest(values=values):
                schedule = self._pays_eight_4965()[2]
                frappe.db.set_value(SCHEDULE, self.yearly.dues_schedule_template, "minimum_amount", 10)
                with self.assertRaises(frappe.ValidationError):
                    self._save_4965(schedule, status="Paused", **values)
                self.assert_schedule_4965(schedule, "Active")

    def test_a_template_and_a_new_schedule_are_checked_whatever_the_status(self):
        member, _membership, schedule = self._pays_eight_4965()
        template = self.monthly.dues_schedule_template
        with self.assertRaisesRegex(frappe.ValidationError, "cannot have a specific member"):
            self._save_4965(template, status="Paused", member=member)
        with self.assertRaisesRegex(frappe.ValidationError, "cannot reference other templates"):
            self._save_4965(template, status="Paused", template_reference=self.yearly.dues_schedule_template)
        new = frappe.copy_doc(frappe.get_doc(SCHEDULE, schedule))
        new.update({"schedule_name": f"New 4965 {member}", "status": "Cancelled"})
        with self.assertRaisesRegex(frappe.ValidationError, BELOW):
            new.insert()

    def test_starting_again_needs_the_minimum(self):
        """The rule of before #4965, kept: staff first agree on a new rate."""
        for status in ("Paused", "Suspended", "Payment Plan Active"):
            with self.subTest(status=status):
                schedule = self._pays_eight_4965(status)[2]
                with self.assertRaisesRegex(frappe.ValidationError, BELOW):
                    self._save_4965(schedule, status="Active")
                self.assert_schedule_4965(schedule, status)
                self._save_4965(schedule, status="Active", dues_rate=10)
                self.assert_schedule_4965(schedule, "Active", 10)

    def test_a_member_still_cannot_stop_their_own_schedule(self):
        member, _membership, schedule = self._pays_eight_4965()
        user = f"own_4965_{frappe.generate_hash(length=6)}@example.com"
        self.create_test_user(user, roles=["Verenigingen Member"])
        frappe.db.set_value("Member", member, "user", user)
        with self.assertRaisesRegex(frappe.ValidationError, "(?i)status"):
            self._save_4965(schedule, user=user, status="Cancelled")
        self.assert_schedule_4965(schedule, "Active")

    def test_a_cancelled_schedule_stays_cancelled(self):
        schedule = self._pays_eight_4965("Cancelled")[2]
        with self.assertRaises(InvalidStatusTransitionError):
            self._save_4965(schedule, status="Paused")

    def test_leaving_suspended_clears_the_mark_of_dunning(self):
        schedule = self._pays_eight_4965("Suspended", suspended_by_dunning=1)[2]
        self._save_4965(schedule, status="Cancelled")
        self.assertEqual(frappe.db.get_value(SCHEDULE, schedule, "suspended_by_dunning"), 0)


class TestMessage4965(StopSchedule4965):
    def test_what_the_message_tells_staff_to_do_works(self):
        _member, membership, schedule = self._pays_eight_4965()
        with patch(
            "verenigingen.services.termination.termination_integration.cancel_dues_schedule_safe", return_value=False
        ), self.assertRaisesRegex(frappe.ValidationError, f"{schedule}.*set its status to Cancelled and save it"):
            cancel_membership(membership, today(), "asked by phone", "Immediate")
        self._save_4965(schedule, status="Cancelled")
        cancel_membership(membership, today(), "asked by phone", "Immediate")
        self.assertEqual(frappe.db.get_value("Membership", membership, "status"), "Cancelled")
