#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SEPA XML Adapter Unit Tests

Tests for the SEPAXMLAdapter service that bridges Direct Debit Batch documents
with the EnhancedSEPAXMLGenerator.

Focus Areas:
- Transaction building from batch invoices
- Mandate sign date lookup with DB fallback
- Mandate data caching
- Sequence type mapping
- XML generation via adapter
"""

import unittest
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, today

from verenigingen.tests.support.sepa_test_configuration import apply_sepa_test_configuration
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import (
    BatchValidationSummary,
    SEPAXMLAdapter,
    get_sepa_xml_adapter,
)
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import invoice_name_from_end_to_end_id
from verenigingen.verenigingen_payments.utils.sepa_xml_enhanced_generator import (
    SEPASequenceType,
)


_SEEDED_MANDATE_IDS = set()


def tearDownModule():
    for reference in _SEEDED_MANDATE_IDS:
        frappe.db.delete("SEPA Mandate", {"mandate_id": reference})


def seed_sales_invoice(name):
    """Shortcut: only what the adapter reads. A row whose invoice does not exist is left out."""
    if frappe.db.exists("Sales Invoice", name):
        return
    invoice = frappe.new_doc("Sales Invoice")
    invoice.name = name
    invoice.update({"docstatus": 1, "currency": "EUR", "outstanding_amount": 50})
    invoice.db_insert()


def seed_mandate(
    reference, sign_date=date(2024, 6, 15), bic="ABNANL2A", status="Active", iban="NL91ABNA0417164300"
):
    """Insert a real SEPA Mandate row for `reference`.

    Since #3486 (ruling #3048) the adapter takes DtOfSgntr and the debtor BIC from the
    row's Active mandate, so a row with a made-up mandate reference has no source for
    either. `db_insert` skips the one-Active-mandate-per-member validation, which is not
    what these adapter tests are about; the adapter reads the stored columns.
    """
    # mandate_id is unique and a failed earlier run may have left the row behind.
    frappe.db.delete("SEPA Mandate", {"mandate_id": reference})
    _SEEDED_MANDATE_IDS.add(reference)
    mandate = frappe.new_doc("SEPA Mandate")
    mandate.update(
        {
            "name": f"{reference}-{frappe.generate_hash(length=6)}",
            "mandate_id": reference,
            "status": status,
            "sign_date": sign_date,
            "bic": bic,
            "iban": iban,
        }
    )
    mandate.db_insert()
    return mandate


class TestSEPAXMLAdapter(FrappeTestCase):
    """Unit tests for SEPAXMLAdapter"""

    def setUp(self):
        """Set up test fixtures"""
        super().setUp()
        self.adapter = SEPAXMLAdapter()

    def tearDown(self):
        """Clean up after tests"""
        super().tearDown()
        self.adapter.clear_cache()

    def test_sequence_type_mapping(self):
        """Test mapping of sequence type strings to enums"""
        test_cases = [
            ("FRST", SEPASequenceType.FRST),
            ("RCUR", SEPASequenceType.RCUR),
            ("OOFF", SEPASequenceType.OOFF),
            ("FNAL", SEPASequenceType.FNAL),
        ]

        for type_str, expected in test_cases:
            result = self.adapter._get_sequence_type(type_str)
            self.assertEqual(result, expected, f"Expected {expected} for '{type_str}', got {result}")

    def test_sequence_type_blank_unknown_and_scheme_values_are_refused(self):
        """#2839: no default. The message names the invoice."""
        for bad in ("CORE", "", None, "INVALID", "rcur"):
            with self.assertRaises(frappe.ValidationError, msg=repr(bad)) as ctx:
                self.adapter._get_sequence_type(bad, "INV-S2839-X")
            self.assertIn("INV-S2839-X", str(ctx.exception))

    def test_mandate_sign_date_comes_from_the_active_mandate_not_the_row(self):
        """#3486 / ruling #3048 (inverts test_mandate_sign_date_from_invoice_item, which
        asserted the row's date won: the superseded premise). The mandate's date is sent;
        a different row date is ignored."""
        seed_mandate("MAND-001", sign_date=date(2024, 1, 2))
        mock_invoice = MagicMock()
        mock_invoice.mandate_sign_date = date(2024, 6, 15)
        mock_invoice.mandate_reference = "MAND-001"
        mock_invoice.member = None

        result_date, used_fallback = self.adapter._get_mandate_sign_date(mock_invoice)

        self.assertEqual(result_date, date(2024, 1, 2))
        self.assertFalse(used_fallback)

    def test_a_row_sign_date_is_not_a_fallback_when_there_is_no_active_mandate(self):
        """#3486 (inverts test_mandate_sign_date_from_invoice_item_string). With no Active
        mandate the row's own date is NOT used; the lookup reports the flagged
        missing-date result, which strict mode turns into a refusal."""
        seed_mandate("MAND-001", sign_date=date(2024, 6, 15), status="Cancelled")
        mock_invoice = MagicMock()
        mock_invoice.mandate_sign_date = "2024-06-15"
        mock_invoice.mandate_reference = "MAND-001"
        mock_invoice.member = None

        result_date, used_fallback = self.adapter._get_mandate_sign_date(mock_invoice)

        self.assertEqual(result_date, getdate())
        self.assertTrue(used_fallback)

    def test_mandate_sign_date_caching(self):
        """Test that mandate sign dates are cached"""
        # Pre-populate cache
        self.adapter._mandate_cache["MAND-001"] = {"sign_date": date(2024, 3, 10)}

        mock_invoice = MagicMock()
        mock_invoice.mandate_sign_date = None
        mock_invoice.mandate_reference = "MAND-001"
        mock_invoice.member = None

        result_date, used_fallback = self.adapter._get_mandate_sign_date(mock_invoice)

        self.assertEqual(result_date, date(2024, 3, 10))
        self.assertFalse(used_fallback)

    def test_mandate_sign_date_fallback_to_today(self):
        """Test mandate sign date falls back to today when no mandate found"""
        mock_invoice = MagicMock()
        mock_invoice.mandate_sign_date = None
        mock_invoice.mandate_reference = "NONEXISTENT-MANDATE"
        mock_invoice.member = None

        with patch.object(frappe.db, "get_value", return_value=None):
            result_date, used_fallback = self.adapter._get_mandate_sign_date(mock_invoice)

        self.assertEqual(result_date, getdate())
        self.assertTrue(used_fallback)  # Should indicate fallback was used

    def test_clear_cache(self):
        """Test cache clearing"""
        self.adapter._mandate_cache["MAND-001"] = {"sign_date": date(2024, 1, 1)}
        self.adapter._mandate_cache["MAND-002"] = {"sign_date": date(2024, 2, 2)}

        self.assertEqual(len(self.adapter._mandate_cache), 2)

        self.adapter.clear_cache()

        self.assertEqual(len(self.adapter._mandate_cache), 0)

    def test_build_transaction_basic(self):
        """Test basic transaction building from invoice item"""
        mock_invoice = MagicMock()
        mock_invoice.invoice = "INV-2024-001"
        mock_invoice.amount = 50.00
        mock_invoice.currency = "EUR"
        mock_invoice.member_name = "Jan de Vries"
        mock_invoice.iban = "NL91ABNA0417164300"
        mock_invoice.bic = "ABNANL2A"
        mock_invoice.mandate_reference = "MAND-001"
        mock_invoice.mandate_sign_date = date(2024, 1, 15)
        mock_invoice.member = "MEM-001"
        mock_invoice.sequence_type = "RCUR"
        seed_mandate("MAND-001", sign_date=date(2024, 1, 15))

        transaction = self.adapter._build_transaction(mock_invoice)

        self.assertIsNotNone(transaction)
        # The shared builder always prefixes (#4002), so the id reads back as this invoice.
        self.assertEqual(transaction.end_to_end_id, "INV-INV-2024-001")
        self.assertEqual(invoice_name_from_end_to_end_id(transaction.end_to_end_id), "INV-2024-001")
        self.assertEqual(transaction.amount, Decimal("50.00"))
        self.assertEqual(transaction.currency, "EUR")
        self.assertEqual(transaction.debtor.name, "Jan de Vries")
        self.assertEqual(transaction.debtor.iban, "NL91ABNA0417164300")
        self.assertEqual(transaction.mandate.mandate_id, "MAND-001")
        self.assertEqual(transaction.mandate.date_of_signature, date(2024, 1, 15))
        self.assertEqual(transaction.sequence_type, SEPASequenceType.RCUR)

    def test_build_transaction_does_not_default_blank_currency_to_eur(self):
        """#1464: `_build_transaction` used to build
        `currency=invoice_item.currency or "EUR"`, silently treating a
        blank/missing currency as EUR-safe instead of passing it through to
        the generator's own `_validate_transaction` (currency != "EUR"),
        which is the check meant to catch it."""
        mock_invoice = MagicMock()
        mock_invoice.invoice = "INV-2024-002"
        mock_invoice.amount = 50.00
        mock_invoice.currency = ""
        mock_invoice.member_name = "Jan de Vries"
        mock_invoice.iban = "NL91ABNA0417164300"
        mock_invoice.bic = "ABNANL2A"
        mock_invoice.mandate_reference = "MAND-002"
        mock_invoice.mandate_sign_date = date(2024, 1, 15)
        mock_invoice.member = "MEM-002"
        mock_invoice.sequence_type = "RCUR"
        seed_mandate("MAND-002", sign_date=date(2024, 1, 15))

        transaction = self.adapter._build_transaction(mock_invoice)

        self.assertEqual(transaction.currency, "", "a blank currency must not become 'EUR'")

    def test_build_transaction_uses_invoice_sequence_type(self):
        """Test that invoice-level sequence type overrides batch default"""
        mock_invoice = MagicMock()
        mock_invoice.invoice = "INV-2024-001"
        mock_invoice.amount = 50.00
        mock_invoice.currency = "EUR"
        mock_invoice.member_name = "Jan de Vries"
        mock_invoice.iban = "NL91ABNA0417164300"
        mock_invoice.bic = None
        mock_invoice.mandate_reference = "MAND-001"
        mock_invoice.mandate_sign_date = date(2024, 1, 15)
        mock_invoice.member = None
        mock_invoice.sequence_type = "FRST"  # Invoice has FRST
        seed_mandate("MAND-001", sign_date=date(2024, 1, 15))

        transaction = self.adapter._build_transaction(mock_invoice)

        # The row's own type is what ships
        self.assertEqual(transaction.sequence_type, SEPASequenceType.FRST)

    def test_singleton_instance(self):
        """Test that get_sepa_xml_adapter returns singleton"""
        adapter1 = get_sepa_xml_adapter()
        adapter2 = get_sepa_xml_adapter()

        self.assertIs(adapter1, adapter2)

    def test_end_to_end_id_is_prefixed_even_when_the_invoice_name_starts_with_it(self):
        """#4002: skipping the prefix for an `INV-` name made "INV-2024-001" ambiguous between
        the invoice `INV-2024-001` and the prefix + invoice `2024-001`; the pain.002 handlers
        could not read it back. The prefix is always added, so the id round-trips."""
        mock_invoice = MagicMock()
        mock_invoice.invoice = "INV-2024-001"  # Already has INV- prefix
        mock_invoice.amount = 50.00
        mock_invoice.currency = "EUR"
        mock_invoice.member_name = "Test Member"
        mock_invoice.iban = "NL91ABNA0417164300"
        mock_invoice.bic = None
        mock_invoice.mandate_reference = "MAND-001"
        mock_invoice.mandate_sign_date = date(2024, 1, 15)
        mock_invoice.member = None
        mock_invoice.sequence_type = "RCUR"

        seed_mandate("MAND-001", sign_date=date(2024, 1, 15))
        self.adapter._validation_summary = None  # Reset
        transaction = self.adapter._build_transaction(mock_invoice)

        self.assertEqual(transaction.end_to_end_id, "INV-INV-2024-001")
        self.assertEqual(invoice_name_from_end_to_end_id(transaction.end_to_end_id), "INV-2024-001")

    def test_end_to_end_id_adds_prefix_when_missing(self):
        """Test that EndToEndId adds INV- prefix when not present"""
        mock_invoice = MagicMock()
        mock_invoice.invoice = "2024-001"  # No INV- prefix
        mock_invoice.amount = 50.00
        mock_invoice.currency = "EUR"
        mock_invoice.member_name = "Test Member"
        mock_invoice.iban = "NL91ABNA0417164300"
        mock_invoice.bic = None
        mock_invoice.mandate_reference = "MAND-001"
        mock_invoice.mandate_sign_date = date(2024, 1, 15)
        mock_invoice.member = None
        mock_invoice.sequence_type = "RCUR"

        seed_mandate("MAND-001", sign_date=date(2024, 1, 15))
        self.adapter._validation_summary = None  # Reset
        transaction = self.adapter._build_transaction(mock_invoice)

        # Should add prefix
        self.assertEqual(transaction.end_to_end_id, "INV-2024-001")


