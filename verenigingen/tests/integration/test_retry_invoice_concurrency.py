# -*- coding: utf-8 -*-
"""
#1900 B1: two staff retrying the same failed approval invoice AT THE SAME TIME must create ONE invoice and
send ONE mail, and the loser must be refused.

A real two-connection test: each worker thread has its own ``frappe.init`` + connection (Frappe's session
is thread-local). T1 stops inside the invoice creation, holding the retry lock, until T2 asks for that lock.
Events fix the order, not the clock. T1 frees the lock just BEFORE its request commits, so what T2 may read
then is fixed as well: its snapshot is from before T1's commit, or T2 only reads after that commit.

The data has to be COMMITTED for the workers' connections to see it, so the fixture commits inside
``_create_*`` / ``_cleanup_*`` helpers (the sanctioned shape for a fixture commit) and removes what it
committed afterwards. PROBE SHORTCUT, stated: invoicing is broken for the approval by pointing Verenigingen
Settings at a company that does not exist, as test_approval_invoice_period does.

BENCH NOTE: the committed approval enqueues the applicant's account creation. On this bench the RQ workers
then pick it up and may create a User after teardown; CI has no workers, so nothing of the kind happens there.
"""

import threading
from unittest.mock import patch

import frappe

from verenigingen.api.membership_application_review import approve_application, retry_application_invoice
from verenigingen.services.communication.email_service import EmailService
from verenigingen.services.member.approval import application_payments
from verenigingen.tests.integration.test_application_record_approval import ApprovalCase
from verenigingen.tests.setup import ensure_member_test_masters
from verenigingen.tests.utils.ledger_rows import purge_ledger_rows
from verenigingen.tests.utils.reminder_mail_state import ensure_outgoing_email_account
from verenigingen.utils import db_advisory_lock

# Only reached when the retry lock is gone: T2 then never asks for it, and has this long to do its damage.
HOLD_SECONDS = 3.0


