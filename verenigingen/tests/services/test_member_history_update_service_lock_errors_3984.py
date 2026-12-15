"""#3984: the incremental_update_history_tables step handlers must not swallow 1213/1205.

Siblings of #2969/#3606. Each of the four step handlers ended in ``except Exception`` -> log + flag,
so a deadlock (server already rolled the whole transaction back) or lock wait timeout (unit of work
half-applied) was logged and the orchestration carried on into the next step. Both must propagate.

The lock error is injected at ``frappe.db.sql`` (below every Python layer, see ``_db_fault``), so it
only reaches the caller if every handler between the database and the orchestrator re-raises. That
includes ``PaymentHistoryService.load_payment_history_batched`` and ``_get_default_mandate`` (#4303).
"""

import traceback
from unittest.mock import patch

import frappe
from frappe.utils import today

from verenigingen.services.member.history.member_history_update_service import (
    get_member_history_update_service,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

LOCK_ERRORS = (frappe.QueryDeadlockError, frappe.QueryTimeoutError)
SERVICE_FILE = "member_history_update_service.py"


class TestHistoryStepsLockErrors3984(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.service = get_member_history_update_service()
        self.member = self.create_test_member(first_name="HistLock", last_name="Steps")
        self.link_member_to_customer(self.member)
        self.member.reload()
        invoice = self.create_test_sales_invoice(
            self.member.name,
            naming_series=f"HL3984-{frappe.generate_hash(length=8).upper()}-.#####",
            status="Draft",
        )
        invoice.submit()
        self.track_doc("Sales Invoice", invoice.name)

    # -- injection: a real lock error at the DB layer ---------------------------------------
    #
    # frappe.db.sql is wrapped so that the first matching query issued while ``function`` is on
    # the call stack raises. Nothing Python-level is replaced, so every ``except`` between the
    # step and the database is on the path (a real deadlock needs a second connection).
    # information_schema queries are frappe's column cache and are ignored.

    def _db_fault(self, error, function, table=None):
        real_sql = frappe.db.sql
        fired = []

        def sql(query, *args, **kwargs):
            text = str(query)
            if (
                not fired  # once: the handler's own Error Log write must not be faulted too
                and "information_schema" not in text
                and (table is None or f"`tab{table}`" in text)
                and any(f.name == function for f in traceback.extract_stack())
            ):
                fired.append(text[:80])
                raise error("injected at frappe.db.sql")
            return real_sql(query, *args, **kwargs)

        self.addCleanup(lambda: self.assertTrue(fired, f"fault never reached: {function}/{table}"))
        # Mock justified: fault injection that calls through to the real frappe.db.sql for every other query
        return patch.object(frappe.db, "sql", sql)

    CASES = {
        "HIST_001": ("_step_sync_donation_history", None),
        "HIST_004": ("load_payment_history_batched", "Sales Invoice"),
        "HIST_004 payment refs": ("load_payment_history_batched", "Payment Entry Reference"),
        "HIST_004 mandate": ("_get_default_mandate", "SEPA Mandate"),
        "HIST_007": ("_step_save_history_changes", None),
    }

    def _inject(self, case, error):
        if case == "HIST_008":
            # The step issues no query of its own (Member has no volunteer_expenses rows to read),
            # so the fault sits at the manager call it makes: boundary injection, shape only.
            self.member.employee = "EMP-3984"  # in memory only: makes the step reach the manager

            def boom(*args, **kwargs):
                raise error("injected in the step")

            return patch(
                "verenigingen.utils.member_history_integrity.HistoryIntegrityManager."
                "cleanup_volunteer_expense_history",
                boom,
            )
        function, table = self.CASES[case]
        return self._db_fault(error, function, table)

    def _assert_propagates(self, error, call):
        try:
            call()
        except error as exc:
            frames = [f.filename for f in traceback.extract_tb(exc.__traceback__)]
            self.assertTrue(any(n.endswith(SERVICE_FILE) for n in frames), f"{SERVICE_FILE} not on traceback")
        else:
            self.fail(f"{error.__name__} was swallowed instead of propagating")

    # -- the fix --------------------------------------------------------------------------

    def test_every_step_propagates_lock_errors(self):
        for step in ("HIST_008", *self.CASES):
            for error in LOCK_ERRORS:
                with self.subTest(step=step, error=error.__name__):
                    self.member.reload()
                    with self._inject(step, error):
                        self._assert_propagates(
                            error, lambda: self.service.incremental_update_history_tables(self.member)
                        )

    # -- controls: an ordinary error keeps the log-and-continue contract ------------------------

    def test_ordinary_error_in_each_step_still_returns_a_failed_result_with_its_code(self):
        for case in ("HIST_008", "HIST_001", "HIST_004", "HIST_007"):
            with self.subTest(step=case):
                self.member.reload()
                with self._inject(case, frappe.ValidationError):
                    result = self.service.incremental_update_history_tables(self.member)
                self.assertFalse(result.success)
                self.assertEqual(result.error_code, case)

    def test_ordinary_error_fetching_the_default_mandate_keeps_its_none_contract(self):
        self.member.reload()
        with self._inject("HIST_004 mandate", frappe.ValidationError):
            result = self.service.incremental_update_history_tables(self.member)
        self.assertTrue(result.success, result.errors)
