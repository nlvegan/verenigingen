"""#4804: mail routes that went round EmailService's checks for invalid and unsubscribed addresses.

The SEPA validation alert, the overdue expense reminder, and a key handed to a Frappe Notification: one invalid
address lost the mail for everybody, an unsubscribe spelled with other capitals was ignored, and the caller was
told that all went well.

Real sends and real Email Queue rows, never committed; the addresses are in the reserved ``.test`` TLD.
"""

from unittest.mock import patch

import frappe
from frappe.email.doctype.email_queue.email_queue import EmailQueue
from frappe.utils import add_days, today
from rq.timeouts import JobTimeoutException

from verenigingen.services.communication.email_configuration_service import get_email_configuration_service
from verenigingen.services.communication.email_service import INVALID_ADDRESS_LOG_TITLE, get_email_service
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.sepa_test_factory import SEPATestDataFactory
from verenigingen.tests.support.sepa_test_configuration import apply_sepa_test_configuration
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.notification_state import own_notification_keys, queued_mail_count
from verenigingen.tests.utils.reminder_mail_state import configure_notification_key, ensure_outgoing_email_account
from verenigingen.utils.expense_notifications import send_overdue_reminders
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import BatchValidationSummary, SEPAXMLAdapter

KEY = "payment_reminder_urgent"
SEPA_KEY = "sepa_batch_warning"
SEPA_LOG_TITLE = "SEPA validation alert failed"
EXPENSE_LOG_TITLE = "Expense reminder not mailed"
CONFIG = "Verenigingen Email Configuration"


