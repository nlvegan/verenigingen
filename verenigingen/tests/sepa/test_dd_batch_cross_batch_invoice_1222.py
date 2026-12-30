"""An invoice is in at most ONE open Direct Debit Batch (#1222).

`DirectDebitBatch.validate_no_duplicate_invoices` (#606) compares the rows of ONE batch.
Two batches each listing an invoice once passed every check, both submitted, and both
generated a pain.008 containing the invoice: the member debited twice. No race was needed;
the cross-batch rule lived only in loaders the form path never calls.

Fixture shortcuts, stated so nobody builds a claim on them:
- a CANCELLED batch is made by the real submit-then-cancel flow;
- a cancelled child ROW (docstatus 2 under a live parent), a NOT_IN_FILE row, a returned
  row and a past-dated stranded draft are written with `frappe.db.set_value` /
  `db_set`. The returned row is written exactly as
  `batch_processing_service.record_returned_collection` writes it (status Failed,
  result_code RETURNED); the real return flow needs a booked Payment Entry and a bank
  return file, which is out of reach for a unit fixture.
"""

import threading
from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.singleton_backup import CommittingSingletonBackup
from verenigingen.tests.sepa.test_dd_batch_duplicate_invoice_guard import _DuplicateInvoiceBase
from verenigingen.tests.services.payment.test_sepa_upload_integration import (
    _ensure_sepa_settings_for_xml_generation,
)
from verenigingen.verenigingen_payments.api.sepa_batch_ui import get_open_batch_invoice_names
from verenigingen.verenigingen_payments.utils.sepa_batch_file import cancel_batch_not_collected
from verenigingen.verenigingen_payments.utils.sepa_constants import (
    ROW_NOT_IN_FILE_CODE,
    ROW_RETURNED_CODE,
)


