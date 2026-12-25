"""
Branch / error-path coverage for the Mollie bulk transaction importer.

Complements ``test_bulk_transaction_importer.py`` (pure helpers) and
``test_bulk_transaction_importer_sweep.py`` (happy-path creation/orchestration)
by exercising the previously-uncovered defensive and error branches:

    - _import_settlement_data: outer API-failure handler.
    - _create_bank_transaction_from_settlement: default
      company+bank-account resolution, "no bank account -> None", and the
      bad-amount exception path.
    - _process_settlement_for_import: create-returns-None
      (skipped) and malformed-date exception branches.
    - _save_import_record: fallback bank account, non-existent bank account,
      and malformed-results exception handler.
    - estimate_import_size: API-failure handler.
    - run_bulk_import whitelisted endpoint: full success path (stubbed Mollie
      boundary) and bad-date error path.

Only the Mollie API client boundary is stubbed (hand-written stub clients /
raising stubs standing in for the live HTTP/SDK layer). Every importer method
under test runs for real against real Bank Transaction / MT940 Import documents.
"""

from datetime import datetime, timezone

import frappe

from verenigingen.tests.payment.test_bulk_transaction_importer_sweep import (
    _BulkImporterSweepBase,
    _StubSettlementsClient,
)
from verenigingen.verenigingen_payments.clients import bulk_transaction_importer as bti_module
from verenigingen.verenigingen_payments.clients.bulk_transaction_importer import (
    run_bulk_import,
)


class _RaisingSettlementsClient:
    """Stand-in for the settlements HTTP client whose call fails (network/API)."""

    def __init__(self, exc):
        self._exc = exc

    def get_settlements_by_date_range(self, from_str, to_str):
        raise self._exc


class TestImportSettlementDataBranches(_BulkImporterSweepBase):
    """_import_settlement_data outer API-failure handler."""

    def test_settlement_api_failure_recorded(self):
        self.expectErrorLog("Bulk Transaction Import")
        self.imp.settlements_client = _RaisingSettlementsClient(RuntimeError("api down"))
        results = self.imp._import_settlement_data(
            datetime(2024, 3, 1, tzinfo=timezone.utc),
            datetime(2024, 3, 31, tzinfo=timezone.utc),
            self.company,
            self.bank_account,
        )
        self.assertEqual(results["imported"], 0)
        self.assertTrue(any("Settlement data import failed" in e for e in results["errors"]))


