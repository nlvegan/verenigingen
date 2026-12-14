# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""
#4089: ``generate_manual_invoice`` catches a generation failure and returns
``OperationResult.fail``, after which the request commits. A failure AFTER the draft insert
(the submit) therefore left the draft in the transaction for that commit to persist.

The fault is injected at ERPNext's ``SalesInvoice.submit``, below the orchestrator and the
generator. Nothing here commits: the draft's presence in the test's own transaction is what
the request-end commit would persist.
"""

from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice

from verenigingen.api.manual_invoice_generation import generate_manual_invoice
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule import (
    MembershipDuesSchedule,
)


class TestManualInvoiceGenerationSavepoint4089(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        member = self.create_test_member(first_name="Manual4089", last_name="Probe", birth_date="1975-09-09")
        self.create_test_membership(member_name=member.name, membership_type_name="Regular Member")
        self.member_name = member.name
        self.customer = frappe.db.get_value("Member", member.name, "customer")
        self.expectErrorLog("Manual Invoice Generation Error")
        self.expectErrorLog("Invoice Gen Fail")

    def _invoices(self):
        return frappe.get_all("Sales Invoice", filters={"customer": self.customer}, fields=["name", "docstatus"])

    def _generate(self):
        result = generate_manual_invoice(self.member_name)
        return result

    def test_failed_submit_leaves_no_draft_and_reports_failure(self):
        def failing_submit(doc, *args, **kwargs):
            raise frappe.ValidationError("injected submit failure (#4089)")

        with patch.object(SalesInvoice, "submit", failing_submit):
            result = self._generate()
        self.assertFalse(result["success"], result)
        self.assertIn("injected submit failure", str(result))
        self.assertEqual(self._invoices(), [], "the failed generation's draft would be committed")

    def test_successful_generation_still_creates_and_submits(self):
        result = self._generate()
        self.assertTrue(result["success"], result)
        self.assertEqual([i.docstatus for i in self._invoices()], [1])

    def test_deadlock_propagates_instead_of_becoming_a_failure_result(self):
        """Boundary-patched at Membership Dues Schedule.generate_invoice: the orchestrator on
        develop folds every error into ValidationError, so a real 1213 cannot reach this
        frame through it; this pins that THIS frame does not swallow one."""

        def deadlock(*args, **kwargs):
            raise frappe.QueryDeadlockError("injected 1213 (#4089)")

        with patch.object(MembershipDuesSchedule, "generate_invoice", deadlock):
            with self.assertRaises(frappe.QueryDeadlockError):
                self._generate()
