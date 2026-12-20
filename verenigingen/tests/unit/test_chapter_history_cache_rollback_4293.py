"""#4293: the chapter-history dedupe cache must not outlive the write it remembers.

``add_membership_history`` remembers a written key in ``frappe.local.chapter_history_cache`` and
answers a bare ``True`` for it without touching the DB. A rollback (a savepoint in production, the
test rollback in a test process, which is ONE request) undoes the row but not the remembered key,
so the same (member, chapter, type, status, date) written again was silently dropped.
"""

import frappe
from frappe.utils import nowdate

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.chapter_membership_history_manager import ChapterMembershipHistoryManager as Manager


class TestChapterHistoryCacheRollback4293(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        frappe.local.chapter_history_cache = set()
        self.member = self.create_test_member()
        self.chapter = self.create_test_chapter()

    def _write_history_4293(self):
        return Manager.add_membership_history(
            member_id=self.member.name,
            chapter_name=self.chapter.name,
            assignment_type="Member",
            start_date=nowdate(),
        )

    def _history_rows_4293(self):
        return frappe.db.count(
            "Chapter Membership History", {"parent": self.member.name, "chapter_name": self.chapter.name}
        )

    def test_a_write_rolled_back_to_a_savepoint_can_be_written_again(self):
        frappe.db.savepoint("hist4293")
        self.assertTrue(self._write_history_4293())
        self.assertEqual(self._history_rows_4293(), 1)
        frappe.db.rollback(save_point="hist4293")
        self.assertEqual(self._history_rows_4293(), 0, "precondition: the rollback must have removed the row")

        self.assertTrue(self._write_history_4293())

        self.assertEqual(self._history_rows_4293(), 1, "the second write was swallowed by the stale dedupe cache")

    def test_an_older_row_of_another_status_does_not_vouch_for_a_rolled_back_key(self):
        # Pins every field of the existence filter: a row with the same parent, chapter, type and
        # start_date but another status must not make the rolled-back Active key look still written.
        older = Manager.add_membership_history(
            member_id=self.member.name,
            chapter_name=self.chapter.name,
            assignment_type="Member",
            start_date=nowdate(),
            status="Inactive",
        )
        self.assertTrue(older)
        frappe.db.savepoint("hist4293b")
        self.assertTrue(self._write_history_4293())
        frappe.db.rollback(save_point="hist4293b")

        self.assertTrue(self._write_history_4293())

        self.assertTrue(
            frappe.db.exists(
                "Chapter Membership History",
                {"parent": self.member.name, "chapter_name": self.chapter.name, "status": "Active"},
            ),
            "the Active write was swallowed: the older Inactive row vouched for the stale key",
        )

    def test_a_cached_key_of_a_member_that_no_longer_exists_is_not_a_success(self):
        self.assertTrue(self._write_history_4293())
        frappe.delete_doc("Member", self.member.name, force=True)

        self.assertFalse(self._write_history_4293(), "a stale cache hit reported success for a deleted member")

    def test_a_genuine_repeat_in_the_same_request_is_still_deduped_without_reloading(self):
        self.assertTrue(self._write_history_4293())
        calls = []
        real = Manager._with_doc.__func__

        def spy(cls, *a, **k):
            calls.append(a)
            return real(cls, *a, **k)

        Manager._with_doc = classmethod(spy)
        try:
            self.assertTrue(self._write_history_4293())
        finally:
            Manager._with_doc = classmethod(real)

        self.assertEqual(self._history_rows_4293(), 1)
        self.assertEqual(calls, [], "a verified cache hit must not go through the locked write path")
