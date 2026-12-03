"""#2828: scripts/cleanup/delete_cancelled_invoices.py::delete_all_cancelled_invoices must not
delete a cancelled Sales Invoice that still owns GL Entry / Payment Ledger Entry rows.

Same decision as #1413 (remove_period_closing_vouchers): a cancelled voucher is kept as the audit
trail. A force delete strands its ledger rows (Accounts Settings.delete_linked_ledger_entries
defaults to 0) and `revert_series_if_last` hands the freed name to the next invoice.

Reachability: the function is `@frappe.whitelist()`, but `scripts` is not an installed app, so
`frappe.get_attr("scripts.cleanup....")` raises AppNotInstalledError and no HTTP/frappe.call
dispatch reaches it. These tests therefore import the module and call the decorated function
(the way `bench console` / `bench execute` with a python import would), which still runs
`critical_api` and `validate_cleanup_permissions`.

Shortcuts, stated: `developer_mode` is patched to 1 in `frappe.conf` (test_site_1 runs 0, like CI;
`validate_cleanup_permissions` refuses otherwise) and `frappe.db.commit` is patched to a no-op so the
script's per-batch commit cannot make the destruction permanent on the site.
"""

from unittest.mock import patch

import frappe

from scripts.cleanup import delete_cancelled_invoices as cleanup_module
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.utils.ledger_rows import has_ledger_rows, purge_ledger_rows


class TestDeleteAllCancelledInvoicesKeepsLedgerBearingInvoices(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(frappe.set_user, frappe.session.user)
        frappe.set_user("Administrator")
        self.member = self.create_test_member(
            first_name="Cancel2828", last_name="Invoice", email="cancel2828.invoice@test.invalid"
        )

    def _cancelled_invoice(self):
        invoice = self.create_test_sales_invoice(customer=self.member.name, grand_total=12.34)
        if invoice.docstatus == 0:
            invoice.submit()
        invoice.cancel()
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "docstatus"), 2)
        return invoice.name

    def _run(self, fn):
        with patch.dict(frappe.conf, {"developer_mode": 1}), patch.object(frappe.db, "commit"):
            return fn()

    def test_a_cancelled_invoice_with_ledger_rows_is_kept(self):
        name = self._cancelled_invoice()
        self.assertTrue(
            has_ledger_rows("Sales Invoice", name),
            "precondition: a real submitted-then-cancelled invoice owns GL/PLE rows",
        )

        result = self._run(cleanup_module.delete_all_cancelled_invoices)

        self.assertTrue(frappe.db.exists("Sales Invoice", name), "the cancelled invoice was deleted")
        self.assertTrue(has_ledger_rows("Sales Invoice", name), "its ledger rows were stranded")
        self.assertGreaterEqual(result["skipped_with_ledger_rows"], 1, result)

    def test_a_cancelled_invoice_with_only_one_kind_of_ledger_row_is_kept(self):
        """Table-driven: each ledger doctype alone must keep the invoice (a check on only
        GL Entry, or only Payment Ledger Entry, would delete one of these)."""
        for remaining, purged in (("Payment Ledger Entry", "GL Entry"), ("GL Entry", "Payment Ledger Entry")):
            with self.subTest(remaining=remaining):
                name = self._cancelled_invoice()
                frappe.db.delete(purged, {"voucher_type": "Sales Invoice", "voucher_no": name})
                self.assertFalse(frappe.db.exists(purged, {"voucher_no": name}), "precondition")
                self.assertTrue(frappe.db.exists(remaining, {"voucher_no": name}), "precondition")

                self._run(cleanup_module.delete_all_cancelled_invoices)

                self.assertTrue(frappe.db.exists("Sales Invoice", name), f"deleted despite {remaining} rows")
                self.assertTrue(frappe.db.exists(remaining, {"voucher_no": name}))

    def test_a_cancelled_invoice_without_ledger_rows_is_still_deleted(self):
        """Control: real row, same flow, ledger rows removed up front (the state a purged
        cancelled invoice is in), so the function has something it IS allowed to delete."""
        kept = self._cancelled_invoice()
        bare = self._cancelled_invoice()
        purge_ledger_rows("Sales Invoice", bare)
        self.assertFalse(has_ledger_rows("Sales Invoice", bare), "precondition")

        result = self._run(cleanup_module.delete_all_cancelled_invoices)

        self.assertFalse(frappe.db.exists("Sales Invoice", bare), "the ledger-free invoice was not deleted")
        self.assertTrue(frappe.db.exists("Sales Invoice", kept))
        self.assertGreaterEqual(result["deleted"], 1, result)

    def test_draft_deletion_is_unchanged(self):
        """Control: the draft function (no ledger rows by construction) still deletes drafts."""
        draft = self.create_test_sales_invoice(customer=self.member.name, status="Draft")
        self.assertEqual(frappe.db.get_value("Sales Invoice", draft.name, "docstatus"), 0)

        self._run(cleanup_module.delete_all_draft_invoices)

        self.assertFalse(frappe.db.exists("Sales Invoice", draft.name))
