"""#4546: `_cleanup_stock_email_templates` must put back the rows install/migrate SEED, not only the
rows a fixture ships.

anbi_tax_receipt, member_contact_request_received and the membership_rejection_* templates are
created (create-only) by the install seeders. Modules that force-delete them and "restore from the
fixture" left them deleted for every later module in the shard.
"""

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


def _cleanup_restore_whole_table_4546(rows):
    """Put the whole Email Template table back exactly as it was snapshotted (seeders commit, so a
    rollback alone would leave the deletes in place)."""
    frappe.db.sql("delete from `tabEmail Template`")
    for row in rows:
        frappe.get_doc(row).db_insert()
    frappe.db.commit()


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
        # Keeps INSTALL_SEEDED_NAMES honest: a newly seeded template that is missing from the set
        # would otherwise be silently left deleted by the cleanup.
        names = frappe.get_all("Email Template", pluck="name")
        snapshot = [frappe.get_doc("Email Template", n).as_dict() for n in names]
        self.addCleanup(_cleanup_restore_whole_table_4546, snapshot)
        frappe.db.sql("delete from `tabEmail Template`")
        previous_user = frappe.session.user
        self.addCleanup(frappe.set_user, previous_user)
        frappe.set_user("Administrator")

        create_default_email_templates()
        ensure_stock_email_templates()

        seeded = set(frappe.get_all("Email Template", pluck="name"))
        self.assertTrue(seeded, "the seeders created nothing: the derivation proves nothing")
        self.assertEqual(seeded - set(_load_fixture_rows()), set(INSTALL_SEEDED_NAMES))
