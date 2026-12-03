"""#2128: read-only audit of Bank Accounts whose Bank Transactions mix Ponto
accounts or carry a currency different from the GL account's.

Real Bank / GL Account / Bank Account / Bank Transaction rows, real report runner.

Probe shortcut, stated per the brief: the "currency mismatch" state is built by
flipping the GL Account's ``account_currency`` AFTER the transactions exist (a
``db.set_value``), because ERPNext's ``Bank Transaction.validate_currency``
refuses to insert a mismatching row. That flip is exactly what the old
``_fix_bank_account_currency`` did to veg11-style data (#2128 body).
"""

import frappe
from frappe.desk.query_report import run as run_report

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.verenigingen_payments.report.ponto_mixed_account_audit import (
    ponto_mixed_account_audit as audit,
)

REPORT = "Ponto Mixed Account Audit"


class TestPontoMixedAccountAudit(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        self.company = get_eur_test_company()
        self.sfx = frappe.generate_hash(length=6)

    def tearDown(self):
        frappe.set_user("Administrator")
        frappe.db.rollback()
        super().tearDown()

    def _audit_make_bank_account(self, tag):
        parent = frappe.db.get_value(
            "Account", {"company": self.company, "is_group": 1, "account_type": "Bank"}, "name"
        )
        gl = frappe.new_doc("Account")
        gl.account_name = f"Audit2128 {tag} {self.sfx}"
        gl.company = self.company
        gl.parent_account = parent
        gl.account_type = "Bank"
        gl.account_currency = "EUR"
        gl.insert(ignore_permissions=True)
        bank = frappe.db.get_value("Bank", {}, "name")
        if not bank:
            b = frappe.new_doc("Bank")
            b.bank_name = f"Audit2128 Inst {self.sfx}"
            b.insert(ignore_permissions=True)
            bank = b.name
        ba = frappe.new_doc("Bank Account")
        ba.account_name = f"Audit2128 BA {tag} {self.sfx}"
        ba.bank = bank
        ba.account = gl.name
        ba.company = self.company
        ba.is_company_account = 1
        ba.insert(ignore_permissions=True)
        return ba.name, gl.name

    def _audit_add_txn(self, bank_account, ponto_id):
        bt = frappe.new_doc("Bank Transaction")
        bt.date = "2026-01-05"
        bt.bank_account = bank_account
        bt.deposit = 10
        bt.currency = "EUR"
        bt.description = f"audit2128 {frappe.generate_hash(length=6)}"
        bt.reference_number = frappe.generate_hash(length=10)
        if ponto_id is not None:
            bt.custom_ponto_account_id = ponto_id
        bt.insert()
        return bt.name

    def _audit_seed(self):
        clean, _ = self._audit_make_bank_account("clean")
        mixed, _ = self._audit_make_bank_account("mixed")
        curr, curr_gl = self._audit_make_bank_account("curr")
        # clean: one Ponto id plus manual (empty id) rows; empty must not count as a 2nd id
        for pid in ("P-CLEAN", "P-CLEAN", "", None):
            self._audit_add_txn(clean, pid)
        for pid in ("P-ONE", "P-ONE", "P-ONE", "P-TWO"):
            self._audit_add_txn(mixed, pid)
        for pid in ("P-CURR", "P-CURR"):
            self._audit_add_txn(curr, pid)
        frappe.db.set_value("Account", curr_gl, "account_currency", "USD")
        frappe.clear_cache(doctype="Account")
        return clean, mixed, curr

    def _audit_rows(self):
        return {r["bank_account"]: r for r in audit.execute()[1]}

    def test_exactly_the_two_bad_accounts_are_listed_with_counts(self):
        clean, mixed, curr = self._audit_seed()
        rows = self._audit_rows()
        self.assertNotIn(clean, rows)
        self.assertEqual(set(rows) & {clean, mixed, curr}, {mixed, curr})
        self.assertEqual(rows[mixed]["ponto_account_count"], 2)
        self.assertEqual(rows[mixed]["ponto_account_ids"], "P-ONE (3), P-TWO (1)")
        self.assertEqual(rows[mixed]["mismatched_currency_count"], 0)
        self.assertEqual(rows[curr]["mismatched_currencies"], "EUR (2)")
        self.assertEqual(rows[curr]["mismatched_currency_count"], 2)
        self.assertEqual(rows[curr]["gl_currency"], "USD")
        self.assertEqual(rows[curr]["ponto_account_count"], 1)

    def test_runner_returns_the_same_rows_for_administrator(self):
        _, mixed, _ = self._audit_seed()
        result = run_report(REPORT, filters={})
        self.assertIn(mixed, {r["bank_account"] for r in result["result"]})

    def test_user_without_the_role_is_refused_by_runner_and_by_execute(self):
        self._audit_seed()
        user = self.create_test_user(
            email=f"audit2128_{self.sfx}@test.invalid", roles=["Verenigingen Staff"]
        )
        frappe.set_user(user.name)
        with self.assertRaises(frappe.PermissionError):
            run_report(REPORT, filters={})
        with self.assertRaises(frappe.PermissionError):
            audit.execute()

    def test_verenigingen_administrator_may_run_it(self):
        _, mixed, _ = self._audit_seed()
        user = self.create_test_user(
            email=f"audit2128a_{self.sfx}@test.invalid", roles=["Verenigingen Administrator"]
        )
        frappe.set_user(user.name)
        result = run_report(REPORT, filters={})
        self.assertIn(mixed, {r["bank_account"] for r in result["result"]})
