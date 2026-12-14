"""
Tests for #861: secure_document_operation's partial_write misses a failed
create/save whose row already landed (docstatus never moves).

CREATE case: a REAL GL Entry credited to a Debit-only account. GLEntry.on_update
(validate_balance_type) runs AFTER Document.insert() has db_insert-ed the row, so
the row lands and the hook raises. No fault injection.

SAVE case: no real doctype in the app/ERPNext has an on_update that fails on a
chosen edit without extra scaffolding, so a test-only doc_event is registered by
priming ``frappe.local.doc_events_hooks`` (what ``frappe.get_doc_hooks`` reads) for
a real ToDo. The save really runs Document.save(); only the raising hook is injected.

CONTROLS: a validate() failure (before the INSERT/UPDATE) and a success both give
partial_write False.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.ledger_failure_accounts import make_balance_restricted_account
from verenigingen.utils.secure_operations import secure_document_operation

JUSTIFICATION = "test #861 landed row reproduction"


def raise_on_update_861(doc, method=None):
    if doc.flags.get("raise_861"):
        frappe.throw("injected on_update failure (#861)")


class TestSecureOperationsLandedRow861(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.company = self._get_test_company()
        self.income_account = self._get_or_create_income_account(self.company)
        self.cost_center = self._get_or_create_cost_center(self.company)
        self.debit_only_account = make_balance_restricted_account(self.company, "Income", "Debit")

    def _draft_voucher(self):
        """A real draft Journal Entry for the GL Entry to point at (GL Entry validates the voucher exists)."""
        je = frappe.get_doc(
            {
                "doctype": "Journal Entry",
                "company": self.company,
                "voucher_type": "Journal Entry",
                "posting_date": today(),
                "accounts": [
                    {"account": self.income_account, "debit_in_account_currency": 100, "cost_center": self.cost_center},
                    {"account": self.debit_only_account, "credit_in_account_currency": 100, "cost_center": self.cost_center},
                ],
            }
        ).insert()
        self.track_doc("Journal Entry", je.name)
        return je.name

    def _gl_entry(self, account, credit=100, voucher_no=None):
        voucher_no = voucher_no or self._draft_voucher()
        return frappe.get_doc(
            {
                "doctype": "GL Entry",
                "posting_date": today(),
                "account": account,
                "cost_center": self.cost_center,
                "debit": 0,
                "credit": credit,
                "debit_in_account_currency": 0,
                "credit_in_account_currency": credit,
                "company": self.company,
                "voucher_type": "Journal Entry",
                "voucher_no": voucher_no,
            }
        )

    def _create(self, doc):
        return secure_document_operation(operation="create", doc=doc, justification=JUSTIFICATION)

    # ---- create ----
    def test_create_failing_after_insert_reports_partial_write(self):
        gl = self._gl_entry(self.debit_only_account)
        self.expectErrorLog("Secure Operation Failed: create on GL Entry")
        result = self._create(gl)
        self.assertFalse(result.success)
        self.assertIn("must always be", " ".join(result.errors))  # right reason: the hook, not validate
        self.assertTrue(frappe.db.exists("GL Entry", gl.name), "the row must really have landed")
        self.assertTrue(result.partial_write)
        self.assertEqual(result.doc_name, gl.name)
        self.assertTrue(any("PARTIAL_WRITE" in w for w in result.warnings), result.warnings)

    def test_create_failing_before_insert_is_clean(self):
        """CONTROL: validate() rejects (account missing) before any INSERT."""
        gl = self._gl_entry(self.debit_only_account)
        gl.account = None
        self.expectErrorLog("Secure Operation Failed: create on GL Entry")
        result = self._create(gl)
        self.assertFalse(result.success)
        self.assertFalse(frappe.db.exists("GL Entry", {"voucher_no": gl.voucher_no}), "nothing may have landed")
        self.assertIn("Account", " ".join(result.errors))
        self.assertFalse(result.partial_write)

    def test_create_duplicate_of_existing_row_is_not_partial(self):
        """CONTROL: insert fails because the row ALREADY existed; this call wrote nothing."""
        role_name = f"TEST 861 Role {frappe.generate_hash(length=6)}"
        role = frappe.get_doc({"doctype": "Role", "role_name": role_name}).insert(ignore_permissions=True)
        self.track_doc("Role", role.name)
        dup = frappe.get_doc({"doctype": "Role", "role_name": role_name})
        self.expectErrorLog("Secure Operation Failed: create on Role")
        result = self._create(dup)
        self.assertFalse(result.success)
        self.assertFalse(result.partial_write)

    def test_create_success_is_not_partial(self):
        """CONTROL: success."""
        todo = frappe.get_doc({"doctype": "ToDo", "description": "ok 861"})
        result = self._create(todo)
        self.track_doc("ToDo", todo.name)
        self.assertTrue(result.success, result.errors)
        self.assertFalse(result.partial_write)

    # ---- save ----
    def _inject_on_update_hook(self):
        todo_hooks = frappe.get_doc_hooks().setdefault("ToDo", {})  # mutated in place, then restored
        had_key = "on_update" in todo_hooks
        previous = todo_hooks.get("on_update")
        todo_hooks["on_update"] = [
            "verenigingen.tests.security.test_secure_operations_landed_row_861.raise_on_update_861"
        ]

        def restore_hooks():
            if had_key:
                todo_hooks["on_update"] = previous
            else:
                todo_hooks.pop("on_update", None)

        self.addCleanup(restore_hooks)

    def _todo(self):
        todo = frappe.get_doc({"doctype": "ToDo", "description": "save 861"}).insert()
        self.track_doc("ToDo", todo.name)
        return todo

    def test_save_failing_after_update_reports_partial_write(self):
        todo = self._todo()
        self._inject_on_update_hook()
        before = frappe.db.get_value("ToDo", todo.name, "modified")
        todo.description = "changed 861"
        todo.flags.raise_861 = True
        self.expectErrorLog("Secure Operation Failed: save on ToDo")
        result = secure_document_operation(operation="save", doc=todo, justification=JUSTIFICATION)
        self.assertFalse(result.success)
        self.assertIn("injected on_update failure", " ".join(result.errors))
        self.assertEqual(frappe.db.get_value("ToDo", todo.name, "description"), "changed 861")
        self.assertNotEqual(frappe.db.get_value("ToDo", todo.name, "modified"), before)
        self.assertTrue(result.partial_write)

    def test_save_failing_in_validate_is_clean(self):
        """CONTROL: validate rejects before db_update (date_before_today: reference_type w/o name)."""
        todo = self._todo()
        before = frappe.db.get_value("ToDo", todo.name, ["description", "modified"])
        todo.description = "should not land"
        todo.status = "Not A Status"
        self.expectErrorLog("Secure Operation Failed: save on ToDo")
        result = secure_document_operation(operation="save", doc=todo, justification=JUSTIFICATION)
        self.assertFalse(result.success)
        self.assertEqual(list(frappe.db.get_value("ToDo", todo.name, ["description", "modified"])), list(before))
        self.assertFalse(result.partial_write)

    def test_save_success_is_not_partial(self):
        """CONTROL: success with the hook registered but not armed."""
        todo = self._todo()
        self._inject_on_update_hook()
        todo.description = "fine 861"
        result = secure_document_operation(operation="save", doc=todo, justification=JUSTIFICATION)
        self.assertTrue(result.success, result.errors)
        self.assertFalse(result.partial_write)