class TestBatchValidationSummary(FrappeTestCase):
    """Tests for BatchValidationSummary dataclass"""

    def test_validation_summary_initialization(self):
        """Test default values"""
        summary = BatchValidationSummary()

        self.assertEqual(summary.total_invoices, 0)
        self.assertEqual(summary.successful_transactions, 0)
        self.assertEqual(summary.skipped_transactions, 0)
        self.assertEqual(summary.missing_mandate_dates, 0)
        self.assertEqual(summary.skipped_invoice_details, [])

    def test_has_issues_false_when_clean(self):
        """Test has_issues returns False when no issues"""
        summary = BatchValidationSummary(
            total_invoices=10,
            successful_transactions=10,
        )

        self.assertFalse(summary.has_issues)

    def test_has_issues_true_when_skipped(self):
        """Test has_issues returns True when transactions skipped"""
        summary = BatchValidationSummary(
            total_invoices=10,
            successful_transactions=9,
            skipped_transactions=1,
        )

        self.assertTrue(summary.has_issues)

    def test_has_issues_true_when_missing_dates(self):
        """Test has_issues returns True when mandate dates missing"""
        summary = BatchValidationSummary(
            total_invoices=10,
            successful_transactions=10,
            missing_mandate_dates=2,
        )

        self.assertTrue(summary.has_issues)

    def test_add_skipped(self):
        """Test adding skipped transaction details"""
        summary = BatchValidationSummary()

        summary.add_skipped("INV-001", "Missing IBAN")
        summary.add_skipped("INV-002", "Invalid amount")

        self.assertEqual(summary.skipped_transactions, 2)
        self.assertEqual(len(summary.skipped_invoice_details), 2)
        self.assertEqual(summary.skipped_invoice_details[0]["invoice"], "INV-001")
        self.assertEqual(summary.skipped_invoice_details[0]["reason"], "Missing IBAN")


