"""#3842: the Chapter Role form's "View Chapters Using This Role" button.

The button used to call ``frappe.client.get_list`` on the CHILD doctype ``Chapter Board
Member`` with nonexistent fields (``member``, ``member_name``). Even with correct fields
the call is refused: frappe v16's query engine checks a plain filter field with no
``parent_doctype`` (``Engine._check_field_permission`` at ``database/query.py``, the
``parent_doctype_for_perm = None`` branch), and ``get_permitted_fieldnames`` returns ``[]`` for
a child table without a parenttype. Every plain-field filter on a child doctype is therefore
refused, for every caller (Administrator included).

The fix queries the PARENT (``Chapter``) with dotted child fields, so Chapter's own
permissions (roles and User Permissions) decide which chapters the caller sees.

These tests run the call the JS actually makes: they read ``doctype``, ``fields`` and the
filter key out of ``chapter_role.js`` and execute them through ``frappe.client.get_list`` as a
scratch user, so a drift in the JS is a drift in the test.
"""

import json
import os
import re

import frappe
from frappe.client import get_list

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

_JS_3842 = os.path.join(os.path.dirname(__file__), "..", "verenigingen", "doctype", "chapter_role", "chapter_role.js")
_CBM_JSON_3842 = os.path.join(
    os.path.dirname(__file__), "..", "verenigingen", "doctype", "chapter_board_member", "chapter_board_member.json"
)


def _button_call_args_3842(role_name):
    """The args of the get_list call inside the 'View Chapters Using This Role' handler."""
    with open(_JS_3842) as fh:
        js = fh.read()
    block = js.split("View Chapters Using This Role", 1)[1].split("callback(r)", 1)[0]
    doctype = re.search(r"doctype:\s*'([^']+)'", block).group(1)
    fields = re.findall(r"'([^']+)'", re.search(r"fields:\s*\[([^\]]*)\]", block).group(1))
    filter_key = re.search(r"filters:\s*\{\s*'?([\w.]+)'?\s*:\s*frm\.doc\.name", block).group(1)
    return {
        "doctype": doctype,
        "fields": fields,
        "filters": {filter_key: role_name},
        "limit_page_length": 0,
    }


class TestChapterRoleViewChapters3842(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.chapter_a = self.create_chapter(chapter_name=f"TEST ViewRole A {self.uid}")
        self.chapter_b = self.create_chapter(chapter_name=f"TEST ViewRole B {self.uid}")
        self.role_name = f"Test ViewRole {self.uid}"
        self.other_role_name = f"Test ViewRole Other {self.uid}"
        self.seat_a = self.create_test_board_member(self.chapter_a.name, role_name=self.role_name)
        self.seat_b = self.create_test_board_member(self.chapter_b.name, role_name=self.role_name)
        # Same chapter, a different role: a control for the chapter_role filter itself.
        self.seat_other = self.create_test_board_member(self.chapter_a.name, role_name=self.other_role_name)
        for role in (self.role_name, self.other_role_name):
            self.factory.track_document("Chapter Role", role, priority=3)

    def _call(self, role_name=None):
        return get_list(**_button_call_args_3842(role_name or self.role_name))

    def _restrict_to_chapter_a(self, user):
        with self.as_user("Administrator"):
            up = frappe.get_doc(
                {"doctype": "User Permission", "user": user, "allow": "Chapter", "for_value": self.chapter_a.name}
            ).insert()
        self.factory.track_document("User Permission", up.name, priority=1)

    def test_js_fields_are_real_chapter_board_member_fields(self):
        with open(_CBM_JSON_3842) as fh:
            cbm_fields = {f["fieldname"] for f in json.load(fh)["fields"]}
        args = _button_call_args_3842(self.role_name)
        filter_key = next(iter(args["filters"]))
        self.assertIn(".", filter_key, f"must filter via the parent's child-table field: {args}")
        child_fields = [f.split(".", 1)[1] for f in args["fields"] if "." in f]
        child_fields.append(filter_key.split(".", 1)[1])
        self.assertTrue(child_fields, args)
        self.assertLessEqual(set(child_fields), cbm_fields, args)

    def test_verenigingen_administrator_sees_chapters_seat_holder_and_active_state(self):
        with self.as_admin_role():
            rows = self._call()
        by_chapter = {r["name"]: r for r in rows}
        self.assertEqual(set(by_chapter), {self.chapter_a.name, self.chapter_b.name}, rows)
        row_a = by_chapter[self.chapter_a.name]
        self.assertEqual(row_a["volunteer"], self.seat_a.volunteer)
        self.assertEqual(
            row_a["volunteer_name"], frappe.db.get_value("Volunteer", self.seat_a.volunteer, "volunteer_name")
        )
        self.assertTrue(row_a["volunteer_name"])
        self.assertEqual(row_a["is_active"], 1)

    def test_inactive_seat_reports_inactive(self):
        frappe.db.set_value(
            "Chapter Board Member",
            {"parent": self.chapter_b.name, "chapter_role": self.role_name},
            "is_active",
            0,
        )
        with self.as_admin_role():
            rows = {r["name"]: r for r in self._call()}
        self.assertEqual(rows[self.chapter_b.name]["is_active"], 0)
        self.assertEqual(rows[self.chapter_a.name]["is_active"], 1)

    def test_other_role_seats_are_not_returned(self):
        with self.as_admin_role():
            rows = self._call(self.other_role_name)
        self.assertEqual([r["name"] for r in rows], [self.chapter_a.name], rows)
        self.assertEqual(rows[0]["volunteer"], self.seat_other.volunteer)

    def test_chapter_the_caller_cannot_read_does_not_leak(self):
        email = f"viewrole.scoped.{self.uid}@test.invalid"
        self.create_test_user(email, roles=["Verenigingen Administrator"])
        self._restrict_to_chapter_a(email)
        with self.as_user(email):
            rows = self._call()
        self.assertEqual([r["name"] for r in rows], [self.chapter_a.name], rows)
        # Control: the same role, unscoped, does see chapter B (so B exists for the wrong fix to find).
        with self.as_admin_role():
            self.assertIn(self.chapter_b.name, [r["name"] for r in self._call()])

    def test_caller_without_chapter_read_gets_no_rows(self):
        # System Manager can open a Chapter Role form but has no DocPerm on Chapter.
        with self.as_role(["System Manager"]):
            self.assertFalse(frappe.has_permission("Chapter", "read"))
            with self.assertRaises(frappe.PermissionError):
                self._call()
