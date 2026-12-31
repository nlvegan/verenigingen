"""
#3130: ``EBoekhoudenImportManager._needs_update`` read the SOAP key ``Regels`` for the line
count, so the REST key ``rows`` (what E-Boekhouden's REST API actually returns) never reached
it and a changed REST line count was never detected for Sales / Purchase Invoices.

The invoices here come from the importer itself (``_create_sales_invoice`` /
``_create_purchase_invoice``) fed REST-shaped mutations (``rows``, no ``Regels``). Only the
two provider fetches are stubbed, in the shared base. The controls matter as much as the positives (#3104: a false positive cancels and
re-imports every document on every run).

Journal Entries stay "never re-imported automatically" (maintainer ruling on #3130): no change
rule for them, and the update run says so in its log.

Run with:
    bench --site test_site_22 run-tests --app verenigingen \\
        --module verenigingen.tests.e_boekhouden.test_import_manager_needs_update_rest_rows_3130
"""

import copy
from unittest.mock import patch

import frappe

from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import (
    _create_journal_entry,
    _create_purchase_invoice,
    _create_sales_invoice,
)
from verenigingen.e_boekhouden.utils.import_manager import EBoekhoudenImportManager
from verenigingen.tests.e_boekhouden.test_rest_invoice_creation import (
    EXPENSE_LEDGER,
    INCOME_LEDGER,
    _InvoiceClusterBase,
)
from verenigingen.tests.e_boekhouden.test_rest_journal_entry_creation import _JournalClusterBase

_ITERATOR = "verenigingen.e_boekhouden.utils.eboekhouden_rest_iterator.EBoekhoudenRESTIterator"


def _rest_rows(ledger, amounts, prefix):
    return [
        {"ledgerId": ledger, "amount": amount, "quantity": 1, "description": f"{prefix} line {i}"}
        for i, amount in enumerate(amounts, start=1)
    ]


