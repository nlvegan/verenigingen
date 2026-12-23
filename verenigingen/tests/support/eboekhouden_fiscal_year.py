"""One owner for the Fiscal Year the e-Boekhouden test classes need (#3898).

Ten test classes each carried their own ``_ensure_fiscal_year`` and eight of them
looked up ANY Fiscal Year covering today (or the shared ``FY-<year>``) and appended
their test company to it. That leaks a ``Fiscal Year Company`` row into a row every
other suite shares (measured on test_site_15: ``FY-2026`` listed two e-Boekhouden test
companies it was never meant to). The repo rule is no shared-FY rows.
"""

import frappe
from frappe.utils import getdate

from verenigingen.tests.fixtures.enhanced_test_factory import shared_fixture


@shared_fixture
def ensure_company_scoped_fiscal_year(company: str) -> str:
    """Get-or-create a Fiscal Year row covering today that is scoped to ``company``.

    Returns its name. The row is this company's own (``FY-<company>-<year>``) and no
    other Fiscal Year is ever modified. A restricted Fiscal Year is required because
    erpnext's ``get_fiscal_year`` only offers a row whose ``companies`` table is empty
    or lists the company, and erpnext's own test setup restricts the current year to (inherited claim, unverified)
    ``_Test Company``.

    The company must be on the row BEFORE the first insert: ``validate_overlap``
    rejects a Fiscal Year overlapping an existing one unless it is company-scoped (it
    only rejects when the SAME company is listed on both rows, so a scoped row coexists
    with the shared ones). On a site polluted by the old copies, where another current
    Fiscal Year already lists ``company``, that check fails loudly on insert; that is
    intended, clean the row rather than hide it.

    Known failure mode (#4038): if a restricted current Fiscal Year lacking ``company``
    re-appears mid-shard, ``ensure_fiscal_year_exists`` ->
    ``date_utils._ensure_company_in_fiscal_year`` appends the company to it while this
    committed row also lists it, and erpnext raises "Year start date or end date is
    overlapping". Loud, not silent sharing.

    Needs Administrator or an Accounts/System Manager: Fiscal Year is created without
    ``ignore_permissions`` (a plain user raises PermissionError).
    """
    year = getdate().year
    fy_name = f"FY-{company}-{year}"
    if frappe.db.exists("Fiscal Year", fy_name):
        return fy_name

    fy = frappe.new_doc("Fiscal Year")
    fy.year = fy_name
    fy.year_start_date = f"{year}-01-01"
    fy.year_end_date = f"{year}-12-31"
    fy.append("companies", {"company": company})
    fy.insert()
    return fy_name
