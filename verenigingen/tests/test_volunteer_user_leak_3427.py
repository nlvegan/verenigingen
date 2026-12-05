"""#3427 (point 2): the User, Employee and Contact a Volunteer's Account Creation Request produces
must not outlive the test that built the Volunteer.

Creating a Volunteer queues an Account Creation Request; the job that processes it (an RQ worker on a
bench like this one, nobody on CI) creates the User, an Employee linked to it and a Contact. Those rows
are made by the job, not by the test, so ``track_doc`` never saw them and deleting the Volunteer left
them. #2209 already took the request and the Contact; the User and the Employee stayed.

Probe shortcut: ``process_account_creation_request`` is called in-process after the Volunteer exists,
standing in for the worker, because the worker's timing is not deterministic (it can pick the job up
before the test's own commit and find nothing). The job function, the User, the Employee and the
Volunteer are real. A run WITHOUT a processed request is #2209's probe (nothing to drain: CI's path).

The probe runs a throwaway ``VereningingenTestCase`` and compares ROW NAMES before and after, not
counts: the site carries thousands of rows.
"""

import io
import unittest
from unittest.mock import patch

import frappe

from verenigingen.services.member.account.account_creation_api import process_account_creation_request
from verenigingen.tests.fixtures.region_fixtures import ensure_test_region
from verenigingen.tests.utils.base import VereningingenTestCase

WATCHED_3427 = ("User", "Employee", "Contact", "Account Creation Request", "Volunteer")


def _names_3427():
    return {dt: set(frappe.get_all(dt, pluck="name")) for dt in WATCHED_3427}


def _build_processed_volunteer_3427(case):
    """Member, Volunteer, then the worker's job run on its request. Returns (volunteer, request)."""
    member = case.create_test_member(email=f"vuser3427.{frappe.generate_hash(length=6)}@test.invalid")
    # Mock justified: CI has no RQ worker, this bench has one that would race the in-process run below.
    # The flag is forced off because EnhancedTestCase.setUp sets it process-wide and never restores it,
    # so an earlier module in the shard would otherwise stop after_insert from queueing the request.
    with patch("frappe.enqueue"), patch.dict(frappe.flags, {"skip_volunteer_account_creation": False}):
        volunteer = case.create_test_volunteer(member_name=member.name)
    request = frappe.get_all(
        "Account Creation Request", filters={"source_record": volunteer.name}, pluck="name"
    )
    case.assertTrue(request, "volunteer creation queued no Account Creation Request")
    result = process_account_creation_request(request[0])
    case.assertTrue(result["success"], result)
    return volunteer, request[0]


def _probe_class_3427():
    """Built on demand, not at module level: the runner would otherwise also run it bare."""

    class VolunteerUserProbe3427(VereningingenTestCase):
        def test_processed_volunteer(self):
            volunteer, request = _build_processed_volunteer_3427(self)
            user = frappe.db.get_value("Account Creation Request", request, "created_user")
            self.assertTrue(user, "the processed request names no User: the probe built nothing to leak")
            self.assertTrue(frappe.db.exists("User", user))

    return VolunteerUserProbe3427


class TestVolunteerUserIsDrained(unittest.TestCase):
    def test_user_and_employee_of_a_processed_volunteer_are_removed(self):
        stream = io.StringIO()
        ensure_test_region()
        before = _names_3427()
        result = unittest.TextTestRunner(stream=stream, verbosity=0).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(_probe_class_3427())
        )
        self.assertTrue(result.wasSuccessful(), stream.getvalue())
        after = _names_3427()
        leaked = {dt: sorted(after[dt] - before[dt]) for dt in WATCHED_3427 if after[dt] - before[dt]}
        self.assertEqual(leaked, {})


class TestVolunteerUserDrainScope(VereningingenTestCase):
    def _processed_volunteer(self):
        volunteer, request = _build_processed_volunteer_3427(self)
        user, employee = frappe.db.get_value(
            "Account Creation Request", request, ["created_user", "created_employee"]
        )
        self.assertTrue(user and employee, "the processed request made no User/Employee")
        return volunteer, request, user, employee

    def test_a_user_older_than_the_volunteer_that_the_request_names_survives(self):
        """A request that matched an existing User by email names it too; it is not the test's to take.

        Probe shortcut: the request is pointed at the older User by ``db.set_value`` (``created_user``),
        standing in for that email match. The older User is real and predates the Volunteer.
        """
        older = frappe.get_doc(
            {
                "doctype": "User",
                "email": f"older3427.{frappe.generate_hash(length=6)}@test.invalid",
                "first_name": "Older3427",
                "send_welcome_email": 0,
            }
        ).insert()
        self.track_doc("User", older.name)
        # The User insert makes its Contact through a hook, so nothing tracks it.
        for contact in frappe.get_all("Contact", filters={"user": older.name}, pluck="name"):
            self.track_doc("Contact", contact)
        volunteer, request, user, employee = self._processed_volunteer()
        # Re-pointing the request leaves its real User outside the drain's reach: the test removes it.
        self.track_doc("User", user)
        frappe.db.set_value("Account Creation Request", request, "created_user", older.name)

        self._cleanup_document_with_retry({"doctype": "Volunteer", "name": volunteer.name})

        self.assertFalse(frappe.db.exists("Volunteer", volunteer.name))
        self.assertTrue(frappe.db.exists("User", older.name), "a User older than the Volunteer was taken")
        self.assertFalse(frappe.db.exists("Employee", employee), "the request's own Employee survived")

    def test_the_builder_still_queues_a_request_after_an_earlier_test_left_the_skip_flag_set(self):
        """EnhancedTestCase.setUp sets ``frappe.flags.skip_volunteer_account_creation`` and never restores
        it, and ``frappe.flags`` lives for the whole test process. In a CI shard an earlier
        EnhancedTestCase module (shard 10 of run 47486169200: test_apps_screen_entry and three more) leaves
        it True, so Volunteer.after_insert queued nothing here."""
        had_flag = "skip_volunteer_account_creation" in frappe.flags
        before = frappe.flags.get("skip_volunteer_account_creation")
        frappe.flags.skip_volunteer_account_creation = True
        self.addCleanup(
            lambda: frappe.flags.update({"skip_volunteer_account_creation": before})
            if had_flag
            else frappe.flags.pop("skip_volunteer_account_creation", None)
        )

        self._processed_volunteer()
        self.assertTrue(
            frappe.flags.skip_volunteer_account_creation, "the builder must restore the flag it found"
        )

    def test_class_level_drain_removes_the_user_and_employee_too(self):
        """``_cleanup_tracked_docs`` is a second delete site."""
        volunteer, request, user, employee = self._processed_volunteer()
        saved = list(type(self)._track_created_docs)
        type(self)._track_created_docs = [{"doctype": "Volunteer", "name": volunteer.name}]
        try:
            type(self)._cleanup_tracked_docs()
        finally:
            type(self)._track_created_docs = saved

        self.assertFalse(frappe.db.exists("Volunteer", volunteer.name))
        self.assertFalse(frappe.db.exists("User", user), "the request's User survived the class drain")
        self.assertFalse(frappe.db.exists("Employee", employee), "the request's Employee survived")
