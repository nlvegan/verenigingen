"""#3920: setup_sepa_direct_debit cancels the member's Active membership mandate BEFORE
inserting the replacement (deliberate, #584). The endpoint swallows any exception into a
``{"success": False}`` dict, which Frappe commits, so a failed insert used to leave the
member with a Cancelled mandate and no replacement.

Real Member (linked to a portal User), real SEPA Mandate rows, the real whitelisted
endpoint. The fault is injected BELOW the endpoint's swallowing ``except Exception``, in
the SEPA Mandate controller (``after_insert`` raises, so the row is already inserted when the
failure hits and the rollback has a real new row to undo): README rule 17. The deadlock test
patches the same hook to raise QueryDeadlockError (a real 1213 needs two connections).
"""

from unittest.mock import patch

import frappe

from verenigingen.api.member import sepa_api
from verenigingen.services.payment import sepa_mandate_consent as consent_module
from verenigingen.services.payment.sepa_mandate_consent import hash_consent_text
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.portal_self_service_mixin import PortalSelfServiceTestMixin
from verenigingen.utils.validation.iban_validator import generate_test_iban
from verenigingen.verenigingen_payments.doctype.sepa_mandate.sepa_mandate import SEPAMandate


class TestSetupSepaDirectDebitAtomic(PortalSelfServiceTestMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(birth_date="1990-01-01")
        self.user = self._link_member_to_user(self.member)
        self.old = frappe.get_doc(
            {
                "doctype": "SEPA Mandate",
                "member": self.member.name,
                "account_holder_name": "Old Holder",
                "iban": generate_test_iban("TEST", "1111111111"),
                "sign_date": frappe.utils.today(),
                "status": "Active",
                "is_active": 1,
                "mandate_type": "RCUR",
                "used_for_memberships": 1,
            }
        ).insert()

    def _status_3920(self, name):
        return frappe.db.get_value("SEPA Mandate", name, "status")

    def _call_endpoint_3920(self, iban=None):
        text = consent_module.get_mandate_consent_text()
        with self._as_user(self.user.name):
            return sepa_api.setup_sepa_direct_debit(
                iban=iban or generate_test_iban("TEST", "2222222222"),
                account_holder_name="New Holder",
                consent=1,
                consent_text_hash=hash_consent_text(text),
            )

    def _member_bank_state_3920(self):
        values = frappe.db.get_value(
            "Member", self.member.name, ["iban", "bic", "bank_account_name", "payment_method"], as_dict=True
        )
        history = frappe.db.count("Member IBAN History", {"parent": self.member.name})
        return dict(values), history

    def _active_rows_3920(self):
        return frappe.get_all(
            "SEPA Mandate", filters={"member": self.member.name, "status": "Active"}, pluck="name"
        )

    def test_failed_new_mandate_insert_leaves_the_old_mandate_active(self):
        self.expectErrorLog("SEPA Setup Error")
        before = self._member_bank_state_3920()
        error = frappe.ValidationError("injected: new mandate rejected")
        with patch.object(SEPAMandate, "after_insert", side_effect=error):
            result = self._call_endpoint_3920()
        self.assertFalse(result.get("success"), msg=result)
        self.assertEqual(self._status_3920(self.old.name), "Active")
        self.assertEqual(self._active_rows_3920(), [self.old.name])
        self.assertEqual(frappe.db.count("SEPA Mandate", {"member": self.member.name}), 1)
        # The member's bank fields and IBAN history must not move ahead of the mandate:
        # create_subscription reads member.iban as the Mollie consumerAccount.
        self.assertEqual(self._member_bank_state_3920(), before)

    def test_same_iban_early_return_still_saves_the_new_account_holder_name(self):
        result = self._call_endpoint_3920(iban=self.old.iban)
        self.assertTrue(result.get("success"), msg=result)
        self.assertEqual(result["mandate_id"], self.old.mandate_id)
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "bank_account_name"), "New Holder")
        self.assertEqual(self._status_3920(self.old.name), "Active")

    def test_successful_setup_still_supersedes_the_old_mandate(self):
        result = self._call_endpoint_3920()
        self.assertTrue(result.get("success"), msg=result)
        self.assertEqual(self._status_3920(self.old.name), "Cancelled")
        self.assertEqual(self._active_rows_3920(), [result["mandate_name"]])

    def test_a_deadlock_during_the_insert_propagates_and_is_not_swallowed(self):
        err = frappe.QueryDeadlockError("Deadlock found when trying to get lock")
        with patch.object(SEPAMandate, "after_insert", side_effect=err):
            with self.assertRaises(frappe.QueryDeadlockError):
                self._call_endpoint_3920()
