"""#4644: an email cooldown must live and die with the Email Queue row it stands for.

The cooldown is a Redis key written when the mail is queued. Redis does not take part in a database
rollback, so a rolled-back mail used to leave its key behind and the retry was skipped as "in
cooldown": the member got nothing. The opposite failure is as bad: as long as the mail is still
queued, a second one must be skipped, also before the commit.

Real ``EmailService`` sends, real Email Queue rows, real savepoints/commits/rollbacks. No mail can leave:
every row is deleted at cleanup, which fails if one is left, and the addresses are in the reserved
``.test`` TLD (Frappe itself drops ``.invalid`` ones, so those would queue nothing in worker A).
"""

import os
import subprocess
import sys
from unittest.mock import patch

import frappe
import MySQLdb
from frappe.utils import add_days, now, today

from verenigingen.events import chapter_events
from verenigingen.services.communication.email_configuration_service import get_email_configuration_service
from verenigingen.services.communication.email_service import get_email_service
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault, is_select_statement, is_write_statement
from verenigingen.tests.fixtures.singleton_backup import committing_singleton_backup
from verenigingen.tests.payment.test_payment_plan_paid_after_pe import _create_pp1288_plan
from verenigingen.tests.support.invoice_payments import member_with_customer
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.notification_state import queued_mail_count
from verenigingen.tests.utils.reminder_mail_state import ensure_outgoing_email_account
from verenigingen.utils.financial_history_batch_processor import FinancialHistoryBatchProcessor

CONFIG = "Verenigingen Email Configuration"
KEY = "payment_reminder_urgent"

# Worker A: passes the cooldown check, waits, queues its mail, waits, rolls back.
WORKER_A = """
import sys
import frappe
site, recipient, key = sys.argv[1:]
frappe.init(site)
frappe.connect()
from verenigingen.services.communication.email_service import get_email_service
real_sendmail = frappe.sendmail
def say(text):
    print("A:" + text, flush=True)
    sys.stdin.readline()
def paused_sendmail(**kwargs):
    say("passed the check")
    return real_sendmail(**kwargs)
frappe.sendmail = paused_sendmail
result = get_email_service().send_simple_email(
    recipients=[recipient], subject="Cooldown 4644 A", message="<p>A</p>", notification_key=key)
assert result.data.get("queued"), result.data
assert frappe.db.count("Email Queue Recipient", {"recipient": recipient}), "worker A queued no mail"
say("queued")
frappe.db.rollback()
say("rolled back")
frappe.destroy()
"""


