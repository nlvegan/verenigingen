"""#4546: `_cleanup_stock_email_templates` must put back the rows install/migrate SEED, not only the
rows a fixture ships.

anbi_tax_receipt, member_contact_request_received and the membership_rejection_* templates are
created (create-only) by the install seeders. Modules that force-delete them and "restore from the
fixture" left them deleted for every later module in the shard.
"""

import ast
import inspect

import frappe

from verenigingen.api.membership_email_templates import create_default_email_templates
from verenigingen.setup.stock_email_templates_setup import ensure_stock_email_templates
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.stock_email_templates import (
    INSTALL_SEEDED_NAMES,
    _cleanup_stock_email_templates,
    _load_fixture_rows,
)

SEEDED_NOT_FIXTURE = ("anbi_tax_receipt", "member_contact_request_received", "membership_rejection_duplicate")


def _digest(name):
    return frappe.db.get_value(
        "Email Template",
        name,
        ["subject", "response", "response_html", "use_html", "reference_doctype"],
        as_dict=True,
    )


def _seeded_names_in(module, function):
    """Template names a seeder creates, read from its own source: the string key "name" of every
    dict literal and the name argument of every ``frappe.db.exists("Email Template", "<name>")``.
    Static on purpose: running the seeders to learn their names needs a table-wide delete."""
    tree = ast.parse(inspect.getsource(module))
    func = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == function)
    found = set()
    for node in ast.walk(func):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "name" and isinstance(value, ast.Constant):
                    found.add(value.value)
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "exists":
            args = node.args
            if len(args) == 2 and all(isinstance(a, ast.Constant) for a in args):
                if args[0].value == "Email Template":
                    found.add(args[1].value)
    return found


class TestStockEmailTemplatesRestore4546(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        # Always leave the table healed, even when an assertion fails mid-test.
        self.addCleanup(_cleanup_stock_email_templates, SEEDED_NOT_FIXTURE)

    def _delete_then_seed(self):
        """Delete the 3 rows FIRST, then let the real seeders create them, so the digest taken
        here always comes from the seeders and never from a row an earlier test (or a wrong-fix
        cleanup) planted; the helper under test is not involved."""
        for name in SEEDED_NOT_FIXTURE:
            if frappe.db.exists("Email Template", name):
                frappe.delete_doc("Email Template", name, force=True)
        create_default_email_templates()
        ensure_stock_email_templates()
        before = {name: _digest(name) for name in SEEDED_NOT_FIXTURE}
        for name, row in before.items():
            self.assertTrue(row, f"{name} was not created by its seeder: cannot establish the stock content")
        # Content marker: a blank row with the right name must not pass for the seeded one.
        self.assertTrue(before["anbi_tax_receipt"].subject.startswith("Tax Deduction Receipt"))
        for row in before.values():
            self.assertGreater(len(row.response_html or row.response or ""), 50)
        return before

    def test_premise_the_names_are_not_shipped_by_a_fixture(self):
        shipped = _load_fixture_rows()
        for name in SEEDED_NOT_FIXTURE:
            self.assertNotIn(name, shipped, f"{name} is fixture-shipped; this test would prove nothing")

    def test_deleted_install_seeded_rows_come_back_with_their_seeded_content(self):
        before = self._delete_then_seed()
        for name in SEEDED_NOT_FIXTURE:
            frappe.delete_doc("Email Template", name, force=True)

        _cleanup_stock_email_templates(SEEDED_NOT_FIXTURE)

        for name in SEEDED_NOT_FIXTURE:
            self.assertEqual(_digest(name), before[name], f"{name} was not restored by the cleanup")

    def test_restore_does_not_depend_on_the_callers_session(self):
        before = self._delete_then_seed()
        for name in SEEDED_NOT_FIXTURE:
            frappe.delete_doc("Email Template", name, force=True)
        self.addCleanup(frappe.set_user, frappe.session.user)
        frappe.set_user("Guest")

        _cleanup_stock_email_templates(SEEDED_NOT_FIXTURE)

        self.assertEqual(frappe.session.user, "Guest", "the helper must hand the session back")
        frappe.set_user("Administrator")
        for name in SEEDED_NOT_FIXTURE:
            self.assertEqual(_digest(name), before[name], f"{name} was not restored for a Guest caller")

    def test_a_test_authored_template_stays_deleted_and_runs_no_seeder(self):
        # Control with a real row: a seeder-owned row IS missing, yet restoring only a name no
        # seeder owns must neither conjure that name back nor re-create the missing seeded row.
        self._delete_then_seed()
        frappe.delete_doc("Email Template", "anbi_tax_receipt", force=True)
        name = "test_4546_not_seeded"
        frappe.get_doc(
            {"doctype": "Email Template", "name": name, "subject": "s", "response": "<p>r</p>"}
        ).insert()

        _cleanup_stock_email_templates([name])

        self.assertFalse(frappe.db.exists("Email Template", name))
        self.assertFalse(frappe.db.exists("Email Template", "anbi_tax_receipt"))

    def test_install_seeded_names_equal_what_the_seeders_create_beyond_the_fixture(self):
        # Keeps INSTALL_SEEDED_NAMES honest: a newly seeded template missing from the set would
        # otherwise be silently left deleted by the cleanup.
        from verenigingen.api import email_template_manager, membership_email_templates

        seeded = _seeded_names_in(
            membership_email_templates, "create_default_email_templates"
        ) | _seeded_names_in(email_template_manager, "_seed_comprehensive_email_templates")
        # Control: the derivation really read both seeders (it would be empty if the AST walk broke).
        self.assertIn("anbi_tax_receipt", seeded)
        self.assertIn("membership_rejection_duplicate", seeded)

        self.assertEqual(seeded - set(_load_fixture_rows()), set(INSTALL_SEEDED_NAMES))
