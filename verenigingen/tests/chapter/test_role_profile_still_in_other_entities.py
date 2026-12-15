"""One shared "is the user still in another entity needing this profile?" hop (#3911, s2_services-18).

``BaseRoleProfileManager.remove_role_profile`` keeps a profile when the leaving user still
holds an ACTIVE seat in another chapter/team that requires it. The Member -> Volunteer ->
child-row lookup used to be copied into both subclasses with different guards; it now lives
in the base and each subclass only configures its active filter (chapter ``is_active=1``,
team ``status='Active'``; unchanged, whether to unify them is a product question).

Rows are created through real Team / Chapter saves and the decision is read from the real
``remove_role_profile`` result (``action == "kept"``). The one exception is the empty-list
guard: ``remove_role_profile`` never passes an empty list (it checks first), so that guard is
exercised on the helper directly and the test says so.
"""

import frappe
from frappe.utils import today

from verenigingen.services.chapter.chapter_role_profile_manager import _chapter_manager
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.team_role_profile_manager import _team_manager


class TestStillInOtherEntities(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.profile = f"RPM Probe {frappe.generate_hash(length=6)}"
        frappe.get_doc(
            {"doctype": "Role Profile", "role_profile": self.profile, "roles": [{"role": "Employee"}]}
        ).insert()
        self.track_doc("Role Profile", self.profile)
        email = f"rpm.{frappe.generate_hash(length=8)}@test.invalid"
        user = self.create_test_user(email)
        self.track_doc("User", user.name)
        member = self.create_test_member(first_name="Rpm", last_name="Probe", email=email, status="Active")
        member.db_set("user", user.name, update_modified=False)
        self.user = user.name
        self.volunteer = self.create_test_volunteer(member=member.name).name

    # ------------------------------------------------------------------ fixtures

    def _rpm3911_team(self):
        from verenigingen.setup import create_default_team_roles

        create_default_team_roles()
        team = frappe.get_doc(
            {
                "doctype": "Team",
                "team_name": f"RPM Team {frappe.generate_hash(length=6)}",
                "status": "Active",
                "team_type": "Project Team",
                "start_date": today(),
                "default_role_profile": self.profile,
                "is_association_wide": 1,
            }
        )
        team.insert()
        self.track_doc("Team", team.name)
        return team

    def _rpm3911_join_team(self, team, status):
        team.append(
            "team_members",
            {"volunteer": self.volunteer, "team_role": "Team Member", "from_date": today(), "status": status},
        )
        team.save()

    def _rpm3911_chapter(self, **kw):
        chapter = self.create_test_chapter(
            chapter_name=f"RPM Chapter {frappe.generate_hash(length=6)}", published=1, **kw
        )
        chapter.db_set("default_board_role_profile", self.profile, update_modified=False)
        return chapter

    def _rpm3911_seat(self, chapter, is_active):
        role = self.create_test_chapter_role()
        self.add_board_member_to_chapter(
            frappe.get_doc("Chapter", chapter.name), self.volunteer, role, is_active=is_active
        )

    # --------------------------------------------------------------------- team

    def test_team_a_seat_with_status_active_in_another_team_keeps_the_profile(self):
        leaving, other = self._rpm3911_team(), self._rpm3911_team()
        self._rpm3911_join_team(leaving, "Active")
        self._rpm3911_join_team(other, "Active")
        result = _team_manager.remove_role_profile(self.user, leaving.name)
        self.assertEqual(result.get("action"), "kept", result)

    def test_team_an_inactive_seat_in_another_team_does_not_keep_the_profile(self):
        leaving, other = self._rpm3911_team(), self._rpm3911_team()
        self._rpm3911_join_team(leaving, "Active")
        self._rpm3911_join_team(other, "Inactive")
        result = _team_manager.remove_role_profile(self.user, leaving.name)
        self.assertTrue(result.get("success"), result)
        self.assertNotEqual(result.get("action"), "kept", result)

    # ------------------------------------------------------------------ chapter

    def test_chapter_an_active_seat_in_another_chapter_keeps_the_profile(self):
        leaving, other = self._rpm3911_chapter(), self._rpm3911_chapter()
        self._rpm3911_seat(leaving, 1)
        self._rpm3911_seat(other, 1)
        result = _chapter_manager.remove_role_profile(self.user, leaving.name)
        self.assertEqual(result.get("action"), "kept", result)

    def test_chapter_an_inactive_seat_in_another_chapter_does_not_keep_the_profile(self):
        leaving, other = self._rpm3911_chapter(), self._rpm3911_chapter()
        self._rpm3911_seat(leaving, 1)
        self._rpm3911_seat(other, 0)
        result = _chapter_manager.remove_role_profile(self.user, leaving.name)
        self.assertTrue(result.get("success"), result)
        self.assertNotEqual(result.get("action"), "kept", result)

    # ------------------------------------------------- empty list: no query at all

    def _rpm3911_empty_list_answer(self, manager):
        """Direct call of the helper: remove_role_profile never reaches it with []."""
        with self.assertQueryCount(0):
            return manager._user_still_in_other_entities(self.user, [])

    def test_team_empty_other_entities_is_false_without_a_query(self):
        self.assertFalse(self._rpm3911_empty_list_answer(_team_manager))

    def test_chapter_empty_other_entities_is_false_without_a_query(self):
        self.assertFalse(self._rpm3911_empty_list_answer(_chapter_manager))
