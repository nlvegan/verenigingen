"""#3898: e-Boekhouden test classes must not attach their test company to a SHARED Fiscal Year.

Ten copies of ``_ensure_fiscal_year`` used to look up ANY Fiscal Year covering today
(or the shared ``FY-<year>``) and append the test company to it. The repo rule is
"no shared-FY rows". Every caller now calls ``ensure_company_scoped_fiscal_year``
directly and the copies are gone.

Two properties are tested:

* every caller module reaches the helper and none of them still carries code that
  appends a company to a Fiscal Year (source-level, on the call sites: driving ten real
  ``setUpClass`` bodies would cost a company build each);
* the helper itself leaves every pre-existing Fiscal Year alone and is idempotent.
"""

import ast
import os

import frappe
from frappe.utils import nowdate

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

_HERE = os.path.dirname(__file__)
_HELPER = "ensure_company_scoped_fiscal_year"
# module -> the name its call site must pass as the company
_CALLERS = {
    "test_rest_invoice_creation": "COMPANY",
    "test_rest_orchestration_dispatch": "COMPANY",
    "test_rest_orchestration_start": "COMPANY",
    "test_rest_orchestration_batch": "COMPANY",
    "test_rest_journal_entry_creation": "COMPANY",
    "test_payment_processor_sweep": "COMPANY",
    "test_rest_party_dispatch": "COMPANY",
    "test_opening_balance_import": "FORCE_COMPANY",
    "test_migration_single_mutation_dispatch": "COMPANY",
    "test_e_boekhouden_migration_integration": "company_name",
}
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


def _parse(module_name):
    with open(os.path.join(_HERE, module_name + ".py")) as handle:
        return ast.parse(handle.read())


def _helper_call_args(tree):
    return [
        ast.unparse(node.args[0])
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == _HELPER
        and node.args
    ]


def _fiscal_year_company_appends(tree):
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "append"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "companies"
    ]


class TestEBoekhoudenFiscalYearFixture3898(EnhancedTestCase):
    def test_every_caller_uses_the_scoped_helper_and_none_appends_to_a_fiscal_year(self):
        # Control: the AST helpers see what they claim to. The scoped helper's own
        # module appends to "companies" (on its own new row), so the scan finds it there.
        helper_source = ast.parse(
            open(os.path.join(_HERE, "..", "support", "eboekhouden_fiscal_year.py")).read()
        )
        self.assertTrue(_fiscal_year_company_appends(helper_source))
        for module_name, company_arg in _CALLERS.items():
            with self.subTest(module=module_name):
                tree = _parse(module_name)
                self.assertIn(
                    company_arg,
                    _helper_call_args(tree),
                    f"{module_name} never calls {_HELPER}({company_arg})",
                )
                self.assertEqual(
                    _fiscal_year_company_appends(tree),
                    [],
                    f"{module_name} still appends a company to a Fiscal Year itself",
                )
                self.assertNotIn(
                    "_ensure_fiscal_year",
                    [n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)],
                    f"{module_name} still defines its own _ensure_fiscal_year copy",
                )

    def test_helper_leaves_shared_fiscal_years_alone_and_is_idempotent(self):
        from verenigingen.tests.support.eboekhouden_fiscal_year import (
            ensure_company_scoped_fiscal_year,
        )

        self._make_company()
        self._ensure_a_preexisting_current_fiscal_year()
        before = _current_fiscal_years()

        first = ensure_company_scoped_fiscal_year(_TEST_COMPANY)
        second = ensure_company_scoped_fiscal_year(_TEST_COMPANY)

        self.assertEqual(first, second)
        self.assertNotIn(first, before)
        after = _current_fiscal_years()
        for name, companies in before.items():
            self.assertEqual(
                after.get(name),
                companies,
                f"pre-existing Fiscal Year {name} changed its companies",
            )
        self.assertEqual(after[first], [_TEST_COMPANY])

    def _make_company(self):
        # Built here, not in setUpClass: nothing in this module may commit, and a Company
        # (~94 Accounts) is rolled back with the test.
        company = frappe.new_doc("Company")
        company.company_name = _TEST_COMPANY
        company.abbr = "T3898"
        company.default_currency = "EUR"
        company.country = "Netherlands"
        company.insert(ignore_permissions=True)

    def _ensure_a_preexisting_current_fiscal_year(self):
        """The harm needs a Fiscal Year that is not ours; make sure one exists."""
        if _current_fiscal_years():
            return
        year = int(nowdate()[:4])
        fy = frappe.new_doc("Fiscal Year")
        fy.year = f"T3898-SHARED-{year}"
        fy.year_start_date = f"{year}-01-01"
        fy.year_end_date = f"{year}-12-31"
        fy.insert(ignore_permissions=True)
