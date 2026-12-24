"""A retry that is interrupted between its fence and the end must not stay "Retried" (#4732).

`execute_payment_retry` commits "Retried" and a draft batch before it submits that batch. A lock error, a
job timeout or a killed worker after that commit left the record on "Retried" while nothing was collected,
and nothing tried again. The faults are raised by the database driver; a killed worker is an exception that
no handler catches, followed by the rollback the server does when the connection is lost.
"""

import threading
from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate, today
from rq.timeouts import JobTimeoutException

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.payment.test_retry_now_outcome_4659 import (
    FORM_METHOD,
    XML_GENERATION,
    RetryNowBase4659,
)
from verenigingen.verenigingen_payments.utils import payment_retry

FAULTS = {
    "1213": (1213, None, frappe.QueryDeadlockError),
    "1020": (1020, None, frappe.QueryDeadlockError),
    "1205": (1205, None, frappe.QueryTimeoutError),
    "job timeout": (0, JobTimeoutException, JobTimeoutException),
}
# In the order in which the retry reaches them, from the statement after the fence to the last write.
STEPS = (
    "START TRANSACTION",
    "savepoint retry_submit",
    "SELECT * FROM `tabDirect Debit Batch` WHERE `name` = %s FOR UPDATE",
    "SELECT si.name as invoice_name",
    "SELECT * FROM `tabSEPA Mandate`",
    "UPDATE `tabDirect Debit Batch` SET `owner`",
    "SET `sepa_message_id`",
    "INSERT INTO `tabSEPA Batch Upload Log`",
    "INSERT INTO `tabFile`",
    "SET `sepa_file_generated`",
    "UPDATE `tabSEPA Batch Upload Log` SET `file_name`",
)
WAIT_SECONDS = 30


class _WorkerKilled(BaseException):
    """No `except Exception` sees it, as with a killed process."""


class _Interrupted4732(RetryNowBase4659):
    def setUp(self):
        super().setUp()
        # A failing attachment and a lost savepoint write their own Error Log row.
        self.expectErrorLog("File Attachment Error", "SEPA", "Savepoint rollback skipped")
        # An upload log refuses to be deleted, so the drain of the harness leaves it.
        self.addCleanup(self._cleanup_upload_logs_4732, frappe.utils.now_datetime())

    @staticmethod
    def _cleanup_upload_logs_4732(since):
        frappe.db.delete("SEPA Batch Upload Log", {"creation": [">=", since]})
        frappe.db.commit()

    @staticmethod
    def _create_commit_point_4732():
        """What follows rolls back for real or looks from another connection, so it needs stored data."""
        frappe.db.commit()

    def _committed_record_4732(self, **overrides):
        rec = self._due_record_4659(**overrides)
        self._create_commit_point_4732()
        return rec

    @staticmethod
    def _fault_after_fence(fault, step, on_fence=None):
        """Raise at the first statement that contains `step` after the commit of the fence."""
        code, error_class, _raised = FAULTS[fault]
        fenced = []
        me = threading.current_thread()

        def selected(text, _args):
            if threading.current_thread() is not me:
                return False
            if not fenced:
                if text.strip().lower() == "commit":
                    fenced.append(True)
                return False
            if len(fenced) == 1 and on_fence and "START TRANSACTION" not in text:
                fenced.append(True)
                on_fence()
            return step in " ".join(text.split())

        return driver_fault(code, predicate=selected, rollback_sql="ROLLBACK", error_class=error_class)

    def _interrupt(self, rec, fault="1213", step=STEPS[1], on_fence=None):
        with self._fault_after_fence(fault, step, on_fence) as fired:
            with self.assertRaises(FAULTS[fault][2]) as caught:
                frappe.get_attr(FORM_METHOD)(retry_record=rec.name)
        self.assertTrue(fired, f"{fault} never fired at {step}")
        # What the job runner and the request handler do with an error.
        frappe.db.rollback()
        rec.reload()
        return caught.exception

    def _drafts_and_live(self):
        batches = self._batches_4659()
        return sorted(n for n, d in batches.items() if d == 0), sorted(n for n, d in batches.items() if d == 1)

    def _assert_reopened(self, rec, reason):
        self.assertEqual((rec.status, rec.last_retry_date), ("Scheduled", None))
        self.assertEqual(self._drafts_and_live(), ([], []))
        cancelled = max(self._batches_4659())
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", cancelled, "status"), "Cancelled")
        self.assertIn(cancelled, rec.last_error)
        self.assertIn("nothing was collected", rec.last_error)
        self.assertIn(reason, rec.last_error)
        self.assertFalse(frappe.db.exists("SEPA Batch Upload Log", {"batch_name": cancelled}))
        self.assertFalse(frappe.db.exists("File", {"attached_to_name": cancelled}))

    def _die_after_fence(self, rec, days_ago=1):
        """The worker is killed inside the submit, `days_ago` days ago. Returns the draft batch."""
        with patch(XML_GENERATION, side_effect=_WorkerKilled):
            with self.assertRaises(_WorkerKilled):
                frappe.get_attr(FORM_METHOD)(retry_record=rec.name)
        frappe.db.rollback()
        rec.reload()
        ((batch, docstatus),) = self._batches_4659().items()
        self.assertEqual((rec.status, docstatus), ("Retried", 0))
        day = add_days(today(), -days_ago)
        frappe.db.set_value("Direct Debit Batch", batch, "batch_date", day, update_modified=False)
        rec.db_set("last_retry_date", day)
        self._create_commit_point_4732()
        return batch

    def _sweep(self):
        """The daily run. `due` is left out: it also counts records of others on a used site."""
        result = payment_retry.execute_scheduled_payment_retries()
        self._create_commit_point_4732()
        return {"errors": result["errors"], "reopened": result["reopened"]}


