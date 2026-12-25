# -*- coding: utf-8 -*-
"""Contact records are listed and read only by people entitled to them.

Volunteer, team-lead and chapter-board users see their OWN Contact (the one whose ``user`` is
theirs) and may READ a Contact linked to a Member they may already read under the Member rules;
every other Contact is for staff. The check runs through each route a client can use, because
Frappe consults the Contact ``permission_query_conditions`` / ``has_permission`` hooks
differently per route.

Personas are built by the app's own provisioning (``sync_user_role_profile``, a real board
seat, a real Team save). Probe shortcut, stated up front: the Contact rows are inserted directly
(with ``Contact.user``, and for the linked cases a Dynamic Link row to a Member), so the test
controls the exact rows. Every route is filtered/searched by a per-run token so only rows built
here are counted.
"""

import json

import frappe
import frappe.client
import frappe.desk.form.load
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


    # Personas and chapter targets are built on first use: each one is a user, a member, a
    # volunteer and a role-profile sync, and most tests need only some of them.
    _LAZY_PERSONAS = ("plain", "volunteer", "lead", "board", "staff")
    _LAZY_TARGETS = (
        "other_chapter", "in_chapter", "in_volunteer", "in_contact",
        "out_chapter", "out_volunteer", "out_contact", "volunteer_card",
    )

    def __getattr__(self, name):
        if name in self._LAZY_PERSONAS:
            builders = {
                "plain": lambda: self._persona("plain", volunteer=False),
                "volunteer": lambda: self._persona("volunteer"),
                "lead": self._team_lead_persona,
                "board": self._board_persona,
                "staff": self._staff_persona,
            }
            value = self._built_as_administrator(builders[name])
            setattr(self, name, value)
            return value
        if name in self._LAZY_TARGETS:
            self._built_as_administrator(self._build_chapter_targets)
            return self.__dict__[name]
        raise AttributeError(name)

    def _built_as_administrator(self, build):
        """A lazy build can be triggered inside an `as_user` block; fixtures are made as admin."""
        caller = frappe.session.user
        frappe.set_user("Administrator")
        try:
            return build()
        finally:
            frappe.set_user(caller)

    def _board_persona(self):
        seat = self.create_test_board_member(
            self.chapter.name, permissions_level="Basic", role_name=f"Test CL Seat {self.uid[:6]}"
        )
        return self._persona_from_seat(seat)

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

    def _contact_linked_to_member(self, label, member_name):
        doc = frappe.get_doc(
            {
                "doctype": "Contact",
                "first_name": f"{self.token}{label}",
                "email_ids": [{"email_id": f"{label.lower()}.{self.uid}@example.com", "is_primary": 1}],
                "links": [{"link_doctype": "Member", "link_name": member_name}],
            }
        )
        doc.insert()
        self.factory.track_document("Contact", doc.name, priority=2)
        return doc.name

    def _build_chapter_targets(self):
        """A member (with a Volunteer record and a linked Contact) in the board persona's
        chapter, and one in another chapter."""
        self.other_chapter = self.create_test_chapter()
        self.in_chapter = self.create_test_member(first_name="InCh", last_name=f"Cl{self.uid}")
        self.in_chapter.db_set("status", "Active")
        self.add_member_to_test_chapter(self.in_chapter.name, self.chapter.name)
        self.in_volunteer = self.create_test_volunteer(member_name=self.in_chapter.name)
        self.in_contact = self._contact_linked_to_member("InChapterCard", self.in_chapter.name)
        self.out_chapter = self.create_test_member(first_name="OutCh", last_name=f"Cl{self.uid}")
        self.out_chapter.db_set("status", "Active")
        self.add_member_to_test_chapter(self.out_chapter.name, self.other_chapter.name)
        self.out_volunteer = self.create_test_volunteer(member_name=self.out_chapter.name)
        self.out_contact = self._contact_linked_to_member("OutChapterCard", self.out_chapter.name)
        self.volunteer_card = self._contact_linked_to_member("VolunteerOwnCard", self.volunteer.member)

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
        """Control for the whole module: the scoped personas really hold the role, the plain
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
        staff_user, volunteer_contact = self.staff.user, self.volunteer.own_contact
        for route in ("get_list", "client.get_list", "reportview", "search_link"):
            with self.subTest(route=route):
                seen = self._names_seen(staff_user, route)
                self.assertIn(self.foreign_contact, seen)
                self.assertIn(volunteer_contact, seen)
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

    # ------------------------------------------------------------------ rewriting Member.contact

    def _save_member_contact_as(self, persona, contact):
        """The caller points the `contact` field of their OWN Member at `contact`, as a real save."""
        with self.as_user(persona.user):
            member = frappe.get_doc("Member", persona.member)
            member.contact = contact
            member.save()

    def test_pointing_own_member_at_a_foreign_contact_does_not_widen_scope(self):
        for label in ("volunteer", "lead", "board"):
            persona = getattr(self, label)
            with self.subTest(persona=label):
                self._save_member_contact_as(persona, self.foreign_contact)
                self.assertEqual(frappe.db.get_value("Member", persona.member, "contact"), self.foreign_contact)
                for route in ("get_list", "client.get_list", "reportview", "search_link"):
                    self.assertNotIn(self.foreign_contact, self._names_seen(persona.user, route), route)
                self.assertFalse(self._doc_read_allowed(persona.user, self.foreign_contact))
                with self.as_user(persona.user):
                    with self.assertRaises(frappe.PermissionError):
                        frappe.client.get("Contact", self.foreign_contact)
                    with self.assertRaises(frappe.PermissionError):
                        frappe.get_doc("Contact", self.foreign_contact).save()
                self.assertIn(persona.own_contact, self._names_seen(persona.user, "get_list"))

    # ------------------------------------------------------------------ other ways to widen scope

    def test_a_scoped_user_cannot_take_over_or_create_a_contact(self):
        for label in ("volunteer", "lead", "board"):
            persona = getattr(self, label)
            with self.subTest(persona=label):
                with self.as_user(persona.user):
                    foreign = frappe.get_doc("Contact", self.foreign_contact)
                    foreign.user = persona.user
                    with self.assertRaises(frappe.PermissionError):
                        foreign.save()
                    foreign = frappe.get_doc("Contact", self.foreign_contact)
                    foreign.append("links", {"link_doctype": "Member", "link_name": persona.member})
                    with self.assertRaises(frappe.PermissionError):
                        foreign.save()
                    claim = frappe.get_doc(
                        {
                            "doctype": "Contact",
                            "first_name": f"{self.token}Claim{label}",
                            "user": persona.user,
                            "email_ids": [{"email_id": f"foreign.{self.uid}@example.com", "is_primary": 1}],
                        }
                    )
                    with self.assertRaises(frappe.PermissionError):
                        claim.insert()
                self.assertNotIn(self.foreign_contact, self._names_seen(persona.user, "get_list"))
                self.assertEqual(frappe.db.get_value("Contact", self.foreign_contact, "user"), None)

    def _contact_with_login_email(self, label, login, user=None):
        """A Contact whose primary e-mail is `login`; `user` stays what the caller passes."""
        doc = frappe.get_doc(
            {
                "doctype": "Contact",
                "first_name": f"{self.token}{label}",
                "user": user,
                "email_ids": [{"email_id": login, "is_primary": 1}],
            }
        )
        doc.insert()
        self.factory.track_document("Contact", doc.name, priority=2)
        return doc.name

    def test_a_contact_sharing_only_the_login_email_is_not_the_users_own(self):
        """Ownership is `Contact.user`, never the e-mail address. One Contact has the persona's
        login as primary e-mail and no user; another has it and belongs to somebody else. Neither
        is listed, counted, readable or writable. Control: the persona's own Contact (user set) is."""
        for label in ("volunteer", "lead", "board"):
            persona = getattr(self, label)
            unowned = self._contact_with_login_email(f"NoUser{label}", persona.user)
            owned_by_other = self._contact_with_login_email(f"Other{label}", persona.user, user=self.staff.user)
            with self.subTest(persona=label):
                for route in ("get_list", "client.get_list", "reportview", "search_link"):
                    seen = self._names_seen(persona.user, route)
                    self.assertIn(persona.own_contact, seen, route)
                    self.assertNotIn(unowned, seen, route)
                    self.assertNotIn(owned_by_other, seen, route)
                with self.as_user(persona.user):
                    frappe.clear_cache(user=persona.user)
                    counted = frappe.client.get_count(
                        "Contact", filters={"first_name": ["like", f"{self.token}%"]}
                    )
                    for contact in (unowned, owned_by_other):
                        for ptype in ("read", "write"):
                            self.assertFalse(
                                frappe.has_permission("Contact", ptype, doc=contact, user=persona.user),
                                (contact, ptype),
                            )
                self.assertEqual(
                    counted,
                    len(self._names_seen(persona.user, "get_list")),
                    "the count must match the listed rows and so leave out both look-alikes",
                )

    def test_linking_own_contact_to_an_unreadable_member_exposes_nothing_else(self):
        """The board persona may write its own Contact. A link row to a Member of another chapter
        does not make that member's Contact readable."""
        with self.as_user(self.board.user):
            own = frappe.get_doc("Contact", self.board.own_contact)
            own.append("links", {"link_doctype": "Member", "link_name": self.out_chapter.name})
            own.save()
        seen = self._names_seen(self.board.user, "get_list")
        self.assertNotIn(self.out_contact, seen)
        self.assertIn(self.in_contact, seen)  # control: the in-chapter card is still listed

    # ------------------------------------------------------------------ Contacts of readable members

    def _volunteer_form_cards(self, user, volunteer):
        with self.as_user(user):
            frappe.clear_cache(user=user)
            frappe.desk.form.load.getdoc("Volunteer", volunteer)
            onload = frappe.response.docs[0].get("__onload") or {}
            return {row["name"] for row in onload.get("contact_list") or []}

    def test_board_member_sees_the_contact_card_of_a_chapter_members_volunteer_form(self):
        self.assertIn(self.in_contact, self._volunteer_form_cards(self.board.user, self.in_volunteer.name))

    def test_board_member_gets_no_card_for_another_chapters_member(self):
        with self.as_user(self.board.user):
            self.assertEqual(
                {row["name"] for row in frappe.get_list(
                    "Contact",
                    filters=[["Dynamic Link", "link_doctype", "=", "Member"],
                             ["Dynamic Link", "link_name", "=", self.out_chapter.name],
                             ["Dynamic Link", "parenttype", "=", "Contact"]],
                    fields=["name"])},
                set(),
            )
        for route in ("get_list", "client.get_list", "reportview", "search_link"):
            with self.subTest(route=route):
                self.assertNotIn(self.out_contact, self._names_seen(self.board.user, route))
        self.assertFalse(self._doc_read_allowed(self.board.user, self.out_contact))

    def test_linked_contact_routes_agree_with_the_form_and_stay_read_only(self):
        for route in ("get_list", "client.get_list", "reportview", "search_link"):
            with self.subTest(route=route):
                self.assertIn(self.in_contact, self._names_seen(self.board.user, route))
        self.assertTrue(self._doc_read_allowed(self.board.user, self.in_contact))
        with self.as_user(self.board.user):
            self.assertEqual(frappe.client.get("Contact", self.in_contact)["name"], self.in_contact)
            self.assertFalse(frappe.has_permission("Contact", "write", doc=self.in_contact))
            doc = frappe.get_doc("Contact", self.in_contact)
            doc.middle_name = "Edited"
            with self.assertRaises(frappe.PermissionError):
                doc.save()

    def test_volunteer_and_lead_get_what_the_member_rules_give_them(self):
        """A select-only user lists the Contacts linked to their own Member and to no other."""
        for label in ("volunteer", "lead"):
            persona = getattr(self, label)
            with self.subTest(persona=label):
                self.assertNotIn(self.in_contact, self._names_seen(persona.user, "get_list"))
                self.assertNotIn(self.out_contact, self._names_seen(persona.user, "get_list"))
        self.assertIn(self.volunteer_card, self._names_seen(self.volunteer.user, "get_list"))
        self.assertNotIn(self.volunteer_card, self._names_seen(self.lead.user, "get_list"))

    # ------------------------------------------------------------------ get_value and refusals

    def test_get_value_returns_only_a_readable_contacts_email(self):
        for label in ("volunteer", "lead", "board"):
            persona = getattr(self, label)
            with self.subTest(persona=label):
                with self.as_user(persona.user):
                    frappe.clear_cache(user=persona.user)
                    foreign = frappe.client.get_value("Contact", "email_id", {"name": self.foreign_contact})
                    own = frappe.client.get_value("Contact", "email_id", {"name": persona.own_contact})
                self.assertFalse(foreign and foreign.get("email_id"))
                self.assertTrue(own and own.get("email_id"))

    def _refusal_shape(self, user, call, name):
        errors_before = frappe.db.count("Error Log")
        with self.as_user(user):
            frappe.clear_cache(user=user)
            logged_before = len(frappe.local.message_log)
            try:
                call(name)
            except Exception as exc:
                shape = (type(exc).__name__, str(exc), list(frappe.local.message_log[logged_before:]))
            else:
                shape = ("returned", None, None)
        return shape + (frappe.db.count("Error Log") - errors_before,)

    def test_forbidden_contact_is_refused_without_data_or_error_log_rows(self):
        """The forbidden id raises PermissionError, returns nothing and writes no Error Log row.
        Probe note: the unknown id raises DoesNotExistError on the same routes (Frappe's own
        get_doc behaviour for every doctype); that difference is not changed here."""
        calls = {
            "client.get": lambda n: frappe.client.get("Contact", n),
            "getdoc": lambda n: frappe.desk.form.load.getdoc("Contact", n),
        }
        for label in ("volunteer", "board"):
            persona = getattr(self, label)
            for name, call in calls.items():
                with self.subTest(persona=label, call=name):
                    kind, message, log, errors = self._refusal_shape(persona.user, call, self.foreign_contact)
                    self.assertEqual(kind, "PermissionError")
                    self.assertNotIn(self.token, message + repr(log))
                    self.assertEqual(errors, 0)
