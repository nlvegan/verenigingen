"""A donation refund booked as a Journal Entry mirrors the FORWARD entry's accounts (#4465).

Maintainer ruling 2026-12-18 (option A, same rule as #4353 for Payment Entries): the refund
Journal Entry posts against the clearing and income accounts the forward Journal Entry used, not
against whatever the Mollie / Verenigingen settings say today.

Driven through the real `DonationJournalEntryCreator` (forward) and `DonationRefundJournalEntryCreator`
(refund). "Settings changed between the donation and the refund" is simulated by handing the refund
creator a different `_config` (the same configuration-injection the coverage tests use), which is
exactly what `_get_config` would return after the settings moved. Probe shortcut (stated): the
unreadable-forward test hand-builds a forward entry shape the donation creator never writes.

Run:
    cd ~/frappe-bench && PYTHONPATH=<worktree> bench --site test_site_5 run-tests --app verenigingen \\
        --module verenigingen.tests.payment.test_donation_refund_je_mirrors_forward_4465
"""

import frappe
from frappe.utils import flt, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.services.test_donation_refund_journal_entry_creator_coverage import (
    COMPANY,
    _RefundFixtureMixin,
)
from verenigingen.verenigingen_payments.services.donation_journal_entry_creator import (
    DonationJournalEntryCreator,
)
from verenigingen.verenigingen_payments.services.donation_refund_journal_entry_creator import (
    DonationRefundJournalEntryCreator,
)

AMOUNT = 42.0


