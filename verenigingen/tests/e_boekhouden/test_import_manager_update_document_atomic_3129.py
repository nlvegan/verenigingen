"""
#3129: ``EBoekhoudenImportManager._update_document`` cancels, force-deletes and re-imports a
document. A failing re-import used to leave the original cancelled AND deleted, with only the
per-document try/except of ``update_existing_imports`` between that and the books.

The documents come from the importer itself (``_create_payment_entry``). The re-import runs
through the real ``_process_single_mutation`` and the real Payment Entry handler; only the
network fetch (``fetch_mutation_detail``) is stubbed. The failure is injected in
``PaymentEntry.validate`` for a NEW document, i.e. below every swallowing layer of the importer.

Run with:
    bench --site test_site_4 run-tests --app verenigingen \\
        --module verenigingen.tests.e_boekhouden.test_import_manager_update_document_atomic_3129
"""

import copy
from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import PaymentEntry
from frappe.utils import flt, today

from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import _create_payment_entry
from verenigingen.e_boekhouden.utils.import_manager import EBoekhoudenImportManager
from verenigingen.tests.e_boekhouden.test_rest_migration_payments import (
    BANK_LEDGER,
    INCOME_LEDGER,
    _PaymentTestBase,
)

_REAL_VALIDATE = PaymentEntry.validate


class TestUpdateDocumentAtomic3129(_PaymentTestBase):
    def setUp(self):
        super().setUp()
        self.mutation = {
            "id": self._uid(),
            "type": 3,
            "date": today(),
            "amount": 125.0,
            "ledgerId": BANK_LEDGER,
            "relationId": "REL-CUST-1",
            "invoiceNumber": "",
            "description": "update-document 3129",
            "rows": [{"ledgerId": INCOME_LEDGER, "amount": 125.0, "description": "row"}],
        }
        self.original = _create_payment_entry(self.mutation, self.company, self.cost_center, [])
        self.original_name = self.original.name
        self.doc_info = {"doctype": "Payment Entry", "name": self.original_name}
        self.changed = copy.deepcopy(self.mutation)
        self.changed["amount"] = 130.0
        self.changed["rows"][0]["amount"] = 130.0
        self.manager = EBoekhoudenImportManager()
        self.manager.company = self.company
        self.manager.cost_center = self.cost_center

    def _run_update_document_3129(self, fault=None):
        def validate(doc, *args, **kwargs):
            if fault is not None and doc.is_new():
                raise fault
            return _REAL_VALIDATE(doc, *args, **kwargs)

        iterator = "verenigingen.e_boekhouden.utils.eboekhouden_rest_iterator.EBoekhoudenRESTIterator"
        # Only the network boundary is stubbed: the constructor needs an api_token Password.
        with patch(f"{iterator}.__init__", return_value=None), patch(
            f"{iterator}.fetch_mutation_detail", return_value=self.changed
        ), patch.object(PaymentEntry, "validate", validate):
            self.manager._update_document(self.doc_info, self.changed)

    def _stored_pe_3129(self):
        return frappe.db.get_value(
            "Payment Entry", self.original_name, ["docstatus", "paid_amount"], as_dict=True
        )

    def _live_gl_count_3129(self):
        return frappe.db.count("GL Entry", {"voucher_no": self.original_name, "is_cancelled": 0})

    def test_failed_reimport_restores_the_original(self):
        before_gl = self._live_gl_count_3129()
        self.assertEqual(self._stored_pe_3129().docstatus, 1)
        self.assertGreater(before_gl, 0)

        with self.assertRaises(frappe.ValidationError):
            self._run_update_document_3129(fault=frappe.ValidationError("re-import refused"))

        stored = self._stored_pe_3129()
        self.assertIsNotNone(stored, "the original Payment Entry was deleted by the failed re-import")
        self.assertEqual(stored.docstatus, 1)
        self.assertEqual(flt(stored.paid_amount), 125.0)
        self.assertEqual(self._live_gl_count_3129(), before_gl)

    def test_successful_reimport_still_replaces_the_original(self):
        # Control: the fix must not turn the update into a no-op. The replacement may reuse the
        # deleted document's name, so identify it by mutation number and amount, not by name.
        self._run_update_document_3129()

        rows = frappe.get_all(
            "Payment Entry",
            filters={"eboekhouden_mutation_nr": str(self.mutation["id"]), "docstatus": 1},
            fields=["paid_amount"],
        )
        self.assertEqual([flt(r.paid_amount) for r in rows], [130.0])

    def test_lock_error_propagates_without_a_savepoint_rollback(self):
        # A 1213 has already destroyed the savepoint; ROLLBACK TO SAVEPOINT would raise 1305 and
        # replace the real error. The fault is simulated, so the savepoint still exists and a
        # rollback attempt is visible as a call. Injected at _process_single_mutation: the Payment
        # Entry handler below it swallows everything into a ValidationError.
        for fault_class in (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
            with self.subTest(fault=fault_class.__name__):
                real_rollback = frappe.db.rollback
                target = (
                    "verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration._process_single_mutation"
                )
                with patch(target, side_effect=fault_class()), patch.object(
                    frappe.db, "rollback", side_effect=real_rollback
                ) as spy:
                    with self.assertRaises(fault_class):
                        self.manager._update_document(self.doc_info, self.changed)
                self.assertEqual(
                    [c for c in spy.call_args_list if c.kwargs.get("save_point")],
                    [],
                    "a savepoint rollback was attempted after a lock error",
                )
                frappe.db.rollback()  # leave a clean transaction for the next subTest
                self.original = None
                break

    def test_failed_reimport_issues_no_commit(self):
        # A commit inside the savepoint would clear it and defeat the restore.
        commits = []
        real_commit = frappe.db.commit

        def spy_commit(*args, **kwargs):
            commits.append(1)
            return real_commit(*args, **kwargs)

        with patch.object(frappe.db, "commit", side_effect=spy_commit):
            with self.assertRaises(frappe.ValidationError):
                self._run_update_document_3129(fault=frappe.ValidationError("re-import refused"))
        self.assertEqual(commits, [])
