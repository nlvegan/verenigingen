"""
#4816: the daily bank reconciliation job.

* Two runs at the same time booked a settlement's payout and fee twice. The runs here are threads with
  their own frappe context and their own database connection, so the locks and snapshots are real.
* The job's time limit was caught, and the run went on.

Mollie is answered by a stubbed transport (``HTTPAdapter.send``); nothing leaves the process.
"""

import signal
import threading
from unittest.mock import patch

import frappe
from frappe.model.document import Document
from frappe.utils import add_days, today
from rq.timeouts import JobTimeoutException

from verenigingen.tests.fixtures.mollie_account_fixtures import provisioned_mollie_settings
from verenigingen.tests.payment.test_bank_transaction_reconciliation import BTRBase
from verenigingen.tests.support.mollie_transport_stub import stub_mollie_transport
from verenigingen.tests.support.no_worker_dispatch import NoWorkerDispatch
from verenigingen.tests.support.non_resumable_errors import deadlock, lock_wait_timeout
from verenigingen.verenigingen_payments.core.compliance.audit_trail import ImmutableAuditTrail, get_audit_trail
from verenigingen.verenigingen_payments.services.donation_journal_entry_creator import (
    DonationJournalEntryCreator,
)
from verenigingen.verenigingen_payments.utils import (
    bank_transaction_reconciliation as btr,
    bank_transaction_status as bts,
)

JOB_4816 = "verenigingen.verenigingen_payments.utils.bank_transaction_reconciliation.reconcile_bank_transactions"
PROCESSED = "Mollie Settlement Processed"
WAIT = 60


def _time_limit():
    return JobTimeoutException("Task exceeded maximum timeout value (stubbed)")


class _SettlementJobBase4816(NoWorkerDispatch, BTRBase):
    """One settlement: a payment of 30 for an invoice, a donation of 20 the webhook already booked,
    costs of 1.50 and a payout of 48.50. Everything is committed, so other connections see it."""

    def setUp(self):
        super().setUp()
        self.expectErrorLog("Mollie", "mollie", "stubbed")
        settings = provisioned_mollie_settings(company=self.company)
        self.accounts = settings.__enter__()
        self.addCleanup(settings.__exit__, None, None, None)
        waiting = patch("verenigingen.verenigingen_payments.core.resilience.retry_policy.time.sleep")
        waiting.start()
        self.addCleanup(waiting.stop)
        self._create_committed_settlement_4816()
        self.answers = {
            "settlements": lambda request: (200, self._list_4816("settlements", [self.settlement])),
            self.settlement_id: lambda request: (200, self.settlement),
            "payments": lambda request: (200, self._list_4816("payments", self.payments)),
        }
        stub_mollie_transport(self, self.answers)

    def _create_committed_settlement_4816(self):
        token = frappe.generate_hash(length=6)
        self.settlement_id = f"stl_4816_{token}"
        self.reference = f"4816{token}.2612.01".upper()
        self.invoice = self._make_member_with_invoice(first_name="S4816", grand_total=30.0)["invoice"]
        donation_payment = f"tr_donation_{token}"
        self._book_donation_4816(donation_payment)
        self.settlement = {
            "id": self.settlement_id,
            "reference": self.reference,
            "amount": {"value": "48.50", "currency": "EUR"},
            "settledAt": f"{today()}T10:00:00+00:00",
            "periods": {"2026": {"12": {"costs": [{"amountNet": {"value": "1.50"}}]}}},
        }
        self.invoice_payment = f"tr_invoice_{token}"
        self.payments = [
            {
                "id": self.invoice_payment,
                "metadata": {"invoice_id": self.invoice.name},
                "amount": {"value": "30.00", "currency": "EUR"},
            },
            {"id": donation_payment, "amount": {"value": "20.00", "currency": "EUR"}},
        ]
        self.deposit = self._create_committed_deposit_4816(today())

    @staticmethod
    def _list_4816(key, items):
        return {"_embedded": {key: items}, "_links": {"next": None}}

    def _create_committed_deposit_4816(self, date):
        """Committed (with all that was made before it): the other connections must see it."""
        name = self._make_bank_transaction(
            deposit=48.5,
            description=f"REF {self.reference} Mollie betalingen",
            date=date,
            bank_account=self.accounts["bank_account_doc"],
            submit=True,
        ).name
        frappe.db.commit()
        return name

    def _book_donation_4816(self, payment_id):
        """Probe shortcut: the entry the donation webhook leaves (Dr clearing / Cr income)."""
        entry = frappe.new_doc("Journal Entry")
        entry.update({"voucher_type": "Journal Entry", "company": self.company, "posting_date": today()})
        entry.update({"cheque_no": payment_id, "cheque_date": today()})
        income = DonationJournalEntryCreator()._get_config(self.company)["income_account"]
        entry.append(
            "accounts", {"account": self.accounts["clearing_account"], "debit_in_account_currency": 20}
        )
        entry.append("accounts", {"account": income, "credit_in_account_currency": 20})
        entry.insert()
        entry.submit()

    def _window_4816(self, date=None):
        date = date or today()
        return {"bank_account": self.accounts["bank_account_doc"], "from_date": date, "to_date": date}

    def _booked_4816(self, own_transaction=False):
        """What is booked; with ``own_transaction`` also what the run left here without a commit."""
        if not own_transaction:
            frappe.db.rollback()  # leave this connection's snapshot
        entries = frappe.get_all(
            "Journal Entry",
            filters={"custom_mollie_settlement_id": self.settlement_id, "docstatus": ["<", 2]},
            fields=["voucher_type", "total_debit"],
        )
        return {
            "payment": frappe.get_all(
                "Payment Entry",
                filters={"custom_mollie_payment_id": self.invoice_payment, "docstatus": ["<", 2]},
                pluck="received_amount",
            ),
            "payout": [e.total_debit for e in entries if e.voucher_type == "Bank Entry"],
            "fee": [e.total_debit for e in entries if e.voucher_type == "Journal Entry"],
        }

    ONCE = {"payment": [30.0], "payout": [48.5], "fee": [1.5]}
    NOTHING = {"payment": [], "payout": [], "fee": []}

    def _marker_4816(self, deposit=None):
        return frappe.db.get_value("Bank Transaction", deposit or self.deposit, bts.FIELD)

    def _failure_comments_4816(self, deposit=None):
        return frappe.get_all(
            "Comment",
            filters={
                "reference_doctype": "Bank Transaction",
                "reference_name": deposit or self.deposit,
                "content": ["like", "%Reconciliation failed%"],
            },
            pluck="content",
        )