class _CrossBatchBase1222(_DuplicateInvoiceBase):
    """Submitting a batch generates its SEPA file, which refuses to run without a creditor
    id, company BIC and IBAN. A CI site has none of them (a warm test site does), so the
    module sets the configuration up itself and puts the two settings singletons back
    afterwards (a committing window: the helper commits)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._create_sepa_settings_1222()

    @classmethod
    def _create_sepa_settings_1222(cls):
        backup = CommittingSingletonBackup("Verenigingen Settings", "Verenigingen Payments Settings")
        backup.backup()
        cls.addClassCleanup(backup.restore)  # LIFO: runs before the framework's rollback cleanup
        _ensure_sepa_settings_for_xml_generation()

    def _insert_batch_1222(self, rows, **overrides):
        batch = self._unsaved_batch(rows)
        batch.update(overrides)
        batch.insert()
        self._track("Direct Debit Batch", batch.name)
        return batch

    def _first_batch_row_name_1222(self, batch, invoice):
        return frappe.db.get_value(
            "Direct Debit Batch Invoice", {"parent": batch.name, "invoice": invoice}, "name"
        )

    def _staff_user_1222(self):
        email = f"staff-1222-{frappe.generate_hash(length=6)}@example.com"
        self.create_test_user(email, roles=["Verenigingen Staff"])
        return email

    def _two_groups_1222(self):
        stale = self._member_mandate_row()
        good = self._member_mandate_row(35.0, "1991-02-02")
        holder = self._insert_batch_1222([stale])
        return stale, good, holder

    @contextmanager
    def _optimizer_inputs_1222(self, groups):
        """Hand the real optimizer fixed eligibility and groups; everything after is real."""
        from verenigingen.verenigingen_payments.api import dd_batch_optimizer as opt

        eligible = [dict(row) for group in groups for row in group]
        with (
            patch.object(opt, "get_eligible_invoices_for_batching", return_value=eligible),
            patch.object(opt, "analyze_invoices_for_optimization", return_value={}),
            patch.object(opt, "create_optimal_batch_groups", return_value=groups),
        ):
            yield

    def _refused_message_1222(self, rows):
        with self.assertRaises(frappe.ValidationError) as ctx:
            self._unsaved_batch(rows).insert()
        return str(ctx.exception)


class TestSequentialCrossBatch1222(_CrossBatchBase1222):
    def test_second_batch_with_an_invoice_already_in_an_open_batch_is_refused(self):
        row = self._member_mandate_row()
        first = self._insert_batch_1222([row])

        message = self._refused_message_1222([row])

        self.assertIn(row["invoice"], message)
        self.assertIn(first.name, message)

    def test_invoice_in_a_SUBMITTED_batch_blocks_a_second_batch(self):
        """The money case: the first batch's file already exists."""
        row = self._member_mandate_row()
        first = self._insert_batch_1222([row])
        first.submit()
        self.assertEqual(first.docstatus, 1)
        self.assertIn(first.name, self._refused_message_1222([row]))

    def test_refused_through_frappe_client_save_as_a_staff_user(self):
        """The REST/form entry point, as a real staff user (Direct Debit Batch write only)."""
        row = self._member_mandate_row()
        first = self._insert_batch_1222([row])
        doc = self._unsaved_batch([row]).as_dict()

        self.addCleanup(frappe.set_user, "Administrator")
        frappe.set_user(self._staff_user_1222())
        with self.assertRaises(frappe.ValidationError) as ctx:
            frappe.client.save(doc)
        self.assertIn(first.name, str(ctx.exception))

    def test_adding_a_row_to_an_existing_draft_that_is_in_another_batch_is_refused(self):
        row_a = self._member_mandate_row()
        row_b = self._member_mandate_row(35.0, "1991-02-02")
        self._insert_batch_1222([row_a])
        second = self._insert_batch_1222([row_b])

        second.append("invoices", dict(row_a))
        with self.assertRaises(frappe.ValidationError) as ctx:
            second.save()
        self.assertIn(row_a["invoice"], str(ctx.exception))

    def test_control_within_batch_duplicate_is_still_refused_by_its_own_message(self):
        row = self._member_mandate_row()
        self.assertIn("more than once", self._refused_message_1222([row, row]).lower())

    def test_control_a_different_invoice_in_a_second_batch_is_accepted(self):
        row_a = self._member_mandate_row()
        row_b = self._member_mandate_row(35.0, "1991-02-02")
        self._insert_batch_1222([row_a])
        second = self._insert_batch_1222([row_b])
        self.assertEqual(len(second.invoices), 1)

    def test_control_a_batch_is_not_blocked_by_its_own_rows(self):
        """The holder of every row is the batch itself: adding a row, and submitting, must
        pass. Both go through the predicate with exclude_batch set, so ignoring it reddens this."""
        row_a = self._member_mandate_row()
        row_b = self._member_mandate_row(35.0, "1991-02-02")
        batch = self._insert_batch_1222([row_a])
        batch.append("invoices", dict(row_b))
        batch.save()
        self.assertEqual(len(batch.invoices), 2)
        batch.submit()
        self.assertEqual(batch.docstatus, 1)

    def test_submit_is_refused_when_a_legacy_draft_pair_shares_an_invoice(self):
        """The two drafts exist (planted below the document layer, as pre-fix data does).
        Submitting either must be refused: submit is the step that puts the file on disk."""
        row_a = self._member_mandate_row()
        row_b = self._member_mandate_row(35.0, "1991-02-02")
        first = self._insert_batch_1222([row_a])
        second = self._insert_batch_1222([row_b])
        clone = frappe.copy_doc(
            frappe.get_doc("Direct Debit Batch Invoice", self._first_batch_row_name_1222(first, row_a["invoice"]))
        )
        clone.update({"name": None, "idx": 99, "parent": second.name})
        clone.db_insert()
        second.reload()
        self.assertEqual(len(second.invoices), 2)
        with self.assertRaises(frappe.ValidationError) as ctx:
            second.submit()
        self.assertIn(first.name, str(ctx.exception))
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", second.name, "docstatus"), 0)


