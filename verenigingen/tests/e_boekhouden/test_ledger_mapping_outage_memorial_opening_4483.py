"""#4483 (remainder after #4522): the REST migration's own ledger fetcher.

``eboekhouden_rest_full_migration._fetch_and_create_missing_ledger_mapping`` returned None for a
non-200, a timeout or any exception, the same value as a ledger that does not exist. Two callers
then misread an outage:

* a type 7 memorial booking: the row ledger "had no mapping" ("No account mapping found ...",
  a per-mutation failure), so the type was NOT aborted (#4521);
* opening balances (``_build_opening_balance_je``): None means "skipping" (#3060), so the ledger's
  balance was silently left out of an opening Journal Entry that was then submitted.

It now returns None only for a 404 and raises ``IncompleteMutationFetchError`` otherwise (as
#3923/#4435/#4522 do); 1213/1205 still propagate.

Fault injection, stated: ``requests.get`` (the HTTP layer the fetcher calls) answers the ledger URL
503/404, and the REST client's session-token seam is stubbed (test sites carry no credentials).
Everything behind that is real: the batch importer, the memorial Journal Entry builder, the ledger
mapping doctype, the opening balance builder.
"""

import json
from unittest.mock import patch

import frappe
import requests
from frappe.utils import nowdate

from verenigingen.e_boekhouden.utils import eboekhouden_rest_full_migration as mig
from verenigingen.e_boekhouden.utils.eboekhouden_rest_iterator import IncompleteMutationFetchError
from verenigingen.tests.e_boekhouden.test_import_failures_partial_4487_4521 import (
    BANK_LEDGER_4521,
    EXPENSE_LEDGER_4521,
    MISSING_LEDGER_4521,
    OUTAGE_LEDGER_4521,
    _ImportFailureBase4521,
    _OutageIterator4521,
)
from verenigingen.tests.e_boekhouden.test_rest_orchestration_start import COMPANY


class _Ledger4483Base(_ImportFailureBase4521):
    def _memorial_4483(self, row_ledger):
        mutation_id = self._unique_mutation_id()
        return {
            "id": mutation_id,
            "type": 7,
            "date": nowdate(),
            "description": f"Memorial 4483 {mutation_id}",
            "ledgerId": EXPENSE_LEDGER_4521,
            "Regels": [
                {"ledgerId": row_ledger, "amount": 25.0, "description": "row"},
                {"ledgerId": EXPENSE_LEDGER_4521, "amount": -25.0, "description": "main"},
            ],
        }

    def _opening_4483(self, ledger):
        return {"id": self._unique_mutation_id(), "ledgerId": ledger, "amount": 50.0, "description": "OB"}

    def _call_4483(self, fn, *args, **kwargs):
        from verenigingen.e_boekhouden.utils.eboekhouden_rest_iterator import EBoekhoudenRESTIterator

        with patch.object(
            EBoekhoudenRESTIterator, "_get_session_token", return_value="session-token-4483"
        ), patch.object(EBoekhoudenRESTIterator, "base_url", "https://api.e-boekhouden.nl", create=True):
            with patch.object(requests, "get", side_effect=kwargs.pop("get", self._ledger_get_4521)):
                return fn(*args, **kwargs)


class TestMissingLedgerMappingFetcher4483(_Ledger4483Base):
    def test_503_raises_instead_of_returning_none(self):
        self.expectErrorLog("Failed to fetch ledger")
        with self.assertRaises(IncompleteMutationFetchError) as ctx:
            self._call_4483(mig._fetch_and_create_missing_ledger_mapping, OUTAGE_LEDGER_4521, COMPANY, [])
        self.assertIn(f"Failed to fetch ledger {OUTAGE_LEDGER_4521}", str(ctx.exception))

    def test_transport_exception_raises(self):
        self.expectErrorLog("Failed to fetch ledger")

        def boom(url, *a, **k):
            raise requests.exceptions.ConnectTimeout("timed out")

        with self.assertRaises(IncompleteMutationFetchError):
            self._call_4483(
                mig._fetch_and_create_missing_ledger_mapping, OUTAGE_LEDGER_4521, COMPANY, [], get=boom
            )

    def test_missing_session_token_raises(self):
        from verenigingen.e_boekhouden.utils.eboekhouden_rest_iterator import EBoekhoudenRESTIterator

        self.expectErrorLog("Failed to fetch ledger")
        with patch.object(EBoekhoudenRESTIterator, "_get_session_token", return_value=None):
            with self.assertRaises(IncompleteMutationFetchError):
                mig._fetch_and_create_missing_ledger_mapping(OUTAGE_LEDGER_4521, COMPANY, [])

    def test_404_still_reads_as_not_found_control(self):
        debug = []
        result = self._call_4483(
            mig._fetch_and_create_missing_ledger_mapping, MISSING_LEDGER_4521, COMPANY, debug
        )
        self.assertIsNone(result)
        self.assertTrue(any("404" in line for line in debug), debug)

    def test_a_lock_error_still_re_raises_control(self):
        def deadlock(url, *a, **k):
            raise frappe.QueryDeadlockError("1213")

        with self.assertRaises(frappe.QueryDeadlockError):
            self._call_4483(
                mig._fetch_and_create_missing_ledger_mapping, OUTAGE_LEDGER_4521, COMPANY, [], get=deadlock
            )

    def test_ledger_code_lookup_re_raises_the_outage_not_the_mapping_throw(self):
        """_get_ledger_code_from_id wraps the fetcher in ``except Exception``; the outage must
        not end as 'No account mapping found'."""
        self.expectErrorLog("Failed to fetch ledger")
        with self.assertRaises(IncompleteMutationFetchError):
            self._call_4483(mig._get_ledger_code_from_id, OUTAGE_LEDGER_4521, COMPANY, [])

    def test_ledger_code_lookup_404_still_ends_in_the_mapping_throw_control(self):
        with self.assertRaises(frappe.ValidationError) as ctx:
            self._call_4483(mig._get_ledger_code_from_id, MISSING_LEDGER_4521, COMPANY, [])
        self.assertIn("No account mapping found", str(ctx.exception))


