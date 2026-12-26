import frappe
from frappe import _
from frappe.utils import date_diff, getdate, today

from verenigingen.utils.constants import Roles
from verenigingen.utils.secure_operations import secure_document_operation
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    critical_api,
    high_security_api,
    standard_api,
)
from verenigingen.utils.settings_utils import is_chapter_management_enabled
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.utils.validation.iban_validator import normalize_iban, validate_sepa_iban


class PaymentMixin:
    """Mixin for payment-related functionality"""

    def _batch_fetch_with_chunking(self, doctype, name_list, fields, filters=None, chunk_size=500):
        """Fetch records in batches — delegates to shared utility."""
        from verenigingen.utils import batch_fetch_with_chunking

        return batch_fetch_with_chunking(doctype, name_list, fields, filters, chunk_size)

    @frappe.whitelist()
    @critical_api(operation_type=OperationType.FINANCIAL)
    def load_payment_history(self):
        """
        Load payment history for this member with focus on invoices.
        Also include unreconciled payments, but maintain separation from the Donation system.
        Then save the document to persist the changes.

        OPTIMIZED: Uses batch queries and intelligent caching for 3x performance improvement
        """
        # Import optimized function
        from verenigingen.utils.background_jobs import refresh_member_financial_history_optimized

        try:
            # Use optimized batch query approach
            result = refresh_member_financial_history_optimized(self)

            # Legacy behavior for backward compatibility
            if result.get("status") == "completed":
                return True
            elif result.get("status") == "cached":
                return True
            else:
                # Fallback to original method if optimization fails
                frappe.log_error(f"Optimized payment history failed for {self.name}, using fallback")
                return self._load_payment_history_original()

        except NON_RESUMABLE_DB_ERRORS:
            # 1213 rolled the whole transaction back, 1205 left it half-applied: the fallback would
            # repeat the work on that state and save the member with an emptied history (#4303).
            raise
        except Exception as e:
            frappe.log_error(f"Optimized payment history failed for {self.name}: {e}, using fallback")
            return self._load_payment_history_original()

    def _load_payment_history_original(self):
        """Original payment history loading method as fallback"""
        self._load_payment_history_without_save()
        # Use flags to reduce activity logging for bulk payment history updates
        self.flags.ignore_version = True
        self.flags.ignore_links = True
        # Allow updates after submit for payment history refresh
        self.flags.ignore_validate_update_after_submit = True

        # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
        member_result = secure_document_operation(
            operation="save",
            doc=self,
            justification=f"Update member {self.name} payment history with optimized financial data",
            required_permissions=["Member:write"],
        )

        if not member_result.success:
            frappe.log_error(
                f"Failed to save member payment history: {'; '.join(member_result.errors)}",
                "Member Payment History Security",
            )
            return False
        return True

    def on_load(self):
        """Load payment history when the document is loaded"""
        if self.customer:
            self._load_payment_history_without_save()

    @frappe.whitelist()
    @critical_api(operation_type=OperationType.FINANCIAL)
    def refresh_payment_entry(self, payment_entry_name: str):
        """
        Update payment history for a specific payment entry instead of a full rebuild.

        INCREMENTAL UPDATE (#4438): only the rows of the Sales Invoices this Payment Entry
        references are updated, or inserted when they have no row yet. Every other row is left
        alone. A Payment Entry that references none of this member's invoices changes nothing.
        An ordinary failure of the incremental path falls back to the full refresh; a lock error
        is re-raised (#4303).
        """
        try:
            if not self.customer:
                return {"status": "skipped", "reason": "No customer record"}

            invoice_names = self._invoices_paid_by_entry(payment_entry_name)
            if not invoice_names:
                return {
                    "status": "skipped",
                    "reason": "No Sales Invoice of this member is referenced",
                    "payment_entry": payment_entry_name,
                }

            failed = self._refresh_history_rows_for_invoices(invoice_names)
            if failed:
                raise frappe.ValidationError(
                    f"payment history rows could not be written for {', '.join(failed)}"
                )

            return {
                "status": "incremental_update_completed",
                "invoices_updated": len(invoice_names),
                "payment_entry": payment_entry_name,
            }

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            frappe.log_error(
                title="Incremental payment history update failed",
                message=f"Incremental payment update failed for {self.name}: {e}",
            )
            # Fallback to full refresh
            return self.load_payment_history()

    def _invoices_paid_by_entry(self, payment_entry_name):
        """Names of this member's live Sales Invoices that a Payment Entry references.

        Same scope as the full rebuild (`PaymentHistoryService._fetch_invoices`): this customer's
        draft and submitted invoices. Another customer's invoice never gets a row here.
        """
        references = frappe.get_all(
            "Payment Entry Reference",
            filters={"parent": payment_entry_name, "reference_doctype": "Sales Invoice"},
            pluck="reference_name",
        )
        if not references:
            return []
        return frappe.get_all(
            "Sales Invoice",
            filters={"name": ["in", references], "customer": self.customer, "docstatus": ["in", [0, 1]]},
            pluck="name",
            order_by="name",
        )

    def _refresh_history_rows_for_invoices(self, invoice_names):
        """Update-or-insert exactly these invoices' rows; returns the names that failed.

        Goes through the history manager (row lock, entry builder, cap trim, child-table save)
        the same way every single-invoice writer does, so it cannot drift from them.
        """
        from verenigingen.utils.member_financial_history_manager import get_payment_history_manager

        manager = get_payment_history_manager(self)
        failed = []
        for invoice_name in invoice_names:

            def build_invoice_entry(invoice_name=invoice_name):
                return self._build_payment_history_entry(frappe.get_doc("Sales Invoice", invoice_name))

            if not manager.add_or_update_entry(invoice_name, build_invoice_entry, "invoice"):
                failed.append(invoice_name)
        return failed

    def _load_payment_history_without_save(self):
        """
        Internal method to load payment history without saving.

        Uses optimized batch queries. No fallback - errors will surface for debugging.
        """
        if not self.customer:
            return

        # Use optimized batch version (81 → 3 queries)
        self._load_payment_history_batched()

    def _load_payment_history_batched(self):
        """
        OPTIMIZED: Load payment history using batch queries to eliminate N+1 pattern.

        EXTRACTED: Delegates to PaymentHistoryService.load_payment_history_batched()
        for service layer separation (Phase 1 Payment Service Extraction).

        Query Reduction: 81 queries → 3 queries (96% reduction)
        See PaymentHistoryService for implementation details.
        """
        if not self.customer:
            return

        from verenigingen.services.member.payment import get_payment_history_service

        try:
            result = get_payment_history_service().load_payment_history_batched(self)

            if not result.success:
                frappe.log_error(
                    f"Payment history loading failed for {self.name}: {result.error_message}",
                    "Payment History Service Error",
                )

        except NON_RESUMABLE_DB_ERRORS:
            # Not an error to log and fall back from (#4303).
            raise
        except Exception as e:
            frappe.log_error(
                f"Critical error in batched payment history loading: {str(e)}",
                "Batched Payment History Load Error",
            )
            # Don't raise - allow fallback to work

    def _get_coverage_from_schedule(self, invoice_name):
        """
        Get coverage from schedule - direct link, no heuristics (authoritative source).

        EXTRACTED: Delegates to PaymentCoverageService.get_coverage_from_schedule()
        for service layer separation (Phase 1 Payment Service Extraction).
        """
        from verenigingen.services.member.payment import get_payment_coverage_service

        coverage = get_payment_coverage_service().get_coverage_from_schedule(self.name, invoice_name)
        return (coverage.start_date, coverage.end_date)

    def _get_coverage_from_invoice(self, invoice):
        """
        Fallback: get coverage from invoice cache.

        EXTRACTED: Delegates to PaymentCoverageService.get_coverage_from_invoice()
        for service layer separation (Phase 1 Payment Service Extraction).
        """
        from verenigingen.services.member.payment import get_payment_coverage_service

        coverage = get_payment_coverage_service().get_coverage_from_invoice(invoice)
        return (coverage.start_date, coverage.end_date)

    def set_payment_reference(self):
        """Generate a unique payment reference for this membership"""
        if not self.payment_reference and self.name:
            self.payment_reference = self.name

    def validate_bank_details(self):
        """Validate bank details if payment method is SEPA Direct Debit"""
        # Track IBAN changes for history
        if hasattr(self, "iban") and self.iban:
            # Format and validate IBAN
            self.iban = self.validate_iban_format(self.iban)

            # Check if IBAN has changed on existing records
            if not self.is_new() and self.has_value_changed("iban"):
                self.track_iban_change()
            self.ensure_initial_iban_history()

        # Additional validation for SEPA Direct Debit
        if getattr(self, "payment_method", None) == "SEPA Direct Debit":
            if not self.iban:
                frappe.throw(_("IBAN is required for SEPA Direct Debit payment method"))

            if not self.bank_account_name:
                frappe.throw(_("Account Holder Name is required for SEPA Direct Debit payment method"))

            # No mandate can be created on a non-SEPA IBAN, so refuse it when the member is new, the
            # IBAN changes or the method is switched to direct debit. A member already on direct debit
            # with the same IBAN stays saveable. Spacing never decides: compared normalised.
            if self._sepa_country_rule_applies():
                sepa_result = validate_sepa_iban(self.iban)
                if not sepa_result["valid"]:
                    frappe.throw(sepa_result["message"])

    def _sepa_country_rule_applies(self):
        before = None if self.is_new() else self.get_doc_before_save()
        if not before:
            return True
        return before.get("payment_method") != self.payment_method or normalize_iban(
            before.get("iban")
        ) != normalize_iban(self.iban)

    def validate_iban_format(self, iban):
        """
        Comprehensive IBAN validation and formatting using PaymentValidationService.

        CONSOLIDATED: Delegates all validation and BIC derivation to PaymentValidationService.
        The service handles IBAN validation, formatting, and automatic BIC derivation for Dutch banks.

        Args:
            iban: IBAN to validate and format

        Returns:
            str: Formatted IBAN

        Raises:
            frappe.ValidationError: If IBAN validation fails
        """
        if not iban:
            return None

        from verenigingen.services.payment.validation_service import get_payment_validation_service

        service = get_payment_validation_service()

        # Use comprehensive bank details validation with auto BIC derivation
        # Only auto-derive BIC if IBAN changed or BIC is empty (performance optimization)
        iban_changed = self.has_value_changed("iban") if not self.is_new() else True
        should_derive_bic = hasattr(self, "bic") and (iban_changed or not self.bic)

        # When deriving BIC, don't pass the old BIC to the service
        # This ensures the service actually derives a new one
        bic_for_validation = None if should_derive_bic else (self.bic if hasattr(self, "bic") else None)

        result = service.validate_bank_details(
            iban=iban,
            bic=bic_for_validation,
            account_holder_name=self.bank_account_name if hasattr(self, "bank_account_name") else None,
            auto_derive_bic=should_derive_bic,
            require_bic=False,
        )

        if not result.valid:
            # Service provides user-friendly error messages
            frappe.throw(result.message, title=_("Invalid bank details"), exc=frappe.ValidationError)

        # Update BIC if it was derived by the service
        if should_derive_bic and result.data.get("bic") and result.data.get("bic_derived"):
            if self.bic != result.data["bic"]:
                self.bic = result.data["bic"]

        return result.data.get("formatted_iban", iban)

    def validate_iban_history_rows(self):
        """Enforce the rules `Member IBAN History.validate()` stated but never ran.

        Member IBAN History is a child table (`"istable": 1`), so Frappe never calls
        its own `validate()` -- see #596. Its `to_date`/`is_active` consistency checks
        had no other enforcement, and its BIC auto-derivation was the only thing that
        would have filled in a missing BIC for a row appended without one (as
        `services/member/approval/member_approval_service.py`'s
        `create_member_iban_history` does). IBAN format/checksum validation is
        deliberately NOT repeated here: `track_iban_change` above already formats and
        validates `self.iban` before appending, so every row this class itself writes
        already carries a clean IBAN; re-validating a possibly-legacy IBAN already
        sitting in history on every subsequent save would risk breaking old records
        this method never touched before.
        """
        from verenigingen.utils.validation.iban_validator import derive_bic_from_iban

        for row in self.iban_history:
            # getdate(), not a raw `<`: Frappe Date fields are not reliably typed --
            # frappe.utils.today() (the idiomatic way to set one) returns a STRING,
            # while a row loaded from the DB already holds a datetime.date. A bare
            # `row.to_date < row.from_date` raises TypeError the moment the two sides
            # disagree, rather than validating anything -- the same class of bug
            # measured live in Team.validate_team_member_rows() (#596).
            if row.to_date and row.from_date and getdate(row.to_date) < getdate(row.from_date):
                frappe.throw(
                    _("IBAN History row {0}: Valid Until date cannot be before Valid From date").format(
                        row.idx
                    )
                )

            if row.is_active and row.to_date:
                frappe.throw(
                    _("IBAN History row {0}: Active IBAN records should not have an end date").format(row.idx)
                )

            if not row.changed_by:
                row.changed_by = frappe.session.user

            if row.iban and not row.bic:
                derived_bic = derive_bic_from_iban(row.iban)
                if derived_bic:
                    row.bic = derived_bic

    def ensure_initial_iban_history(self):
        """Guarantee `iban_history` has an ACTIVE row for the member's current IBAN (#4222).

        Direct inserts, imports, MijnRood sync and desk edits all reach `validate_bank_details`,
        so one guard here covers them without patching each caller. It must run AFTER
        `track_iban_change`, which owns the appended row of a normal change; running first
        would append the new IBAN twice.

        - an active row for the normalised current IBAN exists: only keep its holder in sync
          with a non-blank `bank_account_name` (never invent or auto-fill the Member's holder);
        - otherwise (empty history, legacy member, or X -> blank -> Y): close any stale active
          rows and append the current IBAN. The holder falls back to `full_name` because
          `bank_account_name` is mandatory on the child row; with neither, no row.
        """
        if not self.iban:
            return
        current = normalize_iban(self.iban)
        holder = (self.bank_account_name or "").strip()
        for row in self.iban_history:
            if row.is_active and normalize_iban(row.iban) == current:
                if holder and row.bank_account_name != self.bank_account_name:
                    row.bank_account_name = self.bank_account_name
                return
        holder = holder or (self.get("full_name") or "").strip()
        if not holder:
            return
        for row in self.iban_history:
            if row.is_active:
                row.is_active = 0
                row.to_date = today()
        self.append(
            "iban_history",
            {
                "iban": self.iban,
                "bic": self.bic,
                "bank_account_name": holder,
                "from_date": today(),
                "is_active": 1,
                "changed_by": frappe.session.user,
                "change_reason": "Other",
                "notes": "Initial IBAN",
            },
        )

    def track_iban_change(self):
        """
        Track IBAN changes in history.

        NOTE: Cannot delegate to external manager during save due to recursion issues.
        Keeps inline implementation. Deactivates old entries via in-memory mutation
        (not SQL UPDATE) so Frappe's child table save persists the changes.
        """
        # Read outside the try below: its blanket `except Exception` would swallow the
        # refusal raised by the holder check and turn it back into a raw MandatoryError
        # on the history child row (#2022).
        old_iban = frappe.db.get_value("Member", self.name, "iban")
        # validate_iban_format has already re-spaced self.iban, so a legacy unspaced
        # stored value differs textually from an untouched IBAN: compare normalised.
        iban_changed = bool(old_iban) and normalize_iban(old_iban) != normalize_iban(self.iban)
        if iban_changed and not (self.bank_account_name or "").strip():
            frappe.throw(
                _("Please fill in the account holder (Account Holder Name) before changing the IBAN."),
                title=_("Account holder required"),
            )

        try:
            if iban_changed:
                # Deactivate previous IBAN history records in memory so Frappe
                # persists the change when saving the child table.
                for row in self.iban_history:
                    # Normalised: a legacy unspaced/lowercase stored IBAN must still close
                    # the spaced history row for the same IBAN (#4230).
                    if row.is_active and normalize_iban(row.iban) == normalize_iban(old_iban):
                        row.is_active = 0
                        row.to_date = today()

                # Add new IBAN history record
                self.append(
                    "iban_history",
                    {
                        "iban": self.iban,
                        "bic": self.bic,
                        "bank_account_name": self.bank_account_name,
                        "from_date": today(),
                        "is_active": 1,
                        "changed_by": frappe.session.user,
                        "change_reason": "Bank Change" if old_iban else "Initial Setup",
                    },
                )

                frappe.logger().info(f"IBAN changed for member {self.name} from {old_iban} to {self.iban}")

                # Show SEPA mandate warning if applicable
                if hasattr(self, "payment_method") and self.payment_method == "SEPA Direct Debit":
                    frappe.msgprint(
                        _(
                            "IBAN has been changed. Please review SEPA mandates as they may need to be updated."
                        ),
                        indicator="orange",
                        alert=True,
                    )
        except Exception as e:
            frappe.logger().error(f"Error tracking IBAN change for member {self.name}: {str(e)}")

    def can_view_member_payments(self, view_member):
        """Check if this member can view another member's payment info"""
        if Roles.SYSTEM_MANAGER in frappe.get_roles(self.user):
            return True

        if self.name == view_member:
            return True

        if not is_chapter_management_enabled():
            return False

        member_obj = frappe.get_doc("Member", view_member)

        if member_obj.permission_category == "Public":
            return True

        if member_obj.permission_category == "Admin Only":
            return False

        # Check if member belongs to any chapters
        member_chapters = self.get_member_chapters()
        if member_chapters:
            # Check if any of the member's chapters allow viewing payments
            for chapter_name in member_chapters:
                chapter = frappe.get_doc("Chapter", chapter_name)
                if chapter.can_view_member_payments(self.name):
                    return True

        return False

    def get_member_chapters(self):
        """Get list of chapters this member belongs to"""
        try:
            chapters = frappe.get_all(
                "Chapter Member",
                filters={"member": self.name, "enabled": 1},
                fields=["parent"],
                order_by="chapter_join_date desc",
            )
            return [ch.parent for ch in chapters]
        except Exception:
            return []

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.FINANCIAL)
    def refresh_financial_history(self):
        """
        Atomic financial history refresh with integrity checking.

        EXTRACTED: Delegates to PaymentHistoryService.refresh_financial_history()
        for service layer separation (Phase 1 Payment Service Extraction).

        This method:
        1. Cleans broken/invalid entries from payment history
        2. Adds missing entries without clearing valid existing data
        3. Refreshes dues schedule history

        Called by the "Refresh Financial History" button and scheduled tasks.
        """
        from verenigingen.services.member.payment import get_payment_history_service

        result = get_payment_history_service().refresh_financial_history(self)

        # Convert OperationResult to dict for backward compatibility.
        # OperationResult has no `message` attribute; the success message lives in
        # metadata (set via OperationResult.ok(..., message=...)).
        if result.success:
            return {
                "success": True,
                "message": result.metadata.get("message"),
                "payment_history_count": result.data.get("payment_history_count", 0),
                "added_entries": result.data.get("added_entries", 0),
                "removed_entries": result.data.get("removed_entries", 0),
                "cleanup_details": result.data.get("cleanup_details", {}),
                "method": result.data.get("method", "atomic_updates_with_cleanup"),
            }
        else:
            return {"success": False, "message": result.error_message}

    @frappe.whitelist()
    @critical_api(operation_type=OperationType.FINANCIAL)
    def force_full_payment_history_rebuild(self):
        """
        Legacy method for full payment history rebuild - ONLY use when atomic updates fail
        This method clears and rebuilds the entire payment history table
        """
        try:
            # Set flags to reduce activity logging for bulk financial updates
            self.flags.ignore_version = True
            self.flags.ignore_links = True

            # LEGACY: Use the old full refresh method
            self._load_payment_history_without_save()

            # Save once with reduced logging
            # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
            member_result = secure_document_operation(
                operation="save",
                doc=self,
                justification=f"Legacy full payment history rebuild for member {self.name} (DEPRECATED METHOD)",
                required_permissions=["Member:write"],
            )

            if not member_result.success:
                frappe.log_error(
                    f"Failed to save legacy payment rebuild: {'; '.join(member_result.errors)}",
                    "Member Payment History Security",
                )
                return {
                    "success": False,
                    "message": f"Security error during legacy rebuild: {'; '.join(member_result.errors)}",
                }

            return {
                "success": True,
                "message": f"Full payment history rebuild completed for member {self.name} (LEGACY METHOD USED)",
                "payment_history_count": len(self.payment_history) if hasattr(self, "payment_history") else 0,
                "method": "full_table_clear_and_rebuild",
                "warning": "This method clears all existing payment history and rebuilds it",
            }

        except Exception as e:
            frappe.logger().error(f"Error in full payment history rebuild for member {self.name}: {str(e)}")
            return {"success": False, "message": f"Error in full rebuild: {str(e)}"}

    # ===== NEW INCREMENTAL UPDATE METHODS =====

    def add_invoice_to_payment_history(self, invoice_name):
        """Add a single invoice to payment history using batched processing"""
        if not self.customer:
            return

        # IMPROVED: Use 10s batching to eliminate lock contention
        from verenigingen.utils.financial_history_batch_processor import queue_payment_update

        queue_payment_update(self.name, invoice_name)
        return True  # Queued successfully

    def _get_invoice_with_retry(self, invoice_name, max_retries=3, attempts=0):
        """
        Get the invoice, tolerating that it may not yet be visible to this
        transaction's REPEATABLE READ read view.

        #421 (#411's sibling). This used to retry in a sleep loop with a
        ``frappe.db.commit()`` between attempts to force a fresh read view.
        That commit ended the CALLER's whole transaction -- flushing whatever
        it had not yet committed and discarding every savepoint MariaDB
        holds, e.g. FinancialHistoryBatchProcessor's per-member scope (#411's
        defect, one frame up). It could not simply be deleted either: a plain
        re-read in the same transaction is pinned to the snapshot an earlier
        query in this same request already established --
        ``financial_history_batch_processor.py``'s ``frappe.db.exists("Member",
        ...)`` runs before this is ever reached, and
        ``bulk_invoice_generation_service.py`` reads the Member doc first too
        -- so sleeping and re-reading without ending the transaction fails
        identically on every attempt; there is nothing to retry here.

        A locking read (``for_update=True``) was tried and measured to be
        WORSE, not just "still risky": ``SELECT ... FOR UPDATE`` on a
        not-yet-existing primary key takes a gap lock over the surrounding
        key range in the invoice table -- verified live to (a) block the very
        INSERT this method is waiting for, for the whole
        ``innodb_lock_wait_timeout``, and (b) deadlock (1213) against
        ``MemberFinancialHistoryManager.add_or_update_entry``, which locks the
        Member row first and only then reaches this method -- the reverse
        lock order from Sales Invoice's own insert/submit path. A 1213 rolls
        back the WHOLE transaction, which is strictly worse than the commit
        this issue exists to remove: the commit at least made prior work
        durable.

        So this makes no attempt to see the invoice in THIS transaction at
        all. A miss hands the same update to a retry job (below) that runs
        in a genuinely fresh transaction. ``max_retries`` no longer changes
        anything here; kept only for signature compatibility, since no amount
        of retrying inside this transaction can succeed for the reason above.

        #2527: the batch queue is per PROCESS, so re-queuing into it never
        reached a fresh transaction (the nested inline drain re-missed in the
        same snapshot, and an RQ job's queue died with its work horse). A miss
        is therefore handed to a small RQ job, enqueued after this transaction
        commits, that re-runs the update in a fresh transaction.

        ``attempts`` is how many times the update has already missed (carried
        into the retry job as a kwarg, and into the batch operation's data).
        A miss that cannot be retried -- the cap is reached, or the retry job
        cannot be enqueued -- is logged to the Error Log instead of vanishing.
        """
        from verenigingen.utils.financial_history_batch_processor import MAX_MISSING_INVOICE_ATTEMPTS

        try:
            return frappe.get_doc("Sales Invoice", invoice_name)
        except frappe.DoesNotExistError:
            if attempts + 1 >= MAX_MISSING_INVOICE_ATTEMPTS:
                self._log_missing_invoice_give_up(invoice_name, attempts + 1, "the retry cap was reached")
                return None

            self._enqueue_missing_invoice_retry(invoice_name, attempts + 1)
            return None

    def _enqueue_missing_invoice_retry(self, invoice_name, attempts):
        """Hand a missed update to a job that runs after this transaction commits (#2527).

        No ``job_id``/``deduplicate``: ``deduplicate`` would also swallow the
        retry job's OWN next retry (its job is STARTED under the same id), and
        it is checked before the after-commit hook fires anyway. A duplicate job
        is harmless -- the history write is an idempotent upsert -- and the
        attempt cap bounds the chain.
        """
        try:
            frappe.enqueue(
                "verenigingen.utils.background_jobs.retry_missing_invoice_payment_history",
                queue="short",
                enqueue_after_commit=True,
                timeout=300,
                member=self.name,
                invoice=invoice_name,
                attempts=attempts,
            )
        except Exception as e:
            self._log_missing_invoice_give_up(
                invoice_name, attempts, f"the retry job could not be enqueued ({e})"
            )

    def _log_missing_invoice_give_up(self, invoice_name, attempts, reason):
        """One Error Log row for an update dropped because its invoice never appeared (#829)."""
        frappe.log_error(
            title="Payment History Race Condition",
            message=(
                f"Gave up adding invoice {invoice_name} to the payment history of member "
                f"{self.name} after {attempts} miss(es): {reason}. The invoice was not "
                "visible; if it exists, rebuild this member's payment history."
            ),
        )

    def update_invoice_in_payment_history(self, invoice_name):
        """Update an existing invoice in payment history using consolidated manager"""
        # This is essentially the same as add_or_update, so just call that
        return self.add_invoice_to_payment_history(invoice_name)

    def _build_payment_history_entry(self, invoice):
        """
        Build a payment history entry from an invoice document.

        EXTRACTED: Delegates to PaymentHistoryService.build_payment_history_entry()
        for service layer separation (Phase 1 Payment Service Extraction).

        Uses the shared PaymentHistoryEntryBuilder for consistency with bulk updates,
        with schedule-specific coverage date overrides.
        """
        from verenigingen.services.member.payment import get_payment_history_service

        return get_payment_history_service().build_payment_history_entry(invoice, member_doc=self)