class TestMustStayBatchable1222(_CrossBatchBase1222):
    """The plausible over-fix is blocking these. Each needs a real row holding the invoice."""

    def _assert_second_batch_accepted_1222(self, row):
        second = self._insert_batch_1222([row])
        self.assertEqual(second.invoices[0].invoice, row["invoice"])

    def test_invoice_of_a_cancelled_batch_is_batchable(self):
        row = self._member_mandate_row()
        first = self._insert_batch_1222([row])
        first.submit()
        cancel_batch_not_collected(first.name)
        first.reload()
        self.assertEqual((first.docstatus, first.status), (2, "Cancelled"))
        self.assertEqual(
            frappe.db.count("Direct Debit Batch Invoice", {"parent": first.name, "invoice": row["invoice"]}), 1
        )
        self._assert_second_batch_accepted_1222(row)

    def test_cancelled_parent_docstatus_alone_releases_the_invoice(self):
        """Shortcut: parent docstatus 2 with its status left as submission set it and rows left at 1, so
        only the parent's docstatus clause can release the invoice."""
        row = self._member_mandate_row()
        first = self._insert_batch_1222([row])
        first.submit()
        frappe.db.set_value("Direct Debit Batch", first.name, "docstatus", 2)
        self.assertNotIn(
            frappe.db.get_value("Direct Debit Batch", first.name, "status"), ("Cancelled", "Rolled Back")
        )
        self._assert_second_batch_accepted_1222(row)

    def test_cancelled_parent_status_alone_releases_the_invoice(self):
        """Shortcut: status 'Cancelled' written on a docstatus-1 parent whose rows are at 1,
        so only the parent's status clause can release the invoice."""
        row = self._member_mandate_row()
        first = self._insert_batch_1222([row])
        first.submit()
        frappe.db.set_value("Direct Debit Batch", first.name, "status", "Cancelled")
        self._assert_second_batch_accepted_1222(row)

    def test_invoice_of_a_rolled_back_batch_is_batchable(self):
        """Shortcut: status written directly; rolled back means submitted, rows Pending (#3021)."""
        row = self._member_mandate_row()
        first = self._insert_batch_1222([row])
        first.submit()
        frappe.db.set_value("Direct Debit Batch", first.name, "status", "Rolled Back")
        self._assert_second_batch_accepted_1222(row)

    def test_invoice_of_a_cancelled_row_is_batchable(self):
        row = self._member_mandate_row()
        first = self._insert_batch_1222([row])
        frappe.db.set_value(
            "Direct Debit Batch Invoice", self._first_batch_row_name_1222(first, row["invoice"]), "docstatus", 2
        )
        self._assert_second_batch_accepted_1222(row)

    def test_returned_row_releases_the_invoice_for_a_batch_by_hand(self):
        """The money came back, so staff may collect it again (#4741). The optimizer, the monthly
        flow, retry and the pickers still leave it alone until #4005. Shortcut: row written with
        set_value; test_one_file_per_invoice_4741 has the real return."""
        row = self._member_mandate_row()
        first = self._insert_batch_1222([row])
        frappe.db.set_value(
            "Direct Debit Batch Invoice",
            self._first_batch_row_name_1222(first, row["invoice"]),
            {"status": "Failed", "result_code": ROW_RETURNED_CODE},
        )
        # Asked before the second batch, which holds the invoice itself.
        self.assertEqual(get_open_batch_invoice_names(invoice=row["invoice"]), {row["invoice"]})
        self._assert_second_batch_accepted_1222(row)

    def test_invoice_left_out_of_the_file_is_batchable_again(self):
        row = self._member_mandate_row()
        first = self._insert_batch_1222([row])
        frappe.db.set_value(
            "Direct Debit Batch Invoice",
            self._first_batch_row_name_1222(first, row["invoice"]),
            {"status": "Failed", "result_code": ROW_NOT_IN_FILE_CODE},
        )
        self._assert_second_batch_accepted_1222(row)

    def test_invoice_of_a_stranded_past_dated_draft_is_batchable(self):
        row = self._member_mandate_row()
        first = self._insert_batch_1222([row])
        first.db_set("batch_date", add_days(today(), -3))
        self._assert_second_batch_accepted_1222(row)

    def test_control_a_plain_failed_row_of_a_live_batch_still_locks(self):
        """A row that failed while being booked (result_code RJCT) is not released: only the
        NOT_IN_FILE and RETURNED markers are. Without this a predicate that released EVERY
        Failed row would pass the two tests above."""
        row = self._member_mandate_row()
        first = self._insert_batch_1222([row])
        frappe.db.set_value(
            "Direct Debit Batch Invoice",
            self._first_batch_row_name_1222(first, row["invoice"]),
            {"status": "Failed", "result_code": "RJCT"},
        )
        self.assertIn(first.name, self._refused_message_1222([row]))


