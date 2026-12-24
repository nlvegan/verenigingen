"""
Member Financial History Manager

Consolidated manager for member financial history updates including:
- Payment history (invoices, payments, dues)
- Volunteer expense history (expense claims, reimbursements)

This replaces the duplicate logic in payment_mixin.py and expense_mixin.py
with a single, consistent, atomic-update approach.
"""

import random
import time
from typing import Any, Callable, Dict, List, Optional

import frappe
from frappe.model import child_table_fields, default_fields, optional_fields
from frappe.utils import getdate, now

from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout

# Frappe's own list of the columns every row has outside the doctype's `fields`.
# Taken from the framework rather than hand-written: a hand-written set was
# asymmetric -- it allowed `parent` but refused `creation`/`modified`/`doctype`,
# which is exactly what `as_dict()` returns, and returning `row.as_dict()` is a
# live pattern in this app (`payment_history_service.py:551`).
_STD_ROW_FIELDS = frozenset(default_fields) | frozenset(child_table_fields) | frozenset(optional_fields)


DEFAULT_MAX_PAYMENT_HISTORY_ENTRIES = 20  # the field's own default in Verenigingen Settings


def get_max_payment_history_entries() -> int:
    """The ONE cap on a member's payment_history (#4547).

    Read by the rebuild (`PaymentHistoryService.load_payment_history_batched`) and by the
    incremental trim (`get_payment_history_manager`), which used to keep a hardcoded 30
    against the rebuild's setting. An unset or non-positive value falls back to the default:
    a cap of 0 would make the trim delete the whole history.
    """
    value = frappe.db.get_single_value("Verenigingen Settings", "max_payment_history_entries")
    return int(value) if value and int(value) > 0 else DEFAULT_MAX_PAYMENT_HISTORY_ENTRIES


def payment_history_rank_date(coverage_end_date, posting_date):
    """The ONE ranking date of a payment-history row (#4547, #4454).

    Coverage end (the running-period ledger), the posting date when there is no coverage.
    `PaymentHistoryService._fetch_invoices` ranks the Sales Invoices by the SQL form of this
    (`COALESCE(custom_coverage_end_date, posting_date)`); the trim ranks stored rows by this.
    """
    return coverage_end_date or posting_date


def payment_history_rank_key(rank_date, own_date, row_id):
    """The ONE sort key of a history row: rank date, own date, then id (#4568).

    Used by the trim (`_newest_entries`) and by the validator's skip decision, so a tie is
    resolved the same way in both. Missing dates rank oldest.
    """
    return (
        getdate(rank_date or "1900-01-01"),
        getdate(own_date or "1900-01-01"),
        str(row_id or ""),
    )


def _payment_history_row_rank_date(entry):
    return payment_history_rank_date(
        getattr(entry, "coverage_end_date", None), getattr(entry, "posting_date", None)
    )