class TestSEPAXMLAdapterIntegration(FrappeTestCase):
    """Integration tests for SEPA XML adapter with database"""

    @classmethod
    def setUpClass(cls):
        """Set up SEPA configuration for testing"""
        super().setUpClass()
        cls._setup_sepa_test_configuration()

    @classmethod
    def _setup_sepa_test_configuration(cls):
        """Configure SEPA settings for testing.

        Third instance of #513's failure mode, found by grepping for the class
        rather than the file: this wrote the right doctype with the right field
        names, but through ``save()``, so the Single's dangling ``webhook_user``
        Link failed validation here exactly as it did in
        ``test_direct_debit_batch_refactoring`` -- and the ``except`` hid it.
        """
        cls.eur_company = apply_sepa_test_configuration()

    def test_prefetch_mandate_data(self):
        """Test bulk prefetching of mandate data"""
        adapter = SEPAXMLAdapter()

        # Create mock invoices
        mock_invoices = []
        for i in range(3):
            mock_inv = MagicMock()
            mock_inv.mandate_sign_date = None  # No sign date on invoice
            mock_inv.mandate_reference = f"MAND-TEST-{i}"
            mock_invoices.append(mock_inv)

        # Should not fail even with no mandates in DB
        adapter._prefetch_mandate_data(mock_invoices)

        # Cache should still be empty if no mandates exist
        # but the method should complete without error

    def test_mandate_sign_date_not_hardcoded(self):
        """
        Test that mandate sign date is NOT hardcoded to 2023-01-01.

        This is the key fix that this consolidation addresses.
        """
        adapter = SEPAXMLAdapter()

        # #3486: the date comes from the Active mandate. The row carries the old
        # hardcoded value on purpose, so this test also fails if the row wins.
        seed_mandate("MAND-001", sign_date=date(2024, 8, 20))
        mock_invoice = MagicMock()
        mock_invoice.mandate_sign_date = date(2023, 1, 1)
        mock_invoice.mandate_reference = "MAND-001"
        mock_invoice.member = None

        # _get_mandate_sign_date returns (sign_date, used_fallback).
        result, used_fallback = adapter._get_mandate_sign_date(mock_invoice)

        # Should NOT be 2023-01-01
        self.assertNotEqual(result, date(2023, 1, 1))
        # Should be the mandate's date (and not a today() fallback)
        self.assertEqual(result, date(2024, 8, 20))
        self.assertFalse(used_fallback)


