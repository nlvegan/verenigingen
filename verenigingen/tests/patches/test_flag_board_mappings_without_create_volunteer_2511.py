"""#2511: the patch reports (never rewrites) role mapping rows that add to the board without a Volunteer.

Bad rows are inserted straight into the child table with `db_insert` (probe shortcut, stated): the settings
validator now refuses to save them, which is exactly why a row saved earlier needs reporting. The patch's
`execute` is called directly; nothing here commits, so the class-level rollback removes the rows.
"""

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.patches.v2_2 import flag_board_mappings_without_create_volunteer_2511 as patch

ROLE_BAD = "ROLE_T2511_BAD"
ROLE_VOLUNTEER = "ROLE_T2511_OK"
ROLE_NO_BOARD = "ROLE_T2511_NOBOARD"


def _insert_mapping_row_2511(idx, role, *, board, volunteer):
    frappe.get_doc(
        {
            "doctype": patch.ROW_DOCTYPE,
            "parenttype": patch.SETTINGS,
            "parent": patch.SETTINGS,
            "parentfield": "role_mapping",
            "idx": idx,
            "mijnrood_role": role,
            "label": role,
            "add_to_chapter_board": board,
            "create_volunteer": volunteer,
        }
    ).db_insert()


def _error_logs_2511():
    return frappe.get_all("Error Log", filters={"method": patch.TITLE}, fields=["name", "error"])


class TestFlagBoardMappings2511(FrappeTestCase):
    def setUp(self):
        super().setUp()
        frappe.db.delete(patch.ROW_DOCTYPE, {"parenttype": patch.SETTINGS, "parent": patch.SETTINGS})
        frappe.db.delete("Error Log", {"method": patch.TITLE})
        _insert_mapping_row_2511(1, ROLE_BAD, board=1, volunteer=0)
        _insert_mapping_row_2511(2, ROLE_VOLUNTEER, board=1, volunteer=1)
        _insert_mapping_row_2511(3, ROLE_NO_BOARD, board=0, volunteer=0)

    def test_only_the_board_row_without_volunteer_is_found(self):
        found = [row.mijnrood_role for row in patch.find_offending_rows()]
        self.assertEqual(found, [ROLE_BAD], "the two controls (volunteer=1, board=0) must not be flagged")

    def test_the_patch_logs_the_bad_row_and_not_the_controls(self):
        patch.execute()

        logs = _error_logs_2511()
        self.assertEqual(len(logs), 1)
        self.assertIn(ROLE_BAD, logs[0].error)
        self.assertNotIn(ROLE_VOLUNTEER, logs[0].error)
        self.assertNotIn(ROLE_NO_BOARD, logs[0].error)

    def test_the_patch_does_not_rewrite_the_row(self):
        patch.execute()

        row = frappe.db.get_value(
            patch.ROW_DOCTYPE, {"parent": patch.SETTINGS, "mijnrood_role": ROLE_BAD},
            ["add_to_chapter_board", "create_volunteer"], as_dict=True,
        )
        self.assertEqual((row.add_to_chapter_board, row.create_volunteer), (1, 0))

    def test_the_patch_is_silent_when_no_row_is_bad(self):
        frappe.db.delete(patch.ROW_DOCTYPE, {"parent": patch.SETTINGS, "mijnrood_role": ROLE_BAD})

        patch.execute()

        self.assertEqual(_error_logs_2511(), [])
