"""#4495: the transaction import (Step 2) keeps its own status.

Maintainer ruling (2026-12-18): Step 1 (Chart of Accounts, ``start_migration`` ->
``run_migration_background``) and the opening-balance import keep their outcome in
``migration_status``; Step 2 (``start_transaction_import`` -> ``run_full_rest_import_job``)
keeps its own in ``transaction_import_status``. Before this, both shared one field, so a
document whose Step 1 ended Completed could never start Step 2, and a Step 2 outcome
overwrote Step 1's.

Step 1 is driven through its real entry point (``start_migration`` -> the enqueued
``run_migration_background``) with every phase switched off, so it ends Completed without
calling e-Boekhouden. Step 2 runs through the real ``start_transaction_import`` and the job
it enqueues. Stubbed: the e-Boekhouden REST iterator (the only HTTP seam, as in
test_rest_orchestration_start), the settings session-token call, and ``frappe.enqueue``
(captured, then run in-process as the worker would).

Probe shortcuts, stated: where a test needs Step 1 to have ended Failed it writes
``migration_status`` with ``db_set`` (reaching Failed through Step 1 needs a live
e-Boekhouden call); test_step2_rerun_counter_ignores_a_failed_step1 also seeds
``imported_records`` that way.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.e_boekhouden.test_rest_orchestration_start import (
    ITERATOR_TARGET,
    _FakeIterator,
    _StartImportBase,
)

_SESSION_TOKEN_TARGET = (
    "verenigingen.e_boekhouden.doctype.e_boekhouden_settings.e_boekhouden_settings."
    "EBoekhoudenSettings._get_session_token"
)


def _migration_module_4495():
    from verenigingen.e_boekhouden.doctype.e_boekhouden_migration import e_boekhouden_migration

    return e_boekhouden_migration


class TestTransactionImportHasItsOwnStatus4495(_StartImportBase):
    def _run_enqueued_4495(self, enqueue, fake=None):
        """Run what was enqueued, in-process, as the RQ worker would."""
        call = enqueue.call_args
        method = call.args[0] if call.args else call.kwargs["method"]
        kwargs = {k: v for k, v in call.kwargs.items() if k in ("migration_name", "mutation_types", "setup_only", "prior_status")}
        with patch(ITERATOR_TARGET, new=fake or _FakeIterator()):
            return frappe.get_attr(method)(**kwargs)

    def _step1_completed_4495(self):
        """A document whose Step 1 ran through its real entry point and ended Completed."""
        m = _migration_module_4495()
        doc = self._make_migration(migrate_transactions=0)
        doc.db_set(
            {"migrate_accounts": 0, "migrate_cost_centers": 0, "migrate_stock_transactions": 0}
        )
        with patch.object(m.frappe, "enqueue") as enqueue, patch(
            _SESSION_TOKEN_TARGET, return_value="session-token"
        ):
            res = m.start_migration(doc.name)
        self.assertTrue(res["success"], msg=res)
        self._run_enqueued_4495(enqueue)
        doc.reload()
        self.assertEqual(doc.migration_status, "Completed", msg="fixture: Step 1 did not end Completed")
        return doc

    def _start_step2_4495(self, doc, types="[2, 7]"):
        m = _migration_module_4495()
        with patch.object(m.frappe, "enqueue") as enqueue, patch(
            _SESSION_TOKEN_TARGET, return_value="session-token"
        ):
            res = m.start_transaction_import(doc.name, mutation_types=types)
        return res, enqueue

    def _partial_step2_4495(self, doc):
        """Start Step 2 and run it so one type aborts and another imports: Partial."""
        res, enqueue = self._start_step2_4495(doc)
        self.assertTrue(res["success"], msg=res)
        memorial = self._type7_memorial(self._unique_mutation_id())
        self._run_enqueued_4495(enqueue, _FakeIterator(per_type={7: [memorial]}, raise_for={2}))
        doc.reload()
        return doc

    # ---- (a) a Completed Step 1 no longer blocks Step 2 ----

    def test_step1_completed_document_may_start_the_transaction_import(self):
        doc = self._step1_completed_4495()
        res, enqueue = self._start_step2_4495(doc)
        self.assertTrue(res["success"], msg=res)
        enqueue.assert_called_once()

    # ---- (b) Step 2 outcomes land in their own field ----

    def test_partial_step2_does_not_overwrite_a_completed_step1(self):
        doc = self._partial_step2_4495(self._step1_completed_4495())
        self.assertEqual(doc.migration_status, "Completed", msg="Step 2 overwrote Step 1's outcome")
        self.assertEqual(doc.transaction_import_status, "Partial")

    def test_failed_step2_leaves_an_unrun_step1_draft(self):
        doc = self._make_migration()
        res, enqueue = self._start_step2_4495(doc)
        self.assertTrue(res["success"], msg=res)
        self._run_enqueued_4495(enqueue, _FakeIterator(per_type={}, raise_for={2, 7}))
        doc.reload()
        self.assertEqual(doc.migration_status, "Draft")
        self.assertEqual(doc.transaction_import_status, "Failed")

    def test_completed_step2_is_recorded_on_its_own_field(self):
        doc = self._make_migration()
        res, enqueue = self._start_step2_4495(doc, "[7]")
        self.assertTrue(res["success"], msg=res)
        self._run_enqueued_4495(enqueue, _FakeIterator(per_type={7: []}))
        doc.reload()
        self.assertEqual(doc.migration_status, "Draft")
        self.assertEqual(doc.transaction_import_status, "Completed")

    # ---- (c) the Step 2 gate reads the Step 2 field ----

    def test_partial_step2_after_completed_step1_may_rerun(self):
        doc = self._partial_step2_4495(self._step1_completed_4495())
        res, enqueue = self._start_step2_4495(doc)
        self.assertTrue(res["success"], msg=res)
        enqueue.assert_called_once()

    def test_completed_step2_is_refused_even_when_step1_failed(self):
        """Step 1 Failed is a re-runnable value on the OLD shared field, so a gate that still
        read migration_status would accept this; the Step 2 field says Completed."""
        doc = self._make_migration()
        res, enqueue = self._start_step2_4495(doc, "[7]")
        self._run_enqueued_4495(enqueue, _FakeIterator(per_type={7: []}))
        doc.db_set("migration_status", "Failed")  # probe shortcut: Step 1 ended Failed
        res, enqueue = self._start_step2_4495(doc, "[7]")
        self.assertFalse(res["success"], msg=res)
        self.assertEqual(
            res["error"],
            "The transaction import is Completed; a new migration document is needed to import again.",
        )
        enqueue.assert_not_called()
        doc.reload()
        self.assertEqual(doc.transaction_import_status, "Completed")

    def test_failed_step2_may_rerun(self):
        doc = self._make_migration()
        res, enqueue = self._start_step2_4495(doc)
        self._run_enqueued_4495(enqueue, _FakeIterator(per_type={}, raise_for={2, 7}))
        doc.reload()
        self.assertEqual(doc.transaction_import_status, "Failed")
        res, enqueue = self._start_step2_4495(doc)
        self.assertTrue(res["success"], msg=res)
        enqueue.assert_called_once()

    def test_step1_in_progress_still_refuses_step2_control(self):
        """A running Step 1 still blocks Step 2: the two must not import concurrently."""
        doc = self._make_migration()
        doc.db_set("migration_status", "In Progress")
        res, enqueue = self._start_step2_4495(doc, "[7]")
        self.assertFalse(res["success"])
        self.assertIn("In Progress", res["error"])
        enqueue.assert_not_called()

    def test_step2_rerun_counter_ignores_a_failed_step1(self):
        """The job adds earlier imports only when the previous STEP 2 run was Partial/Failed. A
        first Step 2 run after a Failed Step 1 must not add Step 1's counter (probe shortcut:
        Step 1's Failed status and its counter are seeded with db_set)."""
        doc = self._make_migration()
        doc.db_set({"migration_status": "Failed", "imported_records": 5})
        res, enqueue = self._start_step2_4495(doc)
        self.assertTrue(res["success"], msg=res)
        memorial = self._type7_memorial(self._unique_mutation_id())
        self._run_enqueued_4495(enqueue, _FakeIterator(per_type={7: [memorial]}, raise_for={2}))
        doc.reload()
        self.assertEqual(doc.imported_records, 1, msg="Step 1's counter was added to Step 2's")
        self.assertEqual(doc.migration_status, "Failed")
        self.assertEqual(doc.transaction_import_status, "Partial")

    # ---- readers ----

    def test_dashboard_counts_a_partial_transaction_import_as_failed(self):
        dashboard = frappe.get_single("E-Boekhouden Dashboard")
        dashboard.update_migration_stats()
        before = dashboard.failed_migrations or 0
        self._partial_step2_4495(self._step1_completed_4495())
        dashboard.update_migration_stats()
        self.assertEqual(dashboard.failed_migrations, before + 1)

    def test_web_dashboard_partial_count_reads_the_transaction_import_status(self):
        """/e-boekhouden-dashboard's Partial count (added for Step 2 by #4373). Stubbed: the
        e-Boekhouden API client the service builds first (it calls e-Boekhouden)."""
        from verenigingen.e_boekhouden.services.dashboard_service import EBoekhoudenDashboardService

        def partial_count():
            with patch("verenigingen.e_boekhouden.utils.eboekhouden_api.EBoekhoudenAPI") as api:
                for call in ("get_chart_of_accounts", "get_cost_centers", "get_customers", "get_suppliers"):
                    getattr(api.return_value, call).return_value = {"success": True, "data": "{}"}
                return EBoekhoudenDashboardService().get_dashboard_data()["migration_stats"]["partial"]

        before = partial_count()
        self._partial_step2_4495(self._step1_completed_4495())
        self.assertEqual(partial_count(), before + 1)

    def test_failed_step2_rerun_ignores_an_opening_balance_count(self):
        """Review F1: a Failed Step 2 imported nothing, so a re-run must not add the shared
        imported_records that an opening-balance import wrote in between (probe shortcut: that
        write is seeded with db_set, as import_opening_balances_only does on success: 1)."""
        doc = self._make_migration()
        res, enqueue = self._start_step2_4495(doc)
        self._run_enqueued_4495(enqueue, _FakeIterator(per_type={}, raise_for={2, 7}))
        doc.reload()
        self.assertEqual(doc.transaction_import_status, "Failed")
        doc.db_set({"migration_status": "Completed", "imported_records": 1})
        res, enqueue = self._start_step2_4495(doc)
        self.assertTrue(res["success"], msg=res)
        self._run_enqueued_4495(enqueue, _FakeIterator(per_type={}, raise_for={2, 7}))
        doc.reload()
        self.assertEqual(doc.transaction_import_status, "Failed", msg="nothing was imported by Step 2")
