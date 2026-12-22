"""#4489: the dead Party Enrichment Queue is deleted, and the patch must remove what an
already-migrated site keeps: the `retry_enrichment` Critical Operation Rule (COR is excluded
from the `fixtures` hook, so the fixture edit prunes nothing) and the DocType row + table
(`bench migrate`'s orphan sweep drops the metadata only, never the data table).

The DocType half builds a throwaway CUSTOM DocType under the dead name (a standard one cannot
be created outside developer mode), so it exercises the table drop for real. That DDL commits
implicitly, hence the rule half is tested apart from it and the DocType test cleans up after
itself. The real standard-DocType path is the `bench migrate` run recorded in the PR body.
"""

import json
from pathlib import Path

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.e_boekhouden.utils.party_resolver import EBoekhoudenPartyResolver
from verenigingen.patches.v2_2 import remove_party_enrichment_queue_critical_operation_rule_4489 as patch
from verenigingen.tests.patches.test_remove_dead_chapter_board_permission_critical_operation_rules import (
    _insert_rule,
)

CONTROL = "zz_4489_live_control_rule"
DEAD_TABLE = "tabParty Enrichment Queue"


def _table_exists():
    return bool(frappe.db.sql("SHOW TABLES LIKE %s", (DEAD_TABLE,)))


class TestPartyEnrichmentQueueIsGone(FrappeTestCase):
    def test_the_dead_symbols_and_doctype_files_are_deleted(self):
        self.assertFalse(hasattr(EBoekhoudenPartyResolver, "add_to_enrichment_queue"))
        self.assertFalse(hasattr(EBoekhoudenPartyResolver, "enrich_provisional_parties"))
        self.assertFalse(hasattr(EBoekhoudenPartyResolver(), "enrichment_queue"))
        doctype_dir = Path(frappe.get_app_path("verenigingen")) / "e_boekhouden" / "doctype"
        self.assertFalse((doctype_dir / "party_enrichment_queue").exists())
        # control: a sibling doctype next to it is still shipped
        self.assertTrue((doctype_dir / "e_boekhouden_settings").exists())

    def test_the_fixture_no_longer_ships_the_row(self):
        fixture = Path(frappe.get_app_path("verenigingen")) / "fixtures" / "critical_operation_rule.json"
        rows = json.loads(fixture.read_text())
        self.assertNotIn("retry_enrichment", {r["name"] for r in rows})
        self.assertNotIn("retry_enrichment", {r["operation_name"] for r in rows})
        self.assertIn("update_mutation_type_field_options", {r["name"] for r in rows})  # control

    def test_the_patch_is_registered_as_a_fragment(self):
        from frappe.modules import patch_handler

        from verenigingen.setup import patch_fragments

        patch_fragments.install()
        self.assertIn(
            "verenigingen.patches.v2_2.remove_party_enrichment_queue_critical_operation_rule_4489",
            patch_handler.get_patches_from_app("verenigingen"),
        )


class TestRemoveDeadEnrichmentRule(FrappeTestCase):
    def setUp(self):
        super().setUp()
        for name in (*patch.DEAD_RULES, CONTROL):
            frappe.db.delete("Critical Operation Rule", {"name": name})
            _insert_rule(name)

    def test_the_rule_name_is_the_operation_name(self):
        self.assertEqual(patch.DEAD_RULES, ["retry_enrichment"])

    def test_removes_the_dead_rule_and_keeps_the_control(self):
        self.assertTrue(frappe.db.exists("Critical Operation Rule", "retry_enrichment"))
        patch._remove_dead_rules()
        self.assertFalse(frappe.db.exists("Critical Operation Rule", "retry_enrichment"))
        self.assertTrue(frappe.db.exists("Critical Operation Rule", CONTROL))

    def test_rule_removal_is_idempotent(self):
        patch._remove_dead_rules()
        patch._remove_dead_rules()
        self.assertFalse(frappe.db.exists("Critical Operation Rule", "retry_enrichment"))
        self.assertTrue(frappe.db.exists("Critical Operation Rule", CONTROL))


class TestRemoveDeadEnrichmentDocType(FrappeTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(patch._remove_dead_doctype)
        patch._remove_dead_doctype()
        frappe.get_doc(
            {
                "doctype": "DocType",
                "name": patch.DEAD_DOCTYPE,
                "module": "E-Boekhouden",
                "custom": 1,
                "fields": [{"fieldname": "party_name", "fieldtype": "Data", "label": "Party Name"}],
                "permissions": [{"role": "System Manager", "read": 1}],
            }
        ).insert(ignore_permissions=True)

    def test_drops_the_doctype_row_and_its_table_and_is_idempotent(self):
        self.assertTrue(frappe.db.exists("DocType", patch.DEAD_DOCTYPE))
        self.assertTrue(_table_exists())

        patch._remove_dead_doctype()

        self.assertFalse(frappe.db.exists("DocType", patch.DEAD_DOCTYPE))
        self.assertFalse(_table_exists())
        patch._remove_dead_doctype()  # second run is a no-op
        self.assertFalse(_table_exists())

    def test_execute_runs_both_halves(self):
        frappe.db.delete("Critical Operation Rule", {"name": "retry_enrichment"})
        _insert_rule("retry_enrichment")
        patch.execute()
        self.assertFalse(frappe.db.exists("Critical Operation Rule", "retry_enrichment"))
        self.assertFalse(frappe.db.exists("DocType", patch.DEAD_DOCTYPE))
        self.assertFalse(_table_exists())
