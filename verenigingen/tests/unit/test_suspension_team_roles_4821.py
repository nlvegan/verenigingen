"""Suspending a member withdraws the roles their teams gave them; restoring gives them back (#4821).

Suspension and restore write the Team Member rows directly, so `Team.on_update`, which recalculates
the role profile when a team is saved, does not run for them.

Every test drives a real entry point (API, bulk API, Member method, termination) and grants the
team's profile through a real Team save. Shortcut, stated: `Member.user` is set with `db.set_value`.
"""

from unittest.mock import patch

import frappe
from frappe.core.doctype.user.user import User
from frappe.utils import today
from rq.timeouts import JobTimeoutException

from verenigingen.api.suspension_api import bulk_suspend_members, suspend_member, unsuspend_member
from verenigingen.services.member.account import user_role_profile_calculator as calc
from verenigingen.tests.fixtures.driver_lock_fault import db_fault_below
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.termination_request import execute_real_termination
from verenigingen.utils.project_permissions import has_project_permission_via_team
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

        self._suspend(suspend_user=False)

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
        chapter = frappe.get_doc("Chapter", self.create_test_chapter().name)
        chapter.default_board_role_profile = board_profile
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

    def test_a_new_lead_is_not_replaced(self):
        self._suspend(suspend_user=False)
        frappe.db.set_value("Team", self.team, "team_lead", "Administrator")
        self._unsuspend()
        self.assertEqual(self._lead(), "Administrator")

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

    def test_the_restore_stays_and_says_so(self):
        self._suspend(suspend_user=False)
        before = self._held_profiles_4821(), self._held_roles_4821()
        with self._failing_after_the_write():
            data = self._unsuspend()
        self._assert_reported(data, "Active")
        self.assertEqual(frappe.db.count("Team Member", {"parent": self.team, "is_active": 1}), 1)
        self.assertEqual((self._held_profiles_4821(), self._held_roles_4821()), before)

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

    def _run_with_fault(self, name, fault, expected):
        frappe.db.commit()  # the endpoint rolls everything back; tearDown deletes the fixtures
        if name == "unsuspend":
            self._suspend(suspend_user=False)
            frappe.db.commit()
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
