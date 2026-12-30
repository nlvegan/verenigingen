"""A MijnRood ROLE_ADMIN addition holds the administrator profile back until an administrator confirms it.

The event is a real MijnRood Sync Event applied through the batch worker the approve routes enqueue
(``_batch_approve_and_apply_worker``), in the session of whoever applies it. The team the mapping
points at carries the administrator profile (as "Landelijk Beheer" does). Whoever applies it, an
administrator, a Treasurer, a National Board Member or an unattended run, the place on the team is saved,
the profile is held back and administrators get a ToDo; an administrator then gives it for that account
(the dry run shows it, the grant names it). Existing holders keep their roles.

Probe shortcuts, stated: the role mapping is put in the cache the sync reads (no Settings write); the
worker commits as in production, the harness drains the event row afterwards; the scheduler is
simulated with the job marker Frappe's runner sets.
"""

import json
import random

import frappe
from frappe.utils import now_datetime

from verenigingen.mijnrood_sync.services.event_application.dispatcher import (
    _batch_apply_worker,
)
from verenigingen.mijnrood_sync.services.event_application.volunteer_sync_service import (
    MijnRoodVolunteerSyncService,
)
from verenigingen.tests.security.test_admin_profile_held_at_the_sync import (
    ADMIN,
    ADMIN_ONLY,
    HARMLESS,
    HeldProfileBase,
)


class MijnRoodEventBase(HeldProfileBase):
    def setUp(self):
        super().setUp()
        self.team = self._team(ADMIN)
        self._map_role_admin(self.team.name)

    def _map_direct_role(self, role):
        frappe.cache.set_value(
            "mijnrood_role_mapping",
            {
                "ROLE_ADMIN": {
                    "create_volunteer": True,
                    "add_to_team": False,
                    "default_team": None,
                    "add_to_chapter_board": False,
                    "chapter_role": None,
                    "verenigingen_role": role,
                }
            },
        )

    def _map_role_admin(self, team_name):
        """The role mapping the sync reads (it is cached in Redis); no Settings write, so nothing to restore."""
        frappe.cache.set_value(
            "mijnrood_role_mapping",
            {
                "ROLE_ADMIN": {
                    "create_volunteer": True,
                    "add_to_team": True,
                    "default_team": team_name,
                    "add_to_chapter_board": False,
                    "chapter_role": None,
                    "verenigingen_role": None,
                }
            },
        )
        self.addCleanup(frappe.cache.delete_value, "mijnrood_role_mapping")

    def _role_admin_event(self, member):
        event = frappe.get_doc(
            {
                "doctype": "MijnRood Sync Event",
                "event_type": "Changed",
                "status": "Pending",
                "mijnrood_table": "admin_member",
                "mijnrood_row_id": random.randint(990000, 999999),
                "detected_at": now_datetime(),
                "linked_member": member,
                "old_data": json.dumps({"roles": "[]"}),
                "new_data": json.dumps({"roles": '["ROLE_ADMIN"]'}),
                "changed_fields": json.dumps([{"field": "roles", "old": "[]", "new": '["ROLE_ADMIN"]'}]),
            }
        )
        self._insert_as_app_code(event)
        return event.name

    def _apply_as(self, actor, member):
        """An administrator approves the event; ``actor`` applies it (the batch worker the apply route enqueues)."""
        name = self._role_admin_event(member)
        self._call_as_user(
            self.personas["admin"], lambda: frappe.get_doc("MijnRood Sync Event", name).approve()
        )
        self._call_as_user(actor, lambda: _batch_apply_worker([name], "test"))
        return name

    def _on_team(self, person):
        return frappe.db.exists(
            "Team Member", {"parent": self.team.name, "volunteer": person.volunteer, "status": "Active"}
        )



