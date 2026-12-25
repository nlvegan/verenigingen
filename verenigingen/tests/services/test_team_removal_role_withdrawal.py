"""Taking a seat away (leaving a Team, losing the Team lead seat) must not
succeed silently when the user's roles could not be recalculated.

Before: the hooks and ``auto_sync_on_role_change`` swallowed an ordinary failure, so the save completed
and the user kept the roles of the seat. Now such a failure refuses the save (it rolls back, so the same
save can be repeated) and staff get one System Alert per user that survives the rollback.

The failure is injected at the MySQLdb driver (``driver_fault``), below every layer that could swallow it;
no business method is mocked. Granting a seat keeps the older log-and-continue behaviour.
"""

import frappe

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.services.member.account.user_role_profile_calculator import _alert_staff_after_rollback
from verenigingen.tests.utils.base import VereningingenTestCase

SYNC_FRAME = {"sync_user_role_profile"}
ORDINARY_DRIVER_ERROR = 1064  # not a 1205/1213: those already propagate (#1888)


def _ordinary_fault():
    """First statement the user-role-profile recalculation issues fails with an ordinary driver error."""
    import MySQLdb

    return driver_fault(ORDINARY_DRIVER_ERROR, frames=SYNC_FRAME, error_class=MySQLdb.ProgrammingError)


