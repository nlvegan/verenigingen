# Copyright (c) 2026, Verenigingen
"""A REFUSED paid Payment Plan Payment alerts finance staff, once per gateway payment id -- #3076 F1.

Maintainer ruling (2026-11-27): when a paid Pay.nl webhook is refused (amount does not match the
installment, or a second payment arrives for an installment that is already Paid) money was
collected and nothing was booked, so an Error Log row is not enough. Finance staff get a mail
through the SAME channel as the #1330 repeated-failure alert (notification key
``payment_alert_failure``), and Pay.nl redelivering the same exchange must not mail twice.

Driven with real Payment Plan / Payment Plan Payment rows: the ING webhook entry point
(``_maybe_finalize_payment_plan``) and ``finalize_payment_plan_installment``. Nothing is stubbed.
The compared field (``amount`` vs ``capturedAmount``, F2) is NOT touched here.
"""

import time
from unittest.mock import patch

import frappe
import frappe.database
from frappe.utils import flt

from verenigingen.tests.support.webhook_service_user import ensure_webhook_service_user
from verenigingen.tests.payment import test_ing_payment_plan_webhook as _hook_tests
from verenigingen.tests.payment.test_payment_plan_pe_failure_alert_1330 import (
    _cleanup_committed,
    _create_alert_mail_state,
    _create_user_with_role,
)
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.reminder_mail_state import clear_email_cooldowns, ensure_outgoing_email_account
from verenigingen.utils.db_advisory_lock import database_lock_name
from verenigingen.verenigingen_payments.ing_checkout.api import webhook as webhook_api
from verenigingen.verenigingen_payments.services import payment_plan_finalization as finalization
from verenigingen.verenigingen_payments.services.payment_plan_finalization import (
    DOUBLE_PAYMENT_LOG_TITLE,
    MISMATCH_LOG_TITLE,
    REFUSED_ALERT_LOCK_BUSY_LOG_TITLE,
    REFUSED_ALERT_LOG_TITLE,
    finalize_payment_plan_installment,
)


