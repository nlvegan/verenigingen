#!/usr/bin/env python3

from verenigingen.utils.validation_utilities import DocumentExistenceValidator
"""
Comprehensive QA Test Suite for Mollie Bulk Transaction Consumer Data Capture

This test suite provides comprehensive quality assurance testing for the enhanced consumer
data capture implementation in Mollie bulk transaction imports, focusing on:

1. IBAN Validation Testing
2. Settlement Amount Testing

The consumer data and member matching tests went with the "payments" import strategy (#4009).

Architecture:
- Uses EnhancedTestCase for robust test infrastructure
- Tests with actual Mollie API response formats
"""

import unittest
from datetime import datetime
import time

import frappe
from frappe.utils import getdate, random_string

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.clients.bulk_transaction_importer import BulkTransactionImporter


class TestMollieBulkTransactionConsumerDataQA(EnhancedTestCase):
    """
    Comprehensive QA test suite for enhanced consumer data capture in Mollie bulk imports
    
    Test Categories:
    - IBAN Validation (European formats, edge cases)
    - Settlement amounts (missing amounts refused, valid ones imported)
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ensure_mollie_bank_transaction_custom_fields()

    @staticmethod
    def _ensure_mollie_bank_transaction_custom_fields():
        """Provision the Mollie custom fields on Bank Transaction.

        BulkTransactionImporter._validate_mollie_custom_fields() requires these
        9 fields and raises (swallowed -> returns None) if any are absent. They
        are installed in production via verenigingen/fixtures/custom_field.json
        (synced on migrate). This helper is a defensive guard so the test stays
        self-contained even on a DB where that fixture has not been synced.
        """
        from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

        required = [
            ("custom_mollie_settlement_id", "Mollie Settlement ID"),
            ("custom_mollie_payment_id", "Mollie Payment ID"),
            ("custom_mollie_reference", "Mollie Reference"),
            ("custom_mollie_status", "Mollie Status"),
            ("custom_mollie_method", "Mollie Method"),
            ("custom_mollie_consumer_name", "Mollie Consumer Name"),
            ("custom_mollie_consumer_account", "Mollie Consumer Account"),
            ("custom_mollie_import_source", "Mollie Import Source"),
            ("custom_import_batch_id", "Import Batch ID"),
        ]
        meta = frappe.get_meta("Bank Transaction")
        existing = {f.fieldname for f in meta.fields}
        missing = [
            {"fieldname": fn, "label": lbl, "fieldtype": "Data", "insert_after": "description"}
            for fn, lbl in required
            if fn not in existing
        ]
        if missing:
            create_custom_fields({"Bank Transaction": missing}, ignore_validate=True)
            frappe.clear_cache(doctype="Bank Transaction")

    def setUp(self):
        """Set up test environment with realistic Dutch association data"""
        super().setUp()

        # No per-test cleanup list here: EnhancedTestCase's captured-insert drain
        # owns teardown of every row inserted below (#1159). Do not add a site-wide
        # delete in tearDown; it removes other tests' rows.

        # Initialize bulk importer for testing
        self.bulk_importer = BulkTransactionImporter()
        
        # Create test company and bank account
        self.test_company = self._create_test_company()
        self.test_bank_account = self._create_test_bank_account()
        
    def _validate_iban_format(self, iban):
        """Boolean IBAN validity check.

        The importer no longer exposes a private ``_validate_iban_format``
        helper; it delegates to the shared ``validate_iban`` validator which
        returns a ``{"valid": bool, ...}`` dict (incl. mod-97 checksum). This
        wrapper preserves the boolean-returning contract these tests rely on.
        """
        from verenigingen.utils.validation.iban_validator import validate_iban

        if iban is None:
            return False
        try:
            return bool(validate_iban(iban).get("valid"))
        except Exception:
            return False

    def test_teardown_does_not_delete_foreign_test_bank_transactions(self):
        """#1159 tripwire: this class must not re-add a site-wide delete as a tearDown override.

        The old tearDown deleted EVERY Bank Transaction whose description matched
        %TEST% site-wide. This is NOT a behaviour test of the drain: it would not
        catch the same delete added via addCleanup, tearDownClass or setUp. The
        no-leak claim rests on the module-level row-count delta (see the PR body),
        not on this test. The harness tearDown is stubbed because it ends in a
        rollback that would hide the uncommitted foreign row; only the class-owned
        tearDown logic runs.
        """
        from unittest import mock

        from verenigingen.tests.fixtures.enhanced_test_factory import suspend_insert_capture

        with suspend_insert_capture():
            foreign = frappe.get_doc(
                {
                    "doctype": "Bank Transaction",
                    "date": getdate(),
                    "bank_account": self.test_bank_account.name,
                    "deposit": 1,
                    "currency": "EUR",
                    "description": "TEST foreign row owned by another suite",
                }
            ).insert(ignore_permissions=True)

        with mock.patch.object(EnhancedTestCase, "tearDown"):
            type(self).tearDown(self)

        self.assertTrue(frappe.db.exists("Bank Transaction", foreign.name))

    # ============================================================================
    # 1. IBAN Validation Testing
    # ============================================================================
    
    def test_iban_validation_european_formats(self):
        """Test IBAN validation with various European IBAN formats"""
        valid_ibans = [
            # Netherlands
            "NL91ABNA0417164300",
            "NL20INGB0001234567",
            # Germany  
            "DE89370400440532013000",
            "DE12500105170648489890",
            # Belgium
            "BE68539007547034",
            "BE62510007547061",
            # France
            "FR1420041010050500013M02606",
            "FR7630006000011234567890189",
            # Spain
            "ES9121000418450200051332",
            # Italy
            "IT60X0542811101000000123456",
            # Austria
            "AT611904300234573201",
            # Luxembourg
            "LU280019400644750000"
        ]
        
        for iban in valid_ibans:
            with self.subTest(iban=iban):
                # Test without spaces
                self.assertTrue(
                    self._validate_iban_format(iban),
                    f"IBAN {iban} should be valid"
                )
                
                # Test with spaces (common user input format)
                spaced_iban = " ".join([iban[i:i+4] for i in range(0, len(iban), 4)])
                self.assertTrue(
                    self._validate_iban_format(spaced_iban),
                    f"Spaced IBAN {spaced_iban} should be valid"
                )
    
    def test_iban_validation_invalid_formats(self):
        """Test IBAN validation with invalid formats"""
        invalid_ibans = [
            "",  # Empty string
            None,  # None value
            "NL91",  # Too short
            "NL91ABNA041716430012345678901234567890",  # Too long
            "123456789012345",  # No country code
            "NLABNA0417164300",  # Missing check digits
            "NL91ABNA041716430G",  # Invalid characters
            "XX91ABNA0417164300",  # Invalid country code
            "NL9AABNA0417164300",  # Letters in check digits
            "INVALID_IBAN",  # Completely invalid format
        ]
        
        for iban in invalid_ibans:
            with self.subTest(iban=iban):
                self.assertFalse(
                    self._validate_iban_format(iban),
                    f"IBAN {iban} should be invalid"
                )
    
    def test_iban_validation_edge_cases(self):
        """Test IBAN validation with edge cases"""
        edge_cases = [
            ("NL91 ABNA 0417 1643 00", True),  # Spaces
            ("nl91abna0417164300", True),  # Lowercase (should be normalized)
            ("NL91-ABNA-0417-1643-00", False),  # Dashes are invalid characters (validator only strips spaces)
            ("  NL91ABNA0417164300  ", True),  # Leading/trailing spaces
            ("NL91\nABNA0417164300", False),  # Newlines (invalid)
            ("NL91\tABNA0417164300", False),  # Tabs (invalid)
        ]
        
        for iban, expected_valid in edge_cases:
            with self.subTest(iban=repr(iban), expected=expected_valid):
                result = self._validate_iban_format(iban)
                self.assertEqual(
                    result, expected_valid,
                    f"IBAN {repr(iban)} validation result should be {expected_valid}"
                )
    
    def test_iban_validation_performance(self):
        """Test IBAN validation performance with large batches"""
        # Generate test IBANs for performance testing
        valid_ibans = ["NL91ABNA0417164300", "DE89370400440532013000", "BE68539007547034"] * 100
        invalid_ibans = ["INVALID", "TOO_SHORT", "TOOLONGTOBEVALIDIBAN123456789"] * 100
        
        all_ibans = valid_ibans + invalid_ibans
        
        # Time the validation process
        start_time = time.time()
        results = [self._validate_iban_format(iban) for iban in all_ibans]
        end_time = time.time()
        
        # Performance assertions
        total_time = end_time - start_time
        self.assertLess(total_time, 5.0, f"IBAN validation took too long: {total_time:.2f}s for {len(all_ibans)} IBANs")
        
        # Accuracy assertions
        expected_valid_count = len(valid_ibans)
        actual_valid_count = sum(results)
        self.assertEqual(actual_valid_count, expected_valid_count, "IBAN validation accuracy failed")
    
    # ============================================================================
    # 2. Settlement Amount Testing
    # ============================================================================
    
    # #4224: an amount that is missing or unusable is REFUSED, never imported as 0.00

    def _settlement_probe(self, settlement):
        """Real settlement creation path; return (result, Bank Transactions for the id, Error Log rows)."""
        self.expectErrorLog("Bulk Settlement Import")
        start = frappe.utils.now_datetime()
        result = self.bulk_importer._create_bank_transaction_from_settlement(
            settlement,
            datetime.fromisoformat("2024-01-15T19:00:00+00:00"),
            self.test_company.name,
            self.test_bank_account.name,
        )
        rows = frappe.get_all(
            "Bank Transaction",
            filters={"custom_mollie_settlement_id": settlement["id"]},
            fields=["name", "docstatus"],
        )
        logs = frappe.get_all(
            "Error Log", filters={"method": "Bulk Settlement Import", "creation": [">=", start]}, pluck="name"
        )
        return result, rows, logs

    def test_settlement_without_amount_is_refused_with_error_log_and_no_bank_transaction(self):
        for label, extra in {"no_key": {}, "none": {"amount": None}, "value_empty": {"amount": {"value": ""}}}.items():
            with self.subTest(case=label):
                settlement = {"id": f"stl_TEST_noamt_{label}_{random_string(6)}", "reference": "ref", **extra}
                result, rows, logs = self._settlement_probe(settlement)
                self.assertIsNone(result)
                self.assertEqual(rows, [])
                self.assertTrue(logs, "the refusal must be traceable in the Error Log")

    def test_valid_settlement_is_still_imported(self):
        """Control: the settlement refusal must not catch a real settlement."""
        settlement = {
            "id": f"stl_TEST_ok_{random_string(6)}",
            "reference": "ref",
            "amount": {"value": "100.00", "currency": "EUR"},
        }
        result, rows, _logs = self._settlement_probe(settlement)
        self.assertIsNotNone(result)
        self.assertEqual([r.name for r in rows], [result.name])

    # ============================================================================
    # Helper Methods
    # ============================================================================
    
    def _create_test_company(self):
        """Create test company for transactions"""
        company_name = f"TEST Company {random_string(8)}"
        
        if not DocumentExistenceValidator.check_document_exists("Company", company_name):
            company = frappe.get_doc({
                "doctype": "Company",
                "company_name": company_name,
                "abbr": f"TC{random_string(3)}",
                "default_currency": "EUR",
                "country": "Netherlands",
                # valuation_method is reqd on Company; framework does not
                # auto-apply the field default when inserting via get_doc(dict).
                "valuation_method": "FIFO"
            })
            company.insert()
            return company
        return frappe.get_doc("Company", company_name)
    
    def _create_test_bank_account(self):
        """Create test bank account for transactions"""
        # Try to find an existing bank account first
        existing_account = frappe.db.get_value(
            "Bank Account", 
            {"company": self.test_company.name}, 
            "name"
        )
        
        if existing_account:
            return frappe.get_doc("Bank Account", existing_account)
        
        # Create a test bank first
        bank_name = f"TEST Bank {random_string(6)}"
        if not DocumentExistenceValidator.check_document_exists("Bank", bank_name):
            bank = frappe.get_doc({
                "doctype": "Bank",
                "bank_name": bank_name
            })
            bank.insert()
        
        # Create bank account. A company bank account (is_company_account=1)
        # requires a linked GL Account; create a dedicated Bank-type GL account
        # under the test company so insert() validation passes.
        gl_account = self._get_or_create_bank_gl_account()

        account_name = f"TEST Bank Account {random_string(8)}"
        if not DocumentExistenceValidator.check_document_exists("Bank Account", account_name):
            bank_account = frappe.get_doc({
                "doctype": "Bank Account",
                "account_name": account_name,
                "bank": bank_name,
                "company": self.test_company.name,
                "account": gl_account,
                "is_default": 1,
                "is_company_account": 1
            })
            bank_account.insert()
            return bank_account
        return frappe.get_doc("Bank Account", account_name)

    def _get_or_create_bank_gl_account(self):
        """Return a Bank-type GL Account for the test company.

        ERPNext requires a company Bank Account to link a GL Account; reuse an
        existing Bank-type account if one exists, otherwise create one under the
        company's root.
        """
        existing = frappe.db.get_value(
            "Account",
            {"company": self.test_company.name, "account_type": "Bank", "is_group": 0},
            "name",
        )
        if existing:
            return existing

        # Find a parent group account to attach the new bank account under.
        parent = frappe.db.get_value(
            "Account",
            {"company": self.test_company.name, "account_type": "Bank", "is_group": 1},
            "name",
        ) or frappe.db.get_value(
            "Account",
            {"company": self.test_company.name, "is_group": 1, "root_type": "Asset"},
            "name",
        )

        account = frappe.get_doc({
            "doctype": "Account",
            "account_name": f"TEST Bank GL {random_string(6)}",
            "company": self.test_company.name,
            "parent_account": parent,
            "account_type": "Bank",
            "is_group": 0,
        })
        account.insert()
        return account.name
    
if __name__ == "__main__":
    # Run the test suite
    unittest.main()
