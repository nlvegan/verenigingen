"""Shared base for e-Boekhouden tests that only need a persisted EUR test company.

Extracted from the deleted ``test_transaction_utils.py`` (#3062): the #3029 and #3063 party tests
inherited ``_TxUtilsBase`` for ``cls.company`` and nothing else, so the base outlives the dead
``transaction_utils`` module it was written for.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class EBoekhoudenCompanyTestBase(EnhancedTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls._persist_eur_company()

    @classmethod
    def _persist_eur_company(cls):
        name = "TEST EBkh TxUtils Co"
        if frappe.db.exists("Company", name):
            return name
        doc = frappe.new_doc("Company")
        doc.company_name = name
        doc.abbr = "TETX"
        doc.default_currency = "EUR"
        doc.country = "Netherlands"
        doc.insert(ignore_permissions=True)
        return name
