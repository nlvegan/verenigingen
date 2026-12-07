"""One owner for the Fiscal Year the e-Boekhouden test classes need (#3898).

Ten test classes each carried their own ``_ensure_fiscal_year`` and eight of them
looked up ANY Fiscal Year covering today (or the shared ``FY-<year>``) and appended
their test company to it. That leaks a ``Fiscal Year Company`` row into a row every
other suite shares (measured on test_site_15: ``FY-2026`` listed two e-Boekhouden test
companies it was never meant to). The repo rule is no shared-FY rows.
"""

import frappe
from frappe.utils import getdate, nowdate

from verenigingen.tests.fixtures.enhanced_test_factory import shared_fixture


@shared_fixture
def ensure_company_scoped_fiscal_year(company: str) -> str:
    """Get-or-create a Fiscal Year row covering today that is scoped to ``company``.

    Returns its name. The row is this company's own (``FY-<company>-<year>``) and no
    other Fiscal Year is ever modified. A restricted Fiscal Year is required because
    erpnext's ``get_fiscal_year`` only offers a row whose ``companies`` table is empty
    or lists the company, and erpnext's own test setup restricts the current year to
    ``_Test Company``.

    The company must be on the row BEFORE the first insert: ``validate_overlap``
    rejects a Fiscal Year overlapping an existing one unless it is company-scoped.
    That check also rejects the insert when another current Fiscal Year already lists
    ``company`` (a site polluted by the old copies); that row already makes the company
    usable, so it is returned as-is rather than appended to or fought with.
    """
    year = getdate().year
    fy_name = f"FY-{company}-{year}"
    if frappe.db.exists("Fiscal Year", fy_name):
        _list_company_on(fy_name, company)
        return fy_name

    already_covering = _current_fiscal_year_listing(company)
    if already_covering:
        return already_covering

    fy = frappe.new_doc("Fiscal Year")
    fy.year = fy_name
    fy.year_start_date = f"{year}-01-01"
    fy.year_end_date = f"{year}-12-31"
    fy.append("companies", {"company": company})
    fy.insert()
    return fy_name


def _current_fiscal_year_listing(company: str):
    return frappe.db.get_value(
        "Fiscal Year",
        {
            "year_start_date": ["<=", nowdate()],
            "year_end_date": [">=", nowdate()],
            "name": ["in", frappe.get_all("Fiscal Year Company", filters={"company": company}, pluck="parent") or [""]],
        },
        "name",
    )


def _list_company_on(fy_name: str, company: str) -> None:
    fy = frappe.get_doc("Fiscal Year", fy_name)
    if not any(row.company == company for row in fy.companies):
        fy.append("companies", {"company": company})
        fy.save()
