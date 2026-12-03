"""Shipped fixture rows must not name a DocType that does not exist (#3754).

`email_template.json` shipped `membership_application_confirmation` with
`reference_doctype: "Membership Application"` (no such DocType). Migrate's fixture
import tolerates the dangling Link, but the test factory's `_load_fixture_file`
uses `doc.insert()` and raises LinkValidationError on a site missing the row.

Probe shortcut, stated: the first test deletes the stock row inside the test
transaction to stand in for "a site that does not hold the row yet", then runs the
real `_load_fixture_file`. EnhancedTestCase rolls the deletion back afterwards.
"""

import glob
import json
import os

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

ROW = "membership_application_confirmation"
LINK_KEYS = ("reference_doctype", "ref_doctype", "document_type", "doc_type")
FIXTURES = os.path.join(frappe.get_app_path("verenigingen"), "fixtures")

# Known-bad rows, tracked in #703. Exact set: the ratchet test fails if one is fixed
# (remove it here) so this list can only shrink.
KNOWN_DANGLING = {
    ("property_setter.json", "Member CSV Import-naming_series-options", "doc_type", "Member CSV Import"),
    ("property_setter.json", "Donation Agreement-naming_series-options", "doc_type", "Donation Agreement"),
}


def _dangling_fixture_links_3754():
    found = set()
    for path in sorted(glob.glob(os.path.join(FIXTURES, "*.json"))):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        for row in data if isinstance(data, list) else [data]:
            if not isinstance(row, dict):
                continue
            for key in LINK_KEYS:
                value = row.get(key)
                if value and not frappe.db.exists("DocType", value):
                    found.add((os.path.basename(path), row.get("name"), key, value))
    return found


class TestFixtureLinkDoctypes3754(EnhancedTestCase):
    def test_factory_loads_the_stock_row_on_a_site_missing_it(self):
        frappe.delete_doc("Email Template", ROW, force=True, ignore_permissions=True)
        self.assertFalse(frappe.db.exists("Email Template", ROW))

        self._load_fixture_file(os.path.join(FIXTURES, "email_template.json"), "email_template.json")

        self.assertTrue(frappe.db.exists("Email Template", ROW))

    def test_no_fixture_row_names_a_nonexistent_doctype(self):
        found = _dangling_fixture_links_3754()
        self.assertEqual(found, KNOWN_DANGLING)

    def test_the_sweep_can_see_a_dangling_link(self):
        """Control: the known-bad rows are real, so the sweep is not vacuous."""
        for _file, _name, _key, doctype in KNOWN_DANGLING:
            self.assertFalse(frappe.db.exists("DocType", doctype))
