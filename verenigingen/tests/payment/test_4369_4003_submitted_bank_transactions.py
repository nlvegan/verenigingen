"""#4369 / #4003: reconciliation of SUBMITTED Bank Transactions (what every importer produces).

#4369: the two SEPA dashboard writers save app-owned custom fields on the Bank Transaction.
``custom_sepa_batch`` and ``custom_processing_status`` were not ``allow_on_submit``, so on an
imported (submitted) row the save was refused, after the full-batch writer had already committed
its Payment Entries. Maintainer ruling 2026-12-17: make both fields allow_on_submit, and update
the Bank Transaction before (or with) the Payment Entry commit.

#4003: the daily pool selected drafts only, so no matching strategy ever ran on an imported line.
Maintainer ruling 2026-12-17: the pool also takes SUBMITTED, unreconciled rows.

Real flows, real rows. The injected fault (atomicity tests) sets ``allow_on_submit`` to 0 on the
cached Meta field, to reproduce the refused save; the ordering assertions spy on
``frappe.db.commit`` and call through to it.
"""

import json
from contextlib import contextmanager

import frappe
from frappe.utils import add_days, flt, today

from verenigingen.tests.payment.test_bank_transaction_reconciliation import BTRBase
from verenigingen.tests.payment.test_sepa_reconciliation import ReconBase
from verenigingen.tests.support.no_worker_dispatch import NoWorkerDispatch
from verenigingen.verenigingen_payments.api import sepa_reconciliation as recon
from verenigingen.verenigingen_payments.utils import bank_transaction_status as bts


@contextmanager
def _field_refused_after_submit_4369(fieldname):
    """Make the field refuse changes after submit, as it did before the fix.

    Flips the cached Meta only, never the Custom Field row: the full-batch writer commits, and a
    committed flip would leave the site's real field broken for every later run.
    """
    field = frappe.get_meta("Bank Transaction").get_field(fieldname)
    original = field.allow_on_submit
    field.allow_on_submit = 0
    try:
        yield
    finally:
        field.allow_on_submit = original


