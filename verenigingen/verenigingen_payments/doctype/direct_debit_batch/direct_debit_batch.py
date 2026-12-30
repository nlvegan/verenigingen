"""
Direct Debit Batch DocType Implementation

This module implements the Direct Debit Batch DocType for SEPA-compliant
direct debit processing in the Verenigingen association management system.
It handles the complete lifecycle of direct debit batch processing including
validation, SEPA XML generation, and bank submission.

Key Features:
    - SEPA Direct Debit Core Scheme compliance
    - Comprehensive invoice validation and processing
    - SEPA XML file generation with proper formatting
    - Mandate usage tracking and sequence type management
    - Batch totals calculation and validation
    - Error handling and transaction safety

Business Process:
    1. Batch Creation: Aggregate unpaid invoices into processing batches
    2. Validation: Comprehensive validation of invoices, mandates, and bank details
    3. SEPA Generation: Create SEPA-compliant XML files for bank submission
    4. Processing: Track submission status and bank responses
    5. Reconciliation: Match bank confirmations with batch entries

Compliance Features:
    - SEPA Direct Debit Core Scheme (SDD Core) compliance
    - Dutch banking standards (IBAN validation, mandate management)
    - SEPA XML format validation (pain.008.001.08)
    - Mandate sequence type management (FRST, RCUR, OOFF, FNAL)
    - Creditor identifier validation and management

Security Model:
    - Comprehensive validation of financial data
    - Mandate authorization verification
    - IBAN format validation and verification
    - Audit logging for all batch operations
    - Transaction safety with rollback capabilities

Integration Points:
    - Sales Invoice system for payment processing
    - SEPA Mandate Management for authorization
    - Bank account and customer information systems
    - Financial reporting and reconciliation systems
    - eBoekhouden integration for accounting

Technical Implementation:
    - XML generation with proper namespaces and validation
    - Temporary file management for SEPA file creation
    - Error handling with detailed validation messages
    - Performance optimization for large batch processing

Author: Verenigingen Development Team
License: MIT
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, now_datetime

from verenigingen.utils.constants import is_terminated_member_status
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    can_clear_security_level,
    critical_api,
    high_security_api,
    utility_api,
)
from verenigingen.utils.status_transition_guard import AUTOMATED_BATCH_PROCESSING, in_server_context
from verenigingen.utils.validation.iban_validator import normalize_iban
from verenigingen.verenigingen_payments.services.batch_processing_service import batch_processing_service
from verenigingen.verenigingen_payments.services.sepa_xml_generation_service import sepa_xml_service
from verenigingen.verenigingen_payments.utils import mandate_candidates, sepa_batch_file
from verenigingen.verenigingen_payments.utils.financial_error_handler import handle_data_integrity_error
from verenigingen.verenigingen_payments.utils.sepa_constants import row_left_out_of_file
from verenigingen.verenigingen_payments.utils.sepa_utilities import (
    BatchLoggingUtilities,
    CalculationUtilities,
    FileManagementUtilities,
    SEPAXMLValidator,
)


class DirectDebitBatch(Document):
    def validate(self):
        """Validation logic - runs on save"""
        self.refuse_a_changed_file_record()
        self.refuse_a_changed_status()
        sepa_batch_file.refuse_changes_to_the_file(self.get_doc_before_save(), self)
        # All document-modifying logic runs here during save
        with sepa_batch_file.advice_for_a_draft_with_a_file(self):
            self.validate_no_terminated_members()  # first: it names the real reason (#4648)
            self.validate_no_duplicate_invoices()
            self.validate_invoices_not_in_another_open_batch()
            self.validate_invoices()
            self.validate_row_mandates_belong_to_row_members()
            self.validate_row_mandates_are_for_the_invoice()
            self.validate_sequence_types()
        self.calculate_totals()

    def _validate_links(self):
        """Frappe refuses a cancelled invoice here, before `validate`."""
        with sepa_batch_file.advice_for_a_draft_with_a_file(self):
            super()._validate_links()

    def refuse_a_changed_file_record(self):
        """Only making the file records that a batch has a file: `sepa_file_generated`, `sepa_file` and
        `sepa_message_id`. That code writes them with `db_set`, so a save never changes them.
        """
        before_save = self.get_doc_before_save()
        if self._file_record(self) == self._file_record(before_save or {}):
            return
        if before_save and before_save.sepa_file_generated:
            frappe.throw(_("This batch already has a SEPA file. That cannot be changed. Reload the page."))
        if before_save and before_save.docstatus == 1:
            frappe.throw(_("This batch has no SEPA file yet. A treasurer makes the file."))
        frappe.throw(_("This batch has no SEPA file yet. Submit the batch; a treasurer then makes the file."))

    def refuse_a_changed_status(self):
        before_save = self.get_doc_before_save()
        sepa_batch_file.refuse_unknown_statuses(before_save, self)
        sepa_batch_file.refuse_a_status_that_frees_the_invoices(before_save, self)

    @staticmethod
    def _file_record(batch):
        return (
            cint(batch.get("sepa_file_generated")),
            batch.get("sepa_file") or "",
            batch.get("sepa_message_id") or "",
        )

    def _row_counts(self, row):
        """False for a row that the file of this batch left out.

        The bank is not asked for it, and it cannot be changed or removed either (#4918). So it does not
        stop the batch, and it is not in the total that a deposit is compared with.
        """
        return not (self.sepa_file_generated and row_left_out_of_file(row.status, row.result_code))

    def _rows_that_count(self):
        return [row for row in self.invoices or [] if self._row_counts(row)]

    def validate_no_terminated_members(self):
        """Refuse a row whose member has quit, died or been banned (#4648, R7-F4).

        Every loader leaves such a member out, but a draft saved BEFORE the termination, a hand-typed row
        and ``create_sepa_batch_validated`` bypass the loaders. The member is resolved from the row AND from
        the invoice's own dues schedule (the row's member field can be typed over the invoice's).

        ``validate`` runs for a new batch, a draft save and the submit transition, and NOT for an update after
        submit, so a batch already with the bank keeps saving (processing, reconciliation) when a member in it
        quits later.
        """
        for row in self._rows_that_count():
            members = self.members_of_row_4648(row)
            statuses = {
                m.name: m.status
                for m in frappe.get_all(
                    "Member", filters={"name": ["in", members]}, fields=["name", "status"]
                )
            }
            for member, status in statuses.items():
                if is_terminated_member_status(status):
                    frappe.throw(
                        _(
                            "Row {0} (invoice {1}): {2} is terminated ({3}); remove the row from the batch"
                        ).format(row.idx, row.invoice, member, status)
                    )

    @staticmethod
    def members_of_row_4648(row):
        members = {row.member} if row.member else set()
        schedule = row.invoice and frappe.db.get_value(
            "Sales Invoice", row.invoice, "membership_dues_schedule_display"
        )
        owner = schedule and frappe.db.get_value("Membership Dues Schedule", schedule, "member")
        if owner:
            members.add(owner)
        return list(members) or [""]

    def validate_no_duplicate_invoices(self):
        """Reject a batch that lists the same Sales Invoice more than once (#606).

        Each child row becomes one transaction in the SEPA XML, so two rows for
        one invoice are two debits of one member's account for one debt. Nothing
        upstream deduplicates:

        - `batch_processing_service.validate_batch_invoices_optimized` validates
          each row's Sales Invoice in isolation and never compares the rows to
          each other (measured -- it reports a duplicated invoice as two valid
          rows);
        - `batch_performance_optimizer.process_batch_invoices_optimized` iterates
          its `invoice_names` argument as a list;
        - `dd_batch_optimizer`'s `processed_invoices` set removes invoices already
          claimed by an EARLIER batching strategy, never duplicates within one
          group.

        Every batch pipeline ends at this document's `save()`/`insert()` -- 14
        persistence statements across 8 production files, and no production code
        INSERTS a `Direct Debit Batch Invoice` row without going through its
        parent. It says inserts, not writes, deliberately: `dd_batch_api.
        apply_conflict_resolutions` loads existing child rows standalone and
        `save()`s and `delete_doc()`s them (see the consolidation note below), so
        those mutations never re-enter this check.
        So one check here covers the class rather than one dedup per producer, and
        it fails the batch loudly instead of quietly collecting twice.

        WHY IT THROWS EVEN UNDER THE automated_batch_processing CONTEXT, and the cost. The
        sequence-type criticals below are recorded on the document and acted on by
        `sepa_batch_notifications.handle_automated_batch_validation`, which flips
        the batch to status "Failed" and notifies. `dd_batch_optimizer.
        create_dd_batch_document` never calls it -- it inserts and never reads
        `validation_status` -- but its scheduler caller `dd_batch_scheduler` DOES,
        for every batch name `create_optimal_batches` returns. So the recorded
        route is not unreachable, and throwing has a real price on that pipeline:
        `create_optimal_batches` wraps the whole group loop in `except Exception`,
        so a duplicate in group 3 stops groups 4+ being built. It USED TO also
        report `batches_created: 0` while groups 1-2 sat inserted and committed,
        and `dd_batch_scheduler` USED TO read that as "No batches created - no
        eligible invoices" through `frappe.logger().info` -- a rotating file at
        level ERROR that reaches nobody -- so a lost month looked like a quiet
        no-op, and the retry is not the next day but the next configured creation
        day (`batch_creation_days`, default `"1"`). #627 fixed that half: the
        failure now names the batches it already committed, lands in the Error Log
        with its traceback and raises a system notification.
        The tradeoff is still taken deliberately: a lost optimization run is
        recoverable and re-runnable by hand, whereas a batch that persists with a
        duplicate can be submitted by a path that never reads `validation_status`
        -- and that money does not come back. #627 also removed the reachable
        PRODUCER: the same unbounded SEPA Mandate join sat in all THREE invoice
        queries that feed this document (the daily optimizer, the monthly service and
        `dd_batch_api.get_eligible_invoices`), and each now refuses a duplicated
        invoice rather than passing it on. So reaching this throw takes a route none
        of them has. (#662 was about a DIFFERENT unbounded join in that third query --
        `mem.customer`, which is not unique; it explicitly cleared the mandate join,
        which #627 disproved. Closed the same way #616 bounds the identical join in
        the daily optimizer: through the invoice's OWN dues schedule
        (`mds.member`, joined on its primary key), not through `Sales
        Invoice.member` -- that field is a `fetch_from: customer.member` column
        Frappe silently overwrites on every save, so binding to it would have
        attributed a shared Customer's invoice to whichever ONE member the
        Customer record names, not to the member it was actually raised for. The
        row guard remains what it is for the other two queries: the backstop for
        two Active mandates on the one member the schedule resolves to.)

        SCOPE. This is a WITHIN-batch check. Two batches each listing the invoice
        once are still two debits, and the guard cannot see that;
        `sepa_batch_ui`/`_secure` check it per invoice ("already in batch X") and
        `dd_batch_optimizer` excludes already-batched invoices in SQL evaluated
        once per run, before any batch in that run exists.

        It also cannot see a duplicate that has been MERGED rather than removed --
        one row carrying the sum of two -- because there genuinely is one row per
        invoice afterwards. That shape was reachable through
        `dd_batch_api.apply_conflict_resolutions`' `consolidate_entries`, which
        grouped rows by `mandate_reference` and summed the group; it now keys on
        the invoice and removes duplicate rows without summing (#613), so the only
        producer of it is gone. The blind spot itself remains: any future code that
        collapses two rows into one carrying their sum would pass this check.
        """
        rows_by_invoice = {}
        for position, row in enumerate(self.invoices or [], start=1):
            if row.invoice:
                rows_by_invoice.setdefault(row.invoice, []).append(position)

        duplicates = {inv: rows for inv, rows in rows_by_invoice.items() if len(rows) > 1}
        if not duplicates:
            return

        # Name the invoice AND the row numbers: an operator has to find the rows
        # to delete, and a batch can be hundreds of lines long.
        listed = "; ".join(
            "{0} (rows {1})".format(invoice, ", ".join(str(r) for r in rows))
            for invoice, rows in sorted(duplicates.items())
        )
        frappe.throw(
            _(
                "This batch lists the same invoice more than once, which would "
                "debit the member more than once for one debt: {0}. Remove the "
                "duplicate rows."
            ).format(listed)
        )

    def validate_invoices_not_in_another_open_batch(self):
        """An invoice is in at most ONE open batch (#1222): two batches holding one invoice
        are two debits of the member for one debt, and `validate_no_duplicate_invoices`
        above cannot see that.

        Checked on insert, on submit (the step that writes the SEPA file) and for rows a
        save ADDS or re-points. A save that adds nothing (reject, annotate, edit a date) is
        not re-checked, so the remedy path for a batch that already shares an invoice stays
        open; it is only refused at submit. A row written DIRECTLY (REST on the child
        doctype) never reaches this method; `DirectDebitBatchInvoice.validate` refuses that.

        The check is check-then-write, so two concurrent saves would both pass it: each
        one's read cannot see the other's uncommitted rows. Hence three steps:

        1. A plain read. A holder that is already committed refuses right here, without
           taking any lock. This matters for lock order: reconciliation locks a batch and
           then (through the Payment Entry) its invoices, the reverse of step 2. Someone
           adding an already-batched invoice to another batch while that batch is being
           reconciled would otherwise deadlock with it (measured, 1213, the reconciliation
           as victim); with this step they are refused before any lock is taken. The
           reconciliation can still deadlock with a save when the holder committed AFTER
           this transaction's snapshot: step 1 cannot see it, and step 3 then waits on
           rows the reconciliation holds (shown with two connections in review).
        2. Lock the invoices (SELECT ... FOR UPDATE on the Sales Invoice rows, sorted by
           name so two batches sharing several invoices lock in one order). A competitor
           now waits instead of both taking compatible gap locks and one dying as a
           deadlock victim.
        3. Read again with LOCK IN SHARE MODE, which sees the latest COMMITTED rows rather
           than this transaction's older snapshot. The lookup is by the indexed
           `Direct Debit Batch Invoice.invoice` (child JSON `search_index`); without an
           index InnoDB would lock every row of the table.

        A unique key cannot express this: "open" depends on the parent batch's status.
        Step 1 reads this transaction's snapshot, so a holder released since the snapshot
        refuses spuriously; that fails closed and a retry succeeds.

        A row that no longer asks the bank for anything does not count in either read (#4741), as
        when the file is made: see `get_batches_asking_for`.
        """
        from verenigingen.verenigingen_payments.api.sepa_batch_ui import get_batches_asking_for

        invoices = self._invoices_to_check_against_other_batches()
        if not invoices:
            return
        holders = get_batches_asking_for(invoices, exclude_batch=self.name)
        if not holders:
            frappe.db.sql(
                "SELECT name FROM `tabSales Invoice` WHERE name IN %(invoices)s ORDER BY name FOR UPDATE",
                {"invoices": tuple(invoices)},
            )
            holders = get_batches_asking_for(invoices, exclude_batch=self.name, for_share=True)
        if holders:
            self._refuse_invoices_held_elsewhere(holders)

    @staticmethod
    def _refuse_invoices_held_elsewhere(holders):
        from verenigingen.verenigingen_payments.utils.collection_rows import InvoiceInAnotherOpenBatch

        pairs = sorted((holder.invoice, holder.parent) for holder in holders)
        listed = "; ".join("{0} (in {1})".format(invoice, batch) for invoice, batch in pairs)
        try:
            frappe.throw(
                _(
                    "These invoices are already in another open Direct Debit Batch, so adding them here "
                    "would debit the member twice for one debt: {0}. Remove them from this batch."
                ).format(listed),
                InvoiceInAnotherOpenBatch,
            )
        except InvoiceInAnotherOpenBatch as refusal:
            refusal.holders = pairs
            raise

    def _invoices_to_check_against_other_batches(self):
        """Every row's invoice on insert and on submit; otherwise only rows the save adds
        or re-points at another invoice."""
        rows = [row for row in self._rows_that_count() if row.invoice]
        before_save = self.get_doc_before_save()
        if self.is_new() or self.docstatus != 0 or not before_save:
            return sorted({row.invoice for row in rows})
        saved = {row.name: row.invoice for row in before_save.invoices or []}
        return sorted({row.invoice for row in rows if saved.get(row.name) != row.invoice})

    def validate_invoices(self):
        """Validate that ALL invoices are valid for direct debit (#1455).

        Maintainer ruling (Option A, recorded on #1455): a batch is refused at
        save if ANY invoice fails SEPA validation, not just when every invoice
        does. Before this, a batch with e.g. 49 valid EUR invoices and 1
        invalid (non-EUR, blank currency, zero outstanding, ...) one passed
        this guard because `validate_batch_invoices_optimized` only threw when
        `valid_invoices == 0` -- the invalid row then stayed in
        `batch_doc.invoices`, with the only signal a transient `msgprint` and
        a `batch_log` entry nobody sees before the batch persists either way.
        SEPA XML generation later aborts for the WHOLE batch on the first
        invalid transaction, so the realistic failure was a stuck batch: 49
        legitimate invoices blocked by one bad row nobody was told about here.
        No silent exclusion of the bad row either -- the whole point is that
        an operator has to see and fix it before anything is collected.

        `validate_batch_invoices_optimized` itself still throws directly, with
        a less detailed message, when EVERY invoice is invalid
        (`valid_invoices == 0`); that call never returns in that case, so this
        function only ever sees `is_valid is False` for the previously-missed
        MIXED case (some valid, some invalid) and reports the specific
        invoices and reasons for those.
        """
        stored_as_submitted = batch_processing_service.is_stored_as_submitted(self)
        validation_result = batch_processing_service.validate_batch_invoices_optimized(
            self, rows=None if stored_as_submitted else self._rows_that_count()
        )

        if not validation_result["is_valid"]:
            # Count DISTINCT invalid invoices, not error lines: one invoice
            # can fail more than one check, and `errors` is a list of error
            # lines (also capped at 10) -- counting len(errors) reported a
            # single doubly-invalid invoice as "2 invalid invoice(s)" (#1455
            # review). `invalid_invoice_count`/`omitted_invoice_count` are
            # computed by validate_batch_invoices_optimized over the FULL,
            # uncapped error set.
            detail = "; ".join(validation_result["errors"])
            omitted = validation_result.get("omitted_invoice_count", 0)
            if omitted:
                detail += _(" (and {0} more invalid invoice(s) not shown)").format(omitted)
            if stored_as_submitted:
                # trigger_sepa_generation: a submitted batch is not saved and cannot be edited.
                frappe.throw(
                    _("This batch contains {0} invalid invoice(s): {1}").format(
                        validation_result["invalid_invoice_count"], detail
                    )
                )
            if self.sepa_file_generated:
                frappe.throw(
                    _("This batch contains {0} invalid invoice(s) and cannot be saved: {1}").format(
                        validation_result["invalid_invoice_count"], detail
                    )
                )
            frappe.throw(
                _(
                    "This batch contains {0} invalid invoice(s) and cannot be saved. "
                    "Remove or fix them before saving: {1}"
                ).format(validation_result["invalid_invoice_count"], detail)
            )

    def validate_row_mandates_belong_to_row_members(self):
        """Each row's Active mandate must be its own member's (#3048).

        `validate_sequence_types` only asks that SOME Active mandate carries the row's
        `mandate_reference`; the row's IBAN and mandate id end up verbatim in the SEPA
        XML, so a row naming member A with member B's mandate debits B for A's invoice.
        Always throws, including under the automated_batch_processing server context: that context downgrades
        sequence-type criticals to a recorded status nothing reads, and a debit of the
        wrong person must never take that route. Runs on every save and so on submit
        (Frappe runs `validate` inside `submit`).

        The row's IBAN must also equal its mandate's IBAN (spaces and case ignored): a
        mandate authorises collection from ONE account, the app deactivates mandates when
        an IBAN changes, and it emits no pain.008 amendment, so a row edited to another
        IBAN under the old mandate id is a collection without a valid mandate (#3048,
        maintainer ruling: a row's bank data always comes from its mandate). Same refusal
        for both, naming the row and invoice only and echoing no other member's data.
        """
        for idx, row in enumerate(self.invoices or [], start=1):
            if not (row.mandate_reference and self._row_counts(row)):
                continue  # reported by validate_sequence_types
            mandate = frappe.db.get_value(
                "SEPA Mandate",
                {"mandate_id": row.mandate_reference, "status": "Active"},
                ["member", "iban"],
                as_dict=True,
            )
            invoice_member = self._invoice_member(row.invoice)
            owner = mandate and mandate.member
            if (owner and owner != row.member) or (invoice_member and invoice_member != row.member):
                frappe.throw(
                    _(
                        "Row {0} (invoice {1}): the SEPA mandate on this row does not belong "
                        "to the row's member. Use the member's own active mandate."
                    ).format(idx, row.invoice)
                )
            if mandate and normalize_iban(row.iban) != normalize_iban(mandate.iban):
                frappe.throw(
                    _(
                        "Row {0} (invoice {1}): the IBAN on this row does not match the IBAN of its "
                        "SEPA mandate. Bank details come from the mandate; do not edit them on the row."
                    ).format(idx, row.invoice)
                )

    def validate_row_mandates_are_for_the_invoice(self):
        """A mandate that is only for donations does not collect dues, nor the other way round (#4847).

        Checked for rows that a save adds or changes, and for every row at a submit that makes the first
        file. When a file already exists the bank may have it, so the batch must go on. An older draft with
        such a row can still be saved. A file made after the submit leaves the row out
        (`SEPAXMLAdapter._refuse_a_mandate_for_another_purpose`). A row that is saved on its own does not
        come here: `DirectDebitBatchInvoice.validate` checks it.
        """
        before_save = self.get_doc_before_save()
        saved = {row.name: row for row in (before_save.invoices if before_save else [])}
        for idx, row in enumerate(self.invoices or [], start=1):
            if not (row.invoice and row.mandate_reference):
                continue  # reported by validate_sequence_types
            settled = self.docstatus == 0 or (before_save and before_save.sepa_file_generated)
            if settled and not mandate_candidates.row_needs_purpose_check(saved.get(row.name), row):
                continue
            mandate_candidates.refuse_row_for_another_purpose(idx, row)

    @staticmethod
    def _invoice_member(invoice):
        """The member an invoice was raised for, or None when it cannot be told.

        `row.member` is a writable field, so the mandate-owner comparison alone passes a
        row naming member B (with B's mandate) on member A's invoice. The dues schedule
        is authoritative (the processor writes rows from it); `Sales Invoice.member` is
        only fetched from the customer, which several members can share, so it is the
        fallback. Unknown (many invoices have neither) must SKIP, never refuse.
        """
        schedule = frappe.db.get_value("Sales Invoice", invoice, "membership_dues_schedule_display")
        if schedule:
            return frappe.db.get_value("Membership Dues Schedule", schedule, "member")
        return frappe.db.get_value("Sales Invoice", invoice, "member")

    def validate_sequence_types(self):
        """Validate SEPA sequence types for automated batch processing"""
        if not self.invoices:
            return

        # Import here to avoid circular imports
        from verenigingen.verenigingen_payments.doctype.sepa_mandate_usage.sepa_mandate_usage import (
            get_mandate_sequence_type,
        )

        critical_errors = []
        warnings = []

        for invoice in self._rows_that_count():
            if not invoice.mandate_reference:
                # NOT caught by validate_invoices, whatever the comment that used
                # to sit here claimed (#606). That path calls
                # `InvoiceManagementUtilities.validate_invoice_for_sepa`, which
                # reads name/customer/outstanding_amount/currency/status off the
                # Sales Invoice and never looks at the batch row's
                # mandate_reference at all -- measured: a row with none comes back
                # is_valid, errors []. A row with no mandate reference has no
                # MndtId to present in the SEPA XML, so it cannot be collected.
                #
                # What DOES catch it on the way to the database is
                # `mandate_reference` being `reqd: 1` on Direct Debit Batch
                # Invoice: `validate` runs before `_validate_mandatory`, so in the
                # manual path this critical error fires first and says something
                # an operator can act on, but in the automated path the recorded
                # `validation_status` is never observed -- the insert dies on
                # MandatoryError before anything can read it. This branch is
                # therefore about the ERROR MESSAGE, not about a state that would
                # otherwise reach the bank.
                critical_errors.append(
                    {
                        "invoice": invoice.invoice,
                        "issue": "No mandate reference on batch row",
                        "mandate_reference": None,
                    }
                )
                continue

            # Get mandate for this member
            mandate_name = frappe.db.get_value(
                "SEPA Mandate", {"mandate_id": invoice.mandate_reference, "status": "Active"}, "name"
            )

            if not mandate_name:
                critical_errors.append(
                    {
                        "invoice": invoice.invoice,
                        "issue": "No active mandate found for reference",
                        "mandate_reference": invoice.mandate_reference,
                    }
                )
                continue

            # Get expected sequence type
            try:
                expected_info = get_mandate_sequence_type(mandate_name, invoice.invoice)
                if expected_info.get("error"):
                    # Undeterminable (#2716): never compare with, or fill in, a guess.
                    critical_errors.append(
                        {
                            "invoice": invoice.invoice,
                            "issue": "Sequence type could not be determined (FRST/RCUR)",
                            "mandate_reference": invoice.mandate_reference,
                            "reason": expected_info.get("reason", ""),
                        }
                    )
                    continue
                expected_type = expected_info["sequence_type"]

                # Compare with actual sequence type
                if hasattr(invoice, "sequence_type") and invoice.sequence_type:
                    if invoice.sequence_type != expected_type:
                        # Classify error severity
                        if expected_type == "FRST" and invoice.sequence_type == "RCUR":
                            critical_errors.append(
                                {
                                    "invoice": invoice.invoice,
                                    "issue": "RCUR used for first mandate usage - SEPA compliance violation",
                                    "expected": expected_type,
                                    "actual": invoice.sequence_type,
                                    "reason": expected_info.get("reason", ""),
                                }
                            )
                        else:
                            warnings.append(
                                {
                                    "invoice": invoice.invoice,
                                    "issue": "Sequence type mismatch - review recommended",
                                    "expected": expected_type,
                                    "actual": invoice.sequence_type,
                                    "reason": expected_info.get("reason", ""),
                                }
                            )
                else:
                    # No sequence type set - auto-assign the correct one
                    invoice.sequence_type = expected_type

            except Exception as e:
                critical_errors.append(
                    {
                        "invoice": invoice.invoice,
                        "issue": f"Error determining sequence type: {str(e)}",
                        "mandate_reference": invoice.mandate_reference,
                    }
                )

        # Handle validation results
        if critical_errors:
            # Store validation results for automated processing
            self.validation_status = "Critical Errors"
            self.validation_errors = frappe.as_json(critical_errors)
            if warnings:
                self.validation_warnings = frappe.as_json(warnings)

            # In automated context, we'll handle this gracefully
            # In manual context, throw error immediately
            if not in_server_context(AUTOMATED_BATCH_PROCESSING):
                error_messages = []
                for error in critical_errors:
                    error_messages.append(f"Invoice {error['invoice']}: {error['issue']}")

                frappe.throw(
                    _("Critical sequence type validation errors found:\n{0}").format(
                        "\n".join(error_messages)
                    )
                )

        elif warnings:
            # Store warnings but allow processing
            self.validation_status = "Warnings"
            self.validation_warnings = frappe.as_json(warnings)

            # Log warnings using frappe.log_error for better error tracking
            for warning in warnings:
                frappe.log_error(
                    f"Sequence type warning for invoice {warning['invoice']}: {warning['issue']}",
                    "Direct Debit Batch Sequence Warning",
                )

        else:
            self.validation_status = "Passed"

    def calculate_totals(self):
        """Calculate batch totals - optimized with database aggregation for large batches"""
        # For a not-yet-persisted document the child rows are only in memory
        # (self.invoices) and are NOT in `tabDirect Debit Batch Invoice` yet, so
        # the SQL aggregation below would return 0 and clobber the real total.
        # Compute from the in-memory rows in that case.
        # With a file, the total is what that file asks the bank for.
        if self.is_new() or not self.name or self.sepa_file_generated:
            self._calculate_totals_python()
            return

        batch_processing_service.calculate_batch_totals_optimized(self)
        try:
            result = frappe.db.sql(
                """
                SELECT
                    COUNT(*) as entry_count,
                    SUM(COALESCE(amount, 0)) as total_amount
                FROM `tabDirect Debit Batch Invoice`
                WHERE parent = %s
            """,
                self.name,
                as_dict=True,
            )

            if result and result[0]:
                stats = result[0]
                self.entry_count = stats.entry_count or 0
                self.total_amount = stats.total_amount or 0.0
            else:
                self.entry_count = 0
                self.total_amount = 0.0

        except Exception as e:
            # For financial processing, SQL aggregation failure is critical
            # Log error and use fallback, but validate results strictly
            frappe.log_error(
                f"SQL aggregation failed for batch {self.name}: {str(e)}",
                "DirectDebitBatch - Critical Calculation Error",
            )

            # Use fallback but validate consistency
            self._calculate_totals_python()

            # Verify we have reasonable values after fallback
            if self.entry_count < 0 or self.total_amount < 0:
                handle_data_integrity_error(
                    "F3001",
                    {
                        "batch_name": self.name,
                        "entry_count": self.entry_count,
                        "total_amount": self.total_amount,
                    },
                )

    def _calculate_totals_python(self):
        """Fallback Python calculation for new documents or when SQL fails"""
        totals = CalculationUtilities.calculate_document_totals_python(self._rows_that_count())
        self.entry_count = totals["entry_count"]
        self.total_amount = totals["total_amount"]

    def before_validate(self):
        """Fill each draft row's bank/mandate fields from its invoice (#1262).

        The form's `invoice` handler does this on pick; a row added through the API or
        an import has no such handler and would otherwise reach validation with blank
        mandate fields. A row is (re)filled when its mandate fields are incomplete OR
        its invoice differs from the saved one -- the latter so a row re-pointed at
        another invoice cannot keep the PREVIOUS invoice's IBAN / mandate. A refused or
        missing mandate clears the mandate fields instead of leaving stale ones, so
        `validate_sequence_types` reports the row rather than debiting the old account.
        Rows the loader already filled and nobody re-pointed are left alone.
        """
        if self.docstatus != 0:
            return
        from verenigingen.verenigingen_payments.api.sepa_batch_ui import resolve_invoice_mandate_info

        before_save = self.get_doc_before_save()
        saved_invoices = {r.name: r.invoice for r in (before_save.invoices if before_save else [])}
        for row in self.invoices or []:
            if not row.invoice or not self._row_needs_mandate_fill(row, saved_invoices):
                continue
            # Same resolution as the picker, but this path is gated by Direct Debit Batch
            # write + DocPerm read on SEPA Mandate/Member, not by the endpoint's
            # @high_security_api(FINANCIAL) Role Profile check.
            info = resolve_invoice_mandate_info(row.invoice)
            if info and info.get("valid"):
                row.iban = info["iban"]
                row.bic = info["bic"]
                row.mandate_reference = info["mandate_reference"]
                row.mandate_sign_date = info["mandate_date"] or None
            else:
                row.iban = row.bic = row.mandate_reference = None
                row.mandate_sign_date = None

    @staticmethod
    def _row_needs_mandate_fill(row, saved_invoices):
        if not (row.iban and row.mandate_reference):
            return True
        saved_invoice = saved_invoices.get(row.name)
        return saved_invoice is not None and saved_invoice != row.invoice

    def before_discard(self):
        sepa_batch_file.refuse_if_draft_has_file(self.name)

    def on_trash(self):
        # Only code can force a delete, such as the cleanup of a test.
        if not self.flags.force_delete:
            sepa_batch_file.refuse_if_draft_has_file(self.name)

    def before_cancel(self):
        self.refuse_a_changed_file_record()
        sepa_batch_file.refuse_cancel_while_the_bank_may_collect(self.name)

    def before_update_after_submit(self):
        """#3074: a Rolled Back batch stays Rolled Back. `status` is allow_on_submit, so a plain
        save (e.g. frappe.client.set_value) would otherwise reopen it for processing."""
        self.refuse_a_changed_file_record()
        self.refuse_a_changed_status()
        if self.status != "Rolled Back":
            batch_processing_service.refuse_if_rolled_back(self.name, _("reopened"))

    def before_submit(self):
        """Reject submitting a batch scheduled to collect on a date in the past.

        A SEPA direct-debit collection date must be today or in the future -- banks
        require advance notice and cannot execute a debit dated in the past. This
        guards only the real submit path: historical batches recorded for
        reconciliation set docstatus directly in the DB and never call submit(), so
        they are unaffected. Previously nothing validated batch_date against today.

        Not for a draft that has a file: its date cannot be changed, and when the bank has collected the
        money, only a submitted batch can book it (#4918).
        """
        if self.sepa_file_generated:
            return
        sepa_batch_file.refuse_a_date_in_the_past(self)

    def on_submit(self):
        """Generate SEPA file on submit if not already generated.

        generate_sepa_xml() carries @critical_api(OperationType.FINANCIAL) --
        CRITICAL access is granted only through a Treasurer/National-Board/Admin
        Role Profile (ROLE_PROFILE_SECURITY_MAPPING in authorization_policy.py),
        never through the "Verenigingen Staff" profile, and the live approval
        workflow (dd_batch_workflow_controller.trigger_sepa_generation) keeps
        real generation restricted to Financial Manager/System Manager even for
        an Approved batch. The DocType nonetheless grants Staff `submit: 1` --
        because decorators in this app run on internal calls too, calling
        generate_sepa_xml() unconditionally here made an ordinary Staff Submit
        abort with PermissionError (#1224), so the DocType permission was
        unusable.
        Lifting the CRITICAL check for this call would be a real privilege
        expansion (any Staff submit would silently perform the gated financial
        operation), which the rest of this codebase deliberately avoids
        (#1221/#1226 narrowed a button's visibility rather than loosen this
        same gate). So submission itself must not depend on generation
        succeeding: a Staff submit still completes, generation is deferred, and
        the existing "Generate SEPA File" button (docstatus==1 and not
        sepa_file_generated) is the already-built path for a privileged user to
        finish the job.

        Deliberately does NOT wrap generate_sepa_xml() in a broad
        `except frappe.PermissionError`. api_security_framework's wrapper raises
        that same exception from FOUR independent checks
        (validate_authentication, validate_ip_restrictions,
        validate_rate_limits, validate_request_method) -- a rate-limit hiccup
        or IP-allowlist miss for an actually-authorised Treasurer would be
        indistinguishable from a genuine role denial, and get recorded as the
        false claim "{user} does not have permission" with no Error Log trail.
        Checking authorisation directly (the same mechanism
        can_load_unpaid_invoices() below uses) answers exactly the one
        question this method needs -- would the CRITICAL role/profile check
        deny this user -- without invoking generate_sepa_xml() at all, so any
        OTHER failure (rate limiting, IP restriction, a real bug) still
        propagates and aborts the submit instead of being silently swallowed.
        """
        if self.sepa_file_generated:
            return

        if can_clear_security_level(DirectDebitBatch.generate_sepa_xml):
            self.generate_sepa_xml()
            return

        message = _(
            "SEPA file was not generated automatically: {0} does not have "
            "permission for this financial operation (CRITICAL). A Treasurer or "
            "System Manager must generate it (Actions > Generate SEPA File)."
        ).format(frappe.session.user)
        self.add_to_batch_log(message)
        # add_to_batch_log() only mutates batch_log in memory; on_submit runs
        # AFTER _save()'s db_update(), so without this the note is lost the
        # instant the submit transaction is left to the caller's commit.
        self.db_set("batch_log", self.batch_log, update_modified=False)
        # A financial operation was deliberately skipped for this submitter --
        # keep an Error Log trail of it, not just the user-facing batch note.
        frappe.log_error(
            title="Direct Debit Batch SEPA Generation Deferred",
            message=(
                f"Batch {self.name} submitted by {frappe.session.user}, who cannot "
                "clear the CRITICAL security level generate_sepa_xml() requires. "
                "SEPA file generation deferred; see batch_log."
            ),
        )

    def on_cancel(self):
        """Handle batch cancellation.

        on_cancel() runs AFTER _cancel()'s db_update() (see on_submit()'s own
        comment above for the same ordering), so the in-memory `status` /
        `batch_log` mutations below are never persisted by anything else --
        there is no second save() here to trigger it, unlike process_batch().
        Without the explicit db_set() calls, both changes were previously a
        completely silent no-op: no exception, but "Cancelled" and the batch
        log note never reached the DB (#1230).

        `update_modified=False` on both calls: `modified`/`modified_by` are
        meant to reflect the document's own substantive edits, and on_cancel()
        runs as a direct consequence of Frappe's own cancel action (already
        recorded via `docstatus`/the standard cancel audit trail), not an
        independent edit to bump the timestamp for -- consistent with
        on_submit()'s deferral note above, which suppresses it for the same
        reason.
        """
        self.status = "Cancelled"
        self.db_set("status", self.status, update_modified=False)
        self.add_to_batch_log(_("Batch cancelled"))
        self.db_set("batch_log", self.batch_log, update_modified=False)

    @frappe.whitelist()
    @critical_api(operation_type=OperationType.FINANCIAL)
    def generate_sepa_xml(self):
        """Generate SEPA Direct Debit XML file for Dutch banks"""
        return sepa_xml_service.generate_sepa_xml_for_batch(self)

    def attach_sepa_file(self, file_path):
        """Attach SEPA file to document"""
        return FileManagementUtilities.attach_file_to_document(file_path, self.doctype, self.name)

    def add_to_batch_log(self, message):
        """Add message to batch log"""
        BatchLoggingUtilities.add_to_document_batch_log(self, message)

    def process_batch(self):
        """Process the batch - to be implemented based on bank requirements.

        Only ever called (via the module-level process_batch() API below) on
        an already-submitted (docstatus=1) batch, so a plain self.save() here
        hits Frappe's update_after_submit check and raises "Not allowed to
        change Batch Log after submission" -- batch_log carries no
        allow_on_submit in direct_debit_batch.json. Persist status/batch_log
        directly via db_set() instead of save() (#1230). sepa_xml_generation_service.py
        is precedent for db_set() over save() as the general shape for
        post-submit writes on this doctype, not for `update_modified=False`
        specifically: its own db_set() calls (sepa_message_id/sepa_file/status
        etc.) use the default update_modified=True. `update_modified=False`
        here instead matches this doctype's own existing convention for THIS
        field -- on_submit()'s deferral note above and
        batch_processing_service.mark_batch_invoices_as_paid() both already
        persist batch_log the same way, treating the running log as an
        append-only audit trail rather than the kind of edit `modified` is
        meant to reflect (no single db_set() line is "the" edit; the log
        accumulates across the document's whole post-submit lifecycle).
        """
        # Outside the try: a refusal is not a processing error, so it must not
        # append to the in-memory batch_log or write the batch-error Error Log row.
        self._refuse_if_fully_collected()

        # This would typically involve sending the SEPA file to the bank
        try:
            batch_processing_service.refuse_if_rolled_back(self.name, _("submitted again"))

            # As stored now: somebody can say at this moment that the file was not sent.
            if not sepa_batch_file.lock_batch(self.name).sepa_file_generated:
                frappe.throw(
                    _(
                        "SEPA file must be generated before processing. Use the button 'Generate SEPA File' of "
                        "batch {0}, look at the file and send it to the bank first."
                    ).format(self.name)
                    + " "
                    + sepa_batch_file.warning_about_an_old_file()
                )

            # #3797 (maintainer ruling): a shortfall status stays visible; the submission is
            # recorded in submitted_on instead. Only a batch without a shortfall becomes
            # "Submitted".
            if self.status != "Partially Collected":
                self.status = "Submitted"
                self.db_set("status", self.status, update_modified=False)
            # The FIRST submission is the fact recorded; a re-submission (retry route) only
            # leaves a batch_log line.
            if self.submitted_on:
                self.add_to_batch_log(
                    _("Batch re-submitted for processing (first submitted on {0})").format(self.submitted_on)
                )
            else:
                self.submitted_on = now_datetime()
                self.db_set("submitted_on", self.submitted_on, update_modified=False)
            self.add_to_batch_log(_("Batch submitted for processing"))
            self.db_set("batch_log", self.batch_log, update_modified=False)

            # Here you would add code to communicate with your bank's API
            # For now, this is a placeholder

            frappe.logger().info(f"Batch {self.name} submitted for processing")
            return True
        except Exception as e:
            error_msg = _("Error processing batch: {0}").format(str(e))
            # No db_set() here (unlike the try branch above): db_set() defaults to
            # commit=False, and both real callers of process_batch() roll back
            # unconditionally on the frappe.throw() two lines below -- the HTTP
            # request handler (frappe/app.py) and the background-job runner
            # (frappe/utils/background_jobs.py) both call frappe.db.rollback() on
            # any unhandled exception, with nothing in between to commit this
            # write. Verified empirically on test_site_2: the in-memory mutation
            # is readable in the same uncommitted transaction but reads back None
            # after frappe.db.rollback() and from a fresh connection. A db_set()
            # here would be a diagnostic nobody can ever read, not an equivalent
            # fix to the try branch's -- frappe.log_error() below is the durable
            # trail for this path (Error Log is MyISAM/non-transactional, so it
            # survives the same rollback that discards this branch's other writes).
            self.add_to_batch_log(error_msg)
            frappe.log_error(f"Error processing batch {self.name}: {str(e)}", "SEPA Direct Debit Batch Error")
            frappe.throw(error_msg)

    def _refuse_if_fully_collected(self):
        """#2799: resetting to Submitted would downgrade a batch with nothing left to collect.

        A Processed batch, or one whose rows are all Successful (the state an earlier
        downgrade left behind), has nothing to retry. Partially Processed and Failed
        batches have rows that are not Successful, so they pass: for them this reset
        is the route back to "Mark as Processed", which skips the Successful rows
        (#2573) and retries only the rest.
        """
        rows = self.get("invoices") or []
        all_collected = bool(rows) and all(row.status == "Successful" for row in rows)
        if self.status == "Processed" or all_collected:
            frappe.throw(
                _(
                    "Batch {0} is already collected (every invoice is Successful); nothing is left to process"
                ).format(self.name)
            )

    def mark_invoices_as_paid(self):
        """Mark all invoices in the batch as paid"""
        return batch_processing_service.mark_batch_invoices_as_paid(self)

    def _validate_sepa_xml_schema(self, xml_string):
        """Validate SEPA XML against pain.008.001.08 schema (Recommendation #3)"""
        return SEPAXMLValidator.validate_sepa_xml_schema(xml_string, self.name)


# Helper Functions


def create_payment_entry_for_invoice(invoice, payment_type, mode_of_payment, reference_no, reference_date):
    """
    Create a payment entry for an invoice.

    Args:
        invoice: Sales Invoice document
        payment_type: Type of payment (Receive/Pay)
        mode_of_payment: Payment method
        reference_no: Payment reference number
        reference_date: Payment reference date

    Returns:
        PaymentEntry: Created and submitted payment entry

    Raises:
        frappe.PermissionError: If user lacks payment entry permissions
        frappe.ValidationError: If amount is invalid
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


def get_bic_from_iban(iban):
    """
    Try to determine BIC from IBAN.

    Uses canonical iban_validator which supports 25+ Dutch banks
    (including BITV, FVLB, HAND, DHBN, NWAB, COBA, DEUT, FBHL, NNBA, etc.)
    """
    from verenigingen.utils.validation.iban_validator import derive_bic_from_iban

    return derive_bic_from_iban(iban)


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def process_batch(batch_name: str):
    """Process a direct debit batch"""
    try:
        batch = frappe.get_doc("Direct Debit Batch", batch_name)
        batch.check_permission("write")

        if batch.docstatus != 1:
            frappe.throw(_("Batch must be submitted before processing"))

        batch_processing_service.refuse_if_rolled_back(batch.name, _("processed"))

        # Never makes the file: nobody has seen or sent that one (#4918).
        result = batch.process_batch()

        return result
    except Exception as e:
        frappe.log_error(
            f"Error processing batch {batch_name}: {str(e)}", "SEPA Direct Debit Batch Processing Error"
        )
        frappe.throw(_("Error processing batch: {0}").format(str(e)))


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def sepa_file_was_not_sent(batch_name: str, confirmed: int | str = 0):
    """Take the file from a batch, so that it can be changed and gets a new file (#4918)."""
    frappe.get_doc("Direct Debit Batch", batch_name).check_permission("write")
    if not cint(confirmed):
        frappe.throw(
            _("Please confirm that the file of batch {0} was not sent to the bank.").format(batch_name)
        )
    sepa_batch_file.take_file_back(batch_name)


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def cancel_batch_not_collected(batch_name: str, confirmed: int | str = 0):
    """Cancel a batch with a file that the bank will not collect (#4836)."""
    frappe.get_doc("Direct Debit Batch", batch_name).check_permission("cancel")
    if not cint(confirmed):
        frappe.throw(
            _("Please confirm that the bank will not collect the file of batch {0}.").format(batch_name)
        )
    sepa_batch_file.cancel_batch_not_collected(batch_name)


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def mark_invoices_as_paid(batch_name: str):
    """Mark all invoices in a batch as paid"""
    try:
        batch = frappe.get_doc("Direct Debit Batch", batch_name)
        batch.check_permission("write")

        if batch.docstatus != 1:
            frappe.throw(_("Batch must be submitted before marking invoices as paid"))

        success_count = batch.mark_invoices_as_paid()

        return success_count
    except Exception as e:
        frappe.log_error(
            f"Error marking invoices as paid for batch {batch_name}: {str(e)}",
            "SEPA Direct Debit Payment Error",
        )
        frappe.throw(_("Error marking invoices as paid: {0}").format(str(e)))


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def create_enhanced_dues_batch(collection_date=None):
    """
    Create a direct debit batch using the enhanced processor for membership dues schedules
    This is the new enhanced method that works with the flexible dues system
    """
    try:
        from verenigingen.verenigingen_payments.doctype.direct_debit_batch.sepa_processor import SEPAProcessor

        processor = SEPAProcessor()
        batch = processor.create_dues_collection_batch(collection_date)

        if batch:
            frappe.msgprint(
                _("Enhanced SEPA Dues Batch {0} created with {1} invoices totaling €{2}").format(
                    batch.name, len(batch.invoices), batch.total_amount
                )
            )
            return batch.name
        else:
            frappe.msgprint(_("No eligible dues schedules found for collection"))
            return None

    except Exception as e:
        frappe.log_error(
            f"Error creating enhanced dues batch: {str(e)}", "Enhanced SEPA Dues Batch Creation Error"
        )
        frappe.throw(_("Error creating enhanced dues batch: {0}").format(str(e)))


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def get_dues_collection_preview(collection_date=None, days_ahead=30):
    """
    Get a preview of upcoming dues collections without creating batches
    """
    try:
        from verenigingen.verenigingen_payments.doctype.direct_debit_batch.sepa_processor import (
            get_upcoming_dues_collections,
        )

        collections = get_upcoming_dues_collections(days_ahead)

        return {
            "success": True,
            "collections": collections,
            "total_dates": len(collections),
            "total_schedules": sum(c["count"] for c in collections),
            "total_amount": sum(c["total_amount"] for c in collections),
        }

    except Exception as e:
        frappe.log_error(f"Error getting dues collection preview: {str(e)}", "Dues Collection Preview Error")
        return {"success": False, "error": str(e)}


@frappe.whitelist()
@utility_api(operation_type=OperationType.UTILITY)
def can_load_unpaid_invoices() -> bool:
    """
    Report whether the current user would actually be allowed to call
    ``load_unpaid_invoices``.

    The "Load Unpaid Invoices" button is shown on any Draft batch the user can
    open, but the DocType's "Verenigingen Staff" role (create/write/submit) is
    a lower bar than that endpoint's own CRITICAL gate -- CRITICAL is only
    reachable via an assigned Role Profile of Treasurer, National Board
    Member, Verenigingen Admin, or Verenigingen System Administrator, never via
    a bare role (#1221). That let a Staff user see and click a button that
    always ends in "Access denied".
    """
    from verenigingen.verenigingen_payments.api.sepa_batch_ui import load_unpaid_invoices

    return can_clear_security_level(load_unpaid_invoices)
