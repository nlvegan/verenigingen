"""`execute_payment_retry` must say what it did (#4659).

It returned None on every path, so the form's "Retry Now" showed a green "Payment retry initiated"
also when nothing was retried. Each test drives one real outcome through the module path the form
calls, and checks the report against what is in the database afterwards.
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, formatdate, getdate, today

from verenigingen.tests.fixtures.singleton_backup import CommittingSingletonBackup
from verenigingen.tests.payment.test_payment_retry import RetryBase
from verenigingen.tests.support.batcher_commit_release import ReleasesWhatTheBatcherCommitted
from verenigingen.tests.support.sepa_test_configuration import (
    apply_sepa_test_configuration,
    sepa_test_field_values,
)
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import DirectDebitBatch

FORM_METHOD = "verenigingen.utils.payment_retry.execute_payment_retry"
XML_GENERATION = (
    "verenigingen.verenigingen_payments.services.sepa_xml_generation_service."
    "sepa_xml_service.generate_sepa_xml_for_batch"
)
USAGE_LOOKUP = (
    "verenigingen.verenigingen_payments.doctype.sepa_mandate_usage.sepa_mandate_usage."
    "get_mandate_sequence_type"
)


class RetryNowBase4659(ReleasesWhatTheBatcherCommitted, RetryBase):
    """A due retry record and the outcome of pressing "Retry Now" on it."""

    @classmethod
    def setUpClass(cls):
        backup = CommittingSingletonBackup(*sepa_test_field_values(""))
        backup.backup()
        # Registered first, so it runs after the framework's own rollback.
        cls.addClassCleanup(backup.restore)
        super().setUpClass()

    def setUp(self):
        # The retry commits, so its fixture's jobs would reach a live worker, which then changes the
        # Member while tearDown deletes it (1020) and strands every row of the test.
        queue = patch("frappe.enqueue")
        queue.start()
        self.addCleanup(queue.stop)
        super().setUp()
        apply_sepa_test_configuration()

    def _due_record_4659(self, mandate=True, **overrides):
        member = self._make_member_with_customer("RetryNow")
        membership = self.sepa.create_test_membership(member=member.name, status="Active")
        self.invoice = self._make_unpaid_invoice(member)
        if mandate:
            options = mandate if isinstance(mandate, dict) else {}
            self.sepa.create_test_sepa_mandate(
                member=member.name, status="Active", used_for_memberships=1, **options
            )
        self.member = member
        values = {"status": "Scheduled", "retry_count": 1, "next_retry_date": today(), **overrides}
        return self._make_retry_record(member, self.invoice, membership=membership.name, **values)

    def _batches_4659(self):
        names = set(
            frappe.get_all(
                "Direct Debit Batch Invoice", filters={"invoice": self.invoice.name}, pluck="parent"
            )
        )
        return {name: frappe.db.get_value("Direct Debit Batch", name, "docstatus") for name in names}

    def _press_retry_now(self, rec):
        result = frappe.get_attr(FORM_METHOD)(retry_record=rec.name)
        rec.reload()
        self.assertIsInstance(result, dict, "the form is told nothing about what happened")
        return result

    def _assert_not_retried(self, result, code, *facts):
        self.assertIs(result["success"], False)
        self.assertEqual(result["error"]["code"], code)
        # No HTTP status: a non-200 would send the form down frappe's generic error path.
        self.assertNotIn("http_status", result["error"])
        for fact in facts:
            self.assertIn(fact, result["error"]["message"])


class TestRetryNowOutcome4659(RetryNowBase4659):
    def test_control_a_real_retry_is_the_only_success(self):
        rec = self._due_record_4659()
        with patch(XML_GENERATION, return_value="/files/dummy-sepa.xml"):
            result = self._press_retry_now(rec)
        ((batch, docstatus),) = self._batches_4659().items()
        self.assertEqual((rec.status, docstatus), ("Retried", 1))
        self.assertIs(result["success"], True)
        # The stub writes no file, and the form must be told so (#4742).
        self.assertEqual(result["data"], {"batch": batch, "sepa_file_generated": False})
        self.assertIn(batch, result["meta"]["message"])

        # A second click changes nothing and says so.
        modified = rec.modified
        again = self._press_retry_now(rec)
        self._assert_not_retried(again, "RETRY_NOT_SCHEDULED", "Nothing was done", "Retried")
        self.assertEqual(rec.modified, modified)

        # Nor does one after the record was set back to Scheduled on the same day.
        rec.db_set("status", "Scheduled")
        again = self._press_retry_now(rec)
        self._assert_not_retried(again, "RETRY_ALREADY_PROCESSED_TODAY", "Nothing was done", "Scheduled")
        self.assertEqual(self._batches_4659(), {batch: 1})

    def test_not_due_yet(self):
        due = add_days(today(), 3)
        rec = self._due_record_4659(next_retry_date=due)
        result = self._press_retry_now(rec)
        self._assert_not_retried(result, "RETRY_NOT_DUE", "Nothing was done", formatdate(due))
        self.assertEqual((rec.status, self._batches_4659()), ("Scheduled", {}))

    def test_a_record_that_is_no_longer_scheduled_is_not_collected(self):
        """A form opened before the record was resolved still shows the button."""
        rec = self._due_record_4659()
        with patch(XML_GENERATION, return_value="/files/dummy-sepa.xml"):
            for status in ("Pending", "Retried", "Failed", "Escalated", "Resolved", "Error"):
                with self.subTest(status=status):
                    rec.db_set("status", status)
                    result = self._press_retry_now(rec)
                    self._assert_not_retried(result, "RETRY_NOT_SCHEDULED", "Nothing was done", status)
                    self.assertEqual((rec.status, self._batches_4659()), (status, {}))
            # Control: the same record is collected once it is Scheduled.
            rec.db_set("status", "Scheduled")
            self.assertIs(self._press_retry_now(rec)["success"], True)
        self.assertEqual(list(self._batches_4659().values()), [1])

    def test_a_resolved_record_with_a_future_date_is_not_called_not_due(self):
        """"Not due until ..." would promise a retry that will never run."""
        rec = self._due_record_4659(status="Resolved", next_retry_date=add_days(today(), 3))
        result = self._press_retry_now(rec)
        self._assert_not_retried(result, "RETRY_NOT_SCHEDULED", "Nothing was done", "Resolved")
        self.assertEqual((rec.status, self._batches_4659()), ("Resolved", {}))

    def test_no_mandate(self):
        rec = self._due_record_4659(mandate=False)
        result = self._press_retry_now(rec)
        self._assert_not_retried(result, "RETRY_NO_MANDATE", "no active SEPA mandate for memberships", "Failed")
        self.assertEqual((rec.status, self._batches_4659()), ("Failed", {}))

    def test_more_than_one_mandate_is_not_reported_as_none(self):
        self.expectErrorLog("Payment retry mandate resolution")
        rec = self._due_record_4659()
        second = self.sepa.create_test_sepa_mandate(
            member=self.member.name, status="Draft", iban="NL39RABO0300065264", used_for_memberships=1
        )
        # Past the one-active-mandate validation, as in test_payment_retry.
        frappe.db.set_value("SEPA Mandate", second.name, "status", "Active", update_modified=False)
        result = self._press_retry_now(rec)
        self._assert_not_retried(result, "RETRY_AMBIGUOUS_MANDATE", "more than one", "Failed")
        self.assertEqual((rec.status, self._batches_4659()), ("Failed", {}))

    def test_invoice_already_in_an_open_batch(self):
        rec = self._due_record_4659()
        with patch(XML_GENERATION, return_value="/files/dummy-sepa.xml"):
            self._press_retry_now(rec)
        before = self._batches_4659()
        rec.db_set({"status": "Scheduled", "last_retry_date": None})
        result = self._press_retry_now(rec)
        self._assert_not_retried(result, "RETRY_INVOICE_IN_OPEN_BATCH", "already in an open", "Failed")
        self.assertEqual((rec.status, self._batches_4659()), ("Failed", before))
        self.assertEqual(len(before), 1)

    def test_undeterminable_sequence_type_is_postponed(self):
        self.expectErrorLog("SEPA Batch - Sequence Type Undeterminable")
        rec = self._due_record_4659()
        with patch(USAGE_LOOKUP, return_value={"error": "lookup failed", "sequence_type": "FRST"}):
            result = self._press_retry_now(rec)
        self.assertGreater(getdate(rec.next_retry_date), getdate(today()))
        self._assert_not_retried(result, "RETRY_DEFERRED", "postponed", formatdate(rec.next_retry_date))
        self.assertEqual((rec.status, self._batches_4659()), ("Scheduled", {}))

    def test_submit_refused_for_a_too_long_mandate_id_names_the_draft(self):
        """Real XML generation: the SEPA limit for a mandate id is 35 characters."""
        self.expectErrorLog("Payment retry failed", "SEPA")
        mandate_id = f"M4659-{frappe.generate_hash(length=10)}".ljust(49, "X")
        rec = self._due_record_4659(mandate={"mandate_id": mandate_id})
        result = self._press_retry_now(rec)
        ((batch, docstatus),) = self._batches_4659().items()
        self.assertEqual((rec.status, docstatus), ("Error", 0))
        self._assert_not_retried(result, "RETRY_ERROR_DRAFT_BATCH", batch, "not submitted", "35")

    def test_exception_inside_submit_names_the_draft_and_the_reason(self):
        self.expectErrorLog("Payment retry failed")
        rec = self._due_record_4659()
        with patch(XML_GENERATION, side_effect=RuntimeError("generation <b>blew up</b>")):
            result = self._press_retry_now(rec)
        ((batch, docstatus),) = self._batches_4659().items()
        self.assertEqual((rec.status, docstatus), ("Error", 0))
        self._assert_not_retried(result, "RETRY_ERROR_DRAFT_BATCH", batch, "generation blew up")

    def test_exception_before_a_batch_exists_does_not_claim_a_draft(self):
        self.expectErrorLog("Payment retry failed", "Savepoint rollback skipped")
        rec = self._due_record_4659()
        with patch.object(DirectDebitBatch, "validate", side_effect=frappe.ValidationError("refused")):
            result = self._press_retry_now(rec)
        self.assertEqual((rec.status, self._batches_4659()), ("Error", {}))
        self._assert_not_retried(result, "RETRY_ERROR_NO_BATCH", "no Direct Debit Batch", "refused")

    def test_exception_after_a_commit_inside_submit_warns_that_the_batch_is_live(self):
        """The commit drops the savepoint, so the undo cannot take the submit back."""
        self.expectErrorLog("Payment retry failed", "Savepoint rollback skipped")
        rec = self._due_record_4659()

        def _create_committed_batch_then_fail(_batch):
            frappe.db.commit()
            raise RuntimeError("after the commit")

        with patch(XML_GENERATION, side_effect=_create_committed_batch_then_fail):
            result = self._press_retry_now(rec)
        ((batch, docstatus),) = self._batches_4659().items()
        self.assertEqual((rec.status, docstatus), ("Error", 1))
        self._assert_not_retried(result, "RETRY_ERROR_BATCH_SUBMITTED", batch, "may be collected")

    def test_a_deadlock_still_propagates(self):
        """Control: the sweep and the queued job rely on it, and the form gets an HTTP error."""
        rec = self._due_record_4659()
        with patch(XML_GENERATION, side_effect=frappe.QueryDeadlockError(1213, "Deadlock found")):
            with self.assertRaises(frappe.QueryDeadlockError):
                frappe.get_attr(FORM_METHOD)(retry_record=rec.name)
