"""#3797 (maintainer ruling 2026-12-05): submitting a batch to the bank must not overwrite a
shortfall status.

`DirectDebitBatch.process_batch()` used to db_set status="Submitted" unconditionally, so a
"Partially Collected" batch (fewer invoices collected than requested) lost its shortfall
marker the moment it went to the bank. Now the shortfall status stays and the submission is
recorded in `submitted_on`; a batch without a shortfall still becomes "Submitted".

The "Partially Collected" status is reached the way sepa_batch_processor reaches it: the
status is assigned on the doc before it is saved (read_only blocks the UI, not code).
"""

import frappe
from frappe.utils import add_to_date, now_datetime

from verenigingen.tests.sepa.test_batch_processing_service_happy_path import _SubmittedBatchBase
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import process_batch
from verenigingen.verenigingen_payments.utils.sepa_monitoring_dashboard import SEPAMonitoringDashboard


class TestShortfallStatusKeptOnSubmission3797(_SubmittedBatchBase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")

    def _batch(self, status):
        batch = self._sepa.create_test_direct_debit_batch(invoice_count=2)
        self._track("Direct Debit Batch", batch.name)
        batch.db_set("sepa_file_generated", 1)
        batch.status = status
        batch.save()
        batch.submit()
        return batch

    def _get(self, batch, field):
        return frappe.db.get_value("Direct Debit Batch", batch.name, field)

    def test_shortfall_batch_keeps_status_and_records_submission(self):
        batch = self._batch("Partially Collected")
        self.assertEqual(self._get(batch, "status"), "Partially Collected")
        self.assertFalse(self._get(batch, "submitted_on"))

        self.assertTrue(process_batch(batch.name))

        self.assertEqual(self._get(batch, "status"), "Partially Collected")
        self.assertTrue(self._get(batch, "submitted_on"), "the submission must be recorded separately")

    def test_resubmission_keeps_first_submitted_on_and_logs_it(self):
        batch = self._batch("Partially Collected")
        process_batch(batch.name)
        first = add_to_date(now_datetime(), days=-2).replace(microsecond=0)
        frappe.db.set_value("Direct Debit Batch", batch.name, "submitted_on", first, update_modified=False)

        self.assertTrue(process_batch(batch.name))

        self.assertEqual(self._get(batch, "submitted_on"), first, "the first submission is the fact")
        self.assertIn("re-submitted", self._get(batch, "batch_log"))

    def test_first_submission_logs_no_resubmission(self):
        """Control: the first submission is not logged as a re-submission."""
        batch = self._batch("Partially Collected")

        process_batch(batch.name)

        self.assertNotIn("re-submitted", self._get(batch, "batch_log"))

    def test_clean_batch_becomes_submitted_and_records_submission(self):
        batch = self._batch("Generated")

        self.assertTrue(process_batch(batch.name))

        self.assertEqual(self._get(batch, "status"), "Submitted")
        self.assertTrue(self._get(batch, "submitted_on"))

    def test_submitted_shortfall_batch_is_still_refreshed_from_its_rows(self):
        """refresh_batch_status_from_rows only touched Submitted/Processed batches."""
        batch = self._batch("Partially Collected")
        process_batch(batch.name)
        for row in batch.invoices:
            frappe.db.set_value("Direct Debit Batch Invoice", row.name, "status", "Successful")

        self.service.refresh_batch_status_from_rows(batch)

        self.assertEqual(self._get(batch, "status"), "Processed")

    def test_unsubmitted_shortfall_batch_is_not_refreshed(self):
        """Control: a shortfall batch never sent to the bank keeps the old refusal."""
        batch = self._batch("Partially Collected")
        for row in batch.invoices:
            frappe.db.set_value("Direct Debit Batch Invoice", row.name, "status", "Successful")

        self.service.refresh_batch_status_from_rows(batch)

        self.assertEqual(self._get(batch, "status"), "Partially Collected")

    def _stuck_count(self):
        alerts = SEPAMonitoringDashboard().get_system_alerts()
        return next((a["details"]["stuck_batch_count"] for a in alerts if a["type"] == "stuck_batches"), 0)

    def _age(self, batch):
        # a day, not hours: the site clock (Asia/Kolkata) and MariaDB NOW() differ by hours
        frappe.db.set_value(
            "Direct Debit Batch", batch.name, "creation", add_to_date(now_datetime(), days=-1),
            update_modified=False,
        )

    def test_submitted_shortfall_batch_is_not_counted_as_stuck_unsubmitted(self):
        """The stuck-batch alert counts UNSUBMITTED Draft/Partially Collected batches."""
        batch = self._batch("Partially Collected")
        self._age(batch)
        unsubmitted = self._stuck_count()  # control: aged, not yet sent -> counted

        process_batch(batch.name)

        self.assertEqual(self._stuck_count(), unsubmitted - 1)
