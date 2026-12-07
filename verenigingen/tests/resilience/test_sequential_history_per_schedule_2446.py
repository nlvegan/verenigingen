# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""
#2446 item 3: ``_process_sequential`` must write a schedule's payment history in the same
unit as its invoice, not after the loop.

Under ``frappe.flags.bulk_invoice_generation`` the Sales Invoice on-submit hook SKIPS the
payment-history update, so ``bulk_update_payment_history`` is the only writer on this path.
It used to run after the loop (after the final commit). Since #2359 each schedule's invoice
is committed as it goes, so a job timeout (#2235 lets it propagate) landing in the post-loop
update left every committed invoice without its history entry until the twice-daily
``refresh_all_member_financial_histories`` happened to run.

Instrument, stated: ``frappe.db.commit`` is replaced by a recorder that does NOT commit (the
test transaction stays rollback-able) and snapshots, at that moment, the generated invoices
and the Member Payment History rows in the session. The invariant checked is "no commit is
issued while a generated invoice lacks its history row". The job timeout is injected at
``MemberFinancialHistoryManager.add_or_update_entry`` for the SECOND history write; invoices
are built by the real generation flow. The recorder proves what each commit would persist,
not survival across a real rollback.
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate, today
from rq.timeouts import JobTimeoutException

from verenigingen.services.billing.bulk_invoice_generation_service import (
    BulkGenerationResult,
    get_bulk_invoice_generation_service,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.member_financial_history_manager import MemberFinancialHistoryManager


class TestSequentialHistoryPerSchedule2446(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.schedules = [self._make_history_probe_schedule_2446(f"Hist2446{i}") for i in range(2)]
        self.members = [frappe.db.get_value("Membership Dues Schedule", s, "member") for s in self.schedules]
        self.customers = [frappe.db.get_value("Member", m, "customer") for m in self.members]

    def _make_history_probe_schedule_2446(self, first_name):
        member = self.create_test_member(first_name=first_name, last_name="Probe", birth_date="1975-09-09")
        self.create_test_membership(member_name=member.name, membership_type_name="Regular Member")
        name = frappe.get_all(
            "Membership Dues Schedule", filters={"member": member.name, "status": "Active"}, limit=1
        )[0].name
        frappe.db.set_value("Membership Dues Schedule", name, "next_invoice_date", add_days(today(), -1))
        return name

    def _invoices_2446(self):
        return set(frappe.get_all("Sales Invoice", filters={"customer": ["in", self.customers]}, pluck="name"))

    def _history_invoices_2446(self):
        return set(
            frappe.get_all(
                "Member Payment History",
                filters={"parent": ["in", self.members], "parenttype": "Member"},
                pluck="invoice",
            )
        )

    def _run_sequential_2446(self, *, timeout_on_second_history_write):
        """Run the sequential path; return (commit snapshots, raised)."""
        snapshots = []
        real_add = MemberFinancialHistoryManager.add_or_update_entry

        writes = []

        def add_entry(manager, *args, **kwargs):
            writes.append(args)
            if timeout_on_second_history_write and len(writes) == 2:
                raise JobTimeoutException("t")
            return real_add(manager, *args, **kwargs)

        def record_commit(*a, **k):
            snapshots.append((self._invoices_2446(), self._history_invoices_2446()))

        raised = False
        with patch.object(MemberFinancialHistoryManager, "add_or_update_entry", add_entry), patch.object(
            frappe.db, "commit", side_effect=record_commit
        ):
            try:
                self.result = BulkGenerationResult()
                get_bulk_invoice_generation_service()._process_sequential(
                    self.schedules, getdate(today()), test_mode=False, result=self.result
                )
            except JobTimeoutException:
                raised = True
        return snapshots, raised

    def test_no_commit_persists_an_invoice_without_its_history_when_history_times_out(self):
        snapshots, raised = self._run_sequential_2446(timeout_on_second_history_write=True)
        self.assertTrue(raised, "fixture: the injected job timeout must reach the caller (#2235)")
        self.assertTrue(snapshots, "fixture: the first schedule must have been committed")
        committed_without_history = [
            sorted(invoices - history) for invoices, history in snapshots if invoices - history
        ]
        self.assertEqual(
            committed_without_history,
            [],
            "a commit was issued while a generated invoice had no payment-history row; a "
            "timeout in the history update then leaves it that way (#2446 item 3)",
        )
        # Control against the wrong fix 'drop the history update': the first schedule's
        # invoice must be committed WITH its history (the unit survives, not nothing).
        first = frappe.get_all("Sales Invoice", filters={"customer": self.customers[0]}, pluck="name")
        self.assertTrue(first, "fixture: the first schedule must have produced an invoice")
        self.assertTrue(
            any(set(first) <= invoices and set(first) <= history for invoices, history in snapshots),
            "the first schedule's invoice was never committed together with its history row",
        )

    def test_normal_run_writes_history_for_every_invoice_and_counts_each_member_once(self):
        """Control: without a timeout both invoices get history and the count is per member."""
        snapshots, raised = self._run_sequential_2446(timeout_on_second_history_write=False)
        self.assertFalse(raised)
        invoices = self._invoices_2446()
        self.assertEqual(len(invoices), 2, "fixture: both schedules must have produced an invoice")
        self.assertEqual(self._history_invoices_2446() & invoices, invoices)
        self.assertEqual(self.result.generated, 2)
        self.assertEqual(self.result.payment_history_updates, 2)
        self.assertEqual(self.result.errors, [])