class TestCooldownFollowsTransaction4644(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.recipient = f"cooldown.4644.{frappe.generate_hash(length=10)}@cooldown-4644.test"
        self._recipients_4644 = [self.recipient]
        self._started_4644 = now()
        # A live worker would mail a new member's chapter welcome from its own process, also after the cleanup.
        chapter_jobs = patch.object(chapter_events, "_emit_chapter_event")
        chapter_jobs.start()
        self.addCleanup(chapter_jobs.stop)
        self.addCleanup(self._cleanup_mails_4644)
        ensure_outgoing_email_account(self)
        # The code under test rolls back fully and commits, so the seed must be committed.
        backup = committing_singleton_backup(CONFIG)
        backup.__enter__()
        self.addCleanup(backup.__exit__, None, None, None)
        self._create_key_with_cooldown_4644()

    def _create_key_with_cooldown_4644(self):
        config = frappe.get_single(CONFIG)
        config.master_email_enabled = 1
        row = next((r for r in config.notification_types if r.notification_key == KEY), None)
        if row is None:
            row = config.append("notification_types", {"notification_key": KEY})
        row.enabled = 1
        row.cooldown_minutes = 60
        config.save()
        self._create_committed_rows_4644()

    def _create_committed_rows_4644(self):
        """Make the open transaction permanent, as the job or request that sent the mail would.

        It creates nothing itself. In most tests this commit is the act under test; the name puts it on
        CI's record of deliberate test commits (COMMIT_EXEMPT), which counts this one line, not its callers.
        The module's only commit outside the cleanup. ``_cleanup_mails_4644`` owns what it leaves behind.
        """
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
        left = frappe.get_all("Email Queue", filters={"creation": [">=", self._started_4644]}, pluck="name")
        self.assertFalse(left, "this test left committed mails behind")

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

    def _start_worker_a_4644(self):
        """A second real process with its own database connection; ``_until_4644`` steps it."""
        worker = subprocess.Popen(
            [sys.executable, "-c", WORKER_A, frappe.local.site, self.recipient, KEY],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            cwd=frappe.utils.get_bench_path() + "/sites",
            env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)},
        )
        self.addCleanup(worker.communicate)
        self.addCleanup(worker.kill)
        self._until_4644(worker, "passed the check")
        return worker

    def _until_4644(self, worker, step):
        for line in worker.stdout:
            if line.startswith("A:"):
                self.assertEqual(line.strip(), f"A:{step}")
                return
        self.fail(f"worker A ended before it {step}")

    def _next_4644(self, worker, step):
        worker.stdin.write("\n")
        worker.stdin.flush()
        self._until_4644(worker, step)

    def _redis_key_is_set_4644(self, recipient=None):
        service = get_email_configuration_service()
        key = service._get_cooldown_cache_key(KEY, recipient or self.recipient)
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
        self._create_committed_rows_4644()
        self.assertFalse(self._redis_key_is_set_4644())
        self.assertTrue(self._send_4644())

    def test_a_recipient_listed_twice_does_not_keep_its_own_cooldown(self):
        """A comma list in the settings is not deduplicated: the second entry saw the first as "previous"."""
        for recipients in ([self.recipient, self.recipient], [self.recipient, self.recipient.upper()]):
            with self.subTest(recipients=recipients, undone_by="full rollback"):
                self.assertTrue(self._send_4644(recipients))
                self.assertTrue(self._redis_key_is_set_4644(), "control: the send started a cooldown")
                frappe.db.rollback()
                self.assertFalse(self._redis_key_is_set_4644())
            with self.subTest(recipients=recipients, undone_by="savepoint, then commit"):
                get_email_configuration_service().clear_cooldown(KEY, self.recipient)
                frappe.db.savepoint("t4644")
                self.assertTrue(self._send_4644(recipients))
                frappe.db.rollback(save_point="t4644")
                self._create_committed_rows_4644()
                self.assertFalse(self._redis_key_is_set_4644())
            get_email_configuration_service().clear_cooldown(KEY, self.recipient)

    def test_check_is_queued_again_after_a_full_rollback(self):
        """rollback() discards the queued check; the next mail of the same process needs its own."""
        self.assertTrue(self._send_4644())
        frappe.db.rollback()
        frappe.db.savepoint("t4644")
        self.assertTrue(self._send_4644())
        frappe.db.rollback(save_point="t4644")
        self._create_committed_rows_4644()
        self.assertFalse(self._redis_key_is_set_4644())

    def test_mail_sent_during_the_commit_is_checked_too(self):
        """A later before_commit callback sends and rolls back to a savepoint after our check has run."""
        other = f"cooldown.4644.{frappe.generate_hash(length=10)}@cooldown-4644.test"
        self._recipients_4644.append(other)
        self.assertTrue(self._send_4644())

        def _send_and_undo_4644():
            frappe.db.savepoint("t4644")
            self.assertTrue(self._send_4644([other]))
            frappe.db.rollback(save_point="t4644")

        frappe.db.before_commit.add(_send_and_undo_4644)
        self._create_committed_rows_4644()
        self.assertFalse(self._redis_key_is_set_4644(other))
        self.assertTrue(self._redis_key_is_set_4644(), "control: the first mail was committed")

    def test_lock_error_in_the_check_fails_the_commit(self):
        """A 1213 took the mail and a 1205 is the caller's to judge: neither may end in a COMMIT. A caller
        that swallows it and commits again gets the check again."""
        for code, error, mail_survives in (
            (1213, frappe.QueryDeadlockError, False),
            (1205, frappe.QueryTimeoutError, True),
        ):
            with self.subTest(code=code):
                self.assertTrue(self._send_4644())
                with driver_fault(
                    code,
                    predicate=lambda text, args: is_select_statement(text) and "`tabEmail Queue`" in text,
                    rollback_sql="ROLLBACK",
                ) as fired:
                    with self.assertRaises(error):
                        self._create_committed_rows_4644()
                self.assertTrue(fired, "the check never ran")
                self._create_committed_rows_4644()
                self.assertEqual(queued_mail_count(self.recipient), int(mail_survives))
                self.assertEqual(self._redis_key_is_set_4644(), mail_survives)

    def test_a_commit_that_fails_leaves_no_cooldown(self):
        """commit() discards the after_rollback callbacks before it runs before_commit and COMMIT."""
        self.assertTrue(self._send_4644())

        def _fail_4644():
            raise frappe.ValidationError("before_commit hook failed")

        frappe.db.before_commit.add(_fail_4644)
        with self.assertRaises(frappe.ValidationError):
            self._create_committed_rows_4644()
        frappe.db.rollback()
        self.assertEqual(queued_mail_count(self.recipient), 0)
        self.assertFalse(self._redis_key_is_set_4644())

    def test_deadlock_in_an_earlier_before_commit_callback_leaves_no_cooldown(self):
        """The history drain, queued before the mail, re-raises a 1213: our own callbacks never run."""
        self.addCleanup(FinancialHistoryBatchProcessor.reset_queues)
        last = dict(FinancialHistoryBatchProcessor._last_processed)
        self.addCleanup(FinancialHistoryBatchProcessor._last_processed.update, last)
        FinancialHistoryBatchProcessor._last_processed.update(payments=now(), expenses=now())
        member = member_with_customer(self, "Cooldown4644Drain")
        self._recipients_4644.append(member.email)  # its chapter mails a farewell at cleanup
        self._create_committed_rows_4644()
        self.addCleanup(self._cleanup_committed_member_4644, member.name, member.customer)
        FinancialHistoryBatchProcessor.queue_payment_operation(member.name, "INV-4644", "remove")
        self.assertTrue(self._send_4644())

        with driver_fault(1213, frames={"force_process_all"}, rollback_sql="ROLLBACK") as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                self._create_committed_rows_4644()
        self.assertTrue(fired, "the drain never ran")
        frappe.db.rollback()
        self.assertEqual(queued_mail_count(self.recipient), 0)
        self.assertFalse(self._redis_key_is_set_4644())
        self.assertTrue(self._send_4644())

    def _cleanup_committed_member_4644(self, member, customer):
        for doctype, name in (("Member", member), ("Customer", customer)):
            if frappe.db.exists(doctype, name):
                frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
        frappe.db.commit()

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
        self._create_committed_rows_4644()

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
        self._create_committed_rows_4644()
        self.assertTrue(self._redis_key_is_set_4644())
        frappe.db.rollback()
        self.assertTrue(self._redis_key_is_set_4644(), "a later transaction's rollback cleared a sent mail")
        self.assertFalse(self._send_4644())

    def test_rollback_of_a_later_savepoint_keeps_the_cooldown_of_the_earlier_mail(self):
        self.assertTrue(self._send_4644())
        other = f"cooldown.4644.{frappe.generate_hash(length=10)}@cooldown-4644.test"
        self._recipients_4644.append(other)
        frappe.db.savepoint("t4644")
        self.assertTrue(self._send_4644([other]))
        frappe.db.rollback(save_point="t4644")
        self._create_committed_rows_4644()

        self.assertTrue(self._redis_key_is_set_4644(), "the earlier mail was committed")
        self.assertFalse(self._send_4644())
        self.assertTrue(self._send_4644([other]), "control: the rolled-back one is free again")

    def test_rollback_keeps_the_cooldown_another_worker_wrote_last(self):
        """Both pass the check; A records, B records and commits, A rolls back. B's mail is out."""
        worker = self._start_worker_a_4644()
        real_sendmail = frappe.sendmail

        def after_a_has_queued(**kwargs):
            self._next_4644(worker, "queued")
            return real_sendmail(**kwargs)

        with patch("frappe.sendmail", after_a_has_queued):
            self.assertTrue(self._send_4644())
        self._create_committed_rows_4644()
        self._next_4644(worker, "rolled back")
        self.assertTrue(self._redis_key_is_set_4644())
        self.assertFalse(self._send_4644(), "a second mail for the same member")
        self.assertEqual(queued_mail_count(self.recipient), 1)

    def test_rollback_restores_the_cooldown_another_worker_wrote_first(self):
        """Both pass the check; B records and commits, A records over it and rolls back."""
        worker = self._start_worker_a_4644()
        self.assertTrue(self._send_4644())
        self._create_committed_rows_4644()
        self._next_4644(worker, "queued")
        self._next_4644(worker, "rolled back")
        self.assertTrue(self._redis_key_is_set_4644())
        self.assertFalse(self._send_4644(), "a second mail for the same member")
        self.assertEqual(queued_mail_count(self.recipient), 1)
        # pttl is -1 for a key without expiry: this member would never get the mail again.
        cache = frappe.cache()
        key = get_email_configuration_service()._get_cooldown_cache_key(KEY, self.recipient)
        self.assertTrue(0 < cache.pttl(cache.make_key(key)) <= 60 * 60 * 1000)

    def test_mail_without_a_queue_row_keeps_its_cooldown(self):
        """>100 recipients: Frappe returns no row (a job queues the mails), so nothing can be checked."""
        with patch("frappe.sendmail", return_value=None):
            self.assertTrue(self._send_4644())
        self.assertFalse(self._send_4644())
        self._create_committed_rows_4644()
        self.assertTrue(self._redis_key_is_set_4644())

    def test_every_recipient_of_one_mail_is_tied_to_it(self):
        other = f"cooldown.4644.{frappe.generate_hash(length=10)}@cooldown-4644.test"
        self._recipients_4644.append(other)
        frappe.db.savepoint("t4644")
        self.assertTrue(self._send_4644([self.recipient, other]))
        frappe.db.rollback(save_point="t4644")
        self._create_committed_rows_4644()
        for recipient in (self.recipient, other):
            self.assertFalse(self._redis_key_is_set_4644(recipient), recipient)

    def test_failed_read_of_the_queue_keeps_the_cooldown(self):
        """Unknown is not "rolled back": the mail is still queued, dropping the key would double it."""
        self.assertTrue(self._send_4644())
        self.expectErrorLog("Email cooldown check failed")
        with driver_fault(
            1064,
            predicate=lambda text, args: text.lower().startswith("select") and "`tabEmail Queue`" in text,
            error_class=MySQLdb.ProgrammingError,
        ) as fired:
            self._create_committed_rows_4644()
        self.assertTrue(fired, "the read never ran")
        self.assertTrue(self._redis_key_is_set_4644())

    def test_many_mails_queue_one_check(self):
        """One check per mail, each walking all open cooldowns, made the commit quadratic."""
        queued = []
        for _ in range(3):
            other = f"cooldown.4644.{frappe.generate_hash(length=10)}@cooldown-4644.test"
            self._recipients_4644.append(other)
            self.assertTrue(self._send_4644([other]))
            queued.append(len(frappe.db.before_commit))
        self.assertGreater(queued[0], 0)
        self.assertEqual(queued, [queued[0]] * 3)

    def test_many_mails_cost_one_email_queue_read_at_commit(self):
        for _ in range(3):
            other = f"cooldown.4644.{frappe.generate_hash(length=10)}@cooldown-4644.test"
            self._recipients_4644.append(other)
            self.assertTrue(self._send_4644([other]))
        with driver_fault(predicate=lambda text, args: False, record_seen=True) as statements:
            self._create_committed_rows_4644()
        reads = [s for s in statements.seen if s.lower().startswith("select") and "`tabEmail Queue`" in s]
        self.assertEqual(len(reads), 1, reads)
