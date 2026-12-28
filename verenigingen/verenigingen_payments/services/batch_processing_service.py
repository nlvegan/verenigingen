"""
Batch Processing Service

This service handles medium complexity batch processing operations for SEPA direct debit.
Extracted from Direct Debit Batch system for better separation of concerns.
"""

from typing import TYPE_CHECKING, Any, Dict

import frappe
from frappe import _
from frappe.utils import flt

from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, rollback_to_savepoint
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout
from verenigingen.verenigingen_payments.services.batch_validation_service import batch_validation_service
from verenigingen.verenigingen_payments.services.sepa_configuration_service import sepa_config_service
from verenigingen.verenigingen_payments.utils.sepa_constants import (
    COLLECTED_ROW_STATUSES,
    ROW_NOT_IN_FILE_CODE,
    ROW_RETURNED_CODE,
    batch_is_submitted,
    row_left_out_of_file,
    row_returned_by_bank,
)
from verenigingen.verenigingen_payments.utils.sepa_file_rows import (
    DOUBTFUL,
    NOT_CHECKED,
    NOT_IN_FILE,
    WRONGLY_MARKED,
    check_rows_against_file,
    not_checked_message,
    why_not_booked,
)
from verenigingen.verenigingen_payments.utils.sepa_utilities import (
    BatchLoggingUtilities,
    CalculationUtilities,
    InvoiceManagementUtilities,
)

RETURN_RECORDED = "recorded"
RETURN_NO_ROW = "no_row"
RETURN_RECORD_FAILED = "failed"

if TYPE_CHECKING:
    from erpnext.accounts.doctype.payment_entry.payment_entry import PaymentEntry


