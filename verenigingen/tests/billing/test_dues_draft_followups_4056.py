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
from frappe.utils import getdate, today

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

    def test_a_draft_that_covers_the_period_is_covered_not_blocked(self):
        """#4023 changed the premise of this follow-up: the daily run counts a draft's period as taken and
        chains past it, so a draft no longer BLOCKS billing. A member whose current period holds a draft is
        covered (the run has nothing to do) and is not filed under duplicate coverage; nothing is listed as
        blocking. The stuck-draft view of #4056 therefore stays empty until it is given another source."""
        pin_setting(self, "auto_submit_membership_invoices", 0)
        member, schedule_name = self._make_dues_schedule_4056()
        draft = self._generate_4056(schedule_name)
        self.assertEqual(frappe.db.get_value("Sales Invoice", draft.name, "docstatus"), 0)

        data = self._status_4056()

        self.assertNotIn(member.name, self._blocked_members_4056(data))
        breakdown = data["summary"]["invoice_breakdown"]
        self.assertEqual([d for d in breakdown["blocking_drafts"] if d["invoice"] == draft.name], [])


class TestDuplicateCoverageRefusalIsInfoNotError4056(_BlockedPeriodMixin4056, VereningingenTestCase):
    def test_generate_over_a_draft_of_another_member_on_a_shared_customer_writes_no_error_log(self):
        """After #4023 a member's own draft is chained past, so the duplicate refusal that is left is the
        customer-wide one: another member's draft of the same period on a Customer they share (the second
        member is put on it by a direct row write, a probe shortcut)."""
        pin_setting(self, "auto_submit_membership_invoices", 0)
        member_a, schedule_a = self._make_dues_schedule_4056()
        self.assertIsNotNone(self._generate_4056(schedule_a), "precondition: first run bills")
        member_b, schedule_b = self._make_dues_schedule_4056()
        frappe.db.set_value("Member", member_b.name, "customer", member_a.customer, update_modified=False)

        with self.assertNoErrorLog():
            second = self._generate_4056(schedule_b)

        self.assertIsNone(second, "the period the other member's draft holds must not be billed again")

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
