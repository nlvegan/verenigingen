"""Small faults around SEPA mandates that end (#4927)."""

from unittest.mock import patch

import frappe
from frappe.email import sendmail
from frappe.utils import add_days, formatdate, today
from rq.timeouts import JobTimeoutException

from verenigingen.services.communication.email_service import invalidate_template_cache
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.payment.sepa_batch_loader_test_helpers import free_batch_date_for_create
from verenigingen.tests.sepa.test_expire_ended_mandates_4905 import DELIVERED, ExpiryJobBase4905
from verenigingen.tests.sepa.test_mandate_past_end_date_4905 import EndedMandateBase4905, end_mandate_4905
from verenigingen.tests.support.non_resumable_errors import connection_lost, deadlock, lock_wait_timeout
from verenigingen.tests.utils.reminder_mail_state import ensure_outgoing_email_account
from verenigingen.verenigingen_payments.api import sepa_batch_ui, sepa_batch_ui_secure
from verenigingen.verenigingen_payments.api import sepa_mandate_expiry as expiry_api
from verenigingen.verenigingen_payments.services import sepa_mandate_expiry_service as service
from verenigingen.verenigingen_payments.services.sepa_mandate_lifecycle_service import (
    sepa_mandate_lifecycle_service,
)
from verenigingen.verenigingen_payments.utils import sepa_notifications
from verenigingen.verenigingen_payments.utils.payment_notifications import on_payment_submit
from verenigingen.verenigingen_payments.utils.sepa_race_condition_manager import (
    create_sepa_batch_with_race_protection,
)

NOT_MAILED_LOG = "SEPA: mandate-expiring notification failed"


class WaitingMandatesBase4927(ExpiryJobBase4905):
    def setUp(self):
        super().setUp()
        # Mock justified: External Service - the job would go to a worker of another process.
        enqueue = patch("frappe.enqueue")
        self.enqueue_4927 = enqueue.start()
        self.addCleanup(enqueue.stop)
        self.member_4927 = self.create_test_member(first_name="Many", last_name="Waiting").name

    def _waiting_4927(self, count=11):
        """More than ten ended mandates, and staff had the first message about them."""
        mandates = [self._create_mandate_4905(days=-3, member=self.member_4927) for _ in range(count)]
        self.assertEqual(len(self._run_4905()["held"]), count)
        self.notify_4905.assert_called_once()
        self.notify_4905.reset_mock()
        return mandates

    def _days_later_4927(self, days):
        """Shortcut: the notes on the mandates get older; the clock itself stays."""
        frappe.db.sql(
            """UPDATE `tabComment` SET creation = creation - INTERVAL %s DAY, modified = modified - INTERVAL %s DAY
            WHERE reference_doctype = 'SEPA Mandate' AND reference_name IN %s""",
            (days, days, tuple(self.mandates_4905)),
        )

    def _set_end_date_4927(self, mandate, days):
        """A change that does not save the mandate: a save with a passed date sets it to Expired itself."""
        frappe.db.set_value(
            "SEPA Mandate", mandate.name, "expiry_date", None if days is None else add_days(today(), days)
        )

    @staticmethod
    def _shown_4927():
        return [
            {"name": row["name"], "expiry_date": str(row["expiry_date"])}
            for row in expiry_api.get_mandates_to_expire()["mandates"]
        ]


