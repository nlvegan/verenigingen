"""
#4458 (maintainer ruling 2026-12-22): when a member has both a DRAFT and a non-active
submitted (Expired) membership, the "create schedule" action uses the DRAFT; it
creates a new membership only when there is no draft.

Runs the real whitelisted action ``fix_member_schedule_issues`` on real rows. The
expired membership is made by submitting a membership and then setting its status
(``db.set_value``): a probe shortcut for the lapse a real renewal run would write.
"""

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.report.members_without_dues_schedule import (
    members_without_dues_schedule as report,
)


class TestCreateScheduleUsesDraft4458(VereningingenTestCase):
    def _member_4458(self):
        member = self.create_test_member(
            first_name="Dra",
            last_name=f"Ft{frappe.generate_hash(length=4)}",
            email=f"draft4458.{frappe.generate_hash(length=6)}@test.invalid",
            status="Active",
            auto_create_customer=True,
        )
        member.reload()
        self.assertTrue(member.customer)
        return member

    def _expired_membership_4458(self, member, membership_type):
        membership = self.create_test_membership(member=member.name, membership_type=membership_type.name)
        membership.flags.skip_dues_schedule_creation = True
        membership.submit()
        self.track_doc("Membership", membership.name)
        frappe.db.set_value("Membership", membership.name, "status", "Expired")
        return membership

    def _run_4458(self, expired_period, draft_period):
        default_type = self.create_test_membership_type(
            is_active=1, billing_period="Monthly", default_for_new_members=1
        )
        expired_type = self.create_test_membership_type(is_active=1, billing_period=expired_period)
        draft_type = self.create_test_membership_type(is_active=1, billing_period=draft_period)
        member = self._member_4458()
        # The expired one is written LAST: get_all's default order is `modified desc`,
        # which is what put it first in the #4458 probe.
        draft = self.create_test_membership(member=member.name, membership_type=draft_type.name)
        expired = self._expired_membership_4458(member, expired_type)
        self.assertEqual(frappe.db.get_value("Membership", draft.name, "docstatus"), 0)

        result = report.fix_member_schedule_issues([member.name])

        self.assertTrue(result["success"], result)
        entry = next(r for r in result["results"] if r["member"] == member.name)
        return member, default_type, expired, draft, draft_type, entry

    def _assert_draft_used_4458(self, member, default_type, expired, draft, entry):
        self.assertEqual(frappe.db.get_value("Membership", draft.name, "docstatus"), 1, entry)
        self.assertEqual(frappe.db.get_value("Membership", draft.name, "status"), "Active")
        submitted = frappe.get_all("Membership", filters={"member": member.name, "docstatus": 1}, pluck="name")
        self.assertEqual(
            sorted(submitted),
            sorted([expired.name, draft.name]),
            "no new membership may be created while a draft exists",
        )
        self.assertFalse(
            frappe.db.exists("Membership", {"member": member.name, "membership_type": default_type.name}),
            "the default-type membership must not be created",
        )

    def test_draft_annual_with_expired_lifetime_submits_the_draft(self):
        member, default_type, expired, draft, draft_type, entry = self._run_4458("Lifetime", "Annual")

        self._assert_draft_used_4458(member, default_type, expired, draft, entry)
        schedule = frappe.db.get_value(
            "Membership Dues Schedule",
            {"member": member.name, "status": "Active", "is_template": 0},
            ["membership", "membership_type"],
            as_dict=True,
        )
        self.assertIsNotNone(schedule, "the Annual draft must end up with its schedule")
        self.assertEqual(schedule.membership, draft.name)
        self.assertEqual(schedule.membership_type, draft_type.name)

    def test_draft_lifetime_with_expired_annual_submits_the_draft_and_makes_no_schedule(self):
        member, default_type, expired, draft, draft_type, entry = self._run_4458("Annual", "Lifetime")

        self._assert_draft_used_4458(member, default_type, expired, draft, entry)
        self.assertTrue(entry.get("skipped"), entry)
        self.assertFalse(
            frappe.db.exists("Membership Dues Schedule", {"member": member.name, "status": "Active"}),
            "a Lifetime membership is not billed (#4022)",
        )

    def test_no_draft_still_creates_a_new_default_membership(self):
        """Control: with only an Expired membership and no draft a new one is created."""
        default_type = self.create_test_membership_type(
            is_active=1, billing_period="Monthly", default_for_new_members=1
        )
        expired_type = self.create_test_membership_type(is_active=1, billing_period="Annual")
        member = self._member_4458()
        expired = self._expired_membership_4458(member, expired_type)

        result = report.fix_member_schedule_issues([member.name])

        self.assertTrue(result["success"], result)
        new_membership = frappe.db.get_value(
            "Membership",
            {"member": member.name, "docstatus": 1, "name": ["!=", expired.name]},
            "membership_type",
        )
        self.assertEqual(new_membership, default_type.name)

    def test_with_two_drafts_the_newest_is_submitted_and_the_older_is_named(self):
        self.create_test_membership_type(is_active=1, billing_period="Monthly", default_for_new_members=1)
        membership_type = self.create_test_membership_type(is_active=1, billing_period="Annual")
        member = self._member_4458()
        older = self.create_test_membership(member=member.name, membership_type=membership_type.name)
        newer = self.create_test_membership(member=member.name, membership_type=membership_type.name)
        frappe.db.set_value("Membership", older.name, "creation", "2020-01-01 00:00:00")

        result = report.fix_member_schedule_issues([member.name])

        entry = next(r for r in result["results"] if r["member"] == member.name)
        self.assertEqual(frappe.db.get_value("Membership", newer.name, "docstatus"), 1, entry)
        self.assertEqual(frappe.db.get_value("Membership", older.name, "docstatus"), 0)
        self.assertIn(older.name, entry["message"])
        self.assertNotIn(newer.name, entry["message"])
