# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt

"""
#4245 (maintainer ruling 2026-12-13): a volunteer gets no account before approval.

A guest standalone volunteer application inserts the Volunteer inside `secure_user_context(<creation
user>)`, so `Volunteer.after_insert` used to queue an Account Creation Request (and later a User) for an
unverified typed email. Driven through the real endpoints: `submit_volunteer_application` as Guest, and
`submit_application` as Guest with volunteer interest. The control is a Volunteer inserted by an
Administrator, which must still queue its request. The RQ push is withheld (the account job would
otherwise run on a bench worker at an arbitrary moment); the rows are what is asserted.
"""

from unittest.mock import patch

import frappe
from frappe.utils import today

from verenigingen.api.membership_application import submit_application
from verenigingen.api.volunteer_application import submit_volunteer_application
from verenigingen.tests.integration import test_application_record_approval as approval_base

ERROR_TITLE = "Volunteer Account Creation Queue Error"
ACR = "Account Creation Request"


class TestGuestVolunteerGetsNoAccountBeforeApproval4245(approval_base.ApprovalCase):
    def setUp(self):
        super().setUp()
        # The harness silences volunteer account queueing for every test; this module is about that
        # queueing, so turn it back on (restored on cleanup).
        previous_skip = frappe.flags.get("skip_volunteer_account_creation")
        self.addCleanup(setattr, frappe.flags, "skip_volunteer_account_creation", previous_skip)
        frappe.flags.skip_volunteer_account_creation = False
        # Mock justified: Infrastructure - the RQ push; a bench worker would race the assertions.
        patcher = patch("frappe.enqueue")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _acr_rows(self, email):
        return frappe.get_all(ACR, {"email": email}, pluck="name")

    def _track_all(self, email):
        for name in frappe.get_all("Volunteer", {"email": email}, pluck="name"):
            self.track_doc("Volunteer", name)
        for name in self._acr_rows(email):
            self.track_doc(ACR, name)

    def test_a_guest_standalone_volunteer_application_queues_no_account(self):
        email = f"guestvol.{frappe.generate_hash(length=8).lower()}@example.com"
        errors_before = frappe.db.count("Error Log", {"method": ERROR_TITLE})

        with self.as_user("Guest"):
            result = submit_volunteer_application(
                first_name="Nova",
                last_name="Volunteer",
                email=email,
                birth_date="1990-05-01",
                motivation="help",
                time_commitment="11-20",
            )
        self._track_all(email)

        self.assertTrue(result.get("success"), result)
        volunteers = frappe.get_all("Volunteer", {"email": email}, ["name", "status", "user"])
        self.assertEqual(len(volunteers), 1, "the application itself is still recorded")
        self.assertEqual(volunteers[0].status, "New")
        self.assertFalse(volunteers[0].user)
        self.assertEqual(self._acr_rows(email), [], "no Account Creation Request before approval")
        self.assertFalse(frappe.db.exists("User", email), "no User before approval")
        self.assertEqual(frappe.db.count("Error Log", {"method": ERROR_TITLE}), errors_before, "quiet skip")
        # The Volunteer stays savable.
        volunteer = frappe.get_doc("Volunteer", volunteers[0].name)
        volunteer.note = "edited"
        with self.as_user("Administrator"):
            volunteer.save()

    def test_a_guest_membership_application_with_volunteer_interest_queues_no_volunteer_account(self):
        data = self._full_form_data(interested_in_volunteering=1)
        self._request_from_fresh_ip()
        with self.as_user("Guest"):
            response = submit_application(**data)
        self._track_all(self.email)

        self.assertTrue(response["success"], response)
        self.assertEqual(self._acr_rows(self.email), [], "no Account Creation Request before approval")
        self.assertFalse(frappe.db.exists("User", self.email), "no User before approval")

    def test_a_volunteer_inserted_by_staff_still_queues_its_account_request(self):
        """Control, with a real row: the deferral is the public endpoint's alone."""
        email = f"staffvol.{frappe.generate_hash(length=8).lower()}@example.com"
        with self.as_user("Administrator"):
            volunteer = frappe.get_doc(
                {
                    "doctype": "Volunteer",
                    "volunteer_name": "Desk Entered",
                    "email": email,
                    "status": "New",
                    "start_date": today(),
                }
            ).insert()
        self._track_all(email)

        self.assertEqual(
            len(frappe.get_all(ACR, {"source_record": volunteer.name, "email": email}, pluck="name")), 1
        )
