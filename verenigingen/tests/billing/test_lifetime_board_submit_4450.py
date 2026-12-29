"""
#4450: a chapter board member (with the Basic chapter role, the narrowest) who may submit a Membership
ends the earlier type's running schedule by submitting a Lifetime one.

Measured: no elevation is needed. A board member who can reach the Membership at all (a member of
their chapter) also passes the schedule's own document check for that same chapter, so the cancel is
permitted. This test pins that, so a later tightening of either check shows up here.
"""

import frappe
from frappe.utils import today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestLifetimeBoardSubmit4450(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        run = frappe.generate_hash(length=6)
        self.chapter = self.factory.ensure_test_chapter(
            f"Test Chapter {run}", {"short_name": "TST", "country": "Netherlands"}
        )
        self.board = self.create_test_board_member(self.chapter.name, permissions_level="Basic")

    def _member_in_the_chapter(self):
        member = self.create_test_member(
            first_name="Life",
            last_name=f"Board{frappe.generate_hash(length=4)}",
            email=f"life.board.{frappe.generate_hash(length=6)}@test.invalid",
            status="Active",
        )
        frappe.get_doc(
            {
                "doctype": "Chapter Member",
                "parent": self.chapter.name,
                "parenttype": "Chapter",
                "parentfield": "members",
                "member": member.name,
                "chapter_join_date": today(),
                "enabled": 1,
                "status": "Active",
            }
        ).insert()
        return member

    def _lifetime_draft_after_an_annual_term(self):
        """The member's Annual term has ended (probe shortcut: status written directly) and a Lifetime
        membership waits as a draft. Returns (draft name, running schedule name, member name)."""
        member = self._member_in_the_chapter()
        annual = self.create_test_membership_type(amount=24.0, billing_period="Annual")
        lifetime = self.create_test_membership_type(amount=24.0, billing_period="Lifetime")
        first = self.create_test_membership(member_name=member.name, membership_type_name=annual.name)
        running = frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member.name, "is_template": 0, "status": "Active"},
            pluck="name",
        )
        self.assertEqual(len(running), 1, "precondition: the Annual membership has a running schedule")
        frappe.db.set_value("Membership", first.name, "status", "Expired")
        draft = frappe.get_doc(
            {
                "doctype": "Membership",
                "member": member.name,
                "membership_type": lifetime.name,
                "start_date": today(),
                "status": "Active",
            }
        ).insert()
        self.track_doc("Membership", draft.name)
        return draft.name, running[0], member.name

    def test_a_chapter_board_member_submitting_a_lifetime_membership_ends_the_earlier_schedule(self):
        draft, running, _member = self._lifetime_draft_after_an_annual_term()

        with self.as_user(self.board.user):
            frappe.get_doc("Membership", draft).submit()

        self.assertEqual(frappe.db.get_value("Membership", draft, "docstatus"), 1)
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", running, "status"), "Cancelled")
