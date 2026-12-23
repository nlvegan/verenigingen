# -*- coding: utf-8 -*-
"""Contact records are listed and read only by people entitled to them.

A user provisioned as a volunteer, team lead or chapter board member carries the HR
self-service role, and that role grants ``select`` on Contact at user-type level. Those
personas may see their OWN Contact; every other Contact is for staff only. The check is run
through each route a browser or API client can use, because Frappe consults the Contact
``permission_query_conditions`` / ``has_permission`` hooks differently per route.

Personas are built by the app's own provisioning (``sync_user_role_profile``, a real board
seat, a real Team save); no role is assigned by hand. Probe shortcut, stated up front: the
Contact rows are inserted directly and linked with ``Member.contact`` / ``Contact.user``
(the app's account-creation path does the same two writes), so the test controls the exact
rows. Every route is filtered/searched by a per-run token so only rows built here are counted.
"""

import json

import frappe
import frappe.client
import frappe.desk.reportview
import frappe.desk.search

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.constants import Roles


class TestContactListScopePersonas(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.token = f"ZqCl{self.uid}"
        self.foreign_contact = self._contact("Foreign")
        self.chapter = self.create_test_chapter()

        self.plain = self._persona("plain", volunteer=False)
        self.volunteer = self._persona("volunteer")
        self.lead = self._team_lead_persona()
        seat = self.create_test_board_member(
            self.chapter.name, permissions_level="Basic", role_name=f"Test CL Seat {self.uid[:6]}"
        )
        self.board = self._persona_from_seat(seat)
        self.staff = self._staff_persona()

    # ------------------------------------------------------------------ builders

    def _contact(self, label, user=None):
        doc = frappe.get_doc(
            {
                "doctype": "Contact",
                "first_name": f"{self.token}{label}",
                "user": user,
                "email_ids": [{"email_id": f"{label.lower()}.{self.uid}@example.com", "is_primary": 1}],
            }
        )
        doc.insert()
        self.factory.track_document("Contact", doc.name, priority=2)
        return doc.name

    def _link_own_contact(self, member, email, label):
        contact = self._contact(label, user=email)
        frappe.db.set_value("Member", member.name, "contact", contact, update_modified=False)
        return contact

    def _new_user(self, label):
        email = f"cl-{label}-{self.uid}0@example.com"
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": f"Cl{label}",
                "send_welcome_email": 0,
                "enabled": 1,
                "roles": [{"role": "Verenigingen Member"}],
            }
        )
        user.insert()
        self.factory.track_document("User", user.name, priority=2)
        return email

    def _persona(self, label, volunteer=True):
        from verenigingen.services.member.account.user_role_profile_calculator import sync_user_role_profile

        email = self._new_user(label)
        member = self.create_test_member(
            first_name=label.title(), last_name=f"Cl{self.uid}", email=email, birth_date="1990-01-01"
        )
        member.db_set("status", "Active")
        member.db_set("user", email)
        if volunteer:
            self.create_test_volunteer(member_name=member.name)
        sync_user_role_profile(email)
        own = self._link_own_contact(member, email, f"Own{label.title()}")
        return frappe._dict(user=email, member=member.name, own_contact=own)

    def _persona_from_seat(self, seat):
        member = frappe.get_doc("Member", seat.member if isinstance(seat.member, str) else seat.member.name)
        own = self._link_own_contact(member, seat.user, "OwnBoard")
        return frappe._dict(user=seat.user, member=member.name, own_contact=own)

    def _team_lead_persona(self):
        from verenigingen.services.member.account.user_role_profile_calculator import sync_user_role_profile

        persona = self._persona("lead")
        volunteer = frappe.db.get_value("Volunteer", {"member": persona.member}, "name")
        role = frappe.get_doc(
            {
                "doctype": "Team Role",
                "role_name": f"CL Leader {self.uid}",
                "permissions_level": "Basic",
                "is_team_leader": 1,
                "is_unique": 0,
                "is_active": 1,
            }
        ).insert()
        self.factory.track_document("Team Role", role.name, priority=3)
        team = frappe.get_doc(
            {
                "doctype": "Team",
                "team_name": f"CL Team {self.uid}",
                "status": "Active",
                "team_type": "Project Team",
                "start_date": frappe.utils.today(),
                "team_members": [
                    {
                        "volunteer": volunteer,
                        "team_role": role.name,
                        "from_date": frappe.utils.today(),
                        "is_active": 1,
                        "status": "Active",
                    }
                ],
            }
        ).insert()
        self.factory.track_document("Team", team.name, priority=3)
        sync_user_role_profile(persona.user)
        return persona

    def _staff_persona(self):
        from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles

        email = self._new_user("staff")
        grant_matching_role_profiles(email, "Verenigingen Staff")
        return frappe._dict(user=email)

    # ------------------------------------------------------------------ routes

    def _routes(self):
        tok = f"{self.token}%"
        fields = ["name", "first_name", "email_id", "phone", "mobile_no"]

        def reportview():
            frappe.form_dict.clear()
            frappe.form_dict.update(
                doctype="Contact",
                fields=json.dumps(["`tabContact`.`name`", "`tabContact`.`email_id`"]),
                filters=json.dumps([["Contact", "first_name", "like", tok]]),
                start=0,
                page_length=100,
            )
            data = frappe.desk.reportview.get()
            # a caller with no list access gets an empty list rather than the keys/values shape
            return [row[0] for row in data["values"]] if isinstance(data, dict) else []

        return {
            "get_list": lambda: frappe.get_list(
                "Contact", filters={"first_name": ["like", tok]}, fields=fields, pluck=None
            ),
            "client.get_list": lambda: frappe.client.get_list(
                "Contact", filters={"first_name": ["like", tok]}, fields=fields, limit_page_length=0
            ),
            "client.get_value": lambda: frappe.client.get_value(
                "Contact", "email_id", {"first_name": ["like", tok]}
            ),
            "reportview": reportview,
            "search_link": lambda: frappe.desk.search.search_link("Contact", self.token, page_length=100),
        }

    def _names_seen(self, user, route):
        """Contact names (from this test's token set) that `route` returns for `user`."""
        with self.as_user(user):
            frappe.clear_cache(user=user)
            try:
                raw = self._routes()[route]()
            except frappe.PermissionError:
                return set()
        if route == "client.get_value":
            return {"<value>"} if raw else set()
        if route == "reportview":
            return set(raw)
        key = "value" if route == "search_link" else "name"
        return {row[key] for row in raw}

    def _doc_read_allowed(self, user, contact):
        with self.as_user(user):
            frappe.clear_cache(user=user)
            return bool(frappe.has_permission("Contact", "read", doc=contact, user=user))

    # ------------------------------------------------------------------ tests

    def test_personas_carry_the_self_service_grant(self):
        """Control for the whole module: the vulnerable personas really hold the role, the plain
        member and staff do not take that path."""
        for persona in (self.volunteer, self.lead, self.board):
            self.assertIn("Employee Self Service", frappe.get_roles(persona.user), persona.user)
        self.assertNotIn("Employee Self Service", frappe.get_roles(self.plain.user))

    def test_non_staff_personas_do_not_see_a_foreign_contact_on_any_route(self):
        for label in ("volunteer", "lead", "board"):
            persona = getattr(self, label)
            for route in self._routes():
                with self.subTest(persona=label, route=route):
                    seen = self._names_seen(persona.user, route)
                    self.assertNotIn(self.foreign_contact, seen)

    def test_non_staff_personas_still_see_their_own_contact(self):
        """Control: the refusal is scoped, not blanket. Each persona keeps its own Contact."""
        for label in ("volunteer", "lead", "board"):
            persona = getattr(self, label)
            for route in ("get_list", "client.get_list", "reportview"):
                with self.subTest(persona=label, route=route):
                    self.assertIn(persona.own_contact, self._names_seen(persona.user, route))
        # The board role also carries a document-level read row, so its own Contact is readable
        # as a document; the select-only personas never had document read (list access only).
        self.assertTrue(self._doc_read_allowed(self.board.user, self.board.own_contact))

    def test_non_staff_personas_cannot_read_a_foreign_contact_document(self):
        for label in ("volunteer", "lead", "board"):
            with self.subTest(persona=label):
                persona = getattr(self, label)
                self.assertFalse(self._doc_read_allowed(persona.user, self.foreign_contact))
                with self.as_user(persona.user):
                    with self.assertRaises(frappe.PermissionError):
                        frappe.client.get("Contact", self.foreign_contact)

    def test_board_role_alone_is_scoped_without_the_self_service_role(self):
        """The board role has its own Contact read row, independent of the self-service role
        (whose removal from the board profile is planned). Scope must follow either role.
        Probe shortcut: the user is given the role directly; no profile sync is involved."""
        email = f"cl-boardonly-{self.uid}0@example.com"
        user = self.create_test_user(email, roles=["Verenigingen Member", Roles.CHAPTER_BOARD_MEMBER])
        self.assertNotIn("Employee Self Service", frappe.get_roles(user.name))
        member = self.create_test_member(
            first_name="Boardonly", last_name=f"Cl{self.uid}", email=email, birth_date="1990-01-01"
        )
        member.db_set("user", email)
        own = self._link_own_contact(member, email, "OwnBoardOnly")
        for route in ("get_list", "client.get_list", "reportview", "search_link"):
            with self.subTest(route=route):
                seen = self._names_seen(email, route)
                self.assertNotIn(self.foreign_contact, seen)
        self.assertIn(own, self._names_seen(email, "get_list"))
        self.assertFalse(self._doc_read_allowed(email, self.foreign_contact))

    def test_staff_still_sees_every_contact_on_every_route(self):
        for route in ("get_list", "client.get_list", "reportview", "search_link"):
            with self.subTest(route=route):
                seen = self._names_seen(self.staff.user, route)
                self.assertIn(self.foreign_contact, seen)
                self.assertIn(self.volunteer.own_contact, seen)
        self.assertTrue(self._doc_read_allowed(self.staff.user, self.foreign_contact))

    def test_administrator_still_sees_every_contact(self):
        for route in ("get_list", "client.get_list", "reportview"):
            with self.subTest(route=route):
                seen = self._names_seen("Administrator", route)
                self.assertIn(self.foreign_contact, seen)

    def test_plain_member_sees_nothing(self):
        for route in self._routes():
            with self.subTest(route=route):
                seen = self._names_seen(self.plain.user, route)
                self.assertNotIn(self.foreign_contact, seen)