class TestTeamRemovalRoleWithdrawal(VereningingenTestCase):
    def _withdrawal_alert_type(self, user):
        return f"role_profile_withdrawal_failed:{user}"

    def _withdrawal_alerts_for(self, user):
        return frappe.get_all(
            "System Alert",
            filters={"alert_type": self._withdrawal_alert_type(user)},
            fields=["name", "status", "occurrence_count"],
        )

    def _cleanup_withdrawal_alerts_of(self, user):
        # The alert is committed after the rollback, so no rollback cleans it up.
        alert_type = self._withdrawal_alert_type(user)
        self.addCleanup(lambda: frappe.db.delete("System Alert", {"alert_type": alert_type}))

    def _team_with_one_seat(self, lead=False):
        """A saved Team holding one active seat for a user-bearing volunteer: (team, user, volunteer)."""
        member = self.create_test_member(
            first_name="Seat",
            last_name="Holder",
            email=f"seat.{frappe.generate_hash(length=6)}@test.invalid",
            status="Active",
        )
        user = self.create_test_user(member.email)
        self.track_doc("User", user.name)
        member.db_set("user", user.name, update_modified=False)
        volunteer = self.create_test_volunteer(member=member.name)
        suffix = frappe.generate_hash(length=6)
        role = frappe.get_doc(
            {
                "doctype": "Team Role",
                "role_name": f"Seat Role {suffix}",
                "permissions_level": "Basic",
                "is_team_leader": 1 if lead else 0,
                "is_unique": 0,
                "is_active": 1,
            }
        ).insert()
        self.track_doc("Team Role", role.name)
        team = frappe.get_doc(
            {
                "doctype": "Team",
                "team_name": f"Seat Team {suffix}",
                "status": "Active",
                "team_type": "Project Team",
                "start_date": frappe.utils.today(),
                "description": "seat withdrawal",
            }
        ).insert()
        self.track_doc("Team", team.name)
        team.append(
            "team_members",
            {
                "volunteer": volunteer.name,
                "team_role": role.name,
                "from_date": frappe.utils.today(),
                "is_active": 1,
                "status": "Active",
            },
        )
        team.save()
        self._cleanup_withdrawal_alerts_of(user.name)
        return frappe.get_doc("Team", team.name), user.name, volunteer.name

    def _empty_the_team(self, team):
        team.set("team_members", [])
        team.save()

    # ------------------------------------------------------------ leaving a team

    def test_removal_is_refused_when_the_recalculation_fails(self):
        team, _user, _volunteer = self._team_with_one_seat()
        with _ordinary_fault() as fired:
            with self.assertRaises(frappe.ValidationError):
                self._empty_the_team(team)
        self.assertTrue(fired, "the driver fault never fired inside the recalculation")

    def test_an_inactive_seat_is_refused_the_same_way(self):
        team, _user, _volunteer = self._team_with_one_seat()
        team.team_members[0].is_active = 0
        team.team_members[0].status = "Inactive"
        with _ordinary_fault() as fired:
            with self.assertRaises(frappe.ValidationError):
                team.save()
        self.assertTrue(fired)

    def test_a_refused_removal_alerts_staff_after_the_rollback(self):
        team, user, _volunteer = self._team_with_one_seat()
        with _ordinary_fault() as fired:
            with self.assertRaises(frappe.ValidationError):
                self._empty_the_team(team)
        self.assertTrue(fired)
        self.assertEqual(self._withdrawal_alerts_for(user), [], "no alert before the rollback: it would be rolled back too")
        frappe.db.rollback()  # what the request does with the refused save
        alerts = self._withdrawal_alerts_for(user)
        self.assertEqual(len(alerts), 1, alerts)
        self.assertEqual(alerts[0].status, "Active")

    def test_repeated_failures_for_one_user_alert_once_and_other_users_separately(self):
        first, second = f"a.{frappe.generate_hash(length=6)}@test.invalid", f"b.{frappe.generate_hash(length=6)}@test.invalid"
        for user in (first, second):
            self._cleanup_withdrawal_alerts_of(user)
        for _attempt in range(3):
            _alert_staff_after_rollback(first, "boom")
            frappe.db.rollback()
        _alert_staff_after_rollback(second, "boom")
        frappe.db.rollback()
        self.assertEqual([(a.status, a.occurrence_count) for a in self._withdrawal_alerts_for(first)], [("Active", 3)])
        self.assertEqual(len(self._withdrawal_alerts_for(second)), 1)

    def test_removal_succeeds_without_a_fault_and_raises_no_alert(self):
        team, user, _volunteer = self._team_with_one_seat()
        self._empty_the_team(team)
        self.assertEqual(frappe.db.count("Team Member", {"parent": team.name}), 0)
        self.assertEqual(self._withdrawal_alerts_for(user), [])

    # ---------------------------------------------------------- granting stays as it was

    def test_adding_a_seat_still_logs_and_continues_when_the_recalculation_fails(self):
        team, user, _volunteer = self._team_with_one_seat()
        self._empty_the_team(team)
        member = self.create_test_member(
            first_name="Grant",
            last_name="Seat",
            email=f"grant.{frappe.generate_hash(length=6)}@test.invalid",
            status="Active",
        )
        grantee = self.create_test_user(member.email)
        self.track_doc("User", grantee.name)
        member.db_set("user", grantee.name, update_modified=False)
        volunteer = self.create_test_volunteer(member=member.name)
        role = frappe.db.get_value("Team Role", {"is_active": 1, "is_team_leader": 0}, "name")
        self.assertTrue(role, "no non-leader Team Role to build the grant with")
        team = frappe.get_doc("Team", team.name)
        team.append(
            "team_members",
            {
                "volunteer": volunteer.name,
                "team_role": role,
                "from_date": frappe.utils.today(),
                "is_active": 1,
                "status": "Active",
            },
        )
        with _ordinary_fault() as fired:
            team.save()
        self.assertTrue(fired)
        self.assertEqual(frappe.db.count("Team Member", {"parent": team.name}), 1)
        self.assertEqual(self._withdrawal_alerts_for(grantee.name), [])

    # ----------------------------------------------------------- other revocation steps

    def test_losing_the_team_lead_seat_is_refused_when_the_recalculation_fails(self):
        team, user, _volunteer = self._team_with_one_seat(lead=True)
        self.assertEqual(frappe.db.get_value("Team", team.name, "team_lead"), user)
        with _ordinary_fault() as fired:
            with self.assertRaises(frappe.ValidationError):
                self._empty_the_team(team)
        self.assertTrue(fired)
