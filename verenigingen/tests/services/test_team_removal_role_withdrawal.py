"""Taking a seat away (leaving a Team, losing the Team lead seat) must not succeed silently when the
user's roles could not be recalculated.

Before: the hooks and ``auto_sync_on_role_change`` swallowed an ordinary failure, so the save completed
and the user kept the roles of the seat. Now such a failure refuses the whole save (it rolls back, so the
same save can be repeated) and queues one staff alert on a worker, which does not depend on how the
caller's transaction ends.

The failure is injected at the MySQLdb driver (``driver_fault``), below every layer that could swallow it;
no business method is mocked. Granting a seat keeps the older log-and-continue behaviour.
"""

from unittest.mock import patch

import frappe
import MySQLdb

from verenigingen.services.member.account.user_role_profile_calculator import (
    RoleProfileWithdrawalError,
    get_user_role_profiles,
    record_withdrawal_failure_alert,
    refuse_withdrawal,
    tolerate_failed_withdrawal,
)
from verenigingen.services.termination import TerminationExecutionService
from verenigingen.services.termination.termination_integration import (
    _staff_alert_recipients,
    reactivate_user_account_safe,
    restore_team_memberships_safe,
    suspend_member_safe,
    suspend_team_memberships_safe,
    unsuspend_member_safe,
)
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.user_role_grant import ensure_role_survives_profile_resync

SYNC_FRAME = {"sync_user_role_profile"}
ORDINARY_DRIVER_ERROR = 1064  # not a 1205/1213: those already propagate (#1888)
ALERT_JOB = "verenigingen.services.member.account.user_role_profile_calculator.record_withdrawal_failure_alert"


def _fault_in_recalculation(of_user=None):
    """The first statement the recalculation issues (for ``of_user``, if given) fails with an ordinary error."""
    predicate = (lambda text, args: of_user in str(args)) if of_user else None
    return driver_fault(
        ORDINARY_DRIVER_ERROR,
        frames=SYNC_FRAME,
        predicate=predicate,
        error_class=MySQLdb.ProgrammingError,
    )


def _fault_in_recalculation_of(user):
    """Every recalculation statement for ``user`` fails with an ordinary error (persistent).

    Not the Error Log insert that records the failure: a failure to write the log is another fault."""
    return driver_fault(
        ORDINARY_DRIVER_ERROR,
        frames=SYNC_FRAME,
        predicate=lambda text, args: user in str(args) and "tabError Log" not in text,
        persistent=True,
        error_class=MySQLdb.ProgrammingError,
    )


class SeatWithdrawalFixtures(VereningingenTestCase):
    """Teams, seats and people for the withdrawal tests (no tests of its own)."""

    def _withdrawal_alert_type(self, user):
        return f"role_profile_withdrawal_failed:{user}"

    def _withdrawal_alerts_for(self, user):
        return frappe.get_all(
            "System Alert",
            filters={"alert_type": self._withdrawal_alert_type(user)},
            fields=["name", "status", "occurrence_count"],
        )

    def _seat_profile(self):
        """A Role Profile that only a seat on the Team below grants."""
        suffix = frappe.generate_hash(length=6)
        name = f"Seat Profile {suffix}"
        self.seat_role = f"Seat Access {suffix}"
        frappe.get_doc({"doctype": "Role", "role_name": self.seat_role, "desk_access": 1}).insert()
        self.track_doc("Role", self.seat_role)
        frappe.get_doc(
            {"doctype": "Role Profile", "role_profile": name, "roles": [{"role": self.seat_role}]}
        ).insert()
        self.track_doc("Role Profile", name)
        return name

    def _new_team_for_withdrawal(self, profile=None):
        suffix = frappe.generate_hash(length=6)
        team = frappe.get_doc(
            {
                "doctype": "Team",
                "team_name": f"Seat Team {suffix}",
                "status": "Active",
                "team_type": "Project Team",
                "start_date": frappe.utils.today(),
                "description": "seat withdrawal",
                "default_role_profile": profile,
            }
        ).insert()
        self.track_doc("Team", team.name)
        return team

    def _team_role_for_seat(self, lead=False):
        role = frappe.get_doc(
            {
                "doctype": "Team Role",
                "role_name": f"Seat Role {frappe.generate_hash(length=6)}",
                "permissions_level": "Basic",
                "is_team_leader": 1 if lead else 0,
                "is_unique": 0,
                "is_active": 1,
            }
        ).insert()
        self.track_doc("Team Role", role.name)
        return role.name

    def _person_with_user_account(self, label):
        """A user-bearing volunteer: (user, volunteer)."""
        member = self.create_test_member(
            first_name=label,
            last_name="Holder",
            email=f"{label.lower()}.{frappe.generate_hash(length=6)}@test.invalid",
            status="Active",
        )
        user = self.create_test_user(member.email)
        self.track_doc("User", user.name)
        member.db_set("user", user.name, update_modified=False)
        return user.name, self.create_test_volunteer(member=member.name).name

    def _seat_row(self, volunteer, role):
        return {
            "volunteer": volunteer,
            "team_role": role,
            "from_date": frappe.utils.today(),
            "is_active": 1,
            "status": "Active",
        }

    def _team_with_seats(self, count=1, lead=False, profile=None):
        """A saved Team holding ``count`` active seats: (team, [(user, volunteer), ...])."""
        team = self._new_team_for_withdrawal(profile)
        role = self._team_role_for_seat(lead=lead)
        people = [self._person_with_user_account(f"Seat{i}") for i in range(count)]
        for _user, volunteer in people:
            team.append("team_members", self._seat_row(volunteer, role))
        team.save()
        return frappe.get_doc("Team", team.name), people

    def _empty_the_team(self, team):
        team.set("team_members", [])
        team.save()

    def _alert_jobs(self, queued):
        """The staff-alert jobs among everything the save enqueued (a Team save enqueues other jobs too)."""
        return [call for call in queued.call_args_list if call.args and call.args[0] == ALERT_JOB]

    def _refused_removal(self, team, of_user=None):
        """Empty ``team`` under the fault; return the raised error, asserting the fault fired."""
        with _fault_in_recalculation(of_user) as fired:
            with self.assertRaises(frappe.ValidationError) as caught:
                self._empty_the_team(team)
        self.assertTrue(fired, "the driver fault never fired inside the recalculation")
        return caught.exception


