"""Amendment decision mails carry a per-request cooldown scope and log a skip as skipped (#3911, s2_services-11).

``dues_amendment_approved`` / ``dues_amendment_rejected`` ship with ``cooldown_minutes = 0`` (#2012), so
nothing is suppressed on a default install. An admin who gives the row a cooldown, though, made
EmailService key it per recipient only: a second amendment decided for the same requester inside the window
was SKIPPED (``OperationResult.ok`` with ``skip_reason``), no mail and no log line. The termination mails
already pass ``cooldown_scope=request.name`` (#2310) and branch on ``skip_reason`` (#2096).

Real flow: two real Contribution Amendment Requests for one member go through the real approval service and
the real EmailService; mail is counted from the real Email Queue. The cooldown is set the way an admin would
(the Email Notification Type row). Only the service logger is swapped for a recorder (bare
``frappe.logger()`` writes nothing readable in CI). The notification methods are called directly, not via
``approve_amendment``, so the status-flow/dues-schedule side effects stay out of the picture.

Run:
    bench --site test_site_7 run-tests --app verenigingen --module verenigingen.tests.email.test_amendment_mail_cooldown_scope_3911
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.services.approval.contribution_amendment_approval_service import (
    ContributionAmendmentApprovalService,
)
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.notification_state import own_notification_keys, queued_mail_count
from verenigingen.tests.utils.reminder_mail_state import (
    clear_email_cooldowns,
    configure_notification_key,
    ensure_outgoing_email_account,
)

COOLDOWN_MINUTES = 60
KEYS = ("dues_amendment_approved", "dues_amendment_rejected")


class _Recorder:
    """Stands in for the service logger and keeps what was logged."""

    def __init__(self):
        self.lines = []

    def _add(self, msg):
        self.lines.append(str(msg))

    def info(self, msg, *a, **k):
        self._add(msg)

    warning = error = debug = info


class TestAmendmentMailCooldownScope3911(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        ensure_outgoing_email_account(self)
        self.addCleanup(clear_email_cooldowns)
        clear_email_cooldowns()
        self.member = self.create_test_member(
            first_name="Amend",
            last_name=f"Scope{frappe.generate_hash(length=5)}",
            email=f"amend.{frappe.generate_hash(length=6)}@test.invalid",
            status="Active",
        )
        membership_type = self.create_test_membership_type(
            membership_type_name=f"AmScope{frappe.generate_hash(length=6)}"
        )
        self.track_doc(
            "Membership Dues Schedule",
            frappe.db.get_value("Membership Type", membership_type.name, "dues_schedule_template"),
        )
        self.membership = self.create_test_membership(
            member=self.member.name, membership_type=membership_type.name
        )
        self.membership.submit()
        self.membership.reload()
        self.requester = f"requester.{frappe.generate_hash(length=6)}@test.invalid"
        self.create_test_user(self.requester)  # a real User: approving one amendment cancels its siblings
        own_notification_keys(self, *KEYS)
        for key in KEYS:
            configure_notification_key(key, 1, COOLDOWN_MINUTES)

    def _amendment(self):
        amendment = frappe.get_doc(
            {
                "doctype": "Contribution Amendment Request",
                "membership": self.membership.name,
                "member": self.member.name,
                "amendment_type": "Fee Change",
                "requested_amount": 25.0,
                "reason": "cooldown scope",
                "effective_date": add_days(today(), 30),
                "status": "Draft",
            }
        )
        amendment.insert()
        self.track_doc("Contribution Amendment Request", amendment.name)
        amendment.db_set("requested_by", self.requester)
        return amendment

    def _decide(self, amendment, how):
        service = ContributionAmendmentApprovalService(amendment)
        service.logger = _Recorder()
        if how == "approve":
            service.send_approval_notification("notes")
        else:
            service.send_rejection_notification()
        return service.logger.lines

    def _assert_second_request_mailed(self, how):
        first, second = self._amendment(), self._amendment()
        before = queued_mail_count(self.requester)
        self._decide(first, how)
        self.assertEqual(queued_mail_count(self.requester), before + 1, "first decision is mailed")
        self._decide(first, how)
        self.assertEqual(
            queued_mail_count(self.requester), before + 1, "the SAME request twice stays deduped (control)"
        )
        self._decide(second, how)
        self.assertEqual(
            queued_mail_count(self.requester), before + 2, "a DIFFERENT request in the window is mailed"
        )

    def test_approval_mail_for_a_second_request_is_not_suppressed(self):
        self._assert_second_request_mailed("approve")

    def test_rejection_mail_for_a_second_request_is_not_suppressed(self):
        self._assert_second_request_mailed("reject")

    def test_a_skip_is_logged_as_skipped(self):
        amendment = self._amendment()
        self._decide(amendment, "approve")
        lines = self._decide(amendment, "approve")  # same request: a real cooldown skip
        self.assertTrue(any("skipped" in line.lower() for line in lines), f"skip not logged: {lines}")
        self.assertFalse(
            any("sent" in line.lower() and "skipped" not in line.lower() for line in lines),
            f"a skip was logged as sent: {lines}",
        )

    def test_a_real_send_is_logged_as_sent(self):
        lines = self._decide(self._amendment(), "reject")
        self.assertTrue(any("sent" in line.lower() for line in lines), lines)
