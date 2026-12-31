"""The mapping guards that stay: nobody maps an administrator profile without holding its roles.

Mapping a Role Profile that carries System Manager or Verenigingen Administrator on a Chapter, a Team
or a Membership Type is refused to anyone who does not hold those roles. (Who is given such a profile
is judged where profiles are turned into roles: see test_admin_profile_held_at_the_sync.)

Probe shortcuts, stated: Team writes are made with ``ignore_permissions`` as the application code that
saves a Team does, so the Team write right of the actor does not decide the outcome. Results are read
back from the database.
"""

import frappe
from frappe.utils import today

from verenigingen.tests.security.test_staff_admin_role_rule import ADMIN, StaffAdminRoleRuleBase

HARMLESS = "Verenigingen Chapter Board Member"
ADMIN_ONLY = {ADMIN, "System Manager"}


class AdminProfileForNewHoldersBase(StaffAdminRoleRuleBase):
    def _admin_roles_held(self, user):
        return ADMIN_ONLY & self._held(user)

    def _goes_through(self, actor, route):
        """Like _try, for the mapping guards that refuse with a validation error."""
        try:
            self._call_as_user(actor, route)
        except (frappe.PermissionError, frappe.ValidationError):
            return False
        return True

    def _seat_row(self, chapter, seat, role=None):
        return {
            "volunteer": seat.volunteer,
            "chapter_role": role or seat.chapter_role,
            "from_date": today(),
            "is_active": 1,
        }


class TestChapterMapping(AdminProfileForNewHoldersBase):
    def setUp(self):
        super().setUp()
        self.chapter = self.create_test_chapter()
        self.seated = self.create_test_board_member(self.chapter.name)

    def test_a_mapping_change_to_the_administrator_profile_is_refused_to_a_board_member(self):
        def route():
            doc = frappe.get_doc("Chapter", self.chapter.name)
            doc.default_board_role_profile = ADMIN
            doc.save()

        self.assertFalse(self._goes_through(self.seated.user, route))
        self.assertNotEqual(
            frappe.db.get_value("Chapter", self.chapter.name, "default_board_role_profile"), ADMIN
        )

    def test_a_role_specific_mapping_to_the_administrator_profile_is_refused_to_a_board_member(self):
        def route(profile):
            def go():
                doc = frappe.get_doc("Chapter", self.chapter.name)
                doc.enable_board_role_specific_profiles = 1
                doc.append(
                    "board_role_specific_profiles",
                    {"chapter_role": self.seated.chapter_role, "role_profile": profile},
                )
                doc.save()

            return go

        self.assertFalse(self._goes_through(self.seated.user, route(ADMIN)))
        self.assertTrue(self._goes_through(self.seated.user, route(HARMLESS)), "control: a harmless profile is mapped")


class TestTeamMapping(AdminProfileForNewHoldersBase):
    def setUp(self):
        super().setUp()
        self.actor = self.personas["volunteer"]

    def _team(self, profile):
        return frappe.get_doc(
            {
                "doctype": "Team",
                "team_name": f"AP team {frappe.generate_hash(length=6)}",
                "status": "Active",
                "team_type": "Project Team",
                "start_date": today(),
                "default_role_profile": profile,
            }
        ).insert()

    def test_a_mapping_change_to_the_administrator_profile_is_refused(self):
        team = self._team(HARMLESS)

        def route():
            doc = frappe.get_doc("Team", team.name)
            doc.default_role_profile = ADMIN
            self._save_as_app_code(doc)

        self.assertFalse(self._goes_through(self.actor, route))
        self.assertEqual(frappe.db.get_value("Team", team.name, "default_role_profile"), HARMLESS)


class TestMembershipTypeProfile(AdminProfileForNewHoldersBase):
    def _set_type_profile(self, actor, profile):
        membership_type = self.create_test_membership_type()

        def route():
            doc = frappe.get_doc("Membership Type", membership_type.name)
            doc.role_profile = profile
            doc.save()

        return self._goes_through(actor, route), membership_type.name

    def test_staff_cannot_point_a_membership_type_at_the_administrator_profile(self):
        went_through, name = self._set_type_profile(self.personas["staff"], ADMIN)
        self.assertFalse(went_through)
        self.assertNotEqual(frappe.db.get_value("Membership Type", name, "role_profile"), ADMIN)

    def test_control_staff_may_point_it_at_a_profile_they_hold(self):
        went_through, name = self._set_type_profile(self.personas["staff"], "Verenigingen Staff")
        self.assertTrue(went_through)
        self.assertEqual(frappe.db.get_value("Membership Type", name, "role_profile"), "Verenigingen Staff")