class TestWeeklyReminder4927(WaitingMandatesBase4927):
    def test_one_message_a_week_with_every_waiting_mandate(self):
        mandates = self._waiting_4927()
        for week in range(3):
            for day in range(1, 7):
                self._days_later_4927(1)
                self.assertEqual(self._run_4905()["reported"], [], f"week {week}, day {day}")
            self.notify_4905.assert_not_called()
            self._days_later_4927(1)
            self.assertEqual(set(self._run_4905()["reported"]), {m.name for m in mandates})
            self.notify_4905.assert_called_once()
            sent = self.notify_4905.call_args.kwargs
            self.assertIn("Reminder: 11 SEPA mandates", sent["subject"])
            for mandate in mandates:
                self.assertIn(mandate.mandate_id, sent["message"])
                self.assertNotIn(mandate.iban, sent["message"])
                self.assertNotIn(mandate.iban.replace(" ", ""), sent["message"])
            self.assertIn("Still waiting", sent["message"])
            self.assertNotIn("New on the list", sent["message"])
            self.notify_4905.reset_mock()
            self.assertEqual(self._run_4905()["reported"], [])  # the same day again
            self.notify_4905.assert_not_called()

    def test_a_new_case_and_the_reminder_are_one_message_and_do_not_delay_each_other(self):
        old = self._waiting_4927()
        self._days_later_4927(4)
        self._create_mandate_4905(member=self.member_4927)
        self.assertEqual(len(self._run_4905()["reported"]), 1)
        self.notify_4905.reset_mock()
        self._days_later_4927(3)  # the first ones wait a week, the later one three days
        newest = self._create_mandate_4905(member=self.member_4927)
        self.assertEqual(len(self._run_4905()["reported"]), 13)
        self.notify_4905.assert_called_once()
        message = self.notify_4905.call_args.kwargs["message"]
        self.assertIn(newest.mandate_id, message)
        self.assertIn(old[0].mandate_id, message)
        self.notify_4905.reset_mock()
        self._days_later_4927(6)
        self.assertEqual(self._run_4905()["reported"], [])

    def test_it_stops_when_nothing_waits(self):
        mandates = self._waiting_4927()
        for mandate in mandates[:5]:
            self._set_end_date_4927(mandate, 100)
        self._days_later_4927(7)
        self.assertEqual(len(self._run_4905()["reported"]), 6)
        self.assertIn("Reminder: 6 SEPA mandates", self.notify_4905.call_args.kwargs["subject"])
        self.notify_4905.reset_mock()
        expiry_api.confirm_mandates_to_expire(self._shown_4927())
        self._days_later_4927(7)
        self.assertEqual(len(self._run_4905()["expired"]), 6)
        for _week in range(2):
            self._days_later_4927(7)
            self.assertEqual(self._run_4905(), {"expired": [], "failed": [], "reported": [], "held": []})
        self.notify_4905.assert_not_called()

    def test_a_reminder_that_reached_nobody_is_sent_the_next_day(self):
        self._waiting_4927()
        self._days_later_4927(7)
        self.notify_4905.return_value = {"success": False}
        self.assertEqual(self._run_4905()["reported"], [])
        self.notify_4905.return_value = DELIVERED
        self.assertEqual(len(self._run_4905()["reported"]), 11)


