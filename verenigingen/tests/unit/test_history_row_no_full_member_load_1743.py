"""#1743: appending one chapter_membership_history row must not load the whole Member.

``BaseHistoryManager._with_doc`` used to ``frappe.get_doc("Member", ...)`` -- every child
table -- after taking the FOR UPDATE lock, only for the callback to append one row to one
child table. The lock (#469/#436) must still be taken BEFORE any read of the row or of the
child table, and the write must still go through ``safe_child_table_update``.
"""

import frappe
from frappe.model.document import Document

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.chapter_membership_history_manager import ChapterMembershipHistoryManager


class TestHistoryRowDoesNotLoadFullMember1743(VereningingenTestCase):
    def _history_write(self, member, chapter, **extra):
        return ChapterMembershipHistoryManager.add_membership_history(
            member_id=member.name,
            chapter_name=chapter.name,
            assignment_type="Member",
            start_date=frappe.utils.nowdate(),
            **extra,
        )

    def _count_member_loads(self, fn):
        """Return (result, number of Member full loads, number of Member children loads)."""
        loads = {"doc": 0, "children": 0}
        real_load, real_children = Document.load_from_db, Document.load_children_from_db

        def load_from_db(doc, *a, **k):
            if doc.doctype == "Member":
                loads["doc"] += 1
            return real_load(doc, *a, **k)

        def load_children_from_db(doc, *a, **k):
            if doc.doctype == "Member":
                loads["children"] += 1
            return real_children(doc, *a, **k)

        Document.load_from_db, Document.load_children_from_db = load_from_db, load_children_from_db
        try:
            result = fn()
        finally:
            Document.load_from_db, Document.load_children_from_db = real_load, real_children
        return result, loads["doc"], loads["children"]

    def test_the_history_row_is_written_without_a_full_member_load(self):
        member = self.create_test_member()
        chapter = self.create_test_chapter()
        # Warm the meta / table-columns caches so the counts below measure loads only.
        frappe.get_meta("Member")
        frappe.get_meta("Chapter Membership History")

        wrote, member_loads, children_loads = self._count_member_loads(
            lambda: self._history_write(member, chapter)
        )

        self.assertTrue(wrote)
        self.assertTrue(
            frappe.db.exists("Chapter Membership History", {"parent": member.name, "chapter_name": chapter.name}),
            "no history row written, so the load count below proves nothing",
        )
        self.assertEqual(member_loads, 0, "a full Member get_doc was done to append one history row")
        self.assertEqual(children_loads, 0, "every Member child table was loaded to append one row")

    def test_the_row_lock_is_taken_before_the_child_table_is_read(self):
        member = self.create_test_member()
        chapter = self.create_test_chapter()
        frappe.get_meta("Member")
        statements = []
        real_sql = frappe.db.sql

        def recording_sql(query, *a, **k):
            statements.append(str(query))
            return real_sql(query, *a, **k)

        frappe.db.sql = recording_sql
        try:
            self.assertTrue(self._history_write(member, chapter))
        finally:
            del frappe.db.sql  # drop the instance override, back to the class method

        lock = next(
            (i for i, s in enumerate(statements) if "tabMember`" in s and "FOR UPDATE" in s.upper()), None
        )
        read = next(
            (
                i
                for i, s in enumerate(statements)
                if "tabChapter Membership History" in s and s.lstrip().upper().startswith("SELECT")
            ),
            None,
        )
        self.assertIsNotNone(lock, f"no FOR UPDATE on tabMember among {len(statements)} statements")
        self.assertIsNotNone(read, "the existing history rows were never read")
        self.assertLess(lock, read, "the child table was read before the Member row was locked")

    def test_existing_history_rows_survive_the_append(self):
        member = self.create_test_member()
        first, second = self.create_test_chapter(), self.create_test_chapter()
        self.assertTrue(self._history_write(member, first))
        before = frappe.get_all(
            "Chapter Membership History",
            filters={"parent": member.name},
            fields=["name", "chapter_name", "status", "idx"],
            # Same order as `after`. The DocType's default sort is `start_date desc`, and rows written
            # the same day tie, so the database's tie-break decided `before`'s order: reversed in
            # merge group run 48982492110 (shard 8), which failed the prefix comparison below.
            order_by="idx",
        )
        # create_test_member may itself seed rows; what matters is that there are some to lose.
        self.assertGreaterEqual(len(before), 1, "control: a pre-existing row must exist")

        self.assertTrue(self._history_write(member, second))

        after = frappe.get_all(
            "Chapter Membership History",
            filters={"parent": member.name},
            fields=["name", "chapter_name", "status", "idx"],
            order_by="idx",
        )
        self.assertEqual(len(after), len(before) + 1)
        self.assertEqual(after[: len(before)], before, "a pre-existing row was rewritten or dropped")
        self.assertEqual(after[-1].chapter_name, second.name)
        # duplicate guard still reads the existing rows
        self.assertTrue(self._history_write(member, second))
        self.assertEqual(
            frappe.db.count("Chapter Membership History", {"parent": member.name}),
            len(after),
            "the duplicate check no longer sees existing rows",
        )

    def test_the_partial_doc_carries_no_parent_fields(self):
        """Documents the contract: a callback reading a parent field would see None."""
        member = self.create_test_member()
        real_status = frappe.db.get_value("Member", member.name, "status")
        self.assertTrue(real_status, "control: the real row must have a status")
        seen = {}

        def callback(doc):
            seen["status"] = doc.get("status")
            seen["rows"] = len(doc.get(ChapterMembershipHistoryManager.CHILD_TABLE))
            return True

        ChapterMembershipHistoryManager._with_doc(member.name, "probe", callback)
        self.assertIsNone(seen["status"])
        self.assertEqual(
            seen["rows"],
            frappe.db.count("Chapter Membership History", {"parent": member.name}),
        )

    def test_with_the_flag_off_the_full_member_is_still_loaded(self):
        member = self.create_test_member()
        seen = {}

        def callback(doc):
            seen["status"] = doc.get("status")
            return True

        original = ChapterMembershipHistoryManager.CHILD_TABLE_ONLY
        ChapterMembershipHistoryManager.CHILD_TABLE_ONLY = False
        try:
            _, loads, _ = self._count_member_loads(
                lambda: ChapterMembershipHistoryManager._with_doc(member.name, "probe", callback)
            )
        finally:
            ChapterMembershipHistoryManager.CHILD_TABLE_ONLY = original
        self.assertEqual(loads, 1)
        self.assertEqual(seen["status"], frappe.db.get_value("Member", member.name, "status"))