class BatchProcessingService:
    """Service for SEPA batch processing operations"""

    def __init__(self):
        self.config_service = sepa_config_service
        self.validation_service = batch_validation_service

    def refuse_if_rolled_back(self, batch_name: str, action: str) -> None:
        """Refuse any re-processing of a Rolled Back batch (#3074, maintainer ruling).

        A rollback cancels the batch's Payment Entries and mandate usage, and leaves its rows
        Pending. Collecting them again from THIS batch would book new Payment Entries and skew
        FRST/RCUR sequencing; re-collection happens only through a NEW batch. The PERSISTED
        status is read (not the in-memory one), because every writer of "Rolled Back" uses
        db.set_value and the caller's doc may predate it.
        """
        if frappe.db.get_value("Direct Debit Batch", batch_name, "status") == "Rolled Back":
            frappe.throw(
                _(
                    "Batch {0} was rolled back and cannot be {1}. Collect these invoices again "
                    "by creating a new batch."
                ).format(batch_name, action)
            )

    def mark_batch_invoices_as_paid(self, batch_doc) -> int:
        """
        Mark all invoices in the batch as paid and create payment entries.

        Args:
            batch_doc: Direct Debit Batch document

        Returns:
            Number of invoices collected by THIS call (rows already Successful
            are skipped and not counted; the batch status still counts them)

        Raises:
            frappe.ValidationError: If batch is not in correct state
        """
        if batch_doc.docstatus != 1:
            frappe.throw(_("Batch must be submitted before marking invoices as paid"))

        self.refuse_if_rolled_back(batch_doc.name, _("marked as processed"))

        # #1242: a submitted batch is not proof a SEPA file was ever sent to a
        # bank -- on_submit() defers generation (leaving sepa_file_generated=0)
        # when the submitter cannot clear the CRITICAL security level
        # generate_sepa_xml() requires (#1231's Staff-submit path). Marking such
        # a batch's invoices "paid" would record a collection that never
        # happened, so require the file explicitly rather than inferring it
        # from docstatus/status.
        if not batch_doc.sepa_file_generated:
            frappe.throw(_("SEPA file must be generated before marking invoices as paid"))

        success_count = 0
        already_collected = 0
        left_out = 0
        differences = []
        file_notes = []
        not_checked = []
        verdicts = check_rows_against_file(batch_doc, batch_doc.invoices)

        for invoice_item in batch_doc.invoices:
            # #2573: a row is set Successful only after its Payment Entry was created
            # (same transaction), so Successful means "this batch already collected it".
            # Re-entering would make ERPNext reject the duplicate and overwrite the row
            # (and the batch) as Failed although the Payment Entry exists.
            if invoice_item.status == "Successful":
                already_collected += 1
                continue

            # #2839, #4900: the bank was not asked for this debit, or that is in doubt. Booking it
            # would mark the invoice Paid without a collection.
            verdict = verdicts[invoice_item.name]
            if verdict in (NOT_IN_FILE, WRONGLY_MARKED, DOUBTFUL):
                left_out += 1
                file_notes += self._leave_unbooked(batch_doc.name, invoice_item, verdict)
                continue

            invoice = None
            try:
                # Get the invoice
                invoice = frappe.get_doc("Sales Invoice", invoice_item.invoice)

                # Create payment entry
                payment_entry = self._create_payment_entry_for_invoice(
                    invoice=invoice,
                    payment_type="Receive",
                    mode_of_payment="SEPA Direct Debit",
                    reference_no=batch_doc.name,
                    reference_date=batch_doc.batch_date,
                )

                # Update batch invoice status. The batch is submitted and these
                # child fields are NOT allow_on_submit, so we persist them via
                # db_set (the sanctioned pattern for tracking-field writes on a
                # submitted document) instead of doc.save(), which would raise
                # UpdateAfterSubmitError after the Payment Entry is already created.
                difference = self._describe_amount_difference(
                    invoice_item, invoice.outstanding_amount, invoice.outstanding_amount
                )
                self._set_invoice_status_after_submit(
                    invoice_item,
                    "Successful",
                    "PDNG",
                    f"Payment entry {payment_entry.name} created" + (f". {difference}" if difference else ""),
                )
                if difference:
                    differences.append(difference)

                # Advance the mandate's sequence type FRST -> RCUR by marking this
                # invoice's Pending SEPA Mandate Usage row as Collected. Only the
                # SUCCESS branch does this: a returned/failed FRST collection must
                # stay FRST. A missing usage row is a normal no-op (not every
                # invoice is a SEPA collection).
                self._mark_mandate_usage_collected(invoice_item.invoice)

                success_count += 1
                if verdict == NOT_CHECKED:
                    not_checked.append(invoice_item.invoice)

            except NON_RESUMABLE_DB_ERRORS:
                # #4922: not a verdict on this row, and a deadlock undid the rows before it as well.
                raise
            except Exception as e:
                reraise_if_job_timeout(e)
                difference = invoice and self._describe_amount_difference(
                    invoice_item, invoice.outstanding_amount, 0
                )
                self._set_invoice_status_after_submit(
                    invoice_item,
                    "Failed",
                    "RJCT",
                    f"Error: {str(e)}" + (f" {difference}" if difference else ""),
                )
                if difference:
                    differences.append(difference)
                frappe.log_error(
                    title="SEPA Direct Debit Payment Error",
                    message=f"Error processing payment for invoice {invoice_item.invoice}: {str(e)}",
                )

        # Update batch status (persisted via db_set, see above).
        self._update_batch_status_after_processing(batch_doc, success_count + already_collected)

        # Log results. batch_log is not allow_on_submit either, so persist via db_set.
        BatchLoggingUtilities.add_to_document_batch_log(
            batch_doc,
            f"Processed {success_count} of {len(batch_doc.invoices)} invoices"
            + (f" ({already_collected} already collected, skipped)" if already_collected else "")
            + (f" ({left_out} not in the SEPA file, skipped)" if left_out else ""),
        )
        self._report_amount_differences(batch_doc, differences)
        self._report_file_check(batch_doc, file_notes, not_checked)
        batch_doc.db_set("batch_log", batch_doc.batch_log, update_modified=False)

        return success_count

    def _leave_unbooked(self, batch_name, row, verdict) -> list[str]:
        """What staff must read about a row that is not booked because of the file (#4900).

        A row that the file does not ask for is marked like one that the file left out, so its invoice can be
        collected in a new batch. A row that already had that mark was reported when the file was made.
        """
        if verdict == NOT_IN_FILE and row_left_out_of_file(row.status, row.result_code):
            return []
        note = why_not_booked(batch_name, row.invoice, verdict)
        if verdict == NOT_IN_FILE and not row_returned_by_bank(row.status, row.result_code):
            note += " " + _("Collect it in a new batch.")
            self._set_invoice_status_after_submit(row, "Failed", ROW_NOT_IN_FILE_CODE, note)
        return [note]

    @staticmethod
    def _report_file_check(batch_doc, notes, not_checked) -> None:
        """Tell the user now, and keep it in the batch log (#4900)."""
        if not_checked:
            notes = notes + [not_checked_message(batch_doc.name, not_checked)]
        if not notes:
            return
        for note in notes:
            BatchLoggingUtilities.add_to_document_batch_log(batch_doc, note)
        frappe.msgprint(
            "<br>".join(frappe.utils.escape_html(note) for note in notes),
            title=_("Compare with the SEPA file"),
            indicator="orange",
        )

    @staticmethod
    def _describe_amount_difference(row, outstanding, booked) -> str | None:
        """Say how the debited row amount differs from what the invoice still owed, or None (#4718).

        The file carries the amount frozen on the row; the Payment Entry takes the live outstanding.
        A payment, a cancelled payment or a credit note in between makes the two differ.
        """
        debited, outstanding, booked = flt(row.amount, 2), flt(outstanding, 2), flt(booked, 2)
        if debited == outstanding:
            return None
        return _(
            "Invoice {0}: the SEPA file collects {1}, but {2} was still owed and {3} was booked "
            "(difference {4}). Settle the difference by hand."
        ).format(
            row.invoice,
            f"{debited:.2f}",
            f"{outstanding:.2f}",
            f"{booked:.2f}",
            f"{abs(debited - booked):.2f}",
        )

    @staticmethod
    def _report_amount_differences(batch_doc, differences) -> None:
        """Tell the user now, and keep it in the batch log and the Error Log (#4718).

        The rows are booked, not refused: the bank has already debited, and an invoice left open
        would be debited again.
        """
        if not differences:
            return
        for difference in differences:
            BatchLoggingUtilities.add_to_document_batch_log(batch_doc, difference)
        frappe.log_error(
            title="SEPA Batch - Debited And Booked Amounts Differ",
            message=f"Batch {batch_doc.name}:\n" + "\n".join(differences),
        )
        frappe.msgprint(
            "<br>".join(frappe.utils.escape_html(difference) for difference in differences),
            title=_("Debited and booked amounts differ"),
            indicator="orange",
        )

    def record_collected_by_bank_reconciliation(self, row, payment_entry_name: str) -> None:
        """Record that bank reconciliation booked this row's Payment Entry (#2798).

        Same writes as the success branch of mark_batch_invoices_as_paid, so a later
        "Mark as Processed" skips the row (#2573) instead of re-booking an invoice that is
        already paid and flipping row and batch to Failed. db_set only, no commit: the
        caller's transaction owns atomicity with the Payment Entry.

        A row already Failed (e.g. a bank return code such as AC04) keeps its status, result
        code and message and its mandate usage stays as it was: reconciliation must not turn
        a returned collection into a collected one (maintainer ruling on #2798). The persisted
        status is read, not the in-memory one, which may predate the row's last write.
        """
        if frappe.db.get_value("Direct Debit Batch Invoice", row.name, "status") == "Failed":
            return
        self._set_invoice_status_after_submit(
            row, "Successful", "PDNG", f"Payment entry {payment_entry_name} created"
        )
        self._mark_mandate_usage_collected(row.invoice)

    def record_returned_collection(self, invoice_name: str, payment_entry_name: str, return_item) -> str:
        """Record that the bank RETURNED this invoice's booked collection (#4005).

        Called by the return flow after it cancelled the Payment Entry. The batch row goes
        Failed with ROW_RETURNED_CODE (the bank's reason code is kept in result_message), the
        invoice's Collected SEPA Mandate Usage goes Returned so the re-presentation stays
        FRST, and the batch status is recomputed from its rows. Same db_set-only, no-commit
        writes as the collected path: the caller's transaction owns atomicity with the
        cancellation. Only a Successful row is touched, so a repeat is a no-op.

        The batch status comes from `refresh_batch_status_from_rows`, which only refreshes a
        Submitted or Processed batch. So a Processed batch that loses its last collected row
        in this one step goes Failed; but a batch already Partially Processed is NOT refreshed,
        and with every row returned one by one it stays Partially Processed with no Successful
        row left. Consumers must read the rows (`row_returned_by_bank`), not the batch status.

        Returns RETURN_RECORDED, RETURN_NO_ROW (no Successful batch row: not a batch
        collection, or already recorded) or RETURN_RECORD_FAILED. A failure is rolled back to
        its own savepoint and logged, leaving the row Successful (the pre-#4005 state); the
        reversal that called this is already done and must not become an "error" result, but
        a repeat return cannot retry it (the Payment Entry is cancelled), so the caller tells
        staff.
        """
        savepoint = "sepa_return_record_row"
        frappe.db.savepoint(savepoint)
        try:
            row = self._successful_row_for_returned_payment(invoice_name, payment_entry_name)
            if not row:
                frappe.db.release_savepoint(savepoint)
                return RETURN_NO_ROW
            code = (return_item.get("return_code") or "").strip()
            reason = return_item.get("return_reason") or ""
            frappe.db.set_value(
                "Direct Debit Batch Invoice",
                row.name,
                {
                    "status": "Failed",
                    "result_code": ROW_RETURNED_CODE,
                    "result_message": f"Returned by bank ({code or 'no code'}): {reason}".strip(),
                },
                update_modified=False,
            )
            self._mark_mandate_usage_returned(invoice_name, code, reason)
            self.refresh_batch_status_from_rows(frappe.get_doc("Direct Debit Batch", row.parent))
            frappe.db.release_savepoint(savepoint)
            return RETURN_RECORDED
        except NON_RESUMABLE_DB_ERRORS:
            raise
        # Not silent: rolled back to the savepoint, logged to the Error Log, and reported to
        # the caller as RETURN_RECORD_FAILED so staff are told. The failed-write validator cannot
        # see that route (a string constant the caller compares, sepa_reconciliation sets
        # `row_update_failed`), hence the marker below.
        # failed-write-ok: reported-elsewhere
        except Exception:  # swallow-ok: logged + outcome returned to the caller
            rollback_to_savepoint(savepoint)
            frappe.log_error(
                title="SEPA Return Batch Row Update Failed",
                message=(
                    f"The return of invoice {invoice_name} (cancelled Payment Entry "
                    f"{payment_entry_name}) was reversed, but its batch row and mandate usage "
                    f"could not be marked returned.\n\n{frappe.get_traceback()}"
                ),
            )
            return RETURN_RECORD_FAILED

    @staticmethod
    def payment_entries_that_collected(row) -> tuple[list[str], bool]:
        """The submitted Payment Entries that booked this batch row, and whether that is certain (#4741).

        `row` has invoice, parent, amount and status. Mark-paid stamps the batch in `reference_no`, SEPA
        reconciliation in `custom_sepa_batch`. The bank matcher stamps neither: it writes the bank's own
        reference and "SEPA Direct Debit", and it writes the same for a member's own transfer. Such an entry
        is this row's only when the row is collected, the amount is the row's, and nothing else fits. When
        an entry that names this batch was cancelled, the row's own entry is known and it is not this one.
        "Unreconcile Payment" takes the invoice off an entry; that entry still names the batch.
        """
        entries = frappe.db.sql(
            """
            SELECT pe.name, pe.docstatus, pe.reference_no, pe.custom_sepa_batch, pe.mode_of_payment,
                SUM(per.allocated_amount) AS allocated
            FROM `tabPayment Entry` pe
            JOIN `tabPayment Entry Reference` per ON per.parent = pe.name
            WHERE per.reference_doctype = 'Sales Invoice'
              AND per.reference_name = %s
              AND pe.docstatus IN (1, 2)
              AND pe.payment_type = 'Receive'
            GROUP BY pe.name, pe.docstatus, pe.reference_no, pe.custom_sepa_batch, pe.mode_of_payment
            """,
            (row.invoice,),
            as_dict=True,
        )
        all_named = [e for e in entries if row.parent in (e.reference_no, e.custom_sepa_batch)]
        named = [e.name for e in all_named if e.docstatus == 1]
        if named:
            return named, True
        loose = BatchProcessingService._entries_taken_off_an_invoice(row)
        loose_submitted = [e.name for e in loose if e.docstatus == 1]
        if row.status not in COLLECTED_ROW_STATUSES:
            return loose_submitted, not loose_submitted

        unnamed = [
            e
            for e in entries
            if e.docstatus == 1
            and e.mode_of_payment == "SEPA Direct Debit"
            and not e.custom_sepa_batch
            and not (e.reference_no and frappe.db.exists("Direct Debit Batch", e.reference_no))
        ]
        if not unnamed:
            return loose_submitted, not loose_submitted
        fitting = [e.name for e in unnamed if flt(e.allocated, 2) == flt(row.amount, 2)]
        in_another_batch = frappe.db.exists(
            "Direct Debit Batch Invoice",
            {
                "invoice": row.invoice,
                "parent": ["!=", row.parent],
                "status": ["in", COLLECTED_ROW_STATUSES],
            },
        )
        if len(fitting) == 1 and not in_another_batch and not all_named and not loose:
            return fitting, True
        return loose_submitted + [e.name for e in unnamed], False

    @staticmethod
    def row_is_booked_in_full(row) -> bool:
        """True when this row's own Payment Entries put at least the row's amount on its invoice (#4741).

        Mark-paid books what is owed at that moment. After a part payment that is less than the bank was
        asked for, so the outstanding amount does not count the whole debit.
        """
        entries, certain = BatchProcessingService.payment_entries_that_collected(row)
        if not (entries and certain):
            return False
        booked = frappe.db.sql(
            """
            SELECT SUM(allocated_amount)
            FROM `tabPayment Entry Reference`
            WHERE parent IN %s AND reference_doctype = 'Sales Invoice' AND reference_name = %s
            """,
            (tuple(entries), row.invoice),
        )[0][0]
        return flt(booked, 2) >= flt(row.amount, 2)

    @staticmethod
    def _entries_taken_off_an_invoice(row) -> list:
        """This customer's Payment Entries that name the row's batch, but no invoice of that batch."""
        return frappe.db.sql(
            """
            SELECT pe.name, pe.docstatus
            FROM `tabPayment Entry` pe
            WHERE pe.party_type = 'Customer'
              AND pe.party = (SELECT customer FROM `tabSales Invoice` WHERE name = %(invoice)s)
              AND %(batch)s IN (pe.reference_no, pe.custom_sepa_batch)
              AND pe.docstatus IN (1, 2)
              AND pe.payment_type = 'Receive'
              AND NOT EXISTS (
                SELECT 1
                FROM `tabPayment Entry Reference` per
                JOIN `tabDirect Debit Batch Invoice` ddi ON ddi.invoice = per.reference_name
                WHERE per.parent = pe.name
                  AND per.reference_doctype = 'Sales Invoice'
                  AND ddi.parent = %(batch)s
              )
            """,
            {"invoice": row.invoice, "batch": row.parent},
            as_dict=True,
        )

    def _successful_row_for_returned_payment(self, invoice_name: str, payment_entry_name: str):
        """The Successful batch row the cancelled Payment Entry collected, else the newest one.

        Mark-paid stamps the batch name in `reference_no`, bank reconciliation in
        `custom_sepa_batch`; an invoice re-presented after an earlier return has several rows,
        and only the one this Payment Entry belongs to is the returned one.
        """
        pe = frappe.db.get_value(
            "Payment Entry", payment_entry_name, ["reference_no", "custom_sepa_batch"], as_dict=True
        )
        filters = {"invoice": invoice_name, "status": "Successful", "docstatus": ["!=", 2]}
        for batch in (pe and (pe.custom_sepa_batch, pe.reference_no)) or ():
            if batch and frappe.db.exists("Direct Debit Batch", batch):
                row = frappe.db.get_value(
                    "Direct Debit Batch Invoice",
                    {**filters, "parent": batch},
                    ["name", "parent"],
                    as_dict=True,
                )
                if row:
                    return row
        return frappe.db.get_value(
            "Direct Debit Batch Invoice", filters, ["name", "parent"], as_dict=True, order_by="creation desc"
        )

    def _mark_mandate_usage_returned(self, invoice_name: str, code: str, reason: str) -> None:
        """Collected -> Returned on the invoice's usage row, so the mandate's next collection is
        FRST again (`get_mandate_sequence_type` keys on a Collected row). Newest Collected row
        first: an invoice retried after an earlier return has several."""
        usage_name = frappe.db.get_value(
            "SEPA Mandate Usage",
            {"reference_doctype": "Sales Invoice", "reference_name": invoice_name, "status": "Collected"},
            "name",
            order_by="creation desc",
        )
        if usage_name:
            frappe.get_doc("SEPA Mandate Usage", usage_name).mark_as_returned(f"{code}: {reason}".strip(": "))

    def refresh_batch_status_from_rows(self, batch_doc) -> None:
        """Recompute the batch status from its rows' persisted state (#2798).

        Only a Submitted or Processed batch is refreshed: any other status (Rolled Back,
        Partially Failed, ...) records a decision this recompute must not overwrite.
        """
        persisted = frappe.db.get_value(
            "Direct Debit Batch", batch_doc.name, ["status", "submitted_on"], as_dict=True
        )
        if not batch_is_submitted(persisted):
            return
        collected = frappe.db.count(
            "Direct Debit Batch Invoice", {"parent": batch_doc.name, "status": "Successful"}
        )
        self._update_batch_status_after_processing(batch_doc, collected)

    def calculate_batch_totals_optimized(self, batch_doc) -> None:
        """
        Calculate batch totals with SQL optimization for large batches.

        Args:
            batch_doc: Direct Debit Batch document to calculate totals for
        """
        try:
            # Try SQL aggregation first for performance (handles large batches efficiently)
            result = frappe.db.sql(
                """
                SELECT COUNT(*) as entry_count,
                       COALESCE(SUM(amount), 0) as total_amount
                FROM `tabDirect Debit Batch Invoice`
                WHERE parent = %s
            """,
                (batch_doc.name,),
                as_dict=True,
            )

            if result and len(result) > 0:
                batch_doc.entry_count = result[0].entry_count
                batch_doc.total_amount = result[0].total_amount

                # Log successful calculation for audit
                BatchLoggingUtilities.log_batch_operation(
                    batch_doc.name,
                    "Calculate Totals (SQL)",
                    {
                        "entry_count": batch_doc.entry_count,
                        "total_amount": batch_doc.total_amount,
                        "method": "SQL optimization",
                    },
                )
            else:
                # Fallback to Python calculation
                self._calculate_totals_python_fallback(batch_doc)

        except NON_RESUMABLE_DB_ERRORS:
            # #4699: a 1213/1205 is not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as e:
            # Fallback to Python calculation if SQL fails
            frappe.logger().warning(
                f"SQL aggregation failed for batch {batch_doc.name}, using Python fallback: {str(e)}"
            )
            self._calculate_totals_python_fallback(batch_doc)

    def validate_batch_invoices_optimized(self, batch_doc) -> Dict[str, Any]:
        """
        Validate all invoices in batch for direct debit eligibility using performance optimization.

        Args:
            batch_doc: Direct Debit Batch document

        Returns:
            Dictionary with validation results

        Raises:
            frappe.ValidationError: If validation fails critically
        """
        if not batch_doc.invoices:
            frappe.throw(_("No invoices added to batch"))

        # Use performance optimizer for bulk validation
        try:
            from verenigingen.verenigingen_payments.utils.batch_performance_optimizer import (
                get_batch_performance_optimizer,
            )

            performance_optimizer = get_batch_performance_optimizer()
            invoice_names = [invoice.invoice for invoice in batch_doc.invoices]

            # Get invoice details in bulk to avoid N+1 queries
            invoice_details = performance_optimizer.get_invoices_with_details_bulk(invoice_names)

            validation_errors = []
            # Parallel to validation_errors (same length, same order): which
            # invoice each error line belongs to. One invoice can fail more
            # than one check (e.g. missing AND zero-amount), and
            # validation_errors is a list of ERROR LINES, not of invoices --
            # #1455 review: counting len(errors) reported a single doubly-
            # invalid invoice as "2 invalid invoice(s)". This is what lets the
            # count below be over DISTINCT invoices instead.
            error_invoice_names = []
            valid_count = 0

            for invoice_item in batch_doc.invoices:
                invoice_name = invoice_item.invoice
                invoice_data = invoice_details.get(invoice_name)

                if not invoice_data:
                    validation_errors.append(f"Invoice {invoice_name} not found")
                    error_invoice_names.append(invoice_name)
                    continue

                # Validate individual invoice
                validation_result = InvoiceManagementUtilities.validate_invoice_for_sepa(invoice_data)

                if not validation_result["is_valid"]:
                    for error in validation_result["errors"]:
                        validation_errors.append(f"Invoice {invoice_name}: {error}")
                        error_invoice_names.append(invoice_name)
                elif self.row_exceeds_remainder(batch_doc, invoice_item, invoice_data):
                    validation_errors.append(
                        f"Invoice {invoice_name}: the row collects {flt(invoice_item.amount):.2f}, but only "
                        f"{flt(invoice_data['outstanding_amount']):.2f} is still owed. "
                        + (
                            "Generate the file from the batch itself: it leaves this row out"
                            if self.is_stored_as_submitted(batch_doc)
                            else "Change the amount of the row"
                        )
                    )
                    error_invoice_names.append(invoice_name)
                else:
                    valid_count += 1

            # Check for validation errors
            if validation_errors:
                error_summary = f"Found {len(validation_errors)} validation errors in batch"
                BatchLoggingUtilities.add_to_document_batch_log(batch_doc, error_summary)

                # #774: this ran on the SAME automated create_dues_collection_batch
                # path the rest of #774 fixes -- DirectDebitBatch.validate() (the
                # standard Frappe validate hook, unconditional on every .save())
                # calls validate_invoices() -> validate_batch_invoices_optimized()
                # with no _automated_processing gate. `error_summary` above was
                # already visible (batch_log), but WHICH invoice and WHY was not:
                # frappe.logger().warning() is dropped the same way every other
                # skip in this issue was. Write the same capped detail to
                # batch_log instead, so opening the batch shows both the count
                # and the specific reasons.
                capped_errors = validation_errors[:10]  # Same cap as `errors` below
                for error in capped_errors:
                    BatchLoggingUtilities.add_to_document_batch_log(batch_doc, f"Validation: {error}")

                # Distinct invoices over the FULL error set (not the capped
                # detail): the count must not grow just because one invoice
                # failed more than one check. "Shown" is over the SAME capped
                # slice as capped_errors, so a caller can tell "N invalid" from
                # "only M of them are named below" and report the gap.
                invalid_invoice_names = list(dict.fromkeys(error_invoice_names))
                invalid_invoice_count = len(invalid_invoice_names)
                shown_invoice_names = dict.fromkeys(error_invoice_names[:10])
                omitted_invoice_count = invalid_invoice_count - len(shown_invoice_names)

                if valid_count == 0:
                    # #1455: name every invoice and reason here too, not just the
                    # aggregate count -- this throw fires before DirectDebitBatch.
                    # validate_invoices() ever sees the result, so its own,
                    # equally-detailed message for the mixed case never applies here.
                    detail = "; ".join(capped_errors)
                    if omitted_invoice_count > 0:
                        detail += _(" (and {0} more invalid invoice(s) not shown)").format(
                            omitted_invoice_count
                        )
                    frappe.throw(
                        _("No valid invoices found in batch ({0} invalid): {1}").format(
                            invalid_invoice_count, detail
                        )
                    )

            else:
                invalid_invoice_count = 0
                omitted_invoice_count = 0
                capped_errors = []

            return {
                "is_valid": len(validation_errors) == 0,
                "total_invoices": len(batch_doc.invoices),
                "valid_invoices": valid_count,
                "invalid_invoice_count": invalid_invoice_count,
                "omitted_invoice_count": omitted_invoice_count,
                "errors": capped_errors,  # Limit error details
                "has_warnings": len(validation_errors) > 0,
            }

        except frappe.ValidationError:
            # Intentional validation throws (e.g. "No valid invoices found in
            # batch") must propagate unchanged — wrapping them in the generic
            # F3001 ("Negative batch total amount calculated") handler below
            # masked the real cause and produced misleading error messages.
            raise
        except Exception as e:
            from verenigingen.verenigingen_payments.utils.financial_error_handler import (
                handle_data_integrity_error,
            )

            handle_data_integrity_error(
                "F3001",
                {
                    "stage": "batch invoice validation",
                    "batch_name": batch_doc.name,
                    "error": str(e),
                },
            )
            raise

    @staticmethod
    def is_stored_as_submitted(batch_doc) -> bool:
        """During a submit the document already says docstatus 1, while its rows can still be corrected."""
        return bool(batch_doc.name) and bool(
            frappe.db.exists("Direct Debit Batch", {"name": batch_doc.name, "docstatus": 1})
        )

    @staticmethod
    def row_in_existing_file(batch_doc, row) -> bool:
        """True for a row that the batch's own SEPA file already asks the bank for."""
        return bool(getattr(batch_doc, "sepa_file_generated", 0)) and not row_left_out_of_file(
            row.status, row.result_code
        )

    @staticmethod
    def row_exceeds_remainder(batch_doc, row, invoice_data) -> bool:
        """True for a row that would debit an invoice for more than is still owed (#4741).

        The row keeps the amount of the day it was made, so a payment that came in while the batch was a
        draft would be debited again. A row in an existing file is not judged: that file may already be at
        the bank, and the difference is reported when the batch is marked as paid (#4718). A row that file
        left out is judged like a new one, because the bank was never asked for it.
        """
        in_existing_file = BatchProcessingService.row_in_existing_file(batch_doc, row)
        return not in_existing_file and flt(row.amount, 2) > flt(invoice_data["outstanding_amount"], 2)

    @staticmethod
    def lock_for_bank_reconciliation(batch_name: str) -> bool:
        """Lock the invoices of the batch until the end of the transaction. False: do not book now.

        Staff and the daily job can match two deposits with one batch at the same moment (#4922). The second
        one waits here. Afterwards its ordinary reads can still show the invoices as they were before (MariaDB
        10.6), so what it sees is compared with what is stored: a locking read always gives the latter.
        """
        invoices = """SELECT invoice.name, invoice.outstanding_amount FROM `tabSales Invoice` invoice
            JOIN `tabDirect Debit Batch Invoice` line ON line.invoice = invoice.name
            WHERE line.parent = %s ORDER BY invoice.name, line.name"""
        seen = frappe.db.sql(invoices, batch_name)
        return frappe.db.sql(f"{invoices} FOR UPDATE", batch_name) == seen

    def _create_payment_entry_for_invoice(
        self, invoice, payment_type: str, mode_of_payment: str, reference_no: str, reference_date
    ) -> "PaymentEntry":
        """
        Create payment entry for an invoice with proper permissions.

        Args:
            invoice: Sales Invoice document
            payment_type: Type of payment (Receive/Pay)
            mode_of_payment: Payment method
            reference_no: Reference number for payment
            reference_date: Date of payment reference

        Returns:
            PaymentEntry document

        Raises:
            frappe.PermissionError: If user lacks payment entry permissions
            frappe.ValidationError: If amount is invalid
            Exception: For other payment creation errors
        """
        from decimal import Decimal

        from verenigingen.verenigingen_payments.services.payment import payment_entry_service

        # Use consolidated payment entry creation service
        return payment_entry_service.create_payment_entry_from_invoice(
            invoice_name=invoice.name,
            amount=Decimal(str(invoice.outstanding_amount)),
            posting_date=reference_date,
            reference_no=reference_no,
            reference_date=reference_date,
            mode_of_payment=mode_of_payment,
            payment_type=payment_type,
        )

    def _set_invoice_status_after_submit(
        self, invoice_item, status: str, result_code: str, result_message: str
    ) -> None:
        """
        Persist a batch invoice child row's status fields on a SUBMITTED batch.

        These child fields are not allow_on_submit, so they are written via
        db_set(update_modified=False) rather than parent.save() (which would
        raise UpdateAfterSubmitError). No commit is issued — the writes stay
        inside the request transaction so they remain atomic with the Payment
        Entries created in the same call.
        """
        invoice_item.db_set("status", status, update_modified=False)
        invoice_item.db_set("result_code", result_code, update_modified=False)
        invoice_item.db_set("result_message", result_message, update_modified=False)

    def _mark_mandate_usage_collected(self, invoice_name: str) -> None:
        """Mark the SEPA Mandate Usage row for a successfully-collected invoice
        as Collected, advancing the mandate's next sequence type to RCUR.

        The usage row (a child of SEPA Mandate) links to the invoice via
        reference_name. We only touch a row still in "Pending" state. The write
        uses db_set (no save(), no commit) so it stays inside the request
        transaction, atomic with the Payment Entry and status writes above —
        consistent with the surrounding post-submit tracking writes.

        A missing usage row is a normal no-op: not every collected invoice is a
        SEPA direct debit, and historical invoices may predate usage tracking.

        This is best-effort: it runs after the Payment Entry is created and the
        invoice is marked Successful, so a propagated error would hit the caller's
        failure branch and wrongly reclassify an already-paid collection as Failed
        (a double-debit hazard). A failure here is logged and swallowed; the worst
        case is the next collection staying FRST. Except a lock error or a job
        timeout (#4922): a deadlock has undone the Payment Entry too, so both callers
        let these through and book nothing.
        """
        from frappe.utils import today

        try:
            # order_by creation so the oldest Pending row is advanced first when an
            # invoice has been retried (deterministic, not arbitrary).
            usage_name = frappe.db.get_value(
                "SEPA Mandate Usage",
                {"reference_name": invoice_name, "status": "Pending"},
                "name",
                order_by="creation asc",
            )
            if not usage_name:
                return

            frappe.db.set_value(
                "SEPA Mandate Usage",
                usage_name,
                {"status": "Collected", "processing_date": today()},
                update_modified=False,
            )
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            frappe.log_error(
                title="SEPA Mandate Usage Update Error",
                message=f"Failed to mark SEPA Mandate Usage collected for invoice {invoice_name}",
            )

    def _update_batch_status_after_processing(self, batch_doc, success_count: int) -> None:
        """Update batch status based on processing results.

        Persisted via db_set: the batch is submitted and the parent status write
        must not go through save() (UpdateAfterSubmitError on the non-allow_on_submit
        child rows / batch_log). No commit — stays within the request transaction.
        """
        total_invoices = len(batch_doc.invoices)

        if success_count == total_invoices:
            new_status = "Processed"
        elif success_count > 0:
            new_status = "Partially Processed"
        else:
            new_status = "Failed"

        batch_doc.db_set("status", new_status, update_modified=False)

    def _calculate_totals_python_fallback(self, batch_doc) -> None:
        """Fallback Python calculation when SQL fails"""
        totals = CalculationUtilities.calculate_document_totals_python(batch_doc.invoices)
        batch_doc.entry_count = totals["entry_count"]
        batch_doc.total_amount = totals["total_amount"]

        # Log fallback usage
        BatchLoggingUtilities.log_batch_operation(
            batch_doc.name,
            "Calculate Totals (Python Fallback)",
            {
                "entry_count": batch_doc.entry_count,
                "total_amount": batch_doc.total_amount,
                "method": "Python fallback",
            },
        )


# Singleton instance for global use
batch_processing_service = BatchProcessingService()
