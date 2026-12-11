"""create_member_optimized validates and formats the IBAN like the normal save path (#4227).

The whitelisted ``create_member_optimized`` sets ``ignore_validate``, which skipped
``PaymentMixin.validate_bank_details``. Everything runs through the module-level
whitelisted function, the same entry point a client uses.
"""

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.member_performance_optimizer import create_member_optimized

VALID_UNSPACED = "NL91ABNA0417164300"
VALID_SPACED = "NL91 ABNA 0417 1643 00"
BAD_CHECKSUM = "NL91ABNA0417164301"


class TestOptimizerIbanValidation4227(VereningingenTestCase):
    def _member_data_4227(self, **fields):
        suffix = frappe.generate_hash(length=8)
        data = {
            "first_name": "Opt",
            "last_name": "Iban" + suffix[:5],
            "birth_date": "1985-01-01",
            "email": f"t4227-{suffix}@test-4227.local",
            "bank_account_name": "Opt Holder",
        }
        data.update(fields)
        return data

    def _normal_path_error(self, iban):
        """The message the normal Member save path gives for this IBAN."""
        doc = frappe.get_doc({"doctype": "Member", **self._member_data_4227(iban=iban)})
        with self.assertRaises(frappe.ValidationError) as ctx:
            doc.insert()
        return str(ctx.exception)

    def test_invalid_iban_is_refused_with_the_normal_path_message(self):
        self.expectErrorLog("Optimized member creation failed")
        data = self._member_data_4227(iban=BAD_CHECKSUM)
        expected = self._normal_path_error(BAD_CHECKSUM)
        with self.assertRaises(frappe.ValidationError) as ctx:
            create_member_optimized(**data)
        self.assertEqual(str(ctx.exception), expected)
        self.assertFalse(frappe.db.exists("Member", {"email": data["email"]}))

    def test_malformed_iban_is_refused(self):
        self.expectErrorLog("Optimized member creation failed")
        data = self._member_data_4227(iban="not-an-iban")
        expected = self._normal_path_error("not-an-iban")
        with self.assertRaises(frappe.ValidationError) as ctx:
            create_member_optimized(**data)
        self.assertEqual(str(ctx.exception), expected)
        self.assertFalse(frappe.db.exists("Member", {"email": data["email"]}))

    def test_valid_unspaced_iban_is_stored_formatted_with_bic_and_history(self):
        name = create_member_optimized(**self._member_data_4227(iban=VALID_UNSPACED))
        self.track_doc("Member", name)
        member = frappe.get_doc("Member", name)
        self.assertEqual(member.iban, VALID_SPACED)
        self.assertEqual(member.bic, "ABNANL2A")
        self.assertEqual(
            [(r.iban, r.bic, r.is_active) for r in member.iban_history], [(VALID_SPACED, "ABNANL2A", 1)]
        )

    def test_member_without_iban_is_still_created(self):
        name = create_member_optimized(**self._member_data_4227())
        self.track_doc("Member", name)
        member = frappe.get_doc("Member", name)
        self.assertFalse(member.iban)
        self.assertEqual(len(member.iban_history), 0)

    def _assert_sepa_refused_like_normal_path(self, **fields):
        self.expectErrorLog("Optimized member creation failed")
        data = self._member_data_4227(payment_method="SEPA Direct Debit", **fields)
        doc = frappe.get_doc({"doctype": "Member", **data})
        with self.assertRaises(frappe.ValidationError) as normal:
            doc.insert()
        with self.assertRaises(frappe.ValidationError) as optimized:
            create_member_optimized(**data)
        self.assertEqual(str(optimized.exception), str(normal.exception))
        self.assertFalse(frappe.db.exists("Member", {"email": data["email"]}))

    def test_sepa_direct_debit_without_iban_is_refused(self):
        self._assert_sepa_refused_like_normal_path()

    def test_sepa_direct_debit_without_holder_is_refused(self):
        self._assert_sepa_refused_like_normal_path(iban=VALID_UNSPACED, bank_account_name="")

    def test_active_mandate_refuses_the_same_iban_compact_or_lowercase(self):
        """The duplicate-mandate pre-check must not be bypassed by spacing or case."""
        self.expectErrorLog("Optimized member creation failed")
        mandate = self.create_test_sepa_mandate(iban=VALID_SPACED, status="Active")
        stored = frappe.db.get_value("SEPA Mandate", mandate.name, ["iban", "status"], as_dict=True)
        self.assertEqual((stored.iban, stored.status), (VALID_SPACED, "Active"))  # a real spaced row
        for variant in (VALID_UNSPACED, VALID_UNSPACED.lower(), VALID_SPACED.lower()):
            data = self._member_data_4227(iban=variant)
            with self.assertRaisesRegex(frappe.ValidationError, "IBAN already has active mandate"):
                create_member_optimized(**data)
            self.assertFalse(frappe.db.exists("Member", {"email": data["email"]}), variant)
