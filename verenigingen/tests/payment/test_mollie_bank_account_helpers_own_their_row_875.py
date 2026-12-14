"""The Mollie payment-processing test pair must OWN its Bank Account (#875, #308).

`_ensure_bank_account` in `test_mollie_payment_processing` and
`test_mollie_payment_db_integration` used to resolve
`{"company": <settings company>}` and adopt whichever Bank Account came back
(newest by `creation`), i.e. another suite's row on another GL account. They now
resolve the owned EUR test Bank Account.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.sepa_test_company import get_eur_bank_account, get_eur_test_company
from verenigingen.utils.bank_utils import get_or_create_unknown_bank
from verenigingen.verenigingen_payments.mollie.tests import (
    test_mollie_payment_db_integration as db_integration_module,
)
from verenigingen.verenigingen_payments.mollie.tests import (
    test_mollie_payment_processing as processing_module,
)


def _build_foreign_bank_accounts(records):
    """One foreign company Bank Account per candidate company (settings company
    and the owned EUR company), each on its own GL account, created NEWEST so a
    recency-ordered adopt-any lookup returns it. Returns the list of names; every row is also appended to `records`."""
    companies = {
        frappe.db.get_single_value("Verenigingen Settings", "company"),
        frappe.defaults.get_global_default("company"),
        get_eur_test_company(),
    }
    names = []
    for company in sorted(c for c in companies if c):
        parent = frappe.db.get_value(
            "Account", {"company": company, "is_group": 1, "account_type": "Bank"}, "name"
        ) or frappe.db.get_value(
            "Account", {"company": company, "is_group": 1, "root_type": "Asset"}, "name"
        )
        if not parent:
            continue
        tag = frappe.generate_hash(length=6)
        gl = frappe.get_doc(
            {
                "doctype": "Account",
                "account_name": f"Foreign Mollie Bank {tag}",
                "parent_account": parent,
                "company": company,
                "account_type": "Bank",
                "is_group": 0,
            }
        ).insert(ignore_permissions=True)
        records.append(("Account", gl.name))
        ba = frappe.get_doc(
            {
                "doctype": "Bank Account",
                "account_name": f"Foreign Mollie Account {tag}",
                "bank": get_or_create_unknown_bank(),
                "account": gl.name,
                "company": company,
                "is_company_account": 1,
            }
        ).insert(ignore_permissions=True)
        records.append(("Bank Account", ba.name))
        names.append(ba.name)
    assert names, "fixture built no foreign Bank Account; the test would prove nothing"
    return names


class TestMollieBankAccountHelpersOwnTheirRow(EnhancedTestCase):
    def _assert_owns(self, helper):
        owned = get_eur_bank_account()
        foreign = _build_foreign_bank_accounts(self.created_records)
        resolved = helper(self)
        self.assertNotIn(resolved, foreign, "adopted a foreign company Bank Account")
        self.assertEqual(resolved, owned)
        # control: a second call reuses the owned row (no duplicate, no foreign)
        self.assertEqual(helper(self), resolved)

    def test_processing_helper_owns_its_row(self):
        self._assert_owns(processing_module._ensure_bank_account)

    def test_db_integration_helper_owns_its_row(self):
        self._assert_owns(db_integration_module._ensure_bank_account)
