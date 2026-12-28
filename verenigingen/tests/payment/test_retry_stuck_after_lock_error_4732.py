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
        self.invoices_4732, self.retries_4732, self.batches_4732 = [], [], []
        # Registered first, so it runs after the drain of the harness has deleted the documents.
        self.addCleanup(self._cleanup_what_deleting_leaves_4732)
        super().setUp()
        # A failing attachment and a lost savepoint write their own Error Log row.
        self.expectErrorLog("File Attachment Error", "SEPA", "Savepoint rollback skipped")

    def tearDown(self):
        if self.invoices_4732:
            self.batches_4732 = frappe.get_all(
                "Direct Debit Batch Invoice", filters={"invoice": ["in", self.invoices_4732]}, pluck="parent"
            )
        super().tearDown()

    def _cleanup_what_deleting_leaves_4732(self):
        """An upload log refuses to be deleted, and every deleted document leaves a comment."""
        subjects = [f"SEPA Payment Retry {name}" for name in self.retries_4732]
        # An empty list would match every row without a value.
        if self.batches_4732:
            subjects += [f"Direct Debit Batch {name}" for name in self.batches_4732]
            frappe.db.delete("SEPA Batch Upload Log", {"batch_name": ["in", self.batches_4732]})
            frappe.db.delete(
                "Comment",
                {"reference_doctype": "Direct Debit Batch", "reference_name": ["in", self.batches_4732]},
            )
        if subjects:
            frappe.db.delete("Comment", {"comment_type": "Deleted", "subject": ["in", subjects]})
        self._create_commit_point_4732()

    @staticmethod
    def _create_commit_point_4732():
        """What follows rolls back for real or looks from another connection, so it needs stored data."""
        frappe.db.commit()

    def _committed_record_4732(self, **overrides):
        rec = self._due_record_4659(**overrides)
        self.invoices_4732.append(self.invoice.name)
        self.retries_4732.append(rec.name)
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

    def _a_day_passes(self, *records):
        """Move the dates of these retries and of their batches one day back."""
        for rec in records:
            rec.reload()
            for field in ("next_retry_date", "last_retry_date"):
                if rec.get(field):
                    rec.db_set(field, add_days(rec.get(field), -1), update_modified=False)
            batches = frappe.get_all(
                "Direct Debit Batch Invoice", filters={"invoice": rec.invoice}, pluck="parent"
            )
            for batch in batches:
                day = frappe.db.get_value("Direct Debit Batch", batch, "batch_date")
                frappe.db.set_value(
                    "Direct Debit Batch", batch, "batch_date", add_days(day, -1), update_modified=False
                )
        self._create_commit_point_4732()

    def _on_second_connection(self, outcome, work, before_commit=None):
        """Run `work` in a thread with a connection of its own, and commit it."""
        site = frappe.local.site

        def run():
            frappe.init(site)
            frappe.connect()
            try:
                work()
                if before_commit:
                    before_commit()
                self._create_commit_point_4732()
                outcome["done"] = True
            except Exception as e:
                frappe.db.rollback()
                outcome["error"] = e
            finally:
                frappe.destroy()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread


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

    def test_a_deadlock_in_the_audit_row_of_the_file_reopens_the_retry(self):
        """The audit row is written after the file. A deadlock there undoes the submit, and is not hidden (#4922)."""
        rec = self._committed_record_4732()
        self._interrupt(rec, "1213", "INSERT INTO `tabAPI Audit Log`")
        self._assert_reopened(rec, "1213")

    def test_a_deadlock_after_the_retry_does_not_undo_it(self):
        """The second audit row is that of the retry itself, written after it returned and was committed.

        The error is passed on (#4922), so staff see an error although the invoice is collected.
        """
        rec = self._committed_record_4732()
        with driver_fault(1213, match="INSERT INTO `tabAPI Audit Log`", skip=1, rollback_sql="ROLLBACK") as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                frappe.get_attr(FORM_METHOD)(retry_record=rec.name)
        self.assertTrue(fired)
        frappe.db.rollback()
        rec.reload()
        drafts, live = self._drafts_and_live()
        self.assertEqual((rec.status, drafts, len(live)), ("Retried", [], 1))
        # Staff who press the button again do not collect it twice.
        self.assertIs(self._press_retry_now(rec)["success"], False)
        self.assertEqual(self._drafts_and_live(), ([], live))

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

    def test_a_submit_that_the_database_undid_without_an_error_reopens_the_retry(self):
        """Fault injection (stated): the generation of the file undoes the transaction and says nothing, as code
        that hides a deadlock would. No such code is known; the check after the submit is there for it (#4997)."""
        rec = self._committed_record_4732()
        undone = []

        def undo_silently(batch):
            frappe.db.rollback()
            undone.append(batch.name)

        with patch(XML_GENERATION, side_effect=undo_silently):
            with self.assertRaises(frappe.QueryDeadlockError):
                frappe.get_attr(FORM_METHOD)(retry_record=rec.name)
        self.assertEqual(len(undone), 1)
        frappe.db.rollback()
        rec.reload()
        self._assert_reopened(rec, "the database undid the submit")

    def test_a_failure_to_settle_does_not_replace_the_error_and_is_repaired_the_next_day(self):
        self.expectErrorLog("Interrupted payment retry not settled")
        rec = self._committed_record_4732()
        with patch.object(payment_retry, "_reopen_unsubmitted_retry", side_effect=RuntimeError("no")):
            self.assertIsInstance(self._interrupt(rec, "1205"), frappe.QueryTimeoutError)
        self.assertEqual(rec.status, "Retried")

        self._a_day_passes(rec)
        self.assertEqual(self._sweep(), {"errors": 0, "reopened": 1})
        rec.reload()
        drafts, live = self._drafts_and_live()
        self.assertEqual((rec.status, drafts, len(live)), ("Retried", [], 1))

    def test_a_job_timeout_while_the_retry_is_put_right_is_passed_on(self):
        rec = self._committed_record_4732()
        with patch.object(payment_retry, "_reopen_unsubmitted_retry", side_effect=JobTimeoutException):
            with self._fault_after_fence("1205", STEPS[1]) as fired:
                with self.assertRaises(JobTimeoutException):
                    frappe.get_attr(FORM_METHOD)(retry_record=rec.name)
        self.assertTrue(fired)

    def _sweep_interrupted_at(self, *records):
        """A daily run that gets a lock error in the submit of the first of these records it reaches."""
        names = [rec.name for rec in records]
        reached = []

        def selected(text, args):
            if text.startswith("UPDATE `tabSEPA Payment Retry`"):
                reached[:] = [name for name in names if name in str(args)]
            return bool(reached) and "savepoint retry_submit" in text

        with driver_fault(1213, predicate=selected, rollback_sql="ROLLBACK") as fired:
            try:
                self._sweep()
            except frappe.QueryDeadlockError:
                frappe.db.rollback()
        return bool(fired)

    def _live_batches_of(self, rec):
        return frappe.get_all(
            "Direct Debit Batch Invoice", filters={"invoice": rec.invoice, "docstatus": 1}, pluck="parent"
        )

    def test_a_retry_that_fails_every_day_does_not_hold_up_the_others(self):
        bad, good = self._committed_record_4732(), self._committed_record_4732()
        self.assertTrue(self._sweep_interrupted_at(bad))
        self.assertEqual(self._live_batches_of(good), [])
        self._a_day_passes(bad, good)
        # A retry that becomes due later is not held up either.
        late = self._committed_record_4732()
        self.assertTrue(self._sweep_interrupted_at(bad))
        for rec in (good, late):
            rec.reload()
            self.assertEqual((rec.status, len(self._live_batches_of(rec))), ("Retried", 1))
        bad.reload()
        self.assertEqual((bad.status, self._live_batches_of(bad)), ("Scheduled", []))

    def test_two_interrupted_retries_take_turns(self):
        bad, once = self._committed_record_4732(), self._committed_record_4732()
        for _day in range(3):
            self.assertTrue(self._sweep_interrupted_at(bad, once))
            self._a_day_passes(bad, once)
        self.assertTrue(self._sweep_interrupted_at(bad))
        self.assertEqual((len(self._live_batches_of(once)), self._live_batches_of(bad)), (1, []))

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

    def _comments_4732(self):
        return frappe.db.count("Comment", {"reference_name": self.rec.name, "comment_type": "Comment"})

    def _put_back(self):
        self.rec.db_set({"status": "Retried", "last_error": None}, update_modified=False)
        self._create_commit_point_4732()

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

    def _with_the_draft_changed(self, draft, changes, check):
        for label, values in changes.items():
            with self.subTest(label):
                original = frappe.db.get_value("Direct Debit Batch", draft, list(values), as_dict=True)
                frappe.db.set_value("Direct Debit Batch", draft, values, update_modified=False)
                self._create_commit_point_4732()
                check()
                frappe.db.set_value("Direct Debit Batch", draft, original, update_modified=False)
                self._put_back()

    def test_a_draft_that_may_be_at_the_bank_keeps_its_status_and_staff_are_told_once(self):
        draft = self._die_after_fence(self.rec)

        def check():
            before = self._comments_4732()
            for _run in range(2):
                self._assert_left_alone()
                self.assertIn(draft, self.rec.last_error)
                self.assertIn("may already be at the bank", self.rec.last_error)
            self.assertEqual(self._comments_4732(), before + 1)

        changes = {
            "message id": {"sepa_message_id": "BATCH-X"},
            "file": {"sepa_file_generated": 1},
            "file without the flag": {"sepa_file": "/private/files/x.xml"},
            "sent": {"submitted_on": frappe.utils.now()},
        }
        self._with_the_draft_changed(draft, changes, check)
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
            check()
            frappe.db.delete("SEPA Batch Upload Log", {"name": log.name})
            self._put_back()
        # Control: with everything put back it is repaired.
        self.assertEqual(self._sweep()["reopened"], 1)

    def test_a_batch_that_was_submitted_or_is_not_of_this_retry_is_left_alone(self):
        draft = self._die_after_fence(self.rec)

        def check():
            self._assert_left_alone()
            self.assertIsNone(self.rec.last_error)

        changes = {"submitted": {"docstatus": 1}, "made by hand": {"batch_description": "March"}}
        self._with_the_draft_changed(draft, changes, check)

    def test_a_copy_of_a_collected_batch_is_not_a_stopped_retry(self):
        self.assertIs(self._press_retry_now(self.rec)["success"], True)
        ((live, _docstatus),) = self._batches_4659().items()
        copied = frappe.copy_doc(frappe.get_doc("Direct Debit Batch", live))
        now = frappe.utils.now()
        copied.update({"docstatus": 0, "sepa_file": None, "sepa_file_generated": 0, "sepa_message_id": None})
        copied.update({"creation": now, "modified": now})
        copied.db_insert()
        for row in copied.invoices:
            row.update({"name": None, "parent": copied.name, "docstatus": 0})
            row.db_insert()
        self.assertEqual(self._batches_4659(), {live: 1, copied.name: 0})
        self._a_day_passes(self.rec)
        self._assert_left_alone()
        self.assertIsNone(self.rec.last_error)

    def _assert_error_and_draft_kept(self, draft):
        self._assert_left_alone("Error")
        self.assertIn(draft, self.rec.last_error)
        self.assertIn("nothing was collected", self.rec.last_error)
        self.assertIn("change its date first", self.rec.last_error)

    def test_a_draft_that_somebody_changed_makes_it_an_error(self):
        draft = self._die_after_fence(self.rec)
        changes = {
            "moved to a new date": {"batch_date": add_days(getdate(self.rec.last_retry_date), 5)},
            "touched by a person": {"modified": frappe.utils.now()},
        }
        self._with_the_draft_changed(draft, changes, lambda: self._assert_error_and_draft_kept(draft))

    def test_the_advice_after_a_changed_draft_leads_to_one_collection(self):
        draft = self._die_after_fence(self.rec)
        frappe.db.set_value("Direct Debit Batch", draft, "batch_date", add_days(today(), 5))
        self._assert_error_and_draft_kept(draft)
        frappe.get_doc("Direct Debit Batch", draft).discard()
        self.rec.status = "Scheduled"
        self.rec.save()
        self._create_commit_point_4732()
        self._sweep()
        self.rec.reload()
        self.assertEqual((self.rec.status, self.rec.last_error), ("Retried", None))
        drafts, live = self._drafts_and_live()
        self.assertEqual((drafts, len(live)), ([], 1))

    def test_the_advice_to_submit_a_changed_draft_can_be_followed(self):
        """Its date has passed, and a submit is then refused."""
        draft = self._die_after_fence(self.rec)
        frappe.db.set_value("Direct Debit Batch", draft, "modified", frappe.utils.now(), update_modified=False)
        self._assert_error_and_draft_kept(draft)
        batch = frappe.get_doc("Direct Debit Batch", draft)
        with self.assertRaisesRegex(frappe.ValidationError, "in the past"):
            batch.submit()
        frappe.db.rollback()
        batch = frappe.get_doc("Direct Debit Batch", draft)
        batch.batch_date = today()
        batch.save()
        batch.submit()
        self.assertEqual(self._drafts_and_live(), ([], [draft]))

    def _add_submitted_batch(self, draft, **values):
        other = frappe.copy_doc(frappe.get_doc("Direct Debit Batch", draft))
        other.update({"docstatus": 1, "creation": frappe.utils.now(), "modified": frappe.utils.now(), **values})
        other.db_insert()
        for row in other.invoices:
            row.update({"name": None, "parent": other.name, "docstatus": 1})
            row.db_insert()
        self._create_commit_point_4732()
        return other.name

    def test_a_batch_of_an_earlier_attempt_does_not_hide_a_stopped_retry(self):
        draft = self._die_after_fence(self.rec)
        self._add_submitted_batch(draft, creation=add_days(today(), -9), status="Rolled Back")
        self.assertEqual(self._sweep(), {"errors": 0, "reopened": 1})

    def test_a_regular_batch_does_not_hide_a_stopped_retry(self):
        draft = self._die_after_fence(self.rec)
        other = self._add_submitted_batch(draft, batch_description="Regular run")
        self.assertEqual(self._sweep()["reopened"], 0)
        self.rec.reload()
        self.assertEqual(self.rec.status, "Error")
        self.assertIn(f"The invoice is in Direct Debit Batch {other}", self.rec.last_error)

    def test_a_file_that_is_registered_during_the_repair_is_seen(self):
        """The repair looks for other batches first: what it reads after that must not come from before."""
        draft = self._die_after_fence(self.rec)
        real, outcome = payment_retry._open_batch_of_invoice, {}

        def register():
            frappe.get_doc(
                {
                    "doctype": "SEPA Batch Upload Log",
                    "batch_name": draft,
                    "batch_status": "Uploaded",
                    "file_hash": frappe.generate_hash(length=64),
                    "upload_time": frappe.utils.now_datetime(),
                    "uploaded_by": "Administrator",
                }
            ).insert()

        def look_then_register(*args, **kwargs):
            found = real(*args, **kwargs)
            if not outcome:
                self._on_second_connection(outcome, register).join(WAIT_SECONDS)
            return found

        with patch.object(payment_retry, "_open_batch_of_invoice", side_effect=look_then_register):
            self._assert_left_alone()
        self.assertEqual(outcome, {"done": True})
        self.assertIn("may already be at the bank", self.rec.last_error)

    def test_a_draft_with_another_invoice_in_it_makes_it_an_error(self):
        draft = self._die_after_fence(self.rec)
        row = frappe.get_doc("Direct Debit Batch Invoice", {"parent": draft})
        first, first_rec = self.invoice, self.rec
        self._committed_record_4732()
        extra = frappe.copy_doc(row)
        extra.update({"name": None, "idx": 2, "parent": draft, "invoice": self.invoice.name})
        extra.db_insert()
        self._create_commit_point_4732()
        self.invoice, self.rec = first, first_rec
        self._assert_error_and_draft_kept(draft)

    def test_a_retry_that_is_refused_after_the_repair_does_not_promise_another_try(self):
        """Its "Last Error" said that the next daily run tries again, while the status is Failed."""
        for refusal in ("no mandate", "in an open batch", "member left"):
            with self.subTest(refusal):
                self.rec = self._committed_record_4732()
                draft = self._die_after_fence(self.rec, days_ago=0)
                payment_retry._settle_interrupted_retry(self.rec.name, draft, frappe.QueryDeadlockError("1213"))
                if refusal == "no mandate":
                    frappe.db.set_value("SEPA Mandate", {"member": self.rec.member}, "status", "Cancelled")
                elif refusal == "member left":
                    # Shortcut: of a termination, only the status is of interest here (#4648).
                    frappe.db.set_value("Member", self.rec.member, "status", "Quit")
                else:
                    self._put_in_another_batch(draft)
                self._create_commit_point_4732()
                self._press_retry_now(self.rec)
                self.assertEqual((self.rec.status, self.rec.last_error), ("Failed", None))

    def test_the_report_sees_what_happened_since_the_selection(self):
        """Staff resolved the retry or submitted the draft after the daily run selected it."""
        draft = self._die_after_fence(self.rec)
        for doctype, name, values in (
            ("Direct Debit Batch", draft, {"docstatus": 1}),
            ("SEPA Payment Retry", self.rec.name, {"status": "Resolved"}),
        ):
            with self.subTest(doctype):
                original = frappe.db.get_value(doctype, name, list(values), as_dict=True)
                frappe.db.set_value(doctype, name, values, update_modified=False)
                payment_retry._report_stopped_retry(self.rec.name, draft, None)
                self.rec.reload()
                self.assertNotEqual(self.rec.status, "Error")
                self.assertIsNone(self.rec.last_error)
                frappe.db.set_value(doctype, name, original, update_modified=False)

    def test_an_older_draft_of_a_retry_does_not_make_it_an_error(self):
        """An earlier attempt left a draft; the batch of the last one was cancelled by staff."""
        draft = self._die_after_fence(self.rec, days_ago=1)
        frappe.db.set_value("Direct Debit Batch", draft, "creation", add_days(today(), -4), update_modified=False)
        self._create_commit_point_4732()
        self._assert_left_alone()
        self.assertIsNone(self.rec.last_error)

    def test_drafts_that_wait_for_staff_do_not_use_up_the_limit(self):
        draft = self._die_after_fence(self.rec, days_ago=2)
        frappe.db.set_value("Direct Debit Batch", draft, "sepa_message_id", "BATCH-X", update_modified=False)
        self.rec = self._committed_record_4732()
        self._die_after_fence(self.rec)
        with patch.object(payment_retry, "DAILY_RETRY_SWEEP_LIMIT", 1):
            self.assertEqual(self._sweep(), {"errors": 0, "reopened": 1})

    def test_a_paid_invoice_is_left_alone(self):
        self._die_after_fence(self.rec)
        frappe.db.set_value("Sales Invoice", self.invoice.name, {"outstanding_amount": 0, "status": "Paid"})
        self._create_commit_point_4732()
        self._assert_left_alone()

    def _put_in_another_batch(self, draft):
        other = frappe.copy_doc(frappe.get_doc("Direct Debit Batch", draft))
        other.update({"docstatus": 0, "batch_date": today(), "batch_description": "Regular run"})
        other.insert()
        self._create_commit_point_4732()
        return other.name

    def test_an_invoice_in_another_batch_makes_it_an_error_and_cancels_the_draft(self):
        """The draft may still belong to a process that runs: cancelled, it cannot be submitted any more."""
        draft = self._die_after_fence(self.rec)
        other = self._put_in_another_batch(draft)
        self.assertEqual(self._sweep()["reopened"], 0)
        self.rec.reload()
        self.assertEqual((self.rec.status, self._batches_4659()), ("Error", {draft: 2, other: 0}))
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", draft, "status"), "Cancelled")
        self.assertIn(f"The invoice is in Direct Debit Batch {other}", self.rec.last_error)
        self.assertIn(f"{draft} was never submitted and is now cancelled", self.rec.last_error)

    def test_a_changed_draft_of_an_invoice_in_another_batch_is_not_cancelled(self):
        draft = self._die_after_fence(self.rec)
        other = self._put_in_another_batch(draft)
        frappe.db.set_value("Direct Debit Batch", draft, "modified", frappe.utils.now(), update_modified=False)
        self._create_commit_point_4732()
        self._assert_left_alone("Error")
        self.assertIn(f"The invoice is in Direct Debit Batch {other}", self.rec.last_error)
        self.assertIn(f"Discard {draft}", self.rec.last_error)

    def test_a_job_timeout_stops_the_repair(self):
        self._die_after_fence(self.rec)
        with driver_fault(0, frames={"_reopen_unsubmitted_retry"}, error_class=JobTimeoutException) as fired:
            with self.assertRaises(JobTimeoutException):
                self._sweep()
        self.assertTrue(fired)

    def test_one_that_fails_does_not_stop_the_others(self):
        self.expectErrorLog("Stopped payment retry not repaired")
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
        ((draft, _docstatus),) = self._batches_4659().items()
        return self._on_second_connection(
            outcome, lambda: frappe.get_doc("Direct Debit Batch", draft).submit(), before_commit
        )

    def _assert_collected_once_by_the_person(self, rec, outcome):
        self.assertEqual(outcome, {"done": True})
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


