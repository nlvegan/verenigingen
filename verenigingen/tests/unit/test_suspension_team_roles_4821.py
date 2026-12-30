"""Suspending a member withdraws the roles their teams gave them; restoring gives them back (#4821).

Suspension and restore write the Team Member rows directly, so `Team.on_update`, which recalculates
the role profile when a team is saved, does not run for them.

Every test drives a real entry point (API, bulk API, Member method, termination) and grants the
team's profile through a real Team save. Shortcut, stated: `Member.user` is set with `db.set_value`.
"""

from unittest.mock import patch

import frappe
import MySQLdb
from frappe.core.doctype.user.user import User
from frappe.utils import get_datetime, getdate, today
from rq.timeouts import JobTimeoutException

from verenigingen.api.suspension_api import bulk_suspend_members, suspend_member, unsuspend_member
from verenigingen.permissions import assign_chapter_board_role
from verenigingen.services.member.account import user_role_profile_calculator as calc
from verenigingen.tests.fixtures.driver_lock_fault import db_fault_below, driver_fault, persistent_select_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.integration.test_application_record_approval import ApprovalCase
from verenigingen.tests.support.termination_request import execute_real_termination
from verenigingen.utils.constants import Roles
from verenigingen.utils.project_permissions import has_project_permission_via_team
from verenigingen.verenigingen.doctype.chapter.chapter import Chapter
from verenigingen.verenigingen.doctype.team.team import Team

NOT_RECALCULATED = "were NOT recalculated"


class TeamRoles4821Base(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.expectErrorLog("Termination: role profile", "Role Profile Sync Failed", "Suspension API Exception")
        self.member = self.create_test_member()
        self.user = self.create_test_user(
            f"roles4821-{frappe.generate_hash(length=8)}0@example.com", roles=["Verenigingen Member"]
        ).name
        frappe.db.set_value("Member", self.member.name, "user", self.user)
        self.volunteer = self.create_test_volunteer(member_name=self.member.name)
        self.team_role, self.team_profile = self._role_and_profile("Team")
        self.team = self._team_giving(self.team_profile)

    def _role_and_profile(self, label):
        name = f"{label} 4821 {frappe.generate_hash(length=8)}"
        role = frappe.get_doc({"doctype": "Role", "role_name": name, "desk_access": 1}).insert()
        self.factory.track_document("Role", role.name, priority=1)
        return role.name, self.create_test_role_profile(name, ["Verenigingen Member", role.name]).name

    def _team_giving(self, profile):
        team = self.create_test_team()
        team_doc = frappe.get_doc("Team", team.name)
        team_doc.default_role_profile = profile
        team_doc.save()
        self.create_test_team_member(team.name, self.volunteer.name)
        return team.name

    def _held_roles_4821(self):
        return set(frappe.get_all("Has Role", {"parent": self.user, "parenttype": "User"}, pluck="role"))

    def _held_profiles_4821(self):
        return set(calc.get_user_role_profiles(self.user))

    def _give_role_by_hand(self, role):
        user = frappe.get_doc("User", self.user)
        row = user.append("roles", {"role": role})
        row.db_insert()
        frappe.clear_cache(user=self.user)

    def _result_data_4821(self, result):
        body = result.to_dict() if hasattr(result, "to_dict") else result
        self.assertTrue(body.get("success"), body)
        return body.get("data") or {}

    def _suspend(self, **options):
        return self._result_data_4821(suspend_member(self.member.name, "test 4821", **options))

    def _unsuspend(self):
        return self._result_data_4821(unsuspend_member(self.member.name, "test 4821"))

    def _access_4821(self):
        return self._held_profiles_4821(), self._held_roles_4821()

    def _end_place_by_hand(self):
        team = frappe.get_doc("Team", self.team)
        team.team_members[0].update({"is_active": 0, "status": "Inactive"})
        team.save()

    def _place_is_active(self):
        return bool(frappe.db.get_value("Team Member", {"parent": self.team, "volunteer": self.volunteer.name}, "is_active"))

    def _seat_4821(self, profile):
        """A board seat whose chapter gives ``profile``."""
        chapter = frappe.get_doc("Chapter", self.create_test_chapter().name)
        chapter.default_board_role_profile = profile
        chapter.append("members", {"member": self.member.name, "enabled": 1})
        chapter.append(
            "board_members",
            {
                "volunteer": self.volunteer.name,
                "chapter_role": self.factory.ensure_chapter_role("Board 4821").name,
                "from_date": today(),
                "is_active": 1,
            },
        )
        chapter.save()
        return chapter.name

    def _seat_is_live(self, chapter):
        return bool(
            frappe.db.get_value(
                "Chapter Board Member", {"parent": chapter, "volunteer": self.volunteer.name}, "is_active"
            )
        )

    def _assert_team_access(self, held):
        check = self.assertIn if held else self.assertNotIn
        check(self.team_profile, self._held_profiles_4821())
        check(self.team_role, self._held_roles_4821())


class TestEverySuspensionRoute(TeamRoles4821Base):
    def _assert_withdrawn_and_given_back(self, suspend):
        self._assert_team_access(True)
        before = self._held_profiles_4821(), self._held_roles_4821()
        suspend()
        self._assert_team_access(False)
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "status"), "Suspended")
        self.assertFalse(self._unsuspend().get("partial"))
        self.assertEqual((self._held_profiles_4821(), self._held_roles_4821()), before)

    def test_the_button_keeps_the_account_enabled(self):
        def suspend():
            self.assertFalse(self._suspend(suspend_user=False).get("partial"))
            self.assertEqual(frappe.db.get_value("User", self.user, "enabled"), 1)

        self._assert_withdrawn_and_given_back(suspend)

    def test_the_button_disables_the_account(self):
        def suspend():
            self.assertFalse(self._suspend(suspend_user=True).get("partial"))
            self.assertEqual(frappe.db.get_value("User", self.user, "enabled"), 0)

        self._assert_withdrawn_and_given_back(suspend)

    def test_bulk(self):
        for suspend_user in (False, True):
            with self.subTest(suspend_user=suspend_user):
                self._assert_withdrawn_and_given_back(
                    lambda: self._result_data_4821(
                        bulk_suspend_members([self.member.name], "test 4821", suspend_user=suspend_user)
                    )
                )

    def test_the_member_method(self):
        for suspend_user in (False, True):
            with self.subTest(suspend_user=suspend_user):
                self._assert_withdrawn_and_given_back(
                    lambda: frappe.get_doc("Member", self.member.name).suspend_member(
                        "test 4821", suspend_user=suspend_user
                    )
                )

    def test_without_the_teams_nothing_is_withdrawn(self):
        self._suspend(suspend_user=False, suspend_teams=False)
        self._assert_team_access(True)

    def test_termination(self):
        """A termination that is not disciplinary keeps the account's roles, apart from this."""
        execute_real_termination(self, self.member.name, today())
        self.assertEqual(frappe.db.get_value("User", self.user, "enabled"), 0)
        self._assert_team_access(False)

    def test_termination_through_the_api(self):
        """This route does not touch the volunteer record, so no later step recalculates."""
        from verenigingen.api.termination_api import execute_safe_termination

        result = execute_safe_termination(self.member.name, "Voluntary", today())
        self.assertFalse([e for e in result["errors"] if "role" in e.lower()], result)
        self._assert_team_access(False)


