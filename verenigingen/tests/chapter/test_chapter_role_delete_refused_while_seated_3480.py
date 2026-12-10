"""#3480: a Chapter Role still named by a Chapter Board Member row cannot be deleted, forced or not.

``force=1`` skips Frappe's link checks, so the row kept a dangling ``chapter_role`` link and
Frappe's link validation then refused EVERY later save of the Chapter. Maintainer ruling
2026-12-01: refuse (like #2745 for a Chapter). The Volunteer half is in #3250.

The guard is Frappe's own link check run unconditionally, so it covers every doctype that links
the role (board rows, Chapter Role Profile Mapping, MijnRood Role Mapping), ended seats included.

Real flows: the seat is added through a Chapter save and the delete is a real ``frappe.delete_doc``.
"""

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase


class TestChapterRoleDeleteRefusedWhileSeated3480(VereningingenTestCase):
    def _seat_3480(self):
        chapter = self.create_test_chapter(
            chapter_name=f"Ch3480 {frappe.generate_hash(length=6)}", postal_codes="5000-5999", published=1
        )
        role = self.create_test_chapter_role()
        member = self.create_test_member(
            first_name="Seat", last_name=f"R{frappe.generate_hash(length=6)}", birth_date="1985-01-01"
        )
        volunteer = self.create_test_volunteer(member_name=member.name)
        self.add_board_member_to_chapter(frappe.get_doc("Chapter", chapter.name), volunteer, role.name)
        return chapter, role

    def test_forced_delete_of_a_seated_role_is_refused_and_the_chapter_stays_saveable(self):
        chapter, role = self._seat_3480()
        self.assertTrue(
            frappe.db.exists("Chapter Board Member", {"parent": chapter.name, "chapter_role": role.name}),
            "control: a board row names the role",
        )

        with self.assertRaises(frappe.LinkExistsError):
            frappe.delete_doc("Chapter Role", role.name, force=1)

        self.assertTrue(frappe.db.exists("Chapter Role", role.name), "the role must survive")
        self.assertTrue(frappe.db.exists("Chapter Board Member", {"parent": chapter.name, "chapter_role": role.name}))
        chapter_doc = frappe.get_doc("Chapter", chapter.name)
        chapter_doc.introduction = "edited"
        chapter_doc.save()  # the symptom: this raised LinkValidationError on a dangling row

    def test_an_ended_seat_still_refuses_the_role_delete(self):
        """Control: an ended (is_active=0) board row is still a reference, so the delete is refused.

        The seat is ended with a direct ``set_value`` on the child row (a probe shortcut: the real
        ending flow is the seat-ending service, which is not what is under test here).
        """
        chapter, role = self._seat_3480()
        row = frappe.db.get_value(
            "Chapter Board Member", {"parent": chapter.name, "chapter_role": role.name}, "name"
        )
        frappe.db.set_value("Chapter Board Member", row, "is_active", 0)
        self.assertEqual(frappe.db.get_value("Chapter Board Member", row, "is_active"), 0, "control: ended")

        with self.assertRaises(frappe.LinkExistsError):
            frappe.delete_doc("Chapter Role", role.name, force=1)
        self.assertTrue(frappe.db.exists("Chapter Role", role.name))

    def test_unforced_delete_of_a_seated_role_is_still_refused(self):
        _chapter, role = self._seat_3480()
        with self.assertRaises(frappe.LinkExistsError):
            frappe.delete_doc("Chapter Role", role.name)
        self.assertTrue(frappe.db.exists("Chapter Role", role.name))

    def test_an_unreferenced_role_still_deletes_under_force(self):
        role = self.create_test_chapter_role()
        self.assertFalse(frappe.db.exists("Chapter Board Member", {"chapter_role": role.name}), "control")
        frappe.delete_doc("Chapter Role", role.name, force=1)
        self.assertFalse(frappe.db.exists("Chapter Role", role.name))

    def test_a_role_deletes_once_its_seat_row_is_gone(self):
        chapter, role = self._seat_3480()
        for seat in frappe.get_all("Chapter Board Member", filters={"parent": chapter.name}, pluck="name"):
            frappe.delete_doc("Chapter Board Member", seat, force=True, ignore_permissions=True)
        frappe.delete_doc("Chapter Role", role.name, force=1)
        self.assertFalse(frappe.db.exists("Chapter Role", role.name))
