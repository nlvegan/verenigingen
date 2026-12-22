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

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.sepa.test_dd_batch_duplicate_invoice_guard import _DuplicateInvoiceBase
from verenigingen.verenigingen_payments.utils.sepa_constants import (
    ROW_NOT_IN_FILE_CODE,
    ROW_RETURNED_CODE,
)


class _CrossBatchBase1222(_DuplicateInvoiceBase):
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
        """The REST/form entry point, as a user that holds Direct Debit Batch write."""
        row = self._member_mandate_row()
        first = self._insert_batch_1222([row])
        doc = self._unsaved_batch([row]).as_dict()

        frappe.set_user("Administrator")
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

    def test_control_resaving_an_unchanged_batch_is_not_blocked_by_itself(self):
        row = self._member_mandate_row()
        batch = self._insert_batch_1222([row])
        batch.batch_description = "edited"
        batch.save()
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", batch.name, "batch_description"), "edited")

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
        first.cancel()
        first.reload()
        self.assertEqual((first.docstatus, first.status), (2, "Cancelled"))
        self.assertEqual(
            frappe.db.count("Direct Debit Batch Invoice", {"parent": first.name, "invoice": row["invoice"]}), 1
        )
        self._assert_second_batch_accepted_1222(row)

    def test_invoice_of_a_cancelled_batch_whose_rows_were_not_cascaded_is_batchable(self):
        """Shortcut: parent set to docstatus 2 / Cancelled directly, rows left at 1, so the
        PARENT-status half of the predicate is what releases the invoice."""
        row = self._member_mandate_row()
        first = self._insert_batch_1222([row])
        first.submit()
        frappe.db.set_value("Direct Debit Batch", first.name, {"docstatus": 2, "status": "Cancelled"})
        frappe.db.set_value("Direct Debit Batch Invoice", {"parent": first.name}, "docstatus", 1)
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

    def test_returned_invoice_is_batchable_again(self):
        """#4005: once the row carries the return marker the invoice is eligible again."""
        row = self._member_mandate_row()
        first = self._insert_batch_1222([row])
        frappe.db.set_value(
            "Direct Debit Batch Invoice",
            self._first_batch_row_name_1222(first, row["invoice"]),
            {"status": "Failed", "result_code": ROW_RETURNED_CODE},
        )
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
