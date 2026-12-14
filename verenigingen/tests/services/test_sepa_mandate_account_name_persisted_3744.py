"""
#3744 (sibling): the persisted effect of SEPAMandateManager._update_mandate_account_name.

`check_discrepancies()` auto-fixes a punctuation-only account-name difference through
that helper, which does a bare `mandate.save()`. These tests drive the real
check_discrepancies() with real Member and SEPA Mandate rows and assert on the DB row
afterwards, not on the returned dict.

Auto-fix needs BOTH `_names_significantly_different` (not equal, not a substring, and
word overlap <= 50%) AND `_names_slightly_different` (equal once punctuation, case and
spacing are stripped). "OBrien" vs "O'Brien" is such a pair: single words with no
overlap and no substring relation, yet identical once the apostrophe is stripped.
(A hyphenated pair like "Jansen-de Vries" is NOT: stripping the hyphen yields "jansende".)
"""

import frappe
from frappe.utils import today

from verenigingen.services.payment.sepa_mandate_manager import get_sepa_mandate_manager
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestMandateAccountNamePersisted3744(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        self.manager = get_sepa_mandate_manager()
        self.member = self.create_test_member(
            first_name="Name",
            last_name="Persisted",
            birth_date="1982-05-05",
            email=f"name.{frappe.generate_hash(length=8)}@example.com",
        )
        self.member_iban = "NL91ABNA0417164300"

    def _set_member_bank_name(self, name):
        self.member.payment_method = "SEPA Direct Debit"
        self.member.iban = self.member_iban
        self.member.bank_account_name = name
        self.member.save()

    def _active_mandate(self, account_holder_name, used_for_memberships=1):
        from verenigingen.utils.secure_operations import secure_document_operation

        mandate = frappe.get_doc(
            {
                "doctype": "SEPA Mandate",
                "member": self.member.name,
                "mandate_id": f"N3744-{frappe.generate_hash(length=8)}",
                "iban": self.member_iban,
                "bic": "ABNANL2A",
                "account_holder_name": account_holder_name,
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

    def _stored_name(self, mandate):
        return frappe.db.get_value("SEPA Mandate", mandate.name, "account_holder_name")

    def _mine(self, results, *buckets):
        return [r for b in buckets for r in results[b] if r.get("member") == self.member.name]

    def test_punctuation_only_name_difference_is_written_to_the_db(self):
        self._set_member_bank_name("O'Brien")
        target = self._active_mandate("OBrien")
        # Sibling non-membership mandate that already carries the member's name: untouched.
        sibling = self._active_mandate("O'Brien", used_for_memberships=0)
        modified_before = frappe.db.get_value("SEPA Mandate", sibling.name, "modified")

        results = self.manager.check_discrepancies()

        fixed = self._mine(results, "auto_fixed")
        self.assertEqual([f["action"] for f in fixed], ["updated_account_name"], results)
        # Fresh DB read, not the returned dict.
        self.assertEqual(self._stored_name(target), "O'Brien")
        self.assertEqual(self._stored_name(sibling), "O'Brien")
        self.assertEqual(frappe.db.get_value("SEPA Mandate", sibling.name, "modified"), modified_before)
        # Only the name moved: status and IBAN are untouched.
        row = frappe.db.get_value("SEPA Mandate", target.name, ["status", "is_active"], as_dict=True)
        self.assertEqual((row.status, row.is_active), ("Active", 1))

    def test_case_only_difference_needs_no_fix_and_writes_nothing(self):
        self._set_member_bank_name("jansen de vries")
        mandate = self._active_mandate("Jansen de Vries")

        results = self.manager.check_discrepancies()

        self.assertEqual(self._mine(results, "auto_fixed", "name_mismatches", "errors"), [])
        self.assertEqual(self._stored_name(mandate), "Jansen de Vries")

    def test_genuinely_different_name_is_reported_not_overwritten(self):
        self._set_member_bank_name("Pieter Bakker")
        mandate = self._active_mandate("Jansen de Vries")

        results = self.manager.check_discrepancies()

        self.assertEqual(self._mine(results, "auto_fixed"), [])
        self.assertEqual(len(self._mine(results, "name_mismatches")), 1, results)
        self.assertEqual(self._stored_name(mandate), "Jansen de Vries")