class _MailRoutes4804(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self._cooldowns_4804 = []
        self.addCleanup(self._clear_cooldowns_4804)
        ensure_outgoing_email_account(self)
        # Without an account on the site (CI) the cleanup of the line above commits: discard this test's rows first.
        self.addCleanup(frappe.db.rollback)
        own_notification_keys(self, KEY, SEPA_KEY)
        self.valid = self._address_4804()
        self.other = self._address_4804()
        self.invalid = f"no-at-sign-4804-{frappe.generate_hash(length=10)}"

    def _address_4804(self):
        address = f"name.4804.{frappe.generate_hash(length=10).lower()}@routes-4804.test"
        self._cooldowns_4804.append(address)
        return address

    def _clear_cooldowns_4804(self):
        for address in self._cooldowns_4804:
            for key in (KEY, SEPA_KEY):
                get_email_configuration_service().clear_cooldown(key, address)

    def _opted_out_4804(self):
        """An address that unsubscribed, spelled the way the mail route has it: not as it is stored."""
        stored = self._address_4804()
        frappe.get_doc({"doctype": "Email Unsubscribe", "email": stored, "global_unsubscribe": 1}).insert()
        return stored.replace("name", "Name").replace("routes", "Routes")

    def _queue_rows_4804(self, address):
        parents = frappe.get_all("Email Queue Recipient", filters={"recipient": address}, pluck="parent")
        return [frappe.get_doc("Email Queue", name) for name in parents]

    def _error_rows_4804(self, title, text):
        return frappe.db.count("Error Log", {"method": title, "error": ["like", f"%{text}%"]})


class TestSepaValidationAlertRoute4804(_MailRoutes4804):
    def _alert_4804(self, *recipients, batch="DDB-4804"):
        frappe.db.set_single_value(
            "Verenigingen Settings", "stuck_schedule_notification_emails", ", ".join(recipients)
        )
        summary = BatchValidationSummary(total_invoices=1)
        summary.add_skipped("SINV-4804", "no mandate")
        SEPAXMLAdapter()._send_validation_alert(batch, summary)

    def test_valid_recipient_is_mailed_next_to_an_invalid_one(self):
        self.expectErrorLog(INVALID_ADDRESS_LOG_TITLE)
        self._alert_4804(self.valid, self.invalid)
        self.assertEqual(queued_mail_count(self.valid), 1)
        self.assertEqual(self._error_rows_4804(INVALID_ADDRESS_LOG_TITLE, self.invalid), 1)

    def test_unsubscribe_in_other_capitals_is_honoured(self):
        opted_out = self._opted_out_4804()
        self._alert_4804(self.valid, opted_out)
        self.assertEqual(queued_mail_count(self.valid), 1)
        self.assertEqual(queued_mail_count(opted_out), 0)

    def test_alert_that_reaches_nobody_is_logged(self):
        self.expectErrorLog(INVALID_ADDRESS_LOG_TITLE)
        self.expectErrorLog(SEPA_LOG_TITLE)
        for case, recipient in (("invalid", self.invalid), ("unsubscribed", self._opted_out_4804())):
            with self.subTest(case):
                with self.assertErrorLog(SEPA_LOG_TITLE):
                    self._alert_4804(recipient, batch=f"DDB-4804-{case}")
                self.assertEqual(self._error_rows_4804(SEPA_LOG_TITLE, f"DDB-4804-{case}: nobody was mailed"), 1)

    def test_every_batch_is_reported_although_the_key_has_a_cooldown(self):
        """The alert never had a cooldown; the key's own must not start to hold back the next batch."""
        configure_notification_key(SEPA_KEY, enabled=1, cooldown_minutes=30)
        self._alert_4804(self.valid, batch="DDB-4804-1")
        self._alert_4804(self.valid, batch="DDB-4804-2")
        self.assertEqual(queued_mail_count(self.valid), 2)
        self.assertTrue(
            get_email_configuration_service().check_cooldown(SEPA_KEY, self.valid),
            "nor use up the slot of the key's other mails",
        )

    def test_mail_is_sent_right_after_the_commit(self):
        self._alert_4804(self.valid)
        (row,) = self._queue_rows_4804(self.valid)
        (send,) = [
            callback
            for callback in frappe.db.after_commit._functions
            if getattr(callback, "__func__", None) is EmailQueue.send and callback.__self__.name == row.name
        ]
        frappe.flags.testing_email = True
        self.addCleanup(frappe.flags.pop, "testing_email", None)
        # Mock justified: the SMTP server, and the commits around the send, which would keep this test's rows.
        with (
            patch("frappe.email.doctype.email_account.email_account.EmailAccount.get_smtp_server") as server,
            patch.object(frappe.db, "commit"),
        ):
            server.return_value.session.has_extn.return_value = False
            send()
        smtp = server.return_value.session.sendmail
        self.assertEqual([call.kwargs["to_addrs"] for call in smtp.call_args_list], [self.valid])
        self.assertEqual(frappe.db.get_value("Email Queue", row.name, "status"), "Sent")
        self.assertIn("SEPA Batch DDB-4804: Validation Issues", row.message)
        self.assertEqual((row.reference_doctype, row.reference_name), (None, None))

    def test_a_personal_opt_out_does_not_stop_the_alert_but_an_unsubscribe_does(self):
        """Money the bank is not asked for: staff must hear of it. A global Email Unsubscribe still counts."""
        frappe.db.set_single_value(CONFIG, "respect_user_preferences", 1)
        self.create_test_user(self.valid)
        frappe.db.set_value("User", self.valid, "unsubscribed", 1)
        unsubscribed = self._opted_out_4804()
        self._alert_4804(self.valid, unsubscribed)
        self.assertEqual([queued_mail_count(a) for a in (self.valid, unsubscribed)], [1, 0])
        other_mail = get_email_service().send_simple_email(self.valid, "s", "<p>b</p>", notification_key=SEPA_KEY)
        self.assertTrue(other_mail.skip_reason, "control: other mail keeps to the opt-out")

    def test_job_timeout_reaches_the_job(self):
        # Mock justified: RQ raises it from a signal handler, anywhere in the send.
        with patch.object(frappe, "sendmail", side_effect=JobTimeoutException("4804")):
            with self.assertRaises(JobTimeoutException):
                self._alert_4804(self.valid)

    def test_lookup_before_the_send_passes_lock_errors_and_timeouts_on(self):
        """Read as "nobody configured" or "no account", they would let the submit go on."""
        lookups = (
            (frappe.db, "get_single_value", SEPAXMLAdapter()._get_financial_admin_emails),
            (frappe, "get_all", get_email_service()._has_active_email_account),
        )
        for owner, query, lookup in lookups:
            for error in (frappe.QueryDeadlockError, frappe.QueryTimeoutError, JobTimeoutException):
                # Mock justified: fails the one query of the lookup.
                with self.subTest(query, error=error.__name__), patch.object(owner, query, side_effect=error("4804")):
                    with self.assertRaises(error):
                        lookup()


class TestLockErrorDuringTheAlertOfASubmit4804(_MailRoutes4804):
    """A lock error while the alert is queued must fail the submit: the server has undone the batch's writes."""

    def setUp(self):
        apply_sepa_test_configuration()  # commits, so before anything of this test is written
        super().setUp()
        frappe.db.set_single_value("Verenigingen Settings", "stuck_schedule_notification_emails", self.valid)
        self.batch = SEPATestDataFactory(seed=480401, use_faker=True).create_test_direct_debit_batch(
            invoice_count=2
        )
        # Probe shortcut: a raw write of an IBAN the generator refuses, so that the second row is left out.
        left_out, bad_iban = self.batch.invoices[1], "NL00BANK0000000000"
        frappe.db.set_value("Direct Debit Batch Invoice", left_out.name, "iban", bad_iban)
        frappe.db.set_value("SEPA Mandate", {"mandate_id": left_out.mandate_reference}, "iban", bad_iban)

    def _state_4804(self):
        name = self.batch.name
        fields = ["docstatus", "status", "sepa_file", "sepa_file_generated", "sepa_message_id", "entry_count"]
        return {
            "batch": frappe.db.get_value("Direct Debit Batch", name, [*fields, "total_amount", "batch_log"]),
            "rows": frappe.get_all(
                "Direct Debit Batch Invoice",
                filters={"parent": name},
                fields=["name", "docstatus", "status", "result_code"],
                order_by="idx",
            ),
            "files": frappe.db.count("File", {"attached_to_name": name}),
            "uploads": frappe.db.count("SEPA Batch Upload Log", {"batch_name": name}),
        }

    def test_submit_fails_and_nothing_of_the_batch_is_changed(self):
        self.expectErrorLog("SEPA XML Adapter - Transaction Build Error")
        self.expectErrorLog("SEPA validation alert failed")
        before = self._state_4804()
        for code, error in ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError)):
            with self.subTest(code):
                frappe.db.savepoint("before_submit_4804")  # stands in for the start of the transaction
                fault = driver_fault(
                    code,
                    match="INTO `tabEmail Queue`",
                    write_only=True,
                    rollback_sql="ROLLBACK TO SAVEPOINT before_submit_4804",
                )
                raised = None
                with fault as fired:
                    try:
                        frappe.get_doc("Direct Debit Batch", self.batch.name).submit()
                    except error as e:
                        raised = e
                self.assertTrue(fired, "the fault never fired")
                if raised and code == 1205:  # undoes one statement only; the caller of a failed submit the rest
                    frappe.db.rollback(save_point="before_submit_4804")
                self.assertEqual(self._state_4804(), before)
                self.assertIsNotNone(raised, "the submit reported success")

    def test_submit_passes_a_job_timeout_on_as_itself(self):
        self.expectErrorLog("SEPA XML Adapter - Transaction Build Error")
        # Mock justified: RQ raises it from a signal handler, anywhere in the send.
        with patch.object(frappe, "sendmail", side_effect=JobTimeoutException("4804")):
            with self.assertRaises(JobTimeoutException):
                frappe.get_doc("Direct Debit Batch", self.batch.name).submit()

    def test_control_without_a_lock_error_the_submit_succeeds(self):
        self.expectErrorLog("SEPA XML Adapter - Transaction Build Error")
        batch = frappe.get_doc("Direct Debit Batch", self.batch.name)
        batch.submit()
        state = self._state_4804()
        self.assertEqual(state["batch"][:2], (1, "Generated"))
        self.assertEqual([row.status for row in state["rows"]], ["Pending", "Failed"])
        self.assertEqual(queued_mail_count(self.valid), 1)