class TestOnlyWhatTheTeamGave(TeamRoles4821Base):
    def test_a_role_and_a_profile_given_by_hand_stay(self):
        hand_role, hand_profile = self._role_and_profile("Hand")
        loose_role, _unused = self._role_and_profile("Loose")
        user = frappe.get_doc("User", self.user)
        user.append("role_profiles", {"role_profile": hand_profile})
        user.save()
        self._give_role_by_hand(loose_role)

        for suspend_user in (False, True):
            with self.subTest(suspend_user=suspend_user):
                self._suspend(suspend_user=suspend_user)
                self._assert_team_access(False)
                self.assertIn(hand_profile, self._held_profiles_4821())
                self.assertLessEqual({hand_role, loose_role, "Verenigingen Member"}, self._held_roles_4821())
                self._unsuspend()
                self._assert_team_access(True)
                self.assertIn(hand_profile, self._held_profiles_4821())
                self.assertLessEqual({hand_role, loose_role}, self._held_roles_4821())

    def test_the_volunteer_profile_stays(self):
        self._suspend(suspend_user=False)
        self.assertEqual(self._held_profiles_4821(), {calc.PROFILE_VOLUNTEER})
        self.assertIn("Verenigingen Volunteer", self._held_roles_4821())

    def test_a_board_seat_keeps_its_profile(self):
        board_role, board_profile = self._role_and_profile("Board")
        self._seat_4821(board_profile)
        # An association-wide team stacks with a seat (#1969), so both are held at once.
        team = frappe.get_doc("Team", self.team)
        team.is_association_wide = 1
        team.save()
        calc.sync_user_role_profile(self.user)
        self._assert_team_access(True)
        self.assertIn(board_profile, self._held_profiles_4821())

        self._suspend(suspend_user=False)

        self._assert_team_access(False)
        self.assertIn(board_profile, self._held_profiles_4821())
        self.assertIn(board_role, self._held_roles_4821())

    def _hold_the_board_role_directly(self):
        """A seat whose own profile lacks the board role, so that role is held directly."""
        chapter = self._seat_4821(self._role_and_profile("Board")[1])
        assign_chapter_board_role(self.user)
        self.assertIn(Roles.CHAPTER_BOARD_MEMBER, self._held_roles_4821())
        self.assertTrue(self._seat_is_live(chapter))
        return chapter

    def test_the_board_role_goes_with_the_seat_and_other_roles_stay(self):
        """Disabling the account ends the seat; a role given by hand must survive that."""
        chapter = self._hold_the_board_role_directly()
        loose_role, _unused = self._role_and_profile("Loose")
        self._give_role_by_hand(loose_role)

        self._suspend(suspend_user=True)
        self.assertFalse(self._seat_is_live(chapter))
        self.assertNotIn(Roles.CHAPTER_BOARD_MEMBER, self._held_roles_4821())
        self.assertIn(loose_role, self._held_roles_4821())

        self._unsuspend()
        self.assertNotIn(Roles.CHAPTER_BOARD_MEMBER, self._held_roles_4821())
        self.assertIn(loose_role, self._held_roles_4821())

    def test_the_board_role_stays_while_the_seat_does(self):
        self.expectErrorLog("Board seats not ended", "Termination: ")
        chapter = self._hold_the_board_role_directly()
        # Mock justified: fault injection: the Chapter save that ends the seat fails
        with patch.object(Chapter, "on_update", side_effect=Exception("late chapter failure")):
            self._suspend(suspend_user=True)
        self.assertTrue(self._seat_is_live(chapter), "premise: the seat could not be ended")
        self.assertIn(Roles.CHAPTER_BOARD_MEMBER, self._held_roles_4821())

    def test_the_board_role_of_somebody_who_is_no_volunteer_stays(self):
        """No board seat ends for them, so nothing withdraws the role."""
        member = self.create_test_member()
        user = self.create_test_user(f"novol4821-{frappe.generate_hash(length=8)}0@example.com").name
        user_doc = frappe.get_doc("User", user)
        user_doc.set("role_profiles", [{"role_profile": self._role_and_profile("Hand")[1]}])
        user_doc.save()
        frappe.db.set_value("Member", member.name, "user", user)
        calc._restore_direct_roles(user, [Roles.CHAPTER_BOARD_MEMBER])
        self.assertFalse(frappe.db.exists("Volunteer", {"member": member.name}), "premise")
        self._result_data_4821(suspend_member(member.name, "test 4821", suspend_user=True))
        self.assertEqual(frappe.db.get_value("User", user, "enabled"), 0)
        self.assertTrue(frappe.db.exists("Has Role", {"parent": user, "role": Roles.CHAPTER_BOARD_MEMBER}))

    def test_a_place_that_ended_before_the_suspension_does_not_come_back(self):
        other_role, other_profile = self._role_and_profile("Other")
        self._team_giving(other_profile)
        first_team = frappe.get_doc("Team", self.team)
        first_team.team_members[0].update({"is_active": 0, "status": "Inactive"})
        first_team.save()
        self._assert_team_access(False)
        self.assertIn(other_role, self._held_roles_4821())

        self._suspend(suspend_user=False)
        self.assertNotIn(other_role, self._held_roles_4821())

        self._unsuspend()
        self._assert_team_access(False)
        self.assertIn(other_role, self._held_roles_4821())
        self.assertIn(other_profile, self._held_profiles_4821())

    def test_a_place_that_ended_after_an_earlier_suspension_does_not_come_back(self):
        self._suspend(suspend_user=False)
        self._unsuspend()
        self._end_place_by_hand()
        self._assert_team_access(False)

        self._suspend(suspend_user=False)
        self._unsuspend()

        self.assertFalse(self._place_is_active())
        self._assert_team_access(False)

    def _set_place_notes(self, notes):
        frappe.db.set_value("Team Member", {"parent": self.team, "volunteer": self.volunteer.name}, "notes", notes)

    def _place_notes(self):
        return frappe.db.get_value("Team Member", {"parent": self.team, "volunteer": self.volunteer.name}, "notes")

    def _activate_place_by_hand(self):
        team = frappe.get_doc("Team", self.team)
        team.team_members[0].update({"is_active": 1, "status": "Active"})
        team.save()

    def test_a_place_that_was_ended_stays_ended(self):
        self._suspend(suspend_user=False)
        self._activate_place_by_hand()
        self._end_place_by_hand()
        self._unsuspend()
        self.assertFalse(self._place_is_active())
        self._assert_team_access(False)

    def test_an_ended_place_stays_ended_with_notes_from_an_older_version(self):
        self._suspend(suspend_user=False)
        notes = self._place_notes()
        self._unsuspend()
        self._end_place_by_hand()
        self._set_place_notes(notes)

        for _cycle in range(2):
            self._suspend(suspend_user=False)
            self._unsuspend()
            self.assertFalse(self._place_is_active())
        self.assertEqual(self._place_notes().count("already ended"), 1, "noted once")

    def test_a_place_with_another_status_is_left_as_it_is_and_reported(self):
        for status in ("Completed", "On Leave"):
            with self.subTest(status=status):
                self._suspend(suspend_user=False)
                team = frappe.get_doc("Team", self.team)
                team.team_members[0].status = status
                team.save()
                data = self._unsuspend()
                row = {"parent": self.team, "volunteer": self.volunteer.name}
                self.assertEqual(frappe.db.get_value("Team Member", row, ["is_active", "status"]), (0, status))
                self._assert_team_access(False)
                lines = [e for e in data.get("errors", []) if self.team in e]
                self.assertEqual(len(lines), 1, data)
                self.assertIn(status, lines[0])
                self._activate_place_by_hand()

    def test_an_open_team_form_cannot_put_the_old_notes_back(self):
        self._suspend(suspend_user=False)
        notes = self._place_notes()
        self._unsuspend()
        self._end_place_by_hand()
        self._set_place_notes(notes)
        open_form = frappe.get_doc("Team", self.team)
        self._suspend(suspend_user=False)
        with self.assertRaises(frappe.TimestampMismatchError):
            open_form.save()

    def test_a_place_ended_by_a_termination_stays_ended_for_every_form_of_the_date(self):
        from verenigingen.services.termination.termination_integration import (
            MEMBER_TERMINATED_REASON,
            restore_team_memberships_safe,
            suspend_team_memberships_safe,
        )

        dates = (today(), getdate(), f"{today()} 00:00:00", get_datetime(f"{today()} 13:14:15.000016"))
        reasons = (
            (f"{MEMBER_TERMINATED_REASON} Request: Direct", False),
            ("Member suspended - x", True),
            (f"Member suspended - {MEMBER_TERMINATED_REASON} x", True),
        )
        for reason, comes_back in reasons:
            for date in dates:
                with self.subTest(reason=reason, date=repr(date)):
                    self._activate_place_by_hand()
                    self._set_place_notes(None)
                    suspend_team_memberships_safe(self.member.name, date, reason)
                    self.assertFalse(self._place_is_active())
                    restore_team_memberships_safe(self.member.name, "test 4821")
                    self.assertEqual(self._place_is_active(), comes_back)

    def test_a_second_suspension_is_restored_like_the_first(self):
        for _cycle in range(3):
            self._suspend(suspend_user=False)
            self._assert_team_access(False)
            self._unsuspend()
            self.assertTrue(self._place_is_active())
            self._assert_team_access(True)

    def test_a_team_without_a_leader_to_restore_is_not_saved(self):
        self._suspend(suspend_user=False)
        with patch.object(Team, "on_update", autospec=True, side_effect=Team.on_update) as saved:
            self._unsuspend()
        self.assertTrue(self._place_is_active())
        saved.assert_not_called()

    def test_no_employee_is_made_for_somebody_who_leaves(self):
        """The profile that remains can need an Employee; only granting access may make one."""
        roles = frappe.get_all("Has Role", {"parent": calc.PROFILE_VOLUNTEER}, pluck="role")
        self.assertIn("Employee", roles, "premise: the remaining profile needs an Employee")
        for name in frappe.get_all("Employee", {"user_id": self.user}, pluck="name"):
            frappe.delete_doc("Employee", name, force=True)
        self._suspend(suspend_user=False)
        self._assert_team_access(False)
        self.assertFalse(frappe.db.exists("Employee", {"user_id": self.user}))

    def test_a_profile_of_unknown_origin_is_named(self):
        """Without a sync record a custom profile is not withdrawn; staff must be told."""
        frappe.db.set_value("User", self.user, calc.SYNC_GRANTED_FIELD, None)
        frappe.clear_document_cache("User", self.user)
        data = self._suspend(suspend_user=False)
        self.assertIn(self.team_profile, self._held_profiles_4821())
        lines = [e for e in data["errors"] if "keeps role profile" in e]
        self.assertEqual(len(lines), 1, data)
        self.assertIn(self.team_profile, lines[0])

    def test_two_teams_are_both_withdrawn_and_restored(self):
        """One person holds one team profile at a time; the other team must not supply it instead."""
        other_role, other_profile = self._role_and_profile("Other")
        self._team_giving(other_profile)
        before = self._held_profiles_4821(), self._held_roles_4821()
        self.assertTrue(before[0] & {self.team_profile, other_profile})

        self._suspend(suspend_user=False)
        self.assertFalse(self._held_profiles_4821() & {self.team_profile, other_profile})
        self.assertFalse(self._held_roles_4821() & {self.team_role, other_role})

        self._unsuspend()
        self.assertEqual((self._held_profiles_4821(), self._held_roles_4821()), before)

    def test_a_team_that_could_not_be_suspended_keeps_giving_its_role(self):
        """The person is still active there, and the result says so."""
        write = frappe.db.set_value

        def refuse_team_rows(doctype, *args, **kwargs):
            if doctype == "Team Member":
                raise Exception("write refused")
            return write(doctype, *args, **kwargs)

        with patch.object(frappe.db, "set_value", side_effect=refuse_team_rows):
            data = self._suspend(suspend_user=False)
        self.assertTrue(data["partial"])
        self._assert_team_access(True)

    def test_project_access_follows_the_place_itself(self):
        """Project permissions read the Team Member row on every check, so they need no recalculation."""
        project = frappe.get_doc(
            {"doctype": "Project", "project_name": f"P4821 {frappe.generate_hash(length=8)}", "custom_team": self.team}
        ).insert()
        self.factory.track_document("Project", project.name, priority=1)
        self.assertTrue(has_project_permission_via_team(project, "read", self.user))
        self._suspend(suspend_user=False)
        self.assertFalse(has_project_permission_via_team(project, "read", self.user))
        self._unsuspend()
        self.assertTrue(has_project_permission_via_team(project, "read", self.user))