class TestTeamRemovalRoleWithdrawal(SeatWithdrawalFixtures):
    # ------------------------------------------------------------ leaving a team

    def test_removal_is_refused_when_the_recalculation_fails(self):
        team, _people = self._team_with_seats()
        self._refused_removal(team)

    def test_an_inactive_seat_is_refused_the_same_way(self):
        team, _people = self._team_with_seats()
        team.team_members[0].is_active = 0
        team.team_members[0].status = "Inactive"
        with _fault_in_recalculation() as fired:
            with self.assertRaises(frappe.ValidationError):
                team.save()
        self.assertTrue(fired)

    def test_the_message_names_the_person_and_the_team_and_promises_nothing_it_cannot_keep(self):
        team, [(user, _volunteer)] = self._team_with_seats()
        message = str(self._refused_removal(team))
        self.assertIn(frappe.db.get_value("User", user, "full_name") or user, message)
        self.assertIn(team.name, message)
        self.assertIn("Nothing was changed", message)
        self.assertIn("administrator", message)
        self.assertNotIn("alert", message.lower())

    def test_removal_succeeds_without_a_fault(self):
        team, _people = self._team_with_seats()
        self._empty_the_team(team)
        self.assertEqual(frappe.db.count("Team Member", {"parent": team.name}), 0)

    def test_when_the_last_of_two_removals_fails_nobody_is_changed(self):
        profile = self._seat_profile()
        team, people = self._team_with_seats(count=2, profile=profile)
        ordered = sorted(people, key=lambda person: person[1])  # the hook works in volunteer order
        (first_user, _first), (last_user, _last) = ordered
        for user, _volunteer in people:
            self.assertIn(profile, get_user_role_profiles(user), "the seat did not grant its profile")
        self.assertIn(self.seat_role, frappe.get_roles(first_user))
        frappe.db.savepoint("before_removal")
        self._refused_removal(team, of_user=last_user)
        frappe.db.rollback(save_point="before_removal")  # what a refused save leaves behind
        self.assertEqual(frappe.db.count("Team Member", {"parent": team.name}), 2)
        self.assertIn(profile, get_user_role_profiles(first_user))
        self.assertIn(self.seat_role, frappe.get_roles(first_user), "cached roles of the first person went stale")

    def test_a_disabled_user_loses_the_profile_of_the_seat_too(self):
        profile = self._seat_profile()
        team, [(user, _volunteer)] = self._team_with_seats(profile=profile)
        self.assertIn(profile, get_user_role_profiles(user))
        frappe.db.set_value("User", user, "enabled", 0)
        self._empty_the_team(team)
        self.assertNotIn(profile, get_user_role_profiles(user))

    # ----------------------------------------------------------------------- the alert

    def test_a_refusal_queues_the_alert_job_whatever_happens_to_the_transaction_afterwards(self):
        team, [(user, _volunteer)] = self._team_with_seats()
        frappe.db.savepoint("before_refusal")
        with patch("frappe.enqueue") as queued:
            self._refused_removal(team)
            frappe.db.rollback(save_point="before_refusal")
        [job] = self._alert_jobs(queued)
        self.assertEqual(job.kwargs["user"], user)
        self.assertFalse(job.kwargs["enqueue_after_commit"])
        self.assertEqual(job.kwargs["job_id"], self._withdrawal_alert_type(user))

    def test_two_refusals_in_one_transaction_queue_one_job_each(self):
        first_team, [(first_user, _a)] = self._team_with_seats()
        second_team, [(second_user, _b)] = self._team_with_seats()
        with patch("frappe.enqueue") as queued:
            self._refused_removal(first_team)
            self._refused_removal(second_team)
        self.assertEqual(
            sorted(call.kwargs["user"] for call in self._alert_jobs(queued)), sorted([first_user, second_user])
        )

    def test_the_alert_job_writes_one_alert_per_user_however_often_it_runs(self):
        first, second = (f"{n}.{frappe.generate_hash(length=6)}@test.invalid" for n in ("a", "b"))
        for _attempt in range(3):
            record_withdrawal_failure_alert(first, "boom")
        record_withdrawal_failure_alert(second, "boom")
        self.assertEqual(
            [(a.status, a.occurrence_count) for a in self._withdrawal_alerts_for(first)], [("Active", 3)]
        )
        self.assertEqual(len(self._withdrawal_alerts_for(second)), 1)

    def test_nothing_is_queued_when_the_recalculation_works(self):
        team, _people = self._team_with_seats()
        with patch("frappe.enqueue") as queued:
            self._empty_the_team(team)
        self.assertEqual(self._alert_jobs(queued), [])

    # ---------------------------------------------------------- granting stays as it was

    def test_adding_a_seat_still_logs_and_continues_when_the_recalculation_fails(self):
        team, _people = self._team_with_seats()
        user, volunteer = self._person_with_user_account("Grant")
        team.append("team_members", self._seat_row(volunteer, self._team_role_for_seat()))
        with _fault_in_recalculation(user) as fired:
            team.save()
        self.assertTrue(fired)
        self.assertEqual(frappe.db.count("Team Member", {"parent": team.name}), 2)

    # ----------------------------------------------------------- other revocation steps

    def test_losing_the_team_lead_seat_is_refused_when_the_recalculation_fails(self):
        team, [(user, _volunteer)] = self._team_with_seats(lead=True)
        self.assertEqual(frappe.db.get_value("Team", team.name, "team_lead"), user)
        self._refused_removal(team)

    def test_the_team_lead_role_that_cannot_be_removed_refuses_the_save(self):
        """The user no longer leads any Team but still holds the role, and deleting the row fails.

        The lead's User is disabled first only so that the profile sync leaves the Has Role row in
        place and the removal branch of ``_sync_team_lead_role`` runs (as in the #2669 test)."""
        team, [(user, _volunteer)] = self._team_with_seats(lead=True)
        self.assertTrue(frappe.db.exists("Has Role", {"parent": user, "role": "Team Lead"}))
        frappe.db.set_value("User", user, "enabled", 0)
        with patch("frappe.enqueue"):
            with driver_fault(
                ORDINARY_DRIVER_ERROR,
                frames={"_remove_team_lead_role"},
                write_only=True,
                error_class=MySQLdb.ProgrammingError,
            ) as fired:
                with self.assertRaises(frappe.ValidationError):
                    self._empty_the_team(team)
        self.assertTrue(fired, "the Team Lead role was never removed by this save")

    # ------------------------------------------------- a user for whom no Member exists

    def _team_whose_stored_lead_has_no_member(self):
        """A saved Team (no seats) whose stored team_lead is a User without a Member (a legacy row).

        Probe shortcut: the row is written directly to the database (``db.set_value``), as the legacy
        rows were; a normal Team save cannot produce it. The user also holds the "Team Lead" role row."""
        user = self.create_test_user(f"lead.{frappe.generate_hash(length=6)}@test.invalid")
        self.track_doc("User", user.name)
        self.assertFalse(frappe.db.exists("Member", {"user": user.name}))
        user.append("roles", {"role": "Team Lead"})
        user.save()
        self.assertTrue(frappe.db.exists("Has Role", {"parent": user.name, "role": "Team Lead"}))
        team = self._new_team_for_withdrawal()
        frappe.db.set_value("Team", team.name, "team_lead", user.name, update_modified=False)
        return frappe.get_doc("Team", team.name), user.name

    def _ordinary_resave(self, team):
        team.description = f"edited {frappe.generate_hash(length=6)}"
        team.save()

    def test_a_team_with_a_stored_lead_who_has_no_member_can_still_be_saved(self):
        team, user = self._team_whose_stored_lead_has_no_member()
        self.assertEqual(team.team_lead, user)
        self._ordinary_resave(team)
        self.assertFalse(frappe.db.get_value("Team", team.name, "team_lead"))
        self.assertFalse(
            frappe.db.exists("Has Role", {"parent": user, "role": "Team Lead"}),
            "the Team Lead role row of the former lead was not removed",
        )

    def test_a_user_with_a_member_whose_lookup_fails_is_still_refused(self):
        team, [(user, _volunteer)] = self._team_with_seats(lead=True)
        self._refused_removal(team)  # control: the refusal path is alive for a user who has a Member

    def test_a_volunteer_whose_member_was_deleted_does_not_block_the_removal(self):
        team, [(_user, volunteer)] = self._team_with_seats()
        frappe.db.set_value("Volunteer", volunteer, "member", None, update_modified=False)
        self._empty_the_team(team)  # probe shortcut: the dangling link is written directly
        self.assertEqual(frappe.db.count("Team Member", {"parent": team.name}), 0)

    def test_a_user_whose_member_record_belongs_to_somebody_else_does_not_block_the_save(self):
        team, user = self._team_whose_stored_lead_has_no_member()
        _other_user, _volunteer = self._person_with_user_account("Other")
        other_member = frappe.db.get_value("Member", {"user": _other_user}, "name")
        self.assertNotEqual(frappe.db.get_value("Member", other_member, "user"), user)
        self._ordinary_resave(team)
        self.assertFalse(frappe.db.get_value("Team", team.name, "team_lead"))

    # ------------------------------------------------- the message is HTML, the names are typed

    def test_markup_in_the_names_is_escaped_in_the_refusal_message(self):
        team, [(user, _volunteer)] = self._team_with_seats()
        markup = "<img src=x onerror=alert(1)>"
        frappe.db.set_value("User", user, {"first_name": markup, "full_name": markup})
        message = str(self._refused_removal(team))
        self.assertNotIn("<img", message)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", message)

    def test_markup_in_the_team_name_is_escaped_in_the_refusal_message(self):
        user = self.create_test_user(f"mk.{frappe.generate_hash(length=6)}@test.invalid")
        self.track_doc("User", user.name)
        with self.assertRaises(RoleProfileWithdrawalError) as caught, patch("frappe.enqueue"):
            refuse_withdrawal(user.name, "boom", team="<b onmouseover=x>T</b>")
        self.assertNotIn("<b ", str(caught.exception))
        self.assertIn("&lt;b onmouseover=x&gt;T&lt;/b&gt;", str(caught.exception))

    # ------------------------------------------- a disabled user who keeps another seat

    def test_a_disabled_user_removed_from_one_team_keeps_the_profile_of_the_other_seat(self):
        profile_a = self._seat_profile()
        role_a = self.seat_role
        profile_b = self._seat_profile()
        role_b = self.seat_role
        team_a, [(user, volunteer)] = self._team_with_seats(profile=profile_a)
        team_b = self._new_team_for_withdrawal(profile_b)
        team_b.append("team_members", self._seat_row(volunteer, self._team_role_for_seat()))
        team_b.save()

        def held():
            return set(get_user_role_profiles(user))

        # A user holds ONE team profile (the highest priority; ties go to one of them), so find which
        # seat grants it now and remove the OTHER one: the profile must stay. Then remove the holder.
        before = held()
        self.assertEqual(len(before & {profile_a, profile_b}), 1, before)
        (kept_profile,) = before & {profile_a, profile_b}
        keep_team, drop_team = (team_a, team_b) if kept_profile == profile_a else (team_b, team_a)
        frappe.db.set_value("User", user, "enabled", 0)
        self._empty_the_team(drop_team)
        self.assertEqual(held() & {profile_a, profile_b}, {kept_profile}, "the profile of the kept seat changed")
        other_role, kept_role = (role_b, role_a) if kept_profile == profile_a else (role_a, role_b)
        self.assertIn(kept_role, frappe.get_roles(user))
        self._empty_the_team(keep_team)  # control: the recalculation of a disabled user does withdraw
        self.assertFalse(held() & {profile_a, profile_b})
        self.assertNotIn(kept_role, frappe.get_roles(user))
        self.assertNotIn(other_role, frappe.get_roles(user))


