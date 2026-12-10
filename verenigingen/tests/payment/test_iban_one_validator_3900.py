"""#3900 (slice: IBAN validation): money-out / mandate documents use the canonical validator.

Before the fix, Ponto Payment Request / Link (creditor IBAN of money sent out), ING Checkout Mandate,
the DD-batch approval warning and the migration pre-validation supplier check each carried their own
shape-only IBAN test, so a well-formed IBAN with a wrong mod-97 checksum was accepted. Every case
below drives the real document hook (insert / validate_bank_details / SupplierValidator.validate).
"""

import frappe

from verenigingen.e_boekhouden.utils.eboekhouden_coa_import import generate_dutch_iban
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.migration.migration_pre_validation import SupplierValidator
from verenigingen.utils.validation.iban_validator import validate_iban
from verenigingen.verenigingen_payments.api import dd_batch_workflow_controller as dd_ctrl

# Shape-valid (country + 2 digits + bank code + 10 digits) but the mod-97 checksum is wrong.
BAD_CHECKSUM_IBAN = "NL00RABO0000000000"
GOOD_NL_IBAN = "NL91ABNA0417164300"
GOOD_DE_IBAN = "DE89370400440532013000"


class TestIbanOneValidator3900(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")

    def test_fixture_ibans_are_what_the_tests_claim(self):
        # Control for the whole module: the canonical validator is the oracle.
        self.assertFalse(validate_iban(BAD_CHECKSUM_IBAN)["valid"])
        self.assertTrue(validate_iban(GOOD_NL_IBAN)["valid"])
        self.assertTrue(validate_iban(GOOD_DE_IBAN)["valid"])

    # -- Ponto Payment Request (money out) ---------------------------------
    def _ponto_request(self, iban):
        doc = frappe.new_doc("Ponto Payment Request")
        doc.ponto_account = "test-account-uuid"
        doc.amount = 50.0
        doc.currency = "EUR"
        doc.creditor_name = "Test Supplier"
        doc.creditor_iban = iban
        doc.remittance_info = "Invoice payment"
        return doc

    def test_ponto_request_refuses_bad_checksum(self):
        with self.assertRaises(frappe.ValidationError):
            self._ponto_request(BAD_CHECKSUM_IBAN).insert()

    def test_ponto_request_accepts_valid_non_nl_iban_normalised(self):
        doc = self._ponto_request("de89 3704 0044 0532 0130 00")
        doc.insert()
        self.assertEqual(doc.creditor_iban, GOOD_DE_IBAN)

    # -- Ponto Payment Link ------------------------------------------------
    def _ponto_link(self, iban):
        doc = frappe.new_doc("Ponto Payment Link")
        doc.payment_type = "One-Time"
        doc.amount = 25.0
        doc.currency = "EUR"
        doc.description = "Test payment"
        doc.creditor_name = "Test Association"
        doc.creditor_iban = iban
        return doc

    def test_ponto_link_refuses_bad_checksum(self):
        with self.assertRaises(frappe.ValidationError):
            self._ponto_link(BAD_CHECKSUM_IBAN).insert()

    def test_ponto_link_accepts_valid_iban_of_any_country(self):
        for iban in (GOOD_NL_IBAN, GOOD_DE_IBAN):
            doc = self._ponto_link(iban)
            doc.insert()
            self.assertEqual(doc.creditor_iban, iban)

    # -- ING Checkout Mandate ----------------------------------------------
    def _ing_mandate(self, iban):
        doc = frappe.new_doc("ING Checkout Mandate")
        doc.mandate_id = f"MANDATE-{frappe.generate_hash(length=8)}"
        doc.mandate_type = "flexible"
        doc.status = "Pending"
        doc.debtor_name = "Jan de Vries"
        doc.debtor_iban = iban
        return doc

    def test_ing_mandate_refuses_bad_checksum(self):
        with self.assertRaises(frappe.ValidationError):
            self._ing_mandate(BAD_CHECKSUM_IBAN).insert()

    def test_ing_mandate_accepts_valid_iban_normalised(self):
        for raw, expected in (("nl91 abna 0417 1643 00", GOOD_NL_IBAN), (GOOD_DE_IBAN, GOOD_DE_IBAN)):
            doc = self._ing_mandate(raw)
            doc.insert()
            self.assertEqual(doc.debtor_iban, expected)

    # -- legacy rows: only a CHANGED IBAN is validated on re-save (review round 2) ----------
    def _write_legacy_iban(self, doctype, name, fieldname):
        """Direct field write (``db.set_value``) standing in for a legacy row stored before the
        checksum check existed; there is no real flow that can still produce it."""
        frappe.db.set_value(doctype, name, fieldname, BAD_CHECKSUM_IBAN, update_modified=False)

    def test_ing_webhook_records_status_on_legacy_invalid_iban_row(self):
        from verenigingen.verenigingen_payments.ing_checkout.api.webhook import _process_mandate_webhook

        doc = self._ing_mandate(GOOD_NL_IBAN)
        doc.insert()
        self._write_legacy_iban("ING Checkout Mandate", doc.name, "debtor_iban")
        result = _process_mandate_webhook(doc.mandate_id, {"object": {"status": "cancelled"}})
        self.assertEqual(result["action"], "status_updated")
        self.assertEqual(frappe.db.get_value("ING Checkout Mandate", doc.name, "status"), "Cancelled")

    def test_ing_changing_iban_of_existing_row_to_bad_value_is_still_refused(self):
        doc = self._ing_mandate(GOOD_NL_IBAN)
        doc.insert()
        doc.debtor_iban = BAD_CHECKSUM_IBAN
        with self.assertRaises(frappe.ValidationError):
            doc.save()

    def test_ponto_request_draft_resave_on_legacy_invalid_iban_row(self):
        doc = self._ponto_request(GOOD_NL_IBAN)
        doc.insert()
        self._write_legacy_iban("Ponto Payment Request", doc.name, "creditor_iban")
        doc = frappe.get_doc("Ponto Payment Request", doc.name)
        doc.remittance_info = "changed"
        doc.save()  # must not raise: the IBAN did not change
        doc.creditor_iban = "NL00RABO0000000001"
        with self.assertRaises(frappe.ValidationError):
            doc.save()

    def test_ponto_link_draft_resave_on_legacy_invalid_iban_row(self):
        doc = self._ponto_link(GOOD_NL_IBAN)
        doc.insert()
        self._write_legacy_iban("Ponto Payment Link", doc.name, "creditor_iban")
        doc = frappe.get_doc("Ponto Payment Link", doc.name)
        doc.description = "changed"
        doc.save()
        doc.creditor_iban = "NL00RABO0000000001"
        with self.assertRaises(frappe.ValidationError):
            doc.save()

    # -- DD batch approval --------------------------------------------------
    def _dd_batch_with_iban(self, iban):
        batch = frappe.new_doc("Direct Debit Batch")
        batch.append(
            "invoices",
            {"invoice": "SINV-PLACEHOLDER", "amount": 10.0, "currency": "EUR", "iban": iban},
        )
        return batch

    def test_dd_batch_warns_on_bad_checksum(self):
        warnings = dd_ctrl.validate_bank_details(self._dd_batch_with_iban(BAD_CHECKSUM_IBAN))
        self.assertTrue(any("Invalid IBAN" in w for w in warnings), warnings)

    def test_dd_batch_accepts_good_iban(self):
        self.assertEqual(dd_ctrl.validate_bank_details(self._dd_batch_with_iban(GOOD_NL_IBAN)), [])

    # -- migration pre-validation (supplier IBAN) -----------------------------
    def _supplier_warning_types(self, iban):
        result = SupplierValidator().validate({"supplier_name": "ACME", "iban": iban})
        return [w["type"] for w in result["warnings"]]

    def test_supplier_validator_warns_on_bad_checksum(self):
        self.assertIn("invalid_iban", self._supplier_warning_types(BAD_CHECKSUM_IBAN))

    def test_supplier_validator_accepts_valid_german_iban(self):
        # The old NL-only regex warned on every valid non-NL IBAN.
        self.assertNotIn("invalid_iban", self._supplier_warning_types(GOOD_DE_IBAN))

    # -- CoA import IBAN generator: check digits come from the canonical routine ---------
    def test_generated_dutch_iban_is_none_for_non_digit_account_number(self):
        self.assertIsNone(generate_dutch_iban("//4/95_3-8", "REGI"))

    def test_generated_dutch_iban_passes_canonical_validator(self):
        for bank_code in ("TRIO", "INGB", "RABO"):
            iban = generate_dutch_iban("0417164300", bank_code)
            self.assertTrue(validate_iban(iban)["valid"], iban)