class TestCreateBankTransactionResolutionBranches(_BulkImporterSweepBase):
    """Default company/bank-account resolution + missing-bank-account guard."""

    def _seed_bank_on_resolved_default(self):
        """Ensure the company the importer resolves (when none is passed) owns a
        Bank Account, and return that account's currency.

        Mirrors the importer's own resolution (user-default Company, else Global
        Defaults default_company) and its bank-account pick order (is_default
        first, then any), so the account seeded/read here is the one the importer
        will use. Reuses the base get-or-create helper, so it is idempotent and
        rolled back with the test transaction. The currency is returned because
        the importer stamps the Bank Transaction with the Mollie settlement's
        currency, and ERPNext rejects a BT whose currency differs from its Bank
        Account's — on a CI runner the default company/account is INR, not EUR."""
        resolved = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value(
            "Global Defaults", "default_company"
        )
        self.assertTrue(resolved, "no default Company resolvable on this site")
        bank_account = self._persist_company_bank_account(resolved)
        gl_account = frappe.db.get_value("Bank Account", bank_account, "account")
        currency = (gl_account and frappe.db.get_value("Account", gl_account, "account_currency")) or (
            frappe.db.get_value("Company", resolved, "default_currency")
        )
        return currency

    def test_settlement_resolves_default_company_and_bank(self):
        """Settlement creation also resolves a default Company + Bank Account when
        both are omitted (the settlement-side resolution branch)."""
        # Seed a Bank Account on whatever company the importer will actually
        # resolve, and drive the settlement currency from that account so the BT the
        # importer builds does not trip ERPNext's currency-mismatch guard on a
        # CI runner whose default company is INR (not EUR).
        currency = self._seed_bank_on_resolved_default()
        self.imp.import_id = f"sres_{self.uid}"
        bt = self.imp._create_bank_transaction_from_settlement(
            {
                "id": f"stl_resolve_{self.uid}",
                "reference": "res-ref",
                "amount": {"value": "300.00", "currency": currency},
            },
            datetime(2024, 3, 15, tzinfo=timezone.utc),
            company=None,
            bank_account=None,
        )
        self.assertIsNotNone(bt)
        self.assertEqual(
            frappe.db.get_value("Bank Account", bt.bank_account, "company"), bt.company
        )

    def test_settlement_no_bank_account_returns_none(self):
        bt = self.imp._create_bank_transaction_from_settlement(
            {"id": f"stl_nobank_{self.uid}", "amount": {"value": "5.00", "currency": "EUR"}},
            datetime(2024, 3, 15, tzinfo=timezone.utc),
            company=f"No Such Company {self.uid}",
            bank_account=None,
        )
        self.assertIsNone(bt)

    def test_settlement_bad_amount_returns_none(self):
        self.expectErrorLog("Bulk Settlement Import")
        bt = self.imp._create_bank_transaction_from_settlement(
            {"id": f"stl_badamt_{self.uid}", "amount": {"value": "xyz", "currency": "EUR"}},
            datetime(2024, 3, 15, tzinfo=timezone.utc),
            self.company,
            self.bank_account,
        )
        self.assertIsNone(bt)


class TestProcessForImportErrorBranches(_BulkImporterSweepBase):
    """_process_settlement_for_import skipped + malformed-date branches."""

    def test_process_settlement_create_fails_marks_skipped(self):
        """When bank-transaction creation returns None (bad amount), the settlement
        is marked skipped with a reason rather than imported."""
        self.expectErrorLog("Bulk Settlement Import")
        self.imp.import_id = f"ps_{self.uid}"
        settlement = {
            "id": f"stl_skip_{self.uid}",
            "amount": {"value": "not-a-number", "currency": "EUR"},
            "settledAt": "2024-03-20T00:00:00.000Z",
        }
        result = self.imp._process_settlement_for_import(settlement, self.company, self.bank_account)
        self.assertEqual(result.get("skipped"), 1)
        self.assertEqual(result.get("reason"), "Failed to create bank transaction")

    def test_process_settlement_malformed_date_records_error(self):
        self.expectErrorLog("Bulk Settlement Processing")
        result = self.imp._process_settlement_for_import(
            {"id": "stl_baddate", "settledAt": "garbage-date"}, self.company, self.bank_account
        )
        self.assertIn("error", result)


class TestSaveImportRecordBranches(_BulkImporterSweepBase):
    """_save_import_record fallback / non-existent bank / malformed results."""

    def _results(self, **over):
        base = {
            "import_id": f"sr_{self.uid}",
            "strategy": "hybrid",
            "company": self.company,
            "bank_account": self.bank_account,
            "status": "completed",
            "date_range": {"from": "2024-03-01T00:00:00+00:00", "to": "2024-03-31T00:00:00+00:00"},
            "transactions": {
                "settlements_imported": 0,
                "payments_imported": 1,
                "duplicates_skipped": 0,
                "errors": 0,
                "total_imported": 1,
            },
        }
        base.update(over)
        return base

    def test_fallback_bank_account_used_when_missing(self):
        """With no bank_account in results, _save_import_record falls back to the
        first Bank Account in the system and still persists the record."""
        self.imp.import_id = f"sr_{self.uid}"
        self.imp._save_import_record(self._results(bank_account=None))
        rec = frappe.db.get_value(
            "MT940 Import", {"import_summary": ["like", f"%sr_{self.uid}%"]}, "bank_account"
        )
        self.assertTrue(rec)  # some fallback bank account was assigned

    def test_nonexistent_bank_account_branch(self):
        """A bank_account value that does not exist exercises the existence-check /
        available-accounts diagnostic branch; persistence still does not raise."""
        self.expectErrorLog("Bulk Import Record")
        self.imp.import_id = f"srx_{self.uid}"
        # Should not raise even though the bank account does not exist.
        self.imp._save_import_record(
            self._results(import_id=f"srx_{self.uid}", bank_account=f"NONEXISTENT-{self.uid}")
        )

    def test_malformed_results_handled(self):
        """Results missing the 'status' key raise inside the builder; the method
        swallows it (logs) rather than propagating."""
        self.expectErrorLog("Bulk Import Record")
        self.imp.import_id = f"srbad_{self.uid}"
        broken = self._results()
        broken.pop("status")
        # Must not raise.
        self.imp._save_import_record(broken)


