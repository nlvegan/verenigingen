"""#4443: ``_queue_volunteer_account_creation`` (volunteer.py) swallowed the 1213/1205 that #4398 now lets
``queue_account_creation_for_member`` raise, turning it into a ``(None, reason)`` pair the endpoint
``create_volunteer_from_member`` reports as ``success: True`` -- against a transaction MariaDB has discarded
(1213) or half-applied (1205). Same ruling as #3002/#3758 (that endpoint's own handler already re-raises).

The fault is raised at the MySQLdb cursor, below frappe.db.sql, by the injector #4398's test module defines;
no business method is mocked. Each lock fault has an ordinary-error control (code 1264) at the same statement,
which must keep the old handling: the endpoint still succeeds and reports ``account_creation_queued: False``.
"""

import frappe

from verenigingen.tests.member.test_account_creation_api_nonresumable_4398 import (
    LOCK_FAULTS_4398,
    ORDINARY_CODE_4398,
    _raise_lock_error_at_first_write_4398,
)
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.flag_restore import restored_flags
from verenigingen.verenigingen.doctype.volunteer.volunteer import (
    _queue_volunteer_account_creation,
    create_volunteer_from_member,
)

_FRAMES_4443 = {"_queue_member_account_request"}


class TestVolunteerAccountQueueReraisesNonResumable4443(VereningingenTestCase):
    def _member_4443(self):
        h = frappe.generate_hash(length=6)
        return self.create_test_member(
            first_name="Nonres4443", last_name=h, email=f"nonres4443.{h}@test.invalid", status="Active"
        )

    def test_helper_reraises_lock_errors(self):
        for code, exc in LOCK_FAULTS_4398:
            with self.subTest(code=code):
                member = self._member_4443()
                with _raise_lock_error_at_first_write_4398(_FRAMES_4443, code) as fired:
                    with self.assertRaises(exc):
                        _queue_volunteer_account_creation(member.name, "Vol-X")
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")

    def test_helper_ordinary_error_is_still_a_reason(self):
        self.expectErrorLog("Volunteer Account Creation Queue Error")
        self.expectErrorLog("Queue Member Account Creation Error")
        member = self._member_4443()
        with _raise_lock_error_at_first_write_4398(_FRAMES_4443, ORDINARY_CODE_4398) as fired:
            request_name, reason = _queue_volunteer_account_creation(member.name, "Vol-X")
        self.assertTrue(fired, "the control fault never fired")
        self.assertIsNone(request_name)
        self.assertTrue(reason)

    def _endpoint_4443(self, member):
        # The Volunteer's own after_insert hook would queue a request first and so make the endpoint's
        # queueing a refusal ("already exists") before any write the fault waits for.
        with restored_flags("skip_volunteer_account_creation"):
            frappe.flags.skip_volunteer_account_creation = True
            return create_volunteer_from_member(member.name, create_user_account=True)

    def test_endpoint_does_not_report_success_on_lock_error(self):
        for code, exc in LOCK_FAULTS_4398:
            with self.subTest(code=code):
                member = self._member_4443()
                with _raise_lock_error_at_first_write_4398(_FRAMES_4443, code) as fired:
                    with self.assertRaises(exc):
                        self._endpoint_4443(member)
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")

    def test_endpoint_ordinary_error_still_reports_unqueued(self):
        self.expectErrorLog("Volunteer Account Creation Queue Error")
        self.expectErrorLog("Queue Member Account Creation Error")
        member = self._member_4443()
        with _raise_lock_error_at_first_write_4398(_FRAMES_4443, ORDINARY_CODE_4398) as fired:
            result = self._endpoint_4443(member)
        self.assertTrue(fired, "the control fault never fired")
        self.assertTrue(result.get("success"), result)
        self.assertIs(result.get("account_creation_queued"), False)
