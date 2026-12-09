"""#3487: a name read from a bank description is matched to an existing party only exactly.

Maintainer ruling 2026-12-05 (same rule as #3189): exact, then case-insensitive/trimmed; several
matches are refused (Error Log, nothing linked or created); the fuzzy first match is gone.
No mocks: real Customer/Supplier rows, the real extractor and parser.
"""

import itertools

import frappe

from verenigingen.e_boekhouden.utils.bank_transaction_parser import BankTransactionParser
from verenigingen.e_boekhouden.utils.party_extractor import EBoekhoudenPartyExtractor
from verenigingen.e_boekhouden.utils.party_resolver import AmbiguousPartyMatch
from verenigingen.tests.e_boekhouden import test_payment_processor_party_resolution as ppr_module
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

_SEQ3487 = itertools.count()


class TestDescriptionPartyExactMatch3487(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.tag = f"P3487{next(_SEQ3487)}{frappe.generate_hash(length=5)}"

    def _make3487(self, party_type, name):
        doc = frappe.new_doc(party_type)
        doc.set(f"{party_type.lower()}_name", name)
        doc.set(f"{party_type.lower()}_type", "Company")
        if party_type == "Customer":
            doc.customer_group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name")
            doc.territory = frappe.db.get_value("Territory", {"is_group": 0}, "name")
        else:
            doc.supplier_group = frappe.db.get_value("Supplier Group", {"is_group": 0}, "name")
        doc.insert()
        return doc.name

    def _by_name3487(self, party_type, name):
        extractor = EBoekhoudenPartyExtractor("Test Company")
        return extractor._resolve_party_by_name(name, party_type)

    def _count3487(self, party_type):
        return frappe.db.count(party_type, {f"{party_type.lower()}_name": ["like", f"{self.tag}%"]})

    def test_exact_name_links(self):
        for party_type in ("Customer", "Supplier"):
            name = f"{self.tag} Acme {party_type} BV"
            existing = self._make3487(party_type, name)
            self.assertEqual(self._by_name3487(party_type, name), existing)
            self.assertEqual(self._count3487(party_type), 1)

    def test_case_and_whitespace_difference_links(self):
        name = f"{self.tag} Acme BV"
        existing = self._make3487("Customer", name)
        self.assertEqual(self._by_name3487("Customer", f"  {name.upper()} "), existing)
        self.assertEqual(self._count3487("Customer"), 1)

    def test_near_miss_name_does_not_link(self):
        # "A. Tilanus" vs "Anne Tilanus": the old fuzzy matcher linked these
        existing = self._make3487("Customer", f"{self.tag} A. Tilanus")
        result = self._by_name3487("Customer", f"{self.tag} Anne Tilanus")
        self.assertNotEqual(result, existing)
        self.assertEqual(self._count3487("Customer"), 2, "a new party is created, as before")

    def test_two_candidates_are_flagged_and_nothing_is_linked(self):
        name = f"{self.tag} Twin BV"
        self._make3487("Customer", name)
        self._make3487("Customer", name)
        self.expectErrorLog("ambiguous Customer match")
        self.assertIsNone(self._by_name3487("Customer", name))
        self.assertEqual(self._count3487("Customer"), 2, "nothing created")
        self.assertTrue(
            frappe.get_all("Error Log", filters={"method": ["like", f"%{name}%ambiguous%"]}),
            "refusal must write an Error Log row",
        )

    def test_parser_raises_on_ambiguity_only_in_exact_mode(self):
        name = f"{self.tag} Twin BV"
        self._make3487("Customer", name)
        self._make3487("Customer", name)
        self.expectErrorLog("ambiguous Customer match")
        with self.assertRaises(AmbiguousPartyMatch):
            BankTransactionParser().find_or_create_party(name, "Customer", exact_only=True)

    def test_supplier_ambiguity_reached_by_renaming_a_second_supplier(self):
        # Supplier name is its primary key, so twins only arise by editing a name afterwards
        self._make3487("Supplier", f"{self.tag} ACME")
        other = self._make3487("Supplier", f"{self.tag} Other")
        frappe.db.set_value("Supplier", other, "supplier_name", f"{self.tag} Acme ")
        self.expectErrorLog("ambiguous Supplier match")
        with self.assertRaises(AmbiguousPartyMatch):
            BankTransactionParser().find_or_create_party(f"{self.tag.lower()} acme", "Supplier", exact_only=True)


class TestAutoCreateOffAmbiguity3487(ppr_module._PartyBase):
    """With auto-create OFF the name lookup must not silently pick one of two same-name parties."""

    def _twins3487(self):
        name = f"PAC3487{frappe.generate_hash(length=6)} Twin BV"
        for _ in range(2):
            doc = frappe.new_doc("Customer")
            doc.customer_name = name
            doc.customer_type = "Company"
            doc.customer_group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name")
            doc.territory = frappe.db.get_value("Territory", {"is_group": 0}, "name")
            doc.insert()
        return name

    def test_create_bt_for_je_leaves_party_empty_on_ambiguity(self):
        self._set_auto_create(0)
        name = self._twins3487()
        self.expectErrorLog("ambiguous Customer match")
        je = self._make_submitted_je(7487001)
        bt_name = self._processor()._create_bank_transaction_for_journal_entry(
            {"id": 7487001, "type": 5, "description": "ambiguity test"},
            je,
            self.bank,
            self.bank_account,
            {"party_type": "Customer", "party_name": name},
        )
        self.assertTrue(bt_name)
        self.assertFalse(frappe.db.get_value("Bank Transaction", bt_name, "party"))

    def test_update_bt_party_leaves_party_empty_on_ambiguity(self):
        self._set_auto_create(0)
        name = self._twins3487()
        self.expectErrorLog("ambiguous Customer match")
        je = self._make_submitted_je(7487002)
        bt_name = self._processor()._create_bank_transaction_for_journal_entry(
            {"id": 7487002, "type": 5, "description": "ambiguity test"}, je, self.bank, self.bank_account, {}
        )
        self._processor()._update_bank_transaction_party(
            bt_name, {"party_type": "Customer", "party_name": name}
        )
        self.assertFalse(frappe.db.get_value("Bank Transaction", bt_name, "party"))
