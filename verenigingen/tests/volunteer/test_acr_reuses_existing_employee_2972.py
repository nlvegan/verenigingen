"""#2972: the account pipeline REUSES the user's existing Employee, whatever its status.

Maintainer ruling (2026-12-02, on #2972): do not create a new Employee. An Account Creation
Request reuses the user's existing Employee, even when it is Left, Inactive or Suspended, and
REACTIVATES it: status Active, relieving_date cleared, a comment recording the ACR. For this
path that reverses #2850 (Active-only reuse); the Staff action and the #2802 expense
self-link stay Active-only (see test_employee_reuse_active_only_2850).

Driven through the real pipeline (``AccountCreationManager.process_complete_pipeline``).
Probe shortcut, stated: the Employee's ``user_id``, ``status`` and ``relieving_date`` are written
with ``db.set_value`` (the flow that retires an Employee is not driven here), so the User stays
enabled; the User-re-enable claim is tested separately by disabling the User by hand.
"""

import frappe

from verenigingen.services.account.account_creation_service import AccountCreationService
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.volunteer.test_employee_reuse_active_only_2850 import (
    _NOT_REUSABLE,
    _ReuseFixture2850,
)


class TestAccountPipelineReusesExistingEmployee2972(_ReuseFixture2850, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.email = self._fixture_2850("acr2972")

    def _run_pipeline_2972(self):
        request = frappe.get_doc(
            {
                "doctype": "Account Creation Request",
                # Member type: its link phase is the one that writes Volunteer.employee_id
                "request_type": "Member",
                "source_record": self.member_2850.name,
                "email": self.email,
                "full_name": self.member_2850.full_name,
                "role_profile": "Verenigingen Volunteer",
                "requested_roles": [{"role": "Verenigingen Volunteer"}, {"role": "Employee"}],
                "business_justification": "#2972 Employee reuse",
            }
        ).insert()
        from verenigingen.services.member.account.account_creation_manager import AccountCreationManager

        AccountCreationManager(request.name).process_complete_pipeline()
        request.reload()
        return request

    def test_a_not_active_employee_is_reused_and_no_second_one_is_created(self):
        for status in _NOT_REUSABLE:
            with self.subTest(status=status):
                frappe.db.set_value("Volunteer", self.volunteer_2850.name, "employee_id", None)
                old = self._employee_2850(self.email, status)
                frappe.db.set_value("Employee", old, "relieving_date", "2024-06-30")
                known = self._employees_2850(self.email)

                request = self._run_pipeline_2972()
                self._track_new_2850(self.email, known)

                self.assertEqual(request.created_user, self.email)
                self.assertEqual(request.created_employee, old)
                self.assertEqual(self._employees_2850(self.email), {old}, "exactly one Employee")
                self.assertEqual(
                    frappe.db.get_value("Volunteer", self.volunteer_2850.name, "employee_id"), old
                )
                self.assertEqual(frappe.db.get_value("Employee", old, "status"), "Active", "reactivated")
                self.assertFalse(frappe.db.get_value("Employee", old, "relieving_date"))
                comments = frappe.get_all(
                    "Comment",
                    filters={"reference_doctype": "Employee", "reference_name": old, "comment_type": "Info"},
                    pluck="content",
                )
                self.assertTrue(
                    any(request.name in c and status in c for c in comments), f"ACR comment missing: {comments}"
                )
                frappe.db.delete("Account Creation Request", {"name": request.name})
                frappe.db.delete("Employee", {"name": ("in", list(self._employees_2850(self.email)))})

    def test_a_user_with_no_employee_still_gets_one_created(self):
        request = self._run_pipeline_2972()
        self._track_new_2850(self.email, set())

        created = self._employees_2850(self.email)
        self.assertEqual(created, {request.created_employee})
        self.assertEqual(frappe.db.get_value("Employee", request.created_employee, "status"), "Active")

    def test_an_active_employee_is_unchanged(self):
        active = self._employee_2850(self.email, "Active")

        request = self._run_pipeline_2972()

        self.assertEqual(request.created_employee, active)
        self.assertEqual(self._employees_2850(self.email), {active})
        self.assertEqual(frappe.db.get_value("Employee", active, "status"), "Active")

    def test_an_active_employee_wins_over_a_newer_retired_one(self):
        active = self._employee_2850(self.email, "Active")
        left = self._employee_2850(self.email, "Left")
        self._assert_left_is_newer_2850(active, left)

        request = self._run_pipeline_2972()

        self.assertEqual(request.created_employee, active)
        self.assertEqual(frappe.db.get_value("Employee", left, "status"), "Left", "left alone")

    def test_reactivating_re_enables_the_user_the_retirement_disabled(self):
        old = self._employee_2850(self.email, "Left")
        frappe.db.set_value("Employee", old, "relieving_date", "2024-06-30")
        frappe.db.set_value("User", self.email, "enabled", 0)

        self._run_pipeline_2972()

        self.assertEqual(frappe.db.get_value("Employee", old, "status"), "Active")
        self.assertEqual(frappe.db.get_value("User", self.email, "enabled"), 1)

    def test_with_several_retired_employees_the_most_recently_modified_is_reused(self):
        older = self._employee_2850(self.email, "Inactive")
        newer = self._employee_2850(self.email, "Suspended")
        # the NEWER row (by creation) is the OLDER by modified, so a pick-by-creation or
        # pick-first lookup picks the wrong one
        frappe.db.set_value("Employee", older, "modified", "2026-06-01 10:00:00", update_modified=False)
        frappe.db.set_value("Employee", newer, "modified", "2026-01-01 10:00:00", update_modified=False)

        request = self._run_pipeline_2972()

        self.assertEqual(request.created_employee, older)
        self.assertEqual(frappe.db.get_value("Employee", older, "status"), "Active")
        self.assertEqual(frappe.db.get_value("Employee", newer, "status"), "Suspended", "left alone")

    def test_the_existence_checks_see_a_not_active_employee(self):
        """A user whose only Employee is retired HAS an Employee: no "Employee record" is missing.

        Pins the unfiltered ``exists`` in AccountCreationService._check_missing_artifacts
        (the sibling site at :112 is the same expression). With an Active-only filter here a
        Left Employee would count as missing and the request would be queued to build a second one.
        """
        service = AccountCreationService()
        old = self._employee_2850(self.email, "Left")
        self.assertTrue(old)
        _, missing = service._check_missing_artifacts(
            self.email, self.member_2850.name, [], create_employee=True
        )
        self.assertNotIn("Employee record", missing)

        frappe.db.delete("Employee", {"name": old})
        _, missing = service._check_missing_artifacts(
            self.email, self.member_2850.name, [], create_employee=True
        )
        self.assertIn("Employee record", missing, "control: no Employee at all is still missing")