class MemberFinancialHistoryManager:
    """
    Consolidated manager for member financial history updates.

    Handles both payment history and volunteer expense history with:
    - Atomic updates only (no dangerous full-rebuilds)
    - Consistent concurrency protection
    - Oldest-first append order (#3973); payment_history is re-sorted by date on every trim (#3240)
    - Configurable entry limits
    - Standardized error handling
    """

    def __init__(
        self,
        doc,
        history_field_name: str,
        max_entries: int = 30,
        date_field: Optional[str] = None,
        id_field: str = "invoice",
        sort_by_date: bool = False,
        rank_date_of=None,
    ):
        """
        Initialize the financial history manager.

        Args:
            doc: The document that OWNS the history table -- a Member on the
                payment/expense/fee-change paths, a Donor on the Mollie
                donation path. It was called `member_doc` until #424, which is
                what let a `tabMember` lock sit unnoticed on the Donor path.
            history_field_name: Field name ('payment_history' or 'volunteer_expenses')
            max_entries: Maximum entries to maintain (default 30)
            date_field: Date column of the child row. When set, an over-cap trim
                keeps the newest `max_entries` rows by this date (#3240); when
                None the trim keeps the last `max_entries` rows of the list.
            id_field: Column that names the row (tie-break for equal dates).
            sort_by_date: With a date_field, also rewrite the table oldest first
                (by date, then id) on every trim (payment_history, #3240/#3973). When
                False the trim only drops the oldest rows and survivors keep their order.
            rank_date_of: Optional callable(row) -> the date the trim ranks by, when that is
                not the plain `date_field` (payment_history: coverage end, else posting date,
                #4547). `date_field` then only breaks ties.
        """
        self.doc = doc
        self.history_field = history_field_name
        self.max_entries = max_entries
        self.date_field = date_field
        self.id_field = id_field
        self.sort_by_date = sort_by_date
        self.rank_date_of = rank_date_of

    def add_or_update_entry(
        self, entry_id: str, entry_builder: Callable, id_field_name: str = "invoice"
    ) -> bool:
        """
        Add or update a financial history entry atomically.

        Args:
            entry_id: ID of the entry (invoice name, expense claim name, etc.)
            entry_builder: Function that builds the entry data dictionary
            id_field_name: Field name used to identify entries (default 'invoice')

        Returns:
            bool: Success status
        """
        child_doctype = self._resolve_child_doctype()
        if not child_doctype:
            return False

        max_attempts = 5

        for attempt in range(max_attempts):
            try:
                self._lock_and_reload()

                # Get current history list
                history_list = getattr(self.doc, self.history_field, []) or []

                # Find existing entry
                existing_idx = None
                for idx, entry in enumerate(history_list):
                    if getattr(entry, id_field_name, None) == entry_id:
                        existing_idx = idx
                        break

                # Build entry data
                try:
                    entry_data = entry_builder()
                except NON_RESUMABLE_DB_ERRORS:
                    raise  # 1213/1205 from the builder's own reads (#4101)
                except Exception as e:
                    reraise_if_job_timeout(e)  # #2235: never turn an RQ job timeout into a result
                    frappe.log_error(
                        f"Entry builder failed for {entry_id}: {str(e)}",
                        "Financial History Entry Builder Error",
                    )
                    return False

                # Check if builder returned None (invoice not found, customer mismatch, etc.)
                if entry_data is None:
                    frappe.logger("financial_history").debug(
                        f"Entry builder returned None for {entry_id} in {self.doc.name} {self.history_field} "
                        f"(likely invoice not found or customer mismatch)"
                    )
                    return False

                entry_data = self._drop_unknown_fields(child_doctype, entry_data, entry_id)
                if entry_data is None:
                    return False

                if existing_idx is not None:
                    # Update existing entry with change detection
                    existing_entry = history_list[existing_idx]
                    data_changed = False

                    for key, value in entry_data.items():
                        if getattr(existing_entry, key, None) != value:
                            setattr(existing_entry, key, value)
                            data_changed = True

                    if not data_changed:
                        # No changes, skip save
                        frappe.logger("financial_history").debug(
                            f"No changes for {entry_id} in {self.doc.name} {self.history_field}"
                        )
                        return True
                else:
                    # History tables are oldest first and entries are appended (#3973,
                    # maintainer ruling 2026-12-17); readers take the last row as the latest.
                    self.doc.append(self.history_field, entry_data)

                # Trim to max entries (drops the oldest rows)
                self._trim_history()

                # Save with concurrency protection
                success = self._save_with_retry()
                if success:
                    frappe.logger("financial_history").info(
                        f"{'Updated' if existing_idx is not None else 'Added'} {entry_id} "
                        f"in {self.doc.name} {self.history_field}"
                    )
                    return True

            except frappe.exceptions.TimestampMismatchError:
                # Race condition detected, retry with backoff
                if attempt < max_attempts - 1:
                    delay = random.uniform(0.1, 0.5) * (2**attempt)  # Exponential backoff
                    time.sleep(delay)
                    # ✅ FIX: Let Frappe handle transaction rollback automatically on exceptions
                    continue
                else:
                    frappe.log_error(
                        f"Race condition in {self.history_field} for {self.doc.name} after {max_attempts} attempts",
                        "Financial History Race Condition",
                    )
                    return False
            except NON_RESUMABLE_DB_ERRORS:
                # 1213 (at the row lock above, the builder or the write) has already rolled the
                # whole transaction back; a False here let the caller mark the history written
                # and commit over it (#4101). Same contract as #4095 / #3606.
                raise
            except Exception as e:
                reraise_if_job_timeout(e)  # #2235: never turn an RQ job timeout into a result
                frappe.log_error(
                    f"Error updating {self.history_field} for {self.doc.name}: {str(e)}",
                    "Financial History Update Error",
                )
                return False

        return False

    def remove_entry(self, entry_id: str, id_field_name: str = "invoice") -> bool:
        """
        Remove a financial history entry atomically.

        Args:
            entry_id: ID of the entry to remove
            id_field_name: Field name used to identify entries

        Returns:
            bool: Success status
        """
        try:
            self._lock_and_reload()

            # Get current history list
            history_list = getattr(self.doc, self.history_field, []) or []

            # Filter out the entry to remove
            updated_history = []
            removed = False

            for entry in history_list:
                if getattr(entry, id_field_name, None) != entry_id:
                    updated_history.append(entry)
                else:
                    removed = True

            if removed:
                # Remove entry directly from the child table (truly atomic)
                history_list = getattr(self.doc, self.history_field, [])
                for i, entry in enumerate(history_list):
                    if getattr(entry, id_field_name, None) == entry_id:
                        # Remove the specific entry without touching others
                        history_list.pop(i)
                        break

                # Save changes
                success = self._save_with_retry()
                if success:
                    frappe.logger("financial_history").info(
                        f"Removed {entry_id} from {self.doc.name} {self.history_field}"
                    )
                return success

            return True  # Entry wasn't found, consider it successful

        except NON_RESUMABLE_DB_ERRORS:
            raise  # #4101
        except Exception as e:
            reraise_if_job_timeout(e)  # #2235: never turn an RQ job timeout into a result
            frappe.log_error(
                f"Error removing {entry_id} from {self.history_field}: {str(e)}",
                "Financial History Removal Error",
            )
            return False

    def update_entry_field(
        self, entry_id: str, field_updates: Dict[str, Any], id_field_name: str = "invoice"
    ) -> bool:
        """
        Update specific fields in an existing entry.

        Args:
            entry_id: ID of the entry to update
            field_updates: Dictionary of field names and values to update
            id_field_name: Field name used to identify entries

        Returns:
            bool: Success status
        """
        try:
            child_doctype = self._resolve_child_doctype()
            if not child_doctype:
                return False
            field_updates = self._drop_unknown_fields(child_doctype, field_updates, entry_id)
            if field_updates is None:
                return False

            self._lock_and_reload()
            history_list = getattr(self.doc, self.history_field, []) or []

            # Find and update the entry
            updated = False
            for entry in history_list:
                if getattr(entry, id_field_name, None) == entry_id:
                    for field_name, field_value in field_updates.items():
                        setattr(entry, field_name, field_value)
                    updated = True
                    break

            if updated:
                success = self._save_with_retry()
                if success:
                    frappe.logger("financial_history").info(
                        f"Updated fields {list(field_updates.keys())} for {entry_id} "
                        f"in {self.doc.name} {self.history_field}"
                    )
                return success

            return False  # Entry not found

        except NON_RESUMABLE_DB_ERRORS:
            raise  # #4101
        except Exception as e:
            reraise_if_job_timeout(e)  # #2235: never turn an RQ job timeout into a result
            frappe.log_error(
                f"Error updating {entry_id} fields in {self.history_field}: {str(e)}",
                "Financial History Field Update Error",
            )
            return False

    def _lock_and_reload(self):
        """Lock the owner row and re-read it AND its child tables as committed (#4597).

        Every writer of the history table goes through this one helper, before it reads the rows
        it will rewrite. `update_child_table` deletes every row the in-memory list lacks, so the
        list must be the latest committed one.

        A plain `SELECT ... FOR UPDATE` on the owner followed by a plain `reload()` is NOT enough.
        MariaDB runs at REPEATABLE READ and a plain SELECT reads the snapshot fixed by the job's
        FIRST consistent read; a job whose snapshot predates another job's commit gets the lock
        but still reloads the old rows, and its write then drops the other job's row. A LOCKING
        read returns the latest committed version whatever the snapshot, so the reload runs with
        `flags.for_update`: Frappe then appends FOR UPDATE to the parent read and to every child
        table read.

        The table comes from the document, not from this class's name: the Mollie webhook builds
        the manager with a Donor, and a hard-coded `tabMember` lock matched zero rows there and
        silently locked nothing (#424). Reloading by `doc.doctype` keeps that.
        """
        had_flag = self.doc.flags.for_update
        self.doc.flags.for_update = True
        try:
            self.doc.reload()
        finally:
            self.doc.flags.for_update = had_flag

    def _resolve_child_doctype(self):
        """The child doctype behind `self.history_field`, or None if it is not a table.

        Resolved BEFORE the row lock is taken: a manager built with a misspelt
        `history_field_name` can never write anything and should not hold a lock
        while finding that out.

        Callers treat None as a hard failure. An earlier version treated it as
        "nothing to check against" and passed, which made the field filter below
        fail OPEN on the exact typo class it exists to catch -- measured, with a
        control: `history_field_name="payment_histroy"` accepted an entry of pure
        nonsense while `"payment_history"` refused the same entry.
        `history_field_name` is a bare string literal at every call site
        (`webhook_wrapper_service_unified.py:2774` passes "donor_history"), so that
        is a live shape, not a hypothetical.
        """
        table_field = self.doc.meta.get_field(self.history_field)
        child_doctype = table_field.options if table_field else None
        if child_doctype:
            return child_doctype

        frappe.log_error(
            title="Financial History Unknown Table",
            message=(
                f"{self.doc.doctype} {self.doc.name} has no child table "
                f"{self.history_field!r}; nothing can be written to it."
            ),
        )
        return None

    def _drop_unknown_fields(self, child_doctype, entry_data, entry_id):
        """Strip keys the child doctype does not have, loudly. None == unwritable.

        Frappe drops an unknown key silently -- `append()` and `setattr` put it on
        the Python object, it never reaches `get_valid_dict()`, and no column
        exists -- so a misspelt or copy-pasted key is lost with no error at all.
        That is #465: the Mollie donation writer set `mollie_payment_id`,
        `journal_entry` and `payment_type` on `Member Payment History`, none of
        which exist, for as long as the code had been there.

        STRIP AND CONTINUE, not refuse. Refusing was the first version of this and
        it was wrong. An unknown key is unstorable by definition, so refusing
        converts "lose one field" into "lose the whole row" -- and on the Mollie
        donation path a False becomes `status: "error"`, which
        `verenigingen_payments/mollie/api/unified_payment_api.py:85` turns into
        HTTP 500 under the comment "Trigger Mollie retry". A schema typo is the
        most permanent refusal there is, so every re-delivery for the next ~26h
        would hit the identical refusal and write another Error Log row. The
        webhook service already excludes permanent refusals from the retry ladder
        for exactly this reason (its `not activation.get("permanent")` branch); a
        new guard should not walk into it.

        Loudness comes from the Error Log instead, which the harness already
        watches (`ErrorLogGuardMixin`; `VERENIGINGEN_FAIL_ON_ERROR_LOG=1` turns any
        Error Log written during a test into a failure). CI is the gate, not
        production traffic.

        SCOPE, narrowly: this covers writers that go through this manager. It is
        NOT every writer that touches these tables -- eight production sites call
        `doc.append(<history table>, ...)` directly and are invisible here, three
        of them carrying this very defect. All eight are enumerated in #712. Had
        the Mollie donation writer used `member.append(...)`, as its own file's
        siblings do, this guard would not have caught #465 either.
        """
        known = {df.fieldname for df in frappe.get_meta(child_doctype).fields if df.fieldname}
        unknown = sorted(k for k in entry_data if k not in known and k not in _STD_ROW_FIELDS)
        if not unknown:
            return entry_data

        kept = {k: v for k, v in entry_data.items() if k not in unknown}
        # Keyword arguments, and title first: `frappe.log_error(title, message)` puts
        # arg 1 in `Error Log.method` and arg 2 in `Error Log.error` -- measured, not
        # read. The sibling calls in this module pass them the other way round, which
        # files the whole message as the title; that is #485's class, not fixed here.
        frappe.log_error(
            title="Financial History Unknown Field",
            message=(
                f"{child_doctype} has no field(s) {unknown}; they were DROPPED from "
                f"entry {entry_id} for {self.doc.doctype} {self.doc.name} "
                f"{self.history_field}. Frappe would have dropped them silently. "
                f"Kept: {sorted(kept)}"
            ),
        )
        return kept or None

    def _trim_history(self):
        """Trim history to max entries, keeping newest entries.

        With a date_field and sort_by_date the persisted order is also made
        deterministic: oldest first by (date, id), whatever order rows were
        drained in (#3240, #3973). Without sort_by_date rows are left in place
        until the cap is exceeded, and then only the oldest are dropped (#3437).
        """
        history_list = getattr(self.doc, self.history_field, [])

        if (self.date_field and self.sort_by_date) or len(history_list) > self.max_entries:
            kept = self._newest_entries(history_list)

            # Clear and rebuild. Appending an existing child keeps its old idx
            # while a new row gets len+1, so renumber or two rows share an idx.
            setattr(self.doc, self.history_field, [])
            for position, entry in enumerate(kept, start=1):
                row = self.doc.append(self.history_field, entry)
                row.idx = position

    def _newest_entries(self, history_list):
        """The `max_entries` rows to keep.

        Without a date_field the list order is trusted (oldest first, rows are appended,
        #3973), so the newest N are the LAST N. Drain order is not row date, which is why
        the factories all pass a date_field (#3240).
        With one, rows are ranked by date (missing = oldest) and then by the id
        column, so a date tie never depends on which row was drained first.
        """
        if not self.date_field:
            return list(history_list[-self.max_entries :])

        def rank(entry):
            own_date = getattr(entry, self.date_field, None)
            ranked_date = self.rank_date_of(entry) if self.rank_date_of else own_date
            return payment_history_rank_key(ranked_date, own_date, getattr(entry, self.id_field, None))

        newest = sorted(history_list, key=rank, reverse=True)[: self.max_entries]
        if self.sort_by_date:
            return list(reversed(newest))  # the newest N, oldest first (#3973)
        # Drop only the oldest rows; survivors keep the order their writer gave
        # them. fee_change_history is appended oldest-first and read as
        # history[-1] = latest, so re-sorting it broke those readers (#3437).
        kept_ids = {id(entry) for entry in newest}
        return [entry for entry in history_list if id(entry) in kept_ids]

    def _has_invalid_chapter_references(self) -> bool:
        """True when the owning doc has a chapter history row whose Chapter no longer exists.

        Donor (and any other owner without that table) has no chapter history.
        """
        if getattr(self.doc, "chapter_membership_history", None) is None:
            return False
        from verenigingen.services.chapter.chapter_reference_manager import ChapterReferenceManager

        return ChapterReferenceManager(self.doc).has_invalid_chapter_references()

    def _save_with_retry(self, max_retries: int = 3) -> bool:
        """
        Save the owning document with retry logic and proper flags.
        Uses targeted child table updates to avoid unnecessary validation.

        Args:
            max_retries: Maximum retry attempts

        Returns:
            bool: Success status
        """
        for retry in range(max_retries):
            try:
                # Suppress version tracking for history table cleanup
                # These are maintenance operations, not meaningful changes to track
                self.doc.flags.ignore_version = True

                # Use Frappe's native update_child_table() - no timestamp conflicts!
                #
                # Deliberately does NOT commit. This runs in ordinary request and
                # hook context -- the financial-history batch queue is drained
                # INLINE from add_invoice_to_payment_history(), and the fee-change
                # recorder reaches this from a document save. A transaction-wide
                # commit here flushed whatever the caller had half-finished, and
                # took every savepoint with it (MariaDB discards them all on
                # commit), so FinancialHistoryBatchProcessor's per-member scoped
                # rollback silently became a no-op and its RELEASE raised 1305.
                #
                # Durability belongs to the owning request or scheduled job, which
                # commits at its own boundary. The one caller that wanted it sooner
                # -- bulk_invoice_generation_service, a scheduler job that already
                # committed its invoices before writing history -- now commits for
                # itself, where the decision is visible. #411.
                #
                # TRADE-OFF, stated because it is not free: add_or_update_entry takes
                # `SELECT ... FOR UPDATE` on the owning document's row, and a row lock lives
                # until the transaction ends. That commit used to release it on the
                # spot; without it the lock is held for the rest of the caller's
                # request. That is the correct transactional semantic -- you cannot
                # hold a lock for consistency AND release it early without ending the
                # transaction -- but it is longer contention than before, so a caller
                # that loops over many members must commit per member rather than
                # once at the end. bulk_update_payment_history does exactly that, and
                # says so. The one inner commit still left on this path is #421.
                self.doc.update_child_table(self.history_field)
                return True

            except NON_RESUMABLE_DB_ERRORS:
                # Never retried in place: 1213 discarded the savepoints, 1205 left the unit of
                # work half-applied (#4101).
                raise
            except Exception as e:
                reraise_if_job_timeout(e)  # #2235: never turn an RQ job timeout into a result
                # #2931: a chapter-reference failure is recognised by the exception TYPE
                # plus the data (a history row whose Chapter no longer exists), never by the
                # message: Frappe translates it per user language and orders the parent's dead
                # links before the rows', so the old "Could not find Row"/"Chapter:" substring
                # test silently never fired under nl.
                error_str = str(e)
                if type(e) is frappe.LinkValidationError and self._has_invalid_chapter_references():
                    # This is a chapter reference validation error
                    # Log it specifically and delegate cleanup to dedicated manager
                    frappe.log_error(
                        f"Chapter reference validation error for {self.doc.name}: {error_str}. "
                        f"This suggests invalid chapter references in chapter_membership_history.",
                        "Financial History Chapter Validation Error",
                    )

                    # Try to clean up invalid chapter references if this is not the last retry
                    if retry < max_retries - 1:
                        # Use dedicated chapter reference manager
                        from verenigingen.services.chapter.chapter_reference_manager import (
                            ChapterReferenceManager,
                        )

                        chapter_manager = ChapterReferenceManager(self.doc)
                        removed_count = chapter_manager.cleanup_invalid_chapter_references()

                        if removed_count > 0:
                            frappe.logger().info(
                                f"Chapter cleanup removed {removed_count} invalid references for {self.doc.name}"
                            )

                        time.sleep(0.1 * (retry + 1))
                        # ✅ FIX: Let Frappe handle transaction rollback automatically on exceptions
                        continue
                    else:
                        return False

                elif retry < max_retries - 1:
                    time.sleep(0.1 * (retry + 1))  # Progressive delay
                    # ✅ FIX: Let Frappe handle transaction rollback automatically on exceptions
                    continue
                else:
                    # Truncate error message to prevent cascading truncation errors
                    error_msg = str(e)
                    truncated_error = (error_msg[:50] + "...") if len(error_msg) > 50 else error_msg
                    frappe.log_error(
                        f"Save failed for {self.doc.name} after {max_retries} retries: {truncated_error}",
                        "Financial History Save Error",
                    )
                    return False

        return False