class TestOptimizerRunSkipsARefusedGroup1222(_CrossBatchBase1222):
    """One group whose invoice another run already batched is skipped, not the whole run."""

    def _run_optimizer_1222(self, groups):
        from verenigingen.verenigingen_payments.api import dd_batch_optimizer as opt

        with self._optimizer_inputs_1222(groups):
            return opt, opt.create_optimal_batches(target_date=add_days(today(), 1))

    def test_a_refused_group_is_skipped_and_the_remaining_groups_are_built(self):
        stale, good, holder = self._two_groups_1222()
        _opt, result = self._run_optimizer_1222([[dict(stale)], [dict(good)]])
        for name in result.get("batch_names", []):
            self._track("Direct Debit Batch", name)

        self.assertTrue(result["success"], result)
        self.assertEqual(result["batches_created"], 1)
        self.assertEqual(frappe.db.get_value("Direct Debit Batch Invoice", {"invoice": good["invoice"]}, "parent"), result["batch_names"][0])
        skipped = result["already_batched_skipped"]
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["invoices"], [stale["invoice"]])
        self.assertEqual(skipped[0]["held_by"], [{"invoice": stale["invoice"], "batch": holder.name}])
        self.assertEqual(frappe.db.count("Direct Debit Batch Invoice", {"invoice": stale["invoice"]}), 1)

    def test_any_other_failure_still_ends_the_run(self):
        """Control: only the cross-batch refusal is skipped. A lock wait, a deadlock, an ordinary
        error and a plain `frappe.ValidationError` end the run as before (nothing after the
        failing group is built). `InvoiceInAnotherOpenBatch` IS a ValidationError, so a handler
        widened to `except frappe.ValidationError` (or `Exception`) must turn this red."""
        good = self._member_mandate_row()
        other = self._member_mandate_row(35.0, "1991-02-02")
        self.expectErrorLog("DD Batch Optimization Error")
        errors = (
            RuntimeError("boom"),
            frappe.ValidationError("an ordinary refusal"),
            frappe.QueryDeadlockError("1213"),
            frappe.QueryTimeoutError("1205"),
        )
        for error in errors:
            before = frappe.db.count("Direct Debit Batch")
            from verenigingen.verenigingen_payments.api import dd_batch_optimizer as opt

            with patch.object(opt, "create_dd_batch_document", side_effect=error):
                _opt, result = self._run_optimizer_1222([[dict(good)], [dict(other)]])
            self.assertFalse(result["success"], error)
            # the ORIGINAL error ended the run: a widened handler would catch it and die on
            # `refusal.holders` instead, which also ends the run but with a different error
            self.assertEqual(result["error"], str(error))
            self.assertEqual(result["batches_created"], 0)
            self.assertNotIn("already_batched_skipped", result)
            self.assertEqual(frappe.db.count("Direct Debit Batch"), before)

    def test_a_real_within_batch_duplicate_still_ends_the_run(self):
        """Control with the REAL refusal `validate_no_duplicate_invoices` raises (a
        ValidationError that is not the cross-batch one): the run ends, nothing is skipped."""
        good = self._member_mandate_row()
        other = self._member_mandate_row(35.0, "1991-02-02")
        self.expectErrorLog("DD Batch Optimization Error")
        before = frappe.db.count("Direct Debit Batch")
        _opt, result = self._run_optimizer_1222([[dict(good), dict(good)], [dict(other)]])
        self.assertFalse(result["success"], result)
        self.assertNotIn("holders", result["error"])  # not an AttributeError from a widened handler
        self.assertIn(good["invoice"], result["error"])  # the within-batch duplicate message itself
        self.assertEqual(result["batches_created"], 0)
        self.assertNotIn("already_batched_skipped", result)
        self.assertEqual(frappe.db.count("Direct Debit Batch"), before)


