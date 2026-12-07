"""#3898: e-Boekhouden test classes must not attach their test company to a SHARED Fiscal Year.

Ten copies of ``_ensure_fiscal_year`` used to look up ANY Fiscal Year covering today
(or the shared ``FY-<year>``) and append the test company to it. The repo rule is
"no shared-FY rows"; one copy (``test_migration_single_mutation_dispatch``) already
scoped its own row and said why. All copies now delegate to
``ensure_company_scoped_fiscal_year``.

The tests drive the REAL per-module ``_ensure_fiscal_year`` methods (nothing is
injected except pointing each module's company constant at a company that exists), and
assert on the Fiscal Year rows, not on the helper's return value.
"""

import importlib
from unittest.mock import patch

import frappe
from frappe.utils import getdate, nowdate

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

_PKG = "verenigingen.tests.e_boekhouden."
# (module, class, [module constants naming the company]); class methods take no args.
_CLASSMETHOD_COPIES = [
    ("test_rest_invoice_creation", "_InvoiceClusterBase", ["COMPANY"]),
    ("test_rest_orchestration_dispatch", "_CoordClusterBase", ["COMPANY"]),
    ("test_rest_orchestration_start", "_StartImportBase", ["COMPANY"]),
    ("test_rest_orchestration_batch", "_BatchClusterBase", ["COMPANY"]),
    ("test_rest_journal_entry_creation", "_JournalClusterBase", ["COMPANY"]),
    ("test_payment_processor_sweep", "_PayProcBase", ["COMPANY"]),
    ("test_rest_party_dispatch", "_PartyClusterBase", ["COMPANY"]),
    ("test_opening_balance_import", "TestOpeningBalanceForceReimport", ["FORCE_COMPANY"]),
    # Control: already scoped before #3898, so it must pass on develop too.
    ("test_migration_single_mutation_dispatch", "_DispatchBase", ["COMPANY"]),
]
# Instance methods taking the company name.
_INSTANCE_COPIES = [
    ("test_e_boekhouden_migration_integration", "TestPaymentProcessingIntegration"),
    ("test_e_boekhouden_migration_integration", "TestMigrationPipelineIntegration"),
]
_TEST_COMPANY = "TEST-3898-FY-Company"


def _current_fiscal_years():
    """{name: sorted company list} for every Fiscal Year row covering today."""
    names = frappe.get_all(
        "Fiscal Year",
        filters={"year_start_date": ["<=", nowdate()], "year_end_date": [">=", nowdate()]},
        pluck="name",
    )
    return {
        n: sorted(frappe.get_all("Fiscal Year Company", filters={"parent": n}, pluck="company"))
        for n in names
    }


class TestEBoekhoudenFiscalYearFixture3898(EnhancedTestCase):
    def _make_company(self):
        company = frappe.new_doc("Company")
        company.company_name = _TEST_COMPANY
        company.abbr = "T3898"
        company.default_currency = "EUR"
        company.country = "Netherlands"
        company.insert(ignore_permissions=True)

    def setUp(self):
        super().setUp()
        # One test method (three phases) on purpose: a Company brings ~94 Accounts (minutes per build) and
        # nothing here may commit, so the class cannot share one across methods.
        if not frappe.db.exists("Company", _TEST_COMPANY):
            self._make_company()
        self._ensure_a_preexisting_current_fiscal_year()

    def _ensure_a_preexisting_current_fiscal_year(self):
        """The harm needs a Fiscal Year that is not ours; make sure one exists."""
        if _current_fiscal_years():
            return
        year = getdate().year
        fy = frappe.new_doc("Fiscal Year")
        fy.year = f"T3898-SHARED-{year}"
        fy.year_start_date = f"{year}-01-01"
        fy.year_end_date = f"{year}-12-31"
        fy.insert(ignore_permissions=True)

    def _assert_no_preexisting_fy_gained_company(self, before, label):
        after = _current_fiscal_years()
        for name, companies in before.items():
            self.assertEqual(
                after.get(name),
                companies,
                f"{label}: pre-existing Fiscal Year {name} changed its companies "
                f"({companies} -> {after.get(name)}); the test company was attached to a "
                f"shared row",
            )
        # The copy must still have produced a usable, company-scoped row for itself.
        mine = [n for n, c in after.items() if _TEST_COMPANY in c and n not in before]
        self.assertTrue(mine, f"{label}: no Fiscal Year scoped to the test company exists")

    def test_every_copy_leaves_shared_fiscal_years_alone(self):
        self._check_classmethod_copies()
        self._check_instance_copies()
        self._check_helper_is_idempotent()

    def _check_classmethod_copies(self):
        for module_name, class_name, constants in _CLASSMETHOD_COPIES:
            with self.subTest(module=module_name):
                module = importlib.import_module(_PKG + module_name)
                cls = getattr(module, class_name)
                before = self._fresh_state()
                patches = [patch.object(module, c, _TEST_COMPANY) for c in constants]
                for p in patches:
                    p.start()
                try:
                    cls._ensure_fiscal_year()
                    self._assert_no_preexisting_fy_gained_company(before, module_name)
                finally:
                    for p in patches:
                        p.stop()
                    frappe.db.rollback(save_point="t3898")

    def _check_instance_copies(self):
        for module_name, class_name in _INSTANCE_COPIES:
            with self.subTest(module=module_name, cls=class_name):
                module = importlib.import_module(_PKG + module_name)
                cls = getattr(module, class_name)
                before = self._fresh_state()
                try:
                    cls._ensure_fiscal_year(object.__new__(cls), _TEST_COMPANY)
                    self._assert_no_preexisting_fy_gained_company(before, class_name)
                finally:
                    frappe.db.rollback(save_point="t3898")

    def _check_helper_is_idempotent(self):
        from verenigingen.tests.support.eboekhouden_fiscal_year import (
            ensure_company_scoped_fiscal_year,
        )

        before = _current_fiscal_years()
        first = ensure_company_scoped_fiscal_year(_TEST_COMPANY)
        second = ensure_company_scoped_fiscal_year(_TEST_COMPANY)
        self.assertEqual(first, second)
        self.assertEqual(
            frappe.get_all("Fiscal Year Company", filters={"parent": first}, pluck="company"),
            [_TEST_COMPANY],
        )
        self.assertNotIn(first, before)

    def _fresh_state(self):
        """Snapshot, then savepoint so each copy starts from the same rows."""
        frappe.db.savepoint("t3898")
        return _current_fiscal_years()