class TestSEPAXMLAdapterXMLGeneration(FrappeTestCase):
    """Tests for XML generation via adapter"""

    def setUp(self):
        """Set up test fixtures"""
        super().setUp()
        self.adapter = SEPAXMLAdapter()

    def test_xml_contains_correct_mandate_sign_date(self):
        """
        Test that generated XML contains correct mandate sign dates.

        This is the critical test that verifies the fix for the hardcoded
        DtOfSgntr = "2023-01-01" issue.
        """
        # Create a mock batch document
        mock_batch = MagicMock()
        mock_batch.name = "BATCH-TEST-001"
        mock_batch.batch_date = date.today()
        mock_batch.batch_type = "CORE"  # SEPA scheme -> LclInstrm
        mock_batch.sequence_type = "RCUR"  # SEPA sequence -> SeqTp (adapter reads this)
        mock_batch.entry_count = 1
        mock_batch.total_amount = 50.00

        # Create mock invoice with specific sign date
        mock_invoice = MagicMock()
        mock_invoice.invoice = "INV-2024-001"
        mock_invoice.amount = 50.00
        mock_invoice.currency = "EUR"
        mock_invoice.member_name = "Test Member"
        mock_invoice.iban = "NL91ABNA0417164300"
        mock_invoice.bic = "ABNANL2A"
        mock_invoice.mandate_reference = "MAND-TEST-001"
        mock_invoice.mandate_sign_date = date(2024, 6, 15)  # Specific date
        mock_invoice.member = None
        mock_invoice.sequence_type = "RCUR"
        seed_mandate("MAND-TEST-001", sign_date=date(2024, 6, 15))

        mock_batch.invoices = [mock_invoice]

        # Mock SEPA configuration
        mock_settings = {
            "organization_name": "Test Vereniging",
            "iban": "NL91ABNA0417164300",
            "bic": "ABNANL2A",
            "creditor_id": "NL12ZZZ123456789",
        }

        # Patch only the settings source. The adapter then builds a real
        # SEPACreditor from this dict via _build_creditor_from_settings; the
        # previous code additionally stubbed that builder to a bare MagicMock,
        # whose .name failed the SEPA character-set regex during validation.
        from verenigingen.verenigingen_payments.services.sepa_configuration_service import (
            sepa_config_service,
        )

        with patch.object(sepa_config_service, "get_sepa_settings", return_value=mock_settings):
            try:
                xml_string = self.adapter.generate_xml_for_batch(
                    batch_doc=mock_batch,
                    message_id="MSG-TEST-001",
                    payment_info_id="PMT-TEST-001",
                )

                # Parse XML and verify sign date
                root = ET.fromstring(xml_string)

                # Find DtOfSgntr elements
                ns = {"sepa": "urn:iso:std:iso:20022:tech:xsd:pain.008.001.08"}
                sign_dates = root.findall(".//sepa:DtOfSgntr", ns) or root.findall(
                    ".//{urn:iso:std:iso:20022:tech:xsd:pain.008.001.08}DtOfSgntr"
                )

                self.assertGreater(len(sign_dates), 0, "No DtOfSgntr element found in XML")

                # Verify the date is correct (2024-06-15), NOT the hardcoded 2023-01-01
                for sign_date_elem in sign_dates:
                    self.assertEqual(
                        sign_date_elem.text, "2024-06-15", f"Expected 2024-06-15, got {sign_date_elem.text}"
                    )
                    # Most importantly: NOT the old hardcoded value
                    self.assertNotEqual(
                        sign_date_elem.text,
                        "2023-01-01",
                        "DtOfSgntr still contains hardcoded 2023-01-01 value!",
                    )

            except Exception as e:
                # If configuration is incomplete, skip the test with informative message
                if "Missing required SEPA settings" in str(e):
                    self.skipTest(f"SEPA configuration incomplete: {str(e)}")
                raise

    def _mock_invoice(self, invoice_id, iban, member_name="Test Member"):
        inv = MagicMock()
        inv.invoice = invoice_id
        inv.amount = 50.00
        inv.currency = "EUR"
        inv.member_name = member_name
        inv.iban = iban
        inv.bic = "ABNANL2A"
        inv.mandate_reference = f"MAND-{invoice_id}"
        inv.mandate_sign_date = date(2024, 6, 15)
        # The mandate carries the row's IBAN: since #3942 the IBAN sent is the mandate's.
        seed_mandate(inv.mandate_reference, sign_date=date(2024, 6, 15), iban=iban)
        inv.member = None
        inv.sequence_type = "RCUR"
        return inv

    def test_one_invalid_debtor_iban_skips_only_that_row(self):
        """A single bad debtor IBAN must skip ONLY that transaction, not abort the
        whole batch.

        Regression: debtor IBANs were validated only at the final XML-build step,
        which accumulated errors and raised for the ENTIRE batch ("SEPA validation
        failed: ... Invalid debtor IBAN"), so one bad IBAN stopped every other
        member's debit. The IBAN is now validated per-transaction so the offending
        row is skipped into the validation summary and the batch still generates.
        """
        mock_batch = MagicMock()
        mock_batch.sepa_file_generated = 0
        mock_batch.name = "BATCH-IBAN-001"
        mock_batch.batch_date = date.today()
        mock_batch.batch_type = "CORE"
        mock_batch.sequence_type = "RCUR"
        mock_batch.entry_count = 2
        mock_batch.total_amount = 100.00
        for name in ("INV-VALID-001", "INV-BADIBAN-002"):
            seed_sales_invoice(name)
        mock_batch.invoices = [
            self._mock_invoice("INV-VALID-001", "NL91ABNA0417164300", "Valid Member"),
            self._mock_invoice("INV-BADIBAN-002", "NL00BANK0000000000", "Bad Iban Member"),
        ]

        mock_settings = {
            "organization_name": "Test Vereniging",
            "iban": "NL91ABNA0417164300",
            "bic": "ABNANL2A",
            "creditor_id": "NL12ZZZ123456789",
        }
        from verenigingen.verenigingen_payments.services.sepa_configuration_service import (
            sepa_config_service,
        )

        with patch.object(sepa_config_service, "get_sepa_settings", return_value=mock_settings):
            xml_string = self.adapter.generate_xml_for_batch(
                batch_doc=mock_batch,
                message_id="MSG-IBAN-001",
                payment_info_id="PMT-IBAN-001",
            )

        # Batch generated despite the bad IBAN, with exactly the one valid transaction.
        root = ET.fromstring(xml_string)
        txns = root.findall(".//{urn:iso:std:iso:20022:tech:xsd:pain.008.001.08}DrctDbtTxInf")
        self.assertEqual(len(txns), 1, "Only the valid-IBAN transaction should be in the XML")
        self.assertIn("NL91ABNA0417164300", xml_string)
        self.assertNotIn("NL00BANK0000000000", xml_string)
        # The bad row is recorded as skipped, not silently dropped.
        self.assertEqual(self.adapter._validation_summary.skipped_transactions, 1)

    def test_blank_currency_invoice_fails_xml_generation(self):
        """#1464: `_build_transaction` used to default a blank/missing
        `invoice_item.currency` to "EUR" (`invoice_item.currency or "EUR"`),
        which is fail-open on a money path -- the same class #1442 already
        fixed for the guard-shaped occurrences, in a different shape (a silent
        default instead of a truthy-check guard). With the default removed, a
        blank currency reaches the generator's own `_validate_transaction`
        (`currency != "EUR"`) as itself and the WHOLE batch generation must
        refuse, naming the currency check rather than failing some other,
        unrelated way (e.g. a bare AttributeError from a None `.encode()`)."""
        mock_batch = MagicMock()
        mock_batch.name = "BATCH-BLANKCUR-001"
        mock_batch.batch_date = date.today()
        mock_batch.batch_type = "CORE"
        mock_batch.sequence_type = "RCUR"
        mock_batch.entry_count = 1
        mock_batch.total_amount = 50.00
        blank_currency_invoice = self._mock_invoice("INV-BLANKCUR-001", "NL91ABNA0417164300")
        blank_currency_invoice.currency = ""
        mock_batch.invoices = [blank_currency_invoice]

        mock_settings = {
            "organization_name": "Test Vereniging",
            "iban": "NL91ABNA0417164300",
            "bic": "ABNANL2A",
            "creditor_id": "NL12ZZZ123456789",
        }
        from verenigingen.verenigingen_payments.services.sepa_configuration_service import (
            sepa_config_service,
        )

        with patch.object(sepa_config_service, "get_sepa_settings", return_value=mock_settings):
            with self.assertRaises(frappe.exceptions.ValidationError) as ctx:
                self.adapter.generate_xml_for_batch(
                    batch_doc=mock_batch,
                    message_id="MSG-BLANKCUR-001",
                    payment_info_id="PMT-BLANKCUR-001",
                )

        self.assertIn("EUR currency is supported", str(ctx.exception))

    def test_eur_invoice_still_generates_xml(self):
        """Control for the fix above: a genuinely EUR invoice must still
        generate a valid transaction (not itself refused by the currency
        check)."""
        mock_batch = MagicMock()
        mock_batch.name = "BATCH-EURCUR-001"
        mock_batch.batch_date = date.today()
        mock_batch.batch_type = "CORE"
        mock_batch.sequence_type = "RCUR"
        mock_batch.entry_count = 1
        mock_batch.total_amount = 50.00
        mock_batch.invoices = [self._mock_invoice("INV-EURCUR-001", "NL91ABNA0417164300")]

        mock_settings = {
            "organization_name": "Test Vereniging",
            "iban": "NL91ABNA0417164300",
            "bic": "ABNANL2A",
            "creditor_id": "NL12ZZZ123456789",
        }
        from verenigingen.verenigingen_payments.services.sepa_configuration_service import (
            sepa_config_service,
        )

        with patch.object(sepa_config_service, "get_sepa_settings", return_value=mock_settings):
            xml_string = self.adapter.generate_xml_for_batch(
                batch_doc=mock_batch,
                message_id="MSG-EURCUR-001",
                payment_info_id="PMT-EURCUR-001",
            )

        root = ET.fromstring(xml_string)
        txns = root.findall(".//{urn:iso:std:iso:20022:tech:xsd:pain.008.001.08}DrctDbtTxInf")
        self.assertEqual(len(txns), 1)
        self.assertIn('Ccy="EUR"', xml_string)


