"""A booked donation Journal Entry accounts for its payment in the Mollie settlement (#4008b).

Donations are booked as a Journal Entry (Dr clearing / Cr income) keyed by the Mollie payment
id in `cheque_no`, never as a Payment Entry, so the settlement's dedupe (which reads
`Payment Entry.custom_mollie_payment_id`) never saw them: the payment stayed `no_invoice_match`,
`fully_reconciled` stayed False, and neither payout nor fee was booked. Maintainer ruling
(2026-12-07, #4008): no new field; a SUBMITTED donation Journal Entry whose `cheque_no` EQUALS
the payment id counts as accounted. Reversal entries carry a suffix, so equality excludes them.

Driven through the real `DonationJournalEntryCreator` / `DonationRefundJournalEntryCreator` and
the real `process_mollie_settlement`. Only the SettlementsClient is stubbed. Probe shortcut
(stated): the control that cancels the donation entry calls `cancel()` on it directly.
"""

from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import today

from verenigingen.tests.fixtures.mollie_account_fixtures import provisioned_mollie_settings
from verenigingen.tests.payment.test_bank_transaction_reconciliation import BTRBase
from verenigingen.verenigingen_payments.services.donation_journal_entry_creator import (
    DonationJournalEntryCreator,
)
from verenigingen.verenigingen_payments.services.donation_refund_journal_entry_creator import (
    DonationRefundJournalEntryCreator,
)
from verenigingen.verenigingen_payments.utils import bank_transaction_reconciliation as btr

AMOUNT = 30.0


