"""
#4636: ``EBoekhoudenImportManager.update_existing_imports`` died on ``int("OPENING_BALANCE")``.

The opening-balance Journal Entry is tagged ``eboekhouden_mutation_nr = "OPENING_BALANCE"``: it
sums many type-0 mutations, so there is no single mutation to refresh it from. It is skipped by
name. Any other tag that is not a number (e.g. "None", what ``str(mutation.get("id"))`` writes for
a mutation without an id) is an error in the result, and does not stop the other documents.

Only the e-Boekhouden transport is stubbed; the documents are real rows, never committed.

Run with:
    bench --site test_site_7 run-tests --app verenigingen \\
        --module verenigingen.tests.e_boekhouden.test_import_manager_non_numeric_tags_4636
"""

from unittest.mock import patch

import frappe

from verenigingen.e_boekhouden.utils.import_manager import EBoekhoudenImportManager
from verenigingen.tests.e_boekhouden.test_import_manager_coverage import _ImpMgrBase

_ITERATOR = "verenigingen.e_boekhouden.utils.eboekhouden_rest_iterator.EBoekhoudenRESTIterator"
# A day of our own: update_existing_imports then sees only the rows built here.
POSTING_DATE = "2011-03-07"
JOURNAL_ENTRY_NOTE = "Journal Entries are never re-imported automatically"


class TestUpdateExistingImportsNonNumericTags4636(_ImpMgrBase):
    def setUp(self):
        super().setUp()
        for doctype in ("Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry"):
            self.assertFalse(
                frappe.db.exists(doctype, {"posting_date": POSTING_DATE}),
                f"{doctype} rows on {POSTING_DATE} would leak into the run under test",
            )
        # The tag is globally unique; another suite may have committed one. Rolled back in tearDown.
        frappe.db.set_value(
            "Journal Entry",
            {"eboekhouden_mutation_nr": ["in", ["OPENING_BALANCE", "None"]]},
            "eboekhouden_mutation_nr",
            None,
        )

    def _draft_journal_entry_tagged(self, mutation_nr, voucher_type="Journal Entry"):
        account = frappe.db.get_value(
            "Account",
            {"company": self.company, "root_type": "Asset", "is_group": 0, "account_type": "Cash"},
            "name",
        )
        je = frappe.new_doc("Journal Entry")
        je.company = self.company
        je.posting_date = POSTING_DATE
        je.voucher_type = voucher_type
        je.eboekhouden_mutation_nr = mutation_nr
        je.append("accounts", {"account": account, "debit_in_account_currency": 10})
        je.append("accounts", {"account": account, "credit_in_account_currency": 10})
        je.insert()
        return je.name

    def _run_update(self, force_update=False):
        """(results, mutation ids asked from the stubbed e-Boekhouden)"""
        with patch(f"{_ITERATOR}.__init__", return_value=None), patch(
            f"{_ITERATOR}.fetch_mutation_detail", return_value={"description": "unchanged"}
        ) as fetch:
            results = EBoekhoudenImportManager().update_existing_imports(
                POSTING_DATE, POSTING_DATE, force_update=force_update
            )
        return results, [call.args[0] for call in fetch.call_args_list]

    def test_opening_entry_is_skipped_and_the_other_documents_are_checked(self):
        # Rows come newest first: the numbered entry must be older, so it is reached after the skip.
        self._draft_journal_entry_tagged("946360001")
        opening = self._draft_journal_entry_tagged("OPENING_BALANCE", "Opening Entry")

        results, fetched = self._run_update()

        self.assertEqual(fetched, [946360001])
        self.assertEqual((results["checked"], results["unchanged"]), (1, 1))
        self.assertEqual(results["errors"], [])
        self.assertTrue(any(opening in line and "Skipped" in line for line in results["log"]), results["log"])

    def test_force_update_leaves_the_opening_entry_alone(self):
        opening = self._draft_journal_entry_tagged("OPENING_BALANCE", "Opening Entry")

        results, fetched = self._run_update(force_update=True)

        self.assertEqual(fetched, [])
        self.assertEqual((results["checked"], results["updated"]), (0, 0))
        self.assertEqual(results["errors"], [])
        self.assertTrue(frappe.db.exists("Journal Entry", opening))

    def test_no_force_update_advice_when_only_the_opening_entry_was_found(self):
        # force_update does not re-import the opening entry, so the note would be false for it.
        self._draft_journal_entry_tagged("OPENING_BALANCE", "Opening Entry")
        results, _fetched = self._run_update()
        self.assertFalse(any(JOURNAL_ENTRY_NOTE in line for line in results["log"]), results["log"])

    def test_unexpected_tag_is_reported_as_an_error_and_does_not_stop_the_run(self):
        # Rows come newest first: the numbered entry must be older, so it is reached after the skip.
        self._draft_journal_entry_tagged("946360002")
        broken = self._draft_journal_entry_tagged("None")

        results, fetched = self._run_update()

        self.assertEqual(fetched, [946360002])
        self.assertEqual(results["checked"], 1)
        self.assertEqual(len(results["errors"]), 1, results["errors"])
        self.assertIn(broken, results["errors"][0])
        self.assertIn("'None'", results["errors"][0])
        self.assertTrue(any(JOURNAL_ENTRY_NOTE in line for line in results["log"]), results["log"])

    def test_opening_tag_on_another_doctype_is_unexpected(self):
        # Only the opening Journal Entry is written with this tag; on a payment it is a defect.
        payment = frappe.new_doc("Payment Entry")
        payment.name = f"TEST-4636-{frappe.generate_hash(length=8)}"
        payment.company = self.company
        payment.posting_date = POSTING_DATE
        payment.eboekhouden_mutation_nr = "OPENING_BALANCE"
        payment.db_insert()

        results, fetched = self._run_update()

        self.assertEqual(fetched, [])
        self.assertEqual(len(results["errors"]), 1, results["errors"])
        self.assertIn(payment.name, results["errors"][0])