class TestSchedulerReportsSkippedGroups1222(_CrossBatchBase1222):
    """Staff must be told about a refused group: `already_batched_skipped` alone is read by
    nothing, and an all-skipped run otherwise falls into the unread "no eligible invoices"
    `frappe.logger().info` branch (as #627 found for #2716's undeterminable skips)."""

    REPORT_TITLE_1222 = "SEPA Batch Scheduler - Invoices Skipped (Already In Another Open Batch)"

    def _run_scheduler_1222(self, groups):
        from verenigingen.verenigingen_payments.api import dd_batch_scheduler as sched

        before = frappe.utils.now()
        with (
            patch.object(sched, "is_batch_creation_day", return_value=True),
            patch.object(sched, "should_skip_batch_creation", return_value=False),
            patch.object(sched, "get_scheduler_config", return_value={"min_invoices_per_batch": 1}),
            patch.object(
                sched,
                "get_payments_settings",
                return_value=frappe._dict(enable_auto_batch_creation=1, save=lambda: None),
            ),
            patch.object(sched, "get_next_business_day", return_value=add_days(today(), 1)),
            patch("frappe.sendmail"),  # Mock justified: External Service - outgoing mail, not business logic
            self._optimizer_inputs_1222(groups),
        ):
            sched._daily_batch_optimization_impl()
        for name in frappe.get_all("Direct Debit Batch", filters={"creation": [">=", before]}, pluck="name"):
            self._track("Direct Debit Batch", name)
        return before

    def _reports_since_1222(self, before):
        return frappe.get_all(
            "Error Log",
            filters={"creation": [">=", before], "method": self.REPORT_TITLE_1222},
            pluck="error",
        )

    def test_a_skipped_group_is_reported_naming_the_invoices_and_the_holding_batches(self):
        self.expectErrorLog(self.REPORT_TITLE_1222)
        stale, good, holder = self._two_groups_1222()
        before = self._run_scheduler_1222([[dict(stale)], [dict(good)]])
        reports = self._reports_since_1222(before)
        self.assertEqual(len(reports), 1, reports)
        self.assertIn(stale["invoice"], reports[0])
        self.assertIn(holder.name, reports[0])
        self.assertNotIn(good["invoice"], reports[0])

    def test_a_run_where_every_group_is_skipped_is_still_reported(self):
        self.expectErrorLog(self.REPORT_TITLE_1222)
        stale, _good, holder = self._two_groups_1222()
        before = self._run_scheduler_1222([[dict(stale)]])
        reports = self._reports_since_1222(before)
        self.assertEqual(len(reports), 1, reports)
        self.assertIn(stale["invoice"], reports[0])
        self.assertIn(holder.name, reports[0])

    def test_control_a_run_that_skips_nothing_makes_no_report(self):
        good = self._member_mandate_row()
        before = self._run_scheduler_1222([[dict(good)]])
        self.assertTrue(frappe.db.exists("Direct Debit Batch Invoice", {"invoice": good["invoice"]}))
        self.assertEqual(self._reports_since_1222(before), [])


class TestOptimizerStaleEligibility1222(_CrossBatchBase1222):
    """The optimizer reads eligibility once per run. A second run that read it before the
    first batch existed batches the invoice again; modelled here by handing the optimizer's
    document builder an invoice that is already in an open batch."""

    def test_optimizer_document_builder_cannot_batch_an_invoice_twice(self):
        from verenigingen.verenigingen_payments.api import dd_batch_optimizer as opt

        row = self._member_mandate_row()
        first = self._insert_batch_1222([row])
        stale = {
            "invoice": row["invoice"],
            "membership": row["membership"],
            "member": row["member"],
            "member_name": row["member_name"],
            "amount": row["amount"],
            "currency": "EUR",
            "iban": row["iban"],
            "mandate_reference": row["mandate_reference"],
        }
        before = frappe.db.count("Direct Debit Batch")
        usage_filters = {"reference_doctype": "Sales Invoice", "reference_name": row["invoice"]}
        usage_before = frappe.db.count("SEPA Mandate Usage", usage_filters)
        with self.assertRaises(frappe.ValidationError) as ctx:
            opt.create_dd_batch_document([stale], add_days(today(), 1), 1, opt.DEFAULT_CONFIG.copy())
        self.assertIn(first.name, str(ctx.exception))
        self.assertEqual(frappe.db.count("Direct Debit Batch"), before)
        # the refused batch must not leave a second Pending usage row for the invoice
        self.assertEqual(frappe.db.count("SEPA Mandate Usage", usage_filters), usage_before)


