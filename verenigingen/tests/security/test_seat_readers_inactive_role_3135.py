"""A seat on an INACTIVE Chapter Role is not board membership in the four seat-only readers (#3135 slice A).

Readers: ChapterQueryService.get_user_permissions_optimized, DocumentPortalService
(also the Organization Document controller's rule) and event_contact_campaign ``_is_chapter_board_member``. Each filtered only
``Chapter Board Member.is_active``. Seats are real rows from ``create_test_board_member``; the role is
deactivated through a real Chapter Role save (the Desk path, #2958), not a ``db.set_value`` shortcut.
The "inactive seat" control flips the child row's flag directly (the reader reads that column).
"""

import frappe

from verenigingen.verenigingen.doctype.event_contact_campaign import event_contact_campaign as campaign_module
from verenigingen.services.chapter.chapter_query_service import ChapterQueryService
from verenigingen.services.document.document_portal_service import DocumentPortalService
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestSeatReadersInactiveRole3135(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        run = frappe.generate_hash(length=6)
        self.chapter = self.create_test_chapter(chapter_name=f"TEST 3135 {run}")
        self.live = self.create_test_board_member(self.chapter.name, role_name=f"Seat 3135 live {run}")
        self.dead_role = self.create_test_board_member(
            self.chapter.name, role_name=f"Seat 3135 dead {run}", first_name="Dead"
        )
        self.dead_seat = self.create_test_board_member(
            self.chapter.name, role_name=f"Seat 3135 seat {run}", first_name="Seat"
        )
        role = frappe.get_doc("Chapter Role", self.dead_role_name(self.dead_role))
        role.is_active = 0
        with self.as_user("Administrator"):
            role.save()
        frappe.db.set_value(
            "Chapter Board Member",
            {"parent": self.chapter.name, "volunteer": self.dead_seat.volunteer},
            "is_active",
            0,
        )

    def dead_role_name(self, who):
        return frappe.db.get_value(
            "Chapter Board Member",
            {"parent": self.chapter.name, "volunteer": who.volunteer},
            "chapter_role",
        )

    def _readers(self):
        # The Organization Document controller no longer carries its own reader: it calls the
        # portal's can_upload_to, so the portal reader stands for both.
        portal = DocumentPortalService()
        return {
            "portal": portal._is_chapter_board_member,
            "event_contact_campaign": campaign_module._is_chapter_board_member,
        }

    def _query_service_says(self, who):
        with self.as_user(who.user):
            chapter_doc = frappe.get_doc("Chapter", self.chapter.name)
            return ChapterQueryService().get_user_permissions_optimized(chapter_doc)["is_board_member"]

    def test_active_seat_on_active_role_is_a_board_member(self):
        self.assertEqual(frappe.db.get_value("Chapter Role", self.dead_role_name(self.live), "is_active"), 1)
        for name, reader in self._readers().items():
            with self.subTest(reader=name):
                self.assertTrue(reader(self.live.volunteer, self.chapter.name))
        with self.subTest(reader="chapter_query_service"):
            self.assertTrue(self._query_service_says(self.live))

    def test_active_seat_on_inactive_role_is_not_a_board_member(self):
        self.assertEqual(frappe.db.get_value("Chapter Role", self.dead_role_name(self.dead_role), "is_active"), 0)
        self.assertEqual(
            frappe.db.get_value(
                "Chapter Board Member",
                {"parent": self.chapter.name, "volunteer": self.dead_role.volunteer},
                "is_active",
            ),
            1,
        )
        for name, reader in self._readers().items():
            with self.subTest(reader=name):
                self.assertFalse(reader(self.dead_role.volunteer, self.chapter.name))
        with self.subTest(reader="chapter_query_service"):
            self.assertFalse(self._query_service_says(self.dead_role))

    def test_inactive_seat_is_not_a_board_member(self):
        for name, reader in self._readers().items():
            with self.subTest(reader=name):
                self.assertFalse(reader(self.dead_seat.volunteer, self.chapter.name))
        with self.subTest(reader="chapter_query_service"):
            self.assertFalse(self._query_service_says(self.dead_seat))

    def test_seat_whose_role_row_is_gone_is_not_a_board_member(self):
        """Fail closed: an inner join drops a seat with no Chapter Role row (a LEFT JOIN would admit it)."""
        orphan = self.create_test_board_member(
            self.chapter.name, role_name=f"Seat 3135 gone {frappe.generate_hash(length=6)}", first_name="Gone"
        )
        role_name = self.dead_role_name(orphan)
        # #3480: delete_doc now refuses a role a seat still names, force included. The premise is
        # already-corrupt state, which delete_doc can no longer build, so remove the row raw.
        frappe.db.delete("Chapter Role", {"name": role_name})
        self.assertFalse(frappe.db.exists("Chapter Role", role_name))
        self.assertEqual(
            frappe.db.get_value(
                "Chapter Board Member",
                {"parent": self.chapter.name, "volunteer": orphan.volunteer},
                "is_active",
            ),
            1,
        )
        for name, reader in self._readers().items():
            with self.subTest(reader=name):
                self.assertFalse(reader(orphan.volunteer, self.chapter.name))
        with self.subTest(reader="chapter_query_service"):
            self.assertFalse(self._query_service_says(orphan))
