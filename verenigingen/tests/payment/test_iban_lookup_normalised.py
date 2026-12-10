"""#3919: bank-import IBAN lookups must match whatever form the stored IBAN is in.

The real Member and SEPA Mandate saves store the IBAN grouped ("NL21 INGB 0987 6543 21");
Bank Account stores it as entered. A bank statement carries the compact form.
"""

import random
from types import SimpleNamespace

import frappe

from verenigingen.api import member_management
from verenigingen.e_boekhouden.utils.bank_transaction_parser import BankTransactionParser
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.utils.validation.iban_validator import format_iban, generate_test_iban
from verenigingen.verenigingen_payments.ponto.utils import bank_account_creator
from verenigingen.verenigingen_payments.utils import mt940_import as M


class TestBankImportIbanLookupNormalised(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.company = get_eur_test_company()
        self.compact = self._fresh_compact_iban()
        self.other = self._fresh_compact_iban()

    def _fresh_compact_iban(self):
        digits = "".join(random.choices("0123456789", k=10))
        return generate_test_iban("INGB", digits)

    def _customer(self):
        customer = frappe.new_doc("Customer")
        customer.customer_name = f"Iban3919 {frappe.generate_hash(length=8)}"
        customer.customer_type = "Individual"
        customer.insert()
        self.created_records.append(("Customer", customer.name))
        return customer

    def _iban3919_member_with_customer(self, iban):
        member = self.create_test_member(
            first_name="Iban",
            last_name=f"Holder{self.uid}",
            email=f"iban.holder.{self.uid}@example.com",
            iban=iban,
        )
        customer = self._customer()
        frappe.db.set_value("Member", member.name, "customer", customer.name)
        return member, customer

    def _iban3919_bank(self):
        # A Bank of the test's own: a fresh CI site has no Bank rows, so "the first Bank" raised IndexError.
        name = "Iban3919 Test Bank"
        if not frappe.db.exists("Bank", name):
            frappe.get_doc({"doctype": "Bank", "bank_name": name}).insert()
        return name

    def _iban3919_supplier_group(self):
        # A leaf group of the test's own under ERPNext's standard root, not "the first leaf group".
        name = "Iban3919 Test Suppliers"
        if not frappe.db.exists("Supplier Group", name):
            frappe.get_doc(
                {
                    "doctype": "Supplier Group",
                    "supplier_group_name": name,
                    "parent_supplier_group": "All Supplier Groups",
                }
            ).insert()
        return name

    def _iban3919_bank_account(self, iban, party, as_company_account=False):
        ba = frappe.new_doc("Bank Account")
        ba.account_name = f"Iban3919 {frappe.generate_hash(length=8)}"
        ba.bank = self._iban3919_bank()
        ba.iban = iban
        if party:
            ba.party_type, ba.party = "Customer", party
        if as_company_account:
            ba.company = self.company
        ba.insert()
        self.created_records.append(("Bank Account", ba.name))
        return ba

    def _find(self, iban, preloaded=False):
        lookups = M.batch_preload_party_lookups([iban]) if preloaded else None
        return M.find_party_by_iban_or_name(
            iban=iban,
            counterparty_name="",
            is_incoming=True,
            company=self.company,
            preloaded_lookups=lookups,
        )

    # --- premise: what the real save paths store -------------------------------------
    def test_premise_member_and_mandate_store_the_iban_grouped(self):
        member, _customer = self._iban3919_member_with_customer(self.compact)
        mandate = self.create_test_sepa_mandate(member_name=member.name, iban=self.compact)
        grouped = format_iban(self.compact)
        self.assertNotEqual(grouped, self.compact)
        self.assertEqual(frappe.db.get_value("Member", member.name, "iban"), grouped)
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "iban"), grouped)

    # --- Member tier -------------------------------------------------------------------
    def test_grouped_member_iban_matches_compact_statement_iban(self):
        _member, customer = self._iban3919_member_with_customer(self.compact)
        self.assertEqual(self._find(self.compact)["party"], customer.name)

    def test_grouped_member_iban_matches_compact_iban_when_preloaded(self):
        _member, customer = self._iban3919_member_with_customer(self.compact)
        self.assertIn(self.compact, M.batch_preload_party_lookups([self.compact])["member_by_iban"])

    def test_statement_iban_case_and_spacing_variants_match(self):
        _member, customer = self._iban3919_member_with_customer(self.compact)
        for variant in (self.compact.lower(), f" {format_iban(self.compact).lower()} "):
            with self.subTest(variant=variant):
                # preloaded first: the unpreloaded match creates a compact Bank Account link, which
                # would let the Bank Account tier answer the preloaded call instead of the Member tier
                lookups = M.batch_preload_party_lookups([variant])
                self.assertIn(self.compact, lookups["member_by_iban"])
                self.assertEqual(self._find(variant, preloaded=True)["party"], customer.name)
                self.assertEqual(self._find(variant)["party"], customer.name)

    def test_different_iban_is_not_matched(self):
        self._iban3919_member_with_customer(self.compact)
        for preloaded in (False, True):
            with self.subTest(preloaded=preloaded):
                self.assertIsNone(self._find(self.other, preloaded=preloaded)["party"])

    # --- SEPA Mandate tier ---------------------------------------------------------------
    def _member_whose_own_iban_differs_from_the_mandate_iban(self):
        member, customer = self._iban3919_member_with_customer(self.other)
        mandate = self.create_test_sepa_mandate(member_name=member.name, iban=self.compact)
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "iban"), format_iban(self.compact))
        self.assertNotEqual(frappe.db.get_value("Member", member.name, "iban"), format_iban(self.compact))
        return customer

    def test_grouped_mandate_iban_matches_compact_statement_iban(self):
        customer = self._member_whose_own_iban_differs_from_the_mandate_iban()
        # preloaded first, on a state with no Bank Account link yet, so the Mandate tier is what answers
        lookups = M.batch_preload_party_lookups([self.compact])
        self.assertIn(self.compact, lookups["mandate_by_iban"])
        self.assertEqual(self._find(self.compact, preloaded=True)["party"], customer.name)
        self.assertEqual(self._find(self.compact)["party"], customer.name)

    # --- Bank Account tier ---------------------------------------------------------------
    def test_grouped_bank_account_iban_matches_compact_statement_iban(self):
        customer = self._customer()
        self._iban3919_bank_account(format_iban(self.compact), customer.name)
        self.assertEqual(self._find(self.compact)["party"], customer.name)
        self.assertEqual(self._find(self.compact, preloaded=True)["party"], customer.name)
        self.assertIsNone(self._find(self.other)["party"])

    def test_link_is_not_duplicated_for_a_grouped_bank_account(self):
        customer = self._customer()
        self._iban3919_bank_account(format_iban(self.compact), customer.name)
        M._ensure_bank_account_link(self.compact, customer.name, "Customer")
        count = frappe.db.count("Bank Account", {"party": customer.name})
        self.assertEqual(count, 1, "a second Bank Account was created for the same IBAN")

    # --- BankTransactionParser IBAN tier (Ponto + e-Boekhouden importers) --------------------
    def test_parser_matches_grouped_bank_account_by_compact_iban(self):
        customer = self._customer()
        self._iban3919_bank_account(format_iban(self.compact), customer.name)
        party, created = BankTransactionParser().find_or_create_party(
            party_name=f"Somebody Else {self.uid}", party_type="Customer", iban=self.compact
        )
        self.assertEqual((party, created), (customer.name, False))

    def test_parser_does_not_create_a_second_bank_account_for_a_grouped_one(self):
        supplier = frappe.new_doc("Supplier")
        supplier.supplier_name = f"Iban3919 Supplier {frappe.generate_hash(length=8)}"
        supplier.supplier_group = self._iban3919_supplier_group()
        supplier.insert()
        self.created_records.append(("Supplier", supplier.name))
        grouped = self._iban3919_bank_account(format_iban(self.compact), None)
        frappe.db.set_value("Bank Account", grouped.name, {"party_type": "Supplier", "party": supplier.name})
        # A Customer-side lookup does not match the Supplier-held account, so a new party is created
        # and its Bank Account is created only if the compact IBAN is not already present.
        party, created = BankTransactionParser().find_or_create_party(
            party_name=f"Brand New Payer {self.uid}", party_type="Customer", iban=self.compact
        )
        self.created_records.append(("Customer", party))
        self.assertTrue(created)
        self.assertEqual(
            frappe.db.sql(
                "SELECT COUNT(*) FROM `tabBank Account` WHERE REPLACE(UPPER(iban), ' ', '') = %s",
                self.compact,
            )[0][0],
            1,
            "a second Bank Account was created for an IBAN already held by a grouped one",
        )

    # --- Statement's own account ---------------------------------------------------------
    def test_own_account_found_by_compact_statement_iban(self):
        ba = self._iban3919_bank_account(format_iban(self.compact), None, as_company_account=True)
        self.assertEqual(member_management.find_bank_account_by_iban_improved(self.compact, self.company), ba.name)
        self.assertEqual(member_management.find_bank_account_by_iban_improved(self.compact), ba.name)
        self.assertFalse(member_management.find_bank_account_by_iban_improved(self.other))

    def test_ponto_account_adopts_grouped_bank_account(self):
        ba = self._iban3919_bank_account(format_iban(self.compact), None, as_company_account=True)
        result = bank_account_creator.resolve_bank_account_for_ponto_account(
            SimpleNamespace(iban=self.compact, currency="EUR"), self.company, shared_iban=False, claimed=set()
        )
        # Found (adopted or paused on it), never silently created as a second account.
        self.assertTrue(
            result.get("bank_account") == ba.name or ba.name in result.get("pause_reason", ""), result
        )