class TestTheTeamLead(TeamRoles4821Base):
    """Team.team_lead follows from the member rows when a team is saved. A lead gets the "Team Lead"
    role and, if the team has no profile of its own, the leader profile."""

    def setUp(self):
        super().setUp()
        team = frappe.get_doc("Team", self.team)
        team.default_role_profile = None
        team.team_members[0].team_role = self.ensure_team_role(
            "Lead 4821", {"is_team_leader": 1, "permissions_level": "Leader"}
        ).name
        team.save()
        self._assert_leads(True)

    def _lead(self):
        return frappe.db.get_value("Team", self.team, "team_lead")

    def _assert_leads(self, leads):
        self.assertEqual(self._lead(), self.user if leads else None)
        self.assertEqual(calc.PROFILE_TEAM_LEADER in self._held_profiles_4821(), leads)
        self.assertEqual("Team Lead" in self._held_roles_4821(), leads)

    def test_leader_access_goes_and_comes_back(self):
        """With a disabled account too: the Team save that removes the lead skips a disabled user."""
        for suspend_user in (False, True):
            with self.subTest(suspend_user=suspend_user):
                before = self._held_profiles_4821(), self._held_roles_4821()
                self.assertFalse(self._suspend(suspend_user=suspend_user).get("partial"))
                self._assert_leads(False)
                self.assertEqual(frappe.db.get_value("User", self.user, "enabled"), int(not suspend_user))
                self.assertFalse(self._unsuspend().get("partial"))
                self._assert_leads(True)
                self.assertEqual((self._held_profiles_4821(), self._held_roles_4821()), before)

    def test_a_role_and_a_profile_given_by_hand_stay(self):
        hand_role, hand_profile = self._role_and_profile("Hand")
        loose_role, _unused = self._role_and_profile("Loose")
        user = frappe.get_doc("User", self.user)
        user.append("role_profiles", {"role_profile": hand_profile})
        user.save()
        calc._restore_direct_roles(self.user, ["Team Lead"])  # that save dropped it
        self._give_role_by_hand(loose_role)
        self._assert_leads(True)
        for suspend_user in (False, True):
            with self.subTest(suspend_user=suspend_user):
                self._suspend(suspend_user=suspend_user)
                self._assert_leads(False)
                self.assertLessEqual({hand_role, loose_role}, self._held_roles_4821())
                self._unsuspend()
                self._assert_leads(True)
                self.assertLessEqual({hand_role, loose_role}, self._held_roles_4821())
                self.assertIn(hand_profile, self._held_profiles_4821())

    def test_becoming_a_lead_keeps_a_role_given_by_hand(self):
        """The same on an ordinary Team save, without a suspension."""
        self._end_place_by_hand()
        self._assert_leads(False)
        loose_role, _unused = self._role_and_profile("Loose")
        self._give_role_by_hand(loose_role)
        team = frappe.get_doc("Team", self.team)
        team.team_members[0].update({"is_active": 1, "status": "Active"})
        team.save()
        self._assert_leads(True)
        self.assertIn(loose_role, self._held_roles_4821())

    def test_a_lead_without_an_active_place_loses_the_access(self):
        """Rows were written directly before, so a team can name a lead whose row has ended."""
        frappe.db.set_value("Team Member", {"parent": self.team}, {"is_active": 0, "status": "Inactive"})
        self._assert_leads(True)
        self._suspend(suspend_user=False)
        self._assert_leads(False)

    def test_a_staff_lead_is_left_alone_and_reported(self):
        self._give_role_by_hand("System Manager")
        before = self._access_4821()
        data = self._suspend(suspend_user=False)
        self.assertIsNone(self._lead())
        self.assertEqual(self._access_4821(), before)
        self.assertEqual(len([e for e in data["errors"] if NOT_RECALCULATED in e and self.user in e]), 1, data)
        self.assertFalse(self._unsuspend().get("partial"))
        self.assertEqual(self._lead(), self.user)
        self.assertEqual(self._access_4821(), before)

    def test_a_staff_lead_is_reported_when_only_the_lead_role_is_left_over(self):
        """The profile can already be right while the "Team Lead" role is not."""
        user = frappe.get_doc("User", self.user)
        user.set("role_profiles", [{"role_profile": calc.PROFILE_VOLUNTEER}])
        user.save()
        calc._restore_direct_roles(self.user, ["Team Lead", "System Manager"])
        data = self._suspend(suspend_user=False)
        self.assertIn("Team Lead", self._held_roles_4821())
        self.assertEqual(len([e for e in data["errors"] if NOT_RECALCULATED in e and self.user in e]), 1, data)

    def test_a_new_lead_is_not_replaced(self):
        self._suspend(suspend_user=False)
        other = self.create_test_member()
        other_user = self.create_test_user(
            f"lead4821-{frappe.generate_hash(length=8)}0@example.com", roles=["Verenigingen Member"]
        ).name
        frappe.db.set_value("Member", other.name, "user", other_user)
        volunteer = self.create_test_volunteer(member_name=other.name)
        team = frappe.get_doc("Team", self.team)
        role = team.team_members[0].team_role
        team.append(
            "team_members",
            {"volunteer": volunteer.name, "team_role": role, "is_active": 1, "status": "Active", "from_date": today()},
        )
        team.save()
        self.assertEqual(self._lead(), other_user)
        self._unsuspend()
        self.assertEqual(self._lead(), other_user)

    def _fail_at_every_write(self, change):
        """Fail each write of the recalculation in turn: either the result names it, or all of it was done."""
        before = self._access_4821()
        frappe.db.savepoint("clean4821")
        change([])
        done = self._access_4821()
        frappe.db.rollback(save_point="clean4821")
        self.assertNotEqual(before, done)
        reported = 0
        for skip in range(300):
            frappe.clear_cache(user=self.user)
            frappe.db.savepoint("write4821")
            failures = []
            with driver_fault(
                1064,
                frames={"sync_user_role_profile", "_sync_team_lead_role"},
                write_only=True,
                skip=skip,
                error_class=MySQLdb.ProgrammingError,
            ) as fired:
                change(failures)
            after = self._access_4821()
            frappe.db.rollback(save_point="write4821")
            if not fired:
                break
            with self.subTest(statement=fired[0]):
                named = [f for f in failures if NOT_RECALCULATED in f and self.user in f]
                reported += len(named)
                if not named:
                    self.assertEqual(after, done, "not reported and not done")
                elif after[0] == before[0]:
                    self.assertEqual(after[1], before[1], "a half-written user was left behind")
                else:
                    self.assertEqual((after[0], after[1] ^ {"Team Lead"}), done)
        else:
            self.fail("more writes than expected")
        self.assertGreater(reported, 2)

    def test_a_failure_at_any_write_of_the_withdrawal_is_reported(self):
        from verenigingen.services.termination.termination_integration import suspend_team_memberships_safe

        self.expectErrorLog("Team Lead Role Sync")
        self._fail_at_every_write(
            lambda failures: suspend_team_memberships_safe(self.member.name, today(), "test 4821", failures=failures),
        )

    def test_a_failure_at_any_write_of_the_restore_is_reported(self):
        from verenigingen.services.termination.termination_integration import restore_team_memberships_safe

        self.expectErrorLog("Team Lead Role Sync")
        self._suspend(suspend_user=False)
        self._fail_at_every_write(
            lambda failures: restore_team_memberships_safe(self.member.name, "test 4821", failures=failures),
        )

    def test_a_lead_that_could_not_be_restored_is_reported(self):
        self._suspend(suspend_user=False)
        # Mock justified: fault injection: Team.save fails after its row was written
        with patch.object(Team, "on_update", side_effect=Exception("late team failure")):
            data = self._unsuspend()
        self.assertIn(f"Team lead was NOT restored in {self.team}", " ".join(data["errors"]))
        self.assertIsNone(self._lead())
        self.assertEqual(frappe.db.count("Team Member", {"parent": self.team, "is_active": 1}), 1)


