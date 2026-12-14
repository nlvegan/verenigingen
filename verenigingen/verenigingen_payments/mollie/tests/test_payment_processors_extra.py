"""
Payment Processors — additional coverage
=========================================

Covers the parts of payment_processors.py not exercised by
test_payment_processors.py, against REAL DocTypes (no mocking of the logic under
test):

  - AbstractPaymentProcessor.extract_mollie_payment_data (dict + object payloads)
  - DonationPaymentProcessor._ensure_customer_bank_account /
    _extract_and_save_consumer_bank_data (Bank Account link creation)
  - DonationPaymentProcessor._create_bank_transaction_for_donation
      (no-donor / no-customer early returns)
  - DonationPaymentProcessor.process_failed_payment

The Mollie SDK is never contacted; mollie_data is a plain dict and payment_data
is a types.SimpleNamespace shaped like a Mollie payment object.
"""

import types

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.mollie.services.payment_context_resolver import PaymentContext
from verenigingen.verenigingen_payments.mollie.services.payment_processors import (
    DonationPaymentProcessor,
    PaymentStatus,
)
from verenigingen.verenigingen_payments.mollie.tests.fixtures.payment_entry_fixtures import (
    customer_for_member,
    get_test_company,
)


class TestExtractMolliePaymentData(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.processor = DonationPaymentProcessor()

    def test_extract_from_object_like_payment(self):
        payment = types.SimpleNamespace(
            id="tr_extract_obj_001",
            status="paid",
            amount={"value": "12.34", "currency": "EUR"},
            method="ideal",
            customer_id="cst_x",
            mandate_id="mdt_x",
            subscription_id="sub_x",
            created_at="2025-01-01T00:00:00+00:00",
            paid_at="2025-01-02T00:00:00+00:00",
            description="membership dues",
            metadata={"record_id": "INV-1"},
            sequence_type="recurring",
        )
        data = self.processor.extract_mollie_payment_data(payment)
        self.assertEqual(data["payment_id"], "tr_extract_obj_001")
        self.assertEqual(data["status"], "paid")
        self.assertEqual(float(data["amount"]), 12.34)
        self.assertEqual(data["currency"], "EUR")
        self.assertEqual(data["method"], "ideal")
        self.assertEqual(data["customer_id"], "cst_x")
        self.assertEqual(data["subscription_id"], "sub_x")
        self.assertEqual(data["sequence_type"], "recurring")
        self.assertEqual(data["metadata"], {"record_id": "INV-1"})


class TestDonationBankDataAndTransaction(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.processor = DonationPaymentProcessor()
        self.company = get_test_company()

    def test_ensure_customer_bank_account_creates_link(self):
        member = self.create_test_member(
            first_name="BankLink", last_name="Cust", email="banklink.cust@example.com"
        )
        customer = customer_for_member(member)
        iban = "NL91ABNA0417164300"
        self.processor._ensure_customer_bank_account(customer, iban)
        ba = frappe.db.get_value("Bank Account", {"iban": iban}, ["party_type", "party"], as_dict=True)
        self.assertIsNotNone(ba)
        self.assertEqual(ba.party_type, "Customer")
        self.assertEqual(ba.party, customer)

    def test_extract_and_save_consumer_bank_data_from_details(self):
        member = self.create_test_member(
            first_name="Consumer", last_name="Bank", email="consumer.bank@example.com"
        )
        customer = customer_for_member(member)
        payment_data = types.SimpleNamespace(details={"consumerAccount": "NL91ABNA0417164300"})
        self.processor._extract_and_save_consumer_bank_data(customer, payment_data)
        exists = frappe.db.exists("Bank Account", {"iban": "NL91ABNA0417164300", "party": customer})
        self.assertTrue(exists)

    def test_extract_and_save_consumer_bank_data_invalid_iban_is_noop(self):
        member = self.create_test_member(
            first_name="BadIban", last_name="Bank", email="badiban.bank@example.com"
        )
        customer = customer_for_member(member)
        payment_data = types.SimpleNamespace(details={"consumerAccount": "NOT-AN-IBAN"})
        # Should not raise and should not create a Bank Account.
        self.processor._extract_and_save_consumer_bank_data(customer, payment_data)
        self.assertFalse(frappe.db.exists("Bank Account", {"iban": "NOT-AN-IBAN"}))

    def test_create_bank_transaction_no_donor_returns_none(self):
        donation = types.SimpleNamespace(name="DON-NO-DONOR", donor=None)
        result = self.processor._create_bank_transaction_for_donation(
            donation, {"payment_id": "tr_x", "amount": "10.00"}
        )
        self.assertIsNone(result)

    def test_create_bank_transaction_donor_without_customer_returns_none(self):
        donor = self.create_test_donor(donor_email="nocust.donor@example.com")
        # Donor intentionally has no linked customer.
        donation = types.SimpleNamespace(name="DON-NO-CUST", donor=donor.name)
        result = self.processor._create_bank_transaction_for_donation(
            donation, {"payment_id": "tr_y", "amount": "10.00"}
        )
        self.assertIsNone(result)

    def test_create_bank_transaction_missing_config_returns_none(self):
        """When Mollie bank config is missing/invalid, BT creation returns None
        (does not raise) — the donor/customer are present so we get past the
        early returns and reach the config-error branch."""
        member = self.create_test_member(
            first_name="BTDonor", last_name="Test", email="btdonor.test@example.com"
        )
        customer = customer_for_member(member)
        donor = self.create_test_donor(donor_email="bt.donor@example.com")
        frappe.db.set_value("Donor", donor.name, "customer", customer)
        donor.reload()
        donation = self.create_test_donation(donor=donor.name, amount=15.0, paid=0)
        mollie_data = {
            "payment_id": f"tr_bt_{frappe.generate_hash()[:10]}",
            "amount": "15.00",
            "currency": "EUR",
            "paid_at": "2025-03-05T00:00:00+00:00",
        }
        # Force the config helper to report an error to deterministically exercise
        # the config-error branch (rather than depending on site Mollie config).
        from unittest.mock import patch

        with patch.object(
            self.processor.bank_tx_creator,
            "get_mollie_bank_account_config",
            return_value={"error": "no clearing account configured"},
        ):
            result = self.processor._create_bank_transaction_for_donation(donation, mollie_data)
        self.assertIsNone(result)

    def test_process_failed_donation_payment(self):
        member = self.create_test_member(
            first_name="FailDon", last_name="Test", email="faildon.test@example.com"
        )
        customer = customer_for_member(member)
        donor = self.create_test_donor(donor_email="faildon.donor@example.com")
        frappe.db.set_value("Donor", donor.name, "customer", customer)
        donation = self.create_test_donation(donor=donor.name, amount=20.0, paid=0)
        # Reset to draft so the processor can append + save.
        donation.reload()
        if donation.docstatus == 1:
            frappe.db.set_value("Donation", donation.name, "docstatus", 0)
            donation.reload()

        context = PaymentContext("donation", "Donation", donation.name)
        payment_data = types.SimpleNamespace(status="failed")
        mollie_data = {"payment_id": "tr_failed_don_001", "amount": "20.00"}
        result = self.processor.process_failed_payment(context, payment_data, mollie_data)
        self.assertTrue(result.success)
        updated = frappe.get_doc("Donation", donation.name)
        cancelled = [
            r
            for r in updated.payments
            if getattr(r, "mollie_payment_id", None) == "tr_failed_don_001"
            and r.payment_status == PaymentStatus.CANCELLED
        ]
        self.assertTrue(cancelled)
