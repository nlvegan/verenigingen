# -*- coding: utf-8 -*-
"""
#1596 (maintainer ruling 2026-12-02): any active chapter board seat may READ a Member of its
chapter, but only an Admin (or Membership) seat may WRITE one. A Basic seat used to be granted
write by ``has_member_permission`` because ``get_user_chapter_memberships_cached`` ignores
``Chapter Role.permissions_level``.

Real users, real seats (``create_test_board_member``), ``frappe.has_permission`` and a real
``doc.save()`` as that user. No probe shortcuts for the seat itself; the target member's chapter
row is written by ``add_member_to_test_chapter``. ``Member.notes`` is the field written.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestBasicSeatMemberReadOnly1596(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.chapter = self.create_test_chapter()
        self.other_chapter = self.create_test_chapter()
        self.target = self.create_test_member(first_name="Target", last_name=f"Basic1596{self.uid[:5]}")
        self.target.db_set("status", "Active")
        self.add_member_to_test_chapter(self.target.name, self.chapter.name)
        self.foreign = self.create_test_member(first_name="Foreign", last_name=f"Basic1596{self.uid[:5]}")
        self.foreign.db_set("status", "Active")
        self.add_member_to_test_chapter(self.foreign.name, self.other_chapter.name)

    def _board_seat_1596(self, level, chapter=None):
        return self.create_test_board_member(
            (chapter or self.chapter).name,
            permissions_level=level,
            role_name=f"Test 1596 {level} {self.uid[:6]}",
        )

    def _can(self, user, ptype, member=None):
        return bool(frappe.has_permission("Member", ptype=ptype, doc=(member or self.target).name, user=user))

    def _save_as(self, user, member=None):
        with self.as_user(user):
            doc = frappe.get_doc("Member", (member or self.target).name)
            doc.notes = f"edited by seat {frappe.generate_hash(length=6)}"
            doc.save()

    def test_basic_seat_reads_but_cannot_write(self):
        seat = self._board_seat_1596("Basic")
        self.assertTrue(self._can(seat.user, "read"))
        self.assertFalse(self._can(seat.user, "write"))
        with self.as_user(seat.user):
            self.assertIn(
                self.target.name,
                frappe.get_list("Member", filters={"name": self.target.name}, pluck="name"),
            )
        with self.assertRaises(frappe.PermissionError):
            self._save_as(seat.user)

    def test_financial_seat_reads_and_writes(self):
        """Maintainer ruling 2026-12-03 (on #1596): Financial (treasurer) seats may edit Member
        records alongside Admin. Replaces test_financial_seat_is_read_only_too, which encoded the
        round 1-2 reading (Financial read-only) that the ruling reversed."""
        seat = self._board_seat_1596("Financial")
        self.assertTrue(self._can(seat.user, "read"))
        self.assertTrue(self._can(seat.user, "write"))
        self._save_as(seat.user)
        self.assertTrue(frappe.db.get_value("Member", self.target.name, "notes").startswith("edited by seat"))

    def test_admin_seat_writes(self):
        seat = self._board_seat_1596("Admin")
        self.assertTrue(self._can(seat.user, "read"))
        self.assertTrue(self._can(seat.user, "write"))
        self._save_as(seat.user)
        self.assertTrue(frappe.db.get_value("Member", self.target.name, "notes").startswith("edited by seat"))

    def test_membership_level_seat_writes(self):
        # "Membership" is not a Chapter Role option today (the Select has no such value), so the
        # level is written straight onto the role row; the ruling and the approval gate both
        # name it, and it must keep working if the option is ever added.
        seat = self._board_seat_1596("Admin")
        frappe.db.set_value(
            "Chapter Role", seat.chapter_role, "permissions_level", "Membership", update_modified=False
        )
        frappe.local.cache.pop("verenigingen_board_seat_lookups", None)
        self.assertTrue(self._can(seat.user, "write"))

    def _basic_here_admin_elsewhere_1596(self, elsewhere_level="Admin"):
        """One user: Basic seat on self.chapter (the target's), `elsewhere_level` seat on
        self.other_chapter."""
        seat = self._board_seat_1596("Basic")
        admin_role = f"Test 1596 {elsewhere_level} {self.uid[:6]}"
        if not frappe.db.exists("Chapter Role", admin_role):
            role = frappe.get_doc(
                {
                    "doctype": "Chapter Role",
                    "role_name": admin_role,
                    "permissions_level": elsewhere_level,
                    "is_active": 1,
                }
            )
            role.insert()
            self.factory.track_document("Chapter Role", role.name, priority=3)
        other = frappe.get_doc("Chapter", self.other_chapter.name)
        other.append(
            "board_members",
            {
                "volunteer": seat.volunteer,
                "chapter_role": admin_role,
                "from_date": frappe.utils.today(),
                "is_active": 1,
            },
        )
        other.save()
        frappe.local.cache.pop("verenigingen_board_seat_lookups", None)
        return seat, admin_role

    def test_basic_seat_in_one_chapter_admin_in_another_is_per_chapter(self):
        seat, _ = self._basic_here_admin_elsewhere_1596()
        self.assertFalse(self._can(seat.user, "write", self.target), "Basic in the target's chapter")
        self.assertTrue(self._can(seat.user, "write", self.foreign), "Admin in the foreign member's chapter")

    def test_basic_here_financial_elsewhere_is_refused_here(self):
        seat, _ = self._basic_here_admin_elsewhere_1596("Financial")
        self.assertFalse(self._can(seat.user, "write", self.target), "Basic in the target's chapter")
        self.assertTrue(
            self._can(seat.user, "write", self.foreign), "Financial in the foreign member's chapter"
        )
        with self.assertRaises(frappe.PermissionError):
            self._save_as(seat.user)

    def test_termination_request_does_not_turn_basic_seat_into_write(self):
        """The MTR fallback passes for ANY active seat; it must stay read-only. The seat holder
        keeps an Admin seat elsewhere so the write-chapter list is non-empty (the fallback sits
        inside that branch). The control: write is refused BEFORE the request exists as well, and
        read is still granted AFTER it does."""
        seat, _ = self._basic_here_admin_elsewhere_1596()
        self.assertFalse(self._can(seat.user, "write", self.target), "before the request")
        request = frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": self.target.name,
                "termination_type": "Voluntary",
                "termination_reason": "Test reason",
                "requested_by": frappe.session.user,
                "request_date": frappe.utils.today(),
            }
        )
        request.insert()
        self.factory.track_document("Membership Termination Request", request.name, priority=1)
        self.assertFalse(self._can(seat.user, "write", self.target), "after the request")
        self.assertTrue(self._can(seat.user, "read", self.target))
        with self.assertRaises(frappe.PermissionError):
            self._save_as(seat.user)

    def test_inactive_admin_role_grants_no_write(self):
        seat = self._board_seat_1596("Admin")
        self.assertTrue(self._can(seat.user, "write"), "control: active Admin role writes")
        self.assertTrue(self._can(seat.user, "read"), "control: active Admin role reads")
        frappe.db.set_value("Chapter Role", seat.chapter_role, "is_active", 0, update_modified=False)
        frappe.local.cache.pop("verenigingen_board_seat_lookups", None)
        self.assertFalse(self._can(seat.user, "write"))
        # #2958/#3135 maintainer ruling (2026-11-24): a seat on an inactive Chapter Role is NOT board
        # membership anywhere, so it grants no read either (this line used to expect a read).
        self.assertFalse(self._can(seat.user, "read"))

    def test_no_seat_and_other_chapter_are_refused_alike(self):
        seat = self._board_seat_1596("Admin", chapter=self.other_chapter)
        # Admin seat on ANOTHER chapter: no read, no write on this chapter's member.
        for ptype in ("read", "write"):
            self.assertFalse(self._can(seat.user, ptype), ptype)
        with self.assertRaises(frappe.PermissionError):
            self._save_as(seat.user)

    def test_refusal_channels_match_for_other_chapter_seat_and_seatless_user(self):
        """Existence oracle, scoped to what this change touches: an Admin seat on ANOTHER chapter
        must be refused on the same channels (verdict, message_log growth, exception on save) as
        a user with no seat at all. An unknown name never reaches has_member_permission (Frappe
        raises DoesNotExistError while loading the doc), so that channel is unchanged here."""
        seat = self._board_seat_1596("Admin", chapter=self.other_chapter)
        nobody = self.create_test_user(f"noseat1596-{self.uid[:6]}@example.com", roles=["Verenigingen Member"])
        nobody_email = getattr(nobody, "name", None) or getattr(nobody, "email", nobody)
        outcomes = []
        for user in (seat.user, nobody_email):
            with self.as_user(user):
                before = len(frappe.local.message_log)
                verdict = bool(frappe.has_permission("Member", ptype="write", doc=self.target.name))
                grown = len(frappe.local.message_log) - before
                try:
                    doc = frappe.get_doc("Member", self.target.name)
                    doc.notes = "x"
                    doc.save()
                    raised = None
                except Exception as e:
                    raised = type(e).__name__
            outcomes.append((verdict, grown, raised))
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(outcomes[0][0], False)
        self.assertEqual(outcomes[0][2], "PermissionError")
