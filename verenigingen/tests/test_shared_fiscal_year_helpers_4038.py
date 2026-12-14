"""#4038: two test classes appended their company to a SHARED current Fiscal Year.

``TestERPNextIntegrationComprehensive._ensure_fiscal_year`` appended each test company
to the shared ``FY-<year>`` (creating it when absent) and
``TestSEPAXMLCompliance._ensure_active_fiscal_year`` appended the EUR company to the first
current *restricted* Fiscal Year (on CI that is erpnext's ``_Test Fiscal Year <year>``,
restricted to ``_Test Company``). The row is shared with every other class in the shard,
so the company stays listed there after the test (the #3898 symptom). Both now use
``ensure_company_scoped_fiscal_year``.

Each test drives the REAL ``setUp`` of the real class, with the Fiscal Year table read
from inside a probe test method, i.e. after that ``setUp`` ran and before any teardown or
rollback could hide a leak. The one injected precondition is in the SEPA test: this
site's current Fiscal Year may be unrestricted, in which case the old helper returned
early, so the test restricts every current unrestricted Fiscal Year to a decoy company each
for the duration, which is the state CI sites have, and restores it in ``finally``.
"""

import io
import unittest

import frappe
from frappe.utils import nowdate

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


def _fy_snapshot_4038():
    """{fiscal year name: sorted company list} for every Fiscal Year row."""
    return {
        n: sorted(frappe.get_all("Fiscal Year Company", filters={"parent": n}, pluck="company"))
        for n in frappe.get_all("Fiscal Year", pluck="name")
    }


def _restrict_current_fiscal_years_4038(exclude):
    """Restrict every current, unrestricted Fiscal Year to its own decoy company.

    That is the CI site state (erpnext restricts the current year to ``_Test Company``).
    Each row gets a DIFFERENT decoy because Fiscal Year validation rejects two overlapping
    rows that list the same company. Returns {fiscal year name: decoy}.
    """
    names = frappe.get_all(
        "Fiscal Year",
        filters={"year_start_date": ["<=", nowdate()], "year_end_date": [">=", nowdate()]},
        pluck="name",
    )
    decoys = [c for c in frappe.get_all("Company", pluck="name", order_by="name") if c != exclude]
    restricted = {}
    for name in names:
        if not frappe.db.exists("Fiscal Year Company", {"parent": name}):
            decoy = decoys[len(restricted)]
            # Written below the controller: a polluted site holds several unrestricted
            # current rows that already "overlap", so Fiscal Year.validate refuses any save.
            frappe.get_doc(
                {
                    "doctype": "Fiscal Year Company",
                    "parent": name,
                    "parenttype": "Fiscal Year",
                    "parentfield": "companies",
                    "company": decoy,
                }
            ).db_insert()
            restricted[name] = decoy
    return restricted


def _unrestrict_fiscal_years_4038(restricted):
    for name, decoy in restricted.items():
        frappe.db.delete("Fiscal Year Company", {"parent": name, "company": decoy})


def _run_probe_4038(real_class, method_name, restrict=False):
    """Run ``real_class``'s own setUpClass/setUp, then snapshot Fiscal Years inside the test.

    ``restrict`` restricts the current Fiscal Years to decoy companies inside setUp,
    right after ``_setup_sepa_test_configuration`` and just before the class's own
    Fiscal Year step: setUpClass and the start of setUp both roll back an earlier change,
    so the precondition has to be set up in the middle of the real setUp.
    """
    captured = {}

    def restrict_then_snapshot(cls):
        company = real_class._setup_sepa_test_configuration.__func__(cls)
        if captured.get("armed"):  # setUpClass also calls this; only setUp's call counts
            captured["armed"] = False
            # The scoped helper is a get-or-create and its row outlives the run. A row left
            # by an earlier run lists the company, and the old helper stops at the first
            # current Fiscal Year that does, so it would mask the leak. Drop it (uncommitted;
            # the fixture rebuilds it) so every run starts from the same state.
            for scoped in frappe.get_all(
                "Fiscal Year", filters={"name": ["like", f"FY-{cls.eur_company}-%"]}, pluck="name"
            ):
                frappe.delete_doc("Fiscal Year", scoped, force=True)
            captured["restricted"] = _restrict_current_fiscal_years_4038(cls.eur_company)
            captured["before"] = _fy_snapshot_4038()
        return company

    def set_up(self):
        if restrict:
            captured["armed"] = True
        else:
            captured["before"] = _fy_snapshot_4038()
        real_class.setUp(self)

    def probe(self):
        captured["during"] = _fy_snapshot_4038()
        captured["eur_company"] = getattr(self, "_eur_company", None)

    overrides = {"setUp": set_up, method_name: probe}
    if restrict:
        overrides["_setup_sepa_test_configuration"] = classmethod(restrict_then_snapshot)
    probe_class = type("Probe4038" + real_class.__name__, (real_class,), overrides)
    try:
        # Only the probe is collected, so none of the real class's own tests run.
        result = unittest.TextTestRunner(stream=io.StringIO()).run(
            unittest.TestSuite([probe_class(method_name)])
        )
    finally:
        # Runs even when setUp raises after the injection, or the run commits it.
        if captured.get("restricted"):
            _unrestrict_fiscal_years_4038(captured["restricted"])
    return captured, result


class TestSharedFiscalYearHelpers4038(EnhancedTestCase):
    def _assert_no_shared_fy_was_touched(self, before, during, company):
        for name, companies in before.items():
            self.assertEqual(
                during.get(name),
                companies,
                f"pre-existing Fiscal Year {name} changed its companies: {companies} -> {during.get(name)}",
            )
        # Control: the company really is on a Fiscal Year (a scan that finds none proves nothing).
        # (a scoped row may pre-date the run: the helper is a get-or-create)
        owners = {n: c for n, c in during.items() if company in c}
        self.assertTrue(owners, f"{company} is not on any Fiscal Year row")
        for name, companies in owners.items():
            self.assertEqual(companies, [company], f"{name} is shared: lists {companies}")

    def test_erpnext_integration_comprehensive_scopes_each_company_to_its_own_fy(self):
        from verenigingen.tests.workflows.test_erpnext_integration_comprehensive import (
            TestERPNextIntegrationComprehensive,
        )

        captured, result = _run_probe_4038(TestERPNextIntegrationComprehensive, "test_probe_4038")

        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        for company in ("Test Company Main", "Test Company Branch"):
            self._assert_no_shared_fy_was_touched(captured["before"], captured["during"], company)

    def test_sepa_xml_compliance_does_not_append_to_a_restricted_shared_fy(self):
        from verenigingen.verenigingen_payments.tests.test_sepa_xml_compliance import (
            TestSEPAXMLCompliance,
        )

        captured, result = _run_probe_4038(
            TestSEPAXMLCompliance, "test_probe_4038", restrict=True
        )

        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        self.assertTrue(captured["restricted"], "no current Fiscal Year to restrict: precondition absent")
        self.assertTrue(captured["eur_company"])
        self._assert_no_shared_fy_was_touched(
            captured["before"], captured["during"], captured["eur_company"]
        )
