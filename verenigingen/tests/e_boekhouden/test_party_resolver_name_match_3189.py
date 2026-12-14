"""#3189: a relation whose code is unknown must adopt an existing same-named party.

Maintainer ruling (issue #3189): exact, then case-insensitive/trimmed name match (no fuzzy);
prefer parties without a relation code; refuse (nothing created, Error Log, falsy return) when
that is still ambiguous; a party with a DIFFERENT code is a distinct relation (``(id)``
suffix, as before); stamp the code only on a party whose code is empty.

Mock justified: only ``fetch_relation_details`` (the e-Boekhouden HTTP boundary) is stubbed;
the resolver, the Customer/Supplier inserts and the Error Log are real.
"""

import itertools
from unittest.mock import patch

import frappe

from verenigingen.e_boekhouden.utils.party_extractor import EBoekhoudenPartyExtractor
from verenigingen.e_boekhouden.utils.party_resolver import EBoekhoudenPartyResolver
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

_SEQ = itertools.count()


class TestPartyResolverNameMatch3189(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.tag = f"P3189{next(_SEQ)}{frappe.generate_hash(length=5)}"

    def _make(self, party_type, name, code=None):
        doc = frappe.new_doc(party_type)
        doc.set(f"{party_type.lower()}_name", name)
        doc.set(f"{party_type.lower()}_type", "Company")
        if party_type == "Customer":
            doc.customer_group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name")
            doc.territory = frappe.db.get_value("Territory", {"is_group": 0}, "name")
        else:
            doc.supplier_group = frappe.db.get_value("Supplier Group", {"is_group": 0}, "name")
        if code:
            doc.eboekhouden_relation_code = code
        doc.insert()
        return doc.name

    def _resolve(self, party_type, name, relation_id):
        details = {"id": relation_id, "name": name, "type": "B"}
        with patch.object(EBoekhoudenPartyResolver, "fetch_relation_details", return_value=details):
            resolver = EBoekhoudenPartyResolver()
            if party_type == "Customer":
                return resolver.resolve_customer(relation_id)
            return resolver.resolve_supplier(relation_id)

    def _code(self, party_type, name):
        return frappe.db.get_value(party_type, name, "eboekhouden_relation_code")

    def _count(self, party_type, name):
        return frappe.db.count(party_type, {f"{party_type.lower()}_name": ["like", f"{name}%"]})

    def _ambiguity_logs(self, relation_id):
        return frappe.get_all(
            "Error Log", filters={"method": ["like", f"%relation {relation_id}: ambiguous%"]}
        )

    def test_exact_name_is_adopted_and_stamped(self):
        for party_type in ("Customer", "Supplier"):
            name = f"{self.tag} Acme {party_type} BV"
            existing = self._make(party_type, name)
            rid = f"{next(_SEQ)}7771"
            self.assertEqual(self._resolve(party_type, name, rid), existing)
            self.assertEqual(self._code(party_type, existing), rid)
            self.assertEqual(self._count(party_type, name), 1)

    def test_case_and_whitespace_variant_is_matched(self):
        name = f"{self.tag} Acme BV"
        existing = self._make("Customer", name)
        rid = f"{next(_SEQ)}7772"
        self.assertEqual(self._resolve("Customer", f"  {name.upper()}  ", rid), existing)
        self.assertEqual(self._code("Customer", existing), rid)
        self.assertEqual(self._count("Customer", self.tag), 1)

    def test_fuzzy_name_is_not_matched(self):
        existing = self._make("Customer", f"{self.tag} Acme BV")
        rid = f"{next(_SEQ)}7773"
        result = self._resolve("Customer", f"{self.tag} Acme", rid)
        self.assertNotEqual(result, existing)
        self.assertFalse(self._code("Customer", existing))

    def test_two_same_name_parties_prefers_the_uncoded_one(self):
        name = f"{self.tag} Twin BV"
        self._make("Customer", name + " ", code=f"{next(_SEQ)}9001")
        uncoded = self._make("Customer", name)
        rid = f"{next(_SEQ)}7774"
        self.assertEqual(self._resolve("Customer", name, rid), uncoded)
        self.assertEqual(self._code("Customer", uncoded), rid)

    def test_two_uncoded_same_name_parties_are_refused(self):
        name = f"{self.tag} Twin BV"
        first = self._make("Customer", name)
        second = self._make("Customer", name)
        rid = f"{next(_SEQ)}7775"
        self.expectErrorLog("ambiguous Customer name match")
        before = self._count("Customer", self.tag)
        self.assertFalse(self._resolve("Customer", name, rid))
        self.assertEqual(self._count("Customer", self.tag), before)
        self.assertFalse(self._code("Customer", first))
        self.assertFalse(self._code("Customer", second))
        self.assertTrue(self._ambiguity_logs(rid), "refusal must write an Error Log row")

    def test_different_code_match_is_a_distinct_relation_with_suffix(self):
        name = f"{self.tag} Acme BV"
        existing = self._make("Customer", name, code=f"{next(_SEQ)}9002")
        rid = f"{next(_SEQ)}7776"
        result = self._resolve("Customer", name, rid)
        self.assertNotEqual(result, existing)
        self.assertEqual(self._code("Customer", result), rid)
        self.assertIn(f"({rid})", result)
        self.assertNotEqual(self._code("Customer", existing), rid)
        self.assertFalse(self._ambiguity_logs(rid))

    def test_party_with_same_code_is_returned_without_name_logic(self):
        name = f"{self.tag} Acme BV"
        rid = f"{next(_SEQ)}7777"
        existing = self._make("Customer", name, code=rid)
        self.assertEqual(self._resolve("Customer", name, rid), existing)
        self.assertEqual(self._count("Customer", self.tag), 1)

    def test_exact_name_wins_over_a_case_variant_instead_of_refusing(self):
        name = f"{self.tag} Acme BV"
        exact = self._make("Customer", name)
        variant = self._make("Customer", name.upper())
        rid = f"{next(_SEQ)}7778"
        self.assertEqual(self._resolve("Customer", name, rid), exact)
        self.assertEqual(self._code("Customer", exact), rid)
        self.assertFalse(self._code("Customer", variant))

    def test_coded_exact_match_is_not_bypassed_by_an_uncoded_case_variant(self):
        name = f"{self.tag} Acme BV"
        coded = self._make("Customer", name, code=f"{next(_SEQ)}9003")
        variant = self._make("Customer", name.upper())
        rid = f"{next(_SEQ)}7779"
        result = self._resolve("Customer", name, rid)
        self.assertNotIn(result, (coded, variant))
        self.assertIn(f"({rid})", result)
        self.assertFalse(self._code("Customer", variant), "uncoded variant must stay untouched")

    def test_synthetic_fallback_name_is_not_matched(self):
        rid = f"{next(_SEQ)}7780"
        synthetic = f"E-Boekhouden Relation {rid}"
        existing = self._make("Customer", synthetic)
        # no usable name fields -> _extract_party_name_and_type invents the synthetic name
        with patch.object(EBoekhoudenPartyResolver, "fetch_relation_details", return_value={"id": rid}):
            result = EBoekhoudenPartyResolver()._resolve_party("Customer", rid)
        self.assertNotEqual(result, existing)
        self.assertFalse(self._code("Customer", existing))

    def test_journal_entry_resolution_does_not_fall_back_to_the_name_chain_when_refused(self):
        name = f"{self.tag} Twin Cust BV"
        first = self._make("Customer", name)
        second = self._make("Customer", name)
        rid = f"{next(_SEQ)}7781"
        self.expectErrorLog("ambiguous Customer name match")
        account = frappe.db.get_value("Account", {"account_type": "Receivable", "is_group": 0}, "name")
        self.assertTrue(account, "fixture: a Receivable account is required")
        details = {"id": rid, "name": name, "type": "B"}
        with patch.object(EBoekhoudenPartyResolver, "fetch_relation_details", return_value=details):
            result = EBoekhoudenPartyExtractor("_Test Company").resolve_party_for_journal_entry(
                {"relation_id": rid, "party_name": name}, account
            )
        self.assertIsNone(result)
        self.assertFalse(self._code("Customer", first))
        self.assertFalse(self._code("Customer", second))
