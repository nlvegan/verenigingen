"""A responsibility assigned to a member row that is gone must not block saving the team (#4833).

Frappe checks links before ``validate`` and remembers rows it has seen on this connection
(``frappe.db.value_cache``), so a second save in one test finds a deleted row that a second
request does not find. ``_as_a_new_request`` drops that memory.
"""

import json

import frappe
from frappe.client import delete as client_delete
from frappe.client import save as client_save
from frappe.desk.doctype.bulk_update.bulk_update import submit_cancel_or_update_docs
from frappe.desk.form.save import savedocs
from frappe.utils import today

from verenigingen.mijnrood_sync.services.event_application.volunteer_sync_service import (
    get_volunteer_sync_service,
)
from verenigingen.services.termination.termination_integration import suspend_team_memberships_safe
from verenigingen.tests.chapter.test_team_member_reactivation_4812 import TeamRows4812Base
from verenigingen.tests.support.wsgi_http_session import CommittedLoginUsersMixin, api_path, run_wsgi_cases

MESSAGE = "no longer have anyone assigned, because the team row they were assigned to was removed"


def _as_a_new_request():
    frappe.db.value_cache.clear()
    frappe.clear_messages()


def _messages():
    return " | ".join(str(m.get("message")) for m in frappe.get_message_log())


class RemovedMember4833Base(TeamRows4812Base):
    """A team with a member who stays and one who leaves; both have a responsibility."""

    def setUp(self):
        super().setUp()
        self.leaver = self.create_test_member()
        self.leaver_volunteer = self.create_test_volunteer(member_name=self.leaver.name)
        self._create_leaver_in(self.team)
        self.stayer_row, self.leaver_row = (row.name for row in self._load().team_members)

    def _create_leaver_in(self, team):
        self.create_test_team_member(team.name, self.leaver_volunteer.name)
        team = frappe.get_doc("Team", team.name)
        for title, row in (("Minutes", team.team_members[0]), ("Keys & door", team.team_members[1])):
            team.append("key_responsibilities", {"responsibility": title, "assigned_to": row.name})
        team.save()
        _as_a_new_request()

    def _load(self, name=None):
        return frappe.get_doc("Team", name or self.team.name)

    def _remove_leaver(self, team):
        team.remove(next(row for row in team.team_members if row.volunteer == self.leaver_volunteer.name))
        return team

    def _delete_leaver_row_directly(self, name=None):
        """The state that the old code left behind."""
        frappe.db.delete("Team Member", {"parent": name or self.team.name, "volunteer": self.leaver_volunteer.name})
        _as_a_new_request()

    def _assigned(self, name=None):
        return [row.assigned_to for row in self._load(name).key_responsibilities]

    def _assert_usable(self, name=None):
        """The next request can save the team, and has nothing left to tell."""
        _as_a_new_request()
        self._load(name).save()
        self.assertNotIn(MESSAGE, _messages())


class TestMijnRoodSyncAfterARemoval(RemovedMember4833Base):
    def test_somebody_who_has_to_leave_leaves(self):
        self._remove_leaver(self._load()).save()
        _as_a_new_request()
        get_volunteer_sync_service()._end_team_membership(self.member.name, self.team.name)
        self.assertEqual(self._state(self.stayer_row), (0, "Completed"))

    def test_somebody_who_joins_is_added(self):
        self._remove_leaver(self._load()).save()
        _as_a_new_request()
        result = get_volunteer_sync_service()._ensure_team_membership(self.leaver.name, self.team.name)
        self.assertIn("Added to team", result)
        self.assertEqual(self._assigned(), [self.stayer_row, None], "a new membership brings no old tasks back")

    def test_a_team_that_already_had_the_problem(self):
        self._delete_leaver_row_directly()
        get_volunteer_sync_service()._end_team_membership(self.member.name, self.team.name)
        self.assertEqual(self._state(self.stayer_row), (0, "Completed"))
        self.assertEqual(self._assigned(), [self.stayer_row, None], "an ended row keeps its assignment")

    def test_the_log_names_the_team_and_the_responsibility(self):
        """Nobody sees the message of a batch sync."""
        self._delete_leaver_row_directly()
        with self.assertLogs(frappe.logger("verenigingen.services"), level="ERROR") as log:
            get_volunteer_sync_service()._end_team_membership(self.member.name, self.team.name)
        lines = [line for line in log.output if "cleared assignments" in line]
        self.assertEqual(len(lines), 1, log.output)
        self.assertIn(self.team.name, lines[0])
        self.assertIn("Keys & door", lines[0])

    def test_a_row_of_a_deleted_volunteer_is_pruned_with_its_assignment(self):
        """The sync itself removes rows whose volunteer does not exist."""
        frappe.db.set_value("Team Member", self.leaver_row, "volunteer", "VOL-4833-GONE")
        _as_a_new_request()
        get_volunteer_sync_service()._end_team_membership(self.member.name, self.team.name)
        self.assertEqual(self._assigned(), [self.stayer_row, None])
        self._assert_usable()


