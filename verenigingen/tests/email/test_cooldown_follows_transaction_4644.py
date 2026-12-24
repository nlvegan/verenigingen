"""#4644: an email cooldown must live and die with the Email Queue row it stands for.

The cooldown is a Redis key written when the mail is queued. Redis does not take part in a database
rollback, so a rolled-back mail used to leave its key behind and the retry was skipped as "in
cooldown": the member got nothing. The opposite failure is as bad: as long as the mail is still
queued, a second one must be skipped, also before the commit.

Real ``EmailService`` sends, real Email Queue rows, real savepoints/commits/rollbacks. No mail can leave:
every row is deleted at cleanup and the addresses are in the reserved ``.invalid`` domain.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.services.communication.email_configuration_service import get_email_configuration_service
from verenigingen.services.communication.email_service import get_email_service
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault, is_write_statement
from verenigingen.tests.fixtures.singleton_backup import committing_singleton_backup
from verenigingen.tests.payment.test_payment_plan_paid_after_pe import _create_pp1288_plan
from verenigingen.tests.support.invoice_payments import member_with_customer
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.notification_state import queued_mail_count
from verenigingen.tests.utils.reminder_mail_state import ensure_outgoing_email_account

CONFIG = "Verenigingen Email Configuration"
KEY = "payment_reminder_urgent"


class TestCooldownFollowsTransaction4644(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.recipient = f"cooldown.4644.{frappe.generate_hash(length=10)}@test.invalid"
        self._recipients_4644 = [self.recipient]
        self.addCleanup(self._cleanup_mails_4644)
        ensure_outgoing_email_account(self)
        # The code under test rolls back fully and commits, so the seed must be committed.
        backup = committing_singleton_backup(CONFIG)
        backup.__enter__()
        self.addCleanup(backup.__exit__, None, None, None)
        self._seed_key_with_cooldown_4644()

    def _seed_key_with_cooldown_4644(self):
        config = frappe.get_single(CONFIG)
        config.master_email_enabled = 1
        row = next((r for r in config.notification_types if r.notification_key == KEY), None)
        if row is None:
            row = config.append("notification_types", {"notification_key": KEY})
        row.enabled = 1
        row.cooldown_minutes = 60
        config.save()
        frappe.db.commit()

    def _cleanup_mails_4644(self):
        for recipient in self._recipients_4644:
            get_email_configuration_service().clear_cooldown(KEY, recipient)
            for name in frappe.get_all(
                "Email Queue Recipient", filters={"recipient": recipient}, pluck="parent"
            ):
                frappe.db.delete("Email Queue Recipient", {"parent": name})
                frappe.db.delete("Email Queue", {"name": name})
        frappe.db.commit()

    def _send_4644(self, recipients=None):
        """Send once; True when a mail was queued, False when the cooldown skipped it."""
        result = get_email_service().send_simple_email(
            recipients=recipients or [self.recipient],
            subject="Cooldown 4644",
            message="<p>body</p>",
            notification_key=KEY,
        )
        self.assertTrue(result.success, result.error_message)
        if result.data.get("skipped"):
            self.assertEqual(result.data["reason"], "All recipients in cooldown")
            return False
        return True

    def _redis_key_is_set_4644(self):
        service = get_email_configuration_service()
        key = service._get_cooldown_cache_key(KEY, self.recipient)
        return bool(frappe.cache().get_value(key, use_local_cache=False))

    # -- rolled back: the retry must go out ---------------------------------------------------

    def test_retry_after_a_savepoint_rollback_sends_exactly_one_mail(self):
        frappe.db.savepoint("t4644")
        self.assertTrue(self._send_4644())
        frappe.db.rollback(save_point="t4644")
        self.assertEqual(queued_mail_count(self.recipient), 0)

        self.assertTrue(self._send_4644(), "the rolled-back mail suppressed the retry")
        self.assertFalse(self._send_4644(), "the retry itself must start a cooldown")
        self.assertEqual(queued_mail_count(self.recipient), 1)

    def test_retry_after_a_full_rollback_is_sent(self):
        self.assertTrue(self._send_4644())
        frappe.db.rollback()
        self.assertFalse(self._redis_key_is_set_4644(), "another process would skip the retry")
        self.assertTrue(self._send_4644())

    def test_commit_after_a_savepoint_rollback_leaves_no_cooldown(self):
        """The retry usually runs in a LATER job, so the key must be gone from Redis itself."""
        frappe.db.savepoint("t4644")
        self.assertTrue(self._send_4644())
        frappe.db.rollback(save_point="t4644")
        frappe.db.commit()
        self.assertFalse(self._redis_key_is_set_4644())
        self.assertTrue(self._send_4644())

    def test_a_commit_that_fails_leaves_no_cooldown(self):
        """commit() discards the after_rollback callbacks before it runs before_commit and COMMIT."""
        self.assertTrue(self._send_4644())

        def _fail_4644():
            raise frappe.ValidationError("before_commit hook failed")

        frappe.db.before_commit.add(_fail_4644)
        with self.assertRaises(frappe.ValidationError):
            frappe.db.commit()
        frappe.db.rollback()
        self.assertEqual(queued_mail_count(self.recipient), 0)
        self.assertFalse(self._redis_key_is_set_4644())

    def test_overdue_job_that_swallows_a_deadlock_leaves_no_cooldown(self):
        """The job swallows the 1213, so nobody calls rollback() and the scheduler then COMMITS."""
        from verenigingen.verenigingen_payments.doctype.payment_plan.payment_plan import (
            process_overdue_installments,
        )

        members = [member_with_customer(self, f"Cooldown4644{letter}") for letter in "AB"]
        emails = [m.email for m in members]
        self._recipients_4644.extend(emails)
        for member in members:
            plan = _create_pp1288_plan(self, member.name)
            plan.installments[0].due_date = add_days(today(), -1)
            plan.save()

        mailed = []

        def first_plan_write_after_a_mail(text, args):
            # Order independent: whichever plan the job reaches first gets its mail, the next one deadlocks.
            is_mail = "insert into `tabemail queue recipient`" in text.lower()
            if is_mail and any(e in str(args) for e in emails):
                mailed.extend(e for e in emails if e in str(args))
                return False
            return bool(mailed) and is_write_statement(text) and "`tabPayment Plan`" in text

        self.expectErrorLog("Error processing overdue installments")
        with driver_fault(1213, predicate=first_plan_write_after_a_mail, rollback_sql="ROLLBACK") as fired:
            self.assertEqual(process_overdue_installments(), 0)
        self.assertTrue(fired, "the deadlock never fired")
        self.assertEqual(queued_mail_count(mailed[0]), 0, "control: the deadlock took the mail")
        frappe.db.commit()

        service = get_email_configuration_service()
        key = service._get_cooldown_cache_key(KEY, mailed[0])
        self.assertIsNone(frappe.cache().get_value(key, use_local_cache=False))

    # -- not rolled back: no double mail ------------------------------------------------------

    def test_second_send_in_the_same_transaction_is_skipped(self):
        self.assertTrue(self._send_4644())
        self.assertFalse(self._send_4644())
        self.assertEqual(queued_mail_count(self.recipient), 1)

    def test_cooldown_is_visible_to_other_processes_before_the_commit(self):
        """A long job commits late; another worker must not mail the same member meanwhile."""
        self.assertTrue(self._send_4644())
        self.assertTrue(self._redis_key_is_set_4644())

    def test_cooldown_survives_the_commit_and_a_later_rollback(self):
        self.assertTrue(self._send_4644())
        frappe.db.commit()
        self.assertTrue(self._redis_key_is_set_4644())
        frappe.db.rollback()
        self.assertTrue(self._redis_key_is_set_4644(), "a later transaction's rollback cleared a sent mail")
        self.assertFalse(self._send_4644())

    def test_rollback_of_a_later_savepoint_keeps_the_cooldown_of_the_earlier_mail(self):
        self.assertTrue(self._send_4644())
        other = f"cooldown.4644.{frappe.generate_hash(length=10)}@test.invalid"
        self._recipients_4644.append(other)
        frappe.db.savepoint("t4644")
        self.assertTrue(self._send_4644([other]))
        frappe.db.rollback(save_point="t4644")
        frappe.db.commit()

        self.assertTrue(self._redis_key_is_set_4644(), "the earlier mail was committed")
        self.assertFalse(self._send_4644())
        self.assertTrue(self._send_4644([other]), "control: the rolled-back one is free again")

    def test_many_mails_cost_one_email_queue_read_at_commit(self):
        for _ in range(3):
            other = f"cooldown.4644.{frappe.generate_hash(length=10)}@test.invalid"
            self._recipients_4644.append(other)
            self.assertTrue(self._send_4644([other]))
        with driver_fault(predicate=lambda text, args: False, record_seen=True) as statements:
            frappe.db.commit()
        reads = [s for s in statements.seen if s.lower().startswith("select") and "`tabEmail Queue`" in s]
        self.assertEqual(len(reads), 1, reads)
