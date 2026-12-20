"""#4150: the patch rewrites a stock amendment Email Template ONLY while the row still holds the old stock
text; an edited row is left alone; a second run is a no-op.

Probe shortcut: an existing site's row is built by writing the frozen old text with set_value, and the
patch's ``execute`` is called directly, not through the patch runner. The rows are restored on cleanup.
"""

import importlib

import frappe
from frappe.tests.utils import FrappeTestCase

PATCH = "verenigingen.patches.v2_2.stock_amendment_templates_organization_name_4150"
NAMES = ("amendment_rejected", "amendment_approved", "mollie_sync_failed")


class TestStockAmendmentTemplatesPatch4150(FrappeTestCase):
    def setUp(self):
        super().setUp()
        self.patch = importlib.import_module(PATCH)
        for name in NAMES:
            if not frappe.db.exists("Email Template", name):
                frappe.get_doc(
                    {"doctype": "Email Template", "name": name, "subject": "s", "response": "x", "use_html": 1}
                ).insert()
            original = frappe.db.get_value("Email Template", name, "response_html")
            self.addCleanup(self._write_4150, name, original)

    def _write_4150(self, name, html):
        frappe.db.set_value("Email Template", name, "response_html", html, update_modified=False)

    def _stored_4150(self):
        return {n: frappe.db.get_value("Email Template", n, "response_html") for n in NAMES}

    def test_old_stock_rows_stop_printing_the_literal(self):
        for name in NAMES:
            self._write_4150(name, self.patch.OLD_STOCK[name])
            self.assertIn("default('Verenigingen', true)", self.patch.OLD_STOCK[name])  # control

        self.patch.execute()

        for name, html in self._stored_4150().items():
            self.assertNotIn("Verenigingen", html, name)
            self.assertIn("organization_name|e", html, name)

    def test_the_rewritten_rows_equal_the_shipped_fixture(self):
        import json

        with open(frappe.get_app_path("verenigingen", "fixtures", "email_template.json")) as f:
            shipped = {row["name"]: row["response_html"] for row in json.load(f)}
        for name in NAMES:
            self._write_4150(name, self.patch.OLD_STOCK[name])

        self.patch.execute()

        for name, html in self._stored_4150().items():
            self.assertEqual(html, shipped[name], name)

    def test_an_edited_row_is_left_alone(self):
        edited = self.patch.OLD_STOCK["amendment_rejected"] + "\n<p>Our own footer</p>"
        self._write_4150("amendment_rejected", edited)

        self.patch.execute()

        self.assertEqual(frappe.db.get_value("Email Template", "amendment_rejected", "response_html"), edited)

    def test_a_second_run_changes_nothing(self):
        for name in NAMES:
            self._write_4150(name, self.patch.OLD_STOCK[name])
        self.patch.execute()
        after_first = self._stored_4150()

        self.patch.execute()

        self.assertEqual(after_first, self._stored_4150())

    def test_the_patch_is_registered(self):
        from frappe.modules import patch_handler

        from verenigingen.setup.patch_fragments import install

        install()
        self.assertIn(PATCH, patch_handler.get_patches_from_app("verenigingen"))
