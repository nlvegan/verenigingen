"""Shipped fixture rows must not name a DocType that does not exist (#3754).

`email_template.json` shipped `membership_application_confirmation` with
`reference_doctype: "Membership Application"` (no such DocType). Migrate's fixture
import tolerates the dangling Link, but the test factory's `_load_fixture_file`
uses `doc.insert()` and raises LinkValidationError on a site missing the row.

Probe shortcut, stated: the first test deletes the stock row inside the test
transaction to stand in for "a site that does not hold the row yet", then runs the
real `_load_fixture_file`. The row is restored from the fixture afterwards (a cleanup; the
class's drain commits, so a rollback alone would leave it deleted). (The factory's setUp already loads
these fixtures through the same `_load_fixture_file`; the test calls it again explicitly
because setUp skips rows that exist and this test removes one first.)

The ratchet scans the Link-typed values: `reference_doctype`, `ref_doctype`, `document_type`,
`doc_type`, `dt`, `parent_document_type`, `report_ref_doctype`, `options` where
`fieldtype == "Link"`, and `link_to` where `link_type == "DocType"`, at any nesting depth.

A second ratchet (#4655): every key of a fixture row, and of its child rows, must be a field of
its DocType. The import drops an unknown key without a word, so it looks like a setting and is none.
"""

import glob
import json
import os
import unittest

import frappe
from frappe.model import child_table_fields, default_fields, optional_fields, table_fields

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.utils.stock_email_templates import _cleanup_stock_email_templates, _load_fixture_rows

ROW = "membership_application_confirmation"
LINK_KEYS = (
    "reference_doctype",
    "ref_doctype",
    "document_type",
    "doc_type",
    "dt",
    "parent_document_type",
    "report_ref_doctype",
)
FIXTURES = os.path.join(frappe.get_app_path("verenigingen"), "fixtures")

# Known-bad rows, tracked in #703. Exact set: the ratchet test fails if one is fixed
# (remove it here) so this list can only shrink.
KNOWN_DANGLING = {
    ("property_setter.json", "Member CSV Import-naming_series-options", "doc_type", "Member CSV Import"),
    ("property_setter.json", "Donation Agreement-naming_series-options", "doc_type", "Donation Agreement"),
}

# Keys no field stands behind, still shipped: (file, DocType, key). Exact set, as above: it can only shrink.
KNOWN_DEAD_KEYS_4655 = {
    ("periodic_donation_agreement_workflow.json", "Workflow Document State", "style"),
    ("role_profile.json", "Role Profile", "module_profile"),
    ("user.json", "User", "list_sidebar"),
}


def _dead_keys_4655(row, doctype):
    """Yield (DocType, key) for every key of a fixture row or child row that is not a field."""
    meta = frappe.get_meta(doctype)
    for key, value in row.items():
        df = meta.get_field(key)
        if df is None:
            if key not in (*default_fields, *child_table_fields, *optional_fields):
                yield doctype, key
        elif df.fieldtype in table_fields:
            for child in value or []:
                yield from _dead_keys_4655(child, df.options)


def _dead_fixture_keys_4655():
    found = set()
    for path in sorted(glob.glob(os.path.join(FIXTURES, "*.json"))):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        for row in data if isinstance(data, list) else [data]:
            found |= {(os.path.basename(path), *dead) for dead in _dead_keys_4655(row, row["doctype"])}
    return found


def _doctype_refs_3754(node):
    """Yield (key, value) for every DocType name a fixture dict (or nested child row) holds."""
    if isinstance(node, list):
        for item in node:
            yield from _doctype_refs_3754(item)
    elif isinstance(node, dict):
        for key in LINK_KEYS:
            yield key, node.get(key)
        if node.get("fieldtype") == "Link":
            yield "options", node.get("options")
        if node.get("link_type") == "DocType":
            yield "link_to", node.get("link_to")
        for value in node.values():
            if isinstance(value, (list, dict)):
                yield from _doctype_refs_3754(value)


def _dangling_fixture_links_3754():
    found = set()
    for path in sorted(glob.glob(os.path.join(FIXTURES, "*.json"))):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        for row in data if isinstance(data, list) else [data]:
            if not isinstance(row, dict):
                continue
            for key, value in _doctype_refs_3754(row):
                if value and isinstance(value, str) and not frappe.db.exists("DocType", value):
                    found.add((os.path.basename(path), row.get("name"), key, value))
    return found


class TestFixtureLinkDoctypes3754(EnhancedTestCase):
    def test_factory_loads_the_stock_row_on_a_site_missing_it(self):
        # The class's inserts are drained (and the drain commits), so the stock row this test deletes
        # and re-loads would be left DELETED for every later class in the shard: the setup install then
        # recreates it from a different body (`member.first_name`) and the notification tests render
        # it without a `member` (#3286 merge-group red). Put it back from the fixture.
        self.addCleanup(_cleanup_stock_email_templates, [ROW])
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

    def test_every_fixture_key_is_a_field_of_its_doctype(self):
        self.assertEqual(_dead_fixture_keys_4655(), KNOWN_DEAD_KEYS_4655)

    def test_the_key_sweep_tells_a_dead_key_from_a_field(self):
        """Control: a made-up key is reported on the row and on a child row; real and standard keys are not."""
        row = {
            "doctype": "Role Profile",
            "name": "x",
            "docstatus": 0,
            "role_profile": "x",
            "no_such_key_4655": 1,
            "roles": [{"doctype": "Has Role", "parentfield": "roles", "role": "x", "no_such_child_key_4655": 1}],
        }
        self.assertEqual(
            set(_dead_keys_4655(row, "Role Profile")),
            {("Role Profile", "no_such_key_4655"), ("Has Role", "no_such_child_key_4655")},
        )


class TestStockRowSurvivesTheLoadTest3754(EnhancedTestCase):
    """The test above must not leave the stock Email Template row deleted behind it."""

    def test_the_stock_row_is_still_there_after_the_load_test_ran(self):
        self.addCleanup(_cleanup_stock_email_templates, [ROW])
        outer_db_state = frappe.db.exists("Email Template", ROW)
        self.assertTrue(outer_db_state, "precondition: the site holds the stock row")

        result = unittest.TestResult()
        TestFixtureLinkDoctypes3754("test_factory_loads_the_stock_row_on_a_site_missing_it").run(result)
        self.assertEqual((result.failures, result.errors), ([], []))

        self.assertTrue(frappe.db.exists("Email Template", ROW), "the load test left the stock row deleted")
        stock = _load_fixture_rows()[ROW]
        self.assertEqual(frappe.db.get_value("Email Template", ROW, "response_html"), stock["response_html"])
