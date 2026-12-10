"""
#3744: the persisted effect of SEPAMandateManager._deactivate_mandate_for_iban_change.

`check_discrepancies()` auto-fixes an IBAN mismatch through that helper. The
existing test only reads the returned dict, so removing `mandate.save()` left
it green. These tests drive the real check_discrepancies() with real Member and
SEPA Mandate rows and assert on the DB rows afterwards.
"""

import frappe
from frappe.utils import today

from verenigingen.services.payment.sepa_mandate_manager import get_sepa_mandate_manager
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.validation.iban_validator import generate_test_iban

_MANDATE_FIELDS = ["status", "is_active", "cancelled_date", "cancellation_reason"]


class TestMandateDeactivatePersisted3744(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        self.manager = get_sepa_mandate_manager()
        self.member = self.create_test_member(
            first_name="Deact",
            last_name="Persisted",
            birth_date="1981-04-04",
            email=f"deact.{frappe.generate_hash(length=8)}@example.com",
        )
        self.member_iban = "NL91ABNA0417164300"
        self.old_iban = generate_test_iban("RABO", "0123456789")

    def _set_member_iban(self, iban):
        self.member.payment_method = "SEPA Direct Debit"
        self.member.iban = iban
        self.member.bank_account_name = "Deact Persisted"
        self.member.save()

    def _active_mandate_3744(self, iban, used_for_memberships=1):
        from verenigingen.utils.secure_operations import secure_document_operation

        mandate = frappe.get_doc(
            {
                "doctype": "SEPA Mandate",
                "member": self.member.name,
                "mandate_id": f"D3744-{frappe.generate_hash(length=8)}",
                "iban": iban,
                "bic": "ABNANL2A",
                "account_holder_name": "Deact Persisted",
                "sign_date": today(),
                "status": "Active",
                "is_active": 1,
                "used_for_memberships": used_for_memberships,
                "used_for_donations": 0 if used_for_memberships else 1,
                "mandate_type": "RCUR",
                "scheme": "SEPA",
            }
        )
        result = secure_document_operation(
            operation="insert",
            doc=mandate,
            justification="Test mandate",
            required_permissions=["SEPA Mandate:create"],
        )
        if not result.success:
            raise frappe.ValidationError("; ".join(result.errors))
        return mandate

    def _row_3744(self, name):
        return frappe.db.get_value("SEPA Mandate", name, _MANDATE_FIELDS, as_dict=True)

    def test_iban_mismatch_cancels_old_mandate_in_db_and_spares_matching_one(self):
        self._set_member_iban(self.member_iban)
        old = self._active_mandate_3744(self.old_iban)
        # Two active membership mandates are refused by the doctype, so the sibling that
        # already matches the member's IBAN is a non-membership (e.g. donation) mandate.
        current = self._active_mandate_3744(self.member_iban, used_for_memberships=0)

        results = self.manager.check_discrepancies()

        fixed = [r for r in results["auto_fixed"] if r.get("member") == self.member.name]
        self.assertEqual(len(fixed), 1, results)
        # Fresh read from the DB, not the returned dict.
        row = self._row_3744(old.name)
        self.assertEqual(row.status, "Cancelled")
        self.assertEqual(row.is_active, 0)
        self.assertEqual(str(row.cancelled_date), str(today()))
        # The doctype stores the IBAN space-formatted, so quote the stored value.
        self.assertIn(frappe.db.get_value("SEPA Mandate", old.name, "iban"), row.cancellation_reason)
        # The mandate that already matches the member's IBAN must be untouched.
        kept = self._row_3744(current.name)
        self.assertEqual(kept.status, "Active")
        self.assertEqual(kept.is_active, 1)
        self.assertFalse(kept.cancelled_date)

    def test_ibans_equal_after_normalisation_touch_no_mandate(self):
        self._set_member_iban("nl91 abna 0417 1643 00")
        mandate = self._active_mandate_3744(self.member_iban)

        results = self.manager.check_discrepancies()

        mine = [
            r
            for bucket in ("auto_fixed", "iban_mismatches", "errors")
            for r in results[bucket]
            if r.get("member") == self.member.name
        ]
        self.assertEqual(mine, [])
        row = self._row_3744(mandate.name)
        self.assertEqual(row.status, "Active")
        self.assertEqual(row.is_active, 1)
        self.assertFalse(row.cancelled_date)