class TestDonationRefundJeMirrorsForward4465(_RefundFixtureMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.ensure_mode_of_payment("Mollie", "Bank")
        self.clearing_x = self._ensure_clearing_account()
        self.income_x = self._ensure_income_account()
        self.clearing_y = self._ensure_account_4465("Mollie Clearing Alt 4465", "Bank")
        self.income_y = self._ensure_account_4465("Donation Income Alt 4465", "Income Account")
        self.cost_center = frappe.get_value("Company", COMPANY, "cost_center")
        self.payment_id = f"tr_{frappe.generate_hash(length=10)}"

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    def _ensure_account_4465(self, account_name, account_type):
        name = frappe.get_value("Account", {"company": COMPANY, "account_name": account_name}, "name")
        if name:
            return name
        if account_type == "Bank":
            filters = {"company": COMPANY, "account_type": "Bank", "is_group": 1}
        else:
            filters = {"company": COMPANY, "root_type": "Income", "is_group": 1}
        acct = frappe.new_doc("Account")
        acct.account_name = account_name
        acct.company = COMPANY
        acct.parent_account = frappe.get_value("Account", filters, "name")
        acct.account_type = account_type
        acct.account_currency = frappe.get_value("Company", COMPANY, "default_currency")
        acct.insert(ignore_permissions=True)
        return acct.name

    def _creator_with_settings_4465(self, clearing, income):
        """A refund creator whose settings (its `_config`) resolve to these accounts."""
        creator = DonationRefundJournalEntryCreator()
        creator._config = {
            "company": COMPANY,
            "clearing_account": clearing,
            "income_account": income,
            "cost_center": self.cost_center,
        }
        return creator

    def _book_forward_4465(self, donation):
        forward = DonationJournalEntryCreator()
        forward._config = {
            "company": COMPANY,
            "clearing_account": self.clearing_x,
            "income_account": self.income_x,
            "cost_center": self.cost_center,
        }
        je = forward.create_from_mollie_payment(
            {"id": self.payment_id, "amount": {"value": f"{AMOUNT:.2f}", "currency": "EUR"}}, donation
        )
        self.assertTrue(je, "the real forward creator must book the donation entry")
        self.track_test_record("Journal Entry", je)
        return je

    def _refund_4465(self, creator, donation):
        return creator.create_refund_journal_entry(
            refund_id=f"re_{frappe.generate_hash(length=8)}",
            refund_amount=AMOUNT,
            refund_date=None,
            donation_doc=donation,
            original_payment_id=self.payment_id,
        )

    def _gl_balance_4465(self, account):
        rows = frappe.get_all(
            "GL Entry",
            filters={"account": account, "is_cancelled": 0, "company": COMPANY, "posting_date": today()},
            fields=["debit", "credit", "voucher_no"],
        )
        return flt(sum(r.debit for r in rows) - sum(r.credit for r in rows)), rows

    def _assert_refund_mirrors_x_4465(self, refund_je, clearing_y, income_y):
        je = frappe.get_doc("Journal Entry", refund_je)
        self.assertEqual(je.docstatus, 1)
        debited = {a.account for a in je.accounts if flt(a.debit_in_account_currency) > 0}
        credited = {a.account for a in je.accounts if flt(a.credit_in_account_currency) > 0}
        self.assertEqual(debited, {self.income_x}, "refund must debit the income account the forward credited")
        self.assertEqual(credited, {self.clearing_x}, "refund must credit the clearing account the forward debited")
        # The settings' accounts (where they differ) must not have been touched by the refund.
        for account in {clearing_y, income_y} - {self.clearing_x, self.income_x}:
            _, rows = self._gl_balance_4465(account)
            self.assertNotIn(refund_je, [r.voucher_no for r in rows])
        # Both mirrored accounts net to zero over forward + refund.
        for account in (self.clearing_x, self.income_x):
            balance, _ = self._gl_balance_4465(account)
            self.assertEqual(balance, 0, f"{account} must net to zero after forward + refund")

    def test_refund_posts_to_forward_accounts_when_both_settings_accounts_changed(self):
        donation = self._make_donation(self._make_donor(), AMOUNT)
        self._book_forward_4465(donation)
        creator = self._creator_with_settings_4465(self.clearing_y, self.income_y)
        refund = self._refund_4465(creator, donation)
        self.assertTrue(refund)
        self._assert_refund_mirrors_x_4465(refund, self.clearing_y, self.income_y)

    def _refund_with_one_account_changed_4465(self, clearing, income):
        donation = self._make_donation(self._make_donor(), AMOUNT)
        self._book_forward_4465(donation)
        refund = self._refund_4465(self._creator_with_settings_4465(clearing, income), donation)
        self.assertTrue(refund)
        self._assert_refund_mirrors_x_4465(refund, clearing, income)

    def test_refund_mirrors_the_clearing_account_when_only_that_settings_account_changed(self):
        """Plausible wrong fix: mirror only the income account and take clearing from settings."""
        self._refund_with_one_account_changed_4465(self.clearing_y, self.income_x)

    def test_refund_mirrors_the_income_account_when_only_that_settings_account_changed(self):
        """Plausible wrong fix: mirror only the clearing account and take income from settings."""
        self._refund_with_one_account_changed_4465(self.clearing_x, self.income_y)

    def test_control_without_a_forward_entry_the_refund_uses_current_settings(self):
        """Nothing to mirror: the settings accounts are used, as before."""
        donation = self._make_donation(self._make_donor(), AMOUNT)
        refund = self._refund_4465(self._creator_with_settings_4465(self.clearing_y, self.income_y), donation)
        self.assertTrue(refund)
        je = frappe.get_doc("Journal Entry", refund)
        self.assertEqual({a.account for a in je.accounts}, {self.clearing_y, self.income_y})

    def test_an_unreadable_forward_entry_refuses_instead_of_falling_back_to_settings(self):
        """Forward entry debits TWO accounts: no single clearing account to mirror -> refuse + log."""
        donation = self._make_donation(self._make_donor(), AMOUNT)
        je = frappe.new_doc("Journal Entry")
        je.voucher_type = "Journal Entry"
        je.company = COMPANY
        je.posting_date = today()
        je.cheque_no = self.payment_id
        je.cheque_date = today()
        half = AMOUNT / 2
        je.append("accounts", {"account": self.clearing_x, "debit_in_account_currency": half})
        je.append("accounts", {"account": self.clearing_y, "debit_in_account_currency": half})
        je.append("accounts", {"account": self.income_x, "credit_in_account_currency": AMOUNT})
        je.insert()
        je.submit()
        self.track_test_record("Journal Entry", je.name)

        before = frappe.db.count("Error Log", {"method": "Donation Refund Forward Journal Entry Unreadable"})
        refund = self._refund_4465(self._creator_with_settings_4465(self.clearing_y, self.income_y), donation)
        self.assertIsNone(refund)
        self.assertEqual(
            frappe.db.count("Error Log", {"method": "Donation Refund Forward Journal Entry Unreadable"}),
            before + 1,
        )
        self.assertFalse(
            frappe.db.exists("Journal Entry", {"cheque_no": ["like", f"{self.payment_id}_refund_%"]})
        )
