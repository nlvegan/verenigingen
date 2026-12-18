"""#4490: a retried Account Creation Request that completes must not keep the failed attempt's failure_reason.

``failure_reason`` on a Completed request is the PARTIAL SUCCESS marker (the pipeline writes it after
``mark_completed``), and the Account Creation Status report / the form show it. A stale lock-error text
from attempt 1 made a clean retry look like a failed or partial one.

Real flow, driven through ``AccountCreationManager.process_complete_pipeline`` twice (what the job runs on
each attempt). Fault injection: ``db_fault_below`` (the #3758 injector, as #4437) raises a MariaDB 1205 at
the MySQLdb cursor on the Member.user link write of attempt 1; no business method is mocked. That lock
error takes the real ``mark_failed`` + ``schedule_retry`` path (status Requested, retry_count 1) and the
second run is the retry. The retry's RQ push is stubbed (a bench worker would race the test).
"""

from unittest.mock import patch

import frappe

from verenigingen.services.member.account.account_creation_manager import AccountCreationManager
from verenigingen.tests.services.event_application._db_fault_3758 import db_fault_below
from verenigingen.tests.utils.account_job_hold import hold_account_creation_jobs
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.doctype.account_creation_request.account_creation_request import (
    BUTTON_ACCOUNT_JOB,
)


class TestRetryClearsFailureReason4490(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        hold_account_creation_jobs(self)
        real_enqueue = frappe.enqueue

        # Mock justified: Infrastructure - the RQ push of the retry job; CI has no worker, a bench has one.
        def drop_button_job(method=None, *args, **kwargs):
            if method == BUTTON_ACCOUNT_JOB:
                return None
            return real_enqueue(method, *args, **kwargs)

        patcher = patch("frappe.enqueue", side_effect=drop_button_job)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _new_request_4490(self):
        h = frappe.generate_hash(length=6)
        member = self.create_test_member(
            first_name="Retry4490", last_name=h, email=f"retry4490.{h}@test.invalid", status="Active"
        )
        request = frappe.get_doc(
            {
                "doctype": "Account Creation Request",
                "create_employee_record": 0,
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
        return request.name

    def _row_4490(self, name):
        return frappe.db.get_value(
            "Account Creation Request",
            name,
            ["status", "failure_reason", "retry_count"],
            as_dict=True,
        )

    def _fail_once_on_link_4490(self, name, code=1205):
        """Attempt 1: a lock error on the Member.user link write, through the real pipeline."""
        self.expectErrorLog("Account Creation Request failed")
        with db_fault_below({"_link_records_phase"}, code=code, match="`user`") as fired:
            with self.assertRaises((frappe.QueryTimeoutError, frappe.QueryDeadlockError)):
                AccountCreationManager(name).process_complete_pipeline()
        self.assertTrue(fired, "the fault never fired: the test would prove nothing")

    def test_retry_that_completes_has_no_stale_failure_reason(self):
        name = self._new_request_4490()
        self._fail_once_on_link_4490(name)
        after_failure = self._row_4490(name)
        # The premise: attempt 1 left a Requested request that carries the lock error and one counted retry.
        self.assertEqual((after_failure.status, after_failure.retry_count), ("Requested", 1))
        self.assertIn("1205", after_failure.failure_reason or "")

        AccountCreationManager(name).process_complete_pipeline()

        row = self._row_4490(name)
        self.assertEqual(row.status, "Completed")
        self.assertFalse(row.failure_reason, f"stale failure_reason kept: {row.failure_reason!r}")

    def test_retry_that_completes_partially_still_reports_partial_success(self):
        """The clear must run BEFORE the pipeline writes its PARTIAL SUCCESS marker, not after it."""
        name = self._new_request_4490()
        self._fail_once_on_link_4490(name)
        with db_fault_below({"_link_records_phase"}, code=1264, match="`user`") as fired:
            AccountCreationManager(name).process_complete_pipeline()
        self.assertTrue(fired, "the control fault never fired")
        row = self._row_4490(name)
        self.assertEqual(row.status, "Completed")
        self.assertIn("PARTIAL SUCCESS", row.failure_reason or "")
        self.assertNotIn("1205", row.failure_reason or "")

    def test_request_that_fails_without_retry_keeps_its_failure_reason(self):
        """Control: retries exhausted -> Failed, and the reason survives (also across a plain save)."""
        name = self._new_request_4490()
        frappe.db.set_value("Account Creation Request", name, "retry_count", 3)  # probe shortcut: spent budget
        self._fail_once_on_link_4490(name)
        row = self._row_4490(name)
        self.assertEqual(row.status, "Failed")
        self.assertIn("1205", row.failure_reason or "")

        frappe.get_doc("Account Creation Request", name).save()
        self.assertIn("1205", self._row_4490(name).failure_reason or "")
