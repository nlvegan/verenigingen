"""#3928: duplicate-guard IBAN lookups must compare spacing/case-insensitively.

Sibling of #3919. A Bank Account stores the IBAN as entered (often grouped, "NL21 INGB 0987 6543 21");
Mollie and e-Boekhouden hand in the compact form. A raw ``=`` misses, so a second Bank Account (or
mandate warning miss) follows. The #3919 rule is kept: spaces and case do not make a different IBAN.
"""

import random
from types import SimpleNamespace

import frappe

from verenigingen.e_boekhouden.services.account_migration_service import AccountMigrationService
from verenigingen.e_boekhouden.utils.eboekhouden_coa_import import create_bank_accounts_from_coa
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.utils.validation.iban_validator import format_iban, generate_test_iban
from verenigingen.verenigingen_payments.mollie.services.dues_payment_processor import DuesPaymentProcessor
from verenigingen.verenigingen_payments.mollie.services.payment_processors import DonationPaymentProcessor
from verenigingen.verenigingen_payments.services.sepa_mandate_validation_service import (
    SEPAMandateValidationService,
)


class _IbanGuardBase3928(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.compact = self._fresh_compact_iban_3928()
        self.grouped = format_iban(self.compact)
        self.assertNotEqual(self.compact, self.grouped)

    def _fresh_compact_iban_3928(self):
        return generate_test_iban("INGB", "".join(random.choices("0123456789", k=10)))

    def _customer_3928(self):
        customer = frappe.new_doc("Customer")
        customer.customer_name = f"Iban3928 {frappe.generate_hash(length=8)}"
        customer.customer_type = "Individual"
        customer.insert()
        self.created_records.append(("Customer", customer.name))
        return customer.name

    def _own_bank_3928(self):
        """One Bank per test, created here, so no test depends on a Bank a neighbour left behind."""
        if not getattr(self, "_bank_name", None):
            bank = frappe.new_doc("Bank")
            bank.bank_name = f"Iban3928 Bank {frappe.generate_hash(length=8)}"
            bank.insert()
            self.created_records.append(("Bank", bank.name))
            self._bank_name = bank.name
        return self._bank_name

    def _bank_account_3928(self, iban, party=None):
        ba = frappe.new_doc("Bank Account")
        ba.account_name = f"Iban3928 {frappe.generate_hash(length=8)}"
        ba.bank = self._own_bank_3928()
        ba.iban = iban
        if party:
            ba.party_type, ba.party = "Customer", party
        ba.insert()
        self.created_records.append(("Bank Account", ba.name))
        return ba.name

    def _count_for_iban_3928(self, iban):
        return len(
            frappe.db.sql(
                "SELECT name FROM `tabBank Account` WHERE REPLACE(UPPER(iban), ' ', '') = %s",
                iban.replace(" ", "").upper(),
            )
        )

    def _track_new_bank_accounts_for(self, iban):
        for (name,) in frappe.db.sql(
            "SELECT name FROM `tabBank Account` WHERE REPLACE(UPPER(iban), ' ', '') = %s",
            iban.replace(" ", "").upper(),
        ):
            if ("Bank Account", name) not in self.created_records:
                self.created_records.append(("Bank Account", name))


class TestMollieBankAccountGuard3928(_IbanGuardBase3928):
    def _dues_3928(self):
        return DuesPaymentProcessor.__new__(DuesPaymentProcessor)

    def _donation_3928(self):
        proc = DonationPaymentProcessor.__new__(DonationPaymentProcessor)
        proc.logger = frappe.logger()
        return proc

    def _assert_no_second_account(self, call):
        # Stored as typed: grouped, and grouped lower-case. Statements/gateways send it compact.
        for stored in (lambda i: format_iban(i), lambda i: format_iban(i).lower()):
            with self.subTest(stored=stored(self.compact)):
                iban = self._fresh_compact_iban_3928()
                customer = self._customer_3928()
                self._bank_account_3928(stored(iban), customer)
                try:
                    call(customer, iban)
                finally:
                    self._track_new_bank_accounts_for(iban)
                self.assertEqual(self._count_for_iban_3928(iban), 1, "a second Bank Account was created")

    def test_dues_processor_finds_a_grouped_bank_account(self):
        self._assert_no_second_account(lambda c, i: self._dues_3928()._ensure_customer_bank_account(c, i, "H"))

    def test_donation_processor_finds_a_grouped_bank_account(self):
        self._assert_no_second_account(lambda c, i: self._donation_3928()._ensure_customer_bank_account(c, i))

    def test_control_unknown_iban_still_creates_the_link(self):
        for make in (lambda: self._dues_3928(), lambda: self._donation_3928()):
            with self.subTest(make=make):
                iban, customer = self._fresh_compact_iban_3928(), self._customer_3928()
                self._bank_account_3928(self.grouped, self._customer_3928())  # a different IBAN exists
                call = make()._ensure_customer_bank_account
                call(customer, iban, "H") if isinstance(call.__self__, DuesPaymentProcessor) else call(
                    customer, iban
                )
                self._track_new_bank_accounts_for(iban)
                self.assertEqual(self._count_for_iban_3928(iban), 1)
                self.assertEqual(
                    frappe.db.get_value("Bank Account", {"iban": iban}, "party"), customer
                )


class TestEBoekhoudenBankAccountGuard3928(_IbanGuardBase3928):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = get_eur_test_company()

    def _gl_account_naming_iban(self, iban):
        label = f"ING Betaalrekening {iban}"
        parent = frappe.db.get_value(
            "Account", {"company": self.company, "account_type": "Bank", "is_group": 1}, "name"
        )
        doc = frappe.new_doc("Account")
        doc.account_name = label
        doc.company = self.company
        doc.parent_account = parent
        doc.account_type = "Bank"
        doc.account_currency = "EUR"
        doc.insert()
        return doc, label

    def test_migration_service_finds_a_grouped_bank_account(self):
        self._bank_account_3928(self.grouped.lower())
        gl, label = self._gl_account_naming_iban(self.compact)
        try:
            AccountMigrationService(company=self.company).create_bank_account_for_coa_account(gl, label)
        finally:
            self._track_new_bank_accounts_for(self.compact)
        self.assertEqual(self._count_for_iban_3928(self.compact), 1, "a second Bank Account was created")

    def test_coa_import_finds_a_grouped_bank_account(self):
        self._bank_account_3928(self.grouped)
        gl, _label = self._gl_account_naming_iban(self.compact)
        try:
            create_bank_accounts_from_coa(frappe._dict(company=self.company))
        finally:
            self._track_new_bank_accounts_for(self.compact)
        self.assertFalse(frappe.db.exists("Bank Account", {"account": gl.name}))
        self.assertEqual(self._count_for_iban_3928(self.compact), 1, "a second Bank Account was created")

    def test_control_unknown_iban_is_still_created(self):
        gl, label = self._gl_account_naming_iban(self.compact)
        self._bank_account_3928(self._fresh_compact_iban_3928())  # an unrelated IBAN exists
        try:
            created = AccountMigrationService(company=self.company).create_bank_account_for_coa_account(
                gl, label
            )
        finally:
            self._track_new_bank_accounts_for(self.compact)
        self.assertTrue(created)
        self.assertEqual(self._count_for_iban_3928(self.compact), 1)


class TestMandateUniquenessGuard3928(_IbanGuardBase3928):
    """Real SEPA Mandate row (stored grouped); the doc under validation carries the IBAN as typed."""

    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(
            first_name="Iban",
            last_name=f"Mandate{self.uid}",
            email=f"iban.mandate.{self.uid}@example.com",
        )
        self.mandate = self.create_test_sepa_mandate(member_name=self.member.name, iban=self.compact)
        self.assertEqual(frappe.db.get_value("SEPA Mandate", self.mandate.name, "iban"), self.grouped)

    def _warnings_3928(self, typed_iban, member=None):
        doc = SimpleNamespace(
            mandate_id=None, name="", member=member or self.member.name, iban=typed_iban, status="Active"
        )
        return SEPAMandateValidationService().validate_mandate_uniqueness(doc)["warnings"]

    def test_every_spelling_of_the_stored_iban_warns(self):
        for typed in (self.compact, self.grouped, self.compact.lower(), f" {self.grouped.lower()} "):
            with self.subTest(typed=typed):
                self.assertEqual(len(self._warnings_3928(typed)), 1)

    def test_control_other_iban_or_other_member_does_not_warn(self):
        other_member = self.create_test_member(
            first_name="Other",
            last_name=f"Holder{self.uid}",
            email=f"other.holder.{self.uid}@example.com",
        )
        self.assertEqual(self._warnings_3928(self._fresh_compact_iban_3928()), [])
        self.assertEqual(self._warnings_3928(self.compact, member=other_member.name), [])
