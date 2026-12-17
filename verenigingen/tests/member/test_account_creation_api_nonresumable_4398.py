"""#4398: broad handlers in account_creation_api swallowed 1213/1205 around WRITES.

Same ruling as #3002/#3750/#3758: NON_RESUMABLE_DB_ERRORS propagate to the frame that owns the transaction
instead of becoming an ``OperationResult.fail`` the caller then branches on, after which the caller keeps
writing into a transaction MariaDB has discarded (1213) or half-applied (1205).

Fault injection: the error is raised at the MySQLdb cursor (``_raise_lock_error_at_first_write_4398``), BELOW
frappe.db.sql, so every swallowing layer on the real path sits above it; no business method is mocked. The
1213 fault does not run a real ROLLBACK: that would also discard the fixtures these tests clean up. The
assertion is on propagation, which does not depend on it.

Every site has an ordinary-error control (code 1264, which frappe re-raises as a plain OperationalError)
injected at the same statement, so a handler that stopped catching, or re-raised everything, is also caught.
"""

import re
import sys
from contextlib import contextmanager
from unittest.mock import patch

import frappe
import MySQLdb
import MySQLdb.cursors

from verenigingen.services.member.account import account_creation_api as api
from verenigingen.tests.utils.base import VereningingenTestCase

# (driver code, exception class frappe raises for it)
LOCK_FAULTS_4398 = ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError))
ORDINARY_CODE_4398 = 1264

_WRITE_4398 = re.compile(r"^\s*(insert|update|delete|replace)\b", re.I)


@contextmanager
def _raise_lock_error_at_first_write_4398(frame_names, code, match=None, writes_only=True):
    """Raise MariaDB error ``code`` from the first write issued while a frame in ``frame_names`` is on the
    stack. ``match`` limits it to statements whose text or arguments contain that string; ``writes_only=False``
    lets a read fire. Yields the list of statements that fired."""
    fired = []
    real = MySQLdb.cursors.BaseCursor.execute

    def execute(self, query, args=None):
        text = query.decode() if isinstance(query, bytes) else str(query)
        if (
            not fired
            and "information_schema" not in text.lower() and (not writes_only or _WRITE_4398.match(text))
            and (match is None or match in text or match in str(args))
        ):
            frame = sys._getframe(1)
            while frame:
                if frame.f_code.co_name in frame_names:
                    fired.append(text[:160])
                    raise MySQLdb.OperationalError(code, f"injected {code}")
                frame = frame.f_back
        return real(self, query, args)

    with patch.object(MySQLdb.cursors.BaseCursor, "execute", execute):
        yield fired


def _success_4398(result):
    if isinstance(result, dict):
        return bool(result.get("success"))
    return bool(getattr(result, "success", False))


