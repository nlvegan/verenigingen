"""Shipped definitions must not name a DocType or field that does not exist (#4817).

Frappe does not complain about a Link to a DocType that does not exist until a row holds a value,
nor about a `fetch_from` that starts at something other than a Link field (it just never fetches).
The sweep reads the JSON files, so it does not depend on the site being migrated.

The two save tests pin when the code sets Member.membership_status and Chapter.department. They
passed in the same form while the dead `fetch_from` was still there: it never set either field.
"""

import glob
import json
import os

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

APP_4817 = frappe.get_app_path("verenigingen")


def _load_json_4817(*parts):
    with open(os.path.join(APP_4817, *parts), encoding="utf-8") as f:
        return json.load(f)


def _shipped_fields_4817():
    """{DocType: [field, ...]} for our own DocTypes and for the custom fields we ship on others."""
    fields = {}
    for path in glob.glob(os.path.join(APP_4817, "**", "doctype", "*", "*.json"), recursive=True):
        definition = _load_json_4817(path)
        if isinstance(definition, dict) and definition.get("doctype") == "DocType":
            fields.setdefault(definition["name"], []).extend(definition["fields"])
    for row in _load_json_4817("fixtures", "custom_field.json"):
        fields.setdefault(row["dt"], []).append(row)
    return fields


def _dangling_definitions_4817(fields_by_doctype):
    """Yield (DocType, fieldname, what it names) for a Link or fetch_from that leads nowhere."""
    for doctype, fields in fields_by_doctype.items():
        shipped = {df["fieldname"]: df["fieldtype"] for df in fields if df.get("fieldname")}
        for df in fields:
            if df["fieldtype"] == "Link" and not (
                df.get("options") in fields_by_doctype or frappe.db.exists("DocType", df.get("options"))
            ):
                yield doctype, df["fieldname"], df.get("options")
            if fetch_from := df.get("fetch_from"):
                source = fetch_from.split(".")[0]
                fieldtype = shipped.get(source)
                if fieldtype is None and (meta_df := frappe.get_meta(doctype).get_field(source)):
                    fieldtype = meta_df.fieldtype
                if "." not in fetch_from or fieldtype not in ("Link", "Dynamic Link"):
                    yield doctype, df["fieldname"], fetch_from


class TestDefinitionsNameExistingFields4817(EnhancedTestCase):
    def test_every_link_and_fetch_from_leads_somewhere(self):
        self.assertEqual(sorted(_dangling_definitions_4817(_shipped_fields_4817())), [])

    def test_the_sweep_reports_each_kind_and_nothing_else(self):
        """Control: the three shapes that were shipped are reported, a valid Link and fetch are not."""
        fields = [
            {"fieldname": "bad_link", "fieldtype": "Link", "options": "No Such DocType 4817"},
            {"fieldname": "no_dot", "fieldtype": "Link", "options": "Department", "fetch_from": "name"},
            {"fieldname": "no_field", "fieldtype": "Data", "fetch_from": "no_such_field_4817.status"},
            {"fieldname": "good_link", "fieldtype": "Link", "options": "Member"},
            {"fieldname": "good_fetch", "fieldtype": "Data", "fetch_from": "good_link.full_name"},
        ]
        self.assertEqual(
            {found[1] for found in _dangling_definitions_4817({"Member Contact Request": fields})},
            {"bad_link", "no_dot", "no_field"},
        )

    def test_pending_verification_has_the_colour_its_workflow_asked_for(self):
        """The workflow fixture asked for Warning, on a field that is not there; the state itself had none."""
        styles = {row["name"]: row["style"] for row in _load_json_4817("fixtures", "workflow_state.json")}
        self.assertEqual(styles["Pending Verification"], "Warning")

    def test_saving_a_member_sets_membership_status(self):
        member = self.create_test_member(email=f"ms4817.{frappe.generate_hash(length=6)}@test.invalid")
        # Probe shortcut: a wrong stored value, so that only the save can have corrected it.
        frappe.db.set_value("Member", member.name, "membership_status", "Wrong 4817")
        frappe.get_doc("Member", member.name).save()
        self.assertEqual(frappe.db.get_value("Member", member.name, "membership_status"), "Lapsed")

        self.create_test_membership(
            member_name=member.name,
            membership_type_name=self.create_test_membership_type().name,
            start_date=add_days(today(), -10),
            status="Active",
        )
        frappe.db.set_value("Member", member.name, "membership_status", "Wrong 4817")
        frappe.get_doc("Member", member.name).save()
        self.assertEqual(frappe.db.get_value("Member", member.name, "membership_status"), "Active")

    def test_chapter_department_is_set_on_insert_and_status_change_only(self):
        chapter = self.create_test_chapter(chapter_name=f"Dept4817 {frappe.generate_hash(length=6)}")
        department = frappe.db.get_value("Department", {"department_name": chapter.name}, "name")
        self.assertTrue(department, "Chapter.after_insert built no Department")
        self.assertEqual(frappe.db.get_value("Chapter", chapter.name, "department"), department)

        # Empty, and a department someone picked by hand: an ordinary save leaves both as they are.
        for stored in (None, "All Departments"):
            frappe.db.set_value("Chapter", chapter.name, "department", stored)
            frappe.get_doc("Chapter", chapter.name).save()
            self.assertEqual(frappe.db.get_value("Chapter", chapter.name, "department"), stored)

        doc = frappe.get_doc("Chapter", chapter.name)
        self.assertEqual(doc.status, "Active")
        doc.status = "Inactive"
        doc.save()
        self.assertEqual(frappe.db.get_value("Chapter", chapter.name, "department"), department)