class TestDirectChildWrite1222(_CrossBatchBase1222):
    """`POST /api/resource/Direct Debit Batch Invoice` is `new_doc(...).insert()` on the CHILD:
    it never runs the parent's validate. Production never inserts a child row directly
    (grep: no writer), so a direct insert, or a direct re-point of `invoice`, is refused."""

    def _direct_row_1222(self, batch, row):
        return frappe.get_doc(
            {
                **row,
                "doctype": "Direct Debit Batch Invoice",
                "parent": batch.name,
                "parenttype": "Direct Debit Batch",
                "parentfield": "invoices",
            }
        )

    def _open_holders_1222(self, invoice):
        return frappe.db.sql(
            "select parent from `tabDirect Debit Batch Invoice` where invoice=%s and docstatus!=2", invoice
        )

    def _assert_direct_insert_refused_1222(self, user):
        row_a = self._member_mandate_row()
        row_b = self._member_mandate_row(35.0, "1991-02-02")
        self._insert_batch_1222([row_a])
        batch_b = self._insert_batch_1222([row_b])
        self.addCleanup(frappe.set_user, "Administrator")
        frappe.set_user(user)
        with self.assertRaises(frappe.ValidationError):
            self._direct_row_1222(batch_b, row_a).insert()
        frappe.set_user("Administrator")
        self.assertEqual(len(self._open_holders_1222(row_a["invoice"])), 1)

    def test_direct_child_insert_as_a_staff_user_is_refused(self):
        self._assert_direct_insert_refused_1222(self._staff_user_1222())

    def test_direct_child_insert_as_administrator_is_refused(self):
        self._assert_direct_insert_refused_1222("Administrator")

    def test_direct_child_insert_duplicating_a_row_of_its_own_batch_is_refused(self):
        row = self._member_mandate_row()
        batch = self._insert_batch_1222([row])
        with self.assertRaises(frappe.ValidationError):
            self._direct_row_1222(batch, row).insert()
        self.assertEqual(
            frappe.db.count("Direct Debit Batch Invoice", {"parent": batch.name, "invoice": row["invoice"]}), 1
        )

    def test_direct_repoint_of_an_existing_row_to_a_held_invoice_is_refused(self):
        row_a = self._member_mandate_row()
        row_b = self._member_mandate_row(35.0, "1991-02-02")
        self._insert_batch_1222([row_a])
        batch_b = self._insert_batch_1222([row_b])
        child = frappe.get_doc(
            "Direct Debit Batch Invoice", self._first_batch_row_name_1222(batch_b, row_b["invoice"])
        )
        child.invoice = row_a["invoice"]
        with self.assertRaises(frappe.ValidationError):
            child.save()

    def test_control_direct_save_of_a_row_that_keeps_its_invoice_is_allowed(self):
        """dd_batch_api's update_mandate path loads a row and saves it standalone."""
        row = self._member_mandate_row()
        batch = self._insert_batch_1222([row])
        child = frappe.get_doc(
            "Direct Debit Batch Invoice", self._first_batch_row_name_1222(batch, row["invoice"])
        )
        child.result_message = "touched directly"
        child.save()
        self.assertEqual(
            frappe.db.get_value("Direct Debit Batch Invoice", child.name, "result_message"),
            "touched directly",
        )

    def test_control_a_row_saved_through_its_parent_is_not_refused_by_the_child_rule(self):
        row = self._member_mandate_row()
        batch = self._insert_batch_1222([row])
        batch.invoices[0].result_message = "via parent"
        batch.save()
        self.assertEqual(
            frappe.db.get_value("Direct Debit Batch Invoice", batch.invoices[0].name, "result_message"),
            "via parent",
        )