class TestTerminationRemovesTheLeadWhateverHappensToTheRights(SeatWithdrawalFixtures):
    """A termination takes the person off the team completely, lead included, even when their roles cannot
    be recalculated; the staff alert depends on whether the account is still enabled at the END.

    Driven through ``TerminationExecutionService.execute`` with a real request. The fault is injected at the
    MySQLdb driver, persistent, in the role recalculation of the terminated person only."""

    def _member_of_seat_user(self, user):
        return frappe.db.get_value("Member", {"user": user}, "name")

    def _terminate_seat_user_member(self, user, termination_type="Voluntary"):
        """Terminate the member of ``user`` through the real service; return (request, queued alert jobs)."""
        request = frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": self._member_of_seat_user(user),
                "termination_type": termination_type,
                "termination_reason": "team lead withdrawal",
                "termination_date": frappe.utils.today(),
                "requested_by": frappe.session.user,
                "request_date": frappe.utils.today(),
                "status": "Approved",
                "approved_by": frappe.session.user,
                "approval_date": frappe.utils.now(),
            }
        )
        request.insert()
        request.submit()
        return request

    def _terminate_under_fault(self, user, *extra_faults, termination_type="Voluntary"):
        request = self._terminate_seat_user_member(user, termination_type)
        # begin/commit are patched (execute() commits); rollback is NOT, so the savepoint rollback is real
        with patch("frappe.enqueue") as queued, patch("frappe.db.begin"), patch("frappe.db.commit"):
            with _fault_in_recalculation_of(user) as fired:
                TerminationExecutionService().execute(request)
        self.assertTrue(fired, "the driver fault never fired inside the recalculation")
        return request, self._alert_jobs(queued)

    def _audit_details(self, request):
        return " | ".join(str(row.details) for row in request.audit_trail)

    def _todos_of(self, user):
        member = self._member_of_seat_user(user)
        return frappe.get_all(
            "ToDo",
            filters={"reference_type": "Member", "reference_name": member},
            fields=["name", "allocated_to", "description"],
        )

    def _assert_one_todo_per_recipient(self, user, team, both):
        """ONE ToDo per staff recipient; it names the person, the team, that the account is still active.

        ``both``: a staff account also gets the refusal of the deactivation, in the SAME ToDo."""
        todos = self._todos_of(user)
        recipients = _staff_alert_recipients(user) or ["Administrator"]
        self.assertEqual(sorted(t.allocated_to for t in todos), sorted(recipients), todos)
        for todo in todos:
            self.assertIn(user, todo.description)
            self.assertIn(frappe.db.get_value("User", user, "full_name"), todo.description)
            self.assertIn(team.name, todo.description)
            self.assertIn("still active", todo.description)
            self.assertNotIn("1064", todo.description, "the raw error belongs in the Error Log only")
            self.assertEqual("staff account" in todo.description, both, todo.description)

    def _lead_team(self):
        profile = self._seat_profile()
        team, [(user, volunteer)] = self._team_with_seats(lead=True, profile=profile)
        self.assertEqual(frappe.db.get_value("Team", team.name, "team_lead"), user)
        return team, user, volunteer, profile

    def _assert_taken_off_the_team(self, team, volunteer):
        self.assertFalse(frappe.db.get_value("Team", team.name, "team_lead"), "the lead was left on the team")
        self.assertEqual(
            frappe.db.get_value("Team Member", {"parent": team.name, "volunteer": volunteer}, "is_active"), 0
        )

    def test_a_failed_withdrawal_does_not_keep_the_lead_on_the_team_and_a_disabled_account_gets_one_audit_line(self):
        team, user, volunteer, _profile = self._lead_team()
        request, alerts = self._terminate_under_fault(user)
        self._assert_taken_off_the_team(team, volunteer)
        self.assertEqual(frappe.db.get_value("User", user, "enabled"), 0)
        self.assertEqual(alerts, [], "a disabled account has nothing to protect: no staff alert")
        self.assertEqual(self._todos_of(user), [], "a disabled account has nothing to protect: no staff ToDo")
        self.assertIn("NOT recalculated", self._audit_details(request))

    def test_a_system_manager_account_stays_enabled_so_staff_are_alerted(self):
        team, user, volunteer, _profile = self._lead_team()
        staff = frappe.get_doc("User", user)
        staff.append("roles", {"role": "System Manager"})
        staff.save()
        ensure_role_survives_profile_resync(user, "System Manager")  # the seat's profile would strip it
        self.assertTrue(frappe.db.exists("Has Role", {"parent": user, "role": "System Manager"}))
        request, alerts = self._terminate_under_fault(user)
        self._assert_taken_off_the_team(team, volunteer)
        self.assertEqual(frappe.db.get_value("User", user, "enabled"), 1)
        self.assertEqual(alerts, [], "the ToDo replaces the System Alert")
        self._assert_one_todo_per_recipient(user, team, both=True)
        self.assertIn("left untouched (see ToDo)", self._audit_details(request))

    def test_a_staff_account_left_alone_without_any_failure_gets_a_todo_that_claims_no_failed_recalculation(self):
        """Control: nothing failed, the account is only left untouched (see ToDo). The ToDo must not say
        that a recalculation failed."""
        team, user, volunteer, _profile = self._lead_team()
        staff = frappe.get_doc("User", user)
        staff.append("roles", {"role": "System Manager"})
        staff.save()
        ensure_role_survives_profile_resync(user, "System Manager")
        request = self._terminate_seat_user_member(user)
        with patch("frappe.enqueue"), patch("frappe.db.begin"), patch("frappe.db.commit"):
            TerminationExecutionService().execute(request)
        todos = self._todos_of(user)
        self.assertTrue(todos, "a staff account that was left alone must have a ToDo")
        for todo in todos:
            self.assertIn("staff account", todo.description)
            self.assertNotIn("could not be recalculated", todo.description)

    def test_an_account_whose_save_fails_stays_enabled_so_staff_are_alerted(self):
        team, user, volunteer, _profile = self._lead_team()
        request = self._terminate_seat_user_member(user)
        with patch("frappe.enqueue") as queued, patch("frappe.db.begin"), patch("frappe.db.commit"):
            with _fault_in_recalculation_of(user) as recalculation_fired, driver_fault(
                ORDINARY_DRIVER_ERROR,
                frames={"deactivate_user_account_safe"},
                write_only=True,
                error_class=MySQLdb.ProgrammingError,
            ) as save_fired:
                TerminationExecutionService().execute(request)
        self.assertTrue(recalculation_fired and save_fired, "a fault never fired")
        self._assert_taken_off_the_team(team, volunteer)
        self.assertEqual(frappe.db.get_value("User", user, "enabled"), 1)
        self.assertEqual(self._alert_jobs(queued), [], "the ToDo replaces the System Alert")
        self._assert_one_todo_per_recipient(user, team, both=False)

    def test_a_later_step_that_takes_the_roles_away_leaves_no_todo(self):
        """The team step failed once; the account could not be disabled; a later step (the volunteer
        record's recalculation) removed the seat's profile. Staff are not told about what is repaired.
        (A seat without the lead role: the lead role is only removed by the team step.)"""
        profile = self._seat_profile()
        team, [(user, _volunteer)] = self._team_with_seats(profile=profile)
        self.assertIn(profile, get_user_role_profiles(user))
        request = self._terminate_seat_user_member(user)
        with patch("frappe.enqueue"), patch("frappe.db.begin"), patch("frappe.db.commit"):
            with _fault_in_recalculation(user) as fired, self._account_save_fails():
                TerminationExecutionService().execute(request)
        self.assertTrue(fired)
        self.assertEqual(frappe.db.get_value("User", user, "enabled"), 1)
        self.assertNotIn(profile, get_user_role_profiles(user), "the later step did not take the profile away")
        self.assertEqual(self._todos_of(user), [])
        self.assertIn("NOT recalculated", self._audit_details(request))

    def test_the_todo_escapes_the_name_and_leaves_the_raw_error_to_the_error_log(self):
        team, user, volunteer, _profile = self._lead_team()
        frappe.db.set_value("User", user, "full_name", "<b>Eve</b>", update_modified=False)
        request = self._terminate_seat_user_member(user)
        with patch("frappe.enqueue"), patch("frappe.db.begin"), patch("frappe.db.commit"):
            with _fault_in_recalculation_of(user), self._account_save_fails():
                TerminationExecutionService().execute(request)
        todos = self._todos_of(user)
        self.assertTrue(todos)
        for todo in todos:
            self.assertNotIn("<b>", todo.description)
            self.assertIn("&lt;b&gt;Eve&lt;/b&gt;", todo.description)
            self.assertIn(user, todo.description)
            self.assertIn(team.name, todo.description)
            self.assertNotIn("1064", todo.description)

    def test_a_later_failing_recalculation_of_the_volunteer_step_is_judged_too(self):
        """The team step works; the volunteer step's recalculation fails; the account stays enabled and
        still holds a role that the live state does not give: staff are told."""
        import inspect

        team, user, volunteer, profile = self._lead_team()
        request = self._terminate_seat_user_member(user)

        def only_in_volunteer_step(text, args):
            in_step = any(f.function == "terminate_volunteer_records_safe" for f in inspect.stack())
            return in_step and user in str(args) and "tabError Log" not in text

        with patch("frappe.enqueue"), patch("frappe.db.begin"), patch("frappe.db.commit"):
            with driver_fault(
                ORDINARY_DRIVER_ERROR,
                frames=SYNC_FRAME,
                predicate=only_in_volunteer_step,
                persistent=True,
                error_class=MySQLdb.ProgrammingError,
            ) as fired, self._account_save_fails():
                TerminationExecutionService().execute(request)
        self.assertTrue(fired, "the volunteer step never ran its recalculation")
        self.assertEqual(frappe.db.get_value("User", user, "enabled"), 1)
        self.assertTrue(self._todos_of(user), "an account that still holds roles nobody took away: no ToDo")

    def test_the_direct_termination_endpoint_judges_the_final_account_state_too(self):
        from verenigingen.api.termination_api import execute_safe_termination

        team, user, volunteer, _profile = self._lead_team()
        with patch("frappe.enqueue") as queued, patch("frappe.db.begin"), patch("frappe.db.commit"):
            with _fault_in_recalculation_of(user) as fired:
                result = execute_safe_termination(self._member_of_seat_user(user), "Voluntary")
        self.assertTrue(fired)
        self._assert_taken_off_the_team(team, volunteer)
        self.assertEqual(frappe.db.get_value("User", user, "enabled"), 0)
        self.assertEqual(self._alert_jobs(queued), [])
        self.assertTrue(any("NOT recalculated" in error for error in result["errors"]), result)
        self.assertEqual(self._todos_of(user), [], "a disabled account has nothing to protect: no staff ToDo")

    def test_a_team_lead_role_that_cannot_be_removed_does_not_stop_the_termination(self):
        """The refusal of an ordinary change (``_remove_team_lead_role``) must not leak into a termination:
        the lead and the seat are removed, the places are counted, and the failure is one error line."""
        team, user, volunteer, _profile = self._lead_team()
        self.assertTrue(frappe.db.exists("Has Role", {"parent": user, "role": "Team Lead"}))
        request = self._terminate_seat_user_member(user)
        with patch("frappe.enqueue") as queued, patch("frappe.db.begin"), patch("frappe.db.commit"):
            with driver_fault(
                ORDINARY_DRIVER_ERROR,
                frames={"_remove_team_lead_role"},
                predicate=lambda text, args: "tabHas Role" in text,
                persistent=True,
                error_class=MySQLdb.ProgrammingError,
            ) as fired:
                TerminationExecutionService().execute(request)
        self.assertTrue(fired, "the driver fault never fired inside the removal of the role")
        self._assert_taken_off_the_team(team, volunteer)
        details = self._audit_details(request)
        self.assertIn("Team Lead role could not be changed", details)
        self.assertNotIn("could not be suspended", details)
        self.assertEqual(self._alert_jobs(queued), [], "a refusal queued the alert of an ordinary change")

    def test_control_without_a_failure_no_alert_and_no_audit_line(self):
        team, user, volunteer, _profile = self._lead_team()
        request = self._terminate_seat_user_member(user)
        with patch("frappe.enqueue") as queued, patch("frappe.db.begin"), patch("frappe.db.commit"):
            TerminationExecutionService().execute(request)
        self._assert_taken_off_the_team(team, volunteer)
        self.assertEqual(frappe.db.get_value("User", user, "enabled"), 0)
        self.assertEqual(self._alert_jobs(queued), [])
        self.assertNotIn("NOT recalculated", self._audit_details(request))

    def test_after_a_termination_an_ordinary_team_change_is_still_refused(self):
        _team, user, _volunteer, _profile = self._lead_team()
        self._terminate_under_fault(user)
        other_team, _people = self._team_with_seats()
        self._refused_removal(other_team)

    def test_a_lock_error_in_the_recalculation_still_propagates_out_of_the_termination_step(self):
        _team, user, _volunteer, _profile = self._lead_team()
        member = self._member_of_seat_user(user)
        with driver_fault(1205, frames=SYNC_FRAME, predicate=lambda text, args: user in str(args)) as fired:
            with self.assertRaises(frappe.QueryTimeoutError):
                suspend_team_memberships_safe(member, frappe.utils.today(), "t", unwithdrawn=[])
        self.assertTrue(fired)

    def test_a_reactivated_account_gets_no_lead_and_no_seat_rights_back(self):
        team, user, volunteer, profile = self._lead_team()
        self._terminate_under_fault(user)
        self.assertEqual(frappe.db.get_value("User", user, "enabled"), 0)
        reactivate_user_account_safe(self._member_of_seat_user(user), "appeal")
        self.assertFalse(frappe.db.get_value("Team", team.name, "team_lead"))
        self.assertNotIn(profile, get_user_role_profiles(user))
        self.assertNotIn(self.seat_role, frappe.get_roles(user))
        self.assertFalse(frappe.db.exists("Has Role", {"parent": user, "role": "Team Lead"}))

    # ------------------------------ a termination after a suspension: nothing the suspension kept comes back

    def _suspend_then_terminate(self, user, suspension_fault=False, profile=None):
        """Suspend the member (optionally with the recalculation failing), then terminate them.

        With ``profile``: the suspension must have left that profile on the account, or the test would
        not start from the state it claims."""
        member = self._member_of_seat_user(user)
        if suspension_fault:
            with patch("frappe.enqueue"), _fault_in_recalculation_of(user) as fired:
                suspend_member_safe(member, "pause")
            self.assertTrue(fired, "the driver fault never fired inside the suspension")
        else:
            suspend_member_safe(member, "pause")
        self.assertEqual(frappe.db.get_value("Member", member, "status"), "Suspended")
        if profile:
            self.assertIn(profile, get_user_role_profiles(user), "the failed suspension withdrew the profile")
        request = self._terminate_seat_user_member(user)
        with patch("frappe.enqueue"), patch("frappe.db.begin"), patch("frappe.db.commit"):
            TerminationExecutionService().execute(request)
        self.assertEqual(frappe.db.get_value("Member", member, "status"), "Quit")  # Voluntary
        return request

    def _assert_holds_nothing_of_the_seat(self, user, team, profile):
        self.assertFalse(frappe.db.get_value("Team", team.name, "team_lead"), "the lead is on the team again")
        self.assertNotIn(profile, get_user_role_profiles(user))
        self.assertNotIn(self.seat_role, frappe.get_roles(user))
        self.assertFalse(frappe.db.exists("Has Role", {"parent": user, "role": "Team Lead"}))

    def test_terminated_while_suspended_nothing_comes_back_by_any_later_save_or_unsuspension(self):
        team, user, volunteer, profile = self._lead_team()
        self._suspend_then_terminate(user)
        self._assert_holds_nothing_of_the_seat(user, team, profile)
        refused = unsuspend_member_safe(self._member_of_seat_user(user), "back")
        self.assertFalse(refused["success"], refused)
        frappe.get_doc("Team", team.name).save()
        frappe.get_doc("User", user).save()
        reactivate_user_account_safe(self._member_of_seat_user(user), "appeal")
        self._assert_holds_nothing_of_the_seat(user, team, profile)
        self.assertEqual(
            frappe.db.get_value("Team Member", {"parent": team.name, "volunteer": volunteer}, "is_active"), 0
        )

    def test_restoring_the_places_of_a_member_terminated_while_suspended_restores_nothing(self):
        """Called directly (the status guard of unsuspend is not in the way): the places the termination
        ended are not the suspension's any more."""
        team, user, volunteer, profile = self._lead_team()
        self._suspend_then_terminate(user)
        restored = restore_team_memberships_safe(self._member_of_seat_user(user), "appeal")
        self.assertEqual(restored, 0)
        self.assertEqual(
            frappe.db.get_value("Team Member", {"parent": team.name, "volunteer": volunteer}, "is_active"), 0
        )
        self._assert_holds_nothing_of_the_seat(user, team, profile)

    def test_terminated_after_a_suspension_whose_withdrawal_failed_the_termination_takes_the_roles_away(self):
        """The suspension could not recalculate the roles (the result said so). The termination that
        follows has no active place left to end, but it owns the roles now: it must retry the withdrawal."""
        team, user, _volunteer, profile = self._lead_team()
        self._suspend_then_terminate(user, suspension_fault=True, profile=profile)
        self.assertEqual(frappe.db.get_value("User", user, "enabled"), 0)
        self._assert_holds_nothing_of_the_seat(user, team, profile)

    def test_a_suspension_that_is_not_followed_by_a_termination_still_gives_the_seat_back(self):
        """Control: the same fixture, suspended only: the unsuspension restores the seat and the rights."""
        team, user, volunteer, profile = self._lead_team()
        member = self._member_of_seat_user(user)
        suspend_member_safe(member, "pause")
        self.assertNotIn(profile, get_user_role_profiles(user))
        unsuspend_member_safe(member, "back")
        self.assertIn(profile, get_user_role_profiles(user))
        self.assertIn(self.seat_role, frappe.get_roles(user))
        self.assertTrue(frappe.db.exists("Has Role", {"parent": user, "role": "Team Lead"}))

    # ------------------------------------------- suspension (not termination) keeps the ordinary rule

    def test_a_suspension_whose_withdrawal_fails_removes_the_lead_and_says_so(self):
        """A suspension is temporary: the seat is ended whatever happens to the rights, the result names
        the failure, and no staff alert is made (that is for a termination whose account stays enabled)."""
        team, user, volunteer, _profile = self._lead_team()
        member = self._member_of_seat_user(user)
        with patch("frappe.enqueue") as queued, _fault_in_recalculation_of(user) as fired:
            result = suspend_member_safe(member, "pause")
        self.assertTrue(fired)
        self._assert_taken_off_the_team(team, volunteer)
        self.assertTrue(any("NOT recalculated" in str(e) for e in result["errors"]), result["errors"])
        self.assertEqual(self._alert_jobs(queued), [])

    def test_suspension_removes_the_lead_and_unsuspension_gives_the_seat_and_the_lead_back(self):
        team, user, volunteer, _profile = self._lead_team()
        member = self._member_of_seat_user(user)
        result = suspend_member_safe(member, "pause")
        self.assertEqual(result["errors"], [])
        self._assert_taken_off_the_team(team, volunteer)
        result = unsuspend_member_safe(member, "back")
        self.assertEqual(result["errors"], [])
        self.assertEqual(frappe.db.get_value("Team Member", {"parent": team.name, "volunteer": volunteer}, "is_active"), 1)
        # #4821: the seat ended by a suspension is given back, the lead with it
        self.assertEqual(frappe.db.get_value("Team", team.name, "team_lead"), user)

    # --------------------------------------- the ToDo exists only when the termination is committed

    def _flaky_tracking(self, failure):
        """``_update_tracking`` (runs after the report) fails once with ``failure``, then works."""
        real = TerminationExecutionService._update_tracking
        calls = []

        def flaky(service, *args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise failure
            return real(service, *args, **kwargs)

        return patch.object(TerminationExecutionService, "_update_tracking", flaky)

    def _account_save_fails(self):
        return driver_fault(
            ORDINARY_DRIVER_ERROR,
            frames={"deactivate_user_account_safe"},
            write_only=True,
            persistent=True,  # the retry must fail the same way
            error_class=MySQLdb.ProgrammingError,
        )

    def test_a_termination_that_rolls_back_after_the_report_leaves_no_todo(self):
        team, user, volunteer, _profile = self._lead_team()
        request = self._terminate_seat_user_member(user)
        with patch("frappe.enqueue"), patch("frappe.db.begin"), patch("frappe.db.commit"):
            with _fault_in_recalculation_of(user), self._account_save_fails(), self._flaky_tracking(
                ValueError("tracking failed")
            ):
                with self.assertRaises(Exception):
                    TerminationExecutionService().execute(request)
        self.assertEqual(self._todos_of(user), [], "a message for a termination that did not happen")
        self.assertEqual(frappe.db.get_value("Team", team.name, "team_lead"), user)

    def test_a_retry_after_a_deadlock_leaves_exactly_one_todo(self):
        team, user, volunteer, _profile = self._lead_team()
        request = self._terminate_seat_user_member(user)
        with patch("frappe.enqueue"), patch("frappe.db.begin"), patch("frappe.db.commit"):
            with _fault_in_recalculation_of(user), self._account_save_fails(), self._flaky_tracking(
                frappe.QueryDeadlockError("deadlock")
            ):
                with self.assertRaises(frappe.QueryDeadlockError):
                    TerminationExecutionService().execute(request)
                self.assertEqual(self._todos_of(user), [])
                request.reload()
                TerminationExecutionService().execute(request)
        self._assert_one_todo_per_recipient(user, team, both=False)

    # ------------------------------------------------ only the terminated person's failure is tolerated

    def test_the_tolerance_covers_only_the_named_person(self):
        team, people = self._team_with_seats(count=2)
        (user_a, _va), (user_b, _vb) = people
        with patch("frappe.enqueue"), tolerate_failed_withdrawal(user_a):
            self._refused_removal(team, of_user=user_b)  # the other person's failure still refuses the save

    def test_the_tolerance_does_cover_the_named_person_in_the_same_save(self):
        team, people = self._team_with_seats(count=2)
        (user_a, _va), (user_b, _vb) = people
        with tolerate_failed_withdrawal(user_b) as failed, _fault_in_recalculation_of(user_b) as fired:
            self._empty_the_team(team)
        self.assertTrue(fired)
        self.assertEqual([user for user, _error, _team in failed], [user_b])

    # --------------------------------------- an account that is enabled again after a failed withdrawal

    ENABLING_HELPER = (
        "verenigingen.services.member.account.user_role_profile_calculator._recalculate_roles_for_enabling"
    )

    def _enable_on_the_form(self, user):
        """What ticking "Enabled" on the User form does: load, set, save."""
        account = frappe.get_doc("User", user)
        account.enabled = 1
        account.save()

    def test_enabling_the_account_by_hand_after_a_failed_withdrawal_recalculates_the_roles(self):
        """The failed withdrawal left the seat's profile on a disabled account. Enabling it recalculates
        from the live teams, so the old profile and roles do not come back."""
        team, user, volunteer, profile = self._lead_team()
        self._terminate_under_fault(user)
        self.assertEqual(frappe.db.get_value("User", user, "enabled"), 0)
        self.assertIn(profile, get_user_role_profiles(user), "the failed recalculation left no profile")
        self._enable_on_the_form(user)
        self.assertNotIn(profile, get_user_role_profiles(user))
        self.assertNotIn(self.seat_role, frappe.get_roles(user))

    def test_enabling_an_account_whose_member_still_has_a_live_seat_keeps_the_roles(self):
        """Control: nobody left the team, so the recalculation finds the seat and the roles stay."""
        _team, [(user, _volunteer)] = self._team_with_seats(profile=(profile := self._seat_profile()))
        self.assertIn(profile, get_user_role_profiles(user))
        frappe.db.set_value("User", user, "enabled", 0, update_modified=False)
        self._enable_on_the_form(user)
        self.assertEqual(frappe.db.get_value("User", user, "enabled"), 1)
        self.assertIn(profile, get_user_role_profiles(user))
        self.assertIn(self.seat_role, frappe.get_roles(user))

    def test_enabling_is_refused_when_the_roles_cannot_be_recalculated(self):
        team, user, volunteer, profile = self._lead_team()
        self._terminate_under_fault(user)
        with _fault_in_recalculation_of(user) as fired:
            with self.assertRaises(RoleProfileWithdrawalError) as caught:
                self._enable_on_the_form(user)
        self.assertTrue(fired, "the driver fault never fired inside the recalculation")
        self.assertIn("could not be recalculated", str(caught.exception))
        self.assertNotIn("Traceback", str(caught.exception))

    def test_enabling_leaves_users_without_a_member_and_staff_accounts_as_they_were(self):
        orphan = self.create_test_user(f"nomember.{frappe.generate_hash(length=6)}@test.invalid")
        self.track_doc("User", orphan.name)
        frappe.db.set_value("User", orphan.name, "enabled", 0, update_modified=False)
        _team, user, _volunteer, profile = self._lead_team()
        # a profile that carries System Manager, or saving the user would drop the role again
        suffix = frappe.generate_hash(length=6)
        frappe.get_doc(
            {"doctype": "Role Profile", "role_profile": f"Staff Profile {suffix}", "roles": [{"role": "System Manager"}]}
        ).insert()
        self.track_doc("Role Profile", f"Staff Profile {suffix}")
        staff = frappe.get_doc("User", user)
        staff.append("role_profiles", {"role_profile": f"Staff Profile {suffix}"})
        staff.save()
        self.assertIn("System Manager", frappe.get_roles(user))
        frappe.db.set_value("User", user, "enabled", 0, update_modified=False)
        with patch(self.ENABLING_HELPER) as helper, _fault_in_recalculation_of(user):
            self._enable_on_the_form(orphan.name)
            self._enable_on_the_form(user)  # a staff account is not recalculated, so no refusal either
        self.assertEqual(
            sorted(call.args[0] for call in helper.call_args_list), [], "a user without a task was recalculated"
        )

    def test_the_callers_that_recalculate_themselves_do_not_recalculate_twice(self):
        _team, user, _volunteer, _profile = self._lead_team()
        member = self._member_of_seat_user(user)
        suspend_member_safe(member, "pause")
        with patch(self.ENABLING_HELPER) as helper:
            unsuspend_member_safe(member, "back")
        self.assertEqual(helper.call_count, 0, "unsuspend recalculated the roles a second time")
        frappe.db.set_value("User", user, "enabled", 0, update_modified=False)
        with patch(self.ENABLING_HELPER) as helper:
            reactivate_user_account_safe(member, "appeal")
        self.assertEqual(helper.call_count, 0, "a reactivation recalculated the roles a second time")
        self.assertEqual(frappe.db.get_value("User", user, "enabled"), 1)
