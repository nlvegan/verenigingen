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

    # ---- (2) a deadlock aborts the run ----------------------------------------------------
    def _assert_deadlock_aborts(self, runner, error_class, label):
        calls, commits_after, outcome = self._run_faulting(
            runner, "insert", 2, error_class, f"injected {label} (#4074)"
        )
        self.assertIsInstance(outcome, error_class, f"the run must abort with the DB error, got {outcome!r}")
        self.assertEqual(len(calls), 2, "the run carried on to the third schedule over a dead transaction")
        self.assertEqual(commits_after, [], "the run committed after the deadlock")
        # What the run committed before the fault is real; nothing from the faulted schedule.
        self.assertEqual([i.docstatus for i in self._invoices_of(0)], [1])
        self.assertEqual(self._invoices_of(1), [])
        self.assertEqual(self._invoices_of(2), [])

    def test_chunk_deadlock_aborts_without_committing(self):
        self._assert_deadlock_aborts(_run_chunk_4074, frappe.QueryDeadlockError, "1213")

    def test_sequential_deadlock_aborts_without_committing(self):
        self._assert_deadlock_aborts(_run_sequential_4074, frappe.QueryDeadlockError, "1213")

    def test_chunk_lock_wait_timeout_aborts_without_committing(self):
        """Pins the NON_RESUMABLE tuple: 1205 is half-applied, not just 1213."""
        self._assert_deadlock_aborts(_run_chunk_4074, frappe.QueryTimeoutError, "1205")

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