class TestInterruptedRetry4732(_Interrupted4732):
    def test_every_step_and_every_fault_reopens_the_retry(self):
        rec = self._committed_record_4732()
        for step in STEPS:
            for fault, (code, _cls, _raised) in FAULTS.items():
                with self.subTest(step=step, fault=fault):
                    self._interrupt(rec, fault, step)
                    self._assert_reopened(rec, str(code))
        # Control: "Retry Now" on the same day collects it, once, and clears the old error.
        result = self._press_retry_now(rec)
        self.assertIs(result["success"], True)
        self.assertEqual((rec.status, rec.last_error), ("Retried", None))
        self.assertEqual(self._drafts_and_live(), ([], [result["data"]["batch"]]))

    def test_a_deadlock_that_the_audit_log_hides_is_not_reported_as_a_success(self):
        """The audit row is written after the file, and a failure to write it is only logged."""
        rec = self._committed_record_4732()
        self._interrupt(rec, "1213", "INSERT INTO `tabAPI Audit Log`")
        self._assert_reopened(rec, "undid the submit")

    def test_a_deadlock_after_the_retry_does_not_undo_it(self):
        """The second audit row is that of the retry itself, written after it returned."""
        rec = self._committed_record_4732()
        with driver_fault(1213, match="INSERT INTO `tabAPI Audit Log`", skip=1, rollback_sql="ROLLBACK") as fired:
            result = frappe.get_attr(FORM_METHOD)(retry_record=rec.name)
        self.assertTrue(fired)
        frappe.db.rollback()
        rec.reload()
        self.assertIs(result["success"], True)
        self.assertEqual((rec.status, self._drafts_and_live()), ("Retried", ([], [result["data"]["batch"]])))

    def test_a_timeout_while_the_sepa_settings_are_read(self):
        """It used to arrive as "'NoneType' object has no attribute 'get'"."""
        rec = self._committed_record_4732()
        with driver_fault(
            0,
            frames={"_load_sepa_settings"},
            match="Verenigingen Payments Settings",
            error_class=JobTimeoutException,
        ) as fired:
            with self.assertRaises(JobTimeoutException):
                frappe.get_attr(FORM_METHOD)(retry_record=rec.name)
        self.assertTrue(fired)
        frappe.db.rollback()
        rec.reload()
        self._assert_reopened(rec, "0")

    def test_a_timeout_before_the_fence_is_no_verdict_on_the_record(self):
        rec = self._committed_record_4732()
        with driver_fault(0, match="INSERT INTO `tabDirect Debit Batch`", error_class=JobTimeoutException) as fired:
            with self.assertRaises(JobTimeoutException):
                frappe.get_attr(FORM_METHOD)(retry_record=rec.name)
        self.assertTrue(fired)
        frappe.db.rollback()
        rec.reload()
        self.assertEqual((rec.status, self._batches_4659()), ("Scheduled", {}))

    def test_a_batch_that_was_submitted_is_never_tried_again(self):
        """A commit inside the submit: the lock error comes too late to undo it."""
        rec = self._committed_record_4732()

        def commit_then_fail(_batch):
            self._create_commit_point_4732()
            raise frappe.QueryDeadlockError(1213, "Deadlock found")

        with patch(XML_GENERATION, side_effect=commit_then_fail):
            with self.assertRaises(frappe.QueryDeadlockError):
                frappe.get_attr(FORM_METHOD)(retry_record=rec.name)
        frappe.db.rollback()
        rec.reload()
        drafts, (live,) = self._drafts_and_live()
        self.assertEqual((rec.status, drafts), ("Error", []))
        self.assertIn(live, rec.last_error)
        self.assertIn("may be collected", rec.last_error)

    def test_a_failure_to_settle_does_not_replace_the_error_and_is_repaired_the_next_day(self):
        self.expectErrorLog("Interrupted payment retry not settled")
        rec = self._committed_record_4732()
        with patch.object(payment_retry, "_reopen_unsubmitted_retry", side_effect=RuntimeError("no")):
            self.assertIsInstance(self._interrupt(rec, "1205"), frappe.QueryTimeoutError)
        self.assertEqual(rec.status, "Retried")

    def test_the_sweep_stops_at_a_timeout_and_the_next_one_collects_each_invoice_once(self):
        records = []
        for _ in range(2):
            rec = self._committed_record_4732()
            records.append((rec, self.invoice))
        with self._fault_after_fence("job timeout", "INSERT INTO `tabFile`") as fired:
            with self.assertRaises(JobTimeoutException):
                self._sweep()
        self.assertTrue(fired)
        frappe.db.rollback()
        touched = []
        for rec, self.invoice in records:
            rec.reload()
            self.assertEqual((rec.status, self._drafts_and_live()), ("Scheduled", ([], [])))
            touched.append(bool(self._batches_4659()))
        self.assertEqual(sorted(touched), [False, True])

        self.assertEqual(self._sweep(), {"errors": 0, "reopened": 0})
        self._sweep()
        for rec, self.invoice in records:
            rec.reload()
            drafts, live = self._drafts_and_live()
            self.assertEqual((rec.status, drafts, len(live)), ("Retried", [], 1))


