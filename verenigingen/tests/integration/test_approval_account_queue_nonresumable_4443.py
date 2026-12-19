"""#4443 (maintainer ruling A, 2026-12-18): a 1213/1205 while the approval queues the member's account fails
the approval, through BOTH layers that swallowed it (``create_secure_user_account_for_member`` and its caller
``_create_user_account_safe``); an ordinary error keeps "approval continues".

Driven through the real ``approve_application`` endpoint. The fault is raised at the MySQLdb cursor on the
write of the Account Creation Request insert (injector from #4398's test module); nothing is mocked but SMTP.
No ordinary-error control can reach ``_create_user_account_safe``'s own handler: every ordinary error is
absorbed by ``_queue_member_account_request`` first, so the control below pins the end-to-end behaviour only.
"""

import frappe

from verenigingen.tests.integration.test_application_record_approval import ApprovalCase
from verenigingen.tests.member.test_account_creation_api_nonresumable_4398 import (
    LOCK_FAULTS_4398,
    ORDINARY_CODE_4398,
    _raise_lock_error_at_first_write_4398,
)

_FRAMES_4443 = {"_queue_member_account_request"}


class TestApprovalReraisesAccountQueueLockError4443(ApprovalCase):
    def test_lock_error_fails_the_approval(self):
        for code, exc in LOCK_FAULTS_4398:
            with self.subTest(code=code):
                self.email = self._fresh_applicant_email()
                name = self._stage_and_confirm()
                with _raise_lock_error_at_first_write_4398(_FRAMES_4443, code) as fired:
                    with self.assertRaises(exc):
                        self._approve_as(name)
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")

    def test_ordinary_error_still_lets_the_approval_continue(self):
        self.expectErrorLog("Queue Member Account Creation Error")
        self.expectErrorLog("Account Creation Queue Refused")
        name = self._stage_and_confirm()
        with _raise_lock_error_at_first_write_4398(_FRAMES_4443, ORDINARY_CODE_4398) as fired:
            result = self._approve_as(name)
        self.assertTrue(fired, "the control fault never fired")
        self.assertTrue(result["success"], result)
        self.assertEqual(frappe.db.get_value("Membership Application Submission", name, "status"), "Approved")
