"""
Real tests for the Mollie bulk transaction importer's pure / DB-backed helpers.

Instantiates the real BulkTransactionImporter (which builds the real Mollie API
clients from configured settings - no mocking) and exercises the helpers that do
NOT require live Mollie HTTP calls: strategy mapping, custom-field validation
and duplicate detection. These are the branches that the existing end-to-end
consumer test does not reach.

Covers verenigingen/verenigingen_payments/clients/bulk_transaction_importer.py:
    - _map_strategy_for_doctype
    - _validate_mollie_custom_fields
    - _check_existing_payment_transaction
    - estimate_import_size structure
"""

from datetime import datetime, timezone

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.clients.bulk_transaction_importer import (
    BulkTransactionImporter,
)


class TestBulkImporterStrategyMapping(EnhancedTestCase):
    """_map_strategy_for_doctype maps frontend strategies to DocType values."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.imp = BulkTransactionImporter()

    def test_known_strategies(self):
        self.assertEqual(self.imp._map_strategy_for_doctype("balances"), "balances_only")
        self.assertEqual(self.imp._map_strategy_for_doctype("settlements"), "balances_only")
        self.assertEqual(self.imp._map_strategy_for_doctype("hybrid"), "hybrid")

    def test_unknown_strategy_defaults_to_hybrid(self):
        self.assertEqual(self.imp._map_strategy_for_doctype("nonsense"), "hybrid")
        self.assertEqual(self.imp._map_strategy_for_doctype(""), "hybrid")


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


class TestBulkImporterDuplicateDetection(EnhancedTestCase):
    """_check_existing_payment_transaction."""

    def setUp(self):
        super().setUp()
        self.imp = BulkTransactionImporter()

    def test_check_existing_without_id_is_false(self):
        self.assertFalse(self.imp._check_existing_payment_transaction({}))
        self.assertFalse(self.imp._check_existing_payment_transaction({"id": None}))

    def test_check_existing_unknown_payment_is_false(self):
        self.assertFalse(self.imp._check_existing_payment_transaction({"id": "tr_unknown_never_imported"}))

    def _seed_bank_transaction_with_mollie_id(self, payment_id, submit):
        """Create a real Bank Transaction tagged with a Mollie payment id.

        _check_existing_payment_transaction only counts SUBMITTED (docstatus=1) rows.
        Bank Transactions the importer's dedup queries hit live across the
        per-test rollback only if committed, but frappe.db.exists reads
        uncommitted rows within the same transaction, so a plain insert/submit
        is sufficient here.
        """
        from verenigingen.verenigingen_payments.utils.bank_utils import get_or_create_unknown_bank

        # The harness-owned company, not a pick-first scan: the dedup lookups below are scoped
        # to an account (#2694), so which company the row lands on has to be one we name.
        company = self._get_test_company()
        bank = get_or_create_unknown_bank()
        ba = frappe.new_doc("Bank Account")
        ba.account_name = f"Bulk Dedup Account {self.uid}"
        ba.bank = bank
        ba.company = company
        ba.bank_account_no = f"NL00BULK{self.uid}"
        ba.insert()
        self.created_records.append(("Bank Account", ba.name))

        bt = frappe.new_doc("Bank Transaction")
        bt.date = frappe.utils.today()
        bt.bank_account = ba.name
        bt.company = company
        bt.currency = "EUR"
        bt.deposit = 42.0
        bt.custom_mollie_payment_id = payment_id
        bt.insert()
        if submit:
            bt.submit()
        self.created_records.append(("Bank Transaction", bt.name))
        return bt

    def test_check_existing_finds_submitted_payment(self):
        """A submitted Bank Transaction carrying the Mollie payment id is detected
        as already-imported (the docstatus=1 duplicate path)."""
        payment_id = f"tr_seeded_{self.uid}"
        bt = self._seed_bank_transaction_with_mollie_id(payment_id, submit=True)
        # Scope explicitly: unscoped, the importer resolves its OWN target (user/Global Defaults
        # company, its default or first Bank Account) and misses a row seeded elsewhere.
        self.assertTrue(
            self.imp._check_existing_payment_transaction(
                {"id": payment_id}, bank_account=bt.bank_account, company=bt.company
            )
        )

    def test_check_existing_ignores_unsubmitted_payment(self):
        """A draft (docstatus=0) Bank Transaction must NOT count as already-imported
        for _check_existing_payment_transaction (which filters docstatus=1)."""
        payment_id = f"tr_draft_{self.uid}"
        bt = self._seed_bank_transaction_with_mollie_id(payment_id, submit=False)
        # Same scope as the positive test, so the draft is the ONLY reason this is False.
        self.assertFalse(
            self.imp._check_existing_payment_transaction(
                {"id": payment_id}, bank_account=bt.bank_account, company=bt.company
            )
        )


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