class TestAccountCreationApiReraisesNonResumable4398(VereningingenTestCase):
    def _member_4398(self):
        h = frappe.generate_hash(length=6)
        return self.create_test_member(
            first_name="Nonres4398", last_name=h, email=f"nonres4398.{h}@test.invalid", status="Active"
        )

    def _acr_4398(self, member, status=None):
        request = frappe.get_doc(
            {
                "doctype": "Account Creation Request",
                "request_type": "Member",
                "source_record": member.name,
                "email": member.email,
                "full_name": member.full_name,
                "priority": "Normal",
                "role_profile": "Verenigingen Member",
                "business_justification": "test",
                "requested_roles": [{"role": "Verenigingen Member"}],
            }
        )
        request.insert()
        self.track_doc("Account Creation Request", request.name)
        if status:
            frappe.db.set_value(
                "Account Creation Request", request.name, {"status": status, "retry_count": 0}
            )
        return request

    def _assert_reraises_and_controls_4398(self, frames, call, logged, control_frames=None):
        """A lock error must escape ``call``; an ordinary error at the same statement must keep the old
        handling (a failure result). ``control_frames`` names a different write for the control only, for a
        pipeline whose lock-error write is one the pipeline itself absorbs when the error is ordinary. ``logged``
        are the Error Log titles the control's handling writes by design."""
        for title in logged:
            self.expectErrorLog(title)
        for code, exc in LOCK_FAULTS_4398:
            with self.subTest(code=code):
                with _raise_lock_error_at_first_write_4398(frames, code) as fired:
                    with self.assertRaises(exc):
                        call()
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")
        with self.subTest(code=ORDINARY_CODE_4398):
            with _raise_lock_error_at_first_write_4398(control_frames or frames, ORDINARY_CODE_4398) as fired:
                result = call()
            self.assertTrue(fired, "the control fault never fired")
            self.assertFalse(_success_4398(result), f"an ordinary error must still be a failure: {result}")

    def test_run_account_creation_job_reraises(self):
        def call():
            # A fresh request per call: an earlier call already advanced (or completed) a shared one.
            return api._run_account_creation_job(self._acr_4398(self._member_4398()).name)

        # The lock error is raised at the pipeline's role-profile write. The earlier writes are no use here:
        # AccountCreationRequest.mark_processing / mark_completed re-wrap ANY error as a plain
        # frappe.ValidationError, so no handler above them can tell a lock error from any other (#4437).
        # The control is the first write (mark_processing), whose ordinary error the job reports as a failure.
        self._assert_reraises_and_controls_4398(
            {"_sync_role_profile"},
            call,
            ["Account Creation Request Processing Error", "Account Creation Request failed"],
            control_frames={"_create_user_and_employee_phase"},
        )

    def test_queue_account_creation_for_member_reraises(self):
        member = self._member_4398()
        self._assert_reraises_and_controls_4398(
            {"_queue_member_account_request"},
            lambda: api.queue_account_creation_for_member(member.name),
            ["Queue Member Account Creation Error"],
        )

    def test_queue_account_creation_for_volunteer_reraises(self):
        member = self._member_4398()
        volunteer = self.create_test_volunteer(member=member.name, email=member.email)
        self.assertFalse(frappe.db.exists("User", volunteer.email), "an existing User short-circuits")
        # Creating the Volunteer already queued its own request, which would refuse a second one.
        for name in frappe.get_all("Account Creation Request", filters={"source_record": volunteer.name}, pluck="name"):
            frappe.delete_doc("Account Creation Request", name, ignore_permissions=True, force=True)
        self._assert_reraises_and_controls_4398(
            {"insert_and_queue_volunteer_request"},
            lambda: api.queue_account_creation_for_volunteer(volunteer.name),
            ["Queue Volunteer Account Creation Error"],
        )

    def test_queue_bulk_account_creation_reraises(self):
        def call():
            # A fresh member per call: a member that already has an open request is not queued again, so
            # the tracker write the fault waits for would never happen on the second subtest.
            member = self._member_4398()
            with patch("frappe.enqueue"):  # infrastructure boundary: no live job
                return api.queue_bulk_account_creation_for_members([member.name])

        self._assert_reraises_and_controls_4398(
            {"create_tracker"}, call, ["Bulk Account Creation Queue Error", "Secure Operation Failed"]
        )

    def test_retry_failed_request_reraises(self):
        member = self._member_4398()
        request = self._acr_4398(member, status="Failed")
        self._assert_reraises_and_controls_4398(
            {"retry_processing"},
            lambda: api.retry_failed_request(request.name),
            ["Retry Failed Request Error"],
        )

    def _failed_acrs_4398(self, marker):
        """Three Failed requests that ``failure_type="employee_exists"`` selects, in the order
        ``retry_all_failed_requests`` will process them."""
        names = []
        for _i in range(3):
            request = self._acr_4398(self._member_4398(), status="Failed")
            frappe.db.set_value(
                "Account Creation Request", request.name, "failure_reason", f"already assigned to Employee {marker}"
            )
            names.append(request.name)
        order = frappe.get_all(
            "Account Creation Request",
            filters={"status": "Failed", "retry_count": ["<", 3]},
            pluck="name",
        )
        return [n for n in order if n in names]

    def _status_4398(self, name):
        return frappe.db.get_value("Account Creation Request", name, "status")

    def test_retry_all_aborts_on_lock_error_after_committed_items(self):
        for title in ("Retry All Failed Requests Error",):
            self.expectErrorLog(title)
        for code, exc in LOCK_FAULTS_4398:
            with self.subTest(code=code):
                first, second, third = self._failed_acrs_4398(frappe.generate_hash(length=6))
                with patch("frappe.enqueue"), _raise_lock_error_at_first_write_4398(
                    {"retry_processing"}, code, match=second
                ) as fired:
                    with self.assertRaises(exc):
                        api.retry_all_failed_requests(failure_type="employee_exists")
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")
                self.assertNotEqual(self._status_4398(first), "Failed", "item 1 was retried before the fault")
                self.assertEqual(self._status_4398(second), "Failed")
                self.assertEqual(self._status_4398(third), "Failed", "the loop must not carry on")

    def test_retry_all_reports_an_ordinary_error_and_carries_on(self):
        first, second, third = self._failed_acrs_4398(frappe.generate_hash(length=6))
        with patch("frappe.enqueue"), _raise_lock_error_at_first_write_4398(
            {"retry_processing"}, ORDINARY_CODE_4398, match=second
        ) as fired:
            result = api.retry_all_failed_requests(failure_type="employee_exists")
        self.assertTrue(fired, "the control fault never fired")
        data = result.data if hasattr(result, "data") else result["data"]
        self.assertEqual(data["errors"], 1)
        self.assertEqual([e["name"] for e in data["error_details"]], [second])
        self.assertNotEqual(self._status_4398(first), "Failed")
        self.assertEqual(self._status_4398(second), "Failed")
        self.assertNotEqual(self._status_4398(third), "Failed", "item 3 must still be processed")

    def test_get_failed_requests_keeps_a_failure_result_on_a_lock_error(self):
        """Pin for a handler left alone ON PURPOSE: it only reads, so a lock error on its SELECT is still a
        failure result. A fix that re-raised in every handler would turn this red."""
        self.expectErrorLog("Get Failed Requests Error")
        for code, _exc in LOCK_FAULTS_4398:
            with self.subTest(code=code):
                with _raise_lock_error_at_first_write_4398(
                    {"get_failed_requests"}, code, match="tabAccount Creation Request", writes_only=False
                ) as fired:
                    result = api.get_failed_requests()
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")
                self.assertFalse(_success_4398(result), f"a read-only handler must keep its failure result: {result}")