class TestDonationJeAccountsForPaymentInSettlement4008b(BTRBase):
    def setUp(self):
        super().setUp()
        self.ensure_mode_of_payment("Mollie", "Bank")
        ctx = provisioned_mollie_settings(company=self.company)
        self.accounts = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        self.payment_id = f"tr_{frappe.generate_hash(length=10)}"

    def _donation_doc_4008b(self):
        donor = frappe.new_doc("Donor")
        donor.donor_name = f"4008b Donor {frappe.generate_hash(length=6)}"
        donor.donor_email = f"d4008b.{frappe.generate_hash(length=6)}@example.org"
        donor.donor_type = "Individual"
        donor.preferred_communication_method = "Email"
        donor.flags.ignore_validate = True
        donor.insert()
        self.track_test_record("Donor", donor.name)
        donation = frappe.new_doc("Donation")
        donation.donor = donor.name
        donation.donation_date = today()
        donation.amount = AMOUNT
        donation.mode_of_payment = "Mollie"
        donation.status = "One-time"
        donation.payment_id = self.payment_id
        donation.paid = 0
        donation.flags.ignore_validate = True
        donation.insert()
        self.track_test_record("Donation", donation.name)
        doc = frappe.get_doc("Donation", donation.name)
        doc.company = self.company
        return doc

    def _book_donation_doc_4008b(self):
        je = DonationJournalEntryCreator().create_from_mollie_payment(
            {"id": self.payment_id, "amount": {"value": f"{AMOUNT:.2f}", "currency": "EUR"}},
            self._donation_doc_4008b(),
        )
        self.assertTrue(je, "the real creator must book the donation entry")
        return je

    def _book_refund_4008b(self):
        je = DonationRefundJournalEntryCreator().create_refund_journal_entry(
            refund_id="re_4008b",
            refund_amount=AMOUNT,
            refund_date=None,
            donation_doc=self._donation_doc_4008b(),
            original_payment_id=self.payment_id,
        )
        self.assertTrue(je, "the real refund creator must book the reversal entry")
        return je

    def _book_je_4008b(self, debit_account, cheque_no=None, submit=True):
        """Probe shortcut: a hand-built Dr `debit_account` / Cr donation income entry, for the
        shapes the donation creator never writes (a bank reconciliation voucher, a draft)."""
        company = self.company
        income = DonationJournalEntryCreator()._get_config(company)["income_account"]
        je = frappe.new_doc("Journal Entry")
        je.voucher_type = "Journal Entry"
        je.company = company
        je.posting_date = today()
        je.cheque_no = cheque_no or self.payment_id
        je.cheque_date = today()
        je.append("accounts", {"account": debit_account, "debit_in_account_currency": AMOUNT})
        je.append("accounts", {"account": income, "credit_in_account_currency": AMOUNT})
        je.insert()
        if submit:
            je.submit()
        self.track_test_record("Journal Entry", je.name)
        return je.name

    def _settle_4008b(self, payment_id=None):
        """Settle one 30.00 payment that names no invoice: only the dedupe can account for it."""
        payment_id = payment_id or self.payment_id
        settlement_id = f"stl_{frappe.generate_hash(length=8)}"
        settlement = {
            "id": settlement_id,
            "amount": {"value": "27.50"},
            "periods": {"2026": {"12": {"costs": [{"amountNet": {"value": "2.50"}}]}}},
        }
        client = MagicMock()
        client.get_payments_for_settlement.return_value = [
            {"id": payment_id, "description": "no reference here", "amount": {"value": "30.00"}}
        ]
        bt = self._make_bank_transaction(deposit=27.5)
        with patch.object(btr, "SettlementsClient", return_value=client):
            result = btr.PaymentReconciliationManager().process_mollie_settlement(
                bt, settlement_id, settlement
            )
        payout = frappe.db.exists(
            "Journal Entry", {"custom_mollie_settlement_id": settlement_id, "voucher_type": "Bank Entry"}
        )
        return result, payout

    def test_a_submitted_donation_entry_closes_the_settlement_and_books_the_payout(self):
        je = self._book_donation_doc_4008b()
        self.assertEqual(frappe.db.get_value("Journal Entry", je, "cheque_no"), self.payment_id)

        result, payout = self._settle_4008b()

        self.assertEqual([d["status"] for d in result["details"]], ["duplicate"], result)
        self.assertTrue(result["fully_reconciled"], result)
        self.assertTrue(payout, "the payout leg must be booked once the payment is accounted for")

    def test_no_donation_entry_leaves_the_payment_unaccounted(self):
        """Control: with no entry the same settlement must stay open and book no payout."""
        result, payout = self._settle_4008b()

        self.assertEqual([d["status"] for d in result["details"]], ["no_invoice_match"], result)
        self.assertFalse(result["fully_reconciled"], result)
        self.assertFalse(payout)

    def test_a_reversal_entry_alone_does_not_account_for_the_payment(self):
        """Control: only the suffixed refund entry exists (`<id>_refund_re_4008b`). A prefix or
        LIKE match would read it as the payment it reverses and close the settlement."""
        refund_je = self._book_refund_4008b()
        self.assertEqual(
            frappe.db.get_value("Journal Entry", refund_je, "cheque_no"), f"{self.payment_id}_refund_re_4008b"
        )

        result, payout = self._settle_4008b()

        self.assertEqual([d["status"] for d in result["details"]], ["no_invoice_match"], result)
        self.assertFalse(result["fully_reconciled"], result)
        self.assertFalse(payout)

    def test_a_cancelled_donation_entry_does_not_account_for_the_payment(self):
        """Control: a cancelled entry is not booked money."""
        je = self._book_donation_doc_4008b()
        frappe.get_doc("Journal Entry", je).cancel()

        result, payout = self._settle_4008b()

        self.assertEqual([d["status"] for d in result["details"]], ["no_invoice_match"], result)
        self.assertFalse(result["fully_reconciled"], result)
        self.assertFalse(payout)

    def test_a_donation_entry_for_another_payment_does_not_account_for_this_one(self):
        """Control: the entry exists, for a different id: the match is per payment."""
        self._book_donation_doc_4008b()
        other = f"tr_{frappe.generate_hash(length=10)}"

        result, payout = self._settle_4008b(payment_id=other)

        self.assertEqual([d["status"] for d in result["details"]], ["no_invoice_match"], result)
        self.assertFalse(result["fully_reconciled"], result)
        self.assertFalse(payout)

    def test_a_bank_debited_entry_with_the_payment_id_does_not_account_for_it(self):
        """Control: ERPNext's bank reconciliation "Create Voucher -> Journal Entry" writes Dr bank
        / Cr income with the Bank Transaction reference (the payment id) in `cheque_no`. Counting
        it would close the settlement and book the payout on top: bank +57.50, not +27.50."""
        self._book_je_4008b(self.accounts["bank_account"])

        result, payout = self._settle_4008b()

        self.assertEqual([d["status"] for d in result["details"]], ["no_invoice_match"], result)
        self.assertFalse(result["fully_reconciled"], result)
        self.assertFalse(payout)

    def test_a_draft_donation_entry_does_not_account_for_the_payment(self):
        """Control: a stranded DRAFT (Dr clearing, right id) is not booked money."""
        self._book_je_4008b(self.accounts["clearing_account"], submit=False)

        result, payout = self._settle_4008b()

        self.assertEqual([d["status"] for d in result["details"]], ["no_invoice_match"], result)
        self.assertFalse(result["fully_reconciled"], result)
        self.assertFalse(payout)

    def test_the_match_is_exact_not_collation_equal(self):
        """Control: the column collation ignores case and trailing spaces, so SQL equality would
        read `TR_X` or `tr_x ` as the payment `tr_x`. A real submitted entry exists for `tr_x`."""
        self._book_donation_doc_4008b()
        for variant in (self.payment_id.upper(), self.payment_id + " "):
            with self.subTest(variant=repr(variant)):
                result, payout = self._settle_4008b(payment_id=variant)
                self.assertEqual([d["status"] for d in result["details"]], ["no_invoice_match"], result)
                self.assertFalse(result["fully_reconciled"], result)
                self.assertFalse(payout)

    def test_with_clearing_and_bank_the_same_account_the_donation_entry_still_accounts(self):
        """Clearing == bank: the payout leg is skipped (the entry already debited the bank), so
        the bank is debited exactly once, by the donation entry."""
        same = self.accounts["clearing_account"]
        frappe.db.set_value("Mollie Settings", "Mollie Settings", "mollie_bank_account", same)
        from verenigingen.verenigingen_payments.services.mollie_configuration_service import (
            MollieConfigurationService,
        )

        MollieConfigurationService.clear_cache()
        je = self._book_donation_doc_4008b()

        result, payout = self._settle_4008b()

        self.assertEqual([d["status"] for d in result["details"]], ["duplicate"], result)
        self.assertTrue(result["fully_reconciled"], result)
        self.assertFalse(payout, "no payout leg when clearing is the bank")
        debits = frappe.db.sql(
            "SELECT SUM(debit_in_account_currency) FROM `tabJournal Entry Account` ja "
            "JOIN `tabJournal Entry` j ON j.name = ja.parent "
            "WHERE ja.account = %s AND j.docstatus = 1 AND j.cheque_no = %s",
            (same, self.payment_id),
        )[0][0]
        self.assertEqual(float(debits), AMOUNT, je)