class TestAStaffAccount(TeamRoles4821Base):
    """#3219 / #3436: these steps leave a staff account's roles alone, and say so."""

    def setUp(self):
        super().setUp()
        self._give_role_by_hand("System Manager")

    def test_it_is_left_alone_and_reported(self):
        before = self._held_profiles_4821(), self._held_roles_4821()
        data = self._suspend(suspend_user=False)
        self.assertEqual((self._held_profiles_4821(), self._held_roles_4821()), before)
        self.assertEqual(len([e for e in data["errors"] if NOT_RECALCULATED in e and self.user in e]), 1, data)

    def test_no_report_when_the_teams_gave_nothing(self):
        team = frappe.get_doc("Team", self.team)
        team.default_role_profile = None
        team.save()
        calc.sync_user_role_profile(self.user)
        self._assert_team_access(False)
        self.assertFalse(self._suspend(suspend_user=False).get("partial"))


    def test_somebody_who_became_staff_gets_the_access_back(self):
        """Only withdrawing is refused for staff."""
        frappe.db.delete("Has Role", {"parent": self.user, "role": "System Manager"})
        frappe.clear_cache(user=self.user)
        self._suspend(suspend_user=False)
        self._assert_team_access(False)
        self._give_role_by_hand("System Manager")
        self.assertFalse(self._unsuspend().get("partial"))
        self._assert_team_access(True)


