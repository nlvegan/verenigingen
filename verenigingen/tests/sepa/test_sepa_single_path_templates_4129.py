"""#4129: the SEPA/payment single-send path named Email Templates that exist nowhere.

`SEPAMandateNotificationManager` sends through `send_sepa_email(template=<key>)`, which looked
the key up as an Email Template DOCUMENT. None of the six keys has one, so every single-path
send returned TEMPLATE_NOT_FOUND, queued nothing, and the callers dropped the result: no mail,
no log. (The #2989 suite stubbed `send_sepa_email` itself, so it never reached template
resolution.)

Only `frappe.sendmail` is replaced, by the harness's own per-test capture: these tests drive
the real notifier (or the real lifecycle / retry entry point) and read the captured call
addressed to the member (the call that writes the Email Queue row).

Probe shortcuts, stated per the brief:
- the refusal test injects the fault "no default outgoing Email Account" by patching
  `EmailService._has_active_email_account`;
- the Failed-retry mail is driven by persisting a SEPA Payment Retry with status Failed
  directly (the Failed state is written by a worker flow that is not exercised here).
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from verenigingen.services.communication.email_service import EmailService
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.sepa_test_factory import SEPATestDataFactory
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.tests.utils.reminder_mail_state import ensure_outgoing_email_account
from verenigingen.verenigingen_payments.services.sepa_mandate_lifecycle_service import (
    SEPAMandateLifecycleService,
)
from verenigingen.utils.notification_suppression import suppress_all_notifications
from verenigingen.verenigingen_payments.utils.payment_retry import PaymentRetryManager
from verenigingen.verenigingen_payments.utils.sepa_notifications import SEPAMandateNotificationManager


def _mails_to_4129(testcase, recipient, subject_part):
    """Bodies EnhancedTestCase captured at `frappe.sendmail` for `recipient` with `subject_part`.

    `frappe.sendmail` is the call that writes the Email Queue row; the harness replaces it
    per test (a real queue row cannot be read back here), so a captured call is a queued mail.
    """
    return [
        mail["message"]
        for mail in testcase.captured_emails
        if mail["method"] == "frappe.sendmail"
        and recipient in (mail["recipients"] or [])
        and subject_part in (mail["subject"] or "")
    ]


def _error_log_count_4129(title, needle):
    return frappe.db.count("Error Log", {"method": title, "error": ["like", f"%{needle}%"]})


class TestSepaSinglePathTemplates4129(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        ensure_outgoing_email_account(self)
        self.member = self.create_test_member()
        self.mandate = self.create_test_sepa_mandate(member=self.member.name, status="Active")
        self.manager = SEPAMandateNotificationManager()

    def _new_body_4129(self, subject_part, action):
        """Run `action`; return the body of the ONE mail with `subject_part` it queued.

        Counted as a delta: creating the fixture mandate already mails the member once.
        """
        before = len(_mails_to_4129(self, self.member.email, subject_part))
        action()
        bodies = _mails_to_4129(self, self.member.email, subject_part)
        self.assertEqual(len(bodies) - before, 1, f"expected one new '{subject_part}' mail")
        return bodies[-1]

    def test_cancellation_through_the_lifecycle_service_reaches_the_email_queue(self):
        service = SEPAMandateLifecycleService()
        body = self._new_body_4129(
            "Mandate Cancelled",
            lambda: self.assertTrue(service.process_mandate_cancellation(self.mandate, "Member request")["success"]),
        )
        self.assertIn(self.mandate.mandate_id, body)
        self.assertIn("has been cancelled", body)
        self.assertIn("Member request", body)

    def test_mandate_created_reaches_the_email_queue(self):
        body = self._new_body_4129(
            "Mandate Activated", lambda: self.manager.send_mandate_created_notification(self.mandate)
        )
        self.assertIn(self.mandate.mandate_id, body)

    def test_inserting_an_active_mandate_mails_the_member_once_4257(self):
        # after_insert sends "mandate created"; Frappe also runs on_update on insert, where a
        # new doc reads as a status change None -> Active and used to send it a second time.
        member = self.create_test_member()
        self.create_test_sepa_mandate(member=member.name, status="Active")
        self.assertEqual(len(_mails_to_4129(self, member.email, "Mandate Activated")), 1)

    def test_inserting_a_cancelled_mandate_sends_no_cancelled_mail_4259(self):
        # Ruling 2026-12-16 (#4259): a mandate that never existed was never cancelled.
        member = self.create_test_member()
        self.create_test_sepa_mandate(member=member.name, status="Cancelled")
        self.assertEqual(len(_mails_to_4129(self, member.email, "Mandate Cancelled")), 0)

    def test_control_cancelling_an_active_mandate_still_mails_once_4259(self):
        def cancel():
            self.mandate.status = "Cancelled"
            self.mandate.cancellation_reason = "Member request"
            self.mandate.save()

        self._new_body_4129("Mandate Cancelled", cancel)

    def test_control_reactivating_a_suspended_mandate_still_mails_once_4257(self):
        self.mandate.status = "Suspended"
        self.mandate.save()

        def reactivate():
            self.mandate.status = "Active"
            self.mandate.save()

        self._new_body_4129("Mandate Activated", reactivate)

    def test_mandate_expiring_reaches_the_email_queue(self):
        self.mandate.expiry_date = add_days(today(), 10)
        body = self._new_body_4129(
            "Expiring Soon", lambda: self.manager.send_mandate_expiring_notification(self.mandate, 10)
        )
        self.assertIn(self.mandate.mandate_id, body)
        self.assertIn("10", body)

    def _retry_record_4129(self, status):
        sepa = SEPATestDataFactory(seed=frappe.generate_hash(length=4).__hash__() & 0xFFFF, use_faker=True)
        customer = self.member.customer
        if not customer:
            customer = sepa.create_test_customer(customer_name=f"Cust {self.member.full_name}").name
            self.member.db_set("customer", customer)
            frappe.db.set_value("Customer", customer, "member", self.member.name)
        invoice = sepa.create_test_sales_invoice(
            customer=customer,
            member=self.member.name,
            grand_total=25.0,
            status="Unpaid",
            company=get_eur_test_company(),
            submit=True,
        )
        doc = frappe.new_doc("SEPA Payment Retry")
        doc.update(
            {
                "invoice": invoice.name,
                "member": self.member.name,
                "original_amount": 25.0,
                "retry_count": 1,
                "status": status,
                "next_retry_date": add_days(today(), 3),
                "last_failure_reason": "Insufficient funds",
            }
        )
        doc.insert()
        return doc, invoice

    def test_payment_retry_scheduled_reaches_the_email_queue(self):
        _doc, invoice = self._retry_record_4129("Pending")

        def schedule():
            with patch("frappe.enqueue", return_value=None):
                PaymentRetryManager().schedule_retry(invoice.name, reason_code="AM04")

        body = self._new_body_4129("Payment Retry Scheduled", schedule)
        self.assertIn(invoice.name, body)

    def test_payment_retry_failed_reaches_the_email_queue(self):
        doc, invoice = self._retry_record_4129("Failed")
        body = self._new_body_4129(
            "Payment Failed", lambda: self.manager.send_payment_retry_notification(doc)
        )
        self.assertIn(invoice.name, body)

    def test_payment_success_reaches_the_email_queue(self):
        _doc, _invoice = self._retry_record_4129("Pending")
        customer = frappe.db.get_value("Member", self.member.name, "customer")
        pe = frappe._dict(
            name="ACC-PAY-4129",
            party_type="Customer",
            party=customer,
            paid_amount=25.0,
            paid_to_account_currency="EUR",
            posting_date=today(),
            mode_of_payment="SEPA Direct Debit",
        )
        body = self._new_body_4129(
            "Payment Received", lambda: self.manager.send_payment_success_notification(pe)
        )
        self.assertIn("ACC-PAY-4129", body)

    def test_a_refused_send_leaves_an_error_log_row(self):
        title = "SEPA: mandate-cancelled notification failed"
        before = _error_log_count_4129(title, self.mandate.mandate_id)
        self.expectErrorLog(title)
        with patch.object(EmailService, "_has_active_email_account", return_value=False):
            self.manager.send_mandate_cancelled_notification(self.mandate, "Member request")
        self.assertEqual(len(_mails_to_4129(self, self.member.email, "Mandate Cancelled")), 0)
        self.assertEqual(_error_log_count_4129(title, self.mandate.mandate_id), before + 1)

    def test_control_a_successful_send_writes_no_error_log_row(self):
        title = "SEPA: mandate-cancelled notification failed"
        before = _error_log_count_4129(title, self.mandate.mandate_id)
        self.manager.send_mandate_cancelled_notification(self.mandate, "Member request")
        self.assertEqual(len(_mails_to_4129(self, self.member.email, "Mandate Cancelled")), 1)
        self.assertEqual(_error_log_count_4129(title, self.mandate.mandate_id), before)

    # --- review round: daily expiry scan, suppression, template details -----------------

    def test_daily_expiry_scan_mails_a_mandate_once_not_every_day(self):
        """Red before: the scan deduped on a Communication nothing writes, so a second run
        (the next day's scheduler) mailed the member again."""
        frappe.db.set_value("SEPA Mandate", self.mandate.name, "expiry_date", add_days(today(), 12))
        for _run in range(2):
            self.manager.check_and_send_expiry_notifications()
        self.assertEqual(len(_mails_to_4129(self, self.member.email, "Expiring Soon")), 1)

    def test_control_expiry_scan_still_mails_a_mandate_outside_the_dedup_window(self):
        """Control: the marker only blocks within 7 days, and only for the marked mandate."""
        frappe.db.set_value("SEPA Mandate", self.mandate.name, "expiry_date", add_days(today(), 12))
        self.manager.check_and_send_expiry_notifications()
        marker = frappe.db.get_value(
            "Comment",
            {"reference_doctype": "SEPA Mandate", "reference_name": self.mandate.name, "comment_type": "Info"},
            "name",
        )
        self.assertTrue(marker, "premise: the first send left a marker")
        frappe.db.set_value("Comment", marker, "creation", add_days(today(), -8), update_modified=False)
        self.manager.check_and_send_expiry_notifications()
        self.assertEqual(len(_mails_to_4129(self, self.member.email, "Expiring Soon")), 2)

    def _assert_suppressed_4129(self):
        title = "SEPA: mandate-cancelled notification failed"
        before = _error_log_count_4129(title, self.mandate.mandate_id)
        self.manager.send_mandate_cancelled_notification(self.mandate, "Member request")
        self.assertEqual(len(_mails_to_4129(self, self.member.email, "Mandate Cancelled")), 0)
        self.assertEqual(_error_log_count_4129(title, self.mandate.mandate_id), before)

    def test_a_send_during_an_import_is_suppressed_without_an_error(self):
        flag = frappe.flags.in_import
        self.addCleanup(setattr, frappe.flags, "in_import", flag)
        frappe.flags.in_import = True
        self._assert_suppressed_4129()

    def test_a_send_under_suppress_all_notifications_is_suppressed_without_an_error(self):
        with suppress_all_notifications():
            self._assert_suppressed_4129()

    def test_payment_success_hides_an_empty_payment_method(self):
        self._retry_record_4129("Pending")
        pe = frappe._dict(
            name="ACC-PAY-4129B",
            party_type="Customer",
            party=self.member.customer,
            paid_amount=25.0,
            paid_to_account_currency="EUR",
            posting_date=today(),
            mode_of_payment=None,
        )
        body = self._new_body_4129("Payment Received", lambda: self.manager.send_payment_success_notification(pe))
        self.assertNotIn("Payment Method", body)

    def test_retry_scheduled_shows_the_configured_limit_not_a_literal_3(self):
        limit = 7
        _doc, invoice = self._retry_record_4129("Pending")

        def schedule():
            config = {**PaymentRetryManager().get_retry_config(), "max_retries": limit}
            with patch("frappe.enqueue", return_value=None), patch.object(
                PaymentRetryManager, "get_retry_config", return_value=config
            ):
                PaymentRetryManager().schedule_retry(invoice.name, reason_code="AM04")

        body = self._new_body_4129("Payment Retry Scheduled", schedule)
        self.assertIn(f"of {limit}", body)
        self.assertNotIn("of 3", body)
        self.assertNotIn("solid: #", body)
