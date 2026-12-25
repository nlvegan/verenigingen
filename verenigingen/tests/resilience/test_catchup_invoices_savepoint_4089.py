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
from verenigingen.utils.transaction_errors import atomic_status_transition
from verenigingen.verenigingen.report.membership_dues_coverage_analysis import (
    membership_dues_coverage_analysis as report_4089,
)

BOOK_YEAR_FIELDS_4089 = (
    ("book_year_start_month", 1),
    ("book_year_start_day", 1),
    ("book_year_end_month", 12),
    ("book_year_end_day", 31),
)


MARKER_4213 = "catch-up item processed 4213:"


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

    def _toast_per_item(self):
        """Make every item queue a toast naming its member, from INSIDE the item's savepoint.

        Patched at InvoiceGenerator.generate_invoice, which generate_catchup_invoices calls inside
        ``atomic_status_transition`` and which sits below every layer that could swallow or filter a
        message (the rollback under test happens in its caller). The real method still runs, so A's
        injected submit failure still produces the failed result.
        """
        real = InvoiceGenerator.generate_invoice

        def with_toast(generator, coverage_start, coverage_end, member_doc):
            frappe.msgprint(f"{MARKER_4213} {member_doc.name}", alert=True)
            return real(generator, coverage_start, coverage_end, member_doc)

        return patch.object(InvoiceGenerator, "generate_invoice", with_toast)

    def test_failed_item_leaves_no_draft_and_others_still_generate(self):
        before_a = self._invoices_4089(self.member_a)
        messages_before = len(frappe.local.message_log)
        with self._fail_submit_for_a(), self._toast_per_item():
            result = self._run_4089()
        # Each item queues its OWN marker toast inside its savepoint (see _toast_per_item), so the
        # assertion does not lean on ERPNext's incidental "Item Price added for ..." toast, which only
        # appears while the dues Item has no price and so depended on what an earlier test left (#4213).
        # Member A's work is rolled back, so its toast must go with it; B's survives.
        new_messages = frappe.local.message_log[messages_before:]
        marker_toasts = [
            m for m in new_messages if m.get("alert") and str(m.get("message", "")).startswith(MARKER_4213)
        ]
        self.assertEqual(
            [m for m in marker_toasts if self.member_a.name in m["message"]],
            [],
            "the rolled-back item's toast must be dropped",
        )
        self.assertEqual(
            [m["message"] for m in marker_toasts],
            [f"{MARKER_4213} {self.member_b.name}"],
            "exactly the successful item's toast must remain",
        )
        # Anything else that is not ERPNext's incidental price toast would be the app reporting the failure
        # to the user, which the errors list and Error Log already do.
        unexpected = [
            m
            for m in new_messages
            if m not in marker_toasts and not str(m.get("message", "")).startswith("Item Price added for")
        ]
        self.assertEqual(unexpected, [], "a failed item must not add a popup or toast to the message_log")
        for m in frappe.local.message_log[messages_before:]:
            self.assertNotIn(self.member_a.name, str(m), "the failed item must not be named in the message_log")
            self.assertNotIn("injected submit failure", str(m))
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
        self.assertIn(f"({len(result['errors'])} not billed or failed", result["message"])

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


class TestAtomicStatusTransitionToasts4213(VereningingenTestCase):
    """Direct control of the helper behind the catch-up fix, with real queued messages."""

    def _run_block_4213(self, fail):
        # A toast queued BEFORE the block is unrelated to the rollback and must survive it.
        frappe.msgprint("pre-block toast 4213", alert=True)
        before = len(frappe.local.message_log)
        try:
            with atomic_status_transition("toast_4213"):
                frappe.msgprint("toast about rolled-back work 4213", alert=True)
                frappe.msgprint("dialog 4213", indicator="red")
                if fail:
                    raise frappe.ValidationError("boom 4213")
        except frappe.ValidationError:
            pass
        self.assertIn("pre-block toast 4213", [m.get("message") for m in frappe.local.message_log[: before]])
        return [m.get("message") for m in frappe.local.message_log[before:]]

    def test_rolled_back_block_drops_its_toast_but_keeps_its_dialog(self):
        self.assertEqual(self._run_block_4213(fail=True), ["dialog 4213"])

    def test_committed_block_keeps_its_toast(self):
        self.assertEqual(
            self._run_block_4213(fail=False), ["toast about rolled-back work 4213", "dialog 4213"]
        )
