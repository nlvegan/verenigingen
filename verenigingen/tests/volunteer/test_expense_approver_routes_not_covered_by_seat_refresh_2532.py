"""
#2532: Employee.expense_approver must not keep a departed approver on the routes #1682's
seat-change refresh does not cover: a chapter delete, a claimant leaving the chapter, and a
Team member / Team.chapter change.

Every route is driven through its real writer (frappe.delete_doc on the Chapter, the chapter
member manager's remove_member, Team save). The approver is read back from Employee.
Direct writes (stated, not hidden): ``Volunteer.email`` / ``Volunteer.employee_id`` via
``db.set_value`` (the same shortcut the #1682 tests use), the national-chapter setting, and a
hand-set ``Employee.expense_approver`` for the hand-set control. The approver is made current
through the DAILY path (``update_employee_approver``) before each route runs, so no assertion
can pass on something an earlier refresh did.
"""

import frappe
from frappe.utils import today

from verenigingen.services.volunteer.native_expense_helpers import update_employee_approver
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestExpenseApproverRoutesNotCoveredBySeatRefresh2532(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        previous = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", None)
        self.addCleanup(frappe.db.set_single_value, "Verenigingen Settings", "national_board_chapter", previous)
        self.token = frappe.generate_hash(length=6)
        self.role = self.factory.ensure_throwaway_chapter_role(
            f"R2532Fin{self.token}", {"permissions_level": "Financial"}
        ).name
        self.chapter = self.ensure_test_chapter(f"R2532A{self.token}")
        self.treasurer, self.treasurer_user = self._user_backed_volunteer_2532("tr")
        self._seat_2532(self.chapter.name, self.treasurer.name)

    # ------------------------------------------------------------------ helpers
    def _user_backed_volunteer_2532(self, prefix):
        user = self.factory.create_user_with_roles(roles=["Verenigingen Volunteer"])
        member = self.create_test_member(first_name="R2532", last_name=prefix, birth_date="1990-01-01")
        volunteer = self.create_test_volunteer(member_name=member.name)
        frappe.db.set_value("Volunteer", volunteer.name, "email", user.email, update_modified=False)
        return volunteer, user

    def _seat_2532(self, chapter_name, volunteer_name):
        chapter = frappe.get_doc("Chapter", chapter_name)
        chapter.append(
            "board_members",
            {"volunteer": volunteer_name, "chapter_role": self.role, "from_date": today(), "is_active": 1},
        )
        chapter.save()

    def _claimant_2532(self, chapter_name=None):
        """A volunteer with an Employee; a member of ``chapter_name`` when given. The approver
        is made current through the daily path."""
        member = self.create_test_member(first_name="R2532Cl", last_name="Aim", birth_date="1990-01-01")
        volunteer = self.create_test_volunteer(member_name=member.name)
        if chapter_name:
            chapter = frappe.get_doc("Chapter", chapter_name)
            chapter.append("members", {"member": member.name, "enabled": 1})
            chapter.save()
        from verenigingen.tests.support.sepa_test_company import get_eur_test_company

        employee = frappe.get_doc(
            {
                "doctype": "Employee",
                "first_name": f"R2532{frappe.generate_hash(length=5)}",
                "gender": "Other",
                "date_of_birth": "1990-01-01",
                "date_of_joining": "2020-01-01",
                "status": "Active",
                "company": get_eur_test_company(),
            }
        ).insert()
        self._track_test_document("Employee", employee.name, priority=2)
        frappe.db.set_value("Volunteer", volunteer.name, "employee_id", employee.name, update_modified=False)
        update_employee_approver(volunteer.name)
        return volunteer, employee

    def _approver_2532(self, employee):
        return frappe.db.get_value("Employee", employee.name, "expense_approver") or None

    def _assert_current_2532(self, employee):
        self.assertEqual(
            self._approver_2532(employee), self.treasurer_user.email, "precondition: approver current"
        )

    def _team_2532(self, chapter_name, volunteer_names):
        role = frappe.get_doc(
            {
                "doctype": "Team Role",
                "role_name": f"R2532 Member {self.token}",
                "permissions_level": "Basic",
                "is_team_leader": 0,
                "is_unique": 0,
                "is_active": 1,
            }
        ).insert()
        self.track_doc("Team Role", role.name)
        team = frappe.get_doc(
            {
                "doctype": "Team",
                "team_name": f"R2532 Team {self.token}",
                "status": "Active",
                "team_type": "Project Team",
                "start_date": today(),
                "chapter": chapter_name,
                "team_members": [
                    {
                        "volunteer": name,
                        "team_role": role.name,
                        "from_date": today(),
                        "is_active": 1,
                        "status": "Active",
                    }
                    for name in volunteer_names
                ],
            }
        ).insert()
        self.track_doc("Team", team.name)
        return team

    # ------------------------------------------------------------ 1. chapter delete
    def test_deleting_the_chapter_clears_the_departed_approver(self):
        _, employee = self._claimant_2532(self.chapter.name)
        self._assert_current_2532(employee)
        self._empty_and_delete_chapter_2532()
        self.assertIsNone(self._approver_2532(employee))

    def test_deleting_the_chapter_leaves_an_unrelated_claimant_alone(self):
        _, employee = self._claimant_2532(self.chapter.name)
        other_chapter = self.ensure_test_chapter(f"R2532B{self.token}")
        other_treasurer, other_user = self._user_backed_volunteer_2532("tr2")
        self._seat_2532(other_chapter.name, other_treasurer.name)
        _, other_employee = self._claimant_2532(other_chapter.name)
        self.assertEqual(self._approver_2532(other_employee), other_user.email, "control precondition")
        self._empty_and_delete_chapter_2532()
        self.assertIsNone(self._approver_2532(employee))
        self.assertEqual(self._approver_2532(other_employee), other_user.email)

    def test_deleting_the_chapter_keeps_a_hand_set_approver(self):
        _, employee = self._claimant_2532(self.chapter.name)
        frappe.db.set_value("Employee", employee.name, "expense_approver", "Administrator")
        self._empty_and_delete_chapter_2532()
        self.assertEqual(self._approver_2532(employee), "Administrator")

    def _empty_and_delete_chapter_2532(self):
        """The real delete (force=1, as an admin removes a chapter); the board and member rows
        go with the chapter, which is the case under test. The Member links Frappe's link check
        refuses on (current/previous chapter, membership and assignment history rows) are cleared first, as an
        admin must before this delete can succeed at all (#2745)."""
        for field in ("current_chapter", "previous_chapter"):
            frappe.db.set_value("Member", {field: self.chapter.name}, field, None, update_modified=False)
        frappe.db.delete("Chapter Membership History", {"chapter_name": self.chapter.name})
        frappe.db.delete(
            "Volunteer Assignment", {"reference_doctype": "Chapter", "reference_name": self.chapter.name}
        )
        frappe.delete_doc("Chapter", self.chapter.name, force=1)
        self.assertFalse(frappe.db.exists("Chapter", self.chapter.name), "the delete went through")

    # --------------------------------------------------------- 2. claimant leaves
    def test_a_claimant_leaving_the_chapter_loses_its_approver(self):
        for label, permanent in (("disable", False), ("remove", True)):
            with self.subTest(label):
                volunteer, employee = self._claimant_2532(self.chapter.name)
                self._assert_current_2532(employee)
                chapter = frappe.get_doc("Chapter", self.chapter.name)
                member = frappe.db.get_value("Volunteer", volunteer.name, "member")
                result = chapter.member_manager.remove_member(member, "left", permanent=permanent, notify=False)
                self.assertTrue(result["success"], result)
                self.assertIsNone(self._approver_2532(employee))

    def test_a_member_leaving_does_not_touch_another_member_of_the_chapter(self):
        leaver, leaver_employee = self._claimant_2532(self.chapter.name)
        _, stayer_employee = self._claimant_2532(self.chapter.name)
        self._assert_current_2532(stayer_employee)
        chapter = frappe.get_doc("Chapter", self.chapter.name)
        member = frappe.db.get_value("Volunteer", leaver.name, "member")
        chapter.member_manager.remove_member(member, "left", permanent=False, notify=False)
        self.assertIsNone(self._approver_2532(leaver_employee))
        self.assertEqual(self._approver_2532(stayer_employee), self.treasurer_user.email)

    def test_a_member_leaving_keeps_a_hand_set_approver(self):
        volunteer, employee = self._claimant_2532(self.chapter.name)
        frappe.db.set_value("Employee", employee.name, "expense_approver", "Administrator")
        chapter = frappe.get_doc("Chapter", self.chapter.name)
        member = frappe.db.get_value("Volunteer", volunteer.name, "member")
        chapter.member_manager.remove_member(member, "left", permanent=False, notify=False)
        self.assertEqual(self._approver_2532(employee), "Administrator")

    # ------------------------------------------------------------ 4. team changes
    def test_removing_a_team_member_clears_the_approver_the_team_gave(self):
        volunteer, employee = self._claimant_2532()
        team = self._team_2532(self.chapter.name, [volunteer.name])
        update_employee_approver(volunteer.name)
        self._assert_current_2532(employee)
        team = frappe.get_doc("Team", team.name)
        team.team_members = []
        team.save()
        self.assertIsNone(self._approver_2532(employee))

    def test_removing_one_team_member_leaves_the_others(self):
        leaver, leaver_employee = self._claimant_2532()
        stayer, stayer_employee = self._claimant_2532()
        team = self._team_2532(self.chapter.name, [leaver.name, stayer.name])
        update_employee_approver(leaver.name)
        update_employee_approver(stayer.name)
        self._assert_current_2532(stayer_employee)
        team = frappe.get_doc("Team", team.name)
        team.team_members = [row for row in team.team_members if row.volunteer == stayer.name]
        team.save()
        self.assertIsNone(self._approver_2532(leaver_employee))
        self.assertEqual(self._approver_2532(stayer_employee), self.treasurer_user.email)

    def test_moving_a_team_to_a_chapter_without_a_treasurer_clears_the_approver(self):
        volunteer, employee = self._claimant_2532()
        team = self._team_2532(self.chapter.name, [volunteer.name])
        update_employee_approver(volunteer.name)
        self._assert_current_2532(employee)
        empty_chapter = self.ensure_test_chapter(f"R2532C{self.token}")
        team = frappe.get_doc("Team", team.name)
        team.chapter = empty_chapter.name
        team.save()
        self.assertIsNone(self._approver_2532(employee))

    def test_removing_a_team_member_keeps_a_hand_set_approver(self):
        volunteer, employee = self._claimant_2532()
        team = self._team_2532(self.chapter.name, [volunteer.name])
        frappe.db.set_value("Employee", employee.name, "expense_approver", "Administrator")
        team = frappe.get_doc("Team", team.name)
        team.team_members = []
        team.save()
        self.assertEqual(self._approver_2532(employee), "Administrator")
