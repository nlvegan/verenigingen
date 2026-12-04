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
from erpnext.accounts.doctype.journal_entry.journal_entry import JournalEntry
from erpnext.accounts.doctype.payment_entry.payment_entry import PaymentEntry
from frappe.utils import flt, today

from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import (
    _create_journal_entry,
    _create_payment_entry,
)
from verenigingen.e_boekhouden.utils.import_manager import EBoekhoudenImportManager
from verenigingen.tests.e_boekhouden.test_rest_journal_entry_creation import (
    EXPENSE_LEDGER as JE_EXPENSE_LEDGER,
)
from verenigingen.tests.e_boekhouden.test_rest_journal_entry_creation import _JournalClusterBase
from verenigingen.tests.e_boekhouden.test_rest_migration_payments import (
    BANK_LEDGER,
    INCOME_LEDGER,
    _PaymentTestBase,
)

_REAL_VALIDATE = PaymentEntry.validate
_REAL_JE_VALIDATE = JournalEntry.validate
_ITERATOR = "verenigingen.e_boekhouden.utils.eboekhouden_rest_iterator.EBoekhoudenRESTIterator"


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
        self.expectErrorLog("Payment mutation processing failed: re-import refused")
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

    def test_failed_reimport_issues_no_commit(self):
        self.expectErrorLog("Payment mutation processing failed: re-import refused")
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


class TestUpdateDocumentJournalEntry3129(_JournalClusterBase):
    """Journal Entry paths re-raise NON_RESUMABLE_DB_ERRORS (unlike the Payment Entry handler, which
    folds them into a ValidationError), so these are the real route for a lock error."""

    def setUp(self):
        super().setUp()
        self.manager = EBoekhoudenImportManager()
        self.manager.company = self.company
        self.manager.cost_center = self.cost_center
        self.first = self._import_je(self._unique_je_id(), 100.0)
        self.second = self._import_je(self._unique_je_id(), 50.0)

    @staticmethod
    def _unique_je_id():
        import random

        return 910000000 + random.randint(0, 8999999)

    def _import_je(self, mutation_id, amount):
        mutation = self._memorial_mutation(id=mutation_id)
        mutation["Regels"][0]["amount"] = amount
        je = _create_journal_entry(mutation, self.company, self.cost_center, [])
        return {"mutation": mutation, "name": je.name, "doc_info": {"doctype": "Journal Entry", "name": je.name}}

    def _changed(self, entry, amount=None, rows=None):
        changed = copy.deepcopy(entry["mutation"])
        if rows is not None:
            changed["Regels"] = rows
        else:
            changed["Regels"][0]["amount"] = amount
        return changed

    def _update_with(self, entry, changed, fault=None, fault_for=None):
        def validate(doc, *args, **kwargs):
            if fault is not None and doc.is_new() and doc.eboekhouden_mutation_nr == str(fault_for):
                raise fault
            return _REAL_JE_VALIDATE(doc, *args, **kwargs)

        with patch(f"{_ITERATOR}.__init__", return_value=None), patch(
            f"{_ITERATOR}.fetch_mutation_detail", return_value=changed
        ), patch.object(JournalEntry, "validate", validate):
            self.manager._update_document(entry["doc_info"], changed)

    def _assert_je_intact(self, entry, amount):
        stored = frappe.db.get_value("Journal Entry", entry["name"], ["docstatus", "total_debit"], as_dict=True)
        self.assertIsNotNone(stored, "the original Journal Entry was deleted")
        self.assertEqual(stored.docstatus, 1)
        self.assertEqual(flt(stored.total_debit), amount)

    def test_je_reimport_replaces_the_original(self):
        # Control for the JE path: the update really replaces the document.
        self._update_with(self.first, self._changed(self.first, 120.0))
        rows = frappe.get_all(
            "Journal Entry",
            filters={"eboekhouden_mutation_nr": str(self.first["mutation"]["id"]), "docstatus": 1},
            fields=["total_debit"],
        )
        self.assertEqual([flt(r.total_debit) for r in rows], [120.0])

    def test_lock_errors_roll_back_to_the_savepoint_and_propagate(self):
        # 1205 rolls back only the failing statement: the savepoint is LIVE and the half-applied
        # cancel + delete would persist unless it is rolled back. 1213 has destroyed the savepoint;
        # rollback_to_savepoint tolerates that (1305). Both must propagate unchanged.
        for fault_class in (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
            with self.subTest(fault=fault_class.__name__):
                with self.assertRaises(fault_class):
                    self._update_with(
                        self.first,
                        self._changed(self.first, 120.0),
                        fault=fault_class(),
                        fault_for=self.first["mutation"]["id"],
                    )
                self._assert_je_intact(self.first, 100.0)

    def test_batch_does_not_continue_past_a_lock_error(self):
        # Reviewer probe: two documents, 1205 on the first. The batch used to swallow it, carry on,
        # and the next document's commit persisted the first one's deletion.
        changed = {
            self.first["mutation"]["id"]: self._changed(self.first, 120.0),
            self.second["mutation"]["id"]: self._changed(self.second, 60.0),
        }

        def validate(doc, *args, **kwargs):
            if doc.is_new() and doc.eboekhouden_mutation_nr == str(self.first["mutation"]["id"]):
                raise frappe.QueryTimeoutError()
            return _REAL_JE_VALIDATE(doc, *args, **kwargs)

        entries = [
            {**self.first["doc_info"], "mutation_id": self.first["mutation"]["id"]},
            {**self.second["doc_info"], "mutation_id": self.second["mutation"]["id"]},
        ]
        with patch(f"{_ITERATOR}.__init__", return_value=None), patch(
            f"{_ITERATOR}.fetch_mutation_detail", side_effect=lambda mutation_id: changed[mutation_id]
        ), patch.object(JournalEntry, "validate", validate), patch.object(
            self.manager, "_get_existing_imports", return_value=entries
        ):
            with self.assertRaises(frappe.QueryTimeoutError):
                self.manager.update_existing_imports(force_update=True)

        self._assert_je_intact(self.first, 100.0)
        self._assert_je_intact(self.second, 50.0)

    def test_degenerate_reimport_restores_the_original(self):
        self.expectErrorLog("eBoekhouden Zero-Amount Import")
        # Rows that are now all zero make _create_journal_entry write an Error Log row and return
        # it instead of raising: the original must not be deleted for a non-replacement.
        zero_rows = [{"ledgerId": JE_EXPENSE_LEDGER, "amount": 0.0, "quantity": 1, "description": "z"}]
        with self.assertRaises(frappe.ValidationError):
            self._update_with(self.first, self._changed(self.first, rows=zero_rows))
        self._assert_je_intact(self.first, 100.0)
