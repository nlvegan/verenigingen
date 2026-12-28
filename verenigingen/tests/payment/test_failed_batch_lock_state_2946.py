"""#2946: a validation-failed Direct Debit Batch is status 'Failed', and a Failed batch keeps its invoices locked.

Maintainer rulings (issue thread): a batch validation failure sets status 'Failed' (2026-11-25); a
Failed batch that is still a DRAFT keeps its invoices locked (it can still be submitted, so
releasing them would debit twice); and, ruling of 2026-12-01 (recorded on #2946 and #1222, which
reverses the earlier "submitted Failed is re-collectable" ruling), a SUBMITTED Failed batch ALSO
keeps its invoices locked: it is written when no Payment Entry was booked, AFTER the SEPA file went
to the bank, so re-offering the invoice could collect it twice. Only a cancelled (docstatus 2)
Failed batch is non-locking.

Both Failed states come from their real writers: the draft through
`handle_automated_batch_validation` (the notification boundary `send_critical_batch_notification`
is stubbed; the status write under test is not), the submitted one through a real `submit()` and
`_update_batch_status_after_processing(batch, 0)`. The control is a live submitted batch.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_sepa_batch_ui import _next_weekday
from verenigingen.verenigingen_payments.utils.sepa_batch_file import cancel_batch_not_collected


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

    def _free_weekday2946(self, days):
        """A weekday on/after today+days that no Direct Debit Batch uses yet (#3719).

        `_next_weekday` rolls a weekend offset onto Monday, so two different offsets (here 9 and 10, and
        10 and 11) land on the SAME date whenever today+10 is a Saturday/Sunday. The create endpoints
        refuse a date that already has a batch BEFORE the per-invoice guard under test, so the date
        must be free for the assertion to reach its own refusal. Calendar-dependent, not shard-order.
        """
        d = _next_weekday(add_days(today(), days))
        while frappe.db.exists("Direct Debit Batch", {"batch_date": d}):
            d = _next_weekday(add_days(d, 1))
        return d

    def _new_batch2946(self, days):
        batch = self._factory2946.create_test_direct_debit_batch(
            batch_date=self._free_weekday2946(days), invoice_count=1
        )
        return batch

    def _submitted_batch2946(self, days):
        batch = self._new_batch2946(days)
        batch.db_set("sepa_file_generated", 1)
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
            self.assertIn(submitted, locked)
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
            self.assertEqual(len(cross(submitted)), 1)
            self.assertEqual(len(cross(live)), 1)

        with self.subTest("sepa_race_condition_manager._detect_batch_conflicts"):
            from verenigingen.verenigingen_payments.utils.sepa_race_condition_manager import (
                SEPABatchRaceConditionManager,
            )

            result = SEPABatchRaceConditionManager()._detect_batch_conflicts([draft, submitted, live], {})
            message = " ".join(result["conflicts"])
            self.assertIn(draft, message)
            self.assertIn(submitted, message)
            self.assertIn(live, message)

        with self.subTest("dd_batch_api.get_eligible_invoices"):
            from verenigingen.verenigingen_payments.api.dd_batch_api import get_eligible_invoices

            # PROBE SHORTCUT (declared): the factory invoices carry no dues schedule, which this
            # endpoint joins on, so one is created per invoice and linked by db.set_value, with a past
            # due date. The batches themselves reached their states through the real writers above.
            # CONTROL (without it an empty result could just mean the query returns nothing): the
            # invoice of a submitted-then-cancelled batch is released and MUST be offered.
            released_batch = self._submitted_batch2946(11)
            cancel_batch_not_collected(released_batch.name)
            released = self._invoice2946(released_batch)
            for batch in (self.draft_failed2946, self.submitted_failed2946, self.live2946, released_batch):
                self._make_eligible2946(batch)
            ours = {draft, submitted, live, released}
            offered = {i["name"] for i in get_eligible_invoices({}).get("invoices", [])} & ours
            self.assertEqual(offered, {released})

        from verenigingen.verenigingen_payments.api.sepa_batch_ui import create_sepa_batch_validated
        from verenigingen.verenigingen_payments.api.sepa_batch_ui_secure import (
            create_sepa_batch_validated_secure,
        )

        for label, create, first_day in (
            ("sepa_batch_ui.create_sepa_batch_validated", create_sepa_batch_validated, 10),
            ("sepa_batch_ui_secure.create_sepa_batch_validated_secure", create_sepa_batch_validated_secure, 14),
        ):
            with self.subTest(f"{label} per-invoice guard"):
                refused = self._create_for2946(create, self.draft_failed2946, first_day)
                self.assertFalse(refused.get("success"), refused)
                self.assertIn("already in batch", str(refused), refused)
                refused_submitted = self._create_for2946(create, self.submitted_failed2946, first_day + 3)
                self.assertFalse(refused_submitted.get("success"), refused_submitted)
                self.assertIn("already in batch", str(refused_submitted), refused_submitted)

    def _make_eligible2946(self, batch):
        row = batch.invoices[0]
        schedule = self._factory2946.create_test_membership_dues_schedule(
            member=row.member, payment_terms_template="SEPA Direct Debit"
        )
        frappe.db.set_value(
            "Sales Invoice",
            row.invoice,
            {
                "membership_dues_schedule_display": schedule.name,
                "member": row.member,
                "due_date": add_days(today(), -1),
            },
            update_modified=False,
        )

    def _create_for2946(self, create, batch, days):
        row = batch.invoices[0]
        return create(
            batch_date=str(self._free_weekday2946(days)),
            batch_type="CORE",
            invoice_list=[
                {
                    "invoice": row.invoice,
                    "amount": float(frappe.db.get_value("Sales Invoice", row.invoice, "outstanding_amount")),
                    "iban": (row.iban or "").replace(" ", ""),
                    "member_name": row.member_name,
                    "mandate_reference": row.mandate_reference,
                    "currency": "EUR",
                }
            ],
        )

    def test_predicate_truth_table(self):
        from verenigingen.verenigingen_payments.utils.sepa_constants import batch_status_locks_invoices

        cases = {
            ("Failed", 0): True,
            ("Failed", 1): True,
            ("Rolled Back", 1): False,
            ("Failed", 2): False,
            ("Cancelled", 2): False,
            ("Draft", 0): True,
            ("Submitted", 1): True,
        }
        for (status, docstatus), expected in cases.items():
            self.assertEqual(batch_status_locks_invoices(status, docstatus), expected, (status, docstatus))

    def test_sql_condition_agrees_with_the_python_predicate(self):
        from verenigingen.verenigingen_payments.utils.sepa_constants import (
            batch_status_locks_invoices,
            non_locking_batch_sql_condition,
        )

        for status in ("Failed", "Rolled Back", "Cancelled", "Draft", "Submitted"):
            for docstatus in (0, 1, 2):
                row = frappe.db.sql(
                    f"SELECT {non_locking_batch_sql_condition('t')} FROM (SELECT %s AS status, %s AS docstatus) t",
                    (status, docstatus),
                )
                self.assertEqual(
                    not row[0][0], batch_status_locks_invoices(status, docstatus), (status, docstatus)
                )
