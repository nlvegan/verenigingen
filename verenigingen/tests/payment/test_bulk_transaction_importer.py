"""
Real tests for the Mollie bulk transaction importer's pure / DB-backed helpers.

Instantiates the real BulkTransactionImporter (which builds the real Mollie API
clients from configured settings - no mocking) and exercises the helpers that do
NOT require live Mollie HTTP calls: strategy mapping and custom-field
validation. These are the branches that the existing end-to-end
consumer test does not reach.

Covers verenigingen/verenigingen_payments/clients/bulk_transaction_importer.py:
    - _map_strategy_for_doctype
    - _validate_mollie_custom_fields
    - estimate_import_size structure
"""

from datetime import datetime, timezone

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.clients.bulk_transaction_importer import (
    BulkTransactionImporter,
)


class TestBulkImporterStrategyMapping(EnhancedTestCase):
    """_map_strategy_for_doctype maps importer strategies to DocType values."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.imp = BulkTransactionImporter()

    def test_known_strategies(self):
        self.assertEqual(self.imp._map_strategy_for_doctype("settlements"), "balances_only")
        self.assertEqual(self.imp._map_strategy_for_doctype("hybrid"), "hybrid")


class TestBulkImporterCustomFieldValidation(EnhancedTestCase):
    """_validate_mollie_custom_fields against the real Bank Transaction meta."""

    def setUp(self):
        super().setUp()
        self.imp = BulkTransactionImporter()

    def test_required_custom_fields_present(self):
        """The Mollie custom fields must exist on Bank Transaction; if all present,
        validation completes without raising."""
        # Should not raise - the app ships these custom fields via fixtures.
        self.imp._validate_mollie_custom_fields()

        # Belt-and-braces: confirm the meta actually carries them.
        meta_fields = {f.fieldname for f in frappe.get_meta("Bank Transaction").fields}
        for required in ("custom_mollie_payment_id", "custom_mollie_settlement_id"):
            self.assertIn(required, meta_fields)


class _StubSettlementsClient:
    """Settlements client stand-in; records calls so a test can prove it was used."""

    def __init__(self, settlements=None, exc=None):
        self._settlements = settlements or []
        self._exc = exc
        self.calls = []

    def get_settlements_by_date_range(self, from_str, to_str):
        self.calls.append((from_str, to_str))
        if self._exc:
            raise self._exc
        return list(self._settlements)


class TestBulkImporterEstimateSize(EnhancedTestCase):
    """estimate_import_size against stub clients (no live Mollie API; #4083).

    Only the HTTP client boundary is stubbed; the estimate arithmetic is real.
    """

    FROM_DATE = datetime(2024, 1, 1, tzinfo=timezone.utc)
    TO_DATE = datetime(2024, 1, 31, tzinfo=timezone.utc)

    def setUp(self):
        super().setUp()
        self.imp = BulkTransactionImporter()

    def _stub(self, **kwargs):
        stub = _StubSettlementsClient(**kwargs)
        self.imp.settlements_client = stub
        return stub

    def test_hybrid_counts_settlements_from_the_client(self):
        fixture = [{"id": "stl_a"}, {"id": "stl_b"}, {"id": "stl_c"}, {"id": "stl_d"}]
        stub = self._stub(settlements=fixture)

        result = self.imp.estimate_import_size(self.FROM_DATE, self.TO_DATE, "hybrid")

        self.assertEqual(stub.calls, [("2024-01-01", "2024-01-31")])
        self.assertNotIn("error", result)
        self.assertEqual(result["settlements_count"], len(fixture))
        self.assertEqual(result["estimated_transactions"], len(fixture))

    def test_settlements_strategy_total_equals_fixture_size(self):
        fixture = [{"id": f"stl_{n}"} for n in range(7)]
        self._stub(settlements=fixture)

        result = self.imp.estimate_import_size(self.FROM_DATE, self.TO_DATE, "settlements")

        self.assertEqual(result["settlements_count"], len(fixture))
        self.assertEqual(result["estimated_transactions"], len(fixture))

    def test_settlements_client_failure_reports_error_not_success_shape(self):
        stub = self._stub(exc=RuntimeError("mollie down"))

        result = self.imp.estimate_import_size(self.FROM_DATE, self.TO_DATE, "hybrid")

        self.assertEqual(len(stub.calls), 1)
        self.assertIn("mollie down", result["error"])
        self.assertNotIn("settlements_count", result)
