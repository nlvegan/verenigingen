"""#4487 and #4521: how per-mutation failures and a ledger outage end an e-Boekhouden REST import.

Maintainer rulings (2026-12-18):
- #4487: an import with failed_records > 0 and no aborted type ends **Partial** (re-runnable,
  #3927 R2), not Completed. The #3927 rule still holds: Partial only when this document imported
  something (now or in an earlier run); otherwise Failed.
- #4521: an e-Boekhouden ledger OUTAGE (``IncompleteMutationFetchError`` from the ledger
  fetchers, #4483) ABORTS the mutation type, as a failed page fetch does (#3896), instead of
  being counted as one failed mutation while the rest of the type carries on. A 404 stays a
  per-mutation "not found".

Fault injection, stated: the e-Boekhouden HTTP layer only. The REST iterator class is replaced by
a fake that serves canned mutation lists and a session token (as test_rest_orchestration_start
does), the REST client's session token is stubbed, and ``requests.get`` answers the ledger URLs
(503 = outage, 404 = not found). Everything behind that is real: the batch importer, the
TransactionCoordinator, PaymentProcessor / PaymentEntryHandler, the ledger mapping doctype, the
Journal Entries and the migration document the enqueued job writes.
"""

from unittest.mock import patch

import frappe
import requests
from frappe.utils import nowdate

from verenigingen.e_boekhouden.utils.consolidated import ledger_utils
from verenigingen.e_boekhouden.utils.eboekhouden_rest_client import EBoekhoudenRESTClient
from verenigingen.tests.e_boekhouden.test_rest_orchestration_start import (
    COMPANY,
    ITERATOR_TARGET,
    _FakeIterator,
    _StartImportBase,
)

BANK_LEDGER_4521 = "9845201"
EXPENSE_LEDGER_4521 = "9845204"
OUTAGE_LEDGER_4521 = "9845290"
MISSING_LEDGER_4521 = "9845291"


class _Resp4521:
    def __init__(self, status_code):
        self.status_code = status_code
        self.text = ""

    def json(self):
        return {}


class _OutageIterator4521(_FakeIterator):
    """The fake mutation source plus the session-token seam the ledger fetcher uses."""

    base_url = "https://api.e-boekhouden.nl"

    def _get_session_token(self):
        return "session-token-4521"


