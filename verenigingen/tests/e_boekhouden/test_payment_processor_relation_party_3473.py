"""#3473: a bank mutation's ``relationId`` must resolve the party by relation CODE.

``payment_processor`` used to look the party up by ``eboekhouden_relation_id``, a column Customer
and Supplier do not have: a 1054 that the surrounding ``except`` swallowed, after which the party
was found by name (fuzzy, pick-first, create). It now goes by ``eboekhouden_relation_code`` and then
``EBoekhoudenPartyResolver`` (#3189: exact, then case-insensitive/trimmed name; ambiguous refused).

Real flow: ``_create_bank_transaction_for_journal_entry`` with real Customers/Suppliers, a real
Bank Transaction and the real resolver. Mock justified: only ``fetch_relation_details`` (the
e-Boekhouden HTTP boundary) is stubbed.
"""

import itertools
from unittest.mock import patch

import frappe

from verenigingen.e_boekhouden.utils.party_resolver import EBoekhoudenPartyResolver
from verenigingen.tests.e_boekhouden.test_payment_processor_party_resolution import _PartyBase

_SEQ_3473 = itertools.count()


class TestPaymentProcessorRelationParty3473(_PartyBase):
    def setUp(self):
        super().setUp()
        self.tag_3473 = f"P3473{next(_SEQ_3473)}{frappe.generate_hash(length=5)}"

    def _party_3473(self, party_type, name, code=None):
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

    def _bt_3473(self, party_type, relation_id, party_name, api_name=None):
        """Create a Bank Transaction for a mutation carrying ``relation_id``; return (BT name, processor)."""
        mut_id = 7473000 + next(_SEQ_3473)
        je = self._make_submitted_je(mut_id)
        processor = self._processor()
        info = {"party_type": party_type, "party_name": party_name, "relation_id": relation_id}
        details = {"id": relation_id, "name": api_name, "type": "B"} if api_name else None
        with patch.object(EBoekhoudenPartyResolver, "fetch_relation_details", return_value=details):
            bt = processor._create_bank_transaction_for_journal_entry(
                {"id": mut_id, "type": 5, "description": "relation party 3473"},
                je,
                self.bank,
                self.bank_account,
                info,
            )
        return bt, processor

    def _count_3473(self, party_type):
        return frappe.db.count(party_type)

    def _rid_3473(self):
        return f"{next(_SEQ_3473)}{frappe.generate_hash(length=6)}"

    def test_the_coded_party_wins_over_a_name_decoy_without_a_lookup_error(self):
        for auto_create in (0, 1):
            for party_type in ("Customer", "Supplier"):
                with self.subTest(auto_create=auto_create, party_type=party_type):
                    self._set_auto_create(auto_create)
                    rid = self._rid_3473()
                    coded = self._party_3473(party_type, f"{self.tag_3473} Coded {party_type} {rid}", rid)
                    decoy = self._party_3473(party_type, f"{self.tag_3473} Decoy {party_type} {rid}")
                    before = self._count_3473(party_type)
                    bt, p = self._bt_3473(party_type, rid, decoy)
                    self.assertEqual(frappe.db.get_value("Bank Transaction", bt, "party"), coded)
                    self.assertEqual(self._count_3473(party_type), before)
                    self.assertFalse(
                        any("Relation ID lookup error" in m for m in p.get_debug_info()), p.get_debug_info()
                    )

    def test_an_unknown_code_adopts_the_exact_name_and_stamps_it_when_auto_create_is_on(self):
        self._set_auto_create(1)
        rid = self._rid_3473()
        name = f"{self.tag_3473} Adopt BV"
        existing = self._party_3473("Customer", name)
        bt, _p = self._bt_3473("Customer", rid, "unrelated description name", api_name=name)
        self.assertEqual(frappe.db.get_value("Bank Transaction", bt, "party"), existing)
        self.assertEqual(frappe.db.get_value("Customer", existing, "eboekhouden_relation_code"), rid)

    def test_an_ambiguous_name_is_refused_and_the_name_chain_does_not_pick_one(self):
        self._set_auto_create(1)
        rid = self._rid_3473()
        name = f"{self.tag_3473} Twin BV"
        self._party_3473("Customer", name)
        self._party_3473("Customer", f"{name} ")  # trimmed twin: same name after trim
        self.expectErrorLog(f"relation {rid}: ambiguous")
        before = self._count_3473("Customer")
        bt, _p = self._bt_3473("Customer", rid, name, api_name=name)
        self.assertFalse(frappe.db.get_value("Bank Transaction", bt, "party"))
        self.assertEqual(self._count_3473("Customer"), before)
        self.assertEqual(frappe.db.count("Customer", {"eboekhouden_relation_code": rid}), 0)

    def test_an_unknown_code_with_auto_create_off_creates_nothing_and_falls_back_to_the_name(self):
        self._set_auto_create(0)
        rid = self._rid_3473()
        supplier = self._party_3473("Supplier", f"{self.tag_3473} Fallback BV")
        before = self._count_3473("Supplier")
        bt, _p = self._bt_3473("Supplier", rid, supplier, api_name="Never Created BV")
        self.assertEqual(frappe.db.get_value("Bank Transaction", bt, "party"), supplier)
        self.assertEqual(self._count_3473("Supplier"), before)