class TestTwoRunsAtOnce4816(_SettlementJobBase4816):
    def setUp(self):
        super().setUp()
        self.threads, self.errors, self.results = [], {}, {}

    def _create_concurrent_run_4816(self, name, work, snapshot_isolation, after=None):
        """``work()`` on a connection of its own. As in ``ScheduledJobType.execute``, the commit comes
        after the job function has returned; ``after()`` runs between the two.

        It has to commit for real: whether the other run sees these rows is what is tested. The
        connection is new, so nothing but this run's own work is committed.
        """
        site, sites_path = frappe.local.site, frappe.local.sites_path

        def body():
            try:
                frappe.init(site=site, sites_path=sites_path)
                frappe.connect()
                frappe.flags.in_test = True
                if frappe.db.sql("SHOW VARIABLES LIKE 'innodb_snapshot_isolation'"):
                    frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {snapshot_isolation}")
                try:
                    self.results[name] = work()
                    if after:
                        after()
                    frappe.db.commit()
                except Exception:
                    frappe.db.rollback()
                    raise
            except Exception as error:
                self.errors[name] = error
            finally:
                frappe.destroy()

        thread = threading.Thread(target=body, name=name)
        self.threads.append(thread)
        self.addCleanup(thread.join, WAIT)
        thread.start()
        return thread

    def _job_4816(self):
        return btr.reconcile_bank_transactions(**self._window_4816())

    def _run_without_job_lock_4816(self, date=None):
        """The job without its own lock: that one ends before the scheduler commits, and a test that
        relies on it says nothing about the locks around the booking."""

        def work():
            manager = btr.PaymentReconciliationManager(commit_each_deposit=True)
            return manager.reconcile_bank_transactions(**self._window_4816(date))

        return work

    def _webhook_booked_everything_4816(self):
        """No invoice payment left to book. Its Payment Entry has a unique key, which stops a second
        run early; without one nothing stood between two runs and a second payout and fee."""
        del self.payments[0]
        self.ONCE = {"payment": [], "payout": [48.5], "fee": [1.5]}

    def _pause_4816(self, resource, name):
        """Stop run *name* when it asks Mollie for *resource*; returns (reached, go on)."""
        reached, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)
        answer = self.answers[resource]

        def paused(request):
            if threading.current_thread().name == name and not reached.is_set():
                reached.set()
                go_on.wait(WAIT)
            return answer(request)

        self.answers[resource] = paused
        return reached, go_on

    def _finish_4816(self, *threads):
        for thread in threads:
            thread.join(WAIT)
            self.assertFalse(thread.is_alive(), f"run {thread.name} did not finish")
        self.assertEqual(self.errors, {})

    def _run_beside_the_scheduler_commit_4816(self, snapshot_isolation):
        returned, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)

        def hold():
            returned.set()
            go_on.wait(WAIT)

        first = self._create_concurrent_run_4816("first", self._job_4816, snapshot_isolation, after=hold)
        self.assertTrue(returned.wait(WAIT), self.errors)
        second = self._create_concurrent_run_4816("second", self._job_4816, snapshot_isolation)
        second.join(3)  # without the fix it can wait here for a row of the first
        go_on.set()
        self._finish_4816(first, second)
        self.assertEqual(self._booked_4816(), self.ONCE)
        self.assertEqual(self._marker_4816(), PROCESSED)
        self.assertEqual(self._failure_comments_4816(), [])

    def test_a_run_that_starts_before_the_scheduler_commits_books_nothing_again(self):
        self._run_beside_the_scheduler_commit_4816("OFF")

    def test_the_same_with_snapshot_isolation(self):
        self._run_beside_the_scheduler_commit_4816("ON")

    def test_the_same_when_the_webhook_booked_every_payment(self):
        self._webhook_booked_everything_4816()
        self._run_beside_the_scheduler_commit_4816("OFF")

    def _run_beside_a_busy_one_4816(self, second_deposit_date):
        """The second run comes while the first has the settlement but not yet its payments."""
        reached, go_on = self._pause_4816("payments", "first")
        first = self._create_concurrent_run_4816("first", self._run_without_job_lock_4816(), "OFF")
        self.assertTrue(reached.wait(WAIT), self.errors)
        second = self._create_concurrent_run_4816(
            "second", self._run_without_job_lock_4816(second_deposit_date), "OFF"
        )
        self._finish_4816(second)
        self.assertEqual(self.results["second"]["total_transactions"], 1, "premise: it was in the pool")
        self.assertEqual(self.results["second"]["matched"], 0)
        self.assertEqual(self._booked_4816(), self.NOTHING)
        go_on.set()
        self._finish_4816(first)
        self.assertEqual(self._booked_4816(), self.ONCE)

    def test_a_deposit_another_run_is_booking_is_left_alone(self):
        self._run_beside_a_busy_one_4816(today())
        self.assertEqual(self._marker_4816(), PROCESSED)
        self.assertEqual(self._failure_comments_4816(), [])

    def test_a_deposit_that_another_run_matched_to_another_settlement_is_left_alone(self):
        """Mollie's list changes between the two runs, so only the lock on the deposit is shared."""
        self._webhook_booked_everything_4816()
        other_id = f"{self.settlement_id}_b"
        other = {**self.settlement, "id": other_id}
        self.answers[other_id] = lambda request: (200, other)
        self.answers["settlements"] = lambda request: (
            200,
            self._list_4816(
                "settlements", [other if threading.current_thread().name == "second" else self.settlement]
            ),
        )
        reached, go_on = self._pause_4816("payments", "first")
        first = self._create_concurrent_run_4816("first", self._run_without_job_lock_4816(), "OFF")
        self.assertTrue(reached.wait(WAIT), self.errors)
        second = self._create_concurrent_run_4816("second", self._run_without_job_lock_4816(), "OFF")
        self._finish_4816(second)
        go_on.set()
        self._finish_4816(first)
        booked = self._booked_4816()
        ids = {"custom_mollie_settlement_id": other_id, "docstatus": ["<", 2]}
        for_other = frappe.get_all("Journal Entry", filters=ids, pluck="total_debit")
        self.assertEqual((booked, for_other), (self.ONCE, []))
        self.assertEqual(self.results["second"]["total_transactions"], 1, "premise: it was in the pool")
        self.assertEqual(self.results["second"]["matched"], 0)

    def test_every_lock_name_holds_the_site(self):
        """GET_LOCK is server-wide: another site's job must not stop this one, nor hold its deposits."""

        def names(site):
            taken = []
            # The other site has no log folder to report the refusal in.
            with patch.object(frappe.local, "site", site), patch.object(frappe, "logger"):
                with patch.object(btr, "get_lock", lambda name, timeout: taken.append(name)):
                    self.assertIsNone(self._job_4816(), "premise: the lock of the job was refused")
                return taken + btr.PaymentReconciliationManager._booking_lock_names(
                    {"name": self.deposit}, {"type": "mollie_settlement", "reference": self.settlement_id}
                )

        here, elsewhere = names(frappe.local.site), names("another-site.example")
        self.assertEqual(len(set(here)), 3, "the job, the deposit and its settlement")
        self.assertEqual(set(here) & set(elsewhere), set())
        self.assertLessEqual(max(map(len, here)), 64, "the limit of GET_LOCK")

    def test_a_second_deposit_of_a_busy_settlement_stays_for_the_next_run(self):
        yesterday = add_days(today(), -1)
        other = self._create_committed_deposit_4816(yesterday)
        self._run_beside_a_busy_one_4816(yesterday)
        self.assertNotIn(self._marker_4816(other), bts.TERMINAL_OUTCOMES)
        self.assertEqual(self._failure_comments_4816(other), [], "no try is counted")
        # The next run takes it, and finds the settlement booked.
        self._finish_4816(
            self._create_concurrent_run_4816("third", self._run_without_job_lock_4816(yesterday), "OFF")
        )
        self.assertEqual(self._booked_4816(), self.ONCE)

    def test_the_locks_end_after_the_booking_is_committed(self):
        releasing, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)
        release = btr.release_lock

        def paused(lock_name):
            if lock_name.startswith("btr_book:"):
                releasing.set()
                go_on.wait(WAIT)
            return release(lock_name)

        # Not a stub: the real release runs, after this test has looked.
        with patch.object(btr, "release_lock", paused):
            run = self._create_concurrent_run_4816("first", self._run_without_job_lock_4816(), "OFF")
            self.assertTrue(releasing.wait(WAIT), self.errors)
            self.assertEqual(self._booked_4816(), self.ONCE, "visible to others before the lock goes")
            go_on.set()
            self._finish_4816(run)

    def _run_with_an_older_view_4816(self, second_deposit_date, snapshot_isolation):
        """The second run has read the pool, then the first books everything and commits, and only
        then the second gets to its deposit. Nobody holds a lock any more at that point."""
        reached, go_on = self._pause_4816("settlements", "second")
        second = self._create_concurrent_run_4816(
            "second", self._run_without_job_lock_4816(second_deposit_date), snapshot_isolation
        )
        self.assertTrue(reached.wait(WAIT), self.errors)
        first = self._run_without_job_lock_4816()
        self._finish_4816(self._create_concurrent_run_4816("first", first, snapshot_isolation))
        self.assertEqual(self._booked_4816(), self.ONCE, "premise: the first run booked it")
        go_on.set()
        self._finish_4816(second)
        self.assertEqual(self._booked_4816(), self.ONCE)

    def test_a_run_with_an_older_view_of_the_deposit_books_nothing_again(self):
        self._run_with_an_older_view_4816(today(), "OFF")
        self.assertEqual(self._failure_comments_4816(), [])
        self.assertEqual(self.results["second"]["matched"], 0, "it is not processed a second time")

    def test_an_older_view_when_the_webhook_booked_every_payment(self):
        self._webhook_booked_everything_4816()
        self._run_with_an_older_view_4816(today(), "OFF")

    def test_an_older_view_of_a_settlement_the_webhook_booked(self):
        self._webhook_booked_everything_4816()
        yesterday = add_days(today(), -1)
        self._create_committed_deposit_4816(yesterday)
        self._run_with_an_older_view_4816(yesterday, "OFF")

    def test_a_run_with_an_older_view_of_the_settlement_books_nothing_again(self):
        yesterday = add_days(today(), -1)
        other = self._create_committed_deposit_4816(yesterday)
        self._run_with_an_older_view_4816(yesterday, "OFF")
        self.assertEqual(self._failure_comments_4816(other), [])

    def test_an_older_view_with_snapshot_isolation(self):
        self._run_with_an_older_view_4816(today(), "ON")
        self.assertEqual(self._failure_comments_4816(), [])