class TestStrictModeRefusesUnresolvableMandateSignDates(FrappeTestCase):
    """#631: with strict mode on (the new default), a batch whose mandate sign
    date cannot be resolved must be refused rather than sent to the bank with
    a fabricated `DtOfSgntr`. A resolvable mandate must still generate fine."""

    def setUp(self):
        super().setUp()
        self.adapter = SEPAXMLAdapter()
        # Simulate the post-#631 default: strict mode on. Explicit rather than
        # relying on the site's actual stored value/migration state, so this
        # test exercises the CODE PATH regardless of what has been migrated.
        self._original_strict = frappe.db.get_single_value(
            "Verenigingen Settings", "sepa_strict_mandate_validation"
        )
        frappe.db.set_single_value("Verenigingen Settings", "sepa_strict_mandate_validation", 1)

    def tearDown(self):
        frappe.db.set_single_value(
            "Verenigingen Settings", "sepa_strict_mandate_validation", self._original_strict or 0
        )
        super().tearDown()

    @staticmethod
    def _mock_batch(invoices):
        mock_batch = MagicMock()
        mock_batch.name = "BATCH-STRICT-DEFAULT-001"
        mock_batch.batch_date = date.today()
        mock_batch.batch_type = "CORE"
        mock_batch.sequence_type = "RCUR"
        mock_batch.entry_count = len(invoices)
        mock_batch.total_amount = 50.00 * len(invoices)
        mock_batch.invoices = invoices
        return mock_batch

    @staticmethod
    def _mock_invoice(invoice_id, mandate_reference, mandate_sign_date):
        inv = MagicMock()
        inv.invoice = invoice_id
        inv.amount = 50.00
        inv.currency = "EUR"
        inv.member_name = "Test Member"
        inv.iban = "NL91ABNA0417164300"
        inv.bic = "ABNANL2A"
        inv.mandate_reference = mandate_reference
        inv.mandate_sign_date = mandate_sign_date
        inv.member = None
        inv.sequence_type = "RCUR"
        return inv

    @staticmethod
    def _mock_settings():
        return {
            "organization_name": "Test Vereniging",
            "iban": "NL91ABNA0417164300",
            "bic": "ABNANL2A",
            "creditor_id": "NL12ZZZ123456789",
        }

    def test_resolvable_mandate_still_generates_under_strict_mode(self):
        """A mandate whose sign date IS known must still generate fine in
        strict mode -- strict mode only refuses UNKNOWN dates."""
        seed_mandate("MAND-STRICT-OK-001", sign_date=date(2024, 6, 15))
        mock_batch = self._mock_batch(
            [self._mock_invoice("INV-STRICT-OK-001", "MAND-STRICT-OK-001", date(2024, 6, 15))]
        )

        from verenigingen.verenigingen_payments.services.sepa_configuration_service import (
            sepa_config_service,
        )

        with patch.object(sepa_config_service, "get_sepa_settings", return_value=self._mock_settings()):
            xml_string = self.adapter.generate_xml_for_batch(
                batch_doc=mock_batch,
                message_id="MSG-STRICT-OK-001",
                payment_info_id="PMT-STRICT-OK-001",
            )

        self.assertIn("2024-06-15", xml_string)
        self.assertEqual(self.adapter._validation_summary.missing_mandate_dates, 0)

    def test_unresolvable_mandate_refuses_and_names_it(self):
        """A mandate reference that resolves to nothing must REFUSE XML
        generation under strict mode (the new default), naming the invoice and
        mandate so an operator knows what to fix -- not silently stamp today's
        date as the (fabricated) signature date."""
        mock_batch = self._mock_batch(
            [self._mock_invoice("INV-STRICT-MISSING-002", "MAND-DOES-NOT-EXIST-631", None)]
        )

        from verenigingen.verenigingen_payments.services.sepa_configuration_service import (
            sepa_config_service,
        )

        with patch.object(sepa_config_service, "get_sepa_settings", return_value=self._mock_settings()):
            with self.assertRaises(frappe.exceptions.ValidationError) as ctx:
                self.adapter.generate_xml_for_batch(
                    batch_doc=mock_batch,
                    message_id="MSG-STRICT-MISSING-002",
                    payment_info_id="PMT-STRICT-MISSING-002",
                )

        message = str(ctx.exception)
        self.assertIn("INV-STRICT-MISSING-002", message)
        self.assertIn("MAND-DOES-NOT-EXIST-631", message)

