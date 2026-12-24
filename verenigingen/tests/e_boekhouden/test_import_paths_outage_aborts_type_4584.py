"""#4584: the clean re-import and the single-mutation import on an e-Boekhouden outage.

Maintainer ruling (2026-12-22): the clean re-import (``EBoekhoudenImportManager``) ABORTS the
mutation type on an outage (``IncompleteMutationFetchError``: a failed ledger/detail lookup, or an
incomplete page fetch #3896), as the migration does since #4521, and reports the type as aborted
with the outage reason; other types continue. The single-mutation import must not fall back to the
legacy path on an outage (a second fetch and a second Error Log row).

Fault injection, stated: the e-Boekhouden HTTP layer only. ``requests.get`` answers the list,
detail and ledger URLs (503 = outage, 404 = not found), the session token seam of the HTTP mixin is
stubbed and the mixin's retry sleep is skipped. Everything behind that is real: the REAL
EBoekhoudenRESTIterator (list paging and detail fetch), ``_process_single_mutation``, the ledger
fetchers, the ledger mapping doctype and the booked Journal / Payment Entries.
``_import_mutations`` is called directly (the delete-everything step of ``clean_import_all`` is not
exercised); one test drives ``clean_import_all`` with only that step replaced by a no-op.
"""

import json
from unittest.mock import patch

import frappe
import requests
from frappe.utils import nowdate

from verenigingen.e_boekhouden.utils import http_client_mixin
from verenigingen.e_boekhouden.utils.consolidated import ledger_utils
from verenigingen.e_boekhouden.utils.http_client_mixin import EBoekhoudenHTTPClientMixin
from verenigingen.e_boekhouden.utils.import_manager import EBoekhoudenImportManager
from verenigingen.tests.e_boekhouden.test_import_failures_partial_4487_4521 import (
    EXPENSE_LEDGER_4521,
    MISSING_LEDGER_4521,
    OUTAGE_LEDGER_4521,
    _ImportFailureBase4521,
    _Resp4521,
)


class _Resp4584(_Resp4521):
    def __init__(self, status_code, payload=None):
        super().__init__(status_code)
        self.headers = {}
        self._payload = payload
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self):
        return self._payload if self._payload is not None else {}


class _ImportPathBase4584(_ImportFailureBase4521):
    def setUp(self):
        super().setUp()
        self.calls_4584 = []
        self.per_type_4584 = {}
        self.list_503_types_4584 = set()

    def _get_4584(self, url, *args, **kwargs):
        self.calls_4584.append(url)
        if url.endswith("/v1/mutation"):
            mutation_type = kwargs["params"]["type"]
            if mutation_type in self.list_503_types_4584:
                return _Resp4584(503)
            if kwargs["params"]["offset"]:
                return _Resp4584(200, {"items": []})
            items = [{"id": m["id"]} for m in self.per_type_4584.get(mutation_type, [])]
            return _Resp4584(200, {"items": items})
        if "/v1/mutation/" in url:
            wanted = url.rsplit("/", 1)[1]
            for mutations in self.per_type_4584.values():
                for mutation in mutations:
                    if str(mutation["id"]) == wanted:
                        return _Resp4584(200, mutation)
            return _Resp4584(404)
        if url.endswith(f"/v1/ledger/{OUTAGE_LEDGER_4521}"):
            return _Resp4584(503)
        return _Resp4584(404)

    def _http_4584(self):
        """The HTTP seams of every e-Boekhouden client; the ledger fetcher has its own sleep."""
        from contextlib import ExitStack

        stack = ExitStack()
        stack.enter_context(
            patch.object(EBoekhoudenHTTPClientMixin, "_get_session_token", return_value="session-4584")
        )
        stack.enter_context(patch.object(http_client_mixin.time, "sleep"))
        stack.enter_context(patch.object(ledger_utils.time, "sleep"))
        stack.enter_context(patch.object(requests, "get", side_effect=self._get_4584))
        return stack

    def _manager_4584(self):
        manager = EBoekhoudenImportManager.__new__(EBoekhoudenImportManager)  # skip the Settings read
        manager.company = self.company
        manager.cost_center = frappe.db.get_value("Company", self.company, "cost_center")
        return manager

    def _import_4584(self, per_type, types, manager_call=None):
        self.per_type_4584 = per_type
        manager = self._manager_4584()
        with self._http_4584():
            if manager_call:
                return manager_call(manager, types)
            return manager._import_mutations(mutation_types=types)

    def _received_4584(self, row_ledger):
        return {**self._money_paid_4521(row_ledger), "type": 5}

    def _outage_fetches_4584(self):
        return [u for u in self.calls_4584 if u.endswith(f"/v1/ledger/{OUTAGE_LEDGER_4521}")]


