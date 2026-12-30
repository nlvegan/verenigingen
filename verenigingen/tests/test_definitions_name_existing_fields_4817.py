"""Shipped definitions must not name a DocType or field that does not exist (#4817).

Frappe does not complain about a Link to a DocType that does not exist until a row holds a value,
nor about a `fetch_from` that starts at something other than a Link field or ends at a field the
linked DocType does not have. The sweep reads our JSON files, and stock definitions for other apps'
DocTypes, so neither an unmigrated site nor a site's own fields and DocTypes change the outcome.

The two save tests pin when the code sets Member.membership_status and Chapter.department. They
passed in the same form while the dead `fetch_from` was still there: it never set either field.
"""

import glob
import json
import os

import frappe
from frappe.model import default_fields
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

APP_4817 = frappe.get_app_path("verenigingen")


def _load_json_4817(*parts):
    with open(os.path.join(APP_4817, *parts), encoding="utf-8") as f:
        return json.load(f)


def _stock_fields_4817(doctype):
    """Fields a DocType ships with. DocField leaves out Custom Field, so a site's own fields hide nothing."""
    return frappe.get_all("DocField", {"parent": doctype}, ["fieldname", "fieldtype", "options", "fetch_from"])


def _shipped_fields_4817():
    """{DocType: [field, ...]} for our own DocTypes and for the custom fields we ship on others."""
    fields = {}
    for path in glob.glob(os.path.join(APP_4817, "**", "doctype", "*", "*.json"), recursive=True):
        definition = _load_json_4817(path)
        if isinstance(definition, dict) and definition.get("doctype") == "DocType":
            fields[definition["name"]] = definition["fields"]
    for path in glob.glob(os.path.join(APP_4817, "fixtures", "*custom_field*.json")):
        for row in _load_json_4817(path):
            fields.setdefault(row["dt"], []).append(row)
    return fields


def _dangling_definitions_4817(fields_by_doctype):
    """Yield (DocType, fieldname, what it names) for a Link or fetch_from that leads nowhere."""

    def fields_of(doctype):
        fields = fields_by_doctype.get(doctype, [])
        if all("dt" in df for df in fields):  # nothing but custom fields: another app's DocType
            fields = [*_stock_fields_4817(doctype), *fields]
        return {df["fieldname"]: df for df in fields if df.get("fieldname")}

    for doctype, fields in fields_by_doctype.items():
        own = fields_of(doctype)
        for df in fields:
            options = df.get("options")
            if df["fieldtype"] == "Link" and not (
                options in fields_by_doctype or frappe.db.exists("DocType", {"name": options, "custom": 0})
            ):
                yield doctype, df["fieldname"], options
            if fetch_from := df.get("fetch_from"):
                source, _dot, target = fetch_from.partition(".")
                link = own.get(source, {})
                # The DocType behind a Dynamic Link differs per row, so only its first half can be checked.
                if link.get("fieldtype") != "Dynamic Link" and not (
                    link.get("fieldtype") == "Link"
                    and (target in fields_of(link["options"]) or target in ("name", *default_fields))
                ):
                    yield doctype, df["fieldname"], fetch_from


class TestDefinitionsNameExistingFields4817(EnhancedTestCase):
    def test_every_link_and_fetch_from_leads_somewhere(self):
        self.assertEqual(sorted(_dangling_definitions_4817(_shipped_fields_4817())), [])

    def test_the_sweep_reports_each_kind_and_nothing_else(self):
        """Control: each broken shape is reported, a valid Link and fetch are not."""
        fields = [
            {"fieldname": "bad_link", "fieldtype": "Link", "options": "No Such DocType 4817"},
            {"fieldname": "no_dot", "fieldtype": "Link", "options": "Department", "fetch_from": "name"},
            {"fieldname": "no_field", "fieldtype": "Data", "fetch_from": "no_such_field_4817.status"},
            {"fieldname": "no_target", "fieldtype": "Data", "fetch_from": "good_link.no_such_field_4817"},
            {"fieldname": "good_link", "fieldtype": "Link", "options": "Member"},
            {"fieldname": "good_fetch", "fieldtype": "Data", "fetch_from": "good_link.full_name"},
        ]
        self.assertEqual(
            {found[1] for found in _dangling_definitions_4817({"Member Contact Request": fields})},
            {"bad_link", "no_dot", "no_field", "no_target"},
        )

    def test_a_sites_own_field_or_doctype_does_not_hide_a_dead_definition(self):
        """Probe shortcut: rows written by db_insert, so no column or table is made; both are rolled back."""
        frappe.get_doc(
            {
                "doctype": "Custom Field",
                "name": "Member-own_link_4817",
                "dt": "Member",
                "fieldname": "own_link_4817",
                "fieldtype": "Link",
                "options": "User",
            }
        ).db_insert()
        frappe.get_doc(
            {"doctype": "DocType", "name": "Own DocType 4817", "module": "Custom", "custom": 1}
        ).db_insert()
        frappe.clear_cache(doctype="Member")
        self.addCleanup(frappe.clear_cache, doctype="Member")
        self.assertTrue(frappe.get_meta("Member").has_field("own_link_4817"))

        member_fields = [
            *_stock_fields_4817("Member"),
            {"fieldname": "dead_fetch", "fieldtype": "Data", "fetch_from": "own_link_4817.full_name"},
            {"fieldname": "dead_link", "fieldtype": "Link", "options": "Own DocType 4817"},
        ]
        self.assertEqual(
            {found[1] for found in _dangling_definitions_4817({"Member": member_fields})},
            {"dead_fetch", "dead_link"},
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
