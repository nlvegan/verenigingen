"""The Membership Termination Request list lists a row if and only if the
per-document read check allows it, for every kind of caller."""

import frappe
from frappe.utils import today

from verenigingen.permissions import get_termination_permission_query
from verenigingen.tests.security.test_permissions_coverage import PermissionsCoverageBase
from verenigingen.utils.constants import Roles

DOCTYPE = "Membership Termination Request"


class TestTerminationListMatchesDocument(PermissionsCoverageBase):
    def setUp(self):
        super().setUp()
        # chapter_b plays the national chapter; board_user sits on chapter_a only.
        self.national_user = self._board_user("national", {self.chapter_b.name: 1})
        self.both_user = self._board_user("both", {self.chapter_a.name: 1, self.chapter_b.name: 1})
        self.ended_user = self._board_user("ended", {self.chapter_b.name: 0})
        self.no_role_user = self._board_user("norole", {self.chapter_b.name: 1}, with_role=False)

        self.lapsed_member = self.create_test_member(
            first_name="Perm", last_name="Lapsed", email=f"perm-lapsed-{self.token}@test.com"
        )
        self._add_member_to_chapter(self.lapsed_member.name, self.chapter_a.name)
        frappe.db.set_value(
            "Chapter Member",
            {"parent": self.chapter_a.name, "member": self.lapsed_member.name},
            "status",
            "Inactive",
        )

        self.requests = {
            "chapter_a": self._request(self.regular_member.name),
            "chapter_b": self._request(self.other_member.name),
            "lapsed_in_a": self._request(self.lapsed_member.name),
        }
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", self.chapter_b.name)

    def _board_user(self, label, seats, with_role=True):
        roles = [Roles.VERENIGINGEN_MEMBER] + ([Roles.CHAPTER_BOARD_MEMBER] if with_role else [])
        user = self.create_test_user(email=f"perm-{label}-{self.token}@test.com", roles=roles)
        member = self.create_test_member(
            first_name="Perm", last_name=label.title(), email=user.name, user=user.name
        )
        volunteer = self.create_test_volunteer(member.name)
        for chapter, is_active in seats.items():
            frappe.get_doc(
                {
                    "doctype": "Chapter Board Member",
                    "parent": chapter,
                    "parenttype": "Chapter",
                    "parentfield": "board_members",
                    "volunteer": volunteer.name,
                    "chapter_role": self.financial_role.name,
                    "from_date": today(),
                    "is_active": is_active,
                }
            ).insert()
        if not with_role:
            # Seating a volunteer grants the role automatically (and a role profile
            # re-applies it on save); drop the row itself.
            frappe.db.delete("Has Role", {"parent": user.name, "role": Roles.CHAPTER_BOARD_MEMBER})
            frappe.clear_cache(user=user.name)
            self.assertNotIn(Roles.CHAPTER_BOARD_MEMBER, frappe.get_roles(user.name))
        return user

    def _request(self, member_name):
        return frappe.get_doc(
            {
                "doctype": DOCTYPE,
                "member": member_name,
                "termination_type": "Voluntary",
                "termination_reason": "list scope test",
                "request_date": today(),
                "requested_by": self.staff_user.name,
                "status": "Draft",
            }
        ).insert()

    def _listed(self, user):
        try:
            names = {r.name for r in frappe.get_list(DOCTYPE, user=user.name, limit_page_length=0)}
        except frappe.PermissionError:
            names = set()  # no read right on the doctype at all: nothing is listed
        return {key for key, doc in self.requests.items() if doc.name in names}

    def _readable(self, user):
        return {
            key
            for key, doc in self.requests.items()
            if frappe.has_permission(DOCTYPE, "read", doc=doc.name, user=user.name)
        }

    def _users(self):
        return {
            "chapter_a_board": self.board_user,
            "national_board": self.national_user,
            "board_of_both": self.both_user,
            "ended_seat": self.ended_user,
            "seat_without_role": self.no_role_user,
            "staff": self.staff_user,
            "plain_member": self.regular_user,
            "no_member_record": self.bare_user,
        }

    def test_list_equals_document_read_for_every_persona(self):
        for label, user in self._users().items():
            with self.subTest(persona=label):
                self.assertEqual(self._listed(user), self._readable(user))

    def test_expected_rows_per_persona(self):
        """Control: the agreement above is not two empty sets."""
        a, b, lapsed = "chapter_a", "chapter_b", "lapsed_in_a"
        users = self._users()
        expected = {
            "chapter_a_board": {a},
            "national_board": {b},
            "board_of_both": {a, b},
            "ended_seat": set(),
            "seat_without_role": set(),
            "staff": {a, b, lapsed},
            "plain_member": set(),
            "no_member_record": set(),
        }
        for label, rows in expected.items():
            with self.subTest(persona=label):
                self.assertEqual(self._listed(users[label]), rows)

    def test_national_setting_alone_grants_no_visibility(self):
        self.assertEqual(self._listed(self.board_user), {"chapter_a"})
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", "")
        self.assertEqual(self._listed(self.board_user), {"chapter_a"})
        self.assertEqual(self._listed(self.national_user), {"chapter_b"})

    def test_condition_without_seat_is_closed(self):
        self.assertEqual(get_termination_permission_query(self.ended_user.name), "1=0")
        self.assertEqual(get_termination_permission_query(self.no_role_user.name), "1=0")