class TestStoppedRetryIsRepairedDaily4732(_Interrupted4732):
    def setUp(self):
        super().setUp()
        self.rec = self._committed_record_4732()

    def _assert_left_alone(self, status="Retried"):
        before = self._batches_4659()
        self.assertEqual(self._sweep()["reopened"], 0)
        self.rec.reload()
        self.assertEqual((self.rec.status, self._batches_4659()), (status, before))

    def test_a_killed_retry_is_collected_once_by_the_next_daily_run(self):
        old = self._die_after_fence(self.rec)
        self.assertEqual(self._sweep(), {"errors": 0, "reopened": 1})
        self.rec.reload()
        drafts, (live,) = self._drafts_and_live()
        self.assertEqual((self.rec.status, drafts), ("Retried", []))
        self.assertNotEqual(live, old)
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", old, ["docstatus", "status"]), (2, "Cancelled"))
        self.assertTrue(
            frappe.db.exists("Comment", {"reference_name": self.rec.name, "content": ["like", f"%{old}%"]})
        )
        # Nothing is left for the run after that.
        self.assertEqual(self._sweep(), {"errors": 0, "reopened": 0})
        self.assertEqual(self._drafts_and_live(), ([], [live]))

    def test_the_old_draft_can_no_longer_be_submitted(self):
        draft = frappe.get_doc("Direct Debit Batch", self._die_after_fence(self.rec))
        self._sweep()
        draft.batch_date = today()
        with self.assertRaises(frappe.ValidationError):
            draft.submit()

    def test_a_retry_of_today_may_still_be_running(self):
        self._die_after_fence(self.rec, days_ago=0)
        self._assert_left_alone()

    def test_a_batch_that_may_be_at_the_bank_or_in_use_is_left_alone(self):
        draft = self._die_after_fence(self.rec)
        day = getdate(self.rec.last_retry_date)
        changes = {
            "message id": {"sepa_message_id": "BATCH-X"},
            "file": {"sepa_file_generated": 1},
            "file without the flag": {"sepa_file": "/private/files/x.xml"},
            "sent": {"submitted_on": frappe.utils.now()},
            "submitted": {"docstatus": 1},
            "made by hand": {"batch_description": "March"},
            "moved to a new date": {"batch_date": add_days(day, 5)},
            "touched by a person": {"modified": frappe.utils.now()},
        }
        for label, values in changes.items():
            with self.subTest(label):
                original = frappe.db.get_value("Direct Debit Batch", draft, list(values), as_dict=True)
                frappe.db.set_value("Direct Debit Batch", draft, values, update_modified=False)
                self._create_commit_point_4732()
                self._assert_left_alone()
                frappe.db.set_value("Direct Debit Batch", draft, original, update_modified=False)
                self._create_commit_point_4732()
        with self.subTest("a file was registered"):
            log = frappe.get_doc(
                {
                    "doctype": "SEPA Batch Upload Log",
                    "batch_name": draft,
                    "batch_status": "Uploaded",
                    "file_hash": frappe.generate_hash(length=64),
                    "upload_time": frappe.utils.now_datetime(),
                    "uploaded_by": "Administrator",
                }
            ).insert()
            self._assert_left_alone()
            frappe.db.delete("SEPA Batch Upload Log", {"name": log.name})
            self._create_commit_point_4732()
        # Control: with everything put back it is repaired.
        self.assertEqual(self._sweep()["reopened"], 1)

    def test_a_draft_with_another_invoice_in_it_is_left_alone(self):
        draft = self._die_after_fence(self.rec)
        row = frappe.get_doc("Direct Debit Batch Invoice", {"parent": draft})
        first, first_rec = self.invoice, self.rec
        self._committed_record_4732()
        extra = frappe.copy_doc(row)
        extra.update({"name": None, "idx": 2, "parent": draft, "invoice": self.invoice.name})
        extra.db_insert()
        self._create_commit_point_4732()
        self.invoice, self.rec = first, first_rec
        self._assert_left_alone()

    def test_a_paid_invoice_is_left_alone(self):
        self._die_after_fence(self.rec)
        frappe.db.set_value("Sales Invoice", self.invoice.name, {"outstanding_amount": 0, "status": "Paid"})
        self._create_commit_point_4732()
        self._assert_left_alone()

    def test_an_invoice_in_another_batch_is_left_alone(self):
        draft = frappe.get_doc("Direct Debit Batch", self._die_after_fence(self.rec))
        other = frappe.copy_doc(draft)
        other.update({"batch_date": today(), "batch_description": "Regular run"})
        other.insert()
        self._create_commit_point_4732()
        self._assert_left_alone()

    def test_one_that_fails_does_not_stop_the_others(self):
        self.expectErrorLog("Stopped payment retry not reopened")
        self._die_after_fence(self.rec, days_ago=2)
        first = (self.rec, self.invoice)
        self.rec = self._committed_record_4732()
        self._die_after_fence(self.rec)
        with driver_fault(1213, frames={"_reopen_unsubmitted_retry"}, rollback_sql="ROLLBACK") as fired:
            self.assertEqual(self._sweep(), {"errors": 1, "reopened": 1})
        self.assertTrue(fired)
        self.assertEqual(len(self._drafts_and_live()[1]), 1)
        self.rec, self.invoice = first
        self.rec.reload()
        self.assertEqual(self.rec.status, "Retried")