class TestOverdueExpenseReminderRoute4804(_MailRoutes4804):
    def setUp(self):
        super().setUp()
        # Only this test's claims may be overdue: the result counts all of them. Rolled back.
        frappe.db.set_value("Expense Claim", {"approval_status": "Draft"}, "approval_status", "Rejected")

    def _claim_4804(self, approver):
        frappe.get_doc(
            {
                "doctype": "Expense Claim",
                "name": f"HR-EXP-4804-{frappe.generate_hash(length=8)}",
                "approval_status": "Draft",
                "posting_date": add_days(today(), -30),
                "expense_approver": approver,
                "employee_name": "Claimant 4804",
                "total_claimed_amount": 12,
            }
        ).db_insert()

    def test_control_everybody_is_mailed(self):
        self._claim_4804(self.valid)
        self._claim_4804(self.valid)
        self._claim_4804(None)
        result = send_overdue_reminders()
        self.assertEqual(queued_mail_count(self.valid), 1)
        self.assertTrue(result["success"])
        self.assertEqual(
            (result["claims_found"], result["approvers_notified"], result["unassigned"], result["not_notified"]),
            (3, 1, 1, []),
        )
        self.assertEqual(result["message"], "Sent 1 reminder(s) covering 2 overdue expense claim(s)")

    def test_approver_who_was_not_mailed_is_not_counted_and_is_named(self):
        self.expectErrorLog(INVALID_ADDRESS_LOG_TITLE)
        self.expectErrorLog(EXPENSE_LOG_TITLE)
        frappe.db.set_single_value(CONFIG, "respect_user_preferences", 1)
        opted_out = self._opted_out_4804()
        for approver in (self.valid, self.invalid, self.invalid, opted_out):
            self._claim_4804(approver)
        result = send_overdue_reminders()
        self.assertEqual([queued_mail_count(a) for a in (self.valid, self.invalid, opted_out)], [1, 0, 0])
        self.assertTrue(result["success"])
        self.assertEqual(result["approvers_notified"], 1)
        self.assertCountEqual(result["not_notified"], [self.invalid, opted_out])
        self.assertIn("Sent 1 reminder(s) covering 1 overdue", result["message"])
        self.assertIn(
            f"Not mailed: {', '.join(result['not_notified'])}. Please contact them another way.",
            result["message"],
        )
        # A board member must not read that a named person opted out: that is for the log.
        self.assertNotRegex(str(result).lower(), "opted|unsubscribed|invalid address")
        for approver, why in ((opted_out, "opted out"), (self.invalid, "invalid address")):
            self.assertEqual(self._error_rows_4804(EXPENSE_LOG_TITLE, f"{approver}: %{why}"), 1)

    def test_caller_learns_that_nothing_was_sent(self):
        self.expectErrorLog(INVALID_ADDRESS_LOG_TITLE)
        self.expectErrorLog(EXPENSE_LOG_TITLE)
        self._claim_4804(self.invalid)
        result = send_overdue_reminders()
        self.assertFalse(result["success"], result)
        self.assertEqual(result["approvers_notified"], 0)

    def test_nothing_overdue_is_not_a_failure(self):
        self.assertTrue(send_overdue_reminders()["success"])

    def test_repeated_reminder_is_mailed_again(self):
        self._claim_4804(self.valid)
        send_overdue_reminders()
        self.assertEqual(send_overdue_reminders()["approvers_notified"], 1)
        self.assertEqual(queued_mail_count(self.valid), 2)


