"""#3589: get_payment_processing_status must not call a booked Bank Transaction "missing"
when the Mollie bank account config cannot be resolved.

Rows are real (raw-SQL seeded Bank Transaction); only the config seam
(BankTransactionCreator.get_mollie_bank_account_config) is injected.

Run:
    scripts/testing/run_without_credentials.sh test_site_7 \\
        verenigingen.tests.payment.test_payment_status_config_error_3589
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.services.bank_transaction_creator import BankTransactionCreator
from verenigingen.verenigingen_payments.utils.payment_processing_recovery import (
    get_payment_processing_status,
)

MOLLIE_ACCOUNT = "TEST-3589-Mollie Account"
COMPANY = "TEST-3589-Company"


class TestPaymentStatusConfigError3589(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.ref = f"tr_3589{frappe.generate_hash(length=8)}"

    def seed_bt(self):
        name = f"TEST-3589-{self.ref}"
        frappe.db.sql(
            """INSERT INTO `tabBank Transaction`
               (name, creation, modified, owner, modified_by, docstatus,
                bank_account, company, reference_number, date)
               VALUES (%s, NOW(), NOW(), 'Administrator', 'Administrator', 1, %s, %s, %s, '2026-01-15')""",
            (name, MOLLIE_ACCOUNT, COMPANY, self.ref),
        )
        self.addCleanup(frappe.db.sql, "DELETE FROM `tabBank Transaction` WHERE name = %s", name)
        return name

    def status(self, config):
        with patch.object(BankTransactionCreator, "get_mollie_bank_account_config", return_value=config):
            return get_payment_processing_status(self.ref)

    def valid(self):
        return {"bank_account": MOLLIE_ACCOUNT, "company": COMPANY}

    def test_booked_bank_transaction_with_unresolvable_config_is_unknown_not_missing(self):
        self.seed_bt()
        result = self.status({"error": "no mollie account"})
        self.assertEqual(result["config_error"], "no mollie account")
        self.assertEqual(result["status"], "unknown", result)
        self.assertNotIn("Bank Transaction", result["missing_documents"])
        self.assertIsNone(result["has_bank_transaction"])

    def test_unresolvable_config_with_no_bank_transaction_is_also_unknown(self):
        result = self.status({"error": "x"})
        self.assertEqual(result["status"], "unknown")
        self.assertNotIn("Bank Transaction", result["missing_documents"])

    def test_booked_bank_transaction_with_valid_config_is_found(self):
        name = self.seed_bt()
        result = self.status(self.valid())
        self.assertTrue(result["has_bank_transaction"])
        self.assertEqual(result["bank_transaction"], name)
        self.assertNotIn("config_error", result)
        self.assertNotEqual(result["status"], "unknown")
        self.assertNotIn("Bank Transaction", result["missing_documents"])

    def test_no_bank_transaction_with_valid_config_is_missing(self):
        result = self.status(self.valid())
        self.assertEqual(result["status"], "unprocessed")
        self.assertIn("Bank Transaction", result["missing_documents"])
        self.assertFalse(result["has_bank_transaction"])
        self.assertNotIn("config_error", result)
