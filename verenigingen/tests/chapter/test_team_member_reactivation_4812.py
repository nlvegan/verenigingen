"""Team rows: which of `is_active` and `status` decides, and who a responsibility may name (#4812).

`Team Member.is_active` and `.status` say the same thing twice, and permission checks read
both of them. When a save leaves them contradicting each other, the field that was changed
decides; without one clear change the row is inactive.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.services.termination.termination_integration import suspend_team_memberships_safe
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.doctype.team.team import has_team_permission


class TeamRows4812Base(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member()
        self.volunteer = self.create_test_volunteer(member_name=self.member.name)
        self.team = self._team_with(self.volunteer)

    def _team_with(self, volunteer, **row):
        team = self.create_test_team()
        self.create_test_team_member(team.name, volunteer.name, **row)
        return frappe.get_doc("Team", team.name)

    def _save_row(self, **values):
        """Change the first member row as the form does: load, change, save. Returns the messages."""
        team = frappe.get_doc("Team", self.team.name)
        team.team_members[0].update(values)
        return self._save(team)

    @staticmethod
    def _save(team):
        frappe.clear_messages()
        team.save()
        return " | ".join(str(m.get("message")) for m in frappe.get_message_log())

    def _state(self, row_name=None):
        row = frappe.db.get_value(
            "Team Member", row_name or self.team.team_members[0].name, ["is_active", "status"], as_dict=True
        )
        return row.is_active, row.status

    def _store(self, **values):
        """Put the stored row in a state that a save would not leave behind."""
        frappe.db.set_value("Team Member", self.team.team_members[0].name, values)


class TestTheChangedFieldDecides(TeamRows4812Base):
    def test_ticking_is_active_reactivates(self):
        for status in ("Inactive", "Completed", "On Leave"):
            with self.subTest(status=status):
                self._save_row(is_active=0, status=status)
                self.assertEqual(self._state(), (0, status), "fixture: the row is inactive")
                self._save_row(is_active=1)
                self.assertEqual(self._state(), (1, "Active"))

    def test_setting_status_active_reactivates(self):
        self._save_row(is_active=0)
        self.assertEqual(self._state(), (0, "Inactive"))
        self._save_row(status="Active")
        self.assertEqual(self._state(), (1, "Active"))

    def test_one_changed_field_still_deactivates(self):
        self._save_row(is_active=0)
        self.assertEqual(self._state(), (0, "Inactive"))
        self._save_row(is_active=1, status="Active")
        for status in ("Inactive", "Completed", "On Leave"):
            with self.subTest(status=status):
                self._save_row(status=status)
                self.assertEqual(self._state(), (0, status))
                self._save_row(is_active=1, status="Active")

    def test_a_stored_contradiction_is_not_a_change(self):
        """Saving a team for another reason never activates a row."""
        for stored, expected in (
            ({"is_active": 1, "status": "Completed"}, (0, "Completed")),
            ({"is_active": 0, "status": "Active"}, (0, "Inactive")),
        ):
            with self.subTest(stored=stored):
                self._store(**stored)
                self._save_row(role="Unrelated change")
                self.assertEqual(self._state(), expected)

    def test_two_changes_that_contradict_stay_inactive(self):
        self._save_row(is_active=0)
        self._save_row(is_active=1, status="On Leave")
        self.assertEqual(self._state(), (0, "On Leave"))

    def test_a_new_row_that_contradicts_itself_is_inactive(self):
        for values, expected in (
            ({"is_active": 1, "status": "Inactive"}, (0, "Inactive")),
            ({"is_active": 0, "status": "Active"}, (0, "Inactive")),
        ):
            with self.subTest(values=values):
                row = self.create_test_team_member(self.team.name, self.volunteer.name, **values)
                self.assertEqual(self._state(row.name), expected)

    def test_a_reactivated_leader_is_seen_by_the_leader_check(self):
        """The leader check reads is_active, so it has to run after the fields agree."""
        role = self.ensure_team_role("Lead 4812", {"is_team_leader": 1})
        self.team = self._team_with(self.volunteer, team_role_name=role.name)
        self.assertIn("at least one active team leader", self._save_row(is_active=0))
        self.assertNotIn("at least one active team leader", self._save_row(status="Active"))


class TestReactivationGivesAccess(TeamRows4812Base):
    def setUp(self):
        super().setUp()
        self.user = self.create_test_user(
            f"team4812-{frappe.generate_hash(length=8)}0@example.com", roles=["Verenigingen Member"]
        ).name
        frappe.db.set_value("Member", self.member.name, "user", self.user)

    def _has_access(self):
        return has_team_permission(frappe.get_doc("Team", self.team.name), self.user, "read")

    def test_access_follows_the_deliberate_change(self):
        self.assertTrue(self._has_access())
        self._save_row(is_active=0)
        self.assertFalse(self._has_access())
        self._save_row(role="Unrelated change")
        self.assertFalse(self._has_access())
        self._save_row(status="Active")
        self.assertTrue(self._has_access())

    def test_deactivating_in_a_form_opened_before_a_suspension_does_not_reactivate(self):
        """Suspension writes the row without touching Team.modified, so an open form still saves.
        Compared with the suspended row, "Inactive" in that form looks like a tick of is_active."""
        for change in ({"is_active": 0}, {"status": "Inactive"}):
            with self.subTest(change=change):
                self._save_row(is_active=1, status="Active", notes=None, to_date=None)
                open_form = frappe.get_doc("Team", self.team.name)
                self.assertEqual(suspend_team_memberships_safe(self.member.name, today(), "test"), 1)
                open_form.team_members[0].update(change)
                message = self._save(open_form)
                self.assertEqual(self._state(), (0, "Inactive"))
                self.assertFalse(self._has_access())
                self.assertIn("suspended", message)

    def test_a_suspended_row_can_be_reactivated_from_a_current_form(self):
        suspend_team_memberships_safe(self.member.name, today(), "test")
        self._save_row(is_active=1)
        self.assertEqual(self._state(), (1, "Active"))


class TestActiveRowWithAPastEndDate(TeamRows4812Base):
    HINT = "end date"

    def setUp(self):
        super().setUp()
        self._save_row(from_date=add_days(today(), -30))

    def test_reactivating_says_that_the_end_date_has_passed(self):
        past = add_days(today(), -5)
        self._save_row(is_active=0, to_date=past)
        self.assertIn(self.HINT, self._save_row(is_active=1))
        self.assertEqual(self._state(), (1, "Active"))
        row_name = self.team.team_members[0].name
        self.assertEqual(str(frappe.db.get_value("Team Member", row_name, "to_date")), past)
        self.assertNotIn(self.HINT, self._save_row(role="Unrelated change"), "one hint, not one per save")

    def test_no_hint_when_the_end_date_has_not_passed(self):
        self._save_row(is_active=0, to_date=today())
        self.assertNotIn(self.HINT, self._save_row(is_active=1))

    def test_no_hint_for_an_inactive_row(self):
        self.assertNotIn(self.HINT, self._save_row(is_active=0, to_date=add_days(today(), -5)))


class TestResponsibilityStaysInTheTeam(TeamRows4812Base):
    REFUSAL = "not a member of this team"

    def setUp(self):
        super().setUp()
        self.own_row = self.team.team_members[0].name
        other_member = self.create_test_member()
        other_volunteer = self.create_test_volunteer(member_name=other_member.name)
        self.foreign_row = self._team_with(other_volunteer).team_members[0].name

    def _assign(self, row_name):
        self.team.append("key_responsibilities", {"responsibility": "Minutes", "assigned_to": row_name})
        self.team.save()

    def _store_foreign_assignment(self):
        """A wrong assignment from before the check existed."""
        self._assign(self.own_row)
        frappe.db.set_value(
            "Team Responsibility", self.team.key_responsibilities[0].name, "assigned_to", self.foreign_row
        )
        self.team = frappe.get_doc("Team", self.team.name)
        self.assertEqual(self.team.key_responsibilities[0].assigned_to, self.foreign_row)

    def test_a_member_of_this_team_can_be_assigned(self):
        self._assign(self.own_row)
        self.assertEqual(
            frappe.db.get_value("Team Responsibility", {"parent": self.team.name}, "assigned_to"), self.own_row
        )

    def test_a_new_assignment_outside_the_team_is_refused(self):
        with self.assertRaisesRegex(frappe.ValidationError, self.REFUSAL):
            self._assign(self.foreign_row)

    def test_a_changed_assignment_outside_the_team_is_refused(self):
        self._assign(self.own_row)
        self.team.key_responsibilities[0].assigned_to = self.foreign_row
        with self.assertRaisesRegex(frappe.ValidationError, self.REFUSAL):
            self.team.save()

    def test_an_existing_wrong_assignment_does_not_block_saving(self):
        self._store_foreign_assignment()
        self.team.key_responsibilities[0].status = "Completed"
        self.assertNotIn(self.REFUSAL, self._save(self.team))
        self.assertEqual(
            frappe.db.get_value("Team Responsibility", {"parent": self.team.name}, "status"), "Completed"
        )

    def test_an_existing_wrong_assignment_does_not_cover_another_row(self):
        self._store_foreign_assignment()
        with self.assertRaisesRegex(frappe.ValidationError, self.REFUSAL):
            self._assign(self.foreign_row)

    def test_a_member_removed_in_the_same_save_cannot_be_assigned(self):
        self.team.team_members = []
        with self.assertRaisesRegex(frappe.ValidationError, self.REFUSAL):
            self._assign(self.own_row)