class TestNeedsUpdateRestLineCount3130(_InvoiceClusterBase):
    def _import_sales(self, mutation_id, amounts, top_amount=None, rest_detail=False):
        mutation = self._sales_mutation(id=mutation_id, description=f"3130 sales {mutation_id}")
        mutation.pop("Regels")
        mutation["rows"] = _rest_rows(INCOME_LEDGER, amounts, "EBIC 3130 service")
        mutation["amount"] = sum(amounts) if top_amount is None else top_amount
        if rest_detail:
            # The REST detail endpoint documents no top-level amount (spec); the import still
            # needs it for credit-note detection, so import with it and hand back without.
            imported, mutation = mutation, copy.deepcopy(mutation)
            del mutation["amount"]
            si = _create_sales_invoice(imported, self.company, self.cost_center, [])
            return mutation, {"doctype": "Sales Invoice", "name": si.name}
        si = _create_sales_invoice(mutation, self.company, self.cost_center, [])
        self.assertIsNotNone(si)
        return mutation, {"doctype": "Sales Invoice", "name": si.name}

    def _import_purchase(self, mutation_id, amounts):
        mutation = self._purchase_mutation(id=mutation_id, description=f"3130 purchase {mutation_id}")
        mutation.pop("Regels")
        mutation["rows"] = _rest_rows(EXPENSE_LEDGER, amounts, "EBIC 3130 support service")
        mutation["amount"] = sum(amounts)
        pi = _create_purchase_invoice(mutation, self.company, self.cost_center, [])
        self.assertIsNotNone(pi)
        return mutation, {"doctype": "Purchase Invoice", "name": pi.name}

    @staticmethod
    def _needs(doc_info, mutation):
        return EBoekhoudenImportManager()._needs_update(doc_info, mutation)

    def test_sales_invoice_with_an_added_rest_row_needs_update(self):
        mutation, doc_info = self._import_sales(930001, [100.0, 75.0])
        changed = copy.deepcopy(mutation)
        changed["rows"].append({"ledgerId": INCOME_LEDGER, "amount": 0.0, "description": "x"})
        # Amount and description are held equal, so ONLY the row count differs.
        self.assertEqual(changed["amount"], mutation["amount"])
        self.assertTrue(self._needs(doc_info, changed))

    def test_sales_invoice_with_a_removed_rest_row_needs_update(self):
        mutation, doc_info = self._import_sales(930002, [100.0, 75.0])
        changed = copy.deepcopy(mutation)
        changed["rows"].pop()
        changed["amount"] = mutation["amount"]
        self.assertTrue(self._needs(doc_info, changed))

    def test_purchase_invoice_with_an_added_rest_row_needs_update(self):
        mutation, doc_info = self._import_purchase(930003, [50.0, 25.0])
        changed = copy.deepcopy(mutation)
        changed["rows"].append({"ledgerId": EXPENSE_LEDGER, "amount": 0.0, "description": "x"})
        self.assertTrue(self._needs(doc_info, changed))

    def test_unchanged_rest_sales_invoice_is_not_a_needs_update(self):
        mutation, doc_info = self._import_sales(930004, [100.0, 75.0])
        self.assertFalse(self._needs(doc_info, copy.deepcopy(mutation)))

    def test_unchanged_rest_purchase_invoice_is_not_a_needs_update(self):
        mutation, doc_info = self._import_purchase(930005, [50.0, 25.0])
        self.assertFalse(self._needs(doc_info, copy.deepcopy(mutation)))

    def test_unchanged_rest_credit_note_is_not_a_needs_update(self):
        mutation, doc_info = self._import_sales(930006, [-100.0, -40.0])
        self.assertFalse(self._needs(doc_info, copy.deepcopy(mutation)))

    def test_unchanged_rest_detail_without_a_top_level_amount_is_not_a_needs_update(self):
        # The REST detail endpoint documents no top-level ``amount``; only rows.
        mutation, doc_info = self._import_sales(930007, [100.0, 75.0])
        rest_detail = copy.deepcopy(mutation)
        del rest_detail["amount"]
        self.assertFalse(self._needs(doc_info, rest_detail))

    def test_unchanged_consolidated_mixed_invoice_is_not_a_needs_update(self):
        # Mixed signs with a negative total are collapsed to ONE line on import; its 1 item
        # against the mutation's 2 rows must not read as a change (#3104 mass re-import).
        mutation, doc_info = self._import_sales(930008, [40.0, -70.0], top_amount=0, rest_detail=True)
        self.assertEqual(len(frappe.get_doc(doc_info["doctype"], doc_info["name"]).items), 1, "fixture must really be consolidated")
        self.assertFalse(self._needs(doc_info, copy.deepcopy(mutation)))

    def test_a_consolidated_invoice_still_reports_other_changes(self):
        # The consolidated carve-out skips only the line count, nothing else.
        mutation, doc_info = self._import_sales(930009, [40.0, -70.0], top_amount=0, rest_detail=True)
        changed = copy.deepcopy(mutation)
        changed["description"] = "a different description"
        self.assertTrue(self._needs(doc_info, changed))

    def test_empty_rest_rows_do_not_count_as_a_changed_line_count(self):
        # No rows -> the importer writes one fallback line; 0 rows vs 1 item is not a change.
        mutation, doc_info = self._import_sales(930010, [100.0])
        no_rows = copy.deepcopy(mutation)
        no_rows["rows"] = []
        self.assertFalse(self._needs(doc_info, no_rows))


class TestJournalEntryStaysNeverReimported3130(_JournalClusterBase):
    def setUp(self):
        super().setUp()
        self.mutation = self._memorial_mutation(id=930101)
        self.mutation["rows"] = self.mutation.pop("Regels")
        je = _create_journal_entry(self.mutation, self.company, self.cost_center, [])
        self.doc_info = {"doctype": "Journal Entry", "name": je.name, "mutation_id": 930101}

    def test_a_changed_rest_row_count_does_not_flag_a_journal_entry(self):
        changed = copy.deepcopy(self.mutation)
        changed["rows"].append(dict(changed["rows"][0]))
        self.assertFalse(EBoekhoudenImportManager()._needs_update(self.doc_info, changed))

    def test_the_update_run_tells_staff_journal_entries_were_left_alone(self):
        manager = EBoekhoudenImportManager()
        changed = copy.deepcopy(self.mutation)
        changed["rows"].append(dict(changed["rows"][0]))
        with patch(f"{_ITERATOR}.__init__", return_value=None), patch(
            f"{_ITERATOR}.fetch_mutation_detail", return_value=changed
        ), patch.object(manager, "_get_existing_imports", return_value=[self.doc_info]):
            results = manager.update_existing_imports()
        self.assertEqual(results["updated"], 0)
        self.assertTrue(
            any("Journal Entries are never re-imported automatically" in line for line in results["log"]),
            results["log"],
        )

    def test_no_note_when_no_journal_entry_was_checked(self):
        manager = EBoekhoudenImportManager()
        with patch(f"{_ITERATOR}.__init__", return_value=None), patch.object(
            manager, "_get_existing_imports", return_value=[]
        ):
            results = manager.update_existing_imports()
        self.assertFalse(any("Journal Entries" in line for line in results["log"]), results["log"])
