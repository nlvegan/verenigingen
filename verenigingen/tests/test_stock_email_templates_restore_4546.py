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


class TestStockEmailTemplatesRestore4546(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        # Always leave the table healed, even when an assertion fails mid-test.
        self.addCleanup(_cleanup_stock_email_templates, SEEDED_NOT_FIXTURE)

    @staticmethod
    def _drop(name):
        if frappe.db.exists("Email Template", name):
            frappe.delete_doc("Email Template", name, force=True)

    def test_premise_the_names_are_not_shipped_by_a_fixture(self):
        shipped = _load_fixture_rows()
        for name in SEEDED_NOT_FIXTURE:
            self.assertNotIn(name, shipped, f"{name} is fixture-shipped; this test would prove nothing")

    def test_deleted_install_seeded_rows_come_back_with_their_seeded_content(self):
        # Establish the stock rows through the seeders themselves (create-only), NOT through the
        # helper under test, so a helper that restores nothing cannot satisfy its own premise.
        create_default_email_templates()
        ensure_stock_email_templates()
        before = {name: _digest(name) for name in SEEDED_NOT_FIXTURE}
        for name, row in before.items():
            self.assertTrue(row, f"{name} missing before the test: cannot establish the stock content")
        for name in SEEDED_NOT_FIXTURE:
            frappe.delete_doc("Email Template", name, force=True)

        _cleanup_stock_email_templates(SEEDED_NOT_FIXTURE)

        for name in SEEDED_NOT_FIXTURE:
            self.assertEqual(_digest(name), before[name], f"{name} was not restored by the cleanup")

    def test_a_test_authored_template_stays_deleted(self):
        # Control: a name no fixture or seeder owns must not be conjured back.
        name = "test_4546_not_seeded"
        frappe.get_doc(
            {"doctype": "Email Template", "name": name, "subject": "s", "response": "<p>r</p>"}
        ).insert()
        self.addCleanup(self._drop, name)

        _cleanup_stock_email_templates([name])

        self.assertFalse(frappe.db.exists("Email Template", name))