class TestSepaWritersOnSubmittedBankTransaction4369(NoWorkerDispatch, ReconBase):
    def _submitted_bt_and_batch(self, prefix, amounts):
        self.expectErrorLog("Fiscal Year")
        items = [
            self._make_member_with_invoice(first_name=f"{prefix}{i}", grand_total=a)
            for i, a in enumerate(amounts)
        ]
        batch = self._make_batch(items)
        bt = self._make_bank_transaction(
            deposit=batch.total_amount, date=today(), description="SEPA DD batch", submit=True
        )
        self.assertEqual(bt.docstatus, 1, "premise: an imported line is submitted")
        return items, batch, bt

    def _bt_row_4369(self, bt):
        return frappe.db.get_value(
            "Bank Transaction",
            bt.name,
            ["custom_sepa_batch", "custom_processing_status", "allocated_amount", "unallocated_amount"],
            as_dict=True,
        )

    def _payment_entries_for_4369(self, items):
        return frappe.get_all(
            "Payment Entry Reference",
            filters={"reference_name": ["in", [i["invoice"].name for i in items]], "docstatus": 1},
            pluck="parent",
        )

    def test_the_two_fields_are_allow_on_submit(self):
        for fieldname in ("custom_sepa_batch", "custom_processing_status"):
            self.assertEqual(frappe.get_meta("Bank Transaction").get_field(fieldname).allow_on_submit, 1)

    def test_full_batch_writer_saves_a_submitted_bank_transaction(self):
        items, batch, bt = self._submitted_bt_and_batch("S4369", [25.0, 30.0])

        result = recon._process_sepa_transaction_conservative_internal(bt.name, batch.name)

        self.assertTrue(result["success"], msg=result)
        state = self._bt_row_4369(bt)
        self.assertEqual(state.custom_sepa_batch, batch.name)
        self.assertEqual(state.custom_processing_status, "Fully Reconciled")
        self.assertEqual(flt(state.allocated_amount), flt(batch.total_amount))
        self.assertEqual(len(self._payment_entries_for_4369(items)), 2)

    def test_the_bank_transaction_is_updated_before_the_payment_entries_commit(self):
        items, batch, bt = self._submitted_bt_and_batch("O4369", [25.0])
        seen = []
        real_commit = frappe.db.commit

        def spy():
            seen.append(self._bt_row_4369(bt))
            return real_commit()

        frappe.db.commit = spy
        try:
            result = recon._process_sepa_transaction_conservative_internal(bt.name, batch.name)
        finally:
            del frappe.db.commit  # drop the instance attribute; the class method is back
        self.assertTrue(result["success"], msg=result)
        self.assertTrue(seen, "premise: the full-batch writer commits")
        self.assertEqual(seen[0].custom_sepa_batch, batch.name, "BT linked at the first commit")
        self.assertEqual(seen[0].custom_processing_status, "Fully Reconciled")
        self.assertEqual(flt(seen[0].allocated_amount), flt(batch.total_amount))

    def test_a_refused_bank_transaction_save_commits_no_payment_entry(self):
        items, batch, bt = self._submitted_bt_and_batch("A4369", [25.0])
        commits = []
        real_commit = frappe.db.commit

        def spy():
            commits.append(1)
            return real_commit()

        frappe.db.commit = spy
        try:
            with _field_refused_after_submit_4369("custom_sepa_batch"):
                result = recon._process_sepa_transaction_conservative_internal(bt.name, batch.name)
        finally:
            del frappe.db.commit
        self.assertFalse(result["success"], msg=result)
        self.assertIn("SEPA Batch", result["error"], "refused for the right reason")
        self.assertEqual(commits, [], "Payment Entries must not be committed when the BT update fails")
        self.assertEqual(self._payment_entries_for_4369(items), [], "and none is left booked")

    def test_a_refused_manual_save_keeps_the_status_and_books_nothing(self):
        # Successor of #3713's refused-save test (whose premise, a real refusal, is the bug fixed
        # here): the refusal is injected (see module doc). The manual writer undoes its work with
        # a savepoint, so the fixture survives and the status can be read back (the full-batch
        # writer rolls the whole transaction back instead, covered by the commit-spy test).
        items, batch, bt = self._submitted_bt_and_batch("K4369", [25.0])
        before = frappe.db.get_value("Bank Transaction", bt.name, "status")
        payload = json.dumps(
            [
                {
                    "reconcile": True,
                    "member": items[0]["member"].name,
                    "invoice": items[0]["invoice"].name,
                    "amount": 25.0,
                }
            ]
        )
        with _field_refused_after_submit_4369("custom_processing_status"):
            result = recon.manual_sepa_reconciliation(bt.name, payload)
        self.assertFalse(result["success"], msg=result)
        self.assertEqual(frappe.db.get_value("Bank Transaction", bt.name, "status"), before)
        self.assertEqual(frappe.get_all("Bank Transaction Payments", filters={"parent": bt.name}), [])
        self.assertEqual(self._payment_entries_for_4369(items), [])

    def test_manual_writer_saves_a_submitted_bank_transaction(self):
        items, batch, bt = self._submitted_bt_and_batch("M4369", [25.0, 30.0])
        payload = json.dumps(
            [
                {
                    "reconcile": True,
                    "member": it["member"].name,
                    "invoice": it["invoice"].name,
                    "amount": flt(it["invoice"].grand_total),
                }
                for it in items
            ]
        )

        result = recon.manual_sepa_reconciliation(bt.name, payload)

        self.assertTrue(result["success"], msg=result)
        state = self._bt_row_4369(bt)
        self.assertEqual(state.custom_processing_status, "Manually Reconciled")
        self.assertEqual(flt(state.allocated_amount), 55.0)
        self.assertEqual(len(self._payment_entries_for_4369(items)), 2)

    def test_control_a_partial_credit_on_a_submitted_row_is_held_for_review(self):
        items, batch, bt = self._submitted_bt_and_batch("P4369", [25.0, 30.0])
        frappe.db.set_value("Direct Debit Batch", batch.name, "total_amount", 80.0)

        result = recon._process_sepa_transaction_conservative_internal(bt.name, batch.name)

        self.assertTrue(result["success"], msg=result)
        state = self._bt_row_4369(bt)
        self.assertEqual(state.custom_processing_status, "Partial - Manual Review Required")
        self.assertEqual(state.custom_sepa_batch, batch.name)
        self.assertEqual(self._payment_entries_for_4369(items), [], "a partial credit books nothing")