class TestAfterARejoin(ApprovalCase, TeamRoles4821Base):
    def test_a_place_ended_by_a_termination_does_not_come_back(self):
        """Real termination, application and approval; later the same person is suspended and restored."""
        member = self.create_test_member(email=self.email)
        volunteer = self.create_test_volunteer(member_name=member.name)
        self.create_test_team_member(self.team, volunteer.name)
        row = {"parent": self.team, "volunteer": volunteer.name}
        execute_real_termination(self, member.name, today())
        self.assertEqual(frappe.db.get_value("Team Member", row, "is_active"), 0)
        application = self._stage_and_confirm(selected_chapter=self.chapter.name)
        result = self._approve_as(
            application, membership_type=self.membership_type.name, chapter=self.chapter.name, create_invoice=True
        )
        self.assertTrue(result["success"], result)
        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Active", "premise: rejoined")

        self._result_data_4821(suspend_member(member.name, "test 4821", suspend_user=False))
        self._result_data_4821(unsuspend_member(member.name, "test 4821"))

        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Active")
        self.assertEqual(frappe.db.get_value("Team Member", row, "is_active"), 0)


class TestARecalculationThatFails(TeamRoles4821Base):
    def _assert_reported(self, data, member_status):
        self.assertTrue(data["partial"])
        self.assertEqual(len([e for e in data["errors"] if NOT_RECALCULATED in e and self.user in e]), 1, data)
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "status"), member_status)

    def _failing_after_the_write(self):
        # Mock justified: fault injection: User.save fails after its rows were written
        return patch.object(User, "on_update", side_effect=Exception("late user failure"))

    def test_the_suspension_stays_and_says_so(self):
        before = self._held_profiles_4821(), self._held_roles_4821()
        with self._failing_after_the_write():
            data = self._suspend(suspend_user=False)
        self._assert_reported(data, "Suspended")
        self.assertEqual(frappe.db.count("Team Member", {"parent": self.team, "is_active": 1}), 0)
        after = self._held_profiles_4821(), self._held_roles_4821()
        self.assertEqual(after, before, "a half-written user was left behind")

    def test_the_roles_in_the_cache_are_those_in_the_database(self):
        """Permission checks read the cache, and the failed save filled it before it was undone."""

        on_update = User.on_update

        def read_roles_and_fail(user, *_args):
            on_update(user)
            self.assertNotIn(self.team_role, frappe.get_roles(user.name), "premise: the cache is filled")
            raise Exception("late user failure")

        # Mock justified: fault injection: User.save fails after its rows were written
        with patch.object(User, "on_update", autospec=True, side_effect=read_roles_and_fail):
            data = self._suspend(suspend_user=False)
        self._assert_reported(data, "Suspended")
        self._assert_team_access(True)
        self.assertIn(self.team_role, frappe.get_roles(self.user))

    def test_the_restore_stays_and_says_so(self):
        self._suspend(suspend_user=False)
        before = self._held_profiles_4821(), self._held_roles_4821()
        with self._failing_after_the_write():
            data = self._unsuspend()
        self._assert_reported(data, "Active")
        self.assertEqual(frappe.db.count("Team Member", {"parent": self.team, "is_active": 1}), 1)
        self.assertEqual((self._held_profiles_4821(), self._held_roles_4821()), before)

    def test_a_failed_read_is_not_taken_for_no_team(self):
        """Counted as "none", it would withdraw or omit a profile and call that a success."""
        self.expectErrorLog("Role Profile: ")
        reads = {
            "suspend": [
                ("get_board_member_profiles", "Volunteer"),
                ("get_team_profiles", "Volunteer"),
                ("get_team_profiles", "Team"),
                ("is_active_volunteer", "Volunteer"),
            ],
            "unsuspend": [("get_team_profiles", "Team Member"), ("_get_cached_team_profile_config", "Team")],
        }
        for route, places in reads.items():
            for function, table in places:
                self._assert_a_failed_read_changes_nothing(route, function, table)

        chapter = self._seat_4821(self._role_and_profile("Board")[1])
        frappe.clear_document_cache("Chapter", chapter)
        self._assert_a_failed_read_changes_nothing("suspend", "_get_cached_chapter_profile_config", "Chapter")

    def _assert_a_failed_read_changes_nothing(self, route, function, table):
        with self.subTest(route=route, function=function, table=table):
            if route == "unsuspend":
                self._suspend(suspend_user=False)
            calc.invalidate_profile_config_cache()
            before = self._access_4821()
            with persistent_select_fault({function}, table, code=1064) as fired:
                data = self._suspend(suspend_user=False) if route == "suspend" else self._unsuspend()
            self.assertTrue(fired, "the fault never fired")
            self._assert_reported(data, "Suspended" if route == "suspend" else "Active")
            self.assertEqual(self._access_4821(), before)
            if route == "suspend":
                self._unsuspend()

    def test_bulk_marks_the_member_as_partial(self):
        with self._failing_after_the_write():
            data = self._result_data_4821(bulk_suspend_members([self.member.name], "test 4821", suspend_user=False))
        self.assertEqual((data["successful"], data["partial"]), (1, 1))
        self.assertIn(NOT_RECALCULATED, " ".join(data["details"][0]["errors"]))

    def test_the_termination_reports_it(self):
        # Mock justified: fault injection in the shared recalculation itself
        with patch.object(calc, "calculate_user_role_profile", side_effect=Exception("no answer")):
            request = execute_real_termination(self, self.member.name, today())
        errors = [r.details for r in request.audit_trail if r.action == "System Update Error"]
        self.assertTrue([e for e in errors if NOT_RECALCULATED in e and self.user in e], errors)
        self.assertEqual(request.status, "Executed")


