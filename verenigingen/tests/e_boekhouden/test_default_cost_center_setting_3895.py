"""#3895: ``E-Boekhouden Settings.default_cost_center`` must win over the heuristics in
``consolidated.cost_center_utils.get_default_cost_center`` (the REST migration's resolver).

Real Company / Cost Center rows throughout; no frappe mocking.
"""

import frappe

from verenigingen.e_boekhouden.utils.consolidated.cost_center_utils import get_default_cost_center
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase, suspend_insert_capture

_OWN = ("TEST EBkh CC3895 Own Co", "T95O")
_OTHER = ("TEST EBkh CC3895 Other Co", "T95X")


def _ensure_company_3895(name, abbr):
    # Built under suspend_insert_capture: shared master data must survive the drain.
    if frappe.db.exists("Company", name):
        return name
    with suspend_insert_capture():
        doc = frappe.new_doc("Company")
        doc.company_name = name
        doc.abbr = abbr
        doc.default_currency = "EUR"
        doc.country = "Netherlands"
        doc.insert()
    return name


def _new_cost_center_3895(company, cost_center_name, is_group=0):
    parent = frappe.db.get_value(
        "Cost Center", {"company": company, "is_group": 1}, "name", order_by="lft asc"
    )
    cc = frappe.get_doc(
        {
            "doctype": "Cost Center",
            "cost_center_name": cost_center_name,
            "company": company,
            "parent_cost_center": parent,
            "is_group": is_group,
        }
    )
    cc.insert()
    return cc.name


def _resolve_3895(company):
    return get_default_cost_center(company, use_eboekhouden_setting=True)


class TestDefaultCostCenterSetting3895(EnhancedTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = _ensure_company_3895(*_OWN)
        cls.other_company = _ensure_company_3895(*_OTHER)

    def setUp(self):
        super().setUp()
        original = frappe.db.get_single_value("E-Boekhouden Settings", "default_cost_center")
        self.addCleanup(self._restore_setting_3895, original)
        suffix = frappe.generate_hash(length=6)
        self.heuristic_cc = frappe.db.get_value("Company", self.company, "cost_center")
        self.configured_cc = _new_cost_center_3895(self.company, f"Configured {suffix}")
        self.other_company_cc = _new_cost_center_3895(self.other_company, f"Foreign {suffix}")
        self._set_setting_3895(None)

    @staticmethod
    def _restore_setting_3895(value):
        frappe.db.set_single_value("E-Boekhouden Settings", "default_cost_center", value)

    @staticmethod
    def _set_setting_3895(value):
        frappe.db.set_single_value("E-Boekhouden Settings", "default_cost_center", value)

    def test_configured_cost_center_is_used(self):
        self.assertNotEqual(self.configured_cc, self.heuristic_cc)
        self._set_setting_3895(self.configured_cc)
        self.assertEqual(_resolve_3895(self.company), self.configured_cc)

    def test_mollie_resolver_and_default_call_ignore_the_setting(self):
        from verenigingen.verenigingen_payments.mollie.services.shared.cost_center_resolver import (
            CostCenterResolver,
        )

        self._set_setting_3895(self.configured_cc)
        self.assertEqual(get_default_cost_center(self.company), self.heuristic_cc)
        self.assertEqual(CostCenterResolver()._get_default_cost_center(self.company), self.heuristic_cc)

    def test_empty_setting_falls_back_to_company_default(self):
        self.assertTrue(self.heuristic_cc)
        self.assertEqual(_resolve_3895(self.company), self.heuristic_cc)

    def test_other_companys_cost_center_is_not_used(self):
        self._set_setting_3895(self.other_company_cc)
        self.assertEqual(_resolve_3895(self.company), self.heuristic_cc)

    def test_group_cost_center_is_not_used(self):
        group_cc = _new_cost_center_3895(self.company, f"Group {frappe.generate_hash(length=6)}", is_group=1)
        self._set_setting_3895(group_cc)
        self.assertEqual(_resolve_3895(self.company), self.heuristic_cc)

    def test_setting_naming_a_missing_cost_center_is_not_used(self):
        # Link validation is skipped by set_single_value, so a dangling value is reachable
        # (the cost center can be deleted after the setting was saved).
        self._set_setting_3895("No Such Cost Center - T95O")
        self.assertEqual(_resolve_3895(self.company), self.heuristic_cc)
