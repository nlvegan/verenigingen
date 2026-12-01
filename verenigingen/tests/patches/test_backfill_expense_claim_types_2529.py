"""#2529: backfill an Expense Claim Type for every pre-existing Expense Category."""

import frappe

from verenigingen.patches.v2_2.backfill_expense_claim_types_2529 import execute
from verenigingen.tests.security.test_expense_approval_limits_1651 import LimitBase


class TestBackfillExpenseClaimTypes2529(LimitBase):
    def _category(self, suffix):
        cat = frappe.new_doc("Expense Category")
        cat.category_name = f"Backfill 2529 {suffix} {self.token}"
        cat.is_active = 1
        cat.expense_account = self.expense_account
        cat.insert()
        self._track_test_document("Expense Category", cat.name, priority=0)
        return cat.name

    def _drop_type(self, name):
        frappe.db.delete("Expense Claim Type", {"name": name})
        frappe.db.delete("Expense Claim Account", {"parent": name})

    def test_backfill_creates_missing_types_idempotently_and_spares_existing(self):
        missing = self._category("missing")
        self._drop_type(missing)
        handmade = self._category("handmade")
        self._drop_type(handmade)
        ect = frappe.new_doc("Expense Claim Type")
        ect.expense_type = handmade
        ect.description = "hand made"
        ect.insert()
        self._track_test_document("Expense Claim Type", ect.name, priority=1)
        total = frappe.db.count("Expense Claim Type")

        execute()
        self.assertTrue(frappe.db.exists("Expense Claim Type", missing))
        self.assertEqual(
            frappe.db.get_value("Expense Claim Account", {"parent": missing}, "default_account"),
            self.expense_account,
        )
        self.assertEqual(frappe.db.get_value("Expense Claim Type", handmade, "description"), "hand made")
        self.assertFalse(frappe.db.exists("Expense Claim Account", {"parent": handmade}))
        after_first = frappe.db.count("Expense Claim Type")
        self.assertGreater(after_first, total)

        execute()
        self.assertEqual(frappe.db.count("Expense Claim Type"), after_first)
