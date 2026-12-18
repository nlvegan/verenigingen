"""Fixtures for the e-Boekhouden controller tests that used to skip on missing site data (#4500).

Three modules carried `skipTest` guards that fired when the site happened to lack a group
account, a leaf account, a second company, a Journal Entry or the Cash/Income/cost-center
trio. They picked their company with `frappe.db.get_value("Company", {}, "name")`, i.e.
"whichever row the database returns first", so what they exercised depended on what other
suites had built earlier in the shard.

These helpers OWN what the tests need. A missing prerequisite raises (fail loudly) rather
than skipping, because a skip on a bare site is a test that silently tests nothing.
"""

import frappe
from frappe.utils import today

from verenigingen.tests.support.sepa_test_company import get_eur_test_company

_SECOND_COMPANY = "TEST 4500 Second Co"
_SECOND_COMPANY_ABBR = "T45S"


def eb4500_primary_company() -> str:
    """The company with a usable chart of accounts, owned by name (never scanned for)."""
    return get_eur_test_company()


def eb4500_second_company() -> str:
    """A second company with its own chart, for company-mismatch controls."""
    if not frappe.db.exists("Company", _SECOND_COMPANY):
        _create_eb4500_second_company()
    return _SECOND_COMPANY


def _create_eb4500_second_company() -> None:
    """Build the second company and its ~90 accounts as shared master data.

    Built under `suspend_insert_capture` because the captured-insert drain would
    otherwise claim the rows for whichever test built them first and delete them under
    every later class. The commit mirrors `get_eur_test_company`: the build must outlive
    the first test's per-test rollback. It sits in a `_create_*` helper, the shape the
    order-dependence scanner recognises as a fixture builder (COMMIT_EXEMPT).
    """
    from verenigingen.tests.fixtures.enhanced_test_factory import suspend_insert_capture

    with suspend_insert_capture():
        company = frappe.new_doc("Company")
        company.company_name = _SECOND_COMPANY
        company.abbr = _SECOND_COMPANY_ABBR
        company.default_currency = "EUR"
        company.country = "Netherlands"
        company.insert(ignore_permissions=True)
        frappe.db.commit()


def eb4500_group_account(company: str) -> str:
    """A group Account of ``company`` to parent new test accounts under."""
    name = frappe.db.get_value(
        "Account", {"company": company, "is_group": 1, "root_type": "Asset"}, "name", order_by="name asc"
    )
    if not name:
        raise AssertionError(f"{company} has no group Asset account; its chart of accounts is broken")
    return name


def eb4500_leaf_account(company: str, **filters) -> str:
    """A non-group Account of ``company`` (optionally narrowed by ``filters``)."""
    name = frappe.db.get_value(
        "Account", {"company": company, "is_group": 0, **filters}, "name", order_by="name asc"
    )
    if not name:
        raise AssertionError(f"{company} has no leaf account matching {filters or 'anything'}")
    return name


def eb4500_make_draft_journal_entry(company: str, mutation_nr: str):
    """A real DRAFT Journal Entry of ``company`` stamped with ``eboekhouden_mutation_nr``.

    Cash (debit) against an Income account (credit) avoids the party requirement that
    Receivable/Payable accounts impose. Kept a DRAFT: submitting needs a Fiscal Year for
    the company, which this fixture does not depend on.
    """
    cost_center = frappe.db.get_value(
        "Cost Center", {"company": company, "is_group": 0}, "name", order_by="name asc"
    )
    if not cost_center:
        raise AssertionError(f"{company} has no leaf Cost Center")
    cash = eb4500_leaf_account(company, account_type="Cash")
    income = eb4500_leaf_account(company, root_type="Income")

    je = frappe.new_doc("Journal Entry")
    je.company = company
    je.posting_date = today()
    je.voucher_type = "Journal Entry"
    je.append("accounts", {"account": cash, "debit_in_account_currency": 10, "cost_center": cost_center})
    je.append("accounts", {"account": income, "credit_in_account_currency": 10, "cost_center": cost_center})
    je.insert()
    frappe.db.set_value("Journal Entry", je.name, "eboekhouden_mutation_nr", str(mutation_nr))
    return je