class TestLockFootprint1222(_CrossBatchBase1222):
    """What the check's locks do to OTHER batches, and the lock order against reconciliation."""

    def _create_commit_1222(self):
        frappe.db.commit()

    def _create_on_second_connection_1222(self, site, work, outcome, ready):
        frappe.init(site=site)
        frappe.connect()
        try:
            frappe.set_user("Administrator")
            frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 4")
            work(outcome, ready)
            frappe.db.commit()
        except Exception as exc:
            frappe.db.rollback()
            outcome["error"] = exc
        finally:
            ready.set()
            frappe.destroy()

    def _run_thread_1222(self, work, wait_ready=True):
        outcome, ready = {}, threading.Event()
        worker = threading.Thread(
            target=self._create_on_second_connection_1222,
            args=(frappe.local.site, work, outcome, ready),
            daemon=True,
        )
        worker.start()
        if wait_ready:
            self.assertTrue(ready.wait(30))
            worker.join(timeout=30)
            self.assertFalse(worker.is_alive())
        return worker, outcome, ready

    def _unrelated_batch_1222(self):
        batch = self._insert_batch_1222([self._member_mandate_row(45.0, "1992-03-03")])
        self._create_commit_1222()
        return batch

    @staticmethod
    def _touch_rows_of_1222(batch_name):
        def work(outcome, ready):
            frappe.db.sql(
                "UPDATE `tabDirect Debit Batch Invoice` SET result_message = 'unrelated' WHERE parent = %s",
                batch_name,
            )

        return work

    def test_validating_a_new_batch_does_not_block_an_unrelated_batch(self):
        unrelated = self._unrelated_batch_1222()
        row = self._member_mandate_row()
        self._create_commit_1222()
        batch = self._unsaved_batch([row])
        batch.validate_invoices_not_in_another_open_batch()  # locks held until rollback

        _worker, outcome, _ready = self._run_thread_1222(self._touch_rows_of_1222(unrelated.name))
        self.assertNotIn("error", outcome, "an unrelated batch's rows were locked by the check")

    def test_validating_an_added_row_does_not_block_an_unrelated_batch(self):
        unrelated = self._unrelated_batch_1222()
        existing = self._insert_batch_1222([self._member_mandate_row(35.0, "1991-02-02")])
        row = self._member_mandate_row()
        self._create_commit_1222()
        existing.append("invoices", dict(row))
        existing.validate_invoices_not_in_another_open_batch()  # exclude_batch set: the other shape

        _worker, outcome, _ready = self._run_thread_1222(self._touch_rows_of_1222(unrelated.name))
        self.assertNotIn("error", outcome, "an unrelated batch's rows were locked by the check")

    def test_adding_an_already_batched_invoice_never_deadlocks_with_reconciliation(self):
        """Reconciliation locks the batch and its rows first, then the invoice (via the Payment
        Entry). The save below must refuse the already-batched invoice WITHOUT waiting on that
        batch, and the reconciliation must then finish without a deadlock."""
        row = self._member_mandate_row()
        holder = self._insert_batch_1222([row])
        self._create_commit_1222()
        other = self._unsaved_batch([row])
        frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 4")
        release = threading.Event()

        def reconcile(outcome, ready):
            frappe.db.sql("SELECT name FROM `tabDirect Debit Batch` WHERE name = %s FOR UPDATE", holder.name)
            frappe.db.sql(
                "UPDATE `tabDirect Debit Batch Invoice` SET status = status WHERE parent = %s", holder.name
            )
            ready.set()
            release.wait(30)
            frappe.db.sql("SELECT name FROM `tabSales Invoice` WHERE name = %s FOR UPDATE", row["invoice"])

        worker, outcome, ready = self._run_thread_1222(reconcile, wait_ready=False)
        self.assertTrue(ready.wait(30))
        try:
            with self.assertRaises(frappe.ValidationError) as ctx:
                other.validate_invoices_not_in_another_open_batch()
            self.assertIn(holder.name, str(ctx.exception))
        finally:
            release.set()
            worker.join(timeout=30)
        self.assertNotIn("error", outcome, "reconciliation lost a deadlock to the check")


