# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt

"""
#3544 follow-up: once the Settings creation_user may not hold System Manager, the User-create right is
gone from the user a public volunteer application inserts the Volunteer as. The Volunteer's own
after_insert queueing of the account request must still work there (as the member path does inside
`authorised_follow_on_steps`, #1930), while a DIRECT call to the whitelisted endpoint by a user without
User:create stays refused.

The guest submission is driven as Guest with the harness's real seeded creation_user (no System Manager).
"""

from unittest.mock import patch

import frappe

from verenigingen.api.volunteer_application import submit_volunteer_application
from verenigingen.services.member.account import account_creation_api as api
from verenigingen.tests.setup import _seed_verenigingen_test_system_user
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.doctype.account_creation_request.account_creation_request import (
    ACCOUNT_JOB,
    APPROVED_ACCOUNT_JOB,
)

SEEDED = "verenigingen-test-system@example.invalid"
ERROR_TITLE = "Volunteer Account Creation Queue Error"


class TestVolunteerAccountQueueWithoutUserCreate3544(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self._uniq = frappe.generate_hash(length=8).lower()
        _seed_verenigingen_test_system_user()
        frappe.clear_cache(user=SEEDED)
        self.assertEqual(frappe.db.get_single_value("Verenigingen Settings", "creation_user"), SEEDED)
        # Precondition, not assumption: the creation user cannot create Users.
        self.assertNotIn("System Manager", frappe.get_roles(SEEDED))
        self.assertFalse(frappe.has_permission("User", "create", user=SEEDED))

    def _queue_error_rows(self):
        return frappe.db.count("Error Log", {"method": ERROR_TITLE})

    def _record_account_jobs(self):
        """Record (and withhold) the account-creation job pushes: a bench worker would otherwise run the
        job at an arbitrary later moment, so the Error Log could not say which job was queued."""
        pushed = []
        real_enqueue = frappe.enqueue

        # Mock justified: Infrastructure - the RQ push; CI has no worker, a bench worker races the test.
        def record(method=None, *args, **kwargs):
            if method in (ACCOUNT_JOB, APPROVED_ACCOUNT_JOB):
                pushed.append(method)
                return None
            return real_enqueue(method, *args, **kwargs)

        patcher = patch("frappe.enqueue", side_effect=record)
        patcher.start()
        self.addCleanup(patcher.stop)
        return pushed

    def test_a_guest_volunteer_application_queues_its_account_request(self):
        email = f"newvol.{self._uniq}@example.com"
        errors_before = self._queue_error_rows()
        pushed = self._record_account_jobs()

        with self.as_user("Guest"):
            result = submit_volunteer_application(
                first_name="Nova",
                last_name="Volunteer",
                email=email,
                birth_date="1990-05-01",
                motivation=f"help-{self._uniq}",
                time_commitment="11-20",
            )

        self.assertTrue(result.get("success"), result)
        volunteers = frappe.get_all("Volunteer", {"email": email}, pluck="name")
        self.assertEqual(len(volunteers), 1)
        self.track_doc("Volunteer", volunteers[0])
        requests = frappe.get_all(
            "Account Creation Request", {"source_record": volunteers[0]}, pluck="name"
        )
        for request in requests:
            self.track_doc("Account Creation Request", request)
        self.assertEqual(len(requests), 1, "the volunteer's account request must be queued")
        self.assertEqual(self._queue_error_rows(), errors_before, "no queue refusal may be logged")
        # The standard job: the approval-proving one refuses a Volunteer request (#1930).
        self.assertEqual(pushed, [ACCOUNT_JOB])

    def test_a_direct_call_without_user_create_is_still_refused(self):
        """Control: the follow-on bypass is scoped to the Volunteer's own insert flow. A caller who
        invokes the endpoint themselves, without User:create, gets the refusal and no request."""
        member = self.create_test_member(
            first_name="Dir", last_name="Ect", email=f"dir.{self._uniq}@example.com"
        )
        frappe.flags.skip_volunteer_account_creation = True
        try:
            volunteer = self.create_test_volunteer(member_name=member.name)
        finally:
            frappe.flags.skip_volunteer_account_creation = False
        frappe.db.set_value("Volunteer", volunteer.name, "email", f"vol.{self._uniq}@example.com")

        with self.as_user(SEEDED):
            result = api.queue_account_creation_for_volunteer(volunteer.name)

        self.assertFalse(result.get("success"), result)
        self.assertIn("Insufficient permissions", result["error"]["message"])
        self.assertFalse(frappe.db.exists("Account Creation Request", {"source_record": volunteer.name}))

    def _make_admin_profile_user(self):
        email = f"staff.{self._uniq}@example.com"
        # The same profiles as the creation user (the ADMIN-tier gate reads role profiles), minus nothing it
        # lacks: it must clear that gate and still lack User:create.
        seeded_profiles = frappe.get_all("User Role Profile", {"parent": SEEDED}, pluck="role_profile")
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "Staff",
                "send_welcome_email": 0,
                "role_profiles": [{"role_profile": rp} for rp in seeded_profiles],
                "roles": [{"role": "Verenigingen Administrator"}],
            }
        ).insert(ignore_permissions=True)
        self.track_doc("User", user.name)
        return user.name

    def test_a_desk_insert_by_an_administrator_without_user_create_queues_no_account_request(self):
        """Control: the follow-on scope is for the creation user only. A Verenigingen Administrator (passes the ADMIN decorator, no User:create) who inserts a Volunteer
        from the desk holds Volunteer:create but not User:create; the queue is refused exactly as before
        and no request exists (else the insert would route around the User:create gate)."""
        email = f"desk.{self._uniq}@example.com"
        errors_before = self._queue_error_rows()
        staff = self._make_admin_profile_user()
        with self.as_user(staff):
            self.assertFalse(frappe.has_permission("User", "create"), "precondition: Administrator role lacks User:create")
            self.assertTrue(frappe.has_permission("Volunteer", "create"), "precondition: may create Volunteers")
            volunteer = frappe.get_doc(
                {
                    "doctype": "Volunteer",
                    "volunteer_name": "Desk Entered",
                    "email": email,
                    "status": "New",
                    "start_date": frappe.utils.today(),
                }
            ).insert()
        self.track_doc("Volunteer", volunteer.name)

        self.assertFalse(frappe.db.exists("Account Creation Request", {"source_record": volunteer.name}))
        self.assertEqual(self._queue_error_rows(), errors_before + 1, "the refusal is logged as before")
