"""
#4857: dues paid without an invoice always counted as 0 on Membership Analytics.

Every payment below is a real, submitted Payment Entry (and a real, submitted Sales Invoice
where one is involved). Only the settings are not saved: each run reads the real Verenigingen
Payments Settings with the keywords and income account changed in memory.

The query covers the whole site, so every test compares the figure before and after it books
its own payments.
"""

from unittest.mock import patch

import frappe
from frappe.utils import flt, getdate, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.sepa_test_company import (
    ensure_default_gl_bank_account,
    get_eur_test_company,
)
from verenigingen.verenigingen.page.membership_analytics import membership_analytics

DUES_REMARK = "Contributie zonder factuur"


class TestMembershipAnalyticsDirectDues4857(EnhancedTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = get_eur_test_company()
        cls.bank = ensure_default_gl_bank_account(cls.company)
        cls.receivable, cls.income, cls.cost_center = frappe.db.get_value(
            "Company", cls.company, ["default_receivable_account", "default_income_account", "cost_center"]
        )

    def setUp(self):
        super().setUp()
        self.member = self._member_4857()

    def _member_4857(self):
        member = self.create_test_member(
            first_name="Direct", last_name=f"T{frappe.generate_hash(length=6)}", birth_date="1990-01-01"
        )
        member.reload()
        self.assertTrue(member.customer, "control: the member needs a customer")
        return member

    def _revenue_4857(self, keywords="contributie", income_account=None, year=None):
        settings = frappe.get_single("Verenigingen Payments Settings")
        settings.dues_keywords = keywords
        settings.dues_income_account = income_account
        with patch.object(membership_analytics, "get_payments_settings", return_value=settings):
            result = membership_analytics.get_current_year_revenue(year or getdate().year)
        self.assertNotIn("error", result)
        return result

    def _direct_4857(self, **settings):
        return self._revenue_4857(**settings)["breakdown"]["direct_payments"]

    def _pay_4857(self, amount=10, remarks=DUES_REMARK, booked_as_income=0, booked_on=None, **fields):
        payment = frappe.get_doc(
            {
                "doctype": "Payment Entry",
                "payment_type": "Receive",
                "company": self.company,
                "posting_date": today(),
                "party_type": "Customer",
                "party": self.member.customer,
                "paid_from": self.receivable,
                "paid_to": self.bank,
                "paid_amount": amount,
                "received_amount": amount,
                "reference_no": f"T4857-{frappe.generate_hash(length=8)}",
                "reference_date": today(),
                "remarks": remarks,
                "custom_remarks": 1,
                **fields,
            }
        )
        if booked_as_income:
            payment.append(
                "deductions",
                {
                    "account": booked_on or self.income,
                    "cost_center": self.cost_center,
                    "amount": -booked_as_income,
                },
            )
        payment.insert()
        payment.submit()
        self.assertEqual(payment.remarks, remarks, "control: ERPNext must not rewrite the remarks")
        return payment

    def _invoice_4857(self, amount, is_membership_invoice=1):
        invoice = self.create_test_sales_invoice(
            self.member.name,
            company=self.company,
            grand_total=amount,
            is_membership_invoice=is_membership_invoice,
        )
        if invoice.docstatus == 0:
            invoice.submit()
        self.assertEqual(flt(invoice.grand_total), amount)
        return invoice

    def _reference_4857(self, invoice, amount):
        return [
            {
                "reference_doctype": "Sales Invoice",
                "reference_name": invoice.name,
                "allocated_amount": amount,
            }
        ]

    # --- which payments count ---------------------------------------------------------
    def test_equal_payments_each_count(self):
        for income_account in (None, self.income):
            with self.subTest(income_account=income_account):
                before = self._revenue_4857(income_account=income_account)
                for _ in range(3):
                    self._pay_4857(10)
                after = self._revenue_4857(income_account=income_account)
                self.assertEqual(
                    after["breakdown"]["direct_payments"] - before["breakdown"]["direct_payments"], 30
                )
                self.assertEqual(after["actual_revenue"] - before["actual_revenue"], 30)
                self.assertEqual(
                    after["breakdown"]["invoiced_amount"], before["breakdown"]["invoiced_amount"]
                )

    def test_payment_that_is_not_for_dues_does_not_count(self):
        before = self._direct_4857(income_account=self.income)
        self._pay_4857(10, remarks="Donatie voorjaar")
        self.assertEqual(self._direct_4857(income_account=self.income), before)

    def test_customer_without_member_does_not_count(self):
        before = self._direct_4857()
        self._pay_4857(10, party=self.factory.create_test_customer().name)
        self.assertEqual(self._direct_4857(), before)

    def test_customer_shared_by_two_members_counts_once(self):
        other = self._member_4857()
        frappe.db.set_value("Member", other.name, "customer", self.member.customer)
        before = self._direct_4857()
        self._pay_4857(10)
        self.assertEqual(self._direct_4857() - before, 10)

    def test_payment_booked_on_the_member_as_party_counts(self):
        before = self._direct_4857()
        self._pay_4857(10, party_type="Member", party=self.member.name)
        self.assertEqual(self._direct_4857() - before, 10)

    def test_only_submitted_receipts_of_the_year_count(self):
        before = self._direct_4857()
        cancelled = self._pay_4857(10)
        self.assertEqual(self._direct_4857() - before, 10, "control: it counts until it is cancelled")
        cancelled.cancel()
        self._pay_4857(10, payment_type="Pay", paid_from=self.bank, paid_to=self.receivable)
        self.assertEqual(self._direct_4857(), before)

        last_year = getdate().year - 1
        before_last_year = self._direct_4857(year=last_year)
        self._pay_4857(10)
        self.assertEqual(self._direct_4857(year=last_year), before_last_year)

    def test_dues_of_a_member_who_left_still_count(self):
        frappe.db.set_value("Member", self.member.name, "status", "Quit")
        before = self._direct_4857()
        self._pay_4857(10)
        self.assertEqual(self._direct_4857() - before, 10)

    # --- payments and invoices --------------------------------------------------------
    def test_payment_of_an_invoice_counts_only_through_the_invoice(self):
        before = self._revenue_4857(income_account=self.income)
        invoice = self._invoice_4857(25)
        self._pay_4857(25, references=self._reference_4857(invoice, 25))
        after = self._revenue_4857(income_account=self.income)
        self.assertEqual(after["breakdown"]["direct_payments"], before["breakdown"]["direct_payments"])
        self.assertEqual(after["actual_revenue"] - before["actual_revenue"], 25)

    def test_partly_allocated_payment_counts_only_the_rest(self):
        before = self._revenue_4857(income_account=self.income)
        invoice = self._invoice_4857(10)
        self._pay_4857(30, references=self._reference_4857(invoice, 10))
        after = self._revenue_4857(income_account=self.income)
        self.assertEqual(
            after["breakdown"]["direct_payments"] - before["breakdown"]["direct_payments"], 20
        )
        self.assertEqual(after["actual_revenue"] - before["actual_revenue"], 30)

    def test_part_for_an_invoice_that_is_not_for_dues_is_no_revenue(self):
        """#4680: only invoices with the dues flag are revenue; a payment does not change that."""
        before = self._revenue_4857()
        invoice = self._invoice_4857(10, is_membership_invoice=0)
        self.assertEqual(invoice.is_membership_invoice, 0, "control: not a dues invoice")
        self._pay_4857(30, references=self._reference_4857(invoice, 10))
        self.assertEqual(self._revenue_4857()["actual_revenue"] - before["actual_revenue"], 20)

    def test_reconciling_a_payment_later_moves_it_to_the_invoice(self):
        before = self._revenue_4857()
        invoice = self._invoice_4857(10)
        payment = self._pay_4857(10)
        # Not linked yet: nothing says that this payment is for this invoice, so both count.
        self.assertEqual(self._revenue_4857()["actual_revenue"] - before["actual_revenue"], 20)

        tool = frappe.get_doc(
            {
                "doctype": "Payment Reconciliation",
                "company": self.company,
                "party_type": "Customer",
                "party": self.member.customer,
                "receivable_payable_account": self.receivable,
            }
        )
        tool.get_unreconciled_entries()
        self.assertEqual([row.reference_name for row in tool.payments], [payment.name])
        tool.allocate_entries(
            {
                "invoices": [row.as_dict() for row in tool.invoices],
                "payments": [row.as_dict() for row in tool.payments],
            }
        )
        tool.reconcile()
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount"), 0)

        after = self._revenue_4857()
        self.assertEqual(after["breakdown"]["direct_payments"], before["breakdown"]["direct_payments"])
        self.assertEqual(after["actual_revenue"] - before["actual_revenue"], 10)

    # --- the dues income account ------------------------------------------------------
    def test_payment_booked_on_the_income_account_counts_without_a_keyword(self):
        before = self._direct_4857(income_account=self.income)
        without_account = self._direct_4857()
        self._pay_4857(10, remarks="Bank transfer", booked_as_income=10)
        self.assertEqual(self._direct_4857(income_account=self.income) - before, 10)
        self.assertEqual(self._direct_4857(), without_account, "control: no keyword in the remarks")

    def test_payment_matching_keyword_and_income_account_counts_once(self):
        before = self._direct_4857(income_account=self.income)
        payment = self._pay_4857(10, booked_as_income=4)
        self.assertEqual(flt(payment.unallocated_amount), 6, "control: the rest stays on the customer")
        self.assertEqual(self._direct_4857(income_account=self.income) - before, 10)

    def test_payment_that_the_rules_of_4680_and_4857_both_match_counts_once(self):
        """Member as party and a keyword (#4680), nothing on an invoice (#4857)."""
        for income_account, booked_as_income in ((None, 0), (self.income, 0), (self.income, 4)):
            with self.subTest(income_account=income_account, booked_as_income=booked_as_income):
                before = self._revenue_4857(income_account=income_account)
                self._pay_4857(
                    10,
                    party_type="Member",
                    party=self.member.name,
                    booked_as_income=booked_as_income,
                )
                after = self._revenue_4857(income_account=income_account)
                self.assertEqual(after["actual_revenue"] - before["actual_revenue"], 10)

    def test_write_off_on_the_income_account_is_not_a_negative_payment(self):
        for income_account in (self.income, None):
            with self.subTest(income_account=income_account):
                invoice = self._invoice_4857(25)
                before = self._direct_4857(income_account=income_account)
                self._pay_4857(24, references=self._reference_4857(invoice, 25), booked_as_income=-1)
                self.assertEqual(self._direct_4857(income_account=income_account), before)

    def test_write_off_does_not_lower_another_payment(self):
        for income_account in (self.income, None):
            with self.subTest(income_account=income_account):
                invoice = self._invoice_4857(25)
                before = self._direct_4857(income_account=income_account)
                self._pay_4857(24, references=self._reference_4857(invoice, 25), booked_as_income=-1)
                self._pay_4857(10, booked_as_income=10)
                self.assertEqual(self._direct_4857(income_account=income_account) - before, 10)

    def test_only_receipts_of_the_year_count_on_the_income_account(self):
        last_year = getdate().year - 1
        before = self._direct_4857(income_account=self.income)
        before_last_year = self._direct_4857(income_account=self.income, year=last_year)
        paid_out = self._pay_4857(
            10, payment_type="Pay", paid_from=self.bank, paid_to=self.receivable, booked_as_income=3
        )
        credited = frappe.db.get_value(
            "GL Entry", {"voucher_no": paid_out.name, "account": self.income}, "credit"
        )
        self.assertEqual(credited, 3, "control: the payment out credits the income account")
        self.assertEqual(self._direct_4857(income_account=self.income), before)

        self._pay_4857(10, remarks="Bank transfer", booked_as_income=10)
        self.assertEqual(self._direct_4857(income_account=self.income) - before, 10)
        self.assertEqual(self._direct_4857(income_account=self.income, year=last_year), before_last_year)

    def _account_4857(self, like, **fields):
        """A new account next to the account `like`."""
        return (
            frappe.get_doc(
                {
                    "doctype": "Account",
                    "account_name": f"T4857 {frappe.generate_hash(length=6)}",
                    "company": self.company,
                    "parent_account": frappe.db.get_value("Account", like, "parent_account"),
                    **fields,
                }
            )
            .insert()
            .name
        )

    def test_keyword_payment_booked_as_income_counts_when_no_account_is_set(self):
        """Without a dues income account only the keyword says what is dues."""
        for party in ({}, {"party_type": "Member", "party": self.member.name}):
            for booked_as_income in (30, 10):
                with self.subTest(party=party, booked_as_income=booked_as_income):
                    before = self._direct_4857()
                    self._pay_4857(30, booked_as_income=booked_as_income, **party)
                    self.assertEqual(self._direct_4857() - before, 30)

    def test_part_on_an_invoice_and_part_booked_as_income_without_an_account(self):
        before = self._revenue_4857()
        invoice = self._invoice_4857(10)
        payment = self._pay_4857(30, references=self._reference_4857(invoice, 10), booked_as_income=15)
        self.assertEqual(flt(payment.unallocated_amount), 5, "control: the rest stays on the customer")
        after = self._revenue_4857()
        self.assertEqual(
            after["breakdown"]["direct_payments"] - before["breakdown"]["direct_payments"], 20
        )
        self.assertEqual(after["actual_revenue"] - before["actual_revenue"], 30)

    def test_part_booked_on_another_account_than_the_dues_income_account_is_not_dues(self):
        other_income = self._account_4857(self.income)
        before = self._direct_4857(income_account=self.income)
        self._pay_4857(30, booked_as_income=10, booked_on=other_income)
        self.assertEqual(self._direct_4857(income_account=self.income) - before, 20)

    def test_part_booked_on_an_account_that_is_not_income_is_not_dues(self):
        liability = self._account_4857(
            frappe.db.get_value("Company", self.company, "default_payable_account")
        )
        self.assertEqual(frappe.db.get_value("Account", liability, "root_type"), "Liability")
        before = self._direct_4857()
        self._pay_4857(30, booked_as_income=10, booked_on=liability)
        self.assertEqual(self._direct_4857() - before, 20)

    # --- the estimate for uncovered periods ---------------------------------------------
    def _owes_4857(self, member, rate):
        """Give the member an active Annual schedule without any invoice; return the open estimate."""
        before = self._revenue_4857()["estimated_remaining"]
        self.create_test_membership(member_name=member.name)
        schedule = frappe.get_all(
            "Membership Dues Schedule", filters={"member": member.name, "status": "Active"}, pluck="name"
        )[0]
        frappe.db.set_value("Membership Dues Schedule", schedule, "billing_frequency", "Annual")
        frappe.db.set_value(
            "Member", member.name, {"dues_rate": rate, "member_since": f"{getdate().year}-01-01"}
        )
        estimate = self._revenue_4857()["estimated_remaining"] - before
        self.assertAlmostEqual(estimate, rate, delta=rate / 300, msg="control: a whole year is open")
        return estimate

    def test_direct_payment_lowers_the_estimate_of_that_member_only(self):
        other = self._member_4857()
        own, others = self._owes_4857(self.member, 120), self._owes_4857(other, 240)
        start = self._revenue_4857()

        self._pay_4857(50)
        after = self._revenue_4857()
        self.assertAlmostEqual(start["estimated_remaining"] - after["estimated_remaining"], 50, places=2)
        self.assertAlmostEqual(after["total_estimated"], start["total_estimated"], places=2)

        # More than this member still owes: the estimate of the other member stays.
        self._pay_4857(150)
        after = self._revenue_4857()
        self.assertAlmostEqual(start["estimated_remaining"] - after["estimated_remaining"], own, places=2)
        self.assertGreaterEqual(after["estimated_remaining"] + 0.01, others)
        self.assertEqual(after["breakdown"]["ungenerated_dues"], after["estimated_remaining"])

    def test_payment_on_the_member_as_party_lowers_the_estimate(self):
        self._owes_4857(self.member, 120)
        start = self._revenue_4857()
        self._pay_4857(50, party_type="Member", party=self.member.name)
        after = self._revenue_4857()
        self.assertAlmostEqual(start["estimated_remaining"] - after["estimated_remaining"], 50, places=2)

    def test_payment_of_a_shared_customer_lowers_the_estimate_once(self):
        other = self._member_4857()
        self._owes_4857(self.member, 120)
        self._owes_4857(other, 120)
        frappe.db.set_value("Member", other.name, "customer", self.member.customer)
        start = self._revenue_4857()
        self._pay_4857(150)
        after = self._revenue_4857()
        self.assertAlmostEqual(start["estimated_remaining"] - after["estimated_remaining"], 150, places=2)

    def test_members_without_customer_are_separate_payers(self):
        others = [self._member_4857(), self._member_4857()]
        own = self._owes_4857(self.member, 120)
        # Two empty strings and a NULL: neither kind of "no customer" may become one payer.
        for member, customer in zip([self.member, *others], ("", "", None)):
            if member is not self.member:
                self._owes_4857(member, 240)
            frappe.db.set_value("Member", member.name, "customer", customer)
        self.assertEqual(
            [frappe.db.get_value("Member", m.name, "customer") for m in (self.member, *others)],
            ["", "", None],
            "control: both kinds are stored",
        )
        start = self._revenue_4857()
        self._pay_4857(200, party_type="Member", party=self.member.name)
        after = self._revenue_4857()
        self.assertEqual(after["actual_revenue"] - start["actual_revenue"], 200)
        self.assertAlmostEqual(start["estimated_remaining"] - after["estimated_remaining"], own, places=2)

    def test_payment_of_a_customer_without_member_lowers_no_estimate(self):
        self._owes_4857(self.member, 120)
        start = self._revenue_4857(income_account=self.income)
        self._pay_4857(50, party=self.factory.create_test_customer().name, booked_as_income=50)
        after = self._revenue_4857(income_account=self.income)
        self.assertEqual(after["actual_revenue"] - start["actual_revenue"], 50, "control: it counts")
        self.assertAlmostEqual(after["estimated_remaining"], start["estimated_remaining"], places=2)

    # --- keywords ---------------------------------------------------------------------
    def test_keywords_are_literal_text(self):
        for keyword, matching, other in (
            ("100%", "Voldaan 100% lid", "Voldaan 100 lid"),
            ("lid_geld", "Betaling lid_geld", "Betaling lidXgeld"),
            ("lid's", "Betaling lid's bijdrage", "Betaling lids bijdrage"),
            ("a\\b", "Betaling a\\b", "Betaling ab"),
            ("jaarbijdrage, LIDGELD", "Betaling lidgeld", "Betaling lid"),
        ):
            with self.subTest(keyword=keyword):
                before = self._direct_4857(keywords=keyword)
                self._pay_4857(7, remarks=other)
                self.assertEqual(self._direct_4857(keywords=keyword), before)
                self._pay_4857(10, remarks=matching)
                self.assertEqual(self._direct_4857(keywords=keyword) - before, 10)

    def test_empty_keywords_never_match_everything(self):
        cases = ("", None, "contributie, ,", " , ")
        before = [self._direct_4857(keywords=keywords) for keywords in cases]
        self._pay_4857(7, remarks="Donatie voorjaar")
        self.assertEqual([self._direct_4857(keywords=keywords) for keywords in cases], before)
        self._pay_4857(10)
        # A setting without any keyword means the default "contributie" (#4680).
        after = [self._direct_4857(keywords=keywords) for keywords in cases]
        self.assertEqual([new - old for new, old in zip(after, before)], [10, 10, 10, 10])

    def test_other_conditions_hold_for_every_keyword(self):
        keywords = "jaarbijdrage, contributie"
        stranger = self.factory.create_test_customer().name
        before = self._direct_4857(keywords=keywords)
        for word in ("Jaarbijdrage", "Contributie"):
            self._pay_4857(10, remarks=word).cancel()
            self._pay_4857(10, remarks=word, party=stranger)
        self.assertEqual(self._direct_4857(keywords=keywords), before)
        self._pay_4857(10, remarks="Jaarbijdrage")
        self._pay_4857(10, remarks="Contributie")
        self.assertEqual(self._direct_4857(keywords=keywords) - before, 20, "control: both words match")

    # --- currency ---------------------------------------------------------------------
    def test_foreign_currency_payment_counts_in_company_currency(self):
        usd_receivable = frappe.get_doc(
            {
                "doctype": "Account",
                "account_name": f"T4857 Debtors USD {frappe.generate_hash(length=6)}",
                "company": self.company,
                "parent_account": frappe.db.get_value("Account", self.receivable, "parent_account"),
                "account_type": "Receivable",
                "account_currency": "USD",
            }
        ).insert()
        before = self._direct_4857()
        payment = self._pay_4857(
            10, paid_from=usd_receivable.name, source_exchange_rate=0.8, received_amount=8
        )
        self.assertEqual(flt(payment.base_paid_amount), 8, "control: 10 USD is 8 EUR")
        self.assertAlmostEqual(self._direct_4857() - before, 8, places=2)

    def test_exchange_gain_is_not_a_payment(self):
        usd_receivable = self._account_4857(
            self.receivable, account_type="Receivable", account_currency="USD"
        )
        frappe.db.set_value("Company", self.company, "exchange_gain_loss_account", self.income)
        before = self._direct_4857()
        payment = self._pay_4857(10, paid_from=usd_receivable, source_exchange_rate=0.8, received_amount=9)
        self.assertEqual(
            [(row.account, flt(row.amount), row.is_exchange_gain_loss) for row in payment.deductions],
            [(self.income, -1, 1)],
            "control: ERPNext books the gain as income",
        )
        self.assertAlmostEqual(self._direct_4857() - before, 8, places=2)