class TestTwoConnectionOverlap1222(_CrossBatchBase1222):
    """Two inserts of the same invoice from two DB connections must not both commit.

    The fixture (member, mandate, invoice) is committed so the second connection sees it.
    Connection A inserts batch A and HOLDS its transaction open; connection B inserts batch
    B for the same invoice on a thread. B's check cannot see A's uncommitted rows, so
    without a lock both pass and both commit. With the invoice row lock B waits for A, then
    sees A's committed batch and is refused.
    """

    def _create_committed_fixture_1222(self):
        row = self._member_mandate_row()
        frappe.db.commit()
        return row

    def _create_release_commit_1222(self):
        frappe.db.commit()

    def _create_insert_on_second_connection_1222(self, site, row, outcome, started):
        frappe.init(site=site)
        frappe.connect()
        try:
            frappe.set_user("Administrator")
            batch = self._unsaved_batch([row])
            started.set()
            batch.insert()
            frappe.db.commit()
            outcome["batch"] = batch.name
        except Exception as exc:
            frappe.db.rollback()
            outcome["error"] = exc
        finally:
            frappe.destroy()

    def test_insert_waits_for_a_row_add_that_has_checked_but_not_yet_saved(self):
        """The check-then-write window of the UPDATE path. A new batch's insert is already
        serialised against other inserts by the naming-series row lock (`getseries`, FOR
        UPDATE, held to commit); adding a row to an EXISTING draft takes no such lock.

        A has run its check (and holds whatever lock the fix takes) but has not saved; B
        inserts a batch with the same invoice. B must wait, A must then save without error,
        and B must be refused with the cross-batch message, not die as a deadlock victim and
        not commit. Without the invoice-row lock both take compatible share locks, both
        write, and InnoDB kills one of them with a deadlock error."""
        site = frappe.local.site
        row = self._create_committed_fixture_1222()
        other = self._member_mandate_row(35.0, "1991-02-02")
        existing = self._insert_batch_1222([other])
        # Commit it: its uncommitted insert holds the naming-series row lock, which would make
        # B wait for the SERIES and hide whether the invoice lock does anything.
        self._create_release_commit_1222()
        existing.append("invoices", dict(row))
        existing.validate_invoices_not_in_another_open_batch()

        outcome, started = {}, threading.Event()
        worker = threading.Thread(
            target=self._create_insert_on_second_connection_1222, args=(site, row, outcome, started), daemon=True
        )
        worker.start()
        self.assertTrue(started.wait(30))
        worker.join(timeout=4)
        self.assertTrue(worker.is_alive(), "B did not wait for A: it finished while A held the window")

        existing.save()
        self._create_release_commit_1222()
        worker.join(timeout=60)
        self.assertFalse(worker.is_alive())

        if "batch" in outcome:
            self._track("Direct Debit Batch", outcome["batch"])
        self.assertNotIn("batch", outcome, "B committed a second batch for the invoice")
        self.assertIn("already in another open", str(outcome.get("error")))
        self.assertIn(existing.name, str(outcome["error"]))

    def test_concurrent_inserts_for_one_invoice_cannot_both_commit(self):
        site = frappe.local.site
        row = self._create_committed_fixture_1222()
        batch_a = self._unsaved_batch([row])
        batch_a.insert()  # transaction stays open on THIS connection
        self._track("Direct Debit Batch", batch_a.name)

        outcome, started = {}, threading.Event()
        worker = threading.Thread(
            target=self._create_insert_on_second_connection_1222, args=(site, row, outcome, started), daemon=True
        )
        worker.start()
        self.assertTrue(started.wait(30))
        worker.join(timeout=3)  # B must be waiting on A's lock, not finished
        self._create_release_commit_1222()  # A commits; B proceeds
        worker.join(timeout=60)
        self.assertFalse(worker.is_alive(), "second connection never finished (lock not released?)")

        committed = frappe.db.sql(
            "select parent from `tabDirect Debit Batch Invoice` where invoice=%s and docstatus!=2",
            row["invoice"],
        )
        if "batch" in outcome:
            self._track("Direct Debit Batch", outcome["batch"])
        self.assertEqual(len(committed), 1, f"invoice committed in {len(committed)} batches: {committed}")
        self.assertIn("error", outcome)
        self.assertIn(batch_a.name, str(outcome["error"]))