class TestConfirmWhatWasSeen4927(WaitingMandatesBase4927):
    def test_a_mandate_that_changed_meanwhile_is_left_out_and_named(self):
        mandates = self._waiting_4927(13)
        shown = self._shown_4927()
        other_past, future, emptied, cancelled, deleted = mandates[:5]
        self._set_end_date_4927(other_past, -5)
        self._set_end_date_4927(future, 50)
        self._set_end_date_4927(emptied, None)
        frappe.db.set_value("SEPA Mandate", cancelled.name, "status", "Cancelled")
        frappe.db.delete("SEPA Mandate", {"name": deleted.name})
        answer = expiry_api.confirm_mandates_to_expire(shown)
        self.assertEqual(answer["confirmed"], 8)
        reasons = {row["name"]: row["reason"] for row in answer["left_out"]}
        self.assertEqual(
            reasons,
            {
                other_past.name: f"its end date was changed from {self._date_4927(-3)} to {self._date_4927(-5)}. "
                "Check that date and confirm again",
                future.name: f"it now ends on {self._date_4927(50)}",
                emptied.name: "it has no end date any more",
                cancelled.name: "its status is Cancelled",
                deleted.name: "it does not exist any more",
            },
        )
        # One is left, which is fewer than the brake needs. It still waits: nobody saw this date.
        result = self._run_4905()
        self.assertEqual(len(result["expired"]), 8)
        self.assertEqual(result["held"], [other_past.name])
        self.assertEqual(self._status_4905(other_past), ("Active", 1))
        self.notify_4905.assert_not_called()  # the answer said it, and the weekly reminder repeats it
        # Now with the right date.
        self.assertEqual(self._shown_4927(), [{"name": other_past.name, "expiry_date": add_days(today(), -5)}])
        self.assertEqual(
            expiry_api.confirm_mandates_to_expire(self._shown_4927()), {"confirmed": 1, "left_out": []}
        )
        self.assertEqual(self._run_4905()["expired"], [other_past.name])

    @staticmethod
    def _date_4927(days):
        return formatdate(add_days(today(), days))

    def test_a_second_click_says_that_it_was_confirmed(self):
        self._waiting_4927()
        shown = self._shown_4927()
        expiry_api.confirm_mandates_to_expire(shown)
        self.enqueue_4927.reset_mock()
        again = expiry_api.confirm_mandates_to_expire(shown)
        self.assertEqual((again["confirmed"], len(again["left_out"])), (0, 11))
        self.assertEqual({row["reason"] for row in again["left_out"]}, {"it was already confirmed"})
        self.enqueue_4927.assert_not_called()

    def test_every_mandate_needs_the_right_to_change_it(self):
        """Staff who may see only the mandates of one member confirm only those."""
        mandate, *_others = self._waiting_4927()
        other = self._create_mandate_4905()
        user = self._create_staff_user_4905("Verenigingen Staff")
        user.reload()
        user.set("role_profiles", [{"role_profile": "Verenigingen Staff"}])
        user.save()
        staff = user.name
        frappe.get_doc(
            {
                "doctype": "User Permission",
                "user": staff,
                "allow": "Member",
                "for_value": other.member,
                "apply_to_all_doctypes": 1,
            }
        ).insert()
        frappe.clear_cache(user=staff)
        rows = {row["name"]: row for row in self._shown_4927()}
        with self.set_user(staff):
            self.assertEqual(expiry_api.confirm_mandates_to_expire([rows[other.name]])["confirmed"], 1)
            with self.assertRaises(frappe.PermissionError):
                expiry_api.confirm_mandates_to_expire([rows[mandate.name]])
        self.assertFalse(service.ended_mandates([mandate.name])[0].confirmed)

    def test_a_date_that_changes_after_the_confirmation(self):
        """Between the confirmation and the job: one mandate is no reason for the brake, this one is."""
        mandates = self._waiting_4927()
        expiry_api.confirm_mandates_to_expire(self._shown_4927())
        self._set_end_date_4927(mandates[0], -5)
        result = self._run_4905()
        self.assertEqual((len(result["expired"]), result["held"]), (10, [mandates[0].name]))
        self.assertEqual(self._status_4905(mandates[0]), ("Active", 1))
        self.assertEqual(result["reported"], [mandates[0].name])
        self.notify_4905.assert_called_once()

    def test_a_date_that_changes_while_the_job_runs(self):
        mandate = self._create_mandate_4905()
        listed = service.ended_mandates()
        self._set_end_date_4927(mandate, -5)
        with patch.object(service, "ended_mandates", return_value=listed):
            self.assertEqual(self._run_4905()["expired"], [])
        self.assertEqual(self._status_4905(mandate), ("Active", 1))

    def test_a_request_without_dates_is_refused(self):
        (mandate, *_others) = self._waiting_4927()
        for bad in (
            [mandate.name],
            [{"name": mandate.name}],
            [{"name": mandate.name, "expiry_date": ""}],
            [{"name": mandate.name, "expiry_date": "x"}],
            [{"name": 1, "expiry_date": today()}],
            [{"name": mandate.name, "expiry_date": "9" * 5000}],
            [{"name": mandate.name, "expiry_date": "99999999999-01-01"}],
            [{"name": mandate.name, "expiry_date": {"year": 2026}}],
            [{"name": mandate.name, "expiry_date": None}],
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(frappe.ValidationError, "Give a list"):
                expiry_api.confirm_mandates_to_expire(bad)
        self.enqueue_4927.assert_not_called()


class TestSuspendedOrDraftPastItsEndDate4927(ExpiryJobBase4905):
    def test_a_save_makes_it_expired_without_an_error(self):
        for status in ("Suspended", "Draft"):
            with self.subTest(status):
                mandate = self._create_mandate_4905(days=None)
                frappe.db.set_value(
                    "SEPA Mandate", mandate.name, {"status": status, "expiry_date": add_days(today(), -1)}
                )
                doc = frappe.get_doc("SEPA Mandate", mandate.name)
                doc.save()
                self.assertEqual(doc.flags.lifecycle_errors, [])
                self.assertEqual(self._status_4905(mandate), ("Expired", 0))
                link = frappe.db.get_value(
                    "Member SEPA Mandate Link", {"sepa_mandate": mandate.name}, ["status", "is_current"]
                )
                self.assertEqual(link, ("Expired", 0))

    def test_control_a_wrong_change_is_still_an_error(self):
        lifecycle = frappe.get_doc("SEPA Mandate", self._create_mandate_4905(days=None).name)
        for old, new, days in (
            ("Suspended", "Expired", 1),
            ("Draft", "Expired", None),
            ("Draft", "Suspended", -1),
            ("Cancelled", "Expired", -1),
        ):
            with self.subTest(old=old, new=new, days=days):
                lifecycle.status = new
                lifecycle.expiry_date = None if days is None else add_days(today(), days)
                result = sepa_mandate_lifecycle_service.handle_status_transition(lifecycle, old)
                self.assertFalse(result["success"])
                self.assertIn(f"from {old} to {new}", result["errors"][0])


class ReminderMailBase4927(ExpiryJobBase4905):
    def setUp(self):
        super().setUp()
        ensure_outgoing_email_account(self)

    def _mail_4927(self, mandate):
        email = frappe.db.get_value("Member", mandate.member, "email")
        return [
            mail["message"]
            for mail in self.captured_emails
            if email in (mail["recipients"] or []) and "Expiring Soon" in (mail["subject"] or "")
        ]


class TestReminderForDonations4927(ReminderMailBase4927):
    def test_no_renew_button_where_the_dashboard_has_none(self):
        # Mock justified: External Service - the address is a site setting of a shared site.
        address = patch.object(sepa_notifications, "get_support_contact_email", return_value="help@example.com")
        address.start()
        self.addCleanup(address.stop)
        donations = self._create_mandate_4905(10, used_for_memberships=0, used_for_donations=1)
        dues = self._create_mandate_4905(10)
        both = self._create_mandate_4905(10, used_for_donations=1)
        sepa_notifications.check_and_send_expiry_notifications()
        (mail,) = self._mail_4927(donations)
        self.assertIn(donations.mandate_id, mail)
        self.assertIn(frappe.utils.format_date(add_days(today(), 10)), mail)
        self.assertIn("contact us at", mail)
        self.assertIn("mailto:help@example.com", mail)
        for text in ("payment_dashboard", "payment-dashboard", "Renew", "for your membership", donations.iban):
            self.assertNotIn(text, mail)
        for mandate in (dues, both):
            (mail,) = self._mail_4927(mandate)
            self.assertIn("/payment_dashboard", mail)
            self.assertIn("Renew Mandate Now", mail)

    def test_the_mail_for_many_members_at_once_too(self):
        manager = sepa_notifications.SEPAMandateNotificationManager()
        for purpose, button in (("used_for_donations", False), ("used_for_memberships", True)):
            mandate = self._create_mandate_4905(10, **{"used_for_memberships": 0, purpose: 1})
            with patch.object(manager, "_send_email_batch") as send:
                manager.send_mandate_notifications_batch(
                    [{"mandate": mandate, "notification_type": "expiring", "extra_data": {"days_until_expiry": 10}}]
                )
            context = send.call_args.args[0][0]["context"]
            self.assertEqual(bool(context["renewal_link"]), button)


class TestErrorsInTheMailJob4927(ReminderMailBase4927):
    ENDS_THE_JOB = {
        "deadlock": (deadlock, frappe.QueryDeadlockError),
        "lock wait": (lock_wait_timeout, frappe.QueryTimeoutError),
        "connection gone": (lambda: connection_lost(2006), frappe.db.OperationalError),
        "connection lost": (lambda: connection_lost(2013), frappe.db.OperationalError),
        "job timeout": (JobTimeoutException, JobTimeoutException),
    }

    def _two_members_4927(self):
        # The job goes by the oldest end date first.
        return self._create_mandate_4905(5), self._create_mandate_4905(6)

    def _failing_at_4927(self, place, error):
        """`error` for the first member, in one step of the real mail route."""
        targets = {
            "read the mandate": ("frappe.get_doc", lambda args: args[:1] == ("SEPA Mandate",)),
            "read the text": ("frappe.get_doc", lambda args: args[:1] == ("Email Template",)),
            "find the account": ("frappe.get_all", lambda args: args[:1] == ("Email Account",)),
            "queue the mail": ("frappe.sendmail", lambda args: True),
            "note the mail": (
                "verenigingen.verenigingen_payments.utils.sepa_notifications."
                "SEPAMandateNotificationManager._record_expiry_notice",
                lambda args: True,
            ),
        }
        target, chosen = targets[place]
        owner, name = target.rsplit(".", 1)
        real, calls = getattr(frappe.get_attr(owner) if "." in owner else frappe, name), []

        def fail_once(*args, **kwargs):
            if chosen(args):
                calls.append(1)
                if len(calls) == 1:
                    raise error
            return real(*args, **kwargs)

        self.calls_4927 = calls
        # Mock justified: Error injection - the error comes from the server or the clock.
        return patch(target, fail_once)

    def test_these_end_the_job(self):
        self._two_members_4927()
        self._these_end_the_job_4927("read the mandate", "find the account", "queue the mail", "note the mail")

    def test_these_end_the_job_also_when_staff_wrote_the_text(self):
        """With an Email Template of this name the mail takes another way through the mail service."""
        frappe.get_doc(
            {
                "doctype": "Email Template",
                "name": "sepa_mandate_expiring",
                "subject": "Ends soon",
                "response": "Dear member",
            }
        ).insert()
        self._two_members_4927()
        self._these_end_the_job_4927("read the text", "find the account", "queue the mail", "note the mail")

    def _these_end_the_job_4927(self, *places):
        for label, (make, expected) in self.ENDS_THE_JOB.items():
            for place in places:
                invalidate_template_cache("sepa_mandate_expiring")
                with self.subTest(label, place=place):
                    with self._failing_at_4927(place, make()), self.assertRaises(expected):
                        sepa_notifications.check_and_send_expiry_notifications()
                    self.assertEqual(len(self.calls_4927), 1, "it went on after the error")
                    frappe.db.rollback()  # what the job runner does

    def test_a_real_deadlock_ends_the_job(self):
        self._two_members_4927()
        with driver_fault(1213, match="INSERT INTO `tabComment`", rollback_sql="ROLLBACK") as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                sepa_notifications.check_and_send_expiry_notifications()
        self.assertTrue(fired)
        frappe.db.rollback()

    def test_another_error_is_logged_with_the_member_and_the_next_one_gets_the_mail(self):
        self.expectErrorLog(NOT_MAILED_LOG)
        for place in ("read the mandate", "queue the mail"):
            with self.subTest(place):
                failing, fine = self._two_members_4927()
                with self._failing_at_4927(place, ValueError("one bad record")):
                    sepa_notifications.check_and_send_expiry_notifications()
                self.assertEqual((len(self._mail_4927(failing)), len(self._mail_4927(fine))), (0, 1))
                (log,) = frappe.get_all(
                    "Error Log",
                    {"method": NOT_MAILED_LOG, "error": ["like", f"%{failing.mandate_id}%"]},
                    pluck="error",
                )
                self.assertIn(failing.member, log)
                self.assertIn("one bad record", log)
                for iban in (failing.iban, failing.iban.replace(" ", "")):
                    self.assertNotIn(iban, log)
                # The next day only the one that got nothing.
                sepa_notifications.check_and_send_expiry_notifications()
                self.assertEqual((len(self._mail_4927(failing)), len(self._mail_4927(fine))), (1, 1))

    def test_what_was_done_before_the_error_stays(self):
        done, _stopped = self._two_members_4927()
        real, calls = frappe.sendmail, []

        def stops_at_the_second(**kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise JobTimeoutException()
            return real(**kwargs)

        # Mock justified: Error injection - the clock ends the job in the second mail.
        with patch("frappe.sendmail", stops_at_the_second), self.assertRaises(JobTimeoutException):
            sepa_notifications.check_and_send_expiry_notifications()
        frappe.db.rollback()
        self.assertTrue(
            frappe.db.exists(
                "Comment", {"reference_name": done.name, "content": sepa_notifications.EXPIRY_NOTICE_MARKER}
            )
        )

    def test_a_mail_and_its_note_are_one_step(self):
        """A note that cannot be stored undoes the mail, else the member gets it again the next day."""
        self.expectErrorLog(NOT_MAILED_LOG)
        failing, fine = self._two_members_4927()

        def queued(mandate):
            return frappe.db.count("Email Queue Recipient", {"recipient": self._address_4927(mandate)})

        # Mock justified: the harness replaces the sending of mail. Here the real queue is what counts.
        with patch("frappe.sendmail", sendmail):
            with self._failing_at_4927("note the mail", ValueError("no note")):
                sepa_notifications.check_and_send_expiry_notifications()
            self.assertEqual((queued(failing), queued(fine)), (0, 1))
            for _day in range(2):
                sepa_notifications.check_and_send_expiry_notifications()
                self.assertEqual((queued(failing), queued(fine)), (1, 1))

    def _address_4927(self, mandate):
        return frappe.db.get_value("Member", mandate.member, "email")

    def test_they_are_raised_from_the_mails_about_a_new_or_cancelled_mandate_too(self):
        """The mandate is then not stored either, so nobody may read that it was."""
        mandate = self._create_mandate_4905(None)
        manager = sepa_notifications.SEPAMandateNotificationManager()
        for send in (manager.send_mandate_created_notification, manager.send_mandate_cancelled_notification):
            for label, (make, expected) in self.ENDS_THE_JOB.items():
                # Mock justified: Error injection - the error comes from the server or the clock.
                with self.subTest(send.__name__, error=label), patch("frappe.sendmail", side_effect=make()):
                    with self.assertRaises(expected):
                        send(mandate)

    def test_control_another_error_in_these_mails_is_only_logged(self):
        self.expectErrorLog("SEPA: mandate-created", "SEPA: mandate-cancelled")
        mandate = self._create_mandate_4905(None)
        manager = sepa_notifications.SEPAMandateNotificationManager()
        # Mock justified: Error injection - an error of the mail itself.
        with patch("frappe.sendmail", side_effect=ValueError("no mail")):
            manager.send_mandate_created_notification(mandate)
            manager.send_mandate_cancelled_notification(mandate)
        logs = frappe.get_all(
            "Error Log",
            {"error": ["like", f"%{mandate.mandate_id}%"], "method": ["like", "SEPA: mandate-c%"]},
            pluck="method",
        )
        self.assertEqual(
            sorted(logs),
            ["SEPA: mandate-cancelled notification failed", "SEPA: mandate-created notification failed"],
        )

    def test_a_payment_is_not_booked_on_after_these(self):
        """The mail goes out in the middle of the booking: going on would store the second half of it."""
        member = frappe.get_doc("Member", self._create_mandate_4905(None).member)
        customer = member.customer or self.create_test_customer().name
        frappe.db.set_value("Member", member.name, "customer", customer)
        payment = frappe._dict(
            name="PE-4927", party_type="Customer", party=customer, paid_amount=10, posting_date=today(),
            paid_to_account_currency="EUR", references=[],
        )  # fmt: skip
        for label, (make, expected) in self.ENDS_THE_JOB.items():
            # Mock justified: Error injection - the error comes from the server or the clock.
            with self.subTest(label), patch("frappe.sendmail", side_effect=make()) as send:
                with self.assertRaises(expected):
                    on_payment_submit(payment, "on_submit")
                send.assert_called_once()
        self.expectErrorLog("SEPA: payment-success notification failed")
        # Mock justified: Error injection - an error of the mail itself.
        with patch("frappe.sendmail", side_effect=ValueError("no mail")) as send:
            on_payment_submit(payment, "on_submit")
        send.assert_called_once()


class TestCreateBatchFromAList4927(EndedMandateBase4905):
    CREATE = (
        sepa_batch_ui.create_sepa_batch_validated,
        sepa_batch_ui_secure.create_sepa_batch_validated_secure,
        create_sepa_batch_with_race_protection,
    )

    def _request_4927(self, *chains):
        return {
            "batch_date": str(free_batch_date_for_create()),
            "batch_type": "CORE",
            "invoice_list": [
                {
                    "invoice": chain["invoice"].name,
                    "amount": 25.0,
                    "currency": "EUR",
                    "iban": chain["mandate"].iban.replace(" ", ""),
                    "member": chain["member"].name,
                    "member_name": chain["member"].full_name,
                    "membership": chain["membership"].name,
                    "mandate_reference": chain["mandate"].mandate_id,
                }
                for chain in chains
            ],
        }

    def test_the_others_are_in_the_batch_and_the_answer_names_the_one_left_out(self):
        for create in self.CREATE:
            for status in ("Active", "Expired", "Cancelled", "Suspended"):
                with self.subTest(create.__name__, status=status):
                    stopped, fresh = self._chain_4741("Stopped"), self._chain_4741("Fresh")
                    # Valid today, but not on the collection date.
                    end_mandate_4905(stopped["mandate"].name, 0 if status == "Active" else -1, status)
                    answer = create(**self._request_4927(stopped, fresh))
                    self.assertIs(answer["success"], True, answer)
                    batch = frappe.get_doc("Direct Debit Batch", answer["batch_name"])
                    self.assertEqual([row.invoice for row in batch.invoices], [fresh["invoice"].name])
                    self.assertEqual((batch.total_amount, answer["invoice_count"]), (25, 1))
                    (left_out,) = answer["left_out"]
                    self.assertEqual(left_out["invoice"], stopped["invoice"].name)
                    self.assertIn(stopped["mandate"].mandate_id, left_out["reason"])
                    for text in (answer["message"], batch.batch_log):
                        self.assertIn(stopped["invoice"].name, text)
                        self.assertIn(left_out["reason"], text)
                        self.assertNotIn(stopped["mandate"].iban.replace(" ", ""), text.replace(" ", ""))

    def test_no_batch_when_every_mandate_has_ended(self):
        for create in self.CREATE:
            with self.subTest(create.__name__):
                chain = self._chain_4741("Alone")
                end_mandate_4905(chain["mandate"].name)
                before = frappe.db.count("Direct Debit Batch")
                answer = create(**self._request_4927(chain))
                self.assertIs(answer["success"], False)
                self.assertIn(self._reason_4905(chain), str(answer["errors"]))
                self.assertEqual(frappe.db.count("Direct Debit Batch"), before)

    def test_another_fault_still_refuses_the_request(self):
        for create in self.CREATE:
            with self.subTest(create.__name__):
                ended, wrong, fresh = (self._chain_4741(name) for name in ("Ended", "Wrong", "Fresh"))
                end_mandate_4905(ended["mandate"].name)
                request = self._request_4927(ended, wrong, fresh)
                request["invoice_list"][1]["amount"] = 24.0
                answer = create(**request)
                self.assertIs(answer["success"], False)
                self.assertIn(wrong["invoice"].name, str(answer["errors"]))
                self.assertIn(self._reason_4905(ended), str(answer["errors"]))

    def test_the_mandate_of_somebody_else_is_refused_and_not_described(self):
        """The reason says when a mandate ended. Only for the member whose invoice it is."""
        for create in self.CREATE:
            with self.subTest(create.__name__):
                self.expectErrorLog("SEPA", "race_condition", "Batch creation failed")
                other, fresh = self._chain_4741("Other"), self._chain_4741("Fresh")
                end_mandate_4905(other["mandate"].name)
                request = self._request_4927(fresh)
                request["invoice_list"][0]["mandate_reference"] = other["mandate"].mandate_id
                answer = create(**request)
                self.assertIs(answer["success"], False)
                self.assertNotIn("left_out", answer)
                self.assertNotIn(formatdate(add_days(today(), -1)), str(answer))