class TestRemovalClearsTheAssignment(RemovedMember4833Base):
    def _assert_cleared(self):
        messages = _messages()
        self.assertEqual(messages.count(MESSAGE), 1, messages)
        self.assertIn("Keys &amp; door", messages)
        self.assertNotIn("Minutes", messages)
        self.assertEqual(self._assigned(), [self.stayer_row, None])
        self._assert_usable()

    def test_team_save(self):
        self._remove_leaver(self._load()).save()
        self._assert_cleared()

    def test_savedocs(self):
        savedocs(self._remove_leaver(self._load()).as_json(), "Save")
        self._assert_cleared()

    def test_one_of_two_rows_of_the_same_person(self):
        """The person is still in the team; the message is about the row."""
        self.create_test_team_member(self.team.name, self.leaver_volunteer.name, role="Second row")
        _as_a_new_request()
        team = self._load()
        team.remove(next(row for row in team.team_members if row.name == self.leaver_row))
        savedocs(team.as_json(), "Save")
        self.assertIn(self.leaver_volunteer.name, [row.volunteer for row in self._load().team_members])
        self._assert_cleared()

    def test_client_save(self):
        client_save(self._remove_leaver(self._load()).as_json())
        self._assert_cleared()

    def test_deleting_the_row_as_a_document(self):
        client_delete("Team Member", self.leaver_row)
        self._assert_cleared()

    def test_validation_switched_off(self):
        """Links are checked even then."""
        team = self._remove_leaver(self._load())
        team.flags.ignore_validate = True
        team.save()
        self._assert_cleared()

    def test_a_refused_save_says_nothing(self):
        team = self._remove_leaver(self._load())
        team.start_date, team.end_date = "2026-02-01", "2026-01-01"
        with self.assertRaises(frappe.ValidationError):
            team.save()
        self.assertNotIn(MESSAGE, _messages())
        self.assertEqual(self._assigned(), [self.stayer_row, self.leaver_row])

    def test_the_whole_table_emptied(self):
        team = self._load()
        team.team_members = []
        team.save()
        self.assertIn("Minutes", _messages())
        self.assertEqual(self._assigned(), [None, None])
        self._assert_usable()

    def test_several_teams_in_one_transaction(self):
        other = self._team_with(self.volunteer)
        self._create_leaver_in(other)
        for name in (self.team.name, other.name):
            self._remove_leaver(self._load(name)).save()
        self.assertEqual(_messages().count(MESSAGE), 2)
        for name in (self.team.name, other.name):
            self.assertIn(f"Team {name}:", _messages())
        for name in (self.team.name, other.name):
            self.assertIsNone(self._assigned(name)[1])
            self._assert_usable(name)


class TestRowsSentWithoutNames(RemovedMember4833Base):
    """An API client or import can send the tables without row names: every row gets a new one."""

    def _rows(self, table, *fields):
        return [{field: row.get(field) for field in fields} for row in self._load().get(table)]

    def _members(self):
        fields = ("volunteer", "team_role", "is_active", "status")
        return [{**row, "from_date": today()} for row in self._rows("team_members", *fields)]

    def _send(self, members, **tables):
        """What REST does with a PUT: load, update with the data that was sent, save."""
        team = self._load()
        team.update({"team_members": members, **tables})
        team.save()

    def test_the_assignment_follows_the_person(self):
        members = self._members()
        for sent_too in ((), ("key_responsibilities",)):
            with self.subTest(sent_too=sent_too):
                tables = {table: self._rows(table, "responsibility", "assigned_to") for table in sent_too}
                self._send([dict(row) for row in members], **tables)
                self.assertEqual(self._assigned(), [row.name for row in self._load().team_members])
                self.assertNotIn(MESSAGE, _messages())
                self._assert_usable()

    def test_somebody_who_was_left_out_is_cleared(self):
        self._send(self._members()[:1])
        self.assertEqual(self._assigned(), [self._load().team_members[0].name, None])
        self.assertEqual(_messages().count(MESSAGE), 1)
        self._assert_usable()

    def test_another_order_and_a_new_member_first(self):
        newcomer = self.create_test_volunteer(member_name=self.create_test_member().name)
        members = self._members()
        self._send([{**members[0], "volunteer": newcomer.name}, *reversed(members)])
        row_of = {row.volunteer: row.name for row in self._load().team_members}
        self.assertEqual(self._assigned(), [row_of[self.volunteer.name], row_of[self.leaver_volunteer.name]])
        self.assertNotIn(MESSAGE, _messages())
        self._assert_usable()

    def test_the_same_person_in_another_role_is_another_membership(self):
        role = self.ensure_team_role("Helper 4833")
        members = self._members()
        members[1]["team_role"] = role.name
        self._send(members)
        self.assertEqual(self._assigned(), [self._load().team_members[0].name, None])
        self.assertEqual(_messages().count(MESSAGE), 1)
        self._assert_usable()


