"""#1520 probe/test: volunteer expense for a company with no usable Cost Center."""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.utils.cost_center_test_helpers import (
    create_isolated_test_company,
    delete_all_cost_centers,
)
from verenigingen.tests.volunteer.test_volunteer_expense_services_coverage import _ExpenseFixtureMixin


class TestExpenseBlankCostCenter1520(_ExpenseFixtureMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(first_name="CC1520", last_name="Vol")
        self.volunteer = self.create_test_volunteer(member_name=self.member.name)
        self.company = create_isolated_test_company(self, "CC1520 Co", "C15")
        self.addCleanup(frappe.delete_doc, "Company", self.company, force=True, ignore_permissions=True)
        previous = frappe.db.get_single_value("Verenigingen Settings", "company")
        frappe.db.set_single_value("Verenigingen Settings", "company", self.company)
        self.addCleanup(frappe.db.set_single_value, "Verenigingen Settings", "company", previous)
        frappe.db.set_single_value("Verenigingen Settings", "national_cost_center", None)
        self.category = self._make_expense_category(name_hint="CC1520").name
        claim_type = frappe.get_doc(
            {
                "doctype": "Expense Claim Type",
                "expense_type": self.category,
                "accounts": [{"company": self._expense_company(), "default_account": self._expense_account()}],
            }
        ).insert()
        self.factory.track_document("Expense Claim Type", claim_type.name, priority=1)
        self.chapter = self.ensure_test_chapter("CC1520Chap")
        self._add_chapter_member(self.chapter.name, self.member.name)
        frappe.db.set_value("Chapter", self.chapter.name, "cost_center", None)

    def _expense_company(self):
        return frappe.db.get_value("Account", self._expense_account(), "company")

    def _file_chapter_expense(self):
        from verenigingen.services.volunteer.expense_submission_service import (
            get_expense_submission_service,
        )

        return get_expense_submission_service(self.volunteer.name).submit_expense(
            {
                "description": "CC1520 expense",
                "amount": 5.0,
                "expense_date": frappe.utils.today(),
                "organization_type": "Chapter",
                "chapter": self.chapter.name,
                "category": self.category,
            }
        )

    def _claims_for_volunteer(self):
        return frappe.get_all("Expense Claim", filters={"custom_volunteer": self.volunteer.name}, pluck="name")

    def test_company_with_no_cost_center_refuses_clearly_and_files_no_claim(self):
        """Probe shortcuts, stated: the company's Cost Centers are deleted and Company.cost_center
        cleared directly, and ``ensure_root_cost_center`` is patched to return None (its own failure
        is the precondition; it cannot be provoked organically because it normally heals the
        company). Everything after that is the real submit_expense flow."""
        # the failed Volunteer Expenses insert is logged by secure_document_operation
        self.expectErrorLog("Secure Operation Failed")
        delete_all_cost_centers(self.company)
        frappe.db.set_value("Company", self.company, "cost_center", None)
        with patch(
            "verenigingen.e_boekhouden.utils.eboekhouden_cost_center_fix.ensure_root_cost_center",
            return_value=None,
        ):
            result = self._file_chapter_expense()

        self.assertFalse(result.success, "a claim with no Cost Center must not be filed")
        self.assertIn("Cost Center", result.error_message)
        self.assertIn(self.company, result.error_message)
        self.assertEqual(self._claims_for_volunteer(), [], "no blank-cost-center draft may be left behind")

    def test_company_with_a_cost_center_still_files_a_claim(self):
        """Control: the company keeps the Cost Centers ERPNext created for it."""
        self.assertTrue(frappe.db.exists("Cost Center", {"company": self.company, "is_group": 0}))
        result = self._file_chapter_expense()
        self.assertTrue(result.success, result.error_message)
        claim = result.data
        self.factory.track_document("Expense Claim", claim.name, priority=1)
        expected = frappe.db.get_value("Company", self.company, "cost_center")
        self.assertTrue(expected)
        self.assertEqual(claim.cost_center, expected)
        self.assertEqual([row.cost_center for row in claim.expenses], [expected])