class TestAdapterNeverGuessesASequenceType(FrappeTestCase):
    """#2839: the adapter used to turn a blank/unknown row SeqTp into the batch's
    type, and a blank/unknown batch type into RCUR -- so whatever wrote the row
    (direct DB write, import, an old batch) could put a GUESSED SeqTp in a file
    sent to the bank. FRST vs RCUR is not a free choice: the bank rejects or
    mis-processes a collection under the wrong one.

    Real (unsaved) Direct Debit Batch documents go through the real
    ``generate_xml_for_batch``. The batch carries the schema default
    (sequence_type == "RCUR"), which is exactly what a blank row used to inherit.
    The good row is FRST and the guess would be RCUR, so a leftover guess shows.
    """

    GOOD_IBAN = "NL91ABNA0417164300"

    def setUp(self):
        super().setUp()
        self.adapter = SEPAXMLAdapter()

    def tearDown(self):
        self.adapter.clear_cache()
        super().tearDown()

    def _s2839_batch(self, row_types):
        batch = frappe.new_doc("Direct Debit Batch")
        batch.batch_date = today()
        batch.batch_type = "CORE"
        for index, seq in enumerate(row_types):
            seed_mandate(f"MAND-S2839-{index}", sign_date=date(2024, 6, 15))
            seed_sales_invoice(f"INV-S2839-{index}")
            batch.append(
                "invoices",
                {
                    "invoice": f"INV-S2839-{index}",
                    "member_name": f"Member {index}",
                    "amount": 50,
                    "currency": "EUR",
                    "iban": self.GOOD_IBAN,
                    "bic": "ABNANL2A",
                    "mandate_reference": f"MAND-S2839-{index}",
                    "mandate_sign_date": date(2024, 6, 15),
                    "sequence_type": seq,
                },
            )
        batch.name = "BATCH-S2839"
        return batch

    def _s2839_generate(self, batch):
        from verenigingen.verenigingen_payments.services.sepa_configuration_service import (
            sepa_config_service,
        )

        settings = {
            "organization_name": "Test Vereniging",
            "iban": self.GOOD_IBAN,
            "bic": "ABNANL2A",
            "creditor_id": "NL12ZZZ123456789",
        }
        with patch.object(sepa_config_service, "get_sepa_settings", return_value=settings):
            return self.adapter.generate_xml_for_batch(batch, "MSG-S2839", "PMT-S2839")

    def _s2839_seqtps(self, xml_string):
        ns = "{urn:iso:std:iso:20022:tech:xsd:pain.008.001.08}"
        return [e.text for e in ET.fromstring(xml_string).iter(f"{ns}SeqTp")]

    def test_premise_batch_default_is_rcur_and_valid_rows_ship_their_own_type(self):
        batch = self._s2839_batch(["FRST"])
        self.assertEqual(batch.sequence_type, "RCUR")  # the schema default a blank row inherited
        self.assertEqual(self._s2839_seqtps(self._s2839_generate(batch)), ["FRST"])

    def test_blank_row_type_is_skipped_not_given_the_batch_type(self):
        batch = self._s2839_batch(["FRST", ""])
        xml_string = self._s2839_generate(batch)
        self.assertEqual(self._s2839_seqtps(xml_string), ["FRST"])
        self.assertNotIn("INV-S2839-1", xml_string)
        skipped = self.adapter._validation_summary.skipped_invoice_details
        self.assertEqual([d["invoice"] for d in skipped], ["INV-S2839-1"])
        self.assertIn("sequence type", skipped[0]["reason"].lower())

    def test_none_row_type_is_skipped_too(self):
        batch = self._s2839_batch(["FRST", None])
        self.assertEqual(self._s2839_seqtps(self._s2839_generate(batch)), ["FRST"])
        self.assertEqual(self.adapter._validation_summary.skipped_transactions, 1)

    def test_unknown_row_type_is_skipped_not_turned_into_rcur(self):
        batch = self._s2839_batch(["FRST", "INVALID"])
        self.assertEqual(self._s2839_seqtps(self._s2839_generate(batch)), ["FRST"])
        self.assertEqual(self.adapter._validation_summary.skipped_transactions, 1)

    def test_scheme_value_in_a_sequence_field_is_not_turned_into_rcur(self):
        batch = self._s2839_batch(["FRST", "CORE"])
        self.assertEqual(self._s2839_seqtps(self._s2839_generate(batch)), ["FRST"])
        self.assertEqual(self.adapter._validation_summary.skipped_transactions, 1)

    def test_refusal_alerts_staff_and_writes_an_error_log_row(self):
        """The refusal must be visible: one alert for the batch and one Error Log row per refused row."""
        title = "SEPA XML Adapter - Transaction Build Error"
        logs_before = frappe.db.count("Error Log", {"method": title})
        batch = self._s2839_batch(["FRST", ""])
        with patch.object(self.adapter, "_send_validation_alert") as alert:
            self._s2839_generate(batch)
        alert.assert_called_once()
        self.assertEqual(alert.call_args.args[0], "BATCH-S2839")
        self.assertEqual(alert.call_args.args[1].skipped_invoice_details[0]["invoice"], "INV-S2839-1")
        self.assertEqual(frappe.db.count("Error Log", {"method": title}), logs_before + 1)

    def test_refusal_message_is_plain_text_and_not_logged_to_the_message_log(self):
        batch = self._s2839_batch(["FRST", ""])
        before = len(frappe.local.message_log)
        self._s2839_generate(batch)
        self.assertEqual(len(frappe.local.message_log), before, "a refused row must not add a message")
        reason = self.adapter._validation_summary.skipped_invoice_details[0]["reason"]
        self.assertNotIn("<", reason)
        self.assertTrue(reason.startswith("Invoice INV-S2839-1"), reason)

    def test_a_refused_row_without_a_sign_date_does_not_trip_strict_mode(self):
        """The row is refused before its mandate date is looked up, so it adds nothing to the
        missing-sign-date count that aborts the whole file under strict mode."""
        original = frappe.db.get_single_value("Verenigingen Settings", "sepa_strict_mandate_validation")
        frappe.db.set_single_value("Verenigingen Settings", "sepa_strict_mandate_validation", 1)
        self.addCleanup(
            frappe.db.set_single_value, "Verenigingen Settings", "sepa_strict_mandate_validation", original or 0
        )
        batch = self._s2839_batch(["FRST", ""])
        batch.invoices[1].mandate_sign_date = None
        # Since #3486 the sign date comes from the Active mandate, not the row: remove it so this
        # row really has no sign date and the refuse-before-sign-date ordering is still tested.
        frappe.db.delete("SEPA Mandate", {"mandate_id": "MAND-S2839-1"})
        self.assertEqual(self._s2839_seqtps(self._s2839_generate(batch)), ["FRST"])
        self.assertEqual(self.adapter._validation_summary.missing_mandate_dates, 0)

    def test_a_batch_of_only_undeterminable_rows_produces_no_file(self):
        batch = self._s2839_batch(["", "INVALID"])
        with self.assertRaises(frappe.ValidationError):
            self._s2839_generate(batch)

    def test_blank_batch_type_does_not_matter_when_every_row_has_its_own(self):
        batch = self._s2839_batch(["FRST", "OOFF"])
        batch.sequence_type = None
        self.assertEqual(sorted(self._s2839_seqtps(self._s2839_generate(batch))), ["FRST", "OOFF"])


if __name__ == "__main__":
    unittest.main()
