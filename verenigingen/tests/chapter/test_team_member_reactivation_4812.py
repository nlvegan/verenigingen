"""Team rows: which of `is_active` and `status` decides, and who a responsibility may name (#4812).

`Team Member.is_active` and `.status` say the same thing twice, and permission checks read
both of them. When a save leaves them contradicting each other, the field that was changed
decides; without one clear change the row is inactive.
"""

import threading
from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from verenigingen.services.termination.termination_integration import (
    restore_team_memberships_safe,
    suspend_team_memberships_safe,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.attr_patching import patch_db_attr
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

    def test_a_flag_sent_as_text_means_the_same(self):
        """Python callers and API clients may send "0" and "1"; "0" is truthy."""
        self._save_row(is_active="0")
        self.assertEqual(self._state(), (0, "Inactive"))
        self._save_row(is_active="0", status="Active")
        self.assertEqual(self._state(), (1, "Active"), "only the status changed")
        self._store(is_active=1, status="Completed")
        self._save_row(is_active="1")
        self.assertEqual(self._state(), (0, "Completed"), "nothing changed")
        self._save_row(is_active="1")
        self.assertEqual(self._state(), (1, "Active"), "only the flag changed")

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

    def test_the_last_day_counts_too(self):
        """Reactivated on the day of a suspension: from tomorrow the row has a past end date."""
        self._save_row(is_active=0, to_date=today())
        self.assertIn(self.HINT, self._save_row(is_active=1))

    def test_no_hint_when_the_end_date_is_later(self):
        self._save_row(is_active=0, to_date=add_days(today(), 1))
        self.assertNotIn(self.HINT, self._save_row(is_active=1))

    def test_a_changed_end_date_on_an_active_row_gives_the_hint(self):
        self.assertIn(self.HINT, self._save_row(to_date=add_days(today(), -5)))
        self.assertIn(self.HINT, self._save_row(to_date=add_days(today(), -3)))
        self.assertEqual(self._state(), (1, "Active"))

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

    def test_a_copied_team_starts_without_assignments(self):
        """The copy has its own member rows, so the assignments of the original do not fit it."""
        self._assign(self.own_row)
        copy = frappe.copy_doc(self.team, ignore_no_copy=False)
        copy.team_name = f"{self.team.team_name} copy"
        copy.insert()
        self.factory.track_document("Team", copy.name, priority=1)
        self.assertEqual([(r.responsibility, r.assigned_to) for r in copy.key_responsibilities], [("Minutes", None)])

    def test_a_member_removed_in_the_same_save_cannot_be_assigned(self):
        self.team.team_members = []
        with self.assertRaisesRegex(frappe.ValidationError, self.REFUSAL):
            self._assign(self.own_row)


class TestAFormOpenedBeforeASuspension(TeamRows4812Base):
    """Suspension and restore write the member rows directly. They mark the Team as changed, so
    a form that was opened before gets Frappe's own "modified after you opened it" refusal."""

    CHANGES = ({}, {"is_active": 0}, {"status": "Inactive"}, {"status": "On Leave"}, {"notes": "Phoned"})

    def setUp(self):
        super().setUp()
        self.other_team = self._team_with(self.volunteer)

    def _assert_refused(self, open_forms, expected_state):
        for form in open_forms:
            with self.subTest(team=form.name, change=form.team_members[0].status):
                with self.assertRaises(frappe.TimestampMismatchError):
                    form.save()
                self.assertEqual(self._state(form.team_members[0].name), expected_state)

    def _open_forms(self, change):
        forms = [frappe.get_doc("Team", name) for name in (self.team.name, self.other_team.name)]
        for form in forms:
            form.team_members[0].update(change)
        return forms

    def test_after_a_suspension_the_old_form_is_refused(self):
        for change in self.CHANGES:
            with self.subTest(change=change):
                forms = self._open_forms(change)
                self.assertEqual(suspend_team_memberships_safe(self.member.name, today(), "test"), 2)
                self._assert_refused(forms, (0, "Inactive"))
                self.assertEqual(restore_team_memberships_safe(self.member.name, "test"), 2)

    def test_after_a_restore_the_old_form_is_refused(self):
        suspend_team_memberships_safe(self.member.name, today(), "test")
        forms = self._open_forms({})
        self.assertEqual(restore_team_memberships_safe(self.member.name, "test"), 2)
        self._assert_refused(forms, (1, "Active"))

    def test_the_team_shows_who_changed_it(self):
        user = self.create_test_user(f"susp4812-{frappe.generate_hash(length=8)}0@example.com").name
        with self.set_user(user):
            suspend_team_memberships_safe(self.member.name, today(), "test")
        self.assertEqual(frappe.db.get_value("Team", self.team.name, "modified_by"), user)

    def test_a_team_without_a_changed_row_is_not_marked(self):
        self._save_row(is_active=0)
        before = frappe.db.get_value("Team", self.team.name, "modified")
        self.assertEqual(suspend_team_memberships_safe(self.member.name, today(), "test"), 1)
        self.assertEqual(frappe.db.get_value("Team", self.team.name, "modified"), before)

    def test_each_team_is_written_once_and_before_its_rows(self):
        """Team.save locks the Team first; the other order can deadlock with it."""
        self.create_test_team_member(self.team.name, self.volunteer.name)
        for change in (
            lambda: suspend_team_memberships_safe(self.member.name, today(), "test"),
            lambda: restore_team_memberships_safe(self.member.name, "test"),
        ):
            # Mock justified: call-through spy: records the write order, the real writes still run
            with patch.object(frappe.db, "set_value", wraps=frappe.db.set_value) as writes:
                self.assertEqual(change(), 3)
            written = []
            for call in writes.call_args_list:
                doctype, name = call.args[:2]
                parent = name if doctype == "Team" else frappe.db.get_value(doctype, name, "parent")
                written.append((doctype, parent))
            first, second = sorted((self.team.name, self.other_team.name), key=lambda n: written.index(("Team", n)))
            rows = {self.team.name: 2, self.other_team.name: 1}
            self.assertEqual(
                written,
                [
                    row
                    for name in (first, second)
                    for row in [("Team", name)] + [("Team Member", name)] * rows[name]
                ],
            )


class TestTwoSuspensionsAtOnce(TeamRows4812Base):
    """Two members share two teams. Real sessions and real locks: with one lock order for both,
    the second suspension waits for the first; with opposite orders the server reports a deadlock."""

    WAIT = 30
    PAUSE = 3

    def setUp(self):
        super().setUp()
        self._create_second_member_in_the_same_two_teams()

    def _create_second_member_in_the_same_two_teams(self):
        second_member = self.create_test_member()
        second_volunteer = self.create_test_volunteer(member_name=second_member.name)
        self.other_team = self._team_with(self.volunteer)
        for team in (self.team, self.other_team):
            self.create_test_team_member(team.name, second_volunteer.name)
        self.members = (self.member.name, second_member.name)
        # The rows of the two members are stored in opposite orders, so a query without an
        # explicit order returns the teams in opposite orders.
        for volunteer, newest in ((self.volunteer, self.team), (second_volunteer, self.other_team)):
            for row in frappe.get_all("Team Member", {"volunteer": volunteer.name}, ["name", "parent"]):
                stamp = add_days(today(), 0 if row.parent == newest.name else -1)
                values = {"creation": stamp, "modified": stamp}
                frappe.db.set_value("Team Member", row.name, values, update_modified=False)
        frappe.db.commit()  # the other sessions must see these rows; tearDown deletes them

    def _in_own_session(self, site, change, both_hold_a_team, out, key):
        try:
            frappe.init(site=site)
            frappe.connect()
            # MariaDB 11.6+ can refuse a write on a row that changed since the snapshot (1020);
            # production and CI (10.6) do not. This is about lock order only.
            if frappe.db.sql("SHOW VARIABLES LIKE 'innodb_snapshot_isolation'"):
                frappe.db.sql("SET SESSION innodb_snapshot_isolation = OFF")
            frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 15")
            frappe.db.sql("COMMIT")
            write, teams = frappe.db.set_value, []

            def write_then_pause(doctype, *args, **kwargs):
                write(doctype, *args, **kwargs)
                if doctype == "Team" and not teams:
                    teams.append(args[0])
                    try:
                        both_hold_a_team.wait(self.PAUSE)
                    except threading.BrokenBarrierError:
                        pass  # the other session waits for our lock: the good case

            # Mock justified: call-through wrapper: the real write runs, then this session pauses
            with patch_db_attr("set_value", write_then_pause):
                out[key] = change()
            frappe.db.sql("COMMIT")
        except Exception as error:  # reported to the asserting thread
            out[key] = repr(error)
        finally:
            try:
                frappe.db.sql("ROLLBACK")
            finally:
                frappe.destroy()

    def _race(self, change):
        out, both_hold_a_team = {}, threading.Barrier(2)
        threads = [
            threading.Thread(
                target=self._in_own_session,
                args=(frappe.local.site, lambda m=member: change(m), both_hold_a_team, out, member),
            )
            for member in self.members
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(self.WAIT * 2)
        frappe.db.rollback()  # end this session's snapshot
        self.assertEqual(out, {member: 2 for member in self.members})
        self.assertTrue(both_hold_a_team.broken, "both sessions held a team at once: no shared lock order")

    def test_they_wait_for_each_other_without_a_deadlock(self):
        self._race(lambda member: suspend_team_memberships_safe(member, today(), "test"))
        self._race(lambda member: restore_team_memberships_safe(member, "test"))