class TestConcurrentInvoiceRetry(ApprovalCase):
    def setUp(self):
        super().setUp()
        ensure_member_test_masters()
        self.site = frappe.local.site
        self.committed_members = []

    def tearDown(self):
        self._cleanup_committed_rows()
        super().tearDown()

    def _create_committed_failed_approval(self):
        """(application, member) approved with a failed invoice, invoicing fixed again, all committed."""
        application = self._stage_and_confirm()
        original = frappe.db.get_single_value("Verenigingen Settings", "company")
        frappe.db.set_single_value("Verenigingen Settings", "company", "No Such Company 1900")
        self.expectErrorLog(
            "Membership Invoice Creation Failed",
            "Membership Invoice Security",
            "BTW Tax Exemption Error",
            "Secure Operation Failed",
        )
        try:
            response = self._approve_as(
                application,
                membership_type=self.membership_type.name,
                chapter=self.chapter.name,
                create_invoice=True,
            )
        finally:
            frappe.db.set_single_value("Verenigingen Settings", "company", original)
        self.assertTrue(response["invoice_failed"], response)
        self.committed_members.append(response["member"])
        frappe.db.commit()
        return application, response["member"]

    def _cleanup_committed_rows(self):
        """Remove the Sales Invoices the workers committed (cancelled first), then the Member."""
        for member in self.committed_members:
            customer = frappe.db.get_value("Member", member, "customer")
            for name in frappe.get_all("Sales Invoice", {"customer": customer}, pluck="name") if customer else []:
                try:
                    doc = frappe.get_doc("Sales Invoice", name)
                    if doc.docstatus == 1:
                        doc.cancel()
                    frappe.delete_doc("Sales Invoice", name, force=True)
                    purge_ledger_rows("Sales Invoice", name)  # delete_doc leaves GL / Payment Ledger rows
                except Exception as error:  # swallow-ok: best-effort teardown of a committed fixture
                    print(f"cleanup of {name} failed: {error}")
            try:
                if frappe.db.exists("Member", member):
                    frappe.delete_doc("Member", member, force=True)
            except Exception as error:  # swallow-ok: best-effort teardown of a committed fixture
                print(f"cleanup of {member} failed: {error}")
        frappe.db.commit()

    def _race_two_retries(self, send, second_reads_after_commit=False):
        """Two staff retry the same failed approval at once; ``send`` stands in for the mail boundary.
        T2's snapshot is from before T1's commit, unless ``second_reads_after_commit``.

        Returns (application, invoices, mails, outcomes): the submitted invoices of the applicant, every mail
        the boundary was asked to send, and each worker's return value or exception.
        """
        application, member = self._create_committed_failed_approval()
        customer = frappe.db.get_value("Member", member, "customer")
        admin = self.admin_user.email
        site = self.site
        mails, outcomes, held = [], {}, []
        first_holds, second_at_lock, first_done = threading.Event(), threading.Event(), threading.Event()
        real_secure = application_payments.secure_document_operation
        real_get_lock = db_advisory_lock.get_lock

        def _create_after_midop_commit(*args, **kwargs):
            if threading.current_thread().name == "T1" and not held:
                held.append(True)
                # PROBE SHORTCUT, stated: the services commit mid-operation (see approve_application's
                # docstring), which releases any row lock T1 took. A commit here stands in for that, so
                # only an advisory lock (GET_LOCK, which a commit does not release) still holds T2 back.
                frappe.db.commit()
                first_holds.set()
                second_at_lock.wait(HOLD_SECONDS)  # T1 holds the retry lock while T2 arrives
            return real_secure(*args, **kwargs)

        def _get_lock_in_order(lock_name, *args, **kwargs):
            second = threading.current_thread().name == "T2" and lock_name.startswith("retry_application_invoice:")
            if second:
                second_at_lock.set()
            acquired = real_get_lock(lock_name, *args, **kwargs)
            if second and second_reads_after_commit:
                first_done.wait(60)
            return acquired

        def spy_send(service, *args, **kwargs):
            mails.append(kwargs)
            return send(service, *args, **kwargs)

        def _create_first():
            try:
                self._create_retry_in_own_connection(site, admin, application, outcomes, "first")
            finally:
                first_holds.set()
                first_done.set()

        def _create_second():
            first_holds.wait(60)
            self._create_retry_in_own_connection(
                site, admin, application, outcomes, "second", open_snapshot=not second_reads_after_commit
            )

        # Mock justified: spy on the mail boundary; and waits (plus a commit) at the secure-operation wrapper the
        # invoice insert goes through and at the lock request, which both still run the real operation
        with (
            patch.object(EmailService, "_send_email_internal", spy_send),
            patch.object(application_payments, "secure_document_operation", _create_after_midop_commit),
            patch.object(db_advisory_lock, "get_lock", _get_lock_in_order),
        ):
            threads = [
                threading.Thread(target=_create_first, name="T1"),
                threading.Thread(target=_create_second, name="T2"),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=90)

        frappe.db.rollback()  # end this connection's old snapshot before reading what the workers committed
        invoices = frappe.get_all("Sales Invoice", {"customer": customer, "docstatus": 1}, pluck="name")
        return application, invoices, mails, outcomes

    @staticmethod
    def _create_retry_in_own_connection(site, user, application, outcomes, name, open_snapshot=False):
        """One staff request: its own connection, so its own transaction and snapshot. Named `_create_*`
        because the commit here is the sanctioned fixture-commit shape (a worker committing its own request)."""
        frappe.init(site=site, force=True)
        frappe.connect()
        frappe.set_user(user)
        try:
            if open_snapshot:  # the first plain read of a transaction fixes what all its plain reads see
                frappe.db.get_value("Membership Application Submission", application, "status")
            outcomes[name] = retry_application_invoice(application)
            frappe.db.commit()
        except Exception as error:
            frappe.db.rollback()
            outcomes[name] = error
        finally:
            frappe.destroy()

    def _approval_mails_sent(self):
        """What reached frappe.sendmail for the applicant; a mail that failed before that is not in it."""
        return self.get_sent_emails(to=self.email, subject_contains="Application Approved", method="frappe.sendmail")

    def test_two_retries_at_once_create_one_invoice_and_one_mail(self):
        # Without an account the first mail is not sent, and the second retry may rightly try it again.
        ensure_outgoing_email_account(self)
        _application, invoices, mails, outcomes = self._race_two_retries(EmailService._send_email_internal)
        applicant_mails = [m for m in mails if m.get("recipients") and self.email in m["recipients"]]
        self.assertEqual(len(invoices), 1, f"exactly one invoice. outcomes: {outcomes}")
        self.assertEqual(len(applicant_mails), 1, f"exactly one mail. outcomes: {outcomes}")
        self.assertTrue(outcomes["first"]["mail_sent"], f"control: the winner's mail was sent: {outcomes}")
        self.assertEqual(len(self._approval_mails_sent()), 1, "the applicant gets the mail once")
        self.assertIsInstance(outcomes["second"], frappe.ValidationError, f"the loser is refused: {outcomes}")
        self.assertIn("There is no failed invoice to retry", str(outcomes["second"]), outcomes)
        self.assertTrue(outcomes["first"]["invoice"], outcomes)

    def test_a_second_retry_that_reads_after_the_first_sends_the_mail_that_failed(self):
        """The lock is free just before the first request commits. When the first mail failed and the second
        retry only reads after that commit, it is a normal later retry: same invoice, and the mail goes out."""
        ensure_outgoing_email_account(self)
        real_send = EmailService._send_email_internal

        def first_send_fails(service, *args, **kwargs):
            if threading.current_thread().name == "T1":
                raise frappe.OutgoingEmailError("mail is down (#2090)")
            return real_send(service, *args, **kwargs)

        self.expectErrorLog("Approval Email Failed", "mail is down")
        application, invoices, _mails, outcomes = self._race_two_retries(
            first_send_fails, second_reads_after_commit=True
        )

        self.assertEqual(len(invoices), 1, f"the member was billed twice. outcomes: {outcomes}")
        self.assertFalse(outcomes["first"]["mail_sent"], outcomes)
        self.assertIsInstance(outcomes["second"], dict, f"the later retry was refused: {outcomes}")
        self.assertTrue(outcomes["second"]["mail_sent"], outcomes)
        self.assertEqual(outcomes["second"]["invoice"], outcomes["first"]["invoice"], outcomes)
        self.assertEqual(len(self._approval_mails_sent()), 1, "the applicant gets the mail once")
        self.assertIsNone(
            frappe.db.get_value("Membership Application Submission", application, "invoice_failed_on")
        )

    def test_two_retries_while_the_mail_fails_still_create_one_invoice(self):
        """#2090: the marker is cleared only once the mail went out, so when the mail fails the loser gets past
        the marker check. It must still see the winner's committed invoice and be refused, not create a second."""

        def failing_send(service, *args, **kwargs):
            raise frappe.OutgoingEmailError("mail is down (#2090)")

        self.expectErrorLog("Approval Email Failed", "mail is down")
        application, invoices, mails, outcomes = self._race_two_retries(failing_send)

        self.assertEqual(len(invoices), 1, f"the member was billed twice. outcomes: {outcomes}")
        self.assertTrue(mails, "control: the mail boundary was reached, so the mail really failed")
        self.assertFalse(outcomes["first"]["mail_sent"], outcomes)
        self.assertIsInstance(outcomes["second"], frappe.ValidationError, f"the loser is refused: {outcomes}")
        # The deliberate refusal, not a DoesNotExistError from loading an invoice outside this snapshot
        # (also a ValidationError, also naming the invoice).
        self.assertIn("was created a moment ago", str(outcomes["second"]), outcomes)
        self.assertIn(outcomes["first"]["invoice"], str(outcomes["second"]), "the refusal names the invoice")

        # Accept side, across connections: a retry STARTED after the winner committed is not refused. It
        # reuses the invoice (so an always-refuse guard fails here), and still creates nothing new.
        self.expectErrorLog("Approval Email Failed", "No active email account", "Email Account")
        later = threading.Thread(
            target=self._create_retry_in_own_connection,
            args=(self.site, self.admin_user.email, application, outcomes, "later"),
            name="T3",
        )
        later.start()
        later.join(timeout=90)
        frappe.db.rollback()
        self.assertIsInstance(outcomes["later"], dict, f"a later retry was refused: {outcomes}")
        self.assertEqual(outcomes["later"]["invoice"], outcomes["first"]["invoice"], outcomes)
        customer = frappe.db.get_value("Sales Invoice", outcomes["first"]["invoice"], "customer")
        self.assertEqual(
            len(frappe.get_all("Sales Invoice", {"customer": customer, "docstatus": 1}, pluck="name")), 1
        )