class _ImportFailureBase4521(_StartImportBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._create_ledger_fixtures_4521()

    @classmethod
    def _create_ledger_fixtures_4521(cls):
        """Committed like the base's class fixtures: EnhancedTestCase rolls back after every test."""
        cls._ensure_bank_account_4521()
        cls._make_ledger_map(BANK_LEDGER_4521, cls.bank, "EBST 4521 Bank")
        cls._make_ledger_map(EXPENSE_LEDGER_4521, cls.expense, "EBST 4521 Expense")
        frappe.db.commit()

    @classmethod
    def _ensure_bank_account_4521(cls):
        """Money transfers need a Bank Account on the bank GL account. Keyed on the autoname
        (account_name + " - " + bank) and refused if that row sits on another GL account."""
        bank_name = "EBST 4521 Bank"
        if not frappe.db.exists("Bank", bank_name):
            frappe.get_doc({"doctype": "Bank", "bank_name": bank_name}).insert(ignore_permissions=True)
        own_name = f"EBST 4521 Main - {bank_name}"
        if frappe.db.exists("Bank Account", own_name):
            gl = frappe.db.get_value("Bank Account", own_name, "account")
            if gl != cls.bank:
                raise AssertionError(f"Bank Account {own_name} exists on {gl}, not on {cls.bank}")
            return
        frappe.get_doc(
            {
                "doctype": "Bank Account",
                "account_name": "EBST 4521 Main",
                "bank": bank_name,
                "account": cls.bank,
                "company": COMPANY,
                "is_company_account": 1,
            }
        ).insert(ignore_permissions=True)

    def setUp(self):
        super().setUp()
        for ledger in (OUTAGE_LEDGER_4521, MISSING_LEDGER_4521):
            self.assertFalse(
                frappe.db.exists("E-Boekhouden Ledger Mapping", {"ledger_id": ledger}),
                "fixture: the ledger must be unmapped, or the fetcher is never reached",
            )
        self.ledger_calls_4521 = []

    # ---- seams ----

    def _ledger_get_4521(self, url, *args, **kwargs):
        self.ledger_calls_4521.append(url)
        if url.endswith(f"/v1/ledger/{OUTAGE_LEDGER_4521}"):
            return _Resp4521(503)
        # anything else (the missing ledger, the MISC fallback item's ledger, a relation) does
        # not exist at e-Boekhouden
        return _Resp4521(404)

    def _run_job_4521(self, doc, per_type, types):
        from verenigingen.e_boekhouden.doctype.e_boekhouden_migration import e_boekhouden_migration as m

        fake = _OutageIterator4521(per_type=per_type)
        with patch(ITERATOR_TARGET, new=fake), patch.object(
            EBoekhoudenRESTClient, "_get_session_token", return_value="session-token-4521"
        ), patch.object(ledger_utils.time, "sleep"), patch.object(
            requests, "get", side_effect=self._ledger_get_4521
        ):
            result = m.run_full_rest_import_job(doc.name, mutation_types=types)
        doc.reload()
        return result

    # ---- mutations ----

    def _money_paid_4521(self, row_ledger, amount=40.0):
        mutation_id = self._unique_mutation_id()
        return {
            "id": mutation_id,
            "type": 6,
            "amount": amount,
            "ledgerId": BANK_LEDGER_4521,
            "date": nowdate(),
            "description": f"Transfer 4521 {mutation_id}",
            "rows": [{"amount": amount, "ledgerId": row_ledger}],
        }

    def _customer_payment_4521(self, bank_ledger):
        mutation_id = self._unique_mutation_id()
        return {
            "id": mutation_id,
            "type": 3,
            "amount": 40.0,
            "ledgerId": bank_ledger,
            "relationId": "4521",
            "invoiceNumber": "",
            "date": nowdate(),
            "description": f"Payment 4521 {mutation_id}",
            "rows": [{"amount": 40.0, "ledgerId": EXPENSE_LEDGER_4521}],
        }

    def _booked_4521(self, mutation):
        return frappe.db.exists("Journal Entry", {"eboekhouden_mutation_nr": str(mutation["id"])}) or (
            frappe.db.exists("Payment Entry", {"eboekhouden_mutation_nr": str(mutation["id"])})
        )

    def _outage_fetches_4521(self):
        return [u for u in self.ledger_calls_4521 if u.endswith(OUTAGE_LEDGER_4521)]


class TestLedgerOutageAbortsTheType4521(_ImportFailureBase4521):
    def test_outage_aborts_the_type_keeps_earlier_imports_and_ends_partial(self):
        """[ok, outage, ok]: the first is imported, the outage aborts Money Paid, the third is
        never processed. Before: the outage was one failed mutation, the third was imported and
        the run ended Completed with 'Import completed'."""
        self.expectErrorLog("Failed to fetch ledger")
        first = self._money_paid_4521(EXPENSE_LEDGER_4521)
        outage = self._money_paid_4521(OUTAGE_LEDGER_4521)
        after = self._money_paid_4521(EXPENSE_LEDGER_4521)
        doc = self._make_migration()

        result = self._run_job_4521(doc, {6: [first, outage, after]}, [6])

        self.assertEqual(result["aborted_types"], ["Money Paid"], msg=result)
        self.assertTrue(self._booked_4521(first), "the mutation before the outage stays imported")
        self.assertFalse(self._booked_4521(outage))
        self.assertFalse(self._booked_4521(after), "a mutation after the outage was still processed")
        self.assertEqual(doc.transaction_import_status, "Partial")
        self.assertEqual(doc.imported_records, 1)
        self.assertEqual(doc.failed_records, 2, "the outage mutation and the one never attempted")
        self.assertIn("Money Paid", doc.current_operation)
        self.assertIn("WITH ABORTS", doc.current_operation)
        self.assertIn("Money Paid", doc.error_log)
        # one fetch per retry, not a second round through the legacy fallback (6 before)
        self.assertEqual(len(self._outage_fetches_4521()), ledger_utils.API_MAX_RETRIES)

    def test_outage_on_the_first_mutation_ends_failed(self):
        """Nothing imported by this document: the #3927 rule makes it Failed, not Partial."""
        self.expectErrorLog("Failed to fetch ledger")
        outage = self._money_paid_4521(OUTAGE_LEDGER_4521)
        after = self._money_paid_4521(EXPENSE_LEDGER_4521)
        doc = self._make_migration()

        result = self._run_job_4521(doc, {6: [outage, after]}, [6])

        self.assertEqual(result["aborted_types"], ["Money Paid"], msg=result)
        self.assertFalse(self._booked_4521(after))
        self.assertEqual(doc.transaction_import_status, "Failed")
        self.assertEqual(doc.failed_records, 2)
        self.assertIn("Money Paid", doc.error_log)

    def test_outage_aborts_only_its_own_type(self):
        """The next type still runs: a type-6 outage does not stop type 5."""
        self.expectErrorLog("Failed to fetch ledger")
        outage = self._money_paid_4521(OUTAGE_LEDGER_4521)
        received = {**self._money_paid_4521(EXPENSE_LEDGER_4521), "type": 5}
        doc = self._make_migration()

        result = self._run_job_4521(doc, {5: [received], 6: [outage]}, [5, 6])

        self.assertEqual(result["aborted_types"], ["Money Paid"], msg=result)
        self.assertTrue(self._booked_4521(received))
        self.assertEqual(doc.transaction_import_status, "Partial")

    def test_payment_entry_path_outage_aborts_instead_of_payment_creation_returned_none(self):
        """Types 3/4 go through PaymentEntryHandler, which reported the outage as
        'Payment creation returned None'."""
        self.expectErrorLog("Failed to fetch ledger")
        self.expectErrorLog("E-Boekhouden Payment Import")
        outage = self._customer_payment_4521(OUTAGE_LEDGER_4521)
        doc = self._make_migration()

        result = self._run_job_4521(doc, {3: [outage]}, [3])

        self.assertEqual(result["aborted_types"], ["Customer Payments"], msg=result)
        joined = "\n".join(result["stats"]["errors"])
        self.assertIn(f"Failed to fetch ledger {OUTAGE_LEDGER_4521}", joined)
        self.assertNotIn("Payment creation returned None", joined)
        self.assertEqual(doc.transaction_import_status, "Failed")
        self.assertEqual(len(self._outage_fetches_4521()), ledger_utils.API_MAX_RETRIES)

    def test_invoice_path_outage_aborts_the_type(self):
        """Types 1/2: the invoice line's ledger mapping (invoice_helpers) hits the outage."""
        self.expectErrorLog("Failed to fetch ledger")
        mutation_id = self._unique_mutation_id()
        invoice = {
            "id": mutation_id,
            "type": 2,
            "amount": 40.0,
            "ledgerId": OUTAGE_LEDGER_4521,
            "relationId": "4521",
            "invoiceNumber": f"INV-4521-{mutation_id}",
            "date": nowdate(),
            "description": f"Invoice 4521 {mutation_id}",
            "rows": [{"amount": 40.0, "ledgerId": OUTAGE_LEDGER_4521, "description": "line"}],
        }
        doc = self._make_migration()

        result = self._run_job_4521(doc, {2: [invoice]}, [2])

        self.assertEqual(result["aborted_types"], ["Sales Invoices"], msg=result)
        self.assertIn(f"Failed to fetch ledger {OUTAGE_LEDGER_4521}", "\n".join(result["stats"]["errors"]))
        self.assertFalse(frappe.db.exists("Sales Invoice", {"eboekhouden_mutation_nr": str(mutation_id)}))
        self.assertEqual(doc.transaction_import_status, "Failed")

    def test_outage_aborts_the_type_with_the_new_processors_switched_off(self):
        """eboekhouden_use_new_processors=0 sends every mutation down the legacy path only."""
        self.expectErrorLog("Failed to fetch ledger")
        outage = self._money_paid_4521(OUTAGE_LEDGER_4521)
        after = self._money_paid_4521(EXPENSE_LEDGER_4521)
        doc = self._make_migration()

        with patch.dict(frappe.conf, {"eboekhouden_use_new_processors": False}):
            result = self._run_job_4521(doc, {6: [outage, after]}, [6])

        self.assertEqual(result["aborted_types"], ["Money Paid"], msg=result)
        self.assertFalse(self._booked_4521(after))
        self.assertEqual(len(self._outage_fetches_4521()), ledger_utils.API_MAX_RETRIES)

    def test_404_stays_a_per_mutation_failure_control(self):
        """Control: a ledger that does not exist fails ITS mutation only; the type is not
        aborted and the next mutation is imported (a real row for an abort-on-anything mutant)."""
        missing = self._money_paid_4521(MISSING_LEDGER_4521)
        after = self._money_paid_4521(EXPENSE_LEDGER_4521)
        doc = self._make_migration()

        result = self._run_job_4521(doc, {6: [missing, after]}, [6])

        self.assertEqual(result["aborted_types"], [], msg=result)
        self.assertFalse(self._booked_4521(missing))
        self.assertTrue(self._booked_4521(after))
        self.assertNotIn("WITH ABORTS", doc.current_operation)
        self.assertEqual(doc.failed_records, 1)
        self.assertEqual(doc.imported_records, 1)
        # The non-outage error stays a per-mutation result at each layer (review round 1):
        # the coordinator logs the processor's diagnosis for THIS mutation (a coordinator that
        # re-raised every error would skip it) ...
        self.assertTrue(
            frappe.db.exists(
                "Error Log", {"method": ("like", f"%Processing Error - Mutation {missing['id']}%")}
            ),
            "the coordinator's per-mutation Error Log row is missing",
        )
        # ... and _process_mutation_with_coordinator reports it by mutation id; re-raised, the
        # batch loop would report it only by its index in the batch.
        self.assertIn(f"Error processing mutation {missing['id']}:", "\n".join(result["stats"]["errors"]))

    def test_an_error_reaching_the_batch_loop_fails_one_mutation_control(self):
        """Control (review round 1): a non-outage exception raised in the batch loop itself (here
        a malformed amount, which should_skip_mutation cannot parse) fails that mutation only.
        An abort-on-any-exception loop would abort Money Paid and drop the good mutation."""
        malformed = {**self._money_paid_4521(EXPENSE_LEDGER_4521), "amount": "not-a-number"}
        good = self._money_paid_4521(EXPENSE_LEDGER_4521)
        doc = self._make_migration()

        result = self._run_job_4521(doc, {6: [malformed, good]}, [6])

        self.assertEqual(result["aborted_types"], [], msg=result)
        self.assertFalse(self._booked_4521(malformed))
        self.assertTrue(self._booked_4521(good))
        self.assertEqual(doc.failed_records, 1)
        self.assertEqual(doc.imported_records, 1)
        self.assertEqual(doc.transaction_import_status, "Partial")

    def test_outage_report_that_cannot_be_logged_does_not_replace_the_outage(self):
        """If writing the ABORTED Error Log row fails, the outage (and the batch counts it
        carries) must still reach the per-type handler, not the logging error (#561 shape)."""
        first = self._money_paid_4521(EXPENSE_LEDGER_4521)
        outage = self._money_paid_4521(OUTAGE_LEDGER_4521)
        after = self._money_paid_4521(EXPENSE_LEDGER_4521)
        doc = self._make_migration()
        real_log_error = frappe.log_error

        def log_error(*args, **kwargs):
            if "e-Boekhouden unreachable" in str(kwargs.get("title", "")):
                raise RuntimeError("error log insert failed")
            return real_log_error(*args, **kwargs)

        # the fetcher's own Error Log row is still written; only the ABORTED report fails
        with self.assertErrorLog(f"Failed to fetch ledger {OUTAGE_LEDGER_4521}"):
            with patch.object(frappe, "log_error", side_effect=log_error):
                result = self._run_job_4521(doc, {6: [first, outage, after]}, [6])

        self.assertEqual(result["aborted_types"], ["Money Paid"], msg=result)
        joined = "\n".join(result["stats"]["errors"])
        self.assertIn(f"Failed to fetch ledger {OUTAGE_LEDGER_4521}", joined)
        self.assertNotIn("error log insert failed", joined)
        self.assertEqual(doc.imported_records, 1)
        self.assertEqual(doc.failed_records, 2)


class TestPerMutationFailuresEndPartial4487(_ImportFailureBase4521):
    def test_only_per_mutation_failures_with_an_import_end_partial(self):
        """#4487: one mutation fails (ledger not found), one imports, no type aborted. Before:
        Completed, so R2 refused the re-run of the failed one."""
        missing = self._money_paid_4521(MISSING_LEDGER_4521)
        ok = self._money_paid_4521(EXPENSE_LEDGER_4521)
        doc = self._make_migration()

        result = self._run_job_4521(doc, {6: [missing, ok]}, [6])

        self.assertEqual(result["aborted_types"], [], msg=result)
        self.assertEqual(doc.transaction_import_status, "Partial")
        self.assertEqual(doc.failed_records, 1)
        self.assertEqual(doc.imported_records, 1)
        self.assertIn("1 mutation", doc.error_log)
        self.assertTrue(
            doc.current_operation.startswith("Import completed with 1 mutation"), doc.current_operation
        )

    def test_only_per_mutation_failures_and_nothing_imported_end_failed(self):
        """#3927 rule: nothing of this import is in the books, so Failed (still re-runnable)."""
        missing = self._money_paid_4521(MISSING_LEDGER_4521)
        doc = self._make_migration()

        self._run_job_4521(doc, {6: [missing]}, [6])

        self.assertEqual(doc.transaction_import_status, "Failed")
        self.assertEqual(doc.failed_records, 1)
        # the wording matches the status (review round 1): not "Import completed with ..."
        self.assertTrue(doc.current_operation.startswith("Import failed: 1 mutation"), doc.current_operation)

    def test_partial_document_with_only_per_mutation_failures_may_rerun(self):
        """R2 wiring: the Partial document is accepted by start_transaction_import."""
        from verenigingen.e_boekhouden.doctype.e_boekhouden_migration import e_boekhouden_migration as m

        doc = self._make_migration()
        self._run_job_4521(
            doc,
            {6: [self._money_paid_4521(MISSING_LEDGER_4521), self._money_paid_4521(EXPENSE_LEDGER_4521)]},
            [6],
        )
        self.assertEqual(doc.transaction_import_status, "Partial")
        with patch.object(m.frappe, "enqueue") as enqueue, patch(
            "verenigingen.e_boekhouden.doctype.e_boekhouden_settings.e_boekhouden_settings."
            "EBoekhoudenSettings._get_session_token",
            return_value="session-token",
        ):
            res = m.start_transaction_import(doc.name, mutation_types="[6]")
        self.assertTrue(res["success"], msg=res)
        enqueue.assert_called_once()

    def test_clean_run_still_ends_completed_control(self):
        """Control: nothing failed, so Completed with an empty error log."""
        doc = self._make_migration()

        self._run_job_4521(doc, {6: [self._money_paid_4521(EXPENSE_LEDGER_4521)]}, [6])

        self.assertEqual(doc.transaction_import_status, "Completed")
        self.assertEqual(doc.failed_records, 0)
        self.assertEqual(doc.error_log or "", "")