class TestFrappeNotificationRoute4804(_MailRoutes4804):
    def _link_4804(self, to, cc="", bcc="", **values):
        """Hand KEY to a Notification that mails the addresses in the ToDo's text (``to``) with these copies."""
        self.todo = frappe.get_doc({"doctype": "ToDo", "description": "4804"}).insert()
        self.track_doc("ToDo", self.todo.name)
        frappe.db.set_value("ToDo", self.todo.name, "description", to)
        row = {"receiver_by_document_field": "description", "cc": cc, "bcc": bcc}
        self.notification = frappe.get_doc(
            {
                "doctype": "Notification",
                "name": f"Notification 4804 {frappe.generate_hash(length=8)}",
                "enabled": 1,
                "channel": "Email",
                "document_type": "ToDo",
                "event": "Custom",
                "subject": "Delegated 4804",
                "message": "<p>delegated body</p>",
                "recipients": [row],
                **values,
            }
        ).insert()
        self.track_doc("Notification", self.notification.name)
        config = frappe.get_single(CONFIG)
        self.addCleanup(
            frappe.db.set_single_value, CONFIG, "use_frappe_notifications", config.use_frappe_notifications
        )
        config.use_frappe_notifications = 1
        for key_row in config.notification_types:
            if key_row.notification_key == KEY:
                key_row.frappe_notification = self.notification.name
        config.save()

    def _send_4804(self, **options):
        return get_email_service().send_simple_email(
            recipients=["not-used-when-delegated@routes-4804.test"],
            subject="Direct 4804",
            message="<p>direct</p>",
            reference_doctype="ToDo",
            reference_name=self.todo.name,
            notification_key=KEY,
            **options,
        )

    def _assert_queued_4804(self, result, *addresses):
        self.assertTrue(result.success, result.error_message)
        self.assertIsNone(result.skip_reason)
        self.assertTrue(result.data.get("queued"), result.data)
        self.assertEqual(result.data["delegated_to_frappe_notification"], self.notification.name)
        for address in addresses:
            self.assertEqual(queued_mail_count(address), 1, address)
        self.assertEqual(queued_mail_count("not-used-when-delegated@routes-4804.test"), 0)

    def test_control_the_notification_is_mailed_with_its_copies(self):
        hidden = self._address_4804()
        self._link_4804(self.valid, cc=self.other, bcc=hidden)
        result = self._send_4804()
        self._assert_queued_4804(result, self.valid, self.other, hidden)
        self.assertEqual(result.data["recipients_count"], 1)
        self.assertNotIn("invalid_recipients", result.metadata)
        self.assertIn("delegated body", self._queue_rows_4804(self.valid)[0].message)

    def test_invalid_copy_or_recipient_does_not_lose_the_mail(self):
        self.expectErrorLog(INVALID_ADDRESS_LOG_TITLE)
        for case in ("cc", "bcc", "recipients"):
            with self.subTest(case):
                valid, invalid = self._address_4804(), f"{self.invalid}-{case}"
                if case == "recipients":
                    self._link_4804(f"{valid},{invalid}")
                else:
                    self._link_4804(valid, **{case: f"{self.other},{invalid}"})
                result = self._send_4804()
                self._assert_queued_4804(result, valid)
                self.assertEqual(result.data["recipients_count"], 1)
                self.assertEqual(result.metadata["invalid_recipients"], [invalid])
                self.assertEqual(self._error_rows_4804(INVALID_ADDRESS_LOG_TITLE, invalid), 1)

    def test_no_valid_recipient_is_a_failure_also_with_a_valid_copy(self):
        self.expectErrorLog(INVALID_ADDRESS_LOG_TITLE)
        opted_out = self._opted_out_4804()
        self._link_4804(f"{opted_out},{self.invalid}", cc=self.other)
        result = self._send_4804()
        self.assertFalse(result.success, result.data)
        self.assertEqual(result.metadata["invalid_recipients"], [self.invalid])
        self.assertEqual([queued_mail_count(a) for a in (opted_out, self.other)], [0, 0])

    def test_unsubscribe_in_other_capitals_is_honoured_for_everybody(self):
        to, copy, hidden = (self._opted_out_4804() for _ in range(3))
        self._link_4804(f"{self.valid},{to}", cc=copy, bcc=hidden)
        result = self._send_4804()
        self._assert_queued_4804(result, self.valid)
        self.assertEqual(result.data["recipients_count"], 1)
        self.assertEqual([queued_mail_count(a) for a in (to, copy, hidden)], [0, 0, 0])

    def test_only_recipient_unsubscribed_is_a_skip_with_a_reason(self):
        lower = self._opted_out_4804().lower()
        for to in (self._opted_out_4804(), lower):
            with self.subTest(to):
                self._link_4804(to)
                result = self._send_4804()
                self.assertIn("unsubscribed", result.skip_reason or "")
                self.assertEqual(queued_mail_count(to), 0)

    def test_invalid_copy_does_not_turn_an_unsubscribe_into_a_failure(self):
        self.expectErrorLog(INVALID_ADDRESS_LOG_TITLE)
        self._link_4804(self._opted_out_4804(), cc=self.invalid)
        result = self._send_4804()
        self.assertIn("unsubscribed", result.skip_reason or "", result.error_message)
        self.assertEqual(result.metadata["invalid_recipients"], [self.invalid])

    def test_count_is_of_people_mailed_however_the_field_is_spaced(self):
        for to, count in ((f"{self.valid}, {self.other}", 2), (f"{self.valid}, {self.valid}", 1)):
            with self.subTest(to):
                self._link_4804(to)
                self.assertEqual(self._send_4804().data["recipients_count"], count)

    def test_notification_that_addresses_nobody_is_a_skip_with_a_reason(self):
        self._link_4804(None)
        self.assertIn("no recipients", self._send_4804().skip_reason or "")

    def test_notification_with_only_copies_is_still_mailed(self):
        self._link_4804(None, cc=self.other)
        result = self._send_4804()
        self._assert_queued_4804(result, self.other)
        self.assertEqual(result.data["recipients_count"], 1)

    def test_notification_that_breaks_is_a_failure(self):
        """Frappe logs the error and returns as if the mail was sent."""
        self.expectErrorLog("Failed to send Notification")
        self._link_4804(self.valid)
        frappe.db.set_value("Notification", self.notification.name, "message", "{{ doc.nope.nope }}")
        result = self._send_4804()
        self.assertFalse(result.success, result.data)
        self.assertEqual(queued_mail_count(self.valid), 0)

    def test_lock_error_that_frappe_swallows_reaches_the_caller(self):
        self._link_4804(self.valid)
        self.expectErrorLog("Failed to send Notification")
        for code, error in ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError)):
            with self.subTest(code), driver_fault(code, match="INTO `tabEmail Queue`", write_only=True) as fired:
                with self.assertRaises(error):
                    self._send_4804()
                self.assertTrue(fired, "the fault never fired")

    def test_lock_error_or_timeout_after_the_mail_reaches_the_caller(self):
        """Frappe also swallows what goes wrong when it sets a property on the document after the mail."""
        self.expectErrorLog("Document update failed")
        for error in (frappe.QueryDeadlockError, frappe.QueryTimeoutError, JobTimeoutException):
            with self.subTest(error.__name__):
                self._link_4804(
                    self._address_4804(), set_property_after_alert="priority", property_value="High"
                )
                # Mock justified: fails the save of the alerted document.
                with patch("frappe.desk.doctype.todo.todo.ToDo.validate", side_effect=error("4804")):
                    with self.assertRaises(error):
                        self._send_4804()

    def test_ordinary_error_after_the_mail_does_not_undo_the_result(self):
        self.expectErrorLog("Document update failed")
        self._link_4804(self.valid, set_property_after_alert="priority", property_value="High")
        # Mock justified: fails the save of the alerted document.
        with patch("frappe.desk.doctype.todo.todo.ToDo.validate", side_effect=ValueError("4804")):
            self._assert_queued_4804(self._send_4804(), self.valid)

    def test_a_hundred_and_one_recipients_with_an_invalid_sender_is_a_failure(self):
        self.expectErrorLog("Failed to send Notification")
        self._link_4804(",".join(self._address_4804() for _ in range(101)))
        sender = {"sender": "Sender 4804", "sender_email": self.invalid}
        frappe.db.set_value("Notification", self.notification.name, sender)
        # Mock justified: in a test Frappe would run the job inline, and it commits.
        with patch("frappe.enqueue") as enqueue:
            result = self._send_4804()
        self.assertFalse(enqueue.called)
        self.assertFalse(result.success, result.data)

    def test_more_than_a_hundred_recipients_are_left_to_frappes_job(self):
        everybody = [self._address_4804() for _ in range(101)]
        self._link_4804(everybody[0])
        self._assert_queued_4804(self._send_4804(), everybody[0])  # its row must not count for the next mail
        frappe.db.set_value("ToDo", self.todo.name, "description", ",".join(everybody))
        # Mock justified: in a test Frappe would run the job inline, and it commits.
        with patch("frappe.enqueue") as enqueue:
            result = self._send_4804()
        self.assertTrue(enqueue.called)
        self.assertTrue(result.data.get("queued"), result.error_message)
        self.assertEqual(result.data["recipients_count"], 101)

    def test_in_app_notification_still_reaches_someone_who_unsubscribed_from_mail(self):
        opted_out = self._opted_out_4804()
        self._link_4804(opted_out, send_system_notification=1)
        # Mock justified: the boundary to the in-app notification job, which would run inline.
        with patch("frappe.email.doctype.notification.notification.enqueue_create_notification") as create:
            self.assertTrue(self._send_4804().skip_reason)
        self.assertEqual(create.call_args.args[0], [opted_out])

    def test_notification_on_another_channel_claims_no_mail(self):
        self._link_4804(self.valid, channel="System Notification")
        with patch("frappe.email.doctype.notification.notification.enqueue_create_notification") as create:
            result = self._send_4804()
        self.assertTrue(create.called)
        self.assertTrue(result.success, result.error_message)
        self.assertFalse(result.data.get("queued"))
        self.assertIsNone(result.skip_reason)

    def test_templated_send_passes_the_real_count_on(self):
        service = get_email_service()
        service.template_cache.set("routes-4804", {"subject": "s", "content": "<p>b</p>"})
        self.addCleanup(service.template_cache.evict, "routes-4804")
        self._link_4804(f"{self.valid},{self.other}")
        result = service.send_templated_email(
            "routes-4804",
            ["not-used-when-delegated@routes-4804.test"],
            reference_doctype="ToDo",
            reference_name=self.todo.name,
            notification_key=KEY,
        )
        self.assertEqual((result.data["queued"], result.data["recipients_count"]), (True, 2))


class TestNoRecipients4804(_MailRoutes4804):
    def test_empty_list_is_not_called_a_cooldown_or_an_opt_out(self):
        for recipients in ([], [""], [None], ""):
            for key in (KEY, None):
                with self.subTest(recipients=recipients, key=key):
                    result = get_email_service().send_simple_email(
                        recipients, "Nobody 4804", "<p>body</p>", notification_key=key
                    )
                    self.assertEqual(result.skip_reason, "No recipients provided")

    def test_cooldown_and_opt_out_keep_their_own_reasons(self):
        configure_notification_key(KEY, enabled=1, cooldown_minutes=60)
        frappe.db.set_single_value(CONFIG, "respect_user_preferences", 1)

        def reason(*recipients):
            return (
                get_email_service()
                .send_simple_email(list(recipients), "Reasons 4804", "<p>body</p>", notification_key=KEY)
                .skip_reason
            )

        self.assertIsNone(reason(self.valid))
        self.assertEqual(reason(self.valid), "All recipients in cooldown")
        self.assertEqual(reason(self.valid, ""), "All recipients in cooldown", "the empty entry is nobody")
        self.assertEqual(reason(self._opted_out_4804()), "All recipients opted out via user preferences")