class TestMemorialBatchAbortsOnLedgerOutage4483(_Ledger4483Base):
    def test_type7_row_ledger_outage_aborts_the_type(self):
        """[ok, outage, ok] type 7 through the real batch: the outage aborts Memorial Bookings;
        the third is never processed. Before: 'No account mapping found' on one mutation and the
        third was imported."""
        self.expectErrorLog("Failed to fetch ledger")
        first = self._memorial_4483(BANK_LEDGER_4521)
        outage = self._memorial_4483(OUTAGE_LEDGER_4521)
        after = self._memorial_4483(BANK_LEDGER_4521)
        doc = self._make_migration()

        result = self._run_job_4521(doc, {7: [first, outage, after]}, [7])

        self.assertEqual(len(result["aborted_types"]), 1, msg=result)
        self.assertTrue(self._booked_4521(first))
        self.assertFalse(self._booked_4521(outage))
        self.assertFalse(self._booked_4521(after), "a mutation after the outage was still processed")
        joined = "\n".join(result["stats"]["errors"])
        self.assertIn(f"Failed to fetch ledger {OUTAGE_LEDGER_4521}", joined)
        self.assertNotIn("No account mapping found", joined)

    def test_type7_404_row_ledger_stays_a_per_mutation_failure_control(self):
        missing = self._memorial_4483(MISSING_LEDGER_4521)
        after = self._memorial_4483(BANK_LEDGER_4521)
        doc = self._make_migration()

        result = self._run_job_4521(doc, {7: [missing, after]}, [7])

        self.assertEqual(result["aborted_types"], [], msg=result)
        self.assertFalse(self._booked_4521(missing))
        self.assertTrue(self._booked_4521(after))


class TestOpeningBalanceOutage4483(_Ledger4483Base):
    def _build_4483(self, mutations, get=None):
        return self._call_4483(
            mig._build_opening_balance_je, mutations, COMPANY, self.cost_center, [], get=get or self._ledger_get_4521
        )

    def test_outage_raises_instead_of_skipping_the_ledger(self):
        """Before: the ledger was 'skipped' and the rest of the balances became a submittable JE."""
        self.expectErrorLog("Failed to fetch ledger")
        mutations = [self._opening_4483(BANK_LEDGER_4521), self._opening_4483(OUTAGE_LEDGER_4521)]
        with self.assertRaises(IncompleteMutationFetchError):
            self._build_4483(mutations)

    def test_404_ledger_is_still_skipped_control(self):
        """Control with a real row on each side: the mapped bank balance is kept, the ledger that
        does not exist is skipped (what #3060's 'skipping' is for)."""
        result = self._build_4483([self._opening_4483(BANK_LEDGER_4521), self._opening_4483(MISSING_LEDGER_4521)])
        self.assertIn("je", result, result)
        self.assertIn(
            frappe.db.get_value("E-Boekhouden Ledger Mapping", {"ledger_id": BANK_LEDGER_4521}, "erpnext_account"),
            result["processed_accounts"],
        )
        self.assertEqual(len(result["processed_accounts"]), 1)

    def test_import_reports_the_outage_as_a_failed_import_with_its_cause(self):
        """Through _import_opening_balances (the API fetch path): no Journal Entry, success False,
        the error names the outage."""
        from verenigingen.e_boekhouden.utils.eboekhouden_api import EBoekhoudenAPI

        self.expectErrorLog("Failed to fetch ledger")
        data = json.dumps([self._opening_4483(OUTAGE_LEDGER_4521)])
        reply = {"success": True, "status_code": 200, "data": data}
        with patch.object(EBoekhoudenAPI, "make_request", return_value=reply), patch.object(
            mig, "_existing_opening_balance_after_stale_draft_cleanup", return_value=None
        ):
            result = self._call_4483(mig._import_opening_balances, COMPANY, self.cost_center, [], dry_run=True)
        self.assertFalse(result["success"], result)
        self.assertIn(f"Failed to fetch ledger {OUTAGE_LEDGER_4521}", result["error"])
