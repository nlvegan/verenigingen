"""#3973: add_or_update_entry appends; history tables are oldest first (maintainer ruling 2026-12-17).

Drives the real fee-change manager against a real Member. The old code front-inserted the new
row in memory only, so idx stayed append order until a trim renumbered it. Rows are read back
from the DB by idx, and the cap is lowered to 3 to cross the trim.
"""

import frappe
from frappe.utils import add_to_date, now_datetime

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.member_financial_history_manager import get_fee_change_history_manager


class TestHistoryAppendOrder3973(EnhancedTestCase):
    def _write_fee_changes_3973(self, member, count, cap):
        manager = get_fee_change_history_manager(member)
        manager.max_entries = cap
        base = now_datetime()
        for n in range(count):
            data = {
                "change_date": add_to_date(base, days=n - count),  # row n is newer than row n-1
                "old_dues_rate": 10.0,
                "new_dues_rate": 11.0 + n,
                "change_type": "Manual Adjustment",
                "reason": f"row {n}",
                "changed_by": "Administrator",
            }
            self.assertTrue(manager.add_or_update_entry(data["change_date"], lambda d=data: d, "change_date"))
        return manager

    def _persisted_3973(self, member):
        return frappe.get_all(
            "Member Fee Change History",
            filters={"parent": member.name},
            fields=["reason", "idx"],
            order_by="idx asc",
        )

    def _member_3973(self, suffix):
        member = self.create_test_member(
            first_name=f"Append{suffix}", last_name="Three973", email=f"append3973.{suffix}@example.com"
        )
        member.reload()
        return member

    def test_newer_entries_are_appended_below_the_cap(self):
        member = self._member_3973("under")
        manager = self._write_fee_changes_3973(member, 3, cap=10)
        in_memory = [r.reason for r in manager.doc.fee_change_history]
        self.assertEqual(in_memory, ["row 0", "row 1", "row 2"], "in-memory order must equal append order")
        rows = self._persisted_3973(member)
        self.assertEqual([r.reason for r in rows], ["row 0", "row 1", "row 2"])
        self.assertEqual([r.idx for r in rows], [1, 2, 3])

    def test_order_does_not_change_character_once_the_cap_is_crossed(self):
        member = self._member_3973("over")
        manager = self._write_fee_changes_3973(member, 5, cap=3)
        rows = self._persisted_3973(member)
        self.assertEqual([r.reason for r in rows], ["row 2", "row 3", "row 4"], "newest 3, oldest first")
        self.assertEqual([r.idx for r in rows], [1, 2, 3])
        self.assertEqual([r.reason for r in manager.doc.fee_change_history], [r.reason for r in rows])

    def test_updating_an_existing_entry_keeps_its_position(self):
        member = self._member_3973("upd")
        manager = self._write_fee_changes_3973(member, 3, cap=10)
        first_stamp = next(r.change_date for r in manager.doc.fee_change_history if r.reason == "row 0")
        changed = {
            "change_date": first_stamp,
            "old_dues_rate": 10.0,
            "new_dues_rate": 99.0,
            "change_type": "Manual Adjustment",
            "reason": "row 0 edited",
            "changed_by": "Administrator",
        }
        self.assertTrue(manager.add_or_update_entry(first_stamp, lambda: changed, "change_date"))
        rows = self._persisted_3973(member)
        self.assertEqual([r.reason for r in rows], ["row 0 edited", "row 1", "row 2"])

    def test_without_a_date_field_the_trim_keeps_the_last_rows(self):
        """No date_field: list order is trusted, so the survivors are the LAST N appended."""
        member = self._member_3973("nodate")
        manager = get_fee_change_history_manager(member)
        manager.date_field = None
        manager.max_entries = 3
        base = now_datetime()
        for n in range(5):
            data = {
                "change_date": add_to_date(base, days=n - 5),
                "old_dues_rate": 10.0,
                "new_dues_rate": 11.0 + n,
                "change_type": "Manual Adjustment",
                "reason": f"row {n}",
                "changed_by": "Administrator",
            }
            self.assertTrue(manager.add_or_update_entry(data["change_date"], lambda d=data: d, "change_date"))
        rows = self._persisted_3973(member)
        self.assertEqual([r.reason for r in rows], ["row 2", "row 3", "row 4"])
        self.assertEqual([r.idx for r in rows], [1, 2, 3])
