"""
#3228: the expense-approver list must not offer the claimant as their own approver.

Ruling (#1650, maintainer 2026-10-12): a chapter treasurer does not approve their own claim;
it goes to the national treasurer. The Department Approver list is per department, so a
chapter treasurer who sits in the chapter's Board department finds themselves in the list
HRMS builds for their own claim.

Real flow: Chapter + Chapter Board Member seats (Financial Chapter Role), the department tree
and approver rows written by ``DepartmentHierarchyManager.sync_chapter_approvers_for_chapter``,
the Employee department written by ``update_employee_departments``, and the list asked the way
the Expense Claim form asks it, through ``frappe.desk.search.search_widget`` as the claimant.

Probe shortcuts, stated: ``Verenigingen Settings.national_board_chapter`` is a config input
set with ``set_single_value``; the non-treasurer control's Employee department is written
directly (``db.set_value``) instead of through a team membership.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.utils.department_hierarchy import DepartmentHierarchyManager

HRMS_DEPT_QUERY = "hrms.hr.doctype.department_approver.department_approver.get_approvers"
OUR_QUERY = "verenigingen.api.expense_claim_queries.get_expense_claim_approvers"


class TestExpenseApproverListClaimant3228(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        company = frappe.db.get_single_value("Verenigingen Settings", "company")
        if not company:
            company = get_eur_test_company()
            frappe.db.set_value("Verenigingen Settings", "Verenigingen Settings", "company", company)
        self.company = company
        self.addCleanup(frappe.set_user, frappe.session.user)

    # ------------------------------------------------------------------ helpers
    def _fin_role_3228(self):
        return self.factory.ensure_throwaway_chapter_role(
            f"F3228{frappe.generate_hash(length=6)}", {"permissions_level": "Financial"}
        ).name

    def _person_3228(self, tag, extra_roles=()):
        """A volunteer with a User (Expense Approver) and an Employee, linked."""
        user = self.factory.create_user_with_roles(
            roles=["Verenigingen Volunteer", "Expense Approver", *extra_roles]
        )
        member = self.create_test_member(first_name="C3228", last_name=tag, birth_date="1990-01-01")
        volunteer = self.create_test_volunteer(member_name=member.name)
        # The chapter approver query joins Volunteer.user to the User, as production seats do.
        frappe.db.set_value(
            "Volunteer", volunteer.name, {"email": user.email, "user": user.email}, update_modified=False
        )
        employee = frappe.db.get_value("Employee", {"user_id": user.email}, "name")
        if not employee:
            employee = (
                frappe.get_doc(
                    {
                        "doctype": "Employee",
                        "first_name": f"E3228{frappe.generate_hash(length=5)}",
                        "gender": "Other",
                        "date_of_birth": "1990-01-01",
                        "date_of_joining": "2020-01-01",
                        "status": "Active",
                        "company": self.company,
                        "user_id": user.email,
                    }
                )
                .insert()
                .name
            )
            self._track_test_document("Employee", employee, priority=2)
        frappe.db.set_value("Volunteer", volunteer.name, "employee_id", employee, update_modified=False)
        return frappe._dict(volunteer=volunteer.name, user=user.email, employee=employee)

    def _seat_3228(self, chapter_name, person, role):
        chapter = frappe.get_doc("Chapter", chapter_name)
        chapter.append(
            "board_members",
            {
                "volunteer": person.volunteer,
                "chapter_role": role,
                "from_date": frappe.utils.today(),
                "is_active": 1,
            },
        )
        chapter.save()

    def _national_3228(self, chapter_name):
        previous = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
        frappe.db.set_single_value("Verenigingen Settings", "national_board_chapter", chapter_name)
        self.addCleanup(
            frappe.db.set_single_value, "Verenigingen Settings", "national_board_chapter", previous
        )

    def _chapter_with_departments_3228(self, hint):
        chapter = self.ensure_test_chapter(f"C3228{hint}{frappe.generate_hash(length=4)}")
        mgr = DepartmentHierarchyManager()
        mgr._ensure_department(f"Chapter {chapter.name}", parent=None)
        mgr._ensure_department(f"Chapter {chapter.name} Board", parent=f"Chapter {chapter.name}")
        return chapter

    def _sync_3228(self, chapter_name, *people):
        mgr = DepartmentHierarchyManager()
        mgr.sync_chapter_approvers_for_chapter(chapter_name)
        for person in people:
            mgr.update_employee_departments(volunteer_name=person.volunteer)

    def _ask_3228(self, query, as_user, **filters):
        frappe.set_user(as_user)
        rows = frappe.desk.search.search_widget(
            doctype="User", txt="", query=query, filters=filters, page_length=50
        )
        return sorted(row["value"] if isinstance(row, dict) else row[0] for row in rows)

    def _scene_3228(self, with_national=True):
        """A chapter whose only Financial holder is the claimant, plus a national seat."""
        chapter = self._chapter_with_departments_3228("Ch")
        treasurer = self._person_3228("treas")
        self._seat_3228(chapter.name, treasurer, self._fin_role_3228())
        national = None
        if with_national:
            national_chapter = self.ensure_test_chapter(f"N3228{frappe.generate_hash(length=4)}")
            national = self._person_3228("natl")
            self._seat_3228(national_chapter.name, national, self._fin_role_3228())
            self._national_3228(national_chapter.name)
        else:
            self._national_3228(None)
        self._sync_3228(chapter.name, treasurer)
        return chapter, treasurer, national

    # ------------------------------------------------------------------ premise
    def test_premise_hrms_department_list_offers_the_claimant_themselves(self):
        """The harm as filed: HRMS's own list for the treasurer's claim is the treasurer."""
        _chapter, treasurer, _national_3228 = self._scene_3228()
        offered = self._ask_3228(
            HRMS_DEPT_QUERY, treasurer.user, employee=treasurer.employee, doctype="Expense Claim"
        )
        self.assertEqual(offered, [treasurer.user])

    # ------------------------------------------------------------------ the fix
    def test_department_list_for_the_claimant_treasurer_is_the_national_seat(self):
        _chapter, treasurer, national = self._scene_3228()
        offered = self._ask_3228(OUR_QUERY, treasurer.user, employee=treasurer.employee, doctype="Expense Claim")
        self.assertEqual(offered, [national.user])

    def test_chapter_list_for_the_claimant_treasurer_is_the_national_seat(self):
        chapter, treasurer, national = self._scene_3228()
        offered = self._ask_3228(
            OUR_QUERY,
            treasurer.user,
            employee=treasurer.employee,
            doctype="Expense Claim",
            chapter=chapter.name,
        )
        self.assertEqual(offered, [national.user])

    def test_no_national_seat_leaves_the_claim_unassigned_not_self_assigned(self):
        chapter, treasurer, _national_3228 = self._scene_3228(with_national=False)
        for extra in ({}, {"chapter": chapter.name}):
            offered = self._ask_3228(
                OUR_QUERY, treasurer.user, employee=treasurer.employee, doctype="Expense Claim", **extra
            )
            self.assertEqual(offered, [], f"filters {extra}")

    def test_second_chapter_holder_is_offered_before_the_national_seat(self):
        chapter, treasurer, national = self._scene_3228()
        second = self._person_3228("second")
        self._seat_3228(chapter.name, second, self._fin_role_3228())
        offered = self._ask_3228(
            OUR_QUERY,
            treasurer.user,
            employee=treasurer.employee,
            doctype="Expense Claim",
            chapter=chapter.name,
        )
        self.assertEqual(offered, [second.user])

    def test_chapter_without_any_financial_seat_goes_to_the_national_seat(self):
        """#1650 (2026-10-14) applies to ALL claims: no chapter/team Financial approver -> national."""
        chapter = self._chapter_with_departments_3228("NoFin")
        member = self._person_3228("nofin")
        national_chapter = self.ensure_test_chapter(f"N3228{frappe.generate_hash(length=4)}")
        national = self._person_3228("natl2")
        self._seat_3228(national_chapter.name, national, self._fin_role_3228())
        self._national_3228(national_chapter.name)
        team = self.factory.create_team(chapter=chapter.name)

        for extra in ({"chapter": chapter.name}, {"team": team.name}):
            offered = self._ask_3228(
                OUR_QUERY, member.user, employee=member.employee, doctype="Expense Claim", **extra
            )
            self.assertEqual(offered, [national.user], f"filters {extra}")

    def test_chapter_without_any_financial_seat_and_no_national_seat_is_unassigned(self):
        chapter = self._chapter_with_departments_3228("NoFin2")
        member = self._person_3228("nofin2")
        self._national_3228(None)
        offered = self._ask_3228(
            OUR_QUERY,
            member.user,
            employee=member.employee,
            doctype="Expense Claim",
            chapter=chapter.name,
        )
        self.assertEqual(offered, [])

    def test_claimant_holding_the_national_seat_is_not_offered_themselves_by_the_fallback(self):
        """Claimant is the only chapter candidate AND a national Financial holder, without the
        Treasurer role: the national fallback must drop them too, and keep the other holder."""
        chapter = self._chapter_with_departments_3228("Both")
        claimant = self._person_3228("both")
        self._seat_3228(chapter.name, claimant, self._fin_role_3228())
        national_chapter = self.ensure_test_chapter(f"N3228{frappe.generate_hash(length=4)}")
        other = self._person_3228("othernatl")
        self._seat_3228(national_chapter.name, claimant, self._fin_role_3228())
        self._seat_3228(national_chapter.name, other, self._fin_role_3228())
        self._national_3228(national_chapter.name)
        self._sync_3228(chapter.name, claimant)

        for extra in ({}, {"chapter": chapter.name}):
            offered = self._ask_3228(
                OUR_QUERY, claimant.user, employee=claimant.employee, doctype="Expense Claim", **extra
            )
            self.assertEqual(offered, [other.user], f"filters {extra}")

    # ------------------------------------------------------------------ controls
    def test_control_a_non_treasurer_claimant_still_gets_the_chapter_treasurer(self):
        """A real claimant who is not the treasurer, in the same department tree."""
        chapter, treasurer, national = self._scene_3228()
        member = self._person_3228("plain", extra_roles=())
        chapter_dept = DepartmentHierarchyManager()._resolve_department_name(f"Chapter {chapter.name}")
        # PROBE SHORTCUT: department written directly rather than through a team membership.
        frappe.db.set_value("Employee", member.employee, "department", chapter_dept)

        by_department = self._ask_3228(OUR_QUERY, member.user, employee=member.employee, doctype="Expense Claim")
        self.assertEqual(by_department, [treasurer.user])
        by_chapter = self._ask_3228(
            OUR_QUERY, member.user, employee=member.employee, doctype="Expense Claim", chapter=chapter.name
        )
        self.assertEqual(by_chapter, [treasurer.user])
        self.assertNotIn(national.user, by_department + by_chapter)

    def test_control_the_national_treasurer_role_keeps_the_self_approval_exemption(self):
        """#1606 exempts the Verenigingen Treasurer role from the own-claim refusal; the list agrees."""
        chapter = self._chapter_with_departments_3228("Ex")
        exempt = self._person_3228("exempt", extra_roles=("Verenigingen Treasurer",))
        self._seat_3228(chapter.name, exempt, self._fin_role_3228())
        self._national_3228(None)
        self._sync_3228(chapter.name, exempt)
        for extra in ({}, {"chapter": chapter.name}):
            offered = self._ask_3228(
                OUR_QUERY, exempt.user, employee=exempt.employee, doctype="Expense Claim", **extra
            )
            self.assertEqual(offered, [exempt.user], f"filters {extra}")
