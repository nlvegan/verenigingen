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
        with self.assertRaises(frappe.ValidationError):
            create_member_optimized(**data)
        self.assertFalse(frappe.db.exists("Member", {"email": data["email"]}))

    def test_valid_unspaced_iban_is_stored_formatted_with_bic_and_history(self):
        name = create_member_optimized(**self._member_data_4227(iban=VALID_UNSPACED))
        self.track_doc("Member", name)
        member = frappe.get_doc("Member", name)
        self.assertEqual(member.iban, VALID_SPACED)
        self.assertEqual(member.bic, "ABNANL2A")
        self.assertEqual(
            [(r.iban, r.is_active) for r in member.iban_history], [(VALID_SPACED, 1)]
        )

    def test_member_without_iban_is_still_created(self):
        name = create_member_optimized(**self._member_data_4227())
        self.track_doc("Member", name)
        member = frappe.get_doc("Member", name)
        self.assertFalse(member.iban)
        self.assertEqual(len(member.iban_history), 0)
