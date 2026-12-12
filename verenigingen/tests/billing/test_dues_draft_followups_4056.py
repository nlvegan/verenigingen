# -*- coding: utf-8 -*-
"""
#4056: follow-ups to #4016 (a dues DRAFT now blocks its period).

1. Staff must be able to SEE the drafts that block billing: the dues-status preview
   reported ``draft_invoices: 0`` as a hard-coded stub.
2. "Duplicate coverage prevented" is an expected refusal, not an error: a direct
   ``schedule.generate_invoice()`` used to write one Error Log row per call.
4. ``VereningingenTestCase.create_test_membership_type`` leaked the auto-created
   ``Membership Dues Schedule`` template of every type once a commit happened.

Everything goes through the real flow (``generate_invoice()``, the preview API, a real
inner test case's setUp/tearDown). No fault is injected.
"""

import unittest

import frappe
from frappe.utils import add_days, date_diff, getdate, now_datetime, today

from verenigingen.api.dues_invoice_workflow import _member_dues_status
from verenigingen.tests.support.verenigingen_settings import pin_setting
from verenigingen.tests.utils.base import VereningingenTestCase

DUES_RATE = 12.0


class _BlockedPeriodMixin4056:
    """A member whose current period is already covered by an invoice we generated."""

    def _make_dues_schedule_4056(self):
        pin_setting(self, "enable_sequential_coverage", 1)
        member = self.create_test_member(auto_create_customer=True)
        membership_type = self.create_test_membership_type(minimum_amount=5.0)
        membership = self.create_test_membership(
            member=member.name, membership_type=membership_type.name, start_date=getdate(today())
        )
        membership.submit()
        name = frappe.db.get_value(
            "Membership Dues Schedule",
            {"member": member.name, "is_template": 0, "status": "Active"},
            "name",
        )
        self.assertTrue(name, "submitting a Membership should auto-create an Active dues schedule")
        schedule = frappe.get_doc("Membership Dues Schedule", name)
        schedule.dues_rate = DUES_RATE
        schedule.save()
        return member, name

    def _generate_4056(self, schedule_name):
        invoice = frappe.get_doc("Membership Dues Schedule", schedule_name).generate_invoice()
        if invoice:
            self.track_doc("Sales Invoice", invoice.name)
        return invoice


