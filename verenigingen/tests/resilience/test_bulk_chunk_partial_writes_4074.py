# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""
#4074: the scheduled dues job (``process_invoice_chunk`` and ``_process_sequential``) records a
failed schedule's error and carries on, and it commits per schedule (#2359). Without a
savepoint a failure AFTER the draft insert left that draft for the next commit to persist,
and a 1213/1205 (which dies, or half-applies, the whole transaction) was swallowed and the
loop carried on over it and committed.

Faults are injected at the REAL seam, ERPNext's ``SalesInvoice.submit`` / ``.insert`` (below
orchestrator and generator), never above the orchestrator. Fixtures are committed first (as
a real run's would be) so the full rollback a real 1213 performs cannot erase them.

RULING 2026-12-22 (maintainer, #4598, as #4147/#4432): a 1213/1205 on one schedule means roll that
schedule back, log it, count it failed and CARRY ON with the next. This replaces #4074's and #4095's
original "abort the run", which these tests used to pin; the tests below were changed for that
ruled behaviour (the abort assertions became skip-and-continue ones, with a control showing the
schedule AFTER the faulted one is invoiced), not to fit an accident. #4074's other guarantee stands:
nothing the faulted schedule wrote is ever committed.
"""

from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice
from frappe.utils import add_days, getdate, today

from verenigingen.services.billing.bulk_invoice_generation_service import (
    BulkGenerationResult,
    get_bulk_invoice_generation_service,
    process_invoice_chunk,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.member_financial_history_manager import MemberFinancialHistoryManager


def _run_chunk_4074(schedules):
    return process_invoice_chunk(schedules, chunk_id=1, total_chunks=1, cutoff_date=getdate(today()))


def _run_sequential_4074(schedules):
    return get_bulk_invoice_generation_service()._process_sequential(
        schedules, getdate(today()), test_mode=False, result=BulkGenerationResult()
    )


class TestBulkChunkPartialWrites4074(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.schedules = [self._make_schedule_4074(f"Bulk4074x{i}") for i in range(3)]
        self.customers = [
            frappe.db.get_value(
                "Member", frappe.db.get_value("Membership Dues Schedule", s, "member"), "customer"
            )
            for s in self.schedules
        ]
        self._create_committed_fixtures_4074()
        self.expectErrorLog("Chunk 1 Validation")
        self.expectErrorLog("Chunk 1 Error")
        self.expectErrorLog("Invoice Gen Fail")
        self.expectErrorLog("Membership Dues Generation")
        self.expectErrorLog("Chunk 1 Lock Error")
        self.expectErrorLog("Invoice Generation Lock Error")

    def tearDown(self):
        # Invoices the code under test committed are outside the test rollback.
        for customer in self.customers:
            for name in frappe.get_all("Sales Invoice", filters={"customer": customer}, pluck="name"):
                self.track_doc("Sales Invoice", name)
        super().tearDown()

    def _make_schedule_4074(self, first_name):
        member = self.create_test_member(first_name=first_name, last_name="Probe", birth_date="1975-09-09")
        self.create_test_membership(member_name=member.name, membership_type_name="Regular Member")
        name = frappe.get_all(
            "Membership Dues Schedule", filters={"member": member.name, "status": "Active"}, limit=1
        )[0].name
        # Earlier index sorts earlier in the list we pass, so order is by construction.
        frappe.db.set_value("Membership Dues Schedule", name, "next_invoice_date", add_days(today(), -1))
        return name

    def _create_committed_fixtures_4074(self):
        """`_create_*` keeps this commit a recognised fixture-helper commit."""
        frappe.db.commit()

    def _invoices_of(self, index):
        return frappe.get_all(
            "Sales Invoice",
            filters={"customer": self.customers[index]},
            fields=["name", "docstatus"],
        )

    def _run_faulting(self, runner, method, fault_on_call, error_class, message):
        """Run ``runner`` with SalesInvoice.<method> raising ``error_class(message)`` on its Nth call.

        A fault that is a QueryDeadlockError rolls the whole transaction back first, as the
        server does. Returns (calls, commits_after_fault, raised_or_result)."""
        real = getattr(SalesInvoice, method)
        calls, commits_after_fault = [], []
        real_commit = frappe.db.commit

        def faulting(doc, *args, **kwargs):
            calls.append(doc.name)
            if len(calls) == fault_on_call:
                if issubclass(error_class, (frappe.QueryDeadlockError, frappe.QueryTimeoutError)):
                    real_commit()  # keep what earlier schedules committed ...
                    frappe.db.rollback()  # ... and drop everything uncommitted, as the server does
                raise error_class(message)
            return real(doc, *args, **kwargs)

        def recording_commit(*args, **kwargs):
            if len(calls) >= fault_on_call:
                commits_after_fault.append(len(calls))
            return real_commit(*args, **kwargs)

        outcome = None
        with patch.object(SalesInvoice, method, faulting), patch.object(
            frappe.db, "commit", side_effect=recording_commit
        ):
            try:
                outcome = runner(self.schedules)
            except BaseException as e:  # the test inspects exactly what escaped
                outcome = e
        return calls, commits_after_fault, outcome

    # ---- (1) a failed schedule leaves no committed draft ---------------------------------
    def _assert_failed_schedule_leaves_no_draft(self, runner):
        calls, _, outcome = self._run_faulting(
            runner, "submit", 1, frappe.ValidationError, "injected submit failure (#4074)"
        )
        self.assertNotIsInstance(outcome, BaseException, outcome)
        self.assertEqual(len(calls), 3, "an ordinary ValidationError must not stop the run")
        self.assertEqual(self._invoices_of(0), [], "the failed schedule's draft was committed")
        for index in (1, 2):
            self.assertEqual([i.docstatus for i in self._invoices_of(index)], [1])
        # CONTROL for 'wrap the whole handler in the savepoint': the failure bookkeeping
        # (retry tracking) is written AFTER the rollback and must survive it.
        self.assertEqual(
            frappe.db.get_value("Membership Dues Schedule", self.schedules[0], "custom_invoice_retry_count"),
            1,
        )

    def test_chunk_failed_schedule_leaves_no_committed_draft(self):
        self._assert_failed_schedule_leaves_no_draft(_run_chunk_4074)

    def test_sequential_failed_schedule_leaves_no_committed_draft(self):
        self._assert_failed_schedule_leaves_no_draft(_run_sequential_4074)

    # ---- (2) a deadlock skips that schedule, the next one is still invoiced (ruling #4598) ---
    def _assert_lock_error_skips_schedule(self, runner, error_class, label):
        calls, _, outcome = self._run_faulting(
            runner, "insert", 2, error_class, f"injected {label} (#4074)"
        )
        self.assertNotIsInstance(outcome, BaseException, f"the run must carry on, got {outcome!r}")
        self.assertEqual(len(calls), 3, "the schedule after the faulted one was never attempted")
        # What the run committed before the fault is real; nothing from the faulted schedule ...
        self.assertEqual([i.docstatus for i in self._invoices_of(0)], [1])
        self.assertEqual(self._invoices_of(1), [], "the faulted schedule's work was committed")
        # ... and CONTROL: the schedule AFTER the faulted one IS invoiced and committed.
        self.assertEqual([i.docstatus for i in self._invoices_of(2)], [1])
        self.assertEqual(outcome.generated, 2)
        self.assertEqual(len([e for e in outcome.errors if self.schedules[1] in e]), 1)

    def test_chunk_deadlock_skips_the_schedule_and_continues(self):
        self._assert_lock_error_skips_schedule(_run_chunk_4074, frappe.QueryDeadlockError, "1213")

    def test_sequential_deadlock_skips_the_schedule_and_continues(self):
        self._assert_lock_error_skips_schedule(_run_sequential_4074, frappe.QueryDeadlockError, "1213")

    def test_chunk_lock_wait_timeout_skips_the_schedule_and_continues(self):
        """Pins the NON_RESUMABLE tuple: 1205 is half-applied, not just 1213."""
        self._assert_lock_error_skips_schedule(_run_chunk_4074, frappe.QueryTimeoutError, "1205")

    def test_sequential_lock_wait_timeout_skips_the_schedule_and_continues(self):
        self._assert_lock_error_skips_schedule(_run_sequential_4074, frappe.QueryTimeoutError, "1205")

    # ---- controls ---------------------------------------------------------------------------
    def _assert_success_commits_all(self, runner):
        outcome = runner(self.schedules)
        self.assertEqual(outcome.generated, 3)
        for index in range(3):
            self.assertEqual([i.docstatus for i in self._invoices_of(index)], [1])

    def test_chunk_successful_run_commits_all_invoices(self):
        self._assert_success_commits_all(_run_chunk_4074)

    def test_sequential_successful_run_commits_all_invoices(self):
        self._assert_success_commits_all(_run_sequential_4074)

    # ---- (3) #4095: a 1213/1205 in the PAYMENT-HISTORY step skips that schedule (ruling #4598) --
    # Only _process_sequential writes history per schedule (process_invoice_chunk leaves it
    # to the invoice's on-submit hook), so the history seam exists on the sequential path only.
    def _run_history_faulting(self, target, attr, error_class, message, fault_on_call=2):
        """Run the sequential path with ``target.attr`` raising on its Nth call.

        A QueryDeadlockError rolls the uncommitted transaction back first, as the server does
        (earlier schedules are already committed by the loop). Returns
        (calls, commits_after_fault, raised_or_result)."""
        real = getattr(target, attr)
        calls, commits_after_fault = [], []
        real_commit = frappe.db.commit

        def faulting(*args, **kwargs):
            calls.append(1)
            if len(calls) == fault_on_call:
                if issubclass(error_class, frappe.QueryDeadlockError):
                    frappe.db.rollback()
                raise error_class(message)
            return real(*args, **kwargs)

        def recording_commit(*args, **kwargs):
            if len(calls) >= fault_on_call:
                commits_after_fault.append(len(calls))
            return real_commit(*args, **kwargs)

        outcome = None
        with patch.object(target, attr, faulting), patch.object(
            frappe.db, "commit", side_effect=recording_commit
        ):
            try:
                outcome = _run_sequential_4074(self.schedules)
            except BaseException as e:  # the test inspects exactly what escaped
                outcome = e
        return calls, commits_after_fault, outcome

    def _history_seams_4095(self):
        service_class = type(get_bulk_invoice_generation_service())
        return {
            "service": (service_class, "bulk_update_payment_history"),
            "manager": (MemberFinancialHistoryManager, "add_or_update_entry"),
        }

    def _assert_history_fault_skips_schedule(self, seam, error_class, label):
        target, attr = self._history_seams_4095()[seam]
        calls, _, outcome = self._run_history_faulting(
            target, attr, error_class, f"injected {label} in history (#4095)"
        )
        self.assertNotIsInstance(outcome, BaseException, f"the run must carry on, got {outcome!r}")
        self.assertEqual(len(calls), 3, "the schedule after the faulted history update was not reached")
        self.assertEqual([i.docstatus for i in self._invoices_of(0)], [1])
        # The schedule's invoice is still uncommitted when its history step faults, so it goes
        # with the rollback, and is taken back out of the counts ...
        self.assertEqual(self._invoices_of(1), [], "the rolled-back schedule's invoice was committed")
        self.assertEqual(outcome.generated, 2)
        self.assertEqual(len(outcome.invoices), 2)
        # ... CONTROL: the schedule after it IS invoiced and committed.
        self.assertEqual([i.docstatus for i in self._invoices_of(2)], [1])
        return outcome

    def test_history_deadlock_in_service_skips_the_schedule(self):
        self._assert_history_fault_skips_schedule("service", frappe.QueryDeadlockError, "1213")

    def test_history_deadlock_in_manager_skips_the_schedule(self):
        self._assert_history_fault_skips_schedule("manager", frappe.QueryDeadlockError, "1213")

    def test_history_lock_wait_timeout_skips_the_schedule(self):
        """Pins the NON_RESUMABLE tuple on this path too: 1205 (one run per test: a second
        run on the same schedules would skip the already-covered first one)."""
        self._assert_history_fault_skips_schedule("service", frappe.QueryTimeoutError, "1205")

    def test_history_lock_wait_timeout_in_manager_skips_the_schedule(self):
        self._assert_history_fault_skips_schedule("manager", frappe.QueryTimeoutError, "1205")

    def test_history_ordinary_error_is_logged_and_run_continues(self):
        """CONTROL (#2446): an ordinary history failure is recorded, not fatal. Real rows:
        schedules 1 and 3 still get their invoices committed."""
        target, attr = self._history_seams_4095()["service"]
        with self.assertErrorLog("Bulk Payment History Update Error"):
            calls, _, outcome = self._run_history_faulting(
                target, attr, frappe.ValidationError, "injected ordinary history failure (#4095)"
            )
        self.assertNotIsInstance(outcome, BaseException, outcome)
        self.assertEqual(len(calls), 3)
        self.assertTrue(any("injected ordinary history failure" in e for e in outcome.errors))
        for index in range(3):
            self.assertEqual([i.docstatus for i in self._invoices_of(index)], [1])

    def test_history_ordinary_error_in_manager_is_swallowed_per_invoice(self):
        """CONTROL for the per-invoice / per-member handlers: a non-DB error there is logged
        (Error Log) and the run continues."""
        self.expectErrorLog("Individual Invoice Payment History Update")
        target, attr = self._history_seams_4095()["manager"]
        calls, _, outcome = self._run_history_faulting(
            target, attr, frappe.ValidationError, "injected ordinary manager failure (#4095)"
        )
        self.assertNotIsInstance(outcome, BaseException, outcome)
        self.assertEqual(len(calls), 3)

    def test_chunk_path_never_writes_history_itself(self):
        """The chunk path leaves history to the on-submit hook, so it has no history seam
        to fault: this pins that fact so a future change adding one must add its guard."""
        with patch.object(
            type(get_bulk_invoice_generation_service()), "bulk_update_payment_history"
        ) as history:
            _run_chunk_4074(self.schedules)
        history.assert_not_called()
