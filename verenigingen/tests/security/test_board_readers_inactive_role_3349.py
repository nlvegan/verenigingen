"""An INACTIVE (or missing) Chapter Role confers nothing in the three remaining board readers (#3349).

``get_user_board_role`` (chapter dashboard page context and the approve gates) and
``ChapterPermissionService._get_user_board_chapters`` / ``_is_user_board_member_of_chapter`` (Chapter
list filter, row-level Chapter permission, board-history access) filtered only
``Chapter Board Member.is_active``. Siblings of #3315; same ruling as #2958/#3183: fail closed.

Callers are real board members seated through ``create_test_board_member``. The role is deactivated
through a real Chapter Role save. Probe shortcut: the "missing role row" control deletes the Chapter
Role row with ``frappe.delete_doc(force=True)``, the state a hard-deleted role leaves behind.
"""

import frappe

from verenigingen.services.chapter.chapter_permission_service import get_chapter_permission_service
from verenigingen.templates.pages.chapter_dashboard import get_user_board_role
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestBoardReadersInactiveRole3349(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        run = frappe.generate_hash(length=6)
        self.chapter = self.create_test_chapter(chapter_name=f"TEST 3349 {run}")
        self.other_chapter = self.create_test_chapter(chapter_name=f"TEST 3349 other {run}")
        self.live = self.create_test_board_member(
            self.chapter.name, role_name=f"Seat 3349 live {run}", first_name="Live"
        )
        self.dead = self.create_test_board_member(
            self.chapter.name, role_name=f"Seat 3349 dead {run}", first_name="Dead"
        )
        self.svc = get_chapter_permission_service()

    def _deactivate_role_3349(self, role_name):
        role = frappe.get_doc("Chapter Role", role_name)
        role.is_active = 0
        with self.as_user("Administrator"):
            role.save()
        self.assertEqual(frappe.db.get_value("Chapter Role", role_name, "is_active"), 0)

    def _seat_3349(self, chapter_name, volunteer, role_name, first=False):
        """Seat ``volunteer`` on ``chapter_name`` with ``role_name``; ``first`` puts it at idx 1."""
        chapter = frappe.get_doc("Chapter", chapter_name)
        row = {
            "volunteer": volunteer,
            "chapter_role": role_name,
            "from_date": frappe.utils.today(),
            "is_active": 1,
        }
        if first:
            chapter.board_members.insert(0, frappe._dict())
            chapter.board_members[0].update(row)
            chapter.board_members[0].doctype = "Chapter Board Member"
            for i, r in enumerate(chapter.board_members, 1):
                r.idx = i
        else:
            chapter.append("board_members", row)
        with self.as_user("Administrator"):
            chapter.save()

    def _role_for_3349(self, who):
        with self.as_user(who.user):
            return get_user_board_role(self.chapter.name)

    def test_live_role_seat_is_admitted(self):
        """Control: a seat on an active role still reads as a board member (a real row exists)."""
        role = self._role_for_3349(self.live)
        self.assertEqual(role["role"], self.live.chapter_role)
        self.assertIn(self.chapter.name, self.svc._get_user_board_chapters(self.live.user))
        self.assertTrue(self.svc._is_user_board_member_of_chapter(self.live.user, self.chapter.name))

    def test_seat_on_inactive_role_confers_nothing(self):
        self.assertIsNotNone(self._role_for_3349(self.dead))
        self._deactivate_role_3349(self.dead.chapter_role)
        self.assertIsNone(self._role_for_3349(self.dead))
        self.assertEqual(self.svc._get_user_board_chapters(self.dead.user), [])
        self.assertFalse(self.svc._is_user_board_member_of_chapter(self.dead.user, self.chapter.name))

    def test_deactivating_one_role_leaves_the_other_holder_alone(self):
        self._deactivate_role_3349(self.dead.chapter_role)
        self.assertIsNotNone(self._role_for_3349(self.live))
        self.assertTrue(self.svc._is_user_board_member_of_chapter(self.live.user, self.chapter.name))

    def test_seat_whose_role_row_is_gone_confers_nothing(self):
        """Fail closed (#3315/#3144): a dangling chapter_role is not 'no restriction'.

        The dangling row is built with a raw delete, not ``delete_doc``: since #3480 a Chapter
        Role still named by a board row cannot be deleted, forced or not, so ``delete_doc`` can
        no longer produce the already-corrupt state this test exists to prove is fail-closed
        (rows written before that guard, or by a raw delete, still carry it).
        """
        frappe.db.delete("Chapter Role", {"name": self.dead.chapter_role})
        self.assertFalse(frappe.db.exists("Chapter Role", self.dead.chapter_role))
        self.assertTrue(
            frappe.db.exists(
                "Chapter Board Member", {"parent": self.chapter.name, "volunteer": self.dead.volunteer}
            ),
            "the seat row must survive for this control to mean anything",
        )
        self.assertIsNone(self._role_for_3349(self.dead))
        self.assertEqual(self.svc._get_user_board_chapters(self.dead.user), [])
        self.assertFalse(self.svc._is_user_board_member_of_chapter(self.dead.user, self.chapter.name))

    def test_dead_seat_sorting_first_does_not_mask_a_live_seat(self):
        """Same volunteer, same chapter: dead-role seat first (idx 1), live-role seat second."""
        self._deactivate_role_3349(self.dead.chapter_role)
        self._seat_3349(self.chapter.name, self.dead.volunteer, self.live.chapter_role)
        first = frappe.get_all(
            "Chapter Board Member",
            filters={"parent": self.chapter.name, "volunteer": self.dead.volunteer},
            fields=["chapter_role", "idx"],
            order_by="idx asc",
        )
        self.assertEqual(
            [r.chapter_role for r in first], [self.dead.chapter_role, self.live.chapter_role], first
        )
        self.assertEqual(self._role_for_3349(self.dead)["role"], self.live.chapter_role)
        self.assertTrue(self.svc._is_user_board_member_of_chapter(self.dead.user, self.chapter.name))

    def test_one_dead_seat_does_not_hide_a_live_seat_elsewhere(self):
        self._deactivate_role_3349(self.dead.chapter_role)
        self._seat_3349(self.other_chapter.name, self.dead.volunteer, self.live.chapter_role)
        self.assertEqual(self.svc._get_user_board_chapters(self.dead.user), [self.other_chapter.name])
        self.assertFalse(self.svc._is_user_board_member_of_chapter(self.dead.user, self.chapter.name))
        self.assertTrue(self.svc._is_user_board_member_of_chapter(self.dead.user, self.other_chapter.name))