class TestMijnRoodAdminAddition(MijnRoodEventBase):
    def test_an_administrator_applies_the_event_the_place_is_saved_and_the_profile_is_held(self):
        person = self._person("mrAdmin")
        name = self._apply_as(self.personas["admin"], person.member)
        self.assertEqual(frappe.db.get_value("MijnRood Sync Event", name, "status"), "Applied")
        self.assertTrue(self._on_team(person))
        self.assertFalse(self._admin_held(person.user))
        self.assertTrue(self._todos(person.user))

    def test_the_recalculation_button_then_gives_it(self):
        person = self._person("mrButton")
        self._apply_as(self.personas["admin"], person.member)
        self._grant_as_admin(person.user)
        self.assertLessEqual(ADMIN_ONLY, self._held(person.user))
        self.assertFalse(self._todos(person.user))

    def test_an_event_applied_by_an_administrator_gives_no_account_the_roles(self):
        person = self._person("mrLink")
        other_account = self._staffadmin_user("otheracc", profile="Verenigingen Member")

        def set_account():
            member = frappe.get_doc("Member", person.member)
            member.user = other_account
            member.save()

        self.assertTrue(self._try(self.personas["staff"], set_account))
        self._apply_as(self.personas["admin"], person.member)
        self.assertFalse(self._admin_held(other_account))
        self.assertFalse(self._admin_held(person.user))

    def _applied_by_below_administrator(self, persona):
        person = self._person("mr" + persona)
        name = self._apply_as(self.personas[persona], person.member)
        event = frappe.db.get_value("MijnRood Sync Event", name, ["status", "error_message"], as_dict=True)
        self.assertEqual(event.status, "Applied", event.error_message)
        self.assertTrue(self._on_team(person), "the place on the team is saved")
        self.assertFalse(self._admin_held(person.user))
        self.assertTrue(self._todos(person.user))

    def test_a_treasurer_applies_it_the_place_is_saved_the_profile_is_held(self):
        self._applied_by_below_administrator("treasurer")

    def test_a_national_board_member_applies_it_the_place_is_saved_the_profile_is_held(self):
        self._applied_by_below_administrator("nbm")

    def test_an_unattended_run_saves_the_place_and_holds_the_profile(self):
        person = self._person("mrSched")
        with self._scheduler():
            self._apply_as("Administrator", person.member)
        self.assertTrue(self._on_team(person))
        self.assertFalse(self._admin_held(person.user))
        self.assertTrue(self._todos(person.user))

    def test_the_account_an_event_resolves_to_is_not_given_the_roles(self):
        """Whichever account the member record names when the event is applied, it is told about, not given."""
        person = self._person("mrChain")
        other_account = self._staffadmin_user("otheracc2", profile="Verenigingen Member")

        def set_account():
            member = frappe.get_doc("Member", person.member)
            member.user = other_account
            member.save()

        self.assertTrue(self._try(self.personas["staff"], set_account))
        self._apply_as(self.personas["treasurer"], person.member)
        self.assertFalse(self._admin_held(other_account))
        self.assertEqual(len([t for t in self._todos(other_account) if t.allocated_to == self.personas["admin"]]), 1)

    def test_the_todo_names_the_team_for_this_route_too(self):
        person = self._person("mrText")
        self._apply_as(self.personas["treasurer"], person.member)
        text = next(t.description for t in self._todos(person.user) if t.allocated_to == self.personas["admin"])
        self.assertIn(self.team.name, text)
        self.assertIn("MijnRood sync", text)

    def test_an_existing_holder_keeps_the_roles_after_another_mijnrood_addition(self):
        holder, other = self._person("mrHolder"), self._person("mrOther")
        self._apply_as(self.personas["admin"], holder.member)
        self._grant_as_admin(holder.user)
        self.assertLessEqual(ADMIN_ONLY, self._held(holder.user), "fixture: given by an administrator")
        self._call_as_user(
            self.personas["treasurer"],
            lambda: MijnRoodVolunteerSyncService()._ensure_team_membership(other.member, self.team.name),
        )
        self.assertLessEqual(ADMIN_ONLY, self._held(holder.user))
        self.assertFalse(self._admin_held(other.user))


