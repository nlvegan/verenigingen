"""#958: callers of ``generate_sepa_xml_for_batch`` must let a 1213/1205 escape as itself.

The service handler was fixed in #2587. Two callers still wrapped it in ``except Exception``:

* ``dd_batch_workflow_controller.trigger_sepa_generation`` flattened it into a
  ``ValidationError`` ("Error generating SEPA file"), a permanent-looking failure.
* ``sepa_processor._create_monthly_dues_collection_batch_impl`` (scheduler, auto-submit
  branch) logged an Error Log row and returned ``batch.name``, so the run reported success.

(``direct_debit_batch.process_batch`` is the third caller; it is owned by another PR.)

Maintainer rule (#3002): re-raise ``NON_RESUMABLE_DB_ERRORS`` ahead of the broad handler,
ordinary errors keep today's handling.

The fault is injected at the DRIVER: ``frappe.db._cursor.execute`` raises
``OperationalError(1213|1205|1064)`` for the real ``db_set("sepa_message_id", ...)`` write that
``generate_sepa_xml_for_batch`` runs first. Frappe's own dispatch wraps it into
``QueryDeadlockError`` / ``QueryTimeoutError`` as in production, so every swallowing layer
(the service handler, the caller handler, the security decorators) is live. Stubs, stated
plainly: for the scheduler test the timing config and the processor's batch creation are
replaced (the batch handed back is a REAL, factory-built Direct Debit Batch).
"""

from contextlib import contextmanager
from unittest import mock

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.api import dd_batch_workflow_controller as ctrl
from verenigingen.verenigingen_payments.doctype.direct_debit_batch import sepa_processor

DEADLOCK = 1213
LOCK_TIMEOUT = 1205
ORDINARY = 1064  # syntax error: resumable, keeps today's handled path

GENERATION_WRITE = "sepa_message_id"


@contextmanager
def _driver_error_958(fragment, code):
    """Raise ``OperationalError(code)`` at the cursor for the statement naming ``fragment``.
    ``hits`` proves the injected statement really ran."""
    cursor = frappe.db._cursor
    real_execute = cursor.execute
    state = {"hits": 0}

    def execute(query, *args, **kwargs):
        if fragment in (str(query) + " " + str(args)).lower():
            state["hits"] += 1
            raise frappe.db.OperationalError(code, f"injected {code}")
        return real_execute(query, *args, **kwargs)

    with mock.patch.object(cursor, "execute", execute):
        yield state


class _Base958(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        from verenigingen.tests.support.sepa_test_configuration import apply_sepa_test_configuration

        apply_sepa_test_configuration()
        self.batch = self.create_test_direct_debit_batch(invoice_count=1)


class TestTriggerSepaGenerationReraises958(_Base958):
    def setUp(self):
        super().setUp()
        self.batch.db_set("approval_status", "Approved")

    def _trigger(self, code):
        with _driver_error_958(GENERATION_WRITE, code) as state:
            try:
                ctrl.trigger_sepa_generation(batch_name=self.batch.name)
            finally:
                self.assertGreaterEqual(state["hits"], 1, "the injected write never ran")

    def test_deadlock_escapes_as_itself(self):
        with self.assertRaises(frappe.QueryDeadlockError):
            self._trigger(DEADLOCK)

    def test_lock_timeout_escapes_as_itself(self):
        with self.assertRaises(frappe.QueryTimeoutError):
            self._trigger(LOCK_TIMEOUT)

    def test_ordinary_error_is_still_flattened_and_logged(self):
        """Control: a 1064 keeps the old handled path (ValidationError + Error Log row).

        Both handlers call ``log_error`` positionally with the arguments swapped, so the
        literal title lands in ``Error Log.error`` (not ``method``); that is what is counted."""
        before = frappe.db.count("Error Log", {"error": "DD SEPA Generation Error"})
        with self.assertRaises(frappe.ValidationError) as ctx:
            self._trigger(ORDINARY)
        self.assertNotIsInstance(ctx.exception, frappe.QueryDeadlockError)
        self.assertIn("Error generating SEPA file", str(ctx.exception))
        self.assertGreater(frappe.db.count("Error Log", {"error": "DD SEPA Generation Error"}), before)


class TestMonthlyAutoSubmitReraises958(_Base958):
    def _run_monthly(self, code):
        batch = self.batch
        timing = {
            "auto_creation_enabled": True,
            "is_creation_day": True,
            "creation_days": [frappe.utils.getdate().day],
            "next_processing_date": frappe.utils.add_days(frappe.utils.today(), 7),
            "auto_submit_enabled": True,
        }
        config = mock.Mock()
        config.get_batch_timing_config.return_value = timing
        processor = mock.Mock()
        processor.create_dues_collection_batch.return_value = batch
        with mock.patch.object(sepa_processor, "get_sepa_config_manager", return_value=config), mock.patch.object(
            sepa_processor, "get_sepa_batch_processor", return_value=processor
        ), _driver_error_958(GENERATION_WRITE, code) as state:
            try:
                return sepa_processor._create_monthly_dues_collection_batch_impl()
            finally:
                self.assertGreaterEqual(state["hits"], 1, "the injected write never ran")

    def test_deadlock_escapes_as_itself(self):
        with self.assertRaises(frappe.QueryDeadlockError):
            self._run_monthly(DEADLOCK)

    def test_lock_timeout_escapes_as_itself(self):
        with self.assertRaises(frappe.QueryTimeoutError):
            self._run_monthly(LOCK_TIMEOUT)

    def test_ordinary_error_is_still_logged_and_the_run_returns_the_batch(self):
        """Control: a 1064 keeps today's behaviour (Error Log row, batch name returned)."""
        before = frappe.db.count("Error Log", {"method": "SEPA Auto-Submit Error"})
        self.assertEqual(self._run_monthly(ORDINARY), self.batch.name)
        self.assertGreater(frappe.db.count("Error Log", {"method": "SEPA Auto-Submit Error"}), before)
