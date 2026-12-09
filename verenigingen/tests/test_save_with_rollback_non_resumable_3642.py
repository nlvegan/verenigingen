"""#3642: save_with_rollback must not run compensating cancel/delete after a 1213/1205.

Fault injection: ``member.save`` (the call inside the real ``save_with_timestamp_retry``) is
patched to raise the typed error; ``save_with_rollback`` and the retry helper run for real, with
a real submitted Membership in ``rollback_docs``.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.document_save_retry import save_with_rollback

ROLLBACK_TITLE = "Document Rollback Failed"


class TestSaveWithRollbackNonResumable3642(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        role_profile = frappe.db.get_value("Role Profile", "Verenigingen Member", "name")
        if not role_profile:
            self.skipTest("shipped Role Profile 'Verenigingen Member' is missing")
        type_name = f"zz3642 Type {frappe.generate_hash(length=6)}"
        membership_type = frappe.get_doc(
            {
                "doctype": "Membership Type",
                "membership_type_name": type_name,
                "is_active": 1,
                "minimum_amount": 5.0,
                "role_profile": role_profile,
            }
        ).insert()
        self.track_doc("Membership Type", membership_type.name)
        self.member = self.create_test_member(
            first_name="Rollback", last_name="Test3642", email=f"rb3642.{frappe.generate_hash(length=6)}@example.com"
        )
        self.membership = self.create_test_membership(
            member_name=self.member.name, membership_type_name=membership_type.name
        )
        self.membership.submit()

    def _membership_docstatus(self):
        return frappe.db.get_value("Membership", self.membership.name, "docstatus")

    def _rollback_error_rows(self):
        return frappe.db.count("Error Log", {"method": ROLLBACK_TITLE})

    def _save_raising(self, error):
        """Run the real save_with_rollback with member.save raising `error`; return the cancel spy."""
        with patch.object(self.member, "save", side_effect=error), patch.object(
            self.membership, "cancel", wraps=self.membership.cancel
        ) as cancel_spy:
            with self.assertRaises(type(error)) as caught:
                save_with_rollback(self.member, rollback_docs=[self.membership], max_retries=1)
        self.assertIs(caught.exception, error)
        return cancel_spy

    def _assert_no_compensation(self, error):
        rows_before = self._rollback_error_rows()
        cancel_spy = self._save_raising(error)
        cancel_spy.assert_not_called()
        self.assertEqual(self._membership_docstatus(), 1)
        self.assertEqual(self._rollback_error_rows(), rows_before)

    def test_a_deadlock_is_reraised_without_compensating(self):
        self._assert_no_compensation(frappe.QueryDeadlockError("Deadlock found when trying to get lock"))

    def test_a_lock_wait_timeout_is_reraised_without_compensating(self):
        self._assert_no_compensation(frappe.QueryTimeoutError("Lock wait timeout exceeded"))

    def test_an_ordinary_error_still_cancels_the_membership(self):
        error = frappe.ValidationError("ordinary save failure")
        cancel_spy = self._save_raising(error)
        cancel_spy.assert_called_once()
        self.assertEqual(self._membership_docstatus(), 2)

    def test_a_failed_compensation_is_logged_with_the_cause_in_the_message(self):
        before = self._rollback_error_rows()
        self.expectErrorLog(ROLLBACK_TITLE)
        with patch.object(self.member, "save", side_effect=frappe.ValidationError("save failed")), patch.object(
            self.membership, "cancel", side_effect=ValueError("cancel-boom-3642")
        ):
            with self.assertRaises(frappe.ValidationError):
                save_with_rollback(self.member, rollback_docs=[self.membership], max_retries=1)
        self.assertEqual(self._rollback_error_rows(), before + 1)
        row = frappe.get_all(
            "Error Log", filters={"method": ROLLBACK_TITLE}, fields=["method", "error"], order_by="creation desc", limit=1
        )[0]
        self.assertIn("cancel-boom-3642", row.error)
        self.assertIn(self.membership.name, row.error)