class TestCleanReimportOutageAbortsType4584(_ImportPathBase4584):
    def test_outage_aborts_the_type_not_one_mutation_and_other_types_continue(self):
        """Money Paid [outage, second]: the second is never attempted (the outage ledger is fetched
        for ONE mutation only), Money Received after it is still imported. Before: the outage
        was one failure, the second was attempted against the unreachable server too."""
        self.expectErrorLog("Failed to fetch ledger")
        outage = self._money_paid_4521(OUTAGE_LEDGER_4521)
        second = self._money_paid_4521(OUTAGE_LEDGER_4521)
        received = self._received_4584(EXPENSE_LEDGER_4521)

        results = self._import_4584({6: [outage, second], 5: [received]}, [6, 5])

        self.assertEqual(results.get("aborted_types", []), ["Money Paid"], msg=results)
        self.assertTrue(
            any(f"Failed to fetch ledger {OUTAGE_LEDGER_4521}" in e for e in results["errors"]),
            msg=results["errors"],
        )
        self.assertTrue(any(e.startswith("ABORTED importing mutation type 6") for e in results["errors"]))
        self.assertEqual(len(self._outage_fetches_4584()), ledger_utils.API_MAX_RETRIES)
        self.assertFalse(self._booked_4521(outage))
        self.assertFalse(self._booked_4521(second))
        self.assertTrue(self._booked_4521(received), "a mutation of ANOTHER type must still import")
        self.assertEqual(results["imported"], 1)
        self.assertEqual(results["failed"], 2, "the outage mutation and the one never attempted")

    def test_outage_keeps_the_mutations_imported_before_it(self):
        self.expectErrorLog("Failed to fetch ledger")
        first = self._money_paid_4521(EXPENSE_LEDGER_4521)
        outage = self._money_paid_4521(OUTAGE_LEDGER_4521)
        after = self._money_paid_4521(EXPENSE_LEDGER_4521)

        results = self._import_4584({6: [first, outage, after]}, [6])

        self.assertEqual(results.get("aborted_types", []), ["Money Paid"], msg=results)
        self.assertTrue(self._booked_4521(first))
        self.assertFalse(self._booked_4521(after))
        self.assertEqual(results["imported"], 1)
        self.assertEqual(results["failed"], 2)

    def test_incomplete_page_fetch_aborts_the_type_and_reports_the_reason(self):
        """#3896: the list endpoint answers 503 for type 6. Before: an 'Error fetching mutations
        type 6' line and nothing marking the type aborted."""
        self.expectErrorLog("REST Iterator")
        received = self._received_4584(EXPENSE_LEDGER_4521)
        self.list_503_types_4584 = {6}

        results = self._import_4584({5: [received]}, [6, 5])

        self.assertEqual(results.get("aborted_types", []), ["Money Paid"], msg=results)
        joined = "\n".join(results["errors"])
        self.assertIn("ABORTED importing mutation type 6", joined)
        self.assertIn("503", joined, "the outage reason must be reported")
        self.assertTrue(self._booked_4521(received), "the other type still imports")

    def test_clean_import_all_returns_the_aborted_types(self):
        """The API returns clean_import_all's dict; only the delete-everything step is a no-op."""
        self.expectErrorLog("Failed to fetch ledger")
        outage = self._money_paid_4521(OUTAGE_LEDGER_4521)

        def call(manager, types):
            with patch.object(EBoekhoudenImportManager, "_delete_existing_imports", return_value=0):
                return manager.clean_import_all(mutation_types=types)

        results = self._import_4584({6: [outage]}, [6], manager_call=call)

        self.assertEqual(results.get("aborted_types", []), ["Money Paid"], msg=results)
        self.assertEqual(results["failed"], 1)
        self.assertFalse(results.get("success", True), "an aborted type must not read as a success")
        joined = "\n".join(results["errors"])
        self.assertIn("previous data was deleted", joined)
        self.assertIn("re-import", joined)

    def test_clean_import_all_without_an_outage_is_a_success_control(self):
        """Control: no aborted type, success True (a wrong always-False fix goes red)."""
        ok = self._money_paid_4521(EXPENSE_LEDGER_4521)

        def call(manager, types):
            with patch.object(EBoekhoudenImportManager, "_delete_existing_imports", return_value=0):
                return manager.clean_import_all(mutation_types=types)

        results = self._import_4584({6: [ok]}, [6], manager_call=call)

        self.assertTrue(results.get("success"), msg=results)
        self.assertEqual(results["aborted_types"], [])

    def test_failures_before_the_outage_are_not_counted_twice(self):
        """[404 ledger, ok, outage, never attempted]: every mutation is counted exactly once
        (imported + failed == 4). Before round 2 the 404 was counted again as 'not imported'."""
        self.expectErrorLog("Failed to fetch ledger")
        mutations = [
            self._money_paid_4521(MISSING_LEDGER_4521),
            self._money_paid_4521(EXPENSE_LEDGER_4521),
            self._money_paid_4521(OUTAGE_LEDGER_4521),
            self._money_paid_4521(EXPENSE_LEDGER_4521),
        ]

        results = self._import_4584({6: mutations}, [6])

        self.assertEqual(results.get("aborted_types", []), ["Money Paid"], msg=results)
        self.assertEqual(results["imported"], 1)
        self.assertEqual(results["imported"] + results["failed"], 4, msg=results)

    def test_404_stays_a_per_mutation_failure_control(self):
        """Control: a ledger that does not exist fails ITS mutation; nothing is aborted and the
        next mutation of the type is imported (a real row for an abort-on-anything mutant)."""
        missing = self._money_paid_4521(MISSING_LEDGER_4521)
        after = self._money_paid_4521(EXPENSE_LEDGER_4521)

        results = self._import_4584({6: [missing, after]}, [6])

        self.assertEqual(results.get("aborted_types", []), [], msg=results)
        self.assertFalse(self._booked_4521(missing))
        self.assertTrue(self._booked_4521(after))
        self.assertEqual(results["imported"], 1)
        self.assertEqual(results["failed"], 1)
        self.assertIn(f"Mutation {missing['id']}:", "\n".join(results["errors"]))