class TestPoolTakesSubmittedBankTransactions4003(NoWorkerDispatch, BTRBase):
    def _comments_on_bt_4369(self, bt, containing):
        return [
            c
            for c in frappe.get_all(
                "Comment",
                filters={"reference_doctype": "Bank Transaction", "reference_name": bt.name},
                pluck="content",
            )
            if containing in (c or "")
        ]

    def _in_pool(self, bt):
        return bt.name in frappe.get_all(
            "Bank Transaction",
            filters=bts.pool_filters(),
            or_filters=bts.pool_or_filters(),
            pluck="name",
        )

    def _set_cutoff(self, value):
        frappe.db.set_value(
            "Verenigingen Settings", None, "reconcile_pool_submitted_from", value, update_modified=False
        )
        frappe.clear_document_cache("Verenigingen Settings", "Verenigingen Settings")

    def _dated_bt(self, first_name, submit, days_ago):
        it = self._make_member_with_invoice(first_name=first_name, grand_total=30.0)
        bt = self._make_bank_transaction(
            deposit=30.0,
            description=f"INVOICE {it['invoice'].name}",
            date=add_days(today(), -days_ago),
            submit=submit,
        )
        return it, bt

    def _run_pool_all_dates(self):
        return self.mgr.reconcile_bank_transactions(bank_account=self._eur_bank_account)

    def _open_invoice_bt(self, first_name, submit, deposit=None):
        it = self._make_member_with_invoice(first_name=first_name, grand_total=30.0)
        bt = self._make_bank_transaction(
            deposit=30.0 if deposit is None else deposit,
            description=f"INVOICE {it['invoice'].name}",
            submit=submit,
        )
        return it, bt

    def test_the_pool_reconciles_a_submitted_unreconciled_row(self):
        it, bt = self._open_invoice_bt("P4003Sub", submit=True)
        self.assertEqual(bt.docstatus, 1)
        self.assertTrue(self._in_pool(bt))

        self._run_pool()

        self.assertEqual(len(self._comments_on_bt_4369(bt, "Auto-reconciled")), 1)
        it["invoice"].reload()
        self.assertEqual(flt(it["invoice"].outstanding_amount), 0.0)
        bt.reload()
        self.assertEqual(bt.status, "Reconciled")
        self.assertEqual(flt(bt.allocated_amount), 30.0)
        self.assertEqual(bt.custom_processing_status, bts.RECONCILED)
        self.assertFalse(self._in_pool(bt), "a reconciled submitted row leaves the pool")

    def test_control_a_draft_is_still_taken_in(self):
        # The ruling widens the pool ("not only drafts"); drafts keep working.
        it, bt = self._open_invoice_bt("P4003Dr", submit=False)
        self.assertEqual(bt.docstatus, 0)
        self.assertTrue(self._in_pool(bt))
        self._run_pool()
        self.assertEqual(len(self._comments_on_bt_4369(bt, "Auto-reconciled")), 1)

    def test_control_a_submitted_row_with_a_terminal_outcome_is_not_taken_in(self):
        it, bt = self._open_invoice_bt("P4003Term", submit=True)
        bt.db_set(bts.FIELD, bts.FAILED, update_modified=False)
        self.assertFalse(self._in_pool(bt))

        self._run_pool()

        self.assertEqual(self._comments_on_bt_4369(bt, "Auto-reconciled"), [])
        it["invoice"].reload()
        self.assertEqual(flt(it["invoice"].outstanding_amount), 30.0, "the lure invoice stays open")

    def test_control_a_cancelled_row_is_not_taken_in(self):
        it, bt = self._open_invoice_bt("P4003Can", submit=True)
        bt.cancel()
        self.assertEqual(bt.docstatus, 2)
        self.assertFalse(self._in_pool(bt))

        self._run_pool()

        self.assertEqual(self._comments_on_bt_4369(bt, "Auto-reconciled"), [])
        it["invoice"].reload()
        self.assertEqual(flt(it["invoice"].outstanding_amount), 30.0)

    def test_control_an_already_allocated_submitted_row_is_not_taken_in(self):
        it, bt = self._open_invoice_bt("P4003Done", submit=True)
        self._run_pool()
        bt.reload()
        self.assertGreater(flt(bt.allocated_amount), 0, "fixture: a real allocated, submitted row")
        # The marker is cleared so ONLY the allocation can keep the row out of the pool.
        bt.db_set(bts.FIELD, None, update_modified=False)
        self.assertFalse(self._in_pool(bt))

    def test_a_failed_submitted_row_is_not_retried_by_the_next_run(self):
        # Without a terminal marker on a submitted row it would be re-attempted (and re-commented)
        # on every daily run.
        it, bt = self._open_invoice_bt("P4003Fail", submit=True, deposit=500.0)
        self.expectErrorLog("Payment Entry Validation")

        self._run_pool()
        self.assertEqual(len(self._comments_on_bt_4369(bt, "Reconciliation failed")), 1, "fixture: refused once")
        bt.reload()
        self.assertEqual(bt.custom_processing_status, bts.FAILED)
        self.assertFalse(self._in_pool(bt))

        self._run_pool()
        self.assertEqual(len(self._comments_on_bt_4369(bt, "Reconciliation failed")), 1, "not retried")

    # ---- configurable cut-off for SUBMITTED rows (maintainer ruling 2026-12-17) ----------------

    def test_cutoff_keeps_an_older_submitted_row_out_and_takes_one_on_the_boundary(self):
        self.addCleanup(self._set_cutoff, None)
        old_it, old_bt = self._dated_bt("C4003Old", True, 10)
        edge_it, edge_bt = self._dated_bt("C4003Edge", True, 5)
        new_it, new_bt = self._dated_bt("C4003New", True, 1)
        self._set_cutoff(add_days(today(), -5))

        self._run_pool_all_dates()

        self.assertEqual(self._comments_on_bt_4369(old_bt, "Auto-reconciled"), [])
        self.assertEqual(frappe.db.get_value("Bank Transaction", old_bt.name, bts.FIELD) or "", "")
        old_it["invoice"].reload()
        self.assertEqual(flt(old_it["invoice"].outstanding_amount), 30.0, "the old row is untouched")
        for it, bt in ((edge_it, edge_bt), (new_it, new_bt)):
            self.assertEqual(len(self._comments_on_bt_4369(bt, "Auto-reconciled")), 1, bt.date)
            it["invoice"].reload()
            self.assertEqual(flt(it["invoice"].outstanding_amount), 0.0)

    def test_cutoff_does_not_apply_to_a_draft(self):
        self.addCleanup(self._set_cutoff, None)
        it, bt = self._dated_bt("C4003Draft", False, 10)
        self._set_cutoff(add_days(today(), -5))
        self.assertTrue(self._in_pool(bt))
        self._run_pool_all_dates()
        self.assertEqual(len(self._comments_on_bt_4369(bt, "Auto-reconciled")), 1)

    def test_control_without_a_cutoff_an_old_submitted_row_is_taken(self):
        self.addCleanup(self._set_cutoff, None)
        it, bt = self._dated_bt("C4003None", True, 400)
        self._set_cutoff(None)
        self.assertTrue(self._in_pool(bt))
        self._run_pool_all_dates()
        self.assertEqual(len(self._comments_on_bt_4369(bt, "Auto-reconciled")), 1)

    def test_no_cutoff_means_no_or_filter_at_all(self):
        # An empty Date read through get_single_value comes back as date(1, 1, 1), which is truthy,
        # so "no limit" used to work only by accident via (docstatus=0 OR date >= '0001-01-01').
        self.addCleanup(self._set_cutoff, None)
        self._set_cutoff(None)
        self.assertIsNone(bts.pool_or_filters())

    def test_control_a_cutoff_yields_the_or_filter(self):
        self.addCleanup(self._set_cutoff, None)
        cutoff = add_days(today(), -5)
        self._set_cutoff(cutoff)
        or_filters = bts.pool_or_filters()
        self.assertEqual([f[:2] for f in or_filters], [["docstatus", "="], ["date", ">="]])
        self.assertEqual(str(or_filters[1][2]), str(cutoff))