class TestTimeLimitOfTheJob4816(_SettlementJobBase4816):
    def _faults_4816(self, make):
        """Places in the job, each inside another ``try``; every fault is raised at the real call."""

        def refuse(*args, **kwargs):
            raise make()

        manager = btr.PaymentReconciliationManager
        yield "settlement list", patch.dict(self.answers, {"settlements": refuse})
        yield "payment list", patch.dict(self.answers, {"payments": refuse})
        yield "a payment", patch.object(manager, "_create_mollie_payment_entry", refuse)
        yield "the payout", patch.object(manager, "_book_settlement_payout", refuse)
        yield "the fee", patch.object(manager, "_create_mollie_fee_entry", refuse)
        yield "a comment", patch.object(Document, "add_comment", refuse)

        def only_deposit(doc, *args, _save=Document.save, **kwargs):
            return refuse() if doc.doctype == "Bank Transaction" else _save(doc, *args, **kwargs)

        yield "saving the deposit", patch.object(Document, "save", only_deposit)

    def _every_fault_ends_the_run_4816(self, make):
        for place, fault in self._faults_4816(make):
            with self.subTest(place=place):
                with fault, self.assertRaises(type(make())):
                    btr.reconcile_bank_transactions(**self._window_4816())
                self.assertEqual(self._booked_4816(own_transaction=True), self.NOTHING)
                self.assertNotIn(self._marker_4816(), bts.TERMINAL_OUTCOMES)
                self.assertEqual(self._failure_comments_4816(), [], "no try is counted")
        btr.reconcile_bank_transactions(**self._window_4816())
        self.assertEqual(self._booked_4816(), self.ONCE, "the next run books it")
        self.assertEqual(self._marker_4816(), PROCESSED)

    def test_the_time_limit_ends_the_run_and_leaves_nothing_half_booked(self):
        self._every_fault_ends_the_run_4816(_time_limit)

    def test_a_deadlock_ends_the_run_and_leaves_nothing_half_booked(self):
        self.expectErrorLog("Deadlock")
        self._every_fault_ends_the_run_4816(deadlock)

    def test_a_lock_wait_timeout_ends_the_run_and_leaves_nothing_half_booked(self):
        self.expectErrorLog("Lock wait")
        self._every_fault_ends_the_run_4816(lock_wait_timeout)

    def test_deposits_finished_before_the_time_limit_stay_booked(self):
        real = btr.PaymentReconciliationManager.match_transaction
        finished = []

        def second_deposit_is_cut(manager, transaction):
            if finished:
                raise _time_limit()
            finished.append(transaction["name"])
            return real(manager, transaction)

        self._create_committed_deposit_4816(today())
        with patch.object(btr.PaymentReconciliationManager, "match_transaction", second_deposit_is_cut):
            with self.assertRaises(JobTimeoutException):
                btr.reconcile_bank_transactions(**self._window_4816())
        self.assertEqual(self._booked_4816(), self.ONCE)
        self.assertEqual(self._marker_4816(finished[0]), PROCESSED)

    def _set_alarm_4816(self):
        def ring(signum, frame):
            raise _time_limit()

        previous = signal.signal(signal.SIGALRM, ring)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        self.addCleanup(signal.setitimer, signal.ITIMER_REAL, 0)
        signal.setitimer(signal.ITIMER_REAL, 8)

    def test_an_alarm_that_the_audit_trail_drops_still_ends_the_run(self):
        """The audit trail keeps a row it could not store for later, whatever the reason."""
        self.expectErrorLog("Audit Trail flush failed")
        self._set_alarm_4816()
        insert = ImmutableAuditTrail._insert_audit_row
        dropped = []

        def slow(trail, entry):
            if not dropped:
                dropped.append(entry)
                signal.pause()  # until the alarm
            return insert(trail, entry)

        every_entry = patch.object(get_audit_trail(), "buffer_size", 1)
        with every_entry, patch.object(ImmutableAuditTrail, "_insert_audit_row", slow):
            with self.assertRaises(JobTimeoutException) as raised:
                btr.reconcile_bank_transactions(**self._window_4816())
        self.assertIn("has passed", str(raised.exception), "premise: the alarm itself was dropped")
        self.assertEqual(self._booked_4816(), self.NOTHING)
        self.assertEqual(self._failure_comments_4816(), [])

    def test_a_real_alarm_that_code_below_drops_still_ends_the_run(self):
        """The alarm goes off once. Here code the job calls catches it, so only the job can notice."""
        dropped = []
        answer = self.answers["payments"]
        self._set_alarm_4816()

        def slow_and_careless(request):
            try:
                signal.pause()  # until the alarm
            except Exception as error:
                dropped.append(error)
            return answer(request)

        self.answers["payments"] = slow_and_careless
        with self.assertRaises(JobTimeoutException):
            btr.reconcile_bank_transactions(**self._window_4816())
        self.assertEqual(len(dropped), 1, "premise: the alarm went off below the job")
        self.assertEqual(self._booked_4816(), self.NOTHING)
        self.assertEqual(self._failure_comments_4816(), [])

    def test_the_scheduled_job_log_shows_a_cut_run_as_failed(self):
        job = frappe.get_doc("Scheduled Job Type", {"method": JOB_4816})
        before = set(frappe.get_all("Scheduled Job Log", {"scheduled_job_type": job.name}, pluck="name"))

        def refuse(request):
            raise _time_limit()

        with patch.dict(self.answers, {"settlements": refuse}):
            job.execute()
        (log,) = set(
            frappe.get_all("Scheduled Job Log", {"scheduled_job_type": job.name}, pluck="name")
        ) - before
        status, details = frappe.db.get_value("Scheduled Job Log", log, ["status", "details"])
        self.assertEqual(status, "Failed")
        self.assertIn("JobTimeoutException", details)

    def test_a_time_limit_reported_as_another_error_is_still_recognised(self):
        """Many helpers answer any failure with ``frappe.throw``; the cause is then only in the chain."""

        def refuse(*args, **kwargs):
            try:
                raise _time_limit()
            except JobTimeoutException:
                frappe.throw("stubbed: could not be booked")

        with patch.object(btr.PaymentReconciliationManager, "_book_settlement_payout", refuse):
            with self.assertRaisesRegex(frappe.ValidationError, "could not be booked"):
                btr.reconcile_bank_transactions(**self._window_4816())
        self.assertEqual(self._booked_4816(), self.NOTHING)
        self.assertEqual(self._failure_comments_4816(), [])

    def test_a_deadlock_that_a_hook_dropped_ends_the_run(self):
        """The server has thrown the Payment Entry away; only the missing savepoint still shows it."""
        self.expectErrorLog("SAVEPOINT")

        def submit(doc, *args, _submit=Document.submit, **kwargs):
            _submit(doc, *args, **kwargs)
            if doc.doctype == "Payment Entry":
                frappe.db.sql("rollback")  # what the server does to the victim of a deadlock

        with patch.object(Document, "submit", submit), self.assertRaisesRegex(Exception, "SAVEPOINT"):
            btr.reconcile_bank_transactions(**self._window_4816())
        self.assertEqual(self._booked_4816(own_transaction=True), self.NOTHING)
        self.assertEqual(self._failure_comments_4816(), [], "no try is counted")

    def test_the_time_limit_while_booking_an_invoice_match(self):
        self.expectErrorLog("Payment Entry")
        match = {"type": "invoice", "reference": self.invoice.name, "confidence": 0.95, "match_reason": "x"}
        deposit = self._make_bank_transaction(deposit=30.0, date=today())

        def refuse(doc, *args, _insert=Document.insert, **kwargs):
            if doc.doctype == "Payment Entry":
                raise _time_limit()
            return _insert(doc, *args, **kwargs)

        with patch.object(Document, "insert", refuse), self.assertRaises(JobTimeoutException):
            self.mgr.create_reconciliation(self._txn_dict(deposit), match)
        self.assertNotIn(self._marker_4816(deposit.name), bts.TERMINAL_OUTCOMES)