class TestEstimateImportSizeError(_BulkImporterSweepBase):
    """estimate_import_size records an error when the settlements API fails."""

    def test_settlement_api_failure_sets_error(self):
        self.imp.settlements_client = _RaisingSettlementsClient(RuntimeError("api down"))
        est = self.imp.estimate_import_size(
            datetime(2024, 3, 1, tzinfo=timezone.utc),
            datetime(2024, 3, 31, tzinfo=timezone.utc),
            "settlements",
        )
        self.assertIn("error", est)


class TestRunBulkImportEndpoint(_BulkImporterSweepBase):
    """run_bulk_import whitelisted endpoint: success + bad-date paths."""

    def test_bad_date_returns_failed(self):
        self.expectErrorLog("Bulk Import API")
        result = run_bulk_import("not-a-date", "2024-03-31", "hybrid", self.company, self.bank_account)
        self.assertEqual(result["status"], "failed")
        self.assertIn("error", result)

    def _stub_module_clients(self, settlements):
        """Replace the two Mollie client classes at the module boundary; returns
        a restore() callable. Only the live HTTP/SDK layer is stubbed."""
        orig = (bti_module.SettlementsClient, bti_module.BalancesClient)

        class _StubBalances:
            def __init__(self, *a, **k):
                pass

        bti_module.SettlementsClient = lambda *a, **k: _StubSettlementsClient(settlements)
        bti_module.BalancesClient = _StubBalances

        def restore():
            bti_module.SettlementsClient, bti_module.BalancesClient = orig

        return restore

    def test_success_path_with_stubbed_clients(self):
        """The endpoint builds its own importer; stub the Mollie client classes at
        the module boundary so the full endpoint body runs without live HTTP."""
        settlement = {
            "id": f"stl_ep_{self.uid}",
            "amount": {"value": "18.00", "currency": "EUR"},
            "settledAt": "2024-03-20T00:00:00.000Z",
        }
        restore = self._stub_module_clients([settlement])
        try:
            result = run_bulk_import(
                "2024-03-01", "2024-03-31", "settlements", self.company, self.bank_account
            )
        finally:
            restore()

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["transactions"]["settlements_imported"], 1)
        self.assertEqual(result["company"], self.company)
        self.assertTrue(
            frappe.db.exists("Bank Transaction", {"reference_number": f"stl_ep_{self.uid}"})
        )

    def test_estimate_bulk_import_size_success(self):
        """The whitelisted estimate endpoint returns a structured estimate for valid
        dates (its happy path), counting the settlements the stub client returns."""
        from verenigingen.verenigingen_payments.clients.bulk_transaction_importer import (
            estimate_bulk_import_size,
        )

        restore = self._stub_module_clients([{"id": "a"}, {"id": "b"}])
        try:
            est = estimate_bulk_import_size("2024-03-01", "2024-03-31", "settlements")
        finally:
            restore()
        self.assertNotIn("error", est)
        self.assertEqual(est["settlements_count"], 2)
        self.assertEqual(est["estimated_transactions"], 2)