class TestSingleMutationImportOutage4584(_ImportPathBase4584):
    def test_outage_is_fetched_and_logged_once_with_no_legacy_fallback(self):
        """The mutation itself is fetched fine; its ledger lookup is down. Before: the new
        processor's outage was caught, logged as 'New Processor Failed' and the legacy path fetched
        the same ledger again (twice the fetches, an extra Error Log row)."""
        from verenigingen.e_boekhouden.doctype.e_boekhouden_migration import e_boekhouden_migration as m

        self.expectErrorLog("Failed to fetch ledger")
        self.expectErrorLog("Import Error - Mutation")
        outage = self._money_paid_4521(OUTAGE_LEDGER_4521)
        self.per_type_4584 = {6: [outage]}
        doc = self._make_migration()
        logs_before = frappe.db.count("Error Log", {"method": ("like", f"%Mutation {outage['id']}%")})

        with self._http_4584():
            result = m.import_single_mutation(doc.name, str(outage["id"]), overwrite_existing=False)

        self.assertFalse(result["success"], msg=result)
        self.assertIn(f"Failed to fetch ledger {OUTAGE_LEDGER_4521}", result["error"])
        self.assertEqual(len(self._outage_fetches_4584()), ledger_utils.API_MAX_RETRIES, "one round only")
        self.assertFalse(
            frappe.db.exists(
                "Error Log", {"method": ("like", f"New Processor Failed - Mutation {outage['id']}%")}
            )
        )
        own_rows = (
            frappe.db.count("Error Log", {"method": ("like", f"%Mutation {outage['id']}%")}) - logs_before
        )
        self.assertEqual(own_rows, 1, "the outage is reported once (the single 'Import Error' row)")
        self.assertFalse(self._booked_4521(outage))

    def test_404_ledger_still_fails_that_mutation_control(self):
        """Control: a missing ledger is not an outage, the existing outcome (success False,
        processor diagnosis) is unchanged and the book stays empty."""
        from verenigingen.e_boekhouden.doctype.e_boekhouden_migration import e_boekhouden_migration as m

        missing = self._money_paid_4521(MISSING_LEDGER_4521)
        self.per_type_4584 = {6: [missing]}
        doc = self._make_migration()

        with self._http_4584():
            result = m.import_single_mutation(doc.name, str(missing["id"]), overwrite_existing=False)

        self.assertFalse(result["success"], msg=result)
        self.assertEqual(self._outage_fetches_4584(), [])
        self.assertFalse(self._booked_4521(missing))
