"""#648: the payment-history drain enqueue must dedupe inside one transaction and honour bulk flags.

`frappe.enqueue(deduplicate=True)` checks for an existing job eagerly, but with
`enqueue_after_commit=True` the push is deferred with no second check, so N vouchers naming
one member in one transaction pushed N identical drain jobs. The spy sits at
`rq.queue.Queue.enqueue_call` (what frappe finally calls); the handler, `frappe.enqueue` and
the `after_commit` deferral are real. `after_commit.run()` stands in for the callback phase
of a commit (a bare commit in a test is a hard gate); CI has no worker, so jobs are counted,
not executed.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.support.payment_history_fixtures import MemberPaymentHistoryFixture
from verenigingen.utils import background_jobs


class TestPaymentHistoryDrainEnqueue648(MemberPaymentHistoryFixture):
    MEMBER_FIRST_NAME = "Drain648"

    def _journal_entry_naming(self, *customers):
        return frappe._dict(
            name="JV-648",
            accounts=[frappe._dict(party_type="Customer", party=c) for c in customers],
        )

    def _jobs_after_commit(self, fire_handlers):
        """Job ids pushed to rq when `fire_handlers()` runs and its transaction commits."""
        pushed = []

        def spy(queue_self, *args, **kwargs):
            pushed.append(kwargs.get("job_id"))

        # Mock justified: CI runs no RQ worker; the spy replaces only the final push.
        with patch("rq.queue.Queue.enqueue_call", spy):
            fire_handlers()
            frappe.db.after_commit.run()
        return pushed

    def _job_id(self):
        return f"{frappe.local.site}||fin_history_payment_{self.member.name}"

    def _handle(self, doc):
        background_jobs.queue_journal_entry_payment_history_update_handler(doc)

    def _clear_flags(self):
        for flag in ("in_migration", "in_migrate", "in_import", "bulk_invoice_generation"):
            frappe.flags.pop(flag, None)

    def setUp(self):
        super().setUp()
        self._clear_flags()
        self.addCleanup(self._clear_flags)
        frappe.db.after_commit.reset()
        self.forget_drain_claims()

    def test_two_vouchers_naming_one_member_push_one_job(self):
        doc = self._journal_entry_naming(self.member.customer)
        pushed = self._jobs_after_commit(lambda: [self._handle(doc), self._handle(doc)])
        self.assertEqual(pushed.count(self._job_id()), 1)

    def test_control_two_different_members_each_push_a_job(self):
        other = self.create_test_member(
            first_name="Other", last_name="Drain648", email="other.drain.648@test.invalid"
        )
        self.assertNotEqual(other.customer, self.member.customer)
        pushed = self._jobs_after_commit(
            lambda: self._handle(self._journal_entry_naming(self.member.customer, other.customer))
        )
        self.assertIn(self._job_id(), pushed)
        self.assertIn(f"{frappe.local.site}||fin_history_payment_{other.name}", pushed)

    def test_a_rolled_back_transaction_does_not_suppress_the_next_one(self):
        doc = self._journal_entry_naming(self.member.customer)
        self._jobs_after_commit(lambda: self._handle(doc))
        # What frappe.db.rollback() does to the callback managers (database.py), without
        # destroying this test's own member: run after_rollback, drop the pending after_commit.
        self._handle(doc)
        frappe.db.after_rollback.run()
        frappe.db.after_commit.reset()
        pushed = self._jobs_after_commit(lambda: self._handle(doc))
        self.assertEqual(pushed.count(self._job_id()), 1)

    def test_a_committed_transaction_does_not_suppress_the_next_one(self):
        doc = self._journal_entry_naming(self.member.customer)
        self.assertEqual(self._jobs_after_commit(lambda: self._handle(doc)).count(self._job_id()), 1)
        self.assertEqual(self._jobs_after_commit(lambda: self._handle(doc)).count(self._job_id()), 1)

    def test_bulk_flags_still_push_the_drain(self):
        """Skipping under a bulk flag would strand a stale row: the daily refresh only adds missing ones."""
        doc = self._journal_entry_naming(self.member.customer)
        for flag in ("in_migration", "in_migrate", "in_import", "bulk_invoice_generation"):
            with self.subTest(flag=flag):
                self.forget_drain_claims()
                frappe.db.after_commit.reset()
                frappe.flags[flag] = True
                try:
                    pushed = self._jobs_after_commit(lambda: self._handle(doc))
                finally:
                    frappe.flags.pop(flag, None)
                self.assertEqual(pushed.count(self._job_id()), 1)

    def test_a_raising_enqueue_does_not_suppress_the_next_voucher(self):
        doc = self._journal_entry_naming(self.member.customer)
        real = background_jobs.enqueue_deduplicated
        calls = []

        def raise_once(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise frappe.ValidationError("boom")
            return real(*args, **kwargs)

        # Fault injected at the enqueue boundary: a real enqueue failure cannot be produced on demand.
        with patch.object(background_jobs, "enqueue_deduplicated", raise_once):
            self.expectErrorLog("Failed to enqueue payment history update for journal entry")
            pushed = self._jobs_after_commit(lambda: [self._handle(doc), self._handle(doc)])
        self.assertEqual(pushed.count(self._job_id()), 1)
