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
from verenigingen.services.volunteer.account_deferral_service import defer_account_until_approval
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
        # The seeded creation user lacks User:create, so queueing is refused for it with or without the
        # deferral and "no ACR" would hold regardless. The install default (Administrator, exempt from that
        # refusal) is the setting under which only the deferral keeps the ACR from being queued.
        self.seeded_creation_user = frappe.db.get_single_value("Verenigingen Settings", "creation_user")
        self.addCleanup(self._set_creation_user, self.seeded_creation_user)
        self._set_creation_user("Administrator")

    def _set_creation_user(self, user):
        frappe.db.set_single_value("Verenigingen Settings", "creation_user", user)
        frappe.clear_cache()

    def _acr_rows(self, email):
        return frappe.get_all(ACR, {"email": email}, pluck="name")

    def _track_all(self, email):
        for name in frappe.get_all("Volunteer", {"email": email}, pluck="name"):
            self.track_doc("Volunteer", name)
        for name in self._acr_rows(email):
            self.track_doc(ACR, name)

    def test_a_guest_standalone_volunteer_application_queues_no_account(self):
        """Creation user Administrator: queueing would succeed, so only the deferral prevents the ACR."""
        self._assert_guest_standalone_queues_nothing()

    def test_a_guest_standalone_application_queues_no_account_under_the_seeded_creation_user(self):
        self._set_creation_user(self.seeded_creation_user)
        self._assert_guest_standalone_queues_nothing()

    def test_a_deferred_volunteer_of_a_member_with_a_user_still_gets_the_members_user_linked(self):
        """The deferral sits AFTER the existing-user link in Volunteer.after_insert. Driven on after_insert
        itself with Volunteer.user blanked: through the endpoint `fetch_from` fills `user` at validate, so
        the link branch is unobservable there and an order swap would go unnoticed."""
        applicant = self.create_test_user_with_roles(
            email=f"linked.{frappe.generate_hash(length=8).lower()}@example.com", roles=["Verenigingen Member"]
        )
        member = self.create_test_member(email=applicant.email)
        frappe.db.set_value("Member", member.name, "user", applicant.email)
        frappe.flags.skip_volunteer_account_creation = True  # insert without queueing; off again below
        try:
            with self.as_user("Administrator"):
                volunteer = frappe.get_doc(
                    {
                        "doctype": "Volunteer",
                        "volunteer_name": "Linked Member",
                        "email": f"vol.{applicant.email}",
                        "member": member.name,
                        "status": "New",
                        "start_date": today(),
                    }
                ).insert()
        finally:
            frappe.flags.skip_volunteer_account_creation = False
        self._track_all(volunteer.email)
        frappe.db.set_value("Volunteer", volunteer.name, "user", None)
        volunteer.reload()
        self.assertFalse(volunteer.user, "precondition: the link is not there yet")
        defer_account_until_approval(volunteer)

        volunteer.after_insert()

        self.assertEqual(frappe.db.get_value("Volunteer", volunteer.name, "user"), applicant.email)
        self.assertEqual(self._acr_rows(volunteer.email), [])

    @staticmethod
    def _restore_interest_category(category, snapshot):
        frappe.db.delete("Volunteer Interest Category", {"name": category})
        if snapshot:
            frappe.get_doc(snapshot).insert(ignore_permissions=True)

    def test_a_guest_interest_tick_creates_its_category_under_a_creation_user_without_admin_rights(self):
        """#3544 side effect: the creation user holds no System Manager, so the category auto-create in
        `_add_interest_areas` needs its own narrow grant. The creation user here has only the Staff role."""
        creation_user = self.create_test_user(
            f"cu4245-{frappe.generate_hash(length=6)}@example.com", roles=["Verenigingen Staff"]
        )
        self._set_creation_user(creation_user.name)
        category = "Event Organization"  # interest_events maps to this label
        # The category is shared master data: snapshot it, and put it back (or remove what the test made).
        snapshot = (
            frappe.get_doc("Volunteer Interest Category", category).as_dict()
            if frappe.db.exists("Volunteer Interest Category", category)
            else None
        )
        self.addCleanup(self._restore_interest_category, category, snapshot)
        frappe.db.delete("Volunteer Interest Category", {"name": category})
        with self.as_user(creation_user.name):
            self.assertFalse(frappe.has_permission("Volunteer Interest Category", "create"))
        email = f"interest.{frappe.generate_hash(length=8).lower()}@example.com"

        with self.as_user("Guest"):
            result = submit_volunteer_application(
                first_name="Ina",
                last_name="Interest",
                email=email,
                birth_date="1990-05-01",
                motivation="help",
                time_commitment="11-20",
                interest_events=1,
            )
        self._track_all(email)
        self.track_doc("Volunteer Interest Category", category)

        self.assertTrue(result.get("success"), result)
        self.assertTrue(frappe.db.exists("Volunteer Interest Category", category))
        volunteer = frappe.get_doc("Volunteer", {"email": email})
        self.assertEqual([row.interest_area for row in volunteer.interests], [category])

    def _assert_guest_standalone_queues_nothing(self):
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
        errors_before = frappe.db.count("Error Log", {"method": ERROR_TITLE})
        self._request_from_fresh_ip()
        with self.as_user("Guest"):
            response = submit_application(**data)
        self._track_all(self.email)

        self.assertTrue(response["success"], response)
        self.assertFalse(frappe.db.exists("Volunteer", {"email": self.email}), "no Volunteer before approval")
        self.assertEqual(frappe.db.count("Error Log", {"method": ERROR_TITLE}), errors_before)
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