def get_payment_history_manager(member_doc) -> MemberFinancialHistoryManager:
    """Factory function for payment history manager."""
    return MemberFinancialHistoryManager(
        member_doc,
        "payment_history",
        max_entries=get_max_payment_history_entries(),
        date_field="posting_date",
        sort_by_date=True,
        rank_date_of=_payment_history_row_rank_date,
    )


def get_expense_history_manager(member_doc) -> MemberFinancialHistoryManager:
    """Factory function for expense history manager."""
    return MemberFinancialHistoryManager(
        member_doc, "volunteer_expenses", max_entries=30, date_field="posting_date", id_field="expense_claim"
    )


def get_fee_change_history_manager(member_doc) -> MemberFinancialHistoryManager:
    """Factory function for fee change history manager."""
    # change_date is a Datetime and getdate() truncates it, so it is also the
    # tie-break id: two changes on one day rank by their full timestamp (#3437).
    return MemberFinancialHistoryManager(
        member_doc,
        "fee_change_history",
        max_entries=50,
        date_field="change_date",
        id_field="change_date",
    )


def get_donor_history_manager(donor_doc) -> MemberFinancialHistoryManager:
    """Factory function for the Donor's donor_history (Mollie webhook path)."""
    return MemberFinancialHistoryManager(
        donor_doc,
        "donor_history",
        max_entries=30,
        date_field="donation_date",
        id_field="donation_reference",
    )
