"""#3797 round 2: one predicate for "this batch was submitted", used by every reader.

`sepa_constants.batch_is_submitted` / `batch_submitted_sql_condition` say a batch is
submitted when its status is Submitted/Processed, or when it is a shortfall batch that kept
"Partially Collected" and carries `submitted_on`. Each reader family below gets a real batch
row in both states: Partially Collected WITH submitted_on (submitted) and WITHOUT (control).

The two states are produced by writing `submitted_on` with db_set on a real submitted batch
(declared shortcut: process_batch's own write of it is covered in
test_3797_shortfall_status_kept_on_submission.py).
"""

import unittest

import frappe
from frappe.utils import add_to_date, flt, now_datetime

from verenigingen.api.sepa_health import _check_pending_batches
from verenigingen.tests.sepa.test_batch_processing_service_happy_path import _SubmittedBatchBase
from verenigingen.verenigingen_payments.api import sepa_reconciliation as recon
from verenigingen.verenigingen_payments.api.dd_batch_scheduler import get_batch_optimization_stats
from verenigingen.verenigingen_payments.utils.bank_transaction_reconciliation import (
    PaymentReconciliationManager,
)
from verenigingen.verenigingen_payments.utils.sepa_conflict_detector import SEPAConflictDetector
from verenigingen.verenigingen_payments.utils.sepa_constants import (
    batch_is_submitted,
    batch_submitted_sql_condition,
)
from verenigingen.verenigingen_payments.utils.sepa_race_condition_manager import (
    SEPABatchRaceConditionManager,
)
from verenigingen.verenigingen_payments.utils.sepa_zabbix_enhanced import SEPAZabbixIntegration


class TestBatchIsSubmittedPredicate(unittest.TestCase):
    CASES = [
        ({"status": "Submitted"}, True),
        ({"status": "Processed"}, True),
        ({"status": "Partially Collected", "submitted_on": "2026-12-05 10:00:00"}, True),
        ({"status": "Partially Collected", "submitted_on": None}, False),
        ({"status": "Partially Collected"}, False),
        ({"status": "Draft", "submitted_on": "2026-12-05 10:00:00"}, False),
        ({"status": "Failed", "submitted_on": "2026-12-05 10:00:00"}, False),
        ({"status": "Rolled Back"}, False),
    ]

    def test_python_predicate(self):
        for batch, expected in self.CASES:
            with self.subTest(batch=batch):
                self.assertIs(batch_is_submitted(batch), expected)
                self.assertIs(batch_is_submitted(frappe._dict(batch)), expected)

    def test_sql_twin_agrees_with_python_predicate(self):
        for batch, expected in self.CASES:
            with self.subTest(batch=batch):
                row = {"status": batch["status"], "submitted_on": batch.get("submitted_on")}
                got = frappe.db.sql(
                    f"SELECT {batch_submitted_sql_condition('t')} FROM "
                    "(SELECT %(status)s AS status, %(submitted_on)s AS submitted_on) t",
                    row,
                )[0][0]
                self.assertEqual(bool(got), expected)


class TestReadersUseThePredicate(_SubmittedBatchBase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")

    def _shortfall_batch(self):
        batch = self._sepa.create_test_direct_debit_batch(invoice_count=2)
        self._track("Direct Debit Batch", batch.name)
        batch.db_set("sepa_file_generated", 1)
        batch.status = "Partially Collected"
        batch.save()
        batch.submit()
        frappe.db.set_value("Direct Debit Batch", batch.name, "submitted_on", None, update_modified=False)
        batch.reload()
        return batch

    def _mark_sent(self, batch, sent=True):
        frappe.db.set_value(
            "Direct Debit Batch",
            batch.name,
            "submitted_on",
            now_datetime() if sent else None,
            update_modified=False,
        )

    def test_reconciliation_amount_and_reference_sql(self):
        batch = self._shortfall_batch()
        row = batch.invoices[0]
        txn = {
            "deposit": flt(row.amount),
            "reference_number": row.invoice,
            "date": batch.batch_date,
        }
        mgr = PaymentReconciliationManager()
        self.assertIsNone(mgr.match_by_amount_and_reference(txn), "control: shortfall batch never sent")
        self._mark_sent(batch)
        match = mgr.match_by_amount_and_reference(txn)
        self.assertIsNotNone(match, "a submitted shortfall batch must be matchable")

    def test_find_matching_sepa_batches(self):
        batch = self._shortfall_batch()
        txn = frappe._dict(date=batch.batch_date, deposit=flt(batch.total_amount), name="BT-3797")

        def names():
            return [m["batch_name"] for m in recon.find_matching_sepa_batches(txn)]

        self.assertNotIn(batch.name, names(), "control: shortfall batch never sent")
        self._mark_sent(batch)
        self.assertIn(batch.name, names())

    def test_conflict_detector_cross_batch_action(self):
        batch = self._shortfall_batch()
        invoices = [{"invoice": batch.invoices[0].invoice}]
        detector = SEPAConflictDetector()

        def action():
            return detector._detect_cross_batch_conflicts(invoices)[0].suggested_action

        # It has a file, so the bank may have it although nobody marked it as sent (#4741).
        self.assertIn("Do not cancel", action(), "control: not marked as sent")
        self._mark_sent(batch)
        self.assertEqual(action(), "Cannot include invoice - already being processed")

    def test_conflict_detector_same_date_warning(self):
        batch = self._shortfall_batch()

        def warned():
            conflicts = SEPAConflictDetector()._detect_date_conflicts(str(batch.batch_date), batch.batch_type)
            return any(batch.name in c.affected_resources for c in conflicts if c.conflict_type == "same_date_batch")

        self.assertTrue(warned(), "control: an unsent shortfall batch still warns of a same-date batch")
        self._mark_sent(batch)
        self.assertFalse(warned(), "a submitted batch is not an unsubmitted same-date collision")

    def test_race_manager_same_date_warning(self):
        batch = self._shortfall_batch()
        manager = SEPABatchRaceConditionManager()

        def warned():
            result = manager._detect_batch_conflicts(
                [r.invoice for r in batch.invoices], {"batch_date": str(batch.batch_date)})
            return any(batch.name in w for w in result["warnings"])

        self.assertTrue(warned(), "control: an unsent shortfall batch still warns")
        self._mark_sent(batch)
        self.assertFalse(warned())

    def test_zabbix_stuck_count(self):
        batch = self._shortfall_batch()
        threshold = add_to_date(now_datetime(), days=1)
        zabbix = SEPAZabbixIntegration()
        unsent = zabbix._stuck_batch_count(threshold)
        self._mark_sent(batch)
        self.assertEqual(zabbix._stuck_batch_count(threshold), unsent - 1)

    def test_sepa_health_pending_count(self):
        batch = self._shortfall_batch()
        before = _check_pending_batches()["count"]  # control: a shortfall batch never sent is not pending
        self._mark_sent(batch)
        self.assertEqual(_check_pending_batches()["count"], before + 1)

    def test_scheduler_success_rate(self):
        batch = self._shortfall_batch()
        frappe.db.set_value(
            "Direct Debit Batch", batch.name, "batch_description", "Auto-optimized 3797", update_modified=False
        )

        def processed_share():
            stats = get_batch_optimization_stats()["stats"]
            return round(stats["success_rate"] * stats["total_batches"] / 100)

        before = processed_share()  # control: not submitted, not counted as processed
        self._mark_sent(batch)
        self.assertEqual(processed_share(), before + 1)