class TestDraftBlockedPeriodIsVisibleToStaff4056(_BlockedPeriodMixin4056, VereningingenTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")

    def _status_4056(self):
        return _member_dues_status().data

    def _blocked_members_4056(self, data):
        return {m["member_id"] for m in data["member_categories"]["duplicate_coverage"]["members"]}

    def test_draft_blocked_schedule_is_counted_with_its_age(self):
        pin_setting(self, "auto_submit_membership_invoices", 0)
        member, schedule_name = self._make_dues_schedule_4056()
        draft = self._generate_4056(schedule_name)
        self.assertEqual(frappe.db.get_value("Sales Invoice", draft.name, "docstatus"), 0)
        frappe.db.set_value(
            "Sales Invoice", draft.name, "creation", add_days(now_datetime(), -10), update_modified=False
        )

        data = self._status_4056()

        self.assertIn(
            member.name,
            self._blocked_members_4056(data),
            "precondition: the draft-blocked member shows up as duplicate coverage",
        )
        breakdown = data["summary"]["invoice_breakdown"]
        mine = [d for d in breakdown["blocking_drafts"] if d["invoice"] == draft.name]
        self.assertEqual(len(mine), 1, f"the blocking draft must be listed, got {breakdown}")
        self.assertEqual(mine[0]["member_id"], member.name)
        self.assertEqual(mine[0]["schedule"], schedule_name)
        self.assertEqual(mine[0]["age_days"], 10)
        self.assertGreaterEqual(breakdown["draft_invoices"], 1)
        self.assertEqual(breakdown["draft_invoices"], len(breakdown["blocking_drafts"]))
        self.assertGreaterEqual(breakdown["oldest_draft_age_days"], 10)

    def test_control_an_older_period_draft_of_a_blocked_member_is_not_listed(self):
        """The member is blocked by a CURRENT draft and also still holds an older period's
        draft (its coverage dates are set directly with db.set_value, a probe shortcut for
        a draft forgotten from an earlier run; the second generate_invoice() is real). Only
        the draft that overlaps the next period blocks it, so a wrong fix that lists every
        draft of a blocked member would list the stale one too."""
        pin_setting(self, "auto_submit_membership_invoices", 0)
        member, schedule_name = self._make_dues_schedule_4056()
        stale = self._generate_4056(schedule_name)
        past_start = add_days(today(), -800)
        frappe.db.set_value(
            "Sales Invoice",
            stale.name,
            {
                "custom_coverage_start_date": past_start,
                "custom_coverage_end_date": add_days(past_start, 364),
            },
            update_modified=False,
        )
        blocking = self._generate_4056(schedule_name)
        self.assertIsNotNone(blocking, "precondition: the stale draft leaves the current period free")

        data = self._status_4056()

        self.assertIn(member.name, self._blocked_members_4056(data))
        listed = [d["invoice"] for d in data["summary"]["invoice_breakdown"]["blocking_drafts"]]
        self.assertIn(blocking.name, listed)
        self.assertNotIn(stale.name, listed)


class TestDuplicateCoverageRefusalIsInfoNotError4056(_BlockedPeriodMixin4056, VereningingenTestCase):
    def test_generate_on_a_draft_blocked_period_writes_no_error_log(self):
        pin_setting(self, "auto_submit_membership_invoices", 0)
        _member, schedule_name = self._make_dues_schedule_4056()
        self.assertIsNotNone(self._generate_4056(schedule_name), "precondition: first run bills")

        with self.assertNoErrorLog():
            second = self._generate_4056(schedule_name)

        self.assertIsNone(second, "the blocked period must not be billed again")

    def test_control_a_genuine_refusal_is_still_logged(self):
        pin_setting(self, "auto_submit_membership_invoices", 0)
        _member, schedule_name = self._make_dues_schedule_4056()
        frappe.db.set_value("Membership Dues Schedule", schedule_name, "status", "Cancelled")
        self.expectErrorLog(schedule_name)

        with self.assertErrorLog(schedule_name):
            self.assertIsNone(self._generate_4056(schedule_name))


class TestMembershipTypeFactoryTearsDownItsTemplate4056(VereningingenTestCase):
    def test_template_of_a_factory_type_does_not_outlive_its_test(self):
        seen = {}

        class _Inner(_BlockedPeriodMixin4056, VereningingenTestCase):
            def test_it(inner):
                member = inner.create_test_member(auto_create_customer=True)
                membership_type = inner.create_test_membership_type(minimum_amount=5.0)
                membership = inner.create_test_membership(
                    member=member.name, membership_type=membership_type.name, start_date=getdate(today())
                )
                membership.submit()
                pin_setting(inner, "enable_sequential_coverage", 1)
                pin_setting(inner, "auto_submit_membership_invoices", 0)
                name = frappe.db.get_value(
                    "Membership Dues Schedule", {"member": member.name, "is_template": 0}, "name"
                )
                # generate_invoice() commits, so the template is past any rollback by teardown.
                inner._generate_4056(name)
                seen["type"] = membership_type.name
                seen["templates"] = frappe.get_all(
                    "Membership Dues Schedule",
                    filters={"is_template": 1, "membership_type": membership_type.name},
                    pluck="name",
                )

        result = unittest.TestResult()
        _Inner("test_it").run(result)
        self.assertEqual(result.errors + result.failures, [], "the inner test case must run clean")
        self.assertTrue(seen.get("templates"), "precondition: the type had an auto-created template")

        leaked = [n for n in seen["templates"] if frappe.db.exists("Membership Dues Schedule", n)]
        self.assertEqual(leaked, [], f"template(s) of {seen['type']} outlived the test that made them")