class TestRefusedPaymentAlert3076(VereningingenTestCase):
    _create_member = _hook_tests.TestINGPaymentPlanWebhook._create_member
    _create_plan = _hook_tests.TestINGPaymentPlanWebhook._create_plan
    _create_intent = _hook_tests.TestINGPaymentPlanWebhook._create_intent

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.finance_email = f"fm-3076-{frappe.generate_hash(length=6)}@example.org"
        cls.addClassCleanup(
            _cleanup_committed, "User", _create_user_with_role(cls.finance_email, "Verenigingen Financial Manager")
        )

    def setUp(self):
        super().setUp()
        ensure_webhook_service_user()  # the handlers switch to it after the signature check (#4712)
        self._orig_session_user = frappe.session.user
        frappe.set_user("Administrator")
        ensure_outgoing_email_account(self)
        _create_alert_mail_state(self)
        self.member = self._create_member()
        self.plan = self._create_plan(self.member.name)
        self.intent = self._create_intent(payment_id=None)
        self.row_cents = round(flt(self.intent.amount) * 100)
        self.order_id = f"EX-3076-{frappe.generate_hash(length=8)}"
        self.addCleanup(self._cleanup_refused_alert_mails)
        self.expectErrorLog(MISMATCH_LOG_TITLE)
        self.expectErrorLog(DOUBLE_PAYMENT_LOG_TITLE)
        self.expectErrorLog(REFUSED_ALERT_LOG_TITLE)

    def tearDown(self):
        frappe.set_user(self._orig_session_user)
        super().tearDown()

    def _cleanup_refused_alert_mails(self):
        for row in self._refused_alert_mails():
            frappe.db.delete("Email Queue Recipient", {"parent": row})
            frappe.db.delete("Email Queue", {"name": row})
        clear_email_cooldowns()
        frappe.db.commit()

    def _paid_exchange_payload_3076(self, intent_name, cents):
        return {
            "id": self.order_id,
            "object": {
                "reference": f"PPP:{intent_name}",
                "status": {"code": 100, "action": "PAID"},
                "amount": {"value": cents, "currency": "EUR"},
            },
        }

    def _deliver_paid_exchange_3076(self, cents, intent_name=None):
        return webhook_api._maybe_finalize_payment_plan(
            self.order_id, self._paid_exchange_payload_3076(intent_name or self.intent.name, cents)
        )

    def _refused_alert_mails(self):
        return frappe.get_all("Email Queue", filters={"message": ["like", f"%{self.order_id}%"]}, pluck="name")

    def _refused_alert_recipients(self):
        rows = self._refused_alert_mails()
        return frappe.get_all("Email Queue Recipient", filters={"parent": ["in", rows or [""]]}, pluck="recipient")

    def _refused_marker_rows(self):
        rows = frappe.get_all("Error Log", filters={"method": REFUSED_ALERT_LOG_TITLE}, fields=["error"])
        return [r for r in rows if self.order_id in r.error]

    def _refused_log_rows(self, title):
        rows = frappe.get_all("Error Log", filters={"method": title}, fields=["error"])
        return [r for r in rows if self.order_id in r.error]

    def _refused_installment_status(self):
        return frappe.get_doc("Payment Plan", self.plan.name).installments[0].status

    def _paid_duplicate_of_installment_one(self):
        """Book installment 1 through a first, correct payment; then a SECOND intent for the same
        installment (the member opened the pay page twice) is the double payment."""
        first = finalize_payment_plan_installment(
            self.intent.name, payment_reference=f"EX-3076-first-{frappe.generate_hash(length=6)}", status="paid"
        )
        self.assertEqual(first["status"], "success", first)
        second = frappe.get_doc(
            {
                "doctype": "Payment Plan Payment",
                "payment_plan": self.plan.name,
                "installment_number": 1,
                "amount": flt(self.intent.amount),
                "currency": "EUR",
                "member": self.member.name,
                "gateway": "Pay.nl",
                "status": "Pending",
                "payment_id": self.order_id,
            }
        ).insert()
        self.track_doc("Payment Plan Payment", second.name)
        return second

    def test_mismatch_alerts_finance_with_payment_id_and_keeps_the_error_log_row(self):
        with self.assertErrorLog(MISMATCH_LOG_TITLE):
            self.assertTrue(self._deliver_paid_exchange_3076(self.row_cents - 1500))

        self.assertEqual(self._refused_installment_status(), "Pending")
        self.assertEqual(len(self._refused_log_rows(MISMATCH_LOG_TITLE)), 1, "the Error Log row stays")
        mails = self._refused_alert_mails()
        self.assertEqual(len(mails), 1)
        self.assertIn(self.order_id, frappe.db.get_value("Email Queue", mails[0], "message"))
        self.assertIn(self.finance_email, self._refused_alert_recipients())
        self.assertIn("Mail delivered: yes", self._refused_marker_rows()[0].error)

    def test_the_same_mismatch_redelivered_alerts_only_once(self):
        for _ in range(3):
            self.assertTrue(self._deliver_paid_exchange_3076(self.row_cents - 1500))

        self.assertEqual(len(self._refused_alert_mails()), 1)
        self.assertEqual(len(self._refused_marker_rows()), 1)
        self.assertEqual(len(self._refused_log_rows(MISMATCH_LOG_TITLE)), 3, "every delivery is still logged")

    def test_a_different_payment_id_alerts_separately(self):
        self._deliver_paid_exchange_3076(self.row_cents - 1500)
        first_order = self.order_id
        self.order_id = f"EX-3076-other-{frappe.generate_hash(length=8)}"
        self.addCleanup(self._cleanup_refused_mails_for, first_order)

        self._deliver_paid_exchange_3076(self.row_cents - 1500)

        self.assertEqual(len(self._refused_alert_mails()), 1)
        self.assertEqual(
            len(frappe.get_all("Email Queue", filters={"message": ["like", f"%{first_order}%"]})), 1
        )

    def _cleanup_refused_mails_for(self, order_id):
        for row in frappe.get_all("Email Queue", filters={"message": ["like", f"%{order_id}%"]}, pluck="name"):
            frappe.db.delete("Email Queue Recipient", {"parent": row})
            frappe.db.delete("Email Queue", {"name": row})
        frappe.db.commit()

    def test_matching_amount_books_and_sends_no_alert(self):
        """Control with a real row: a correct paid amount is booked and nobody is mailed."""
        self.assertTrue(self._deliver_paid_exchange_3076(self.row_cents))

        self.assertEqual(self._refused_installment_status(), "Paid")
        self.assertEqual(self._refused_alert_mails(), [])
        self.assertEqual(self._refused_marker_rows(), [])
        self.assertEqual(self._refused_log_rows(MISMATCH_LOG_TITLE), [])

    def test_double_payment_alerts_finance_and_keeps_the_error_log_row(self):
        second = self._paid_duplicate_of_installment_one()

        with self.assertErrorLog(DOUBLE_PAYMENT_LOG_TITLE):
            self.assertTrue(self._deliver_paid_exchange_3076(self.row_cents, intent_name=second.name))

        self.assertEqual(len(self._refused_log_rows(DOUBLE_PAYMENT_LOG_TITLE)), 1, "the Error Log row stays")
        mails = self._refused_alert_mails()
        self.assertEqual(len(mails), 1)
        self.assertIn(self.finance_email, self._refused_alert_recipients())
        self.assertIn("Double payment", frappe.db.get_value("Email Queue", mails[0], "message"))

    def test_a_second_delivery_of_a_double_payment_stops_at_the_already_paid_guard(self):
        """Pins the ORDER, not the alert's own dedup: the second intent is already Paid after the
        first delivery, so later deliveries return at the Paid guard and never reach the alert."""
        second = self._paid_duplicate_of_installment_one()

        for _ in range(3):
            self._deliver_paid_exchange_3076(self.row_cents, intent_name=second.name)

        self.assertEqual(len(self._refused_alert_mails()), 1)
        self.assertEqual(len(self._refused_marker_rows()), 1)

    def test_an_undelivered_alert_is_retried_on_the_next_delivery(self):
        """Nobody to tell yet: marker says "no" and the redelivery tries again, once someone exists."""
        holders = frappe.get_all(
            "Has Role", filters={"role": "Verenigingen Financial Manager", "parenttype": "User"}, pluck="parent"
        )
        self.finance_holders = frappe.get_all(
            "User", filters={"name": ["in", holders or [""]], "enabled": 1}, pluck="name"
        )
        self.assertIn(self.finance_email, self.finance_holders)
        self._cleanup_set_finance_holders(0)
        self.addCleanup(self._cleanup_set_finance_holders, 1)
        self.assertFalse(
            frappe.db.get_single_value("Verenigingen Payments Settings", "financial_admin_emails"),
            "fixture: no Payments Settings address may exist",
        )
        self.expectErrorLog("SEPA notification recipients")

        self._deliver_paid_exchange_3076(self.row_cents - 1500)
        self.assertEqual(self._refused_alert_mails(), [])
        self.assertIn("Mail delivered: no", self._refused_marker_rows()[0].error)

        self._cleanup_set_finance_holders(1)
        self._deliver_paid_exchange_3076(self.row_cents - 1500)
        self.assertEqual(len(self._refused_alert_mails()), 1)

        self._deliver_paid_exchange_3076(self.row_cents - 1500)
        self.assertEqual(len(self._refused_alert_mails()), 1)

    def test_the_intent_row_lock_is_held_while_the_alert_is_sent(self):
        """#3076 N2: a concurrent delivery of the same exchange must wait on the intent row while
        the alert is being sent, so it sees the marker instead of mailing a second time.

        Real code throughout; the send is wrapped (called through) only to look, from a SECOND
        database connection, whether the intent row is locked at that instant.
        """
        observed = []
        real_send = finalization._send_staff_alert

        def spy(*args, **kwargs):
            other = frappe.database.get_db(
                socket=frappe.db.socket,
                host=frappe.db.host,
                user=frappe.db.user,
                password=frappe.db.password,
                port=frappe.db.port,
                cur_db_name=frappe.db.cur_db_name,
            )
            other.connect()
            try:
                other.sql("SET SESSION innodb_lock_wait_timeout = 1")
                other.sql("SELECT name FROM `tabPayment Plan Payment` WHERE name=%s FOR UPDATE", self.intent.name)
                observed.append("free")
            except Exception as error:
                observed.append("locked" if "1205" in str(error) or "Lock wait" in str(error) else repr(error))
            finally:
                other.close()
            return real_send(*args, **kwargs)

        with patch.object(finalization, "_send_staff_alert", spy):
            self._deliver_paid_exchange_3076(self.row_cents - 1500)

        self.assertEqual(observed, ["locked"])
        self.assertEqual(len(self._refused_alert_mails()), 1)

    def test_the_mail_is_committed_before_the_marker_is_written(self):
        """#3076 N3: a crash between the Email Queue insert (transactional) and the marker (MyISAM,
        survives a rollback) must not leave a marker for a mail that rolled back. Fault injection:
        writing the marker raises; the mail must already be committed, i.e. survive a rollback."""
        real_log_error = frappe.log_error

        def marker_write_fails(*args, **kwargs):
            if kwargs.get("title") == REFUSED_ALERT_LOG_TITLE:
                raise RuntimeError("injected: crash while writing the marker")
            return real_log_error(*args, **kwargs)

        self.expectErrorLog(f"{REFUSED_ALERT_LOG_TITLE} Failed")
        # Called directly: the finalizer's own caller commits afterwards, which would hide the window.
        with patch.object(finalization.frappe, "log_error", marker_write_fails):
            finalization._alert_refused_payment(self.intent.name, self.order_id, "Amount mismatch", "detail")
        frappe.db.rollback()

        self.assertEqual(len(self._refused_alert_mails()), 1, "the mail was committed before the marker")
        self.assertEqual(self._refused_marker_rows(), [])

    def _other_connection_3076(self):
        other = frappe.database.get_db(
            socket=frappe.db.socket,
            host=frappe.db.host,
            user=frappe.db.user,
            password=frappe.db.password,
            port=frappe.db.port,
            cur_db_name=frappe.db.cur_db_name,
        )
        other.connect()
        self.addCleanup(other.close)
        return other

    def _refused_lock_name_3076(self):
        """The name on the server: the second connection below bypasses the lock helper."""
        return database_lock_name(
            "ppp-refused-" + finalization._payment_id_line(self.order_id).rsplit(" ", 1)[-1]
        )

    def test_a_busy_named_lock_is_waited_for_logged_and_the_alert_is_sent_anyway(self):
        """#3076 review round 3 F1+F3: the named lock is the serializer. A SECOND real connection
        holds it; the call must wait for it, then (timeout) log that it was busy and still send once
        and write the marker. Red without the lock (no wait, no busy row), red if the timeout path
        returns silently (no mail, no marker)."""
        other = self._other_connection_3076()
        self.assertEqual(other.sql("SELECT GET_LOCK(%s, 0)", self._refused_lock_name_3076())[0][0], 1)

        started = time.monotonic()
        with patch.object(finalization, "REFUSED_ALERT_LOCK_WAIT", 1), self.assertErrorLog(
            REFUSED_ALERT_LOCK_BUSY_LOG_TITLE
        ):
            finalization._alert_refused_payment(self.intent.name, self.order_id, "Amount mismatch", "detail")
        waited = time.monotonic() - started

        self.assertGreaterEqual(waited, 0.9, "the call did not wait for the held lock")
        busy = self._refused_log_rows(REFUSED_ALERT_LOCK_BUSY_LOG_TITLE)
        self.assertEqual(len(busy), 1, "a busy lock must be logged, not swallowed")
        self.assertEqual(len(self._refused_alert_mails()), 1, "a duplicate mail beats a lost alert")
        self.assertEqual(len(self._refused_marker_rows()), 1)
        self.assertEqual(
            other.sql("SELECT IS_USED_LOCK(%s) = CONNECTION_ID()", self._refused_lock_name_3076())[0][0],
            1,
            "the other connection must still own the lock: we never held it",
        )

    def test_the_named_lock_is_released_after_the_alert(self):
        """Red if the lock is never released: a second connection can take it at once."""
        finalization._alert_refused_payment(self.intent.name, self.order_id, "Amount mismatch", "detail")

        other = self._other_connection_3076()
        self.assertEqual(
            other.sql("SELECT GET_LOCK(%s, 0)", self._refused_lock_name_3076())[0][0],
            1,
            "the named lock was left held",
        )

    def test_a_failing_lock_release_does_not_raise_out_of_the_alert(self):
        """F2: a RELEASE_LOCK that errors must not break 'never raises' (the finalizer would roll
        back after the alert committed and the webhook would answer 500). Fault injected at
        frappe.db.sql for the RELEASE_LOCK statement only."""
        real_sql = frappe.db.sql

        def release_fails(query, *args, **kwargs):
            if "RELEASE_LOCK" in str(query):
                raise RuntimeError("injected: RELEASE_LOCK failed")
            return real_sql(query, *args, **kwargs)

        # Mock justified: forces the RELEASE_LOCK error no real session produces; every other statement calls through
        with patch.object(frappe.db, "sql", release_fails):
            finalization._alert_refused_payment(self.intent.name, self.order_id, "Amount mismatch", "detail")

        self.assertEqual(len(self._refused_alert_mails()), 1)
        self.assertEqual(len(self._refused_marker_rows()), 1)

    def _cleanup_set_finance_holders(self, enabled):
        for user in self.finance_holders:
            frappe.db.set_value("User", user, "enabled", enabled)
        frappe.db.commit()
