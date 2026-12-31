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

    # ------------------------------------------------------------- #4456

    def test_draft_membership_submitted_by_the_action_is_reported_success(self):
        monthly = self.create_test_membership_type(is_active=1, billing_period="Monthly")
        member = self._bare_active_member_4456()
        draft = self.create_test_membership(member=member.name, membership_type=monthly.name)
        self.assertEqual(frappe.db.get_value("Membership", draft.name, "docstatus"), 0)

        entry, result = self._entry_4456(member)

        rows = self._schedule_rows_4456(member)
        self.assertEqual(len(rows), 1, "the membership's on_submit hook builds exactly one schedule")
        self.assertEqual(rows[0].membership, draft.name)
        self.assertTrue(entry["success"], entry)
        self.assertEqual(entry["schedule"], rows[0].name)
        self.assertEqual(result["success_count"], 1)

    def test_new_membership_created_by_the_action_is_reported_success(self):
        self.create_test_membership_type(is_active=1, billing_period="Monthly", default_for_new_members=1)
        member = self._bare_active_member_4456()

        entry, result = self._entry_4456(member)

        membership = frappe.get_doc("Membership", {"member": member.name, "docstatus": 1})
        rows = self._schedule_rows_4456(member)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].membership, membership.name)
        self.assertTrue(entry["success"], entry)
        self.assertEqual(entry["schedule"], rows[0].name)
        self.assertEqual(result["success_count"], 1)

    def test_schedule_not_created_by_this_submit_is_still_refused(self):
        """Control: a schedule that belongs to ANOTHER membership (created by someone else
        between the caller's check and ours) must not be claimed as this action's work.

        Probe shortcut: ``_create_membership_and_schedule`` is called directly with an
        Active schedule already in place, because the public action's own pre-check
        returns before reaching it for such a member.
        """
        monthly = self.create_test_membership_type(is_active=1, billing_period="Monthly")
        member = self._bare_active_member_4456()
        other = self.create_test_membership(member=member.name, membership_type=monthly.name)
        other.submit()
        self.track_doc("Membership", other.name)
        rows = self._schedule_rows_4456(member)
        self.assertEqual(len(rows), 1, "precondition: the other membership's schedule exists")
        # The member's active membership is `other`; make the action use a NEW one.
        frappe.db.set_value("Membership", other.name, "status", "Expired")

        info = report._membership_type_dues_info(monthly.name)
        entry = report._create_membership_and_schedule(member.name, frappe.get_doc("Member", member.name), info)

        self.assertFalse(entry["success"], entry)
        self.assertIn("already exists", entry["message"])
        self.assertEqual(len(self._schedule_rows_4456(member)), 1)

    def test_existing_active_membership_still_gets_its_schedule_from_the_action(self):
        """Control: no submit happens, so the action's own block builds the schedule."""
        monthly = self.create_test_membership_type(is_active=1, billing_period="Monthly")
        member = self._bare_active_member_4456()
        membership = self.create_test_membership(member=member.name, membership_type=monthly.name)
        membership.flags.skip_dues_schedule_creation = True
        membership.submit()
        self.track_doc("Membership", membership.name)
        self.assertEqual(self._schedule_rows_4456(member), [])

        entry, _ = self._entry_4456(member)

        self.assertTrue(entry["success"], entry)
        self.assertIn("Created membership and monthly schedule", entry["message"])
        self.assertEqual(len(self._schedule_rows_4456(member)), 1)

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

    # ------------------------------------------------------ r2: truthful result (#4450)

    def _draft_entry_4456(self, billing_period, template_frequency=None):
        membership_type = self.create_test_membership_type(is_active=1, billing_period=billing_period)
        if template_frequency:  # staff changed the template
            template = frappe.get_doc("Membership Dues Schedule", membership_type.dues_schedule_template)
            template.billing_frequency = template_frequency
            template.save()
        member = self._bare_active_member_4456()
        self.create_test_membership(member=member.name, membership_type=membership_type.name)
        entry, _result = self._entry_4456(member)
        return entry, self._schedule_rows_4456(member)[0]

    def test_quarterly_draft_built_as_annual_by_the_hook_says_so(self):
        entry, schedule = self._draft_entry_4456("Quarterly", template_frequency="Annual")

        self.assertTrue(entry["success"], entry)
        self.assertEqual(schedule.billing_frequency, "Annual", "precondition: the frequency of the template")
        self.assertTrue(entry.get("warning"), entry)
        self.assertIn("Annual", entry["message"])
        self.assertIn("Quarterly", entry["message"])
        self.assertIn("#4450", entry["message"])

    def test_draft_built_by_the_hook_on_the_types_own_period_carries_no_warning(self):
        for period in ("Annual", "Quarterly"):
            with self.subTest(billing_period=period):
                entry, schedule = self._draft_entry_4456(period)

                self.assertTrue(entry["success"], entry)
                self.assertEqual(schedule.billing_frequency, period)
                self.assertFalse(entry.get("warning"), entry)
                self.assertNotIn("#4450", entry["message"])
