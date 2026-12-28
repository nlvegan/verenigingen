# -*- coding: utf-8 -*-
"""
#1900: an approval WITHOUT an invoice sends the approval email WITHOUT a payment link (maintainer
ruling 2026-11-03). It must never crash on ``invoice.name``, and the response must never claim an
invoice was sent.

Driven through the real application-keyed flow (submit_application as Guest -> confirm link ->
approve_application) as Administrator-class staff AND as a real board member (create_test_board_member).
The mail boundary is spied, not stubbed: ``EmailService._send_email_internal`` still runs, so the template
is really rendered and we read the subject and body it was handed. No probe shortcuts, except that the
invoice failure is produced by breaking the company setting the way test_approval_invoice_period does.
"""

from unittest.mock import patch

import json

import frappe
from frappe.utils import add_days, add_months, getdate, now_datetime, today

from verenigingen.services.communication.email_service import EmailService
from verenigingen.services.member.history.member_history_update_service import (
    get_member_history_update_service,
)
from verenigingen.tests.integration.test_application_record_approval import SUBMISSION, ApprovalCase
from verenigingen.tests.utils.account_job_hold import hold_account_creation_jobs
from verenigingen.tests.utils.reminder_mail_state import ensure_outgoing_email_account

NOTIFICATION_KEY = "member_application_approved"
APPROVAL_ERRORS = ["Approval Email Exception", "Approval Email Failed", "Approval Notification Failed"]


class TestApprovalWithoutInvoice(ApprovalCase):
    def setUp(self):
        super().setUp()
        hold_account_creation_jobs(self)  # every approval path of the module (#3809)
        # CI's fresh site has no outgoing Email Account, so every approval mail was refused and
        # 12 tests went red in the PR census job (#1879 class).
        ensure_outgoing_email_account(self)
        self._require_approval_notification_enabled()
        # EmailService refuses without a default outgoing Email Account; a fresh CI site has none.
        ensure_outgoing_email_account(self)

    def _require_approval_notification_enabled(self):
        """Precondition, stated rather than seeded: with no `notification_types` row the key counts as
        DISABLED and every mail assertion below fails opaquely. CI seeds the row on install (#1998)."""
        from verenigingen.services.communication.email_configuration_service import (
            get_email_configuration_service,
        )

        if not get_email_configuration_service().is_notification_enabled(NOTIFICATION_KEY):
            self.fail(
                f"Verenigingen Email Configuration has no enabled '{NOTIFICATION_KEY}' row, so the approval "
                "mail is skipped. Seed the missing notification_types rows (migrate/install does, #1998); "
                "this test deliberately does not modify the singleton."
            )

    def _approve_capturing_mail(self, application, user=None, **kwargs):
        """(response, mails the applicant was sent, outcome of each send, approval Error Log rows written)."""
        kwargs.setdefault("membership_type", self.membership_type.name)
        kwargs.setdefault("chapter", self.chapter.name)
        mails, outcomes = [], []
        real = EmailService._send_email_internal

        def spy(service, *args, **kw):
            result = real(service, *args, **kw)
            mails.append(kw)
            outcomes.append(result)
            return result

        errors_before = self._approval_error_rows()
        # Mock justified: spy on the mail boundary; the real service (and template render) still runs
        with patch.object(EmailService, "_send_email_internal", spy):
            response = self._approve_as(application, user=user, send_mail=True, **kwargs)
        mine = [m for m in mails if self.email in (m.get("recipients") or [])]
        new_errors = [row for row in self._approval_error_rows() if row not in errors_before]
        return response, mine, outcomes, new_errors

    def test_the_approval_hands_its_account_job_to_no_real_queue(self):
        """#3809: the approval queues the applicant's account job on `long`. This bench's RQ workers (CI has
        none) run it at once against the test site, where the approval is still uncommitted, so the job
        refuses ("no approval backs this request") and writes an Approved Account Creation Refused Error Log
        row from outside the test, at a time of its own. Any test that compares Error Log counts across a
        window then flips. The transport is stubbed instead, as in CI."""
        from rq import Queue

        application = self._stage_and_confirm()
        queued = []

        def record(queue, func, *args, **kwargs):
            queued.append(kwargs["kwargs"]["job_name"])

        # Mock justified: Infrastructure - the RQ push, observed to see what would reach a worker
        with patch.object(Queue, "enqueue_call", record):
            response = self._approve_as(application, create_invoice=False)

        request = frappe.db.get_value(
            "Account Creation Request", {"source_record": response["member"], "request_type": "Member"}
        )
        self.assertTrue(request, "control: the approval did file an account request")
        self.assertNotIn(f"account_creation_{request}", queued, "its job must not reach a real queue")

    def _approval_error_rows(self):
        return frappe.get_all("Error Log", {"method": ["in", APPROVAL_ERRORS]}, pluck="name")

    def _assert_mail_without_payment_link(self, mails, outcomes):
        self.assertEqual(len(mails), 1, "exactly one approval mail goes to the applicant")
        self.assertTrue(outcomes[0].success, outcomes[0])
        self.assertFalse((outcomes[0].data or {}).get("skipped"), "the mail was queued, not skipped")
        text = f"{mails[0]['subject']}\n{mails[0]['content']}"
        self.assertIn("Congratulations", text, "control: the approval body rendered")
        for absent in ("/payment/membership/", "Pay Membership Fee", "Payment Required", "href=\"\""):
            self.assertNotIn(absent, text)
        self.assertNotIn("invoice", text.lower(), "no invoice wording when there is no invoice")

    def _assert_invoiced_mail_has_no_payment_link(self, mail):
        """#2486 (maintainer ruling 2026-12-04): the approval mail of an INVOICED approval carries no payment
        link (/payment/membership/... 404s; a just-approved member may have no portal account). The rest of
        the mail still renders, so a mail that is simply empty fails the control."""
        text = f"{mail['subject']}\n{mail['content']}"
        self.assertIn("Congratulations", text, "control: the approval body rendered")
        self.assertIn("Application Details", text, "control: the details block rendered")
        for absent in ("/payment/membership/", "Pay Membership Fee", "Payment Required", "href=\"\""):
            self.assertNotIn(absent, text)

    def _assert_no_invoice_claim(self, response):
        self.assertTrue(response["success"], response)
        self.assertIsNone(response["invoice"])
        self.assertNotIn("Invoice sent", response["message"])

    def test_no_invoice_requested_sends_approval_mail_without_payment_link_as_admin(self):
        application = self._stage_and_confirm()
        response, mails, outcomes, errors = self._approve_capturing_mail(application, create_invoice=False)

        self._assert_no_invoice_claim(response)
        self.assertFalse(response["invoice_failed"], "not a failed invoice: none was requested")
        self.assertNotIn("NOT be created", response["message"])
        self._assert_mail_without_payment_link(mails, outcomes)
        self.assertEqual(errors, [], "no Error Log row for a plain invoice-less approval")

    def test_no_invoice_requested_as_least_privileged_board_member(self):
        board = self.create_test_board_member(self.chapter.name, permissions_level="Admin")
        application = self._stage_and_confirm()
        response, mails, outcomes, errors = self._approve_capturing_mail(
            application, user=board.user, create_invoice=False
        )

        self._assert_no_invoice_claim(response)
        self.assertFalse(response["invoice_failed"])
        self._assert_mail_without_payment_link(mails, outcomes)
        self.assertEqual(errors, [])

    def test_failed_invoice_sends_no_approval_mail_and_is_not_a_clean_approval(self):
        """invoice_failed (#1774) is not "no invoice requested": the approval mail WAITS for the invoice
        (maintainer ruling 2026-11-03, round 2), staff are told, and the response claims no email went out."""
        application = self._stage_and_confirm()
        original = frappe.db.get_single_value("Verenigingen Settings", "company")
        frappe.db.set_single_value("Verenigingen Settings", "company", "No Such Company 1900")
        self.addCleanup(frappe.db.set_single_value, "Verenigingen Settings", "company", original)
        self.expectErrorLog(
            "Membership Invoice Creation Failed",
            "Membership Invoice Security",
            "BTW Tax Exemption Error",
            "Secure Operation Failed",
        )
        response, mails, outcomes, errors = self._approve_capturing_mail(application, create_invoice=True)

        self._assert_no_invoice_claim(response)
        self.assertTrue(response["invoice_failed"], response)
        self.assertIn("NOT be created", response["message"])
        self.assertIn("no approval email", response["message"])
        self.assertNotIn("emailed", response["message"].lower())
        self.assertEqual(mails, [], "no approval mail to the applicant until an invoice exists")
        self.assertEqual(errors, [], "the invoice failure is logged where it happens, not as a mail error")

    def test_invoiced_approval_mail_has_no_payment_link_but_the_response_reports_the_invoice(self):
        """Control: with an invoice the response still says the invoice was sent, while the mail carries no
        payment link (#2486); the member pays from the invoice mail or the portal."""
        application = self._stage_and_confirm()
        response, mails, outcomes, errors = self._approve_capturing_mail(application, create_invoice=True)

        self.assertTrue(response["invoice"], response)
        self.assertFalse(response["invoice_failed"])
        self.assertIn("Invoice sent to applicant", response["message"])
        self.assertEqual(len(mails), 1)
        self._assert_invoiced_mail_has_no_payment_link(mails[0])
        self.assertEqual(errors, [])


