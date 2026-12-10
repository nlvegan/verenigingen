# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""
#4089: the coverage report's catch-up loop calls ``InvoiceGenerator.generate_invoice``, which
never raises (it returns a failed result that still holds the inserted draft). The loop
recorded the error and carried on, so a failure after the draft insert (the submit) left that
draft in the transaction for the request commit.

The fault is injected at ERPNext's ``SalesInvoice.submit`` for ONE member's customer, through
the real ``generate_catchup_invoices`` path. Nothing here commits: the draft's presence in
the test's own transaction is what the request-end commit would persist.
"""

from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice
from frappe.utils import add_days, today

from verenigingen.services.billing.invoice_generator import InvoiceGenerator
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.report.membership_dues_coverage_analysis import (
    membership_dues_coverage_analysis as report_4089,
)

BOOK_YEAR_FIELDS_4089 = (
    ("book_year_start_month", 1),
    ("book_year_start_day", 1),
    ("book_year_end_month", 12),
    ("book_year_end_day", 31),
)


class TestCatchupInvoicesSavepoint4089(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self._orig_book_year = {
            f: frappe.db.get_single_value("Verenigingen Settings", f) for f, _ in BOOK_YEAR_FIELDS_4089
        }
        for f, value in BOOK_YEAR_FIELDS_4089:
            frappe.db.set_single_value("Verenigingen Settings", f, value)
        self.member_a = self._gap_member_4089()
        self.member_b = self._gap_member_4089()
        self.expectErrorLog("Catchup")

    def tearDown(self):
        for f, orig in self._orig_book_year.items():
            frappe.db.set_single_value("Verenigingen Settings", f, orig)
        super().tearDown()

    def _gap_member_4089(self):
        member = self.create_test_member(
            first_name="Catchup4089",
            last_name=f"Member{frappe.generate_hash(length=4)}",
            email=f"catchup4089.{frappe.generate_hash(length=6)}@test.invalid",
            status="Active",
            auto_create_customer=True,
        )
        member.reload()
        membership_type = self.create_test_membership_type()
        start = add_days(today(), -90)
        membership = self.create_test_membership(member=member.name, membership_type=membership_type.name)
        membership.start_date = start
        membership.submit()
        invoice = self.create_test_sales_invoice(
            member=member.name,
            custom_coverage_start_date=start,
            custom_coverage_end_date=add_days(start, 29),
        )
        invoice.submit()
        return member

    def _invoices_4089(self, member):
        return frappe.get_all(
            "Sales Invoice", filters={"customer": member.customer}, fields=["name", "docstatus"]
        )

    def _run_4089(self):
        return report_4089.generate_catchup_invoices(
            [{"member": self.member_a.name}, {"member": self.member_b.name}],
            add_days(today(), -120),
            today(),
        )

    def _fail_submit_for_a(self):
        real = SalesInvoice.submit
        customer_a = self.member_a.customer

        def faulting(doc, *args, **kwargs):
            if doc.customer == customer_a:
                raise frappe.ValidationError("injected submit failure (#4089)")
            return real(doc, *args, **kwargs)

        return patch.object(SalesInvoice, "submit", faulting)

    def test_failed_item_leaves_no_draft_and_others_still_generate(self):
        before_a = self._invoices_4089(self.member_a)
        messages_before = len(frappe.local.message_log)
        with self._fail_submit_for_a():
            result = self._run_4089()
        # alert=1 entries are ERPNext's own toasts for the SUCCESSFUL item ("Item Price added for ..." the
        # first time the dues Item is priced on a site), not the failed item's popup.
        popups = [m for m in frappe.local.message_log[messages_before:] if not m.get("alert")]
        self.assertEqual(popups, [], "a failed item must not add a popup to the response's message_log")
        self.assertEqual(
            [i for i in self._invoices_4089(self.member_a) if i not in before_a],
            [],
            "the failed item's draft would be committed",
        )
        self.assertTrue(
            any(self.member_a.name in e and "injected submit failure" in e for e in result["errors"]),
            result["errors"],
        )
        generated_for = {g["member"] for g in result["generated_invoices"]}
        self.assertEqual(generated_for, {self.member_b.name}, "a failed item must not stop the others")
        self.assertTrue(all(i.docstatus == 1 for i in self._invoices_4089(self.member_b)))
        self.assertIn(f"({len(result['errors'])} errors", result["message"])

    def test_successful_run_generates_for_both(self):
        result = self._run_4089()
        self.assertEqual(result["errors"], [])
        self.assertEqual({g["member"] for g in result["generated_invoices"]}, {self.member_a.name, self.member_b.name})

    def test_deadlock_propagates_instead_of_being_recorded(self):
        """Boundary-patched at InvoiceGenerator.generate_invoice (which folds every error into
        a failed result on develop); pins that the loop does not swallow a 1213."""

        def deadlock(*args, **kwargs):
            raise frappe.QueryDeadlockError("injected 1213 (#4089)")

        with patch.object(InvoiceGenerator, "generate_invoice", deadlock):
            with self.assertRaises(frappe.QueryDeadlockError):
                self._run_4089()
