"""
#4543: the E-Boekhouden mapper and the ledger-mapping log scraper used to name one
organisation's company ("Ned Ver Vegan") in code. They now resolve the company from
E-Boekhouden Settings.default_company (the source every other E-Boekhouden service
reads), and an explicit company still wins.

Run with:
    bench --site test_site_14 run-tests --app verenigingen \
        --module verenigingen.tests.e_boekhouden.test_company_not_hardcoded_4543
"""

import frappe

from verenigingen.e_boekhouden.utils.eboekhouden_ledger_mapping import quick_create_mapping_from_logs
from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import (
    _resolve_journal_row_account,
    create_invoice_line_for_tegenrekening as rest_create_invoice_line_for_tegenrekening,
)
from verenigingen.e_boekhouden.utils.smart_tegenrekening_mapper import (
    SmartTegenrekeningMapper,
    create_invoice_line_for_tegenrekening,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase, shared_fixture
from verenigingen.tests.support.eboekhouden_test_accounts import (
    get_second_eur_test_company,
    pin_eboekhouden_default_company,
)
from verenigingen.tests.support.sepa_test_company import get_eur_test_company

LEDGER_CODE = "86543"
HARDCODED_NAME = "Ned Ver Vegan"


class TestCompanyFromSettings4543(EnhancedTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = get_eur_test_company()
        cls.other_company = get_second_eur_test_company()

    @shared_fixture
    def _ensure_group_4543(self, name):
        """@shared_fixture: site-wide master data."""
        if not frappe.db.exists("Item Group", name):
            parent = frappe.db.get_value("Item Group", {"is_group": 1}, "name")
            frappe.get_doc(
                {"doctype": "Item Group", "item_group_name": name, "parent_item_group": parent}
            ).insert()

    def _point_settings_at(self, company):
        # The scraper tests commit (and so commit the pin).
        pin_eboekhouden_default_company(self, company, commits=True)

    def _income_leaf_4543(self, company):
        return frappe.db.get_value(
            "Account",
            {"company": company, "root_type": "Income", "is_group": 0},
            "name",
            order_by="name asc",
        )

    def _seed_ledger_code_on_both_companies(self):
        """Same ledger code on two companies, so a lookup that picks the wrong
        company returns a real (foreign) account rather than nothing."""
        own = self._income_leaf_4543(self.company)
        foreign = self._income_leaf_4543(self.other_company)
        self.assertTrue(own and foreign and own != foreign)
        for acct in (own, foreign):
            frappe.db.set_value("Account", acct, "eboekhouden_grootboek_nummer", LEDGER_CODE)
        self._ensure_group_4543("Revenue Items")
        if not frappe.db.exists("Item", f"EB-{LEDGER_CODE}"):
            item = frappe.new_doc("Item")
            item.item_code = f"EB-{LEDGER_CODE}"
            item.item_name = "EB 4543 item"
            item.item_group = "Revenue Items"
            item.stock_uom = "Nos"
            item.is_stock_item = 0
            item.insert()
        return own, foreign

    def test_module_helper_resolves_company_from_settings(self):
        own, _foreign = self._seed_ledger_code_on_both_companies()
        self._point_settings_at(self.company)

        line = create_invoice_line_for_tegenrekening(LEDGER_CODE, 10.0, "x", "sales")

        self.assertEqual(line["income_account"], own)

    def test_mapper_default_company_is_the_configured_one(self):
        self._point_settings_at(self.other_company)
        self.assertEqual(SmartTegenrekeningMapper().company, self.other_company)
        self.assertNotEqual(self.other_company, HARDCODED_NAME)

    def test_explicit_company_wins_over_settings(self):
        """Control: a company-explicit call is unchanged by the settings value."""
        own, foreign = self._seed_ledger_code_on_both_companies()
        self._point_settings_at(self.other_company)

        line = create_invoice_line_for_tegenrekening(
            LEDGER_CODE, 10.0, "x", "sales", company=self.company
        )

        self.assertEqual(line["income_account"], own)
        self.assertNotEqual(line["income_account"], foreign)
        self.assertEqual(SmartTegenrekeningMapper(company=self.company).company, self.company)

    def test_unconfigured_company_raises_instead_of_guessing(self):
        self._point_settings_at("")
        with self.assertRaises(frappe.ValidationError):
            SmartTegenrekeningMapper()

    def _insert_error_log_4543(self, ledger_id, company):
        self.expectErrorLog("not found in company")
        doc = frappe.new_doc("Error Log")
        doc.method = "Account code error"
        doc.error = f"Account code {ledger_id} not found in company {company}"
        doc.insert(ignore_permissions=True)

    def test_log_scraper_uses_configured_company_and_ignores_other_companies(self):
        mine, foreign = "7543001", "7543002"
        for lid in (mine, foreign):
            self.assertFalse(frappe.db.exists("E-Boekhouden Ledger Mapping", {"ledger_id": lid}))
        self._point_settings_at(self.company)
        self._insert_error_log_4543(mine, self.company)
        self._insert_error_log_4543(foreign, self.other_company)

        result = quick_create_mapping_from_logs()

        self.assertTrue(result["success"], result)
        self.assertTrue(frappe.db.exists("E-Boekhouden Ledger Mapping", {"ledger_id": mine}))
        self.assertFalse(frappe.db.exists("E-Boekhouden Ledger Mapping", {"ledger_id": foreign}))

    def test_log_scraper_company_name_wildcards_are_literal(self):
        """Control: "_" in the configured name must not match any character."""
        mine, lookalike = "7543003", "7543004"
        for lid in (mine, lookalike):
            self.assertFalse(frappe.db.exists("E-Boekhouden Ledger Mapping", {"ledger_id": lid}))
        self._point_settings_at("My_Co 4543")
        self._insert_error_log_4543(mine, "My_Co 4543")
        self._insert_error_log_4543(lookalike, "MyXCo 4543")

        result = quick_create_mapping_from_logs()

        self.assertTrue(result["success"], result)
        self.assertTrue(frappe.db.exists("E-Boekhouden Ledger Mapping", {"ledger_id": mine}))
        self.assertFalse(frappe.db.exists("E-Boekhouden Ledger Mapping", {"ledger_id": lookalike}))

    def test_rest_migration_entry_point_passes_explicit_company_through(self):
        """The live caller's entry point: an explicit company wins over the settings."""
        own, foreign = self._seed_ledger_code_on_both_companies()
        self._point_settings_at(self.other_company)

        line = rest_create_invoice_line_for_tegenrekening(
            LEDGER_CODE, 10.0, "x", "sales", company=self.company
        )

        self.assertEqual(line["income_account"], own)
        self.assertNotEqual(line["income_account"], foreign)

    def test_journal_row_fallback_uses_the_passed_company_not_the_settings(self):
        """The live caller: _resolve_journal_row_account falls back to the tegenrekening
        mapper for a ledger whose mapping row has no account. The company it was given
        (A) must scope that lookup while the settings point at B; the code exists on both."""
        own, foreign = self._seed_ledger_code_on_both_companies()
        ledger_id = "7543900"
        self.assertFalse(frappe.db.exists("E-Boekhouden Ledger Mapping", {"ledger_id": ledger_id}))
        mapping = frappe.new_doc("E-Boekhouden Ledger Mapping")
        mapping.ledger_id = ledger_id
        mapping.ledger_code = LEDGER_CODE
        mapping.ledger_name = "4543 fallback"
        mapping.insert()
        self._point_settings_at(self.other_company)

        account = _resolve_journal_row_account(
            ledger_id, 10.0, "d", {"ID": "4543"}, self.company, []
        )

        self.assertEqual(account, own)
        self.assertNotEqual(account, foreign)