class TestTeamsThatAlreadyHadTheProblem(RemovedMember4833Base):
    def setUp(self):
        super().setUp()
        self._delete_leaver_row_directly()

    def test_any_save_repairs_the_team_and_says_so(self):
        savedocs(self._load().as_json(), "Save")
        self.assertIn(MESSAGE, _messages())
        self.assertEqual(self._assigned(), [self.stayer_row, None])
        self._assert_usable()

    def test_bulk_update(self):
        failed = submit_cancel_or_update_docs("Team", [self.team.name], "update", {"description": "4833"})
        self.assertFalse(failed)
        self.assertEqual(frappe.db.get_value("Team", self.team.name, "description"), "4833")
        self.assertEqual(self._assigned(), [self.stayer_row, None])

    def test_suspension_removes_the_team_lead(self):
        role = self.ensure_team_role("Lead 4833", {"is_team_leader": 1})
        user = self.create_test_user(
            f"lead4833-{frappe.generate_hash(length=8)}0@example.com", ["Verenigingen Member"]
        ).name
        frappe.db.set_value("Member", self.member.name, "user", user)
        frappe.db.set_value("Team Member", self.stayer_row, "team_role", role.name)
        frappe.db.set_value("Team", self.team.name, "team_lead", user)
        _as_a_new_request()
        failures = []
        suspend_team_memberships_safe(self.member.name, today(), "test", failures=failures)
        self.assertEqual(failures, [])
        self.assertFalse(frappe.db.get_value("Team", self.team.name, "team_lead"))
        self.assertEqual(self._assigned(), [self.stayer_row, None])

    def test_a_typed_row_that_does_not_exist_is_still_refused(self):
        team = self._load()
        team.key_responsibilities[0].assigned_to = "no-such-row-4833"
        with self.assertRaises(frappe.LinkValidationError):
            team.save()


class TestAssignmentsThatStay(RemovedMember4833Base):
    def test_a_member_row_of_another_team_is_not_touched(self):
        """#4812 lets an old assignment outside the team stay."""
        foreign_row = self._team_with(self.volunteer).team_members[0].name
        frappe.db.set_value("Team Responsibility", {"assigned_to": self.stayer_row}, "assigned_to", foreign_row)
        _as_a_new_request()
        self._remove_leaver(self._load()).save()
        self.assertEqual(self._assigned(), [foreign_row, None])

    def test_an_inactive_member_keeps_the_assignment(self):
        self._save_row(is_active=0)
        self.assertNotIn(MESSAGE, _messages())
        self.assertEqual(self._assigned(), [self.stayer_row, self.leaver_row])

    def test_renaming_the_team_or_the_volunteer(self):
        new_team = frappe.rename_doc("Team", self.team.name, f"{self.team.name} renamed", force=True)
        self.factory.track_document("Team", new_team, priority=1)
        new_volunteer = frappe.rename_doc(
            "Volunteer", self.volunteer.name, f"{self.volunteer.name}-renamed", force=True
        )
        self.factory.track_document("Volunteer", new_volunteer)
        self._assert_usable(new_team)
        self.assertEqual(self._assigned(new_team), [self.stayer_row, self.leaver_row])
        self.assertEqual(self._load(new_team).team_members[0].volunteer, new_volunteer)


class TestTwoRealRequests(CommittedLoginUsersMixin, RemovedMember4833Base):
    def test_the_second_request_can_save_too(self):
        user = self._create_login_users(staff=("Verenigingen Member", ("System Manager",)))["staff"]
        login = {"usr": user, "pwd": self.password}
        removal = self._remove_leaver(self._load()).as_dict(no_default_fields=False)
        first = self._client_save("first", login, removal)
        self.assertEqual(first["status"], 200, first["body"])
        self.assertIn(MESSAGE, first["body"])
        second = self._client_save("second", login, json.loads(first["body"])["message"])
        self.assertEqual(second["status"], 200, second["body"])
        self.assertNotIn(MESSAGE, second["body"])

    @staticmethod
    def _client_save(name, login, doc):
        case = {
            "name": name,
            "endpoint": api_path("frappe.client.save"),
            "login": login,
            "csrf": False,
            "json": {"doc": json.loads(frappe.as_json(doc))},
        }
        return run_wsgi_cases(case)[name]