class TestMijnRoodDirectAdministratorRole(MijnRoodEventBase):
    """A mapping row that names an administrator role directly is held in the same way."""

    ROLES = ("System Manager", ADMIN)

    def _apply_direct(self, actor, role, with_volunteer=True):
        self._map_direct_role(role)
        person = self._person("mrDirect")
        if not with_volunteer:
            frappe.db.delete("Volunteer", person.volunteer)
        name = self._apply_as(actor, person.member)
        return person, name

    def test_the_role_is_held_whoever_applies_and_the_rest_of_the_event_is_applied(self):
        for role in self.ROLES:
            for label, actor in (
                ("administrator", self.personas["admin"]),
                ("treasurer", self.personas["treasurer"]),
                ("Administrator", "Administrator"),
            ):
                with self.subTest(role=role, actor=label):
                    person, name = self._apply_direct(actor, role)
                    event = frappe.db.get_value(
                        "MijnRood Sync Event", name, ["status", "error_message"], as_dict=True
                    )
                    self.assertEqual(event.status, "Applied", event.error_message)
                    self.assertNotIn(role, self._held(person.user))
                    self.assertTrue(self._todos(person.user))

    def test_an_unattended_run_holds_it_too(self):
        with self._scheduler():
            person, _name = self._apply_direct("Administrator", "System Manager")
        self.assertNotIn("System Manager", self._held(person.user))
        self.assertTrue(self._todos(person.user))

    def test_the_text_says_to_give_a_direct_role_on_the_user_form(self):
        person, _name = self._apply_direct(self.personas["treasurer"], ADMIN)
        text = next(t.description for t in self._todos(person.user) if t.allocated_to == self.personas["admin"])
        self.assertIn("User form", text)
        self.assertIn(ADMIN, text)

    def test_a_member_whose_volunteer_is_created_by_the_event_is_held_too(self):
        person, _name = self._apply_direct(self.personas["admin"], ADMIN, with_volunteer=False)
        self.assertNotIn(ADMIN, self._held(person.user))

    def test_control_a_harmless_direct_role_is_given(self):
        person, _name = self._apply_direct(self.personas["admin"], "Verenigingen Auditor")
        self.assertIn("Verenigingen Auditor", self._held(person.user))
        self.assertFalse(self._todos(person.user))


class TestExistingVolunteerWithTeamAndDirectAdministratorRole(MijnRoodEventBase):
    """The volunteer already exists and the mapping row has add_to_team AND a direct administrator role:
    the team path takes over, and the direct role must not be dropped without a word."""

    def _map_team_and_role(self, role):
        team = self._team(HARMLESS)
        frappe.cache.set_value(
            "mijnrood_role_mapping",
            {
                "ROLE_ADMIN": {
                    "create_volunteer": True,
                    "add_to_team": True,
                    "default_team": team.name,
                    "add_to_chapter_board": False,
                    "chapter_role": None,
                    "verenigingen_role": role,
                }
            },
        )

    def _direct_role_todos(self, person, role):
        return [
            t for t in self._todos(person.user) if f"was not given the role {role}." in t.description
        ]

    def test_an_administrator_role_gets_a_todo_and_the_rest_of_the_event_is_applied(self):
        for role in ("System Manager", ADMIN):
            with self.subTest(role=role):
                self._map_team_and_role(role)
                person = self._person("mrExisting")
                name = self._apply_as(self.personas["admin"], person.member)
                event = frappe.db.get_value("MijnRood Sync Event", name, ["status", "error_message"], as_dict=True)
                self.assertEqual(event.status, "Applied", event.error_message)
                self.assertNotIn(role, self._held(person.user))
                todos = self._direct_role_todos(person, role)
                self.assertTrue(todos)
                self.assertIn("User form", todos[0].description)
                self.assertIn("MijnRood role mapping", todos[0].description)

    def test_an_account_that_already_holds_the_role_gets_no_todo(self):
        from verenigingen.utils.user_role_grant import ensure_role_survives_profile_resync

        self._map_team_and_role("System Manager")
        person = self._person("mrHolds")
        ensure_role_survives_profile_resync(person.user, "System Manager")
        self.assertIn("System Manager", self._held(person.user), "fixture: given by hand before the event")
        name = self._apply_as(self.personas["admin"], person.member)
        self.assertEqual(frappe.db.get_value("MijnRood Sync Event", name, "status"), "Applied")
        self.assertFalse(self._direct_role_todos(person, "System Manager"), "nothing was held back")

    def test_control_a_role_that_is_not_an_administrator_role_gets_no_todo(self):
        self._map_team_and_role("Verenigingen Auditor")
        person = self._person("mrExistingHarmless")
        self._apply_as(self.personas["admin"], person.member)
        self.assertFalse(self._todos(person.user))
