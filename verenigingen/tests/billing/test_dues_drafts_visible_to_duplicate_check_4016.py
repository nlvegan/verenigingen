# -*- coding: utf-8 -*-
"""
#4016: dues generation must see its own DRAFT invoices.

The duplicate detector used to keep only submitted invoices (docstatus == 1).
The coverage calculator that proposes the next period also reads submitted
invoices only, so a draft is invisible to BOTH: with "Auto-Submit Membership
Invoices" off every run proposed the same period again and added another draft,
and a draft left behind by a failed submit did not stop the retry from billing
the same period a second time.

Everything below goes through the real path (``schedule.generate_invoice()``,
i.e. the orchestrator -> eligibility -> detector -> generator). The ONE injected
fault is in ``test_failed_submit_draft_blocks_the_retry``: ``Sales Invoice.submit``
is made to raise once, standing in for a deadlock/validation failure on submit.
"""

from unittest.mock import patch

import frappe
from frappe.utils import getdate, today

from verenigingen.services.billing.coverage_calculator import CoverageCalculator
from verenigingen.tests.support.verenigingen_settings import pin_setting
from verenigingen.tests.utils.base import VereningingenTestCase

DUES_RATE = 12.0


class TestDuesDraftsVisibleToDuplicateCheck4016(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        pin_setting(self, "enable_sequential_coverage", 1)

        self.member = self.create_test_member(auto_create_customer=True)
        self.assertTrue(self.member.customer)
        membership_type = self.create_test_membership_type(minimum_amount=5.0)
        membership = self.create_test_membership(
            member=self.member.name,
            membership_type=membership_type.name,
            start_date=getdate(today()),
        )
        membership.submit()

        name = frappe.db.get_value(
            "Membership Dues Schedule",
            {"member": self.member.name, "is_template": 0, "status": "Active"},
            "name",
        )
        self.assertTrue(name, "submitting a Membership should auto-create an Active dues schedule")
        schedule = frappe.get_doc("Membership Dues Schedule", name)
        schedule.dues_rate = DUES_RATE
        schedule.save()
        self.schedule_name = name

    def _schedule(self):
        return frappe.get_doc("Membership Dues Schedule", self.schedule_name)

    def _invoices(self):
        return frappe.get_all(
            "Sales Invoice",
            filters={"customer": self.member.customer, "docstatus": ["<", 2]},
            fields=["name", "docstatus", "custom_coverage_start_date", "custom_coverage_end_date"],
            order_by="creation asc",
        )

    def _generate(self):
        invoice = self._schedule().generate_invoice()
        if invoice:
            self.track_doc("Sales Invoice", invoice.name)
        return invoice

    def _scheduler_run(self):
        """What the scheduler does with a schedule: the due check of the bulk run, then the generation.

        Since #4023 the daily route picks the period AFTER a draft's, so "do not bill the draft's period
        again" is no longer enforced by refusing the generation: it is the due check that finds the
        draft's period taken and covering the cutoff. generate_invoice() itself has no due check (by
        design, see EligibilityChecker.check_eligibility), so a direct call would take the next period.
        """
        schedule = self._schedule()
        cutoff = CoverageCalculator(schedule).calculate_cutoff_date_for_period()
        if not schedule.should_generate_for_cutoff_period(cutoff):
            return None
        return self._generate()

    def test_drafts_do_not_pile_up_when_auto_submit_is_off(self):
        pin_setting(self, "auto_submit_membership_invoices", 0)

        first = self._generate()
        self.assertIsNotNone(first, "the first run must create the period's invoice")
        self.assertEqual(frappe.db.get_value("Sales Invoice", first.name, "docstatus"), 0)

        # Two more scheduler runs for the same period.
        self.assertIsNone(self._scheduler_run())
        self.assertIsNone(self._scheduler_run())

        rows = self._invoices()
        self.assertEqual(len(rows), 1, f"one period must have one invoice, got {rows}")

    def test_failed_submit_draft_blocks_the_retry(self):
        pin_setting(self, "auto_submit_membership_invoices", 1)

        from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice

        with patch.object(SalesInvoice, "submit", side_effect=frappe.ValidationError("boom")):
            with self.assertRaises(frappe.ValidationError):
                self._generate()  # submit fails: the draft stays behind
        drafts = [r for r in self._invoices() if r.docstatus == 0]
        self.assertEqual(len(drafts), 1, "precondition: the failed submit left exactly one draft")

        retry = self._scheduler_run()  # real submit this time

        self.assertIsNone(retry, "the retry must not bill the period the draft already covers")
        rows = self._invoices()
        self.assertEqual(len(rows), 1, f"one period must have one invoice, got {rows}")
        self.assertEqual(rows[0].docstatus, 0)

    def test_control_cancelled_invoice_does_not_block_its_period(self):
        pin_setting(self, "auto_submit_membership_invoices", 1)

        first = self._generate()
        self.assertEqual(frappe.db.get_value("Sales Invoice", first.name, "docstatus"), 1)
        frappe.get_doc("Sales Invoice", first.name).cancel()
        self.assertEqual(frappe.db.get_value("Sales Invoice", first.name, "docstatus"), 2)

        # The cancelled invoice covers nothing, so the same period is billable again.
        again = self._generate()

        self.assertIsNotNone(again, "a cancelled invoice must not block regeneration")
        self.assertEqual(again.custom_coverage_start_date, first.custom_coverage_start_date)
        self.assertEqual(again.docstatus, 1)