class TestSomebodyElseActsFirst4732(_Interrupted4732):
    """Staff or the daily run change the draft or the record on a second connection, then the error comes."""

    def _interrupt_after(self, rec, work, fault="1205"):
        outcome = {}
        self._interrupt(
            rec, fault, on_fence=lambda: self._on_second_connection(outcome, work).join(WAIT_SECONDS)
        )
        self.assertEqual(outcome, {"done": True})

    def _discard_draft(self):
        ((draft, _docstatus),) = self._batches_4659().items()
        frappe.get_doc("Direct Debit Batch", draft).discard()

    def _assert_cancelled_draft_reported(self, rec):
        ((draft, docstatus),) = self._batches_4659().items()
        self.assertEqual((rec.status, docstatus), ("Error", 2))
        self.assertIn(f"{draft} was cancelled", rec.last_error)
        self.assertIn("nothing was collected", rec.last_error)
        self.assertNotIn("may be collected", rec.last_error)

    def test_a_draft_that_staff_discarded_is_not_called_collected(self):
        for fault in ("1213", "1205", "job timeout"):
            with self.subTest(fault):
                rec = self._committed_record_4732()
                self._interrupt_after(rec, self._discard_draft, fault)
                self._assert_cancelled_draft_reported(rec)

    def test_a_draft_that_staff_discarded_for_another_batch_is_an_error(self):
        """The other batch was not made by a retry, so no other run took this retry over."""
        rec = self._committed_record_4732()

        def discard_and_put_in_another_batch():
            ((draft, _docstatus),) = self._batches_4659().items()
            other = frappe.copy_doc(frappe.get_doc("Direct Debit Batch", draft))
            self._discard_draft()
            other.update({"batch_date": today(), "batch_description": "Regular run"})
            other.insert()

        self._interrupt_after(rec, discard_and_put_in_another_batch)
        self.assertEqual(rec.status, "Error")
        self.assertIn("was cancelled", rec.last_error)

    def test_a_cancelled_batch_that_had_a_file_is_not_called_uncollected(self):
        rec = self._committed_record_4732()

        def file_and_cancel():
            ((draft, _docstatus),) = self._batches_4659().items()
            frappe.db.set_value("Direct Debit Batch", draft, {"docstatus": 2, "sepa_message_id": "BATCH-X"})

        self._interrupt_after(rec, file_and_cancel)
        self.assertEqual(rec.status, "Error")
        self.assertIn("may be collected", rec.last_error)

    def test_a_retry_that_staff_resolved_stays_resolved(self):
        rec = self._committed_record_4732()
        self._interrupt_after(rec, lambda: frappe.db.set_value("SEPA Payment Retry", rec.name, "status", "Resolved"))
        self.assertEqual((rec.status, rec.last_error), ("Resolved", None))

    def _overtaken_by_the_daily_run(self, rec):
        self._a_day_passes(rec)
        payment_retry.execute_scheduled_payment_retries()

    def _assert_collected_by_the_daily_run(self, rec):
        self.assertEqual((rec.status, rec.last_error), ("Retried", None))
        drafts, live = self._drafts_and_live()
        self.assertEqual((drafts, len(live)), ([], 1))

    def test_a_slow_process_does_not_change_a_retry_that_the_daily_run_collected(self):
        for fault in ("1213", "1205", "job timeout"):
            with self.subTest(fault):
                rec = self._committed_record_4732()
                self._interrupt_after(rec, lambda: self._overtaken_by_the_daily_run(rec), fault)
                self._assert_collected_by_the_daily_run(rec)

    def test_a_slow_process_that_goes_on_after_the_daily_run_collected(self):
        """No fault is injected: its own submit is refused by the database or by frappe."""
        self.expectErrorLog("Payment retry failed")
        rec, outcome = self._committed_record_4732(), {}
        real = frappe.db.savepoint
        me = threading.current_thread()

        def daily_run_first(name):
            if name == "retry_submit" and threading.current_thread() is me:
                # A snapshot from before the daily run: the submit then gets a real 1020 on MariaDB 11.8.
                frappe.db.sql("SELECT 1 FROM `tabDirect Debit Batch` LIMIT 1")
                work = lambda: self._overtaken_by_the_daily_run(rec)  # noqa: E731
                self._on_second_connection(outcome, work).join(WAIT_SECONDS)
            return real(name)

        with patch.object(frappe.db, "savepoint", side_effect=daily_run_first):
            with self.assertRaises((frappe.QueryDeadlockError, frappe.TimestampMismatchError)):
                frappe.get_attr(FORM_METHOD)(retry_record=rec.name)
        frappe.db.rollback()
        rec.reload()
        self.assertEqual(outcome, {"done": True})
        self._assert_collected_by_the_daily_run(rec)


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