class TestAPersonSubmitsTheDraft4732(_Interrupted4732):
    """Two connections: staff submit the draft of the retry while the retry itself is interrupted."""

    def _submit_on_second_connection(self, outcome, before_commit=None):
        site = frappe.local.site
        ((draft, _docstatus),) = self._batches_4659().items()

        def submit():
            frappe.init(site)
            frappe.connect()
            try:
                frappe.get_doc("Direct Debit Batch", draft).submit()
                if before_commit:
                    before_commit()
                self._create_commit_point_4732()
                outcome["submitted"] = True
            except Exception as e:
                frappe.db.rollback()
                outcome["error"] = e
            finally:
                frappe.destroy()

        person = threading.Thread(target=submit, daemon=True)
        person.start()
        return person

    def _assert_collected_once_by_the_person(self, rec, outcome):
        self.assertEqual(outcome, {"submitted": True})
        drafts, (live,) = self._drafts_and_live()
        self.assertEqual((rec.status, drafts), ("Error", []))
        self.assertIn(live, rec.last_error)
        self.assertIn("may be collected", rec.last_error)
        self.assertEqual(frappe.db.count("SEPA Batch Upload Log", {"batch_name": live}), 1)
        # Neither the button nor the daily run makes a second batch.
        self._assert_not_retried(self._press_retry_now(rec), "RETRY_NOT_SCHEDULED")
        self.assertEqual(self._sweep(), {"errors": 0, "reopened": 0})
        self.assertEqual(self._drafts_and_live(), ([], [live]))

    def test_submitted_before_the_interruption(self):
        for fault in ("1213", "1205", "job timeout"):
            with self.subTest(fault):
                rec, outcome = self._committed_record_4732(), {}

                def submit_and_wait():
                    self._submit_on_second_connection(outcome).join(WAIT_SECONDS)

                self._interrupt(rec, fault, on_fence=submit_and_wait)
                self._assert_collected_once_by_the_person(rec, outcome)

    def test_still_submitting_when_the_retry_is_put_right(self):
        """The person has the row lock and has not committed: the retry must wait for the outcome."""
        rec, outcome, threads = self._committed_record_4732(), {}, []
        submitted, settling = threading.Event(), threading.Event()

        def hold_until_the_retry_settles():
            submitted.set()
            settling.wait(WAIT_SECONDS)
            # Long enough for the retry to be waiting for the lock, or to have read past it.
            threading.Event().wait(1)

        def start_person():
            threads.append(self._submit_on_second_connection(outcome, hold_until_the_retry_settles))
            self.assertTrue(submitted.wait(WAIT_SECONDS))

        real = payment_retry._reopen_unsubmitted_retry

        def reopen(*args):
            settling.set()
            return real(*args)

        with patch.object(payment_retry, "_reopen_unsubmitted_retry", side_effect=reopen):
            self._interrupt(rec, "1205", on_fence=start_person)
        threads[0].join(WAIT_SECONDS)
        frappe.db.rollback()
        rec.reload()
        self._assert_collected_once_by_the_person(rec, outcome)

    def test_submitted_after_the_retry_was_put_right_is_refused(self):
        """The form with the draft was still open."""
        rec = self._committed_record_4732()
        form = {}

        def open_form():
            ((draft, _docstatus),) = self._batches_4659().items()
            form["doc"] = frappe.get_doc("Direct Debit Batch", draft)

        self._interrupt(rec, on_fence=open_form)
        with self.assertRaises(frappe.ValidationError):
            form["doc"].submit()
        frappe.db.rollback()
        self._assert_reopened(rec, "1213")

    def test_without_a_fault_the_message_knows_that_the_batch_is_submitted(self):
        self.expectErrorLog("Payment retry failed")
        rec, outcome = self._committed_record_4732(), {}
        real = frappe.db.savepoint

        def person_first(name):
            if name == "retry_submit":
                frappe.db.sql("SELECT 1 FROM `tabDirect Debit Batch` LIMIT 1")
                self._submit_on_second_connection(outcome).join(WAIT_SECONDS)
            return real(name)

        with patch.object(frappe.db, "savepoint", side_effect=person_first):
            try:
                self._press_retry_now(rec)
            except frappe.QueryDeadlockError:  # 1020, with snapshot isolation (MariaDB 11.8)
                frappe.db.rollback()
        self._create_commit_point_4732()
        rec.reload()
        self._assert_collected_once_by_the_person(rec, outcome)


class TestStaffCanBeTheOneInterrupted4732(_Interrupted4732):
    def test_the_repair_needs_no_more_than_staff_rights(self):
        rec = self._committed_record_4732()
        batch = self._die_after_fence(rec, days_ago=0)
        email = f"staff-4732-{frappe.generate_hash(length=6)}@example.com"
        self.create_test_user(email, roles=["Verenigingen Staff"])
        self._create_commit_point_4732()
        with self.as_user(email):
            payment_retry._settle_interrupted_retry(rec.name, batch, frappe.QueryDeadlockError("1213"))
        rec.reload()
        self._assert_reopened(rec, "1213")
