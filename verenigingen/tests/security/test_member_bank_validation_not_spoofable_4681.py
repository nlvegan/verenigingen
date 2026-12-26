"""Bank-detail validation on a Member cannot be switched off by request data (#4681).

A termination's own status write is exempt from the direct-debit checks (a member with no holder
name must still be terminable). That exemption has to come from the running server flow, never
from the payload: ``frappe.get_doc(dict)`` and ``doc.update()`` put any key, underscore ones
included, on the document. Each test below sends such a key through one of the three ways a
request reaches a Member save, as a staff-role user, and the save must be refused exactly as
without the key, leaving the stored row unchanged.

Routes (a request-shaped call, not a patched one): ``frappe.client.save`` (full doc),
``frappe.client.set_value`` (dict form) and the REST PUT shape (``frappe.get_doc`` ->
``doc.update(data)`` -> ``doc.save()``).
"""

import json

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.member_ownership_probe_mixin import MemberOwnershipProbeMixin

SPOOF = {"_termination_in_progress": 1, "_termination_final_status": "Active"}
BANK_FIELDS = ["iban", "bic", "payment_method", "bank_account_name"]


class TestMemberBankValidationNotSpoofable4681(MemberOwnershipProbeMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.staff_4681 = self._staff_user("Spoof4681", role="Verenigingen Staff")

    def _sepa_member(self, holder="Stored Holder"):
        member = self.create_test_member(
            payment_method="SEPA Direct Debit", iban="NL91ABNA0417164300", bank_account_name="Stored Holder"
        )
        frappe.db.set_value("Member", member.name, "bank_account_name", holder)
        return member.name

    def _manual_member_without_bank(self):
        member = self.create_test_member(payment_method="Manual")
        frappe.db.set_value("Member", member.name, {"iban": "", "bank_account_name": "", "bic": ""})
        return member.name

    def _stored(self, name):
        return frappe.db.get_value("Member", name, BANK_FIELDS, as_dict=True)

    # ---- the three routes ------------------------------------------------------------------

    def _via_client_save(self, name, changes):
        doc = frappe.get_doc("Member", name).as_dict()
        doc.update(changes)
        return frappe.client.save(json.dumps(doc, default=str))

    def _via_client_set_value(self, name, changes):
        return frappe.client.set_value("Member", name, dict(changes))

    def _via_rest_put(self, name, changes):
        doc = frappe.get_doc("Member", name)
        doc.update(changes)
        doc.save()

    ROUTES = ("_via_client_save", "_via_client_set_value", "_via_rest_put")

    def _assert_refused_unchanged(self, route, name, changes):
        before = self._stored(name)
        with self.set_user(self.staff_4681):
            with self.assertRaises(frappe.ValidationError):  # control: refused without the key
                getattr(self, route)(name, dict(changes))
            with self.assertRaises(frappe.ValidationError):
                getattr(self, route)(name, {**changes, **SPOOF})
        self.assertEqual(self._stored(name), before, f"{route} changed the stored row")

    # ---- cases that must be refused with the key present ------------------------------------

    def test_a_blank_holder_is_refused_on_every_route(self):
        for route in self.ROUTES:
            with self.subTest(route):
                name = self._sepa_member()
                self._assert_refused_unchanged(route, name, {"bank_account_name": ""})

    def test_an_invalid_iban_is_refused_on_every_route(self):
        for route in self.ROUTES:
            with self.subTest(route):
                name = self._sepa_member()
                self._assert_refused_unchanged(route, name, {"iban": "NL00BADIBAN"})

    def test_a_changed_payment_method_is_refused_on_every_route(self):
        for route in self.ROUTES:
            with self.subTest(route):
                name = self._manual_member_without_bank()
                self._assert_refused_unchanged(route, name, {"payment_method": "SEPA Direct Debit"})

    def test_the_key_alone_does_not_pass_a_member_already_stored_invalid(self):
        """Nothing about the bank data changes: the key must not let a save of a stored blank-holder
        member through, which the same save without the key never did."""
        for route in self.ROUTES:
            with self.subTest(route):
                name = self._sepa_member(holder="")
                with self.set_user(self.staff_4681):
                    with self.assertRaises(frappe.ValidationError):
                        getattr(self, route)(name, {"notes": "unrelated edit"})
                    with self.assertRaises(frappe.ValidationError):
                        getattr(self, route)(name, {"notes": "unrelated edit", **SPOOF})

    def test_control_the_key_does_not_break_a_valid_save(self):
        """CONTROL: a valid member saves with or without the key (the key is inert, not a refusal)."""
        for route in self.ROUTES:
            with self.subTest(route):
                name = self._sepa_member()
                with self.set_user(self.staff_4681):
                    getattr(self, route)(name, {"notes": "valid edit", **SPOOF})
                self.assertEqual(frappe.db.get_value("Member", name, "notes"), "valid edit")