class TestErrorsThatMustNotBeSwallowed(TeamRoles4821Base):
    """After a deadlock the transaction is gone, and a job gets its timeout signal only once."""

    def _calls(self):
        return {
            "suspend": lambda: suspend_member(self.member.name, "test 4821", suspend_user=False),
            "bulk": lambda: bulk_suspend_members([self.member.name], "test 4821", suspend_user=False),
            "unsuspend": lambda: unsuspend_member(self.member.name, "test 4821"),
        }

    def _create_committed_member_state(self, suspended):
        """The endpoint rolls everything back, the fixtures too if they are not saved; tearDown deletes them."""
        if suspended:
            self._suspend(suspend_user=False)
        frappe.db.commit()

    def _run_with_fault(self, name, fault, expected):
        self._create_committed_member_state(suspended=name == "unsuspend")
        with fault as fired, self.assertRaises(expected):
            self._calls()[name]()
        self.assertTrue(fired, "the fault never fired")
        frappe.db.rollback()

    def test_lock_errors_reach_the_caller(self):
        for name in ("suspend", "bulk", "unsuspend"):
            for code, expected in ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError)):
                with self.subTest(route=name, code=code):
                    self._run_with_fault(name, db_fault_below({"sync_user_role_profile"}, code), expected)

    def _timeout_below(self, function):
        """The job's timeout arrives during a read inside ``function``."""
        # Mock justified: RQ raises this from a signal handler; there is no lower seam to drive it
        return patch.object(calc, function, side_effect=JobTimeoutException("timeout 4821"))

    def test_a_job_timeout_ends_the_termination(self):
        """Terminations run in jobs (the MijnRood sync). The suspension endpoints do not."""
        from verenigingen.services.termination.termination_integration import (
            restore_team_memberships_safe,
            suspend_member_safe,
            suspend_team_memberships_safe,
            unsuspend_member_safe,
        )

        calls = (
            lambda: suspend_team_memberships_safe(self.member.name, today(), "test 4821"),
            lambda: suspend_member_safe(self.member.name, "test 4821", suspend_user=False),
        )
        for call in calls:
            frappe.db.savepoint("t4821")
            with self._timeout_below("count_live_seats"), self._timeout_below("get_live_seats"):
                with self.assertRaises(JobTimeoutException):
                    call()
            frappe.db.rollback(save_point="t4821")
        self._suspend(suspend_user=False)
        for call in (
            lambda: restore_team_memberships_safe(self.member.name, "test 4821"),
            lambda: unsuspend_member_safe(self.member.name, "test 4821"),
        ):
            frappe.db.savepoint("t4821")
            with self._timeout_below("get_live_seats"), self.assertRaises(JobTimeoutException):
                call()
            frappe.db.rollback(save_point="t4821")

    def test_the_cached_roles_are_cleared_before_the_error_goes_on(self):
        from verenigingen.services.termination.termination_integration import restore_team_memberships_safe

        self._suspend(suspend_user=False)
        on_update = User.on_update

        def read_roles(user, *_args):
            on_update(user)
            self.assertIn(self.team_role, frappe.get_roles(user.name), "premise: the cache is filled")

        for code, error_class, expected in (
            (1213, None, frappe.QueryDeadlockError),
            (0, JobTimeoutException, JobTimeoutException),
        ):
            with self.subTest(error=expected.__name__):
                frappe.db.savepoint("cache4821")
                # Mock justified: runs the real method, then reads the roles so that they are cached
                with patch.object(User, "on_update", autospec=True, side_effect=read_roles):
                    with driver_fault(
                        code, frames={"_create_profile_change_audit_log"}, write_only=True, error_class=error_class
                    ) as fired:
                        with self.assertRaises(expected):
                            restore_team_memberships_safe(self.member.name, "test 4821")
                self.assertTrue(fired, "the fault never fired")
                frappe.db.rollback(save_point="cache4821")
                self._assert_team_access(False)
                self.assertNotIn(self.team_role, frappe.get_roles(self.user))

    def test_a_job_timeout_in_the_write_of_one_place_goes_on(self):
        from verenigingen.services.termination.termination_integration import (
            restore_team_memberships_safe,
            suspend_team_memberships_safe,
        )

        def suspend():
            suspend_team_memberships_safe(self.member.name, today(), "test 4821")

        def restore():
            restore_team_memberships_safe(self.member.name, "test 4821")

        for name, prepare, call in (
            ("suspend", lambda: None, suspend),
            ("restore", suspend, restore),
            ("note an ended place", suspend, suspend),
        ):
            with self.subTest(step=name):
                frappe.db.savepoint("row4821")
                prepare()
                with driver_fault(
                    0, match="`tabTeam Member`", write_only=True, error_class=JobTimeoutException
                ) as fired:
                    with self.assertRaises(JobTimeoutException):
                        call()
                self.assertTrue(fired, "the fault never fired")
                frappe.db.rollback(save_point="row4821")

    def test_a_job_timeout_passes_the_termination_steps(self):
        from verenigingen.services.termination.termination_operations import (
            SuspendTeamMembershipsOperation,
            TerminationExecutor,
            UpdateMemberStatusOperation,
        )

        request = frappe._dict(name="T4821", termination_date=today(), termination_type="Voluntary")
        steps = [
            step(self.member.name, request)
            for step in (SuspendTeamMembershipsOperation, UpdateMemberStatusOperation)
        ]
        with self._timeout_below("get_live_seats"), self.assertRaises(JobTimeoutException):
            TerminationExecutor(steps).execute()
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "status"), "Active")

    def _faults_inside_the_sync(self):
        """(function, options) of one statement in each step that goes on after an ordinary error."""
        return (
            ("is_active_volunteer", {"match": "`tabVolunteer`"}),
            ("_get_cached_team_profile_config", {"match": "`tabTeam`"}),
            ("_create_profile_change_audit_log", {"write_only": True}),
        )

    def test_no_step_of_the_sync_swallows_a_lock_error_or_a_timeout(self):
        errors = (
            (1213, None, frappe.QueryDeadlockError),
            (1205, None, frappe.QueryTimeoutError),
            (0, JobTimeoutException, JobTimeoutException),
        )
        for function, options in self._faults_inside_the_sync():
            for code, error_class, expected in errors:
                with self.subTest(function=function, error=expected.__name__):
                    frappe.db.savepoint("step4821")
                    user = frappe.get_doc("User", self.user)
                    user.set("role_profiles", [])  # so the sync has something to change
                    user.save()
                    calc.invalidate_profile_config_cache()
                    frappe.clear_document_cache("Team", self.team)
                    with driver_fault(code, frames={function}, error_class=error_class, **options) as fired:
                        with self.assertRaises(expected):
                            calc.auto_sync_on_role_change(self.user)
                    self.assertTrue(fired, "the fault never fired")
                    frappe.db.rollback(save_point="step4821")

    def test_a_job_timeout_during_the_save_of_a_led_team_goes_on(self):
        from verenigingen.services.termination.termination_integration import (
            restore_team_memberships_safe,
            suspend_team_memberships_safe,
        )

        team = frappe.get_doc("Team", self.team)
        team.team_members[0].team_role = self.ensure_team_role(
            "Lead 4821", {"is_team_leader": 1, "permissions_level": "Leader"}
        ).name
        team.save()
        self.assertEqual(frappe.db.get_value("Team", self.team, "team_lead"), self.user)
        for call in (
            lambda: suspend_team_memberships_safe(self.member.name, today(), "test 4821"),
            lambda: restore_team_memberships_safe(self.member.name, "test 4821"),
        ):
            for function in ("_save_team_or_undo", "_sync_team_lead_role"):
                with self.subTest(function=function):
                    frappe.db.savepoint("lead4821")
                    with driver_fault(
                        0, frames={function}, write_only=True, error_class=JobTimeoutException
                    ) as fired:
                        with self.assertRaises(JobTimeoutException):
                            call()
                    self.assertTrue(fired, "the fault never fired")
                    frappe.db.rollback(save_point="lead4821")
            call()
