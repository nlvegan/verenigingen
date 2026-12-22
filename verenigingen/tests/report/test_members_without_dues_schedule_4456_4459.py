"""
#4456: the "create schedule" action reported a member FAILED ("Schedule already
exists ... Another process may have created it") when the membership it had just
submitted had created the schedule itself through Membership.on_submit.

#4459: for a Custom billing period the action's own schedule block never copied the
type's ``billing_period_in_months`` onto the schedule, so the schedule's own
validation refused it ("Custom frequency number must be a positive integer").

Everything runs through the real whitelisted action ``fix_member_schedule_issues``
against real rows. No fault is injected.
"""

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.report.members_without_dues_schedule import (
    members_without_dues_schedule as report,
)


class TestCreateScheduleReporting4456And4459(VereningingenTestCase):
    def _bare_active_member_4456(self):
        member = self.create_test_member(
            first_name="Rep",
            last_name=f"Ort{frappe.generate_hash(length=4)}",
            email=f"report4456.{frappe.generate_hash(length=6)}@test.invalid",
            status="Active",
            auto_create_customer=True,
        )
        member.reload()
        self.assertTrue(member.customer, "the action refuses a member without a customer")
        return member

    def _schedule_rows_4456(self, member):
        return frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member.name, "status": "Active", "is_template": 0},
            fields=["name", "membership", "billing_frequency", "custom_frequency_number", "custom_frequency_unit"],
        )

    def _entry_4456(self, member):
        result = report.fix_member_schedule_issues([member.name])
        self.assertTrue(result["success"], result)
        return next(r for r in result["results"] if r["member"] == member.name), result

    # ------------------------------------------------------------- #4459

    def _custom_type_4459(self, months):
        return self.create_test_membership_type(
            is_active=1, billing_period="Custom", billing_period_in_months=months
        )

    def test_custom_period_type_gets_a_schedule_with_its_months(self):
        custom = self._custom_type_4459(3)
        member = self._bare_active_member_4456()
        membership = self.create_test_membership(member=member.name, membership_type=custom.name)
        membership.flags.skip_dues_schedule_creation = True
        membership.submit()
        self.track_doc("Membership", membership.name)

        entry, _ = self._entry_4456(member)

        self.assertTrue(entry["success"], entry)
        rows = self._schedule_rows_4456(member)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].billing_frequency, "Custom")
        self.assertEqual(rows[0].custom_frequency_number, 3)
        self.assertEqual(rows[0].custom_frequency_unit, "Months")

    def test_custom_months_come_from_the_type_not_a_constant(self):
        custom = self._custom_type_4459(7)
        member = self._bare_active_member_4456()
        membership = self.create_test_membership(member=member.name, membership_type=custom.name)
        membership.flags.skip_dues_schedule_creation = True
        membership.submit()
        self.track_doc("Membership", membership.name)

        self._entry_4456(member)

        self.assertEqual(self._schedule_rows_4456(member)[0].custom_frequency_number, 7)

    def test_non_custom_type_schedule_carries_no_custom_frequency(self):
        """Control: a Quarterly type must not pick up a custom number."""
        quarterly = self.create_test_membership_type(is_active=1, billing_period="Quarterly")
        member = self._bare_active_member_4456()
        membership = self.create_test_membership(member=member.name, membership_type=quarterly.name)
        membership.flags.skip_dues_schedule_creation = True
        membership.submit()
        self.track_doc("Membership", membership.name)

        entry, _ = self._entry_4456(member)

        self.assertTrue(entry["success"], entry)
        row = self._schedule_rows_4456(member)[0]
        self.assertEqual(row.billing_frequency, "Quarterly")
        self.assertFalse(row.custom_frequency_number)