class TestRetryApplicationInvoice(TestApprovalWithoutInvoice):
    """#1900 round 3: staff retry of the invoice of an application approved while invoicing was broken.

    The retry creates the invoice through the approval's own helper and only then sends the held approval
    mail, without a payment link (#2486). Driven through the real flow; the one stand-in is how invoicing is broken
    (Verenigingen Settings names a company that does not exist, as test_approval_invoice_period does)."""

    # The parent's tests are not repeated here.
    test_no_invoice_requested_sends_approval_mail_without_payment_link_as_admin = None
    test_no_invoice_requested_as_least_privileged_board_member = None
    test_failed_invoice_sends_no_approval_mail_and_is_not_a_clean_approval = None
    test_invoiced_approval_mail_has_no_payment_link_but_the_response_reports_the_invoice = None
    test_the_approval_hands_its_account_job_to_no_real_queue = None

    def _make_invoicing_fail(self):
        self._company = frappe.db.get_single_value("Verenigingen Settings", "company")
        frappe.db.set_single_value("Verenigingen Settings", "company", "No Such Company 1900")
        self.addCleanup(frappe.db.set_single_value, "Verenigingen Settings", "company", self._company)
        self.expectErrorLog(
            "Membership Invoice Creation Failed",
            "Membership Invoice Security",
            "BTW Tax Exemption Error",
            "Secure Operation Failed",
        )

    def _fix_invoicing(self):
        frappe.db.set_single_value("Verenigingen Settings", "company", self._company)

    def _approved_with_failed_invoice(self, **stage):
        """(application, member) after an approval whose invoice could not be created."""
        application = self._stage_and_confirm(**stage)
        self._make_invoicing_fail()
        response, mails, _outcomes, _errors = self._approve_capturing_mail(application, create_invoice=True)
        self.assertTrue(response["invoice_failed"], response)
        self.assertEqual(mails, [], "control: the failed approval sent no mail")
        return application, response["member"]

    def _retry(self, application, user=None):
        """(response, mails the applicant was sent) of retry_application_invoice."""
        from verenigingen.api.membership_application_review import retry_application_invoice

        mails = []
        real = EmailService._send_email_internal

        def spy(service, *args, **kw):
            result = real(service, *args, **kw)
            mails.append(kw)
            return result

        # Mock justified: spy on the mail boundary; the real service (and template render) still runs
        with patch.object(EmailService, "_send_email_internal", spy):
            with self.as_user(user or self.admin_user.email):
                response = retry_application_invoice(application)
        return response, [m for m in mails if self.email in (m.get("recipients") or [])]

    def _invoices_of(self, member):
        customer = frappe.db.get_value("Member", member, "customer")
        return frappe.get_all("Sales Invoice", {"customer": customer, "docstatus": ["<", 2]}, pluck="name")

    def test_retry_creates_the_invoice_and_sends_the_held_mail_without_a_payment_link(self):
        application, member = self._approved_with_failed_invoice()
        self.assertEqual(self._invoices_of(member), [])
        self._fix_invoicing()

        response, mails = self._retry(application)

        self.assertTrue(response["success"], response)
        self.assertFalse(response["invoice_failed"])
        invoice = response["invoice"]
        self.assertEqual(self._invoices_of(member), [invoice], "exactly one invoice")
        self.assertTrue(response["mail_sent"])
        self.assertEqual(len(mails), 1, "exactly one held approval mail")
        self._assert_invoiced_mail_has_no_payment_link(mails[0])

    def test_retry_that_fails_again_is_loud_and_sends_no_mail(self):
        application, member = self._approved_with_failed_invoice()  # invoicing stays broken

        response, mails = self._retry(application)

        self.assertTrue(response["invoice_failed"], response)
        self.assertFalse(response["mail_sent"])
        self.assertIn("NOT be created", response["message"])
        self.assertEqual(mails, [])
        self.assertEqual(self._invoices_of(member), [])

    def test_second_retry_is_refused_and_creates_nothing_more(self):
        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        _first, first_mails = self._retry(application)
        self.assertEqual(len(first_mails), 1)

        with self.assertRaises(frappe.ValidationError) as refused:
            self._retry(application)

        self.assertIn("no failed invoice to retry", str(refused.exception), "the marker was cleared")
        self.assertEqual(len(self._invoices_of(member)), 1)

    def test_a_pending_application_cannot_be_retried(self):
        application = self._stage_and_confirm()
        with self.assertRaises(frappe.ValidationError) as refused:
            self._retry(application)
        self.assertIn("not been approved", str(refused.exception))

    def test_an_invoiced_approval_cannot_be_retried(self):
        application = self._stage_and_confirm()
        response, _mails, _outcomes, _errors = self._approve_capturing_mail(application, create_invoice=True)
        self.assertTrue(response["invoice"], response)
        with self.assertRaises(frappe.ValidationError) as refused:
            self._retry(application)
        self.assertIn("no failed invoice to retry", str(refused.exception))
        self.assertEqual(len(self._invoices_of(response["member"])), 1)

    def test_the_retry_takes_the_advisory_lock_before_creating_the_invoice(self):
        """Probe of the queries (PROBE LIMIT, stated: it shows the lock is requested before the invoice insert;
        contention between two connections is test_retry_invoice_concurrency's job). GET_LOCK, then a locking
        read of the application, both before the invoice is inserted."""
        from verenigingen.tests.utils.query_counter import count_queries

        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        with count_queries() as counter:
            self._retry(application)
        sql = [q.lower() for q in counter.queries]
        advisory = [i for i, q in enumerate(sql) if "get_lock(" in q]
        locking_read = [
            i for i, q in enumerate(sql) if "`tabmembership application submission`" in q and "for update" in q
        ]
        created = [i for i, q in enumerate(sql) if "insert into `tabsales invoice`" in q]
        self.assertTrue(advisory, "no GET_LOCK")
        self.assertTrue(locking_read, "no locking read of the application")
        self.assertTrue(created, "control: an invoice was inserted")
        self.assertLess(advisory[0], locking_read[0])
        self.assertLess(locking_read[0], created[0], "the state is re-read under lock, before the insert")

    def _board_probe(self, board_user, application):
        """(type, message, message_log delta, Error Log delta, query count) of the retry as a board member."""
        from verenigingen.api.membership_application_review import retry_application_invoice
        from verenigingen.tests.integration.test_application_record_approval import _message_log_without_exc_id
        from verenigingen.tests.utils.query_counter import count_queries

        errors = frappe.db.count("Error Log")
        frappe.clear_messages()
        before = len(frappe.local.message_log)
        kind = message = None
        with self.as_user(board_user):
            # Mock justified: Infrastructure - the RQ push of the refusal's security event
            with patch("frappe.enqueue"), count_queries() as counter:
                try:
                    retry_application_invoice(application)
                except Exception as error:
                    kind, message = type(error), str(error)
        log = _message_log_without_exc_id(list(frappe.local.message_log)[before:])
        queries = len([q for q in counter.queries if "Error Log" not in q])
        return kind, message, log, frappe.db.count("Error Log") - errors, queries

    def test_board_member_of_the_chapter_may_retry(self):
        board = self.create_test_board_member(self.chapter.name, permissions_level="Admin")
        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()

        response, mails = self._retry(application, user=board.user)

        self.assertTrue(response["success"], response)
        self.assertEqual(len(self._invoices_of(member)), 1)
        self.assertEqual(len(mails), 1)

    def test_board_member_retry_creates_the_membership_item_the_approval_never_got_to_make(self):
        """#1930/#2538: the retry creates the invoice as the CALLER, and the first invoice of a membership
        type creates its Item, which a board member cannot. After the retry's own authorisation the invoice
        step runs with permission checks bypassed, as the approver. The Item is removed after the failed
        approval (the approval's own attempt got as far as making it before the invoice insert failed)."""
        board = self.create_test_board_member(self.chapter.name, permissions_level="Admin")
        application, member = self._approved_with_failed_invoice()
        item_code = f"MEM-{self.membership_type.membership_type_name}".upper().replace(" ", "-")
        frappe.delete_doc("Item", item_code, force=True, ignore_permissions=True)
        self.assertFalse(frappe.db.exists("Item", item_code), "precondition: the membership Item is absent")
        self._fix_invoicing()

        response, mails = self._retry(application, user=board.user)

        self.assertTrue(response["success"], response)
        self.assertFalse(response["invoice_failed"], response)
        self.assertTrue(frappe.db.exists("Item", item_code))
        self.assertEqual(len(self._invoices_of(member)), 1)
        self.assertEqual(len(mails), 1)

    def test_a_board_member_of_another_chapter_is_refused_like_an_unknown_application(self):
        other = self.factory.ensure_test_chapter(
            f"Test Other {frappe.generate_hash(length=6)}", {"short_name": "OTH", "country": "Netherlands"}
        )
        stranger = self.create_test_board_member(other.name, permissions_level="Admin")
        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        unknown = f"nonexistent-{frappe.generate_hash(length=8)}"

        self._board_probe(stranger.user, unknown)  # warm the role/permission caches
        foreign_result = self._board_probe(stranger.user, application)
        unknown_result = self._board_probe(stranger.user, unknown)

        self.assertEqual(foreign_result[0], frappe.PermissionError, foreign_result)
        self.assertEqual(foreign_result, unknown_result, "every channel must match")
        self.assertEqual(self._invoices_of(member), [])
        self.assertEqual(frappe.db.get_value(SUBMISSION, application, "status"), "Approved")

    def test_a_basic_seat_cannot_retry(self):
        """Approval needs an Admin-level seat; a Basic seat on the same chapter may not retry either."""
        basic = self.create_test_board_member(self.chapter.name, permissions_level="Basic")
        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        kind, _message, _log, _errors, _queries = self._board_probe(basic.user, application)
        self.assertEqual(kind, frappe.PermissionError)
        self.assertEqual(self._invoices_of(member), [])

    def test_the_retry_list_shows_only_marked_applications_the_caller_may_retry(self):
        from verenigingen.api.membership_application_review import get_approved_applications_without_invoice

        other = self.factory.ensure_test_chapter(
            f"Test Other {frappe.generate_hash(length=6)}", {"short_name": "OTH", "country": "Netherlands"}
        )
        mine = self.create_test_board_member(self.chapter.name, permissions_level="Admin")
        stranger = self.create_test_board_member(other.name, permissions_level="Admin")
        application, member = self._approved_with_failed_invoice()

        def listed(user):
            with self.as_user(user):
                return [row.name for row in get_approved_applications_without_invoice()]

        self.assertIn(application, listed(mine.user))
        self.assertIn(application, listed(self.admin_user.email))
        self.assertNotIn(application, listed(stranger.user), "a caller who cannot retry sees nothing")
        self._fix_invoicing()
        self._retry(application)
        self.assertNotIn(application, listed(mine.user), "an invoiced application leaves the list")

    # -- the marker (#1900 round 4) -------------------------------------------------------------

    def _marker(self, application):
        return frappe.db.get_value(SUBMISSION, application, "invoice_failed_on")

    def test_a_failed_approval_is_marked_and_a_successful_retry_clears_the_marker(self):
        application, _member = self._approved_with_failed_invoice()
        self.assertTrue(self._marker(application), "the failed approval is marked")
        self._fix_invoicing()
        self._retry(application)
        self.assertFalse(self._marker(application), "a successful retry clears the marker")

    def _give_the_applicant_a_user(self):
        """An existing User makes the core's account step link it and COMMIT (the commit under test)."""
        user_doc = frappe.get_doc(
            {"doctype": "User", "email": self.email, "first_name": "Marker", "send_welcome_email": 0}
        ).insert()  # as the suite's Administrator
        self.track_doc("User", user_doc.name)

    def _approve_failing_after_the_core_commit(self, application, user=None, with_user=True):
        """Approve (invoice broken) and fail AFTER the core's own commit, then drop everything uncommitted.

        The core's account step really commits (member_user_account_service links an EXISTING User and
        commits, Pattern 1), so the applicant gets a User first. The later failure stands in for a crash or a
        worker kill: `_build_approval_response` runs after that commit. Then `frappe.db.rollback()` discards
        what a dying request would lose, so the reads that follow see only what was COMMITTED."""
        from verenigingen.api import membership_application_review as review

        if with_user:
            self._give_the_applicant_a_user()
        self._make_invoicing_fail()
        # Mock justified: execution-context fault injection standing in for a crash after the core's commit
        with patch.object(review, "_build_approval_response", side_effect=RuntimeError("crash after commit")):
            with self.assertRaises(RuntimeError):
                self._approve_as(
                    application,
                    user=user,
                    create_invoice=True,
                    membership_type=self.membership_type.name,
                    chapter=self.chapter.name,
                )
        frappe.db.rollback()

    def _assert_committed_approved_and_marked(self, application):
        self.assertEqual(
            frappe.db.get_value(SUBMISSION, application, "status"),
            "Approved",
            "control: the core's commit really persisted the approval, so the crash fell AFTER it",
        )
        self.assertEqual(
            frappe.db.get_value("Member", frappe.db.get_value(SUBMISSION, application, "member"), "user"),
            self.email,
            "control: the account step's own commit is the one that ran",
        )
        self.assertTrue(
            self._marker(application),
            "an Approved application with a failed invoice must carry its retry marker in the DATABASE",
        )

    def test_the_marker_is_committed_with_the_approval_even_if_the_request_dies_after_the_core_commit(self):
        """#2055: the marker used to be written after the core returned, i.e. after the core's mid-operation
        commit, so a failure in between left Approved + failed invoice + NO marker (never in the retry list)."""
        application = self._stage_and_confirm()
        self._approve_failing_after_the_core_commit(application)
        self._assert_committed_approved_and_marked(application)

    def test_the_marker_survives_the_same_crash_for_the_least_privileged_approver(self):
        board = self.create_test_board_member(self.chapter.name, permissions_level="Admin")
        application = self._stage_and_confirm()
        self._approve_failing_after_the_core_commit(application, user=board.user)
        self._assert_committed_approved_and_marked(application)

    def test_without_a_user_the_core_never_commits_so_a_crash_rolls_approval_and_marker_back_together(self):
        """No existing User: the account step QUEUES a job and does not commit, so nothing is persisted
        before the crash. The rollback also discards the test's own uncommitted staging, so the row may be
        gone entirely; what must NOT survive is an Approved application (with or without a marker): approval
        and marker go together or not at all. (A marker written WITH a commit would leave Approved behind.)"""
        application = self._stage_and_confirm()
        self._approve_failing_after_the_core_commit(application, with_user=False)
        self.assertNotEqual(frappe.db.get_value(SUBMISSION, application, "status"), "Approved")
        self.assertFalse(self._marker(application))

    def test_without_a_user_a_failed_invoice_approval_is_marked(self):
        """The no-User branch of the real flow: the marker is set by the same write."""
        application, _member = self._approved_with_failed_invoice()
        self.assertFalse(frappe.db.get_value("User", self.email), "control: the applicant had no User")
        self.assertEqual(frappe.db.get_value(SUBMISSION, application, "status"), "Approved")
        self.assertTrue(self._marker(application))

    def test_a_crash_after_the_core_commit_does_not_mark_an_approval_without_a_requested_invoice(self):
        """Control: the early marker is only for a REQUESTED invoice that failed (create_invoice=False is
        never marked), so the fix cannot be 'always mark'."""
        from verenigingen.api import membership_application_review as review

        application = self._stage_and_confirm()
        self._give_the_applicant_a_user()
        # Mock justified: execution-context fault injection standing in for a crash after the core's commit
        with patch.object(review, "_build_approval_response", side_effect=RuntimeError("crash after commit")):
            with self.assertRaises(RuntimeError):
                self._approve_as(
                    application,
                    create_invoice=False,
                    membership_type=self.membership_type.name,
                    chapter=self.chapter.name,
                )
        frappe.db.rollback()
        self.assertEqual(frappe.db.get_value(SUBMISSION, application, "status"), "Approved")
        self.assertFalse(self._marker(application))

    def test_a_failed_retry_keeps_the_marker(self):
        application, _member = self._approved_with_failed_invoice()  # invoicing stays broken
        self._retry(application)
        self.assertTrue(self._marker(application))

    def test_approvals_that_are_not_failures_are_not_marked(self):
        """create_invoice=False (billed elsewhere) and an invoiced approval: neither is marked."""
        for create_invoice in (False, True):
            self.email = self._fresh_applicant_email()
            application = self._stage_and_confirm()
            self._approve_capturing_mail(application, create_invoice=create_invoice)
            self.assertFalse(self._marker(application), f"create_invoice={create_invoice}")

    def test_an_approval_without_an_invoice_requested_cannot_be_retried(self):
        application = self._stage_and_confirm()
        response, _mails, _outcomes, _errors = self._approve_capturing_mail(application, create_invoice=False)
        before = len(self._invoices_of(response["member"]))
        with self.assertRaises(frappe.ValidationError) as refused:
            self._retry(application)
        self.assertIn("no failed invoice to retry", str(refused.exception))
        self.assertEqual(len(self._invoices_of(response["member"])), before)

    def test_the_list_holds_a_marked_application_only(self):
        from verenigingen.api.membership_application_review import get_approved_applications_without_invoice

        failed, _member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        self.email = self._fresh_applicant_email()
        not_invoiced = self._stage_and_confirm()
        self._approve_capturing_mail(not_invoiced, create_invoice=False)
        with self.as_user(self.admin_user.email):
            names = [row.name for row in get_approved_applications_without_invoice()]
        self.assertIn(failed, names)
        self.assertNotIn(not_invoiced, names, "control: an approved, invoice-less, unmarked application")

    def test_a_member_who_is_no_longer_active_is_refused_and_keeps_the_marker(self):
        """PROBE SHORTCUT, stated: the Member's status is written directly to stand in for a termination
        (Quit); the refusal is what is proven, not that the state is reachable that way."""
        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        frappe.db.set_value("Member", member, "status", "Quit")
        with self.assertRaises(frappe.ValidationError) as refused:
            self._retry(application)
        self.assertIn("Reinstate the member first", str(refused.exception))
        self.assertEqual(self._invoices_of(member), [])
        self.assertTrue(self._marker(application), "the marker is kept: the invoice was never created")
        from verenigingen.api.membership_application_review import get_approved_applications_without_invoice

        with self.as_user(self.admin_user.email):
            self.assertNotIn(application, [r.name for r in get_approved_applications_without_invoice()])

    def test_a_submitted_non_membership_invoice_does_not_count_as_the_membership_invoice(self):
        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        other = self.create_test_sales_invoice(member)  # submitted by the helper; not a membership invoice
        self.assertEqual(
            frappe.db.get_value("Sales Invoice", other.name, ["docstatus", "is_membership_invoice"], as_dict=True),
            {"docstatus": 1, "is_membership_invoice": 0},
            "control: a submitted invoice that is not a membership invoice",
        )
        response, _mails = self._retry(application)
        self.assertNotIn(response["invoice"], (None, other.name), "a membership invoice was created")

    def _approve_with_failing_submit(self, application):
        """Approve with the invoice INSERT succeeding and the SUBMIT failing: a draft membership invoice
        remains. The boundary is the secure-operation wrapper the invoice goes through; the insert still runs."""
        from types import SimpleNamespace

        from verenigingen.services.member.approval import application_payments

        real = application_payments.secure_document_operation

        def fail_submit(*args, **kwargs):
            if kwargs.get("operation") == "submit":
                return SimpleNamespace(
                    success=False, errors=["forced submit failure"], doc_name=None, partial_write=False
                )
            return real(*args, **kwargs)

        self.expectErrorLog("Membership Invoice Creation Failed", "Membership Invoice Security")
        # Mock justified: External Service boundary - the submit step is made to fail, nothing else
        with patch.object(application_payments, "secure_document_operation", fail_submit):
            return self._approve_capturing_mail(application, create_invoice=True)

    def test_a_draft_left_by_a_failed_submit_is_refused_and_no_second_invoice_is_created(self):
        application = self._stage_and_confirm()
        still_submitted_before = frappe.db.count("Error Log", {"method": "Membership Invoice Still Submitted"})
        response, mails, _outcomes, _errors = self._approve_with_failing_submit(application)
        member = response["member"]
        self.assertTrue(response["invoice_failed"], response)
        self.assertEqual(mails, [])
        self.assertTrue(self._marker(application))
        drafts = frappe.get_all(
            "Sales Invoice",
            {"customer": frappe.db.get_value("Member", member, "customer"), "is_membership_invoice": 1, "docstatus": 0},
            pluck="name",
        )
        self.assertEqual(len(drafts), 1, "control: the failed submit left a draft membership invoice")
        self.assertEqual(
            frappe.db.count("Error Log", {"method": "Membership Invoice Still Submitted"}),
            still_submitted_before,
            "a clean failure (nothing written) is not compensated: no cancel was attempted",
        )

        with self.assertRaises(frappe.ValidationError) as refused:
            self._retry(application)

        self.assertIn("draft membership invoice exists", str(refused.exception))
        self.assertEqual(self._invoices_of(member), drafts, "no second invoice")
        self.assertTrue(self._marker(application), "the marker is kept")

    def _approve_with_on_submit_failing_after_the_write(self, application, break_cancel=None):
        """Approve with a REAL submit whose ``on_submit`` raises AFTER the real one ran (#938): ``save()``
        has by then written docstatus=1 and the GL rows, so the invoice is submitted and posted, and the
        submit still reports failure. The fault is injected on the doctype class, below
        ``secure_document_operation`` and every other layer that could swallow it."""
        from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice

        real_on_submit = SalesInvoice.on_submit

        def on_submit_then_fail(doc, *args, **kwargs):
            real_on_submit(doc, *args, **kwargs)
            raise frappe.ValidationError("forced on_submit failure after the ledger posting")

        self.expectErrorLog(
            "Membership Invoice Creation Failed",
            "Membership Invoice Security",
            "Secure Operation Failed",
        )
        # Mock justified: fault injection on the doctype's own hook; the real on_submit still runs first
        with patch.object(SalesInvoice, "on_submit", on_submit_then_fail), self._cancel_broken(break_cancel):
            return self._approve_capturing_mail(application, create_invoice=True)

    def _cancel_broken(self, how):
        """The compensating cancel, made to fail. "after_write": the doctype's ``on_cancel`` raises, below
        every wrapper, AFTER ``save()`` wrote docstatus=2 (#926's shape: cancelled, ledger still live).
        "refused": ``secure_document_operation`` reports a clean cancel refusal and writes nothing."""
        from contextlib import nullcontext
        from types import SimpleNamespace

        from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice

        from verenigingen.services.member.approval import application_payments

        if how == "after_write":

            def on_cancel_fails(doc, *args, **kwargs):
                raise frappe.ValidationError("forced on_cancel failure")

            # Mock justified: fault injection on the doctype's own hook
            return patch.object(SalesInvoice, "on_cancel", on_cancel_fails)
        if how == "refused":
            real = application_payments.secure_document_operation

            def refuse_cancel(*args, **kwargs):
                if kwargs.get("operation") == "cancel":
                    return SimpleNamespace(
                        success=False, errors=["forced cancel refusal"], doc_name=None, partial_write=False
                    )
                return real(*args, **kwargs)

            # Mock justified: External Service boundary - only the cancel step is refused
            return patch.object(application_payments, "secure_document_operation", refuse_cancel)
        return nullcontext()

    def _membership_invoices(self, member):
        return frappe.get_all(
            "Sales Invoice",
            {"customer": frappe.db.get_value("Member", member, "customer"), "is_membership_invoice": 1},
            ["name", "docstatus"],
        )

    def _live_gl_rows(self, invoice):
        return frappe.db.count("GL Entry", {"voucher_no": invoice, "is_cancelled": 0})

    def test_a_submit_that_fails_after_its_write_leaves_no_submitted_invoice_and_the_retry_creates_a_fresh_one(
        self,
    ):
        application = self._stage_and_confirm()
        response, mails, _outcomes, _errors = self._approve_with_on_submit_failing_after_the_write(application)
        member = response["member"]

        self.assertTrue(response["invoice_failed"], response)
        self.assertEqual(mails, [], "the held approval mail is not sent")
        self.assertTrue(self._marker(application), "the #1900 retry marker is set")
        stranded = self._membership_invoices(member)
        self.assertEqual(len(stranded), 1, "the failed submit left its invoice row behind")
        self.assertEqual(
            stranded[0].docstatus, 2, "the invoice is cancelled, not left submitted with a posted ledger"
        )
        self.assertEqual(self._live_gl_rows(stranded[0].name), 0, "no live GL row of the failed invoice")
        self.assertEqual(self._invoices_of(member), [], "no live invoice: the member is un-invoiced")

        response, mails = self._retry(application)

        self.assertTrue(response["success"], response)
        self.assertNotEqual(response["invoice"], stranded[0].name, "a FRESH invoice, not the stranded one")
        self.assertEqual(self._invoices_of(member), [response["invoice"]])
        self.assertEqual(frappe.db.get_value("Sales Invoice", response["invoice"], "docstatus"), 1)
        self.assertEqual(len(mails), 1, "the held mail goes out once, without a payment link")
        self._assert_invoiced_mail_has_no_payment_link(mails[0])
        self.assertFalse(self._marker(application), "success clears the marker")

    def test_a_cancel_that_fails_after_its_write_leaves_a_live_ledger_and_the_retry_refuses(self):
        """F1: on_cancel raises after docstatus=2 was written, so the invoice is cancelled with its GL rows
        still live. A fresh invoice would put a second live ledger beside it, so the retry refuses."""
        application = self._stage_and_confirm()
        before = frappe.db.count("Error Log", {"method": "Membership Invoice Still Submitted"})
        self.expectErrorLog("Membership Invoice Still Submitted", "Secure Operation Failed")
        response, mails, _outcomes, _errors = self._approve_with_on_submit_failing_after_the_write(
            application, break_cancel="after_write"
        )
        member = response["member"]
        self.assertEqual(
            frappe.db.count("Error Log", {"method": "Membership Invoice Still Submitted"}),
            before + 1,
            "a failed cancel is reported even though docstatus reads 2",
        )
        self.assertTrue(response["invoice_failed"], response)
        stranded = self._membership_invoices(member)
        self.assertEqual([r.docstatus for r in stranded], [2], "control: cancelled by the failed cancel")
        self.assertGreater(self._live_gl_rows(stranded[0].name), 0, "control: the ledger is still live")

        with self.assertRaises(frappe.ValidationError) as refused:
            self._retry(application)
        _response, mails = self._retry_mails_after_refusal(application)

        self.assertIn(stranded[0].name, str(refused.exception))
        self.assertIn("live ledger", str(refused.exception))
        self.assertEqual(self._membership_invoices(member), stranded, "no second invoice")
        self.assertEqual(mails, [], "no mail")
        self.assertTrue(self._marker(application), "the marker is kept")

    def test_a_cleanly_refused_cancel_leaves_a_submitted_invoice_that_the_retry_reuses(self):
        """F2, accepted behaviour: the cancel was refused and wrote nothing, so the invoice is submitted with
        its on_submit fully run (here the fault fired after it). It is a valid invoice, indistinguishable from
        a normal one, so the retry mails it. Residual risk: an invoice half-posted by a partial on_submit
        would be mailed too. The Error Log row is what tells staff."""
        application = self._stage_and_confirm()
        before = frappe.db.count("Error Log", {"method": "Membership Invoice Still Submitted"})
        self.expectErrorLog("Membership Invoice Still Submitted", "Secure Operation Failed")
        response, _mails, _outcomes, _errors = self._approve_with_on_submit_failing_after_the_write(
            application, break_cancel="refused"
        )
        member = response["member"]
        self.assertEqual(
            frappe.db.count("Error Log", {"method": "Membership Invoice Still Submitted"}), before + 1
        )
        stranded = self._membership_invoices(member)
        self.assertEqual([r.docstatus for r in stranded], [1])

        response, mails = self._retry(application)

        self.assertEqual(response["invoice"], stranded[0].name, "the retry reuses it")
        self.assertEqual(len(mails), 1)
        self.assertFalse(self._marker(application))

    def _retry_mails_after_refusal(self, application):
        """The mails a refused retry sent (none expected): the same spy as _retry, around a refusing call."""
        mails = []
        real = EmailService._send_email_internal

        def spy(service, *args, **kw):
            mails.append(kw)
            return real(service, *args, **kw)

        # Mock justified: spy on the mail boundary
        with patch.object(EmailService, "_send_email_internal", spy):
            try:
                self._retry(application)
            except frappe.ValidationError:
                pass  # the refusal is asserted by the caller; only the mails matter here
        return None, [m for m in mails if self.email in (m.get("recipients") or [])]

    def test_control_a_submit_that_succeeds_stays_submitted_and_posted(self):
        application = self._stage_and_confirm()
        response, mails, _outcomes, _errors = self._approve_capturing_mail(application, create_invoice=True)

        self.assertFalse(response["invoice_failed"], response)
        rows = self._membership_invoices(response["member"])
        self.assertEqual([(r.name, r.docstatus) for r in rows], [(response["invoice"], 1)])
        self.assertGreater(self._live_gl_rows(response["invoice"]), 0, "control: a posted ledger")
        self.assertFalse(self._marker(application))

    def test_a_submitted_invoice_created_another_way_is_mailed_not_duplicated(self):
        """PROBE SHORTCUT, stated: the 'other route' (scheduler or manual) is stood in for by calling the
        approval's own invoice helper directly. The held mail must carry THAT invoice's link, and nothing new
        is created."""
        from verenigingen.services.member.approval.membership_creation_service import MembershipCreationService

        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        doc = frappe.get_doc("Member", member)
        membership = frappe.get_doc("Membership", doc.current_membership_plan)
        existing = MembershipCreationService()._create_membership_invoice(
            doc, membership, frappe.get_doc("Membership Type", membership.membership_type)
        )
        self.assertEqual(existing.docstatus, 1, "control: a submitted membership invoice")

        response, mails = self._retry(application)

        self.assertEqual(response["invoice"], existing.name)
        self.assertEqual(self._invoices_of(member), [existing.name], "nothing new was created")
        self.assertEqual(len(mails), 1)
        self._assert_invoiced_mail_has_no_payment_link(mails[0])
        self.assertFalse(self._marker(application))

    def test_a_failed_mail_keeps_the_marker_and_the_next_retry_resends_without_a_new_invoice(self):
        from verenigingen.utils.operation_result import OperationResult

        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        self.expectErrorLog("Approval Email Failed")
        # Mock justified: External Service - SMTP delivery fails
        with patch.object(EmailService, "_send_email_internal", return_value=OperationResult.fail("smtp down")):
            response, _mails = self._retry(application)
        self.assertTrue(response["invoice"])
        self.assertFalse(response["mail_sent"])
        self.assertTrue(self._marker(application), "no mail went out, so the marker stays")

        second, mails = self._retry(application)

        self.assertEqual(second["invoice"], response["invoice"])
        self.assertEqual(self._invoices_of(member), [response["invoice"]], "no second invoice")
        self.assertEqual(len(mails), 1)
        self.assertTrue(second["mail_sent"])
        self.assertFalse(self._marker(application))

    def _rejoin_with_failed_invoice(self):
        """(earlier membership, application, member): a member approved once without an invoice, terminated
        through the real termination service, then re-applying and approved again with invoicing broken.
        PROBE SHORTCUT, stated: only the first Membership's commitment_end_date is backdated so a past-dated
        termination can run (as test_approval_invoice_period does)."""
        from verenigingen.tests.support.termination_request import execute_real_termination

        self.expectErrorLog("Chapter Membership Error")
        first = self._stage_and_confirm()
        first_response, _m, _o, _e = self._approve_capturing_mail(first, create_invoice=False)
        member = first_response["member"]
        earlier_plan = frappe.db.get_value("Member", member, "current_membership_plan")
        frappe.db.set_value("Membership", earlier_plan, "commitment_end_date", add_days(today(), -60))
        execute_real_termination(self, member, add_days(today(), -30))
        self.assertEqual(frappe.db.get_value("Member", member, "status"), "Quit")

        second = self._stage_and_confirm()
        self._make_invoicing_fail()
        response, _mails, _outcomes, _errors = self._approve_capturing_mail(second, create_invoice=True)
        self.assertTrue(response["invoice_failed"], response)
        self.assertEqual(response["member"], member, "the rejoiner is the same Member")
        self.assertNotEqual(frappe.db.get_value("Member", member, "current_membership_plan"), earlier_plan)
        self._fix_invoicing()
        return earlier_plan, second, member

    def _earlier_membership_invoice(self, member, earlier_plan, submitted):
        """An invoice of the EARLIER membership that survives on the shared Customer, as a paid one would
        (the termination cancels or deletes unpaid ones). PROBE SHORTCUT, stated: it is made with the
        approval's own invoice helper against the old Membership and a coverage start a year back; with
        submitted=False the submit step is made to fail, which leaves a draft."""
        from types import SimpleNamespace

        from verenigingen.services.member.approval import application_payments
        from verenigingen.services.member.approval.membership_creation_service import MembershipCreationService

        doc = frappe.get_doc("Member", member)
        membership = frappe.get_doc("Membership", earlier_plan)
        membership_type = frappe.get_doc("Membership Type", membership.membership_type)
        real = application_payments.secure_document_operation

        def fail_submit(*args, **kwargs):
            if kwargs.get("operation") == "submit":
                return SimpleNamespace(
                    success=False, errors=["forced submit failure"], doc_name=None, partial_write=False
                )
            return real(*args, **kwargs)

        service = MembershipCreationService()
        start = add_days(today(), -400)
        if submitted:
            invoice = service._create_membership_invoice(doc, membership, membership_type, period_start=start)
            self.assertTrue(invoice and invoice.docstatus == 1, "control: a submitted earlier invoice")
            return invoice.name
        self.expectErrorLog("Membership Invoice Creation Failed", "Membership Invoice Security")
        # Mock justified: External Service boundary - only the submit step is made to fail
        with patch.object(application_payments, "secure_document_operation", fail_submit):
            service._create_membership_invoice(doc, membership, membership_type, period_start=start)
        drafts = frappe.get_all(
            "Sales Invoice",
            {"customer": doc.customer, "membership": earlier_plan, "docstatus": 0},
            pluck="name",
        )
        self.assertEqual(len(drafts), 1, "control: a draft earlier invoice")
        return drafts[0]

    def test_a_submitted_invoice_of_an_earlier_membership_does_not_stand_in_for_this_one(self):
        """A rejoiner keeps the Customer and its old (often paid) membership invoices. The retry must bill the
        NEW membership and mail the NEW invoice's link, not mail the old one and leave the member unbilled."""
        earlier_plan, application, member = self._rejoin_with_failed_invoice()
        old_invoice = self._earlier_membership_invoice(member, earlier_plan, submitted=True)

        response, mails = self._retry(application)

        new_invoice = response["invoice"]
        self.assertTrue(new_invoice)
        self.assertNotEqual(new_invoice, old_invoice)
        self.assertEqual(
            frappe.db.get_value("Sales Invoice", new_invoice, "membership"),
            frappe.db.get_value("Member", member, "current_membership_plan"),
        )
        self.assertEqual(len(mails), 1)
        self._assert_invoiced_mail_has_no_payment_link(mails[0])
        self.assertNotIn(old_invoice, mails[0]["content"])
        # The rejoiner was mailed at the first approval, so this mail may be in the recipient's cooldown and
        # skipped: the marker must then stay. Either way it matches whether the mail went out.
        self.assertEqual(bool(self._marker(application)), not response["mail_sent"])

    def test_a_draft_invoice_of_an_earlier_membership_does_not_block_this_retry(self):
        earlier_plan, application, member = self._rejoin_with_failed_invoice()
        old_draft = self._earlier_membership_invoice(member, earlier_plan, submitted=False)

        response, mails = self._retry(application)

        self.assertTrue(response["invoice"])
        self.assertNotEqual(response["invoice"], old_draft)
        self.assertEqual(frappe.db.get_value("Sales Invoice", old_draft, "docstatus"), 0, "the old draft is untouched")
        self.assertEqual(len(mails), 1)

    def _unlinked_membership_invoice(self, member, coverage_start):
        """A submitted membership invoice on the member's Customer with NO membership link, as some other
        writer might leave one. PROBE SHORTCUT, stated: it is made with the approval's own helper and then the
        `membership` link is blanked and the coverage start set directly, to ask the lookup's fallback."""
        from verenigingen.services.member.approval.membership_creation_service import MembershipCreationService

        doc = frappe.get_doc("Member", member)
        membership = frappe.get_doc("Membership", doc.current_membership_plan)
        invoice = MembershipCreationService()._create_membership_invoice(
            doc, membership, frappe.get_doc("Membership Type", membership.membership_type)
        )
        frappe.db.set_value(
            "Sales Invoice",
            invoice.name,
            {"membership": None, "custom_coverage_start_date": coverage_start},
            update_modified=False,
        )
        return invoice.name, membership

    def test_an_unlinked_invoice_covering_this_membership_is_mailed_not_duplicated(self):
        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        plan = frappe.db.get_value("Member", member, "current_membership_plan")
        start = frappe.db.get_value("Membership", plan, "start_date")
        unlinked, _membership = self._unlinked_membership_invoice(member, start)
        self.assertFalse(frappe.db.get_value("Sales Invoice", unlinked, "membership"), "control: no link")

        response, mails = self._retry(application)

        self.assertEqual(response["invoice"], unlinked)
        self.assertEqual(self._invoices_of(member), [unlinked], "nothing new was created")
        self.assertEqual(len(mails), 1)
        self._assert_invoiced_mail_has_no_payment_link(mails[0])

    def test_an_invoice_linked_to_this_membership_is_found_whatever_its_coverage_start(self):
        """The link is the key; coverage is only the fallback for an unlinked invoice. A linked invoice whose
        coverage begins before the membership start is still this membership's, and is mailed, not duplicated."""
        from verenigingen.services.member.approval.membership_creation_service import MembershipCreationService

        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        doc = frappe.get_doc("Member", member)
        membership = frappe.get_doc("Membership", doc.current_membership_plan)
        linked = MembershipCreationService()._create_membership_invoice(
            doc,
            membership,
            frappe.get_doc("Membership Type", membership.membership_type),
            period_start=add_days(membership.start_date, -5),
        )
        self.assertEqual(frappe.db.get_value("Sales Invoice", linked.name, "membership"), membership.name)

        response, mails = self._retry(application)

        self.assertEqual(response["invoice"], linked.name)
        self.assertEqual(self._invoices_of(member), [linked.name])
        self.assertEqual(len(mails), 1)

    def test_an_unlinked_invoice_from_before_this_membership_is_ignored(self):
        """Control for the fallback: an unlinked invoice whose coverage starts BEFORE the membership start
        belongs to something earlier. It must not be mailed, and a new invoice is created."""
        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        plan = frappe.db.get_value("Member", member, "current_membership_plan")
        start = frappe.db.get_value("Membership", plan, "start_date")
        unlinked, _membership = self._unlinked_membership_invoice(member, add_days(start, -400))

        response, mails = self._retry(application)

        self.assertTrue(response["invoice"])
        self.assertNotEqual(response["invoice"], unlinked)
        self.assertEqual(len(mails), 1)
        self._assert_invoiced_mail_has_no_payment_link(mails[0])
        self.assertNotIn(unlinked, mails[0]["content"])

    def test_a_skipped_mail_is_not_a_sent_mail_and_keeps_the_marker(self):
        """The mail service answers success with skipped=True when emails are off (or the notification is
        disabled, in cooldown, opted out). The held mail was NOT sent, so the marker stays and the response says why."""
        from verenigingen.tests.fixtures.singleton_backup import singleton_snapshot

        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        # The master switch is a scalar field, which singleton_backup restores (so do the
        # notification_types rows, since #2091).
        with singleton_snapshot("Verenigingen Email Configuration"):
            frappe.db.set_single_value("Verenigingen Email Configuration", "master_email_enabled", 0)
            response, mails = self._retry(application)
            self.assertEqual(mails, [], "control: nothing was sent while emails are off")

        self.assertFalse(response["mail_sent"])
        self.assertIn("skipped", response["message"].lower())
        self.assertTrue(response["invoice"], "the invoice itself was created")
        self.assertTrue(self._marker(application), "nothing was sent, so the marker stays")
        second, mails = self._retry(application)  # notification enabled again
        self.assertTrue(second["mail_sent"])
        self.assertEqual(second["invoice"], response["invoice"], "the resend creates no new invoice")
        self.assertEqual(len(mails), 1)
        self.assertFalse(self._marker(application))

    def test_a_late_retry_covers_the_period_approval_would_have(self):
        """The first invoice discharges the running period from the membership's start, not from the day of
        the retry; otherwise the schedule's next invoice would overlap it. The schedule's next_invoice_date is
        the one the REAL approval wrote (approval + period). PROBE SHORTCUT, stated: the membership start and
        that date, and the stored period, are moved back by the same ONE MONTH (the fixture's frequency is Monthly), standing in for a
        retry made a period after approval."""
        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        plan = frappe.db.get_value("Member", member, "current_membership_plan")
        schedule = frappe.db.get_value("Membership Dues Schedule", {"member": member, "is_template": 0}, "name")
        written = frappe.db.get_value("Membership Dues Schedule", schedule, "next_invoice_date")
        start = add_months(frappe.db.get_value("Membership", plan, "start_date"), -1)
        frappe.db.set_value("Membership", plan, "start_date", start)
        frappe.db.set_value("Membership Dues Schedule", schedule, "next_invoice_date", add_months(written, -1))
        moved = {"period_start": str(start), "period_end": str(add_days(add_months(written, -1), -1))}
        self._restore_first_invoice(application, **moved)

        response, _mails = self._retry(application)

        invoice = frappe.get_doc("Sales Invoice", response["invoice"])
        self.assertEqual(getdate(invoice.custom_coverage_start_date), getdate(start))
        self.assertEqual(
            add_days(getdate(invoice.custom_coverage_end_date), 1),
            getdate(add_months(written, -1)),
            "the next period starts the day after this one ends: no overlap, no gap",
        )

    # -- #4904: the membership of the application ended, the member is still Active ------------

    def _end_own_membership(self, member, how):
        """The name of the membership that the approval made, after it ended."""
        from verenigingen.verenigingen.doctype.membership import membership as controller

        own = frappe.db.get_value("Member", member, "current_membership_plan")
        if how == "button":
            frappe.get_doc("Membership", own).cancel()
        elif how == "endpoint":
            controller.cancel_membership(own)
        else:
            # PROBE SHORTCUT: time passes; the real expiry step runs.
            frappe.db.set_value("Membership", own, "renewal_date", add_days(today(), -1))
            controller._process_membership_status(own, getdate(today()))
        self.assertIn(frappe.db.get_value("Membership", own, "status"), ("Cancelled", "Expired"))
        self.assertEqual(frappe.db.get_value("Member", member, "status"), "Active", "precondition")
        return own

    def _track_above_its_type(self, membership):
        """The drain takes a higher priority first. Cancelling a Membership saves its dues schedule, which is
        refused when the Membership Type (priority 1) is already gone; the Membership then stays behind."""
        self.factory.track_document("Membership", membership, priority=5)

    def _later_membership(self, member):
        """A membership of another type: 90 a year, where the application was for 25 a month."""
        later_type = self.factory.ensure_membership_type(
            f"Later Type {frappe.generate_hash(length=6)}", {"amount": 90.00, "billing_period": "Annual"}
        )
        frappe.flags.allow_multiple_memberships = True  # what "Create Anyway" sets
        try:
            membership = frappe.get_doc(
                {
                    "doctype": "Membership",
                    "member": member,
                    "membership_type": later_type.name,
                    "start_date": add_days(today(), 40),
                }
            ).insert()
            self._track_above_its_type(membership.name)
            membership.submit()
        finally:
            frappe.flags.allow_multiple_memberships = False
        return membership.name

    def _assert_retry_bills(self, application, member, own, amount=25.0, start=None):
        """One invoice, for the first month of `own`, of `amount` euro, and one mail."""
        start = getdate(start or frappe.db.get_value("Membership", own, "start_date"))
        response, mails = self._retry(application)
        self.assertEqual(self._invoices_of(member), [response["invoice"]])
        invoice = frappe.get_doc("Sales Invoice", response["invoice"])
        self.assertEqual(
            (invoice.docstatus, invoice.membership, invoice.net_total or invoice.total), (1, own, amount)
        )
        self.assertEqual(
            (getdate(invoice.custom_coverage_start_date), getdate(invoice.custom_coverage_end_date)),
            (start, getdate(add_days(add_months(start, 1), -1))),
        )
        self.assertEqual((len(mails), self._marker(application)), (1, None))

    def test_a_membership_that_ended_is_not_invoiced(self):
        for how in ("button", "button before #4855", "endpoint", "expired"):
            with self.subTest(how=how):
                self.email = self._fresh_applicant_email()
                application, member = self._approved_with_failed_invoice()
                own = self._end_own_membership(member, how.split()[0])
                if "before" in how:  # PROBE SHORTCUT: the button then left the status at Active
                    frappe.db.set_value("Membership", own, "status", "Active")
                self._fix_invoicing()
                self._assert_retry_refused(application, member, own, "has ended")

    def test_a_membership_that_ends_later_is_still_invoiced(self):
        from verenigingen.verenigingen.doctype.membership.membership import cancel_membership

        application, member = self._approved_with_failed_invoice()
        own = frappe.db.get_value("Member", member, "current_membership_plan")
        frappe.db.set_value("Membership", own, "commitment_end_date", add_days(today(), -1))
        cancel_membership(own, cancellation_type="End of Period")
        self.assertEqual(frappe.db.get_value("Membership", own, "status"), "Active", "precondition")
        self._fix_invoicing()
        self._assert_retry_bills(application, member, own)

    def _leave(self, member):
        """PROBE SHORTCUT: only the minimum period is moved back; the real termination runs."""
        from verenigingen.tests.support.termination_request import execute_real_termination

        self.expectErrorLog("Chapter Membership Error")
        own = frappe.db.get_value("Member", member, "current_membership_plan")
        frappe.db.set_value("Membership", own, "commitment_end_date", add_days(today(), -1))
        execute_real_termination(self, member, today())
        self.assertEqual(frappe.db.get_value("Member", member, "status"), "Quit", "precondition")
        self.assertEqual(frappe.db.get_value("Membership", own, "status"), "Cancelled", "precondition")
        return own

    def _come_back(self, member):
        """The invoice of a new application, really approved."""
        response, _m, _o, _e = self._approve_capturing_mail(self._stage_and_confirm(), create_invoice=True)
        self.assertEqual((response["member"], response["invoice_failed"]), (member, False), "precondition")
        self.assertEqual(frappe.db.get_value("Member", member, "status"), "Active", "precondition")
        return response["invoice"]

    def _retry_with_failing_mail(self, application):
        from verenigingen.utils.operation_result import OperationResult

        self.expectErrorLog("Approval Email Failed")
        failed = OperationResult.fail("smtp down")
        # Mock justified: External Service - SMTP delivery fails
        with patch.object(EmailService, "_send_email_internal", return_value=failed):
            response, _mails = self._retry(application)
        self.assertTrue(response["invoice"] and self._marker(application), "precondition")
        return response["invoice"]

    def test_who_left_is_not_invoiced_for_the_old_membership(self):
        """Coming back gives a new membership with its own first invoice; the old one is not billed next to it."""
        for mail_failed in (False, True):
            for comes_back in (False, True):
                with self.subTest(mail_failed=mail_failed, comes_back=comes_back):
                    self.email = self._fresh_applicant_email()
                    application, member = self._approved_with_failed_invoice()
                    self._fix_invoicing()
                    first = self._retry_with_failing_mail(application) if mail_failed else None
                    own = self._leave(member)
                    if first:
                        self.assertEqual(frappe.db.get_value("Sales Invoice", first, "docstatus"), 2)
                    invoices = [self._come_back(member)] if comes_back else []

                    with self.assertRaises(frappe.ValidationError) as refused:
                        self._retry(application)

                    reason = (own, "has ended") if comes_back else ("Quit",)
                    for part in reason:
                        self.assertIn(part, str(refused.exception))
                    self.assertEqual(self._invoices_of(member), invoices)
                    self.assertTrue(self._marker(application))

    def test_an_invoice_that_a_termination_cancelled_is_not_made_again(self):
        """Also when the membership itself did not end, as after a termination that could not cancel it."""
        from verenigingen.services.termination.termination_integration import cancel_outstanding_invoices_safe

        for by_termination in (True, False):
            with self.subTest(by_termination=by_termination):
                self.email = self._fresh_applicant_email()
                application, member = self._approved_with_failed_invoice()
                self._fix_invoicing()
                first = self._retry_with_failing_mail(application)
                own = frappe.db.get_value("Member", member, "current_membership_plan")
                if by_termination:
                    customer = frappe.db.get_value("Member", member, "customer")
                    result = cancel_outstanding_invoices_safe(customer, "Test", member)
                    self.assertEqual(result["invoices_cancelled"], 1, result)
                    self._assert_retry_refused(application, member, first, "when the member left")
                else:  # CONTROL: staff cancelled it by hand
                    frappe.get_doc("Sales Invoice", first).cancel()
                    self._assert_retry_bills(application, member, own)

    def test_the_retry_locks_the_memberships_before_the_member(self):
        """As a termination does: a plain read misses one that was just committed, another order deadlocks."""
        application, _member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        locked, real = [], frappe.db.get_values

        def spy(doctype, *args, **kwargs):
            if kwargs.get("for_update") and doctype in (SUBMISSION, "Membership", "Member"):
                locked.append(doctype)
            return real(doctype, *args, **kwargs)

        # Mock justified: call-through that only records which rows are read under lock.
        with patch.object(frappe.db, "get_values", spy):
            self._retry(application)
        self.assertEqual(locked[:3], [SUBMISSION, "Membership", "Member"])

    def _stored(self, application):
        return frappe.parse_json(frappe.db.get_value(SUBMISSION, application, "first_invoice"))

    def _restore_first_invoice(self, application, **changes):
        stored = {**self._stored(application), **changes}
        frappe.db.set_value(SUBMISSION, application, "first_invoice", frappe.as_json(stored))

    def test_the_approval_stores_what_it_was_to_invoice(self):
        application, member = self._approved_with_failed_invoice()
        own = frappe.db.get_value("Member", member, "current_membership_plan")
        expected = {
            "membership": own,
            "membership_type": self.membership_type.name,
            "amount": 25.0,
            "frequency": "Monthly",
            "period_start": today(),
            "period_end": str(add_days(add_months(today(), 1), -1)),
        }
        self.assertEqual(self._stored(application), expected)

    def test_a_rate_of_zero_is_not_replaced_by_the_present_fee(self):
        """PROBE SHORTCUT: the rate of the new schedule is set to 0 just before the invoice step."""
        from verenigingen.services.member.approval.membership_creation_service import MembershipCreationService

        real = MembershipCreationService._apply_fixed_date_anchor

        def after_a_rate_of_zero(service, member_doc, membership, membership_type):
            frappe.db.set_value("Membership Dues Schedule", {"membership": membership.name}, "dues_rate", 0)
            return real(service, member_doc, membership, membership_type)

        # Mock justified: call-through that only sets the rate; the real approval runs.
        with patch.object(MembershipCreationService, "_apply_fixed_date_anchor", after_a_rate_of_zero):
            application, member = self._approved_with_failed_invoice()
        own = frappe.db.get_value("Member", member, "current_membership_plan")
        self.assertEqual(self._stored(application)["amount"], 0)
        frappe.db.set_value("Member", member, "dues_rate", 25)
        self._fix_invoicing()
        self._assert_retry_bills(application, member, own, amount=0.0)

    def test_the_approval_that_reused_a_membership_is_retried_for_that_one(self):
        """PROBE SHORTCUT: both memberships are made just before the approval looks for one, and dated back;
        the newer one, which the approval passed over, was cancelled."""
        from verenigingen.services.member.approval.membership_creation_service import MembershipCreationService

        real = MembershipCreationService._get_or_create_membership
        made = []

        def with_older_ones(service, member_doc, membership_type, start_date, is_csv_import):
            for days, status in ((-5, "Cancelled"), (-10, "Active")):
                name = service._create_new_membership(
                    member_doc, membership_type, add_days(today(), -1), is_csv_import
                ).name
                values = {"creation": add_days(now_datetime(), days), "status": status}
                frappe.db.set_value("Membership", name, values, update_modified=False)
                made.append(name)
            return real(service, member_doc, membership_type, start_date, is_csv_import)

        # Mock justified: call-through that only makes the earlier memberships; the real choice runs.
        with patch.object(MembershipCreationService, "_get_or_create_membership", with_older_ones):
            application, member = self._approved_with_failed_invoice()
        reused = made[1]
        self.assertEqual(frappe.db.get_value("Member", member, "current_membership_plan"), reused)
        self._fix_invoicing()
        self._assert_retry_bills(application, member, reused, start=today())

    def test_nobody_writes_the_stored_invoice_through_the_api(self):
        from frappe.client import insert, set_value

        application, _member = self._approved_with_failed_invoice()
        before = self._stored(application)
        for user in (self.admin_user.email, "Administrator"):
            with self.subTest(user=user), self.as_user(user):
                with self.assertRaises(frappe.PermissionError):
                    set_value(SUBMISSION, application, "first_invoice", '{"amount": 1}')
                copied = frappe.copy_doc(frappe.get_doc(SUBMISSION, application), ignore_no_copy=False)
                with self.assertRaises(frappe.PermissionError):
                    insert({**copied.as_dict(), "first_invoice": '{"amount": 1}'})
        self.assertEqual(self._stored(application), before)
        doc = frappe.get_doc(SUBMISSION, application)
        doc.review_notes = "control: another field"
        doc.save()

    def test_a_later_membership_is_not_invoiced_by_the_retry(self):
        for how in (None, "button", "expired"):
            with self.subTest(how=how):
                self.email = self._fresh_applicant_email()
                application, member = self._approved_with_failed_invoice()
                own = frappe.db.get_value("Member", member, "current_membership_plan")
                if how:
                    self._end_own_membership(member, how)
                later = self._later_membership(member)
                self.assertEqual(
                    frappe.db.get_value("Member", member, "current_membership_plan"), later, "precondition"
                )
                get_member_history_update_service().refresh_fee_change_history(member)  # now says 90 a year
                self._fix_invoicing()
                if how:
                    self._assert_retry_refused(application, member, own, "has ended")
                else:
                    self._assert_retry_bills(application, member, own)

    def test_only_the_mail_failed_and_then_the_membership_ended(self):
        for later in (False, True):
            with self.subTest(later=later):
                self.email = self._fresh_applicant_email()
                application, member = self._approved_with_failed_invoice()
                self._fix_invoicing()
                first = self._retry_with_failing_mail(application)
                own = self._end_own_membership(member, "expired")
                if later:
                    self._later_membership(member)

                with self.assertRaises(frappe.ValidationError) as refused:
                    self._retry(application)

                for part in (own, "No approval email is sent", first):
                    self.assertIn(part, str(refused.exception))
                self.assertEqual(self._invoices_of(member), [first], "it stays, and there is no second one")
                self.assertTrue(self._marker(application))

    def _amend(self, name, submit=True):
        amended = frappe.copy_doc(frappe.get_doc("Membership", name))
        amended.update({"amended_from": name, "docstatus": 0, "status": "Active", "cancellation_date": None})
        amended.insert()
        self._track_above_its_type(amended.name)
        if submit:
            amended.submit()
        return amended.name

    def _assert_retry_refused(self, application, member, *parts):
        with self.assertRaises(frappe.ValidationError) as refused:
            self._retry(application)
        for part in (*parts, "No invoice is created", "make a Sales Invoice by hand"):
            self.assertIn(part, str(refused.exception))
        self.assertEqual(self._invoices_of(member), [])
        self.assertTrue(self._marker(application))

    def test_a_membership_that_was_amended_or_changed_type_is_refused(self):
        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        own = frappe.db.get_value("Member", member, "current_membership_plan")
        other = self.factory.ensure_membership_type(f"Other Type {frappe.generate_hash(length=6)}").name
        frappe.db.set_value("Membership", own, "membership_type", other)
        self._assert_retry_refused(application, member, own, "type")
        frappe.db.set_value("Membership", own, "membership_type", self.membership_type.name)
        amended = self._amend(self._end_own_membership(member, "button"))
        self._assert_retry_refused(application, member, own, amended, "was replaced")
        self._end_own_membership(member, "button")
        self._assert_retry_refused(application, member, amended, "has ended")

    def test_a_draft_replacement_does_not_keep_the_membership_alive(self):
        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        own = self._end_own_membership(member, "button")
        self._amend(own, submit=False)
        self._assert_retry_refused(application, member, f"membership {own}, ", "has ended")

    def test_an_application_from_before_the_stored_invoice_is_refused(self):
        application, member = self._approved_with_failed_invoice()
        self._fix_invoicing()
        frappe.db.set_value(SUBMISSION, application, "first_invoice", None)
        self._assert_retry_refused(application, member, "was not stored")

    def test_an_invoice_from_before_the_amendment_is_mailed_not_duplicated(self):
        """PROBE SHORTCUT: the marker is written back, as if that invoice's mail had failed."""
        application, member = self._approved_with_failed_invoice()
        marker = self._marker(application)
        self._fix_invoicing()
        first, _mails = self._retry(application)
        own = frappe.db.get_value("Member", member, "current_membership_plan")
        frappe.db.set_value("Membership", own, {"docstatus": 2, "status": "Cancelled"})
        self._amend(own)
        frappe.db.set_value(SUBMISSION, application, "invoice_failed_on", marker)

        second, mails = self._retry(application)

        self.assertEqual((second["invoice"], len(mails)), (first["invoice"], 1))
        self.assertEqual(self._invoices_of(member), [first["invoice"]])

    def test_a_membership_that_is_gone_or_of_someone_else_is_refused_beside_another_one(self):
        """PROBE SHORTCUT: the row is taken away, because nothing deletes a submitted membership."""
        for gone in (True, False):
            with self.subTest(gone=gone):
                self.email = self._fresh_applicant_email()
                application, member = self._approved_with_failed_invoice()
                self._fix_invoicing()
                own = self._end_own_membership(member, "endpoint")
                self._later_membership(member)  # starts in 40 days
                if gone:
                    frappe.db.delete("Membership", {"name": own})
                else:
                    other = self.create_test_member(first_name="Other", email=self._fresh_applicant_email())
                    frappe.db.set_value("Membership", own, "member", other.name)
                self._assert_retry_refused(application, member, own, "no longer exists")
