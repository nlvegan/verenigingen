"""#2946: a validation-failed Direct Debit Batch is status 'Failed', and its lock state follows docstatus.

Maintainer rulings (issue thread, 2026-11-25): a batch validation failure sets status 'Failed'; a
Failed batch that is still a DRAFT keeps its invoices locked (it can still be submitted, so
releasing them would debit twice); a SUBMITTED Failed batch (collection failed) is non-locking.

Both Failed states come from their real writers: the draft through
`handle_automated_batch_validation` (the notification boundary `send_critical_batch_notification`
is stubbed; the status write under test is not), the submitted one through a real `submit()` and
`_update_batch_status_after_processing(batch, 0)`. The control is a live submitted batch.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_sepa_batch_ui import _next_weekday


class TestFailedBatchLockState2946(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        from verenigingen.tests.fixtures.sepa_test_factory import SEPATestDataFactory
        from verenigingen.tests.support.sepa_test_company import get_eur_test_company

        get_eur_test_company()
        self.expectErrorLog("Fiscal Year Auto-Creation Error")
        self._factory2946 = SEPATestDataFactory(seed=2946, use_faker=True)

    def _build_batches2946(self):
        """Built once per test that needs them: each batch is a real member+invoice+mandate chain."""
        self.draft_failed2946 = self._draft_failed_batch2946()
        self.submitted_failed2946 = self._submitted_failed_batch2946()
        self.live2946 = self._submitted_batch2946(days=9)

    def _new_batch2946(self, days):
        batch = self._factory2946.create_test_direct_debit_batch(
            batch_date=_next_weekday(add_days(today(), days)), invoice_count=1
        )
        return batch

    def _submitted_batch2946(self, days):
        batch = self._new_batch2946(days)
        batch.sepa_file_generated = 1
        batch.save()
        batch.submit()
        return batch

    def _draft_failed_batch2946(self):
        from unittest.mock import patch

        from verenigingen.verenigingen_payments.api import sepa_batch_notifications as notif

        batch = self._new_batch2946(5)
        errors = [{"invoice": batch.invoices[0].invoice, "issue": "bad", "expected": "FRST", "actual": "RCUR"}]
        with patch.object(notif, "send_critical_batch_notification"):
            notif.handle_automated_batch_validation(batch, errors, [])
        return batch

    def _submitted_failed_batch2946(self):
        from verenigingen.verenigingen_payments.services.batch_processing_service import (
            batch_processing_service,
        )

        batch = self._submitted_batch2946(7)
        batch_processing_service._update_batch_status_after_processing(batch, 0)
        return batch

    def _invoice2946(self, batch):
        return batch.invoices[0].invoice

    def test_every_lock_reader_agrees_on_the_failed_states(self):
        """One fixture build (three real batch chains are slow), one subTest per reader."""
        self._build_batches2946()
        draft, submitted, live = (
            self._invoice2946(b) for b in (self.draft_failed2946, self.submitted_failed2946, self.live2946)
        )
        get = lambda b, f: frappe.db.get_value("Direct Debit Batch", b.name, f)  # noqa: E731
        with self.subTest("premise: both Failed states are persisted options at the ruled docstatus"):
            self.assertEqual((get(self.draft_failed2946, "status"), get(self.draft_failed2946, "docstatus")), ("Failed", 0))
            self.assertEqual(
                (get(self.submitted_failed2946, "status"), get(self.submitted_failed2946, "docstatus")),
                ("Failed", 1),
            )
            self.assertEqual(get(self.live2946, "docstatus"), 1)
            self.assertNotEqual(get(self.live2946, "status"), "Failed")

        with self.subTest("the failed draft can still be saved (#1237 harm)"):
            batch = frappe.get_doc("Direct Debit Batch", self.draft_failed2946.name)
            batch.batch_description = "edited after validation failure"
            batch.save()
            self.assertEqual(batch.status, "Failed")

        with self.subTest("sepa_batch_ui.get_open_batch_invoice_names"):
            from verenigingen.verenigingen_payments.api.sepa_batch_ui import get_open_batch_invoice_names

            locked = get_open_batch_invoice_names()
            self.assertIn(draft, locked)
            self.assertNotIn(submitted, locked)
            self.assertIn(live, locked)

        with self.subTest("sepa_conflict_detector._detect_cross_batch_conflicts"):
            from verenigingen.verenigingen_payments.utils.sepa_conflict_detector import (
                ConflictSeverity,
                SEPAConflictDetector,
            )

            detector = SEPAConflictDetector()

            def cross(name):
                found = detector._detect_cross_batch_conflicts([{"invoice": name}])
                return [c for c in found if c.conflict_type == "cross_batch_conflict"]

            self.assertEqual([c.severity for c in cross(draft)], [ConflictSeverity.CRITICAL])
            self.assertEqual(cross(submitted), [])
            self.assertEqual(len(cross(live)), 1)

        with self.subTest("sepa_race_condition_manager._detect_batch_conflicts"):
            from verenigingen.verenigingen_payments.utils.sepa_race_condition_manager import (
                SEPABatchRaceConditionManager,
            )

            result = SEPABatchRaceConditionManager()._detect_batch_conflicts([draft, submitted, live], {})
            message = " ".join(result["conflicts"])
            self.assertIn(draft, message)
            self.assertNotIn(submitted, message)
            self.assertIn(live, message)

        with self.subTest("sepa_batch_ui.create_sepa_batch_validated per-invoice guard"):
            from verenigingen.verenigingen_payments.api.sepa_batch_ui import create_sepa_batch_validated

            refused, seen = {}, {}
            for label, batch, days in (
                ("draft", self.draft_failed2946, 21),
                ("submitted", self.submitted_failed2946, 28),
            ):
                row = batch.invoices[0]
                result = create_sepa_batch_validated(
                    batch_date=str(_next_weekday(add_days(today(), days))),
                    batch_type="CORE",
                    invoice_list=[
                        {
                            "invoice": row.invoice,
                            "amount": float(row.amount),
                            "iban": (row.iban or "").replace(" ", ""),
                            "member_name": row.member_name,
                            "mandate_reference": row.mandate_reference,
                            "currency": "EUR",
                        }
                    ],
                )
                if result.get("batch_name"):
                    self._track_test_document("Direct Debit Batch", result["batch_name"])
                seen[label] = result
                refused[label] = any("already in batch" in str(e) for e in result.get("errors", []))
            self.assertEqual(refused, {"draft": True, "submitted": False}, seen)

    def test_predicate_truth_table(self):
        from verenigingen.verenigingen_payments.utils.sepa_constants import batch_status_locks_invoices

        cases = {
            ("Failed", 0): True,
            ("Failed", 1): False,
            ("Rolled Back", 1): False,
            ("Cancelled", 2): False,
            ("Draft", 0): True,
            ("Submitted", 1): True,
        }
        for (status, docstatus), expected in cases.items():
            self.assertEqual(batch_status_locks_invoices(status, docstatus), expected, (status, docstatus))
