# Copyright (c) 2025, Frappe Technologies and contributors
# For license information, please see license.txt

"""
MemberImportService - Service for creating/updating members during CSV import.

Extracts core member creation and update logic from MijnRood CSV Import DocType
into a dedicated service for better separation of concerns and testability.

Usage:
    from verenigingen.services.import.member_import_service import (
        get_member_import_service,
    )

    service = get_member_import_service()
    result, member_name = service.create_or_update_member(
        row_data={"first_name": "John", ...},
        import_doc_name="MEMBER-IMPORT-2025-00001",
    )
"""

import re
import time
from contextlib import contextmanager
from typing import Any, Dict, Generator, NamedTuple, Optional, Tuple

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate, today

from verenigingen.services.infrastructure.base_service import StatelessService
from verenigingen.services.member.member_lookup_service import get_member_lookup_service
from verenigingen.utils.csv.data_transformers import read_phone_cell
from verenigingen.utils.csv_import_processor import ensure_bulk_import_members_set
from verenigingen.utils.member_import_provenance import mark_member_imported
from verenigingen.utils.safe_member_optimizer import safe_member_optimizer
from verenigingen.utils.status_transition_guard import (
    MEMBER_CSV_IMPORT,
    mark_doc_in_status_flow,
    server_context,
)
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, rollback_to_savepoint
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout

# Advisory lock configuration defaults (can be overridden via site_config)
# To override, add to site_config.json:
#   "member_import_lock_timeout": 15,
#   "member_import_lock_retries": 5,
#   "member_import_lock_base_delay": 1.0
_DEFAULT_LOCK_TIMEOUT_SECONDS = 10
_DEFAULT_LOCK_MAX_RETRIES = 3
_DEFAULT_LOCK_RETRY_BASE_DELAY = 0.5


def _get_lock_config() -> tuple:
    """Get lock configuration from site_config with fallbacks to defaults.

    Returns:
        Tuple of (timeout_seconds, max_retries, base_delay)
    """
    site_config = frappe.get_site_config()
    timeout = site_config.get("member_import_lock_timeout", _DEFAULT_LOCK_TIMEOUT_SECONDS)
    retries = site_config.get("member_import_lock_retries", _DEFAULT_LOCK_MAX_RETRIES)
    base_delay = site_config.get("member_import_lock_base_delay", _DEFAULT_LOCK_RETRY_BASE_DELAY)
    return (timeout, retries, base_delay)


# Module-level constants for backward compatibility (read from site_config at import time)
# Note: For dynamic config, use _get_lock_config() instead
LOCK_TIMEOUT_SECONDS = _DEFAULT_LOCK_TIMEOUT_SECONDS
LOCK_MAX_RETRIES = _DEFAULT_LOCK_MAX_RETRIES
LOCK_RETRY_BASE_DELAY = _DEFAULT_LOCK_RETRY_BASE_DELAY

# Failure statuses keep the "failed" prefix so every
# `status in ("created", "updated")` caller behaves identically, but they carry
# the reason so it reaches the operator. A bare "failed" is what made MijnRood
# Sync Event MR-SYNC-2026-00087 report only "Member update failed" for a
# LinkValidationError that named the exact broken row.
_FAILURE_REASON_MAX_LENGTH = 300


def _failure_status(error: Exception) -> str:
    """Build a 'failed: <reason>' status string from an exception."""
    reason = " ".join(str(error).split())[:_FAILURE_REASON_MAX_LENGTH]
    return f"failed: {reason}" if reason else "failed"


class StatusMeaning(NamedTuple):
    """What a status text of MijnRood means. `termination_type` is None for a member who has not left."""

    status: str
    is_aspirant: bool
    termination_type: Optional[str]


@contextmanager
def _import_save_contexts(member_name):
    """The save of an existing member by an import: fee checks and the application-status default are
    skipped, for that member only. The fee readers honour member_csv_import on its own (a CSV import
    never changes ``dues_rate``), so no second context is entered."""
    with server_context(MEMBER_CSV_IMPORT, subject=member_name):
        yield


class MemberImportService(StatelessService):
    """Service for creating/updating members during CSV import.

    Handles the core member creation and update logic previously embedded
    in the MijnRood CSV Import DocType. This service:

    - Maps CSV row data to Member document fields
    - Determines member status from membership type
    - Handles both creation and update paths with transaction safety
    - Sets appropriate system flags for CSV import context

    Attributes:
        STATUS_MAP: Mapping of membership types to (status, is_aspirant) tuples
        LEFT_STATUSES: Member statuses of who has left, with their termination type
    """

    # Mapping of membership type to (status, is_aspirant)
    STATUS_MAP = {
        "lid": ("Active", False),
        "standard": ("Active", False),
        "aspirant": ("Active", True),
        "overleden": ("Deceased", False),
        "deceased": ("Deceased", False),
        "opgezegd": ("Quit", False),
        "terminated": ("Quit", False),
        "uitgeschreven": ("Quit", False),
        "quit": ("Quit", False),
        "geroyeerd": ("Banned", False),
        "expelled": ("Banned", False),
        "dubbel": ("Rejected", False),
        "geschorst": ("Suspended", False),
        "suspended": ("Suspended", False),
    }

    # What a member who left gets, from the mildest to the strictest, with the termination type that means it
    LEFT_STATUSES = {
        "Quit": "Voluntary",
        "Suspended": "Policy Violation",
        "Banned": "Disciplinary Action",
        "Deceased": "Deceased",
    }

    def __init__(self):
        """Initialize the MemberImportService."""
        super().__init__(service_name="MemberImportService")

    def read_status_text(self, text: str) -> Optional[StatusMeaning]:
        """What a status text of MijnRood means, or None if it is not known.

        The status table in MijnRood Sync Settings decides first, then STATUS_MAP. The table has no member
        status, only whether the member is active and the termination type.
        """
        from verenigingen.mijnrood_sync.field_mapping import get_configured_status

        known = self.STATUS_MAP.get(text.lower().strip())
        configured = get_configured_status(text)
        if configured and configured["is_active"]:
            return StatusMeaning("Active", known[1] if known else "aspirant" in text.lower(), None)
        if configured:
            status = known[0] if known and known[0] in self.LEFT_STATUSES else "Quit"
            termination_type = configured["termination_type"]
            by_type = {"Expulsion": "Banned", **{value: key for key, value in self.LEFT_STATUSES.items()}}
            # The text and the type can each say more than that the member left: 'Geroyeerd' as Administrative
            strictness = list(self.LEFT_STATUSES)
            status = max(status, by_type.get(termination_type, "Quit"), key=strictness.index)
            if not termination_type:
                # The sync uses Administrative for a status without a type too
                termination_type = self.LEFT_STATUSES[status] if known else "Administrative"
            return StatusMeaning(status, False, termination_type)
        if known:
            return StatusMeaning(*known, self.LEFT_STATUSES.get(known[0]))
        if frappe.db.exists("Membership Type", text):
            return StatusMeaning("Active", False, None)
        return None

    def determine_member_status(self, membership_type: Optional[str]) -> Tuple[str, bool]:
        """(status, is_aspirant) for a status text; Active for an empty or unknown one.

        The CSV import refuses a row with an unknown text before it comes here (#4827).
        """
        meaning = self.read_status_text(membership_type) if membership_type else None
        return (meaning.status, meaning.is_aspirant) if meaning else ("Active", False)

    def update_member_fields(
        self,
        member_doc: Document,
        row_data: Dict[str, Any],
        import_doc_name: str,
        create_volunteer_records: bool = False,
    ) -> None:
        """Update member document fields from CSV row data.

        Sets all appropriate fields on the member document and prepares
        temporary data for related record creation (address, Mollie, etc.).

        Args:
            member_doc: Member document to update (new or existing)
            row_data: Dictionary containing CSV row data
            import_doc_name: Name of the import document for tracking
            create_volunteer_records: Whether to create volunteer records
        """
        # Set system flags first to bypass workflow validation
        # The fee-check and status-default shortcuts of an import are server contexts entered around
        # the save (see _import_save_contexts), never attributes of the document.
        member_doc.flags.ignore_workflow = True
        member_doc._skip_workflow_validation = True
        member_doc.flags.ignore_validate = False
        member_doc.flags.ignore_mandatory = False

        # Clear application_id for CSV imported members
        member_doc.application_id = None

        # Set status based on membership type. Without one, a known member keeps the status it has.
        status_text = row_data.get("status_text") or row_data.get("membership_type")
        if (status_text or member_doc.is_new()) and not row_data.get("keep_status"):
            status, is_aspirant = self.determine_member_status(status_text)
            mark_doc_in_status_flow(member_doc, "member_import")
            member_doc.status = status
            member_doc.is_aspirant = 1 if is_aspirant else 0

        # Basic member information
        if row_data.get("member_id"):
            member_doc.member_id = row_data["member_id"]
        if row_data.get("first_name"):
            member_doc.first_name = row_data["first_name"]
        if row_data.get("tussenvoegsel"):
            member_doc.tussenvoegsel = row_data["tussenvoegsel"]
        if row_data.get("last_name"):
            member_doc.last_name = row_data["last_name"]
        if row_data.get("birth_date"):
            member_doc.birth_date = row_data["birth_date"]
        if row_data.get("email"):
            member_doc.email = row_data["email"]
        if row_data.get("contact_number"):
            cleaned_phone, _other_text = read_phone_cell(row_data["contact_number"])
            if cleaned_phone:
                member_doc.contact_number = cleaned_phone
        if row_data.get("member_since"):
            member_doc.member_since = row_data["member_since"]

        # Financial information - IBAN
        if row_data.get("iban"):
            member_doc.iban = row_data["iban"]
            member_doc.payment_method = "Bank Transfer"
            # MijnRood/CSV rows carry an IBAN but no holder, and the holder is mandatory on
            # the IBAN history row an IBAN change writes. Same default as approval (#1988),
            # maintainer ruling 2026-11-04 for #2022; a holder already on the Member is kept.
            from verenigingen.services.member.approval.application_helpers import (
                default_blank_account_holder,
            )

            default_blank_account_holder(member_doc)

        # Handle dues rate
        self._set_dues_rate_fields(member_doc, row_data)

        # Mollie data - store for later Customer update
        if row_data.get("custom_mollie_customer_id") or row_data.get("custom_mollie_subscription_id"):
            member_doc.payment_method = "Mollie"
            member_doc._mollie_data = {
                "custom_mollie_customer_id": row_data.get("custom_mollie_customer_id"),
                "custom_mollie_subscription_id": row_data.get("custom_mollie_subscription_id"),
                "custom_subscription_status": (
                    "active" if row_data.get("custom_mollie_subscription_id") else None
                ),
            }

        # Address data - store for later creation
        if any(row_data.get(field) for field in ["address_line1", "city", "postal_code"]):
            member_doc._pending_address_data = row_data

        # Chapter assignment
        if row_data.get("chapter"):
            chapter_raw = str(row_data["chapter"]).strip()
            chapter_name = chapter_raw.rstrip("*").strip()
            if chapter_name:
                member_doc._pending_chapter_assignment = chapter_name

        # Handle member_since date - preserve oldest date when updating
        self._set_member_since_date(member_doc, row_data)

        # Add import tracking to review_notes
        import_note = f"Imported from Mijnrood CSV (Import: {import_doc_name})"
        if member_doc.review_notes:
            member_doc.review_notes = f"{member_doc.review_notes}\n{import_note}"
        else:
            member_doc.review_notes = import_note

        mark_member_imported(member_doc, "Mijnrood CSV Import", import_doc_name)

        # Volunteering flag
        if create_volunteer_records:
            member_doc.interested_in_volunteering = 1

    @contextmanager
    def _bulk_context(self) -> Generator[None, None, None]:
        """Context manager ensuring bulk operation flags are set and restored.

        This defensive context manager guards against the service being called
        outside of the expected bulk import context. Without these flags:
        - Notifications may spam users during bulk import
        - Version tracking may flood the activity log
        - Chapter events may overflow the event queue

        The context manager:
        1. Saves the previous flag values
        2. Sets the required flags if not already set (with warning)
        3. Restores previous values on exit to avoid side effects

        Usage:
            with self._bulk_context():
                # Bulk operations here
                pass

        Yields:
            None
        """
        required_flags = ["bulk_member_operations", "in_bulk_import"]

        # Save previous values
        previous_values = {}
        flags_were_missing = []

        for flag_name in required_flags:
            previous_values[flag_name] = getattr(frappe.flags, flag_name, None)
            if not previous_values[flag_name]:
                flags_were_missing.append(flag_name)
                setattr(frappe.flags, flag_name, True)

        # Log warning once if any flags were missing
        if flags_were_missing:
            self.logger.warning(
                f"MemberImportService called without bulk context flags: "
                f"{', '.join(flags_were_missing)}. Setting them defensively."
            )

        try:
            yield
        finally:
            # Restore previous values to avoid side effects
            for flag_name, previous_value in previous_values.items():
                if previous_value is None:
                    # Flag didn't exist before, remove it
                    frappe.flags.pop(flag_name, None)
                else:
                    setattr(frappe.flags, flag_name, previous_value)

    def create_or_update_member(
        self,
        row_data: Dict[str, Any],
        import_doc_name: str,
        create_volunteer_records: bool = False,
    ) -> Tuple[str, Optional[str]]:
        """Create or update a member from CSV row data.

        Main entry point for member import. Handles both creation and update
        paths with appropriate transaction safety via savepoints.

        Args:
            row_data: Dictionary containing CSV row data with fields like
                'member_id', 'first_name', 'email', etc.
            import_doc_name: Name of the import document for tracking
            create_volunteer_records: Whether to create volunteer records

        Returns:
            Tuple of (status, member_name_or_none) where:
            - status: 'created', 'updated', 'skipped', or 'failed: <reason>'
              (failures always start with 'failed', so callers can keep testing
              `status in ("created", "updated")`; the reason is appended so it
              reaches the operator instead of being swallowed)
            - member_name_or_none: Member document name or None on failure
        """
        # Use context manager to ensure bulk flags are set and restored
        with self._bulk_context():
            row_num = row_data.get("row_number", "unknown")

            # Check if member exists using cascade lookup (member_id -> email)
            lookup_service = get_member_lookup_service()
            existing_member_doc, matched_strategy = lookup_service.find_member_with_strategy(
                row_data, strategies=lookup_service.MIJNROOD_STRATEGIES
            )

            if existing_member_doc:
                # Log at INFO level for audit trail
                self.logger.info(
                    f"Row {row_num}: Found existing member {existing_member_doc.name} "
                    f"via {matched_strategy.value if matched_strategy else 'unknown'}"
                )
                return self._update_existing_member(
                    existing_member_doc.name,
                    row_data,
                    import_doc_name,
                    create_volunteer_records,
                    row_num,
                )
            else:
                return self._create_new_member(
                    row_data,
                    import_doc_name,
                    create_volunteer_records,
                    row_num,
                )

    def _update_existing_member(
        self,
        member_name: str,
        row_data: Dict[str, Any],
        import_doc_name: str,
        create_volunteer_records: bool,
        row_num: Any,
    ) -> Tuple[str, Optional[str]]:
        """Update an existing member with row data."""
        safe_row = re.sub(r"[^a-zA-Z0-9_]", "", str(row_num)) or "0"
        savepoint_name = f"member_update_{safe_row}_{int(time.time() * 1000)}"

        try:
            frappe.db.savepoint(savepoint_name)

            member = frappe.get_doc("Member", member_name)

            # Log the update
            match_reason = "member_id" if row_data.get("member_id") else "email"
            match_value = row_data.get("member_id") or row_data.get("email")
            self.logger.info(
                f"Updating existing member {member.name} (matched by {match_reason}: {match_value})"
            )

            self.update_member_fields(member, row_data, import_doc_name, create_volunteer_records)
            with _import_save_contexts(member.name):
                member.save()
            frappe.db.commit()

            return "updated", member.name

        except NON_RESUMABLE_DB_ERRORS:
            # 1213/1205: the server has already discarded the transaction,
            # savepoints included. `rollback_to_savepoint` below would raise 1305
            # on top of the real error and REPLACE it (#561) -- re-raising lets
            # the csv import batch loop learn the transaction is gone and abandon
            # the import instead of counting this as one more failed row.
            raise
        except frappe.ValidationError as e:
            rollback_to_savepoint(savepoint_name)
            reraise_if_job_timeout(e)
            self.logger.error(f"Row {row_num}: Update validation error for {member_name} - {str(e)[:200]}")
            # A ValidationError here is frequently about something other than the
            # fields being imported (e.g. a pre-existing broken link elsewhere on
            # the Member), so the reason has to travel back to the caller — and
            # into the Error Log, which this branch used to skip.
            frappe.log_error(
                title=f"CSV Import Update Validation Error Row {row_num}", message=frappe.get_traceback()
            )
            return _failure_status(e), member_name

        except Exception as e:
            rollback_to_savepoint(savepoint_name)
            reraise_if_job_timeout(e)
            self.logger.error(f"Row {row_num}: Update failed for {member_name} - {str(e)[:200]}")
            frappe.log_error(title=f"CSV Import Update Error Row {row_num}", message=frappe.get_traceback())
            return _failure_status(e), member_name

    def _acquire_advisory_lock(self, lock_name: str, row_num: Any) -> bool:
        """Acquire MySQL advisory lock with exponential backoff.

        Args:
            lock_name: Name of the lock to acquire
            row_num: Row number for logging

        Returns:
            True if lock was acquired, False otherwise
        """
        # Get dynamic config (allows runtime override via site_config)
        timeout, max_retries, base_delay = _get_lock_config()
        retries_needed = 0

        for attempt in range(max_retries):
            lock_result = frappe.db.sql(
                "SELECT GET_LOCK(%s, %s) as acquired",
                (lock_name, timeout),
                as_dict=True,
            )
            if lock_result and lock_result[0].acquired == 1:
                # Log contention metric if retries were needed
                if retries_needed > 0:
                    self.logger.info(
                        f"Row {row_num}: Lock acquired after {retries_needed} retries "
                        f"(contention detected for {lock_name})"
                    )
                return True

            retries_needed += 1
            # Exponential backoff: base * 2^attempt (e.g., 0.5s, 1.0s, 2.0s)
            delay = base_delay * (2**attempt)
            self.logger.warning(
                f"Row {row_num}: Lock acquisition attempt {attempt + 1}/{max_retries} "
                f"failed for {lock_name}, retrying in {delay}s"
            )
            time.sleep(delay)

        # Log contention metric on failure
        self.logger.error(
            f"Row {row_num}: Lock contention - failed to acquire {lock_name} "
            f"after {max_retries} attempts (total wait: ~{sum(base_delay * (2**i) for i in range(max_retries)):.1f}s)"
        )
        return False

    def _release_advisory_lock(self, lock_name: str, row_num: Any) -> None:
        """Release MySQL advisory lock with verification.

        Verifies that RELEASE_LOCK returns 1 (success). If it returns 0 or NULL,
        logs a warning as this indicates a potential connection issue.

        Args:
            lock_name: Name of the lock to release
            row_num: Row number for logging
        """
        try:
            release_result = frappe.db.sql(
                "SELECT RELEASE_LOCK(%s) as released",
                (lock_name,),
                as_dict=True,
            )
            if release_result:
                released = release_result[0].released
                if released != 1:
                    # released=0 means lock wasn't held by this connection
                    # released=NULL means lock doesn't exist
                    self.logger.warning(
                        f"Row {row_num}: RELEASE_LOCK returned {released} for {lock_name}. "
                        "This may indicate the lock was released on a different connection "
                        "or the connection changed during the operation."
                    )
        except Exception as e:
            self.logger.error(f"Row {row_num}: Failed to release lock {lock_name}: {e}")

    def _create_new_member(
        self,
        row_data: Dict[str, Any],
        import_doc_name: str,
        create_volunteer_records: bool,
        row_num: Any,
    ) -> Tuple[str, Optional[str]]:
        """Create a new member with row data.

        Uses advisory lock to prevent race conditions when concurrent imports
        try to create the same member simultaneously. The lock acquisition uses
        exponential backoff for resilience under high load.

        Advisory Lock Connection Semantics:
        -----------------------------------
        MySQL GET_LOCK/RELEASE_LOCK are connection-scoped. In Frappe, frappe.db.sql()
        uses the same connection (frappe.local.db) within a request. We verify that
        RELEASE_LOCK returns 1 to detect any connection issues.
        """
        import hashlib

        # Generate lock key from canonical identifier (member_id or email)
        lock_key = row_data.get("member_id") or row_data.get("email", "")
        if lock_key:
            lock_key = str(lock_key)
            # Hash to ensure safe lock name (no special chars, bounded length)
            lock_hash = hashlib.sha256(lock_key.lower().strip().encode()).hexdigest()[:16]
            lock_name = f"member_create_{lock_hash}"
        else:
            # Fallback to row-based lock if no identifier
            lock_name = f"member_create_row_{row_num}_{int(time.time() * 1000)}"

        safe_row = re.sub(r"[^a-zA-Z0-9_]", "", str(row_num)) or "0"
        savepoint_name = f"sp_member_{safe_row}_{int(time.time() * 1000)}"
        lock_acquired = False

        try:
            # Acquire advisory lock with exponential backoff
            lock_acquired = self._acquire_advisory_lock(lock_name, row_num)

            if not lock_acquired:
                # Fail-safe: without a lock, we cannot safely create a member
                # Check if another process already created this member
                lookup_service = get_member_lookup_service()
                existing = lookup_service.find_member(row_data, strategies=lookup_service.MIJNROOD_STRATEGIES)
                if existing:
                    self.logger.info(
                        f"Row {row_num}: Member {existing.name} was created by concurrent process"
                    )
                    return "skipped", existing.name
                # No lock and no existing member - fail to prevent potential duplicate
                # This is fail-safe behavior: better to fail and retry than create duplicates
                self.logger.error(
                    f"Row {row_num}: Lock acquisition failed and no existing member found. "
                    "Failing to prevent potential duplicate creation."
                )
                # Only reachable under concurrency, which makes it the hardest
                # failure to diagnose after the fact — so it must name itself too.
                return "failed: could not acquire the member creation lock", None

            # Re-check if member exists after acquiring lock (TOCTOU prevention)
            # Uses same strategies as initial lookup for consistency
            lookup_service = get_member_lookup_service()
            existing_after_lock = lookup_service.find_member(
                row_data, strategies=lookup_service.MIJNROOD_STRATEGIES
            )
            if existing_after_lock:
                self.logger.info(
                    f"Row {row_num}: Member {existing_after_lock.name} found after lock "
                    "(created by concurrent process)"
                )
                return "skipped", existing_after_lock.name

            # Create savepoint for atomic creation
            frappe.db.savepoint(savepoint_name)

            member = frappe.new_doc("Member")
            self.update_member_fields(member, row_data, import_doc_name, create_volunteer_records)

            member.flags.ignore_validate = False

            # No import context for the insert: the importer sets no dues_rate on a new member (the
            # custom fee travels in csv_import_custom_fee) and the application status takes the same
            # field default as any other insert, so nothing here depends on one.
            member.insert()

            # IMPORTANT: Release lock BEFORE commit to ensure same connection
            #
            # MySQL advisory locks (GET_LOCK/RELEASE_LOCK) are connection-scoped:
            # - RELEASE_LOCK must be called on the SAME connection that called GET_LOCK
            # - If the connection changes between GET_LOCK and RELEASE_LOCK, the lock
            #   will NOT be released (RELEASE_LOCK returns 0 or NULL)
            #
            # Frappe's frappe.db.commit() typically preserves the connection, but to be
            # defensive against any connection pool behavior or future changes, we
            # release the lock while we're certain we're on the same connection that
            # acquired it. The member.insert() has already written to the DB; the
            # commit() just makes it durable.
            #
            # Sequence: GET_LOCK -> insert -> RELEASE_LOCK -> commit
            # This ensures the lock is released even if commit() somehow fails.
            if lock_acquired:
                self._release_advisory_lock(lock_name, row_num)
                lock_acquired = False  # Mark as released so finally doesn't retry

            frappe.db.commit()

            # Add member to bulk import tracking set
            ensure_bulk_import_members_set().add(member.name)

            return "created", member.name

        except NON_RESUMABLE_DB_ERRORS:
            # 1213/1205: the server has already discarded the transaction,
            # savepoints included. `rollback_to_savepoint` below would raise 1305
            # on top of the real error and REPLACE it (#561) -- re-raising lets
            # the csv import batch loop learn the transaction is gone and abandon
            # the import instead of counting this as one more failed row.
            raise
        except (frappe.DuplicateEntryError, frappe.UniqueValidationError) as e:
            # UniqueValidationError is the one that actually fires here:
            # `member_id` is a unique FIELD, and frappe raises DuplicateEntryError
            # only for a primary-key collision. The two are unrelated classes
            # (DuplicateEntryError derives from NameError), so listing only the
            # latter let a member_id collision fall through to the generic
            # `except frappe.ValidationError` branch below and reported the
            # operator a raw exception repr instead of the offending member_id
            # (#699; the sibling importer had the same defect, fixed in #570).
            rollback_to_savepoint(savepoint_name)
            self.logger.warning(f"Row {row_num}: Duplicate member_id {row_data.get('member_id', '')}")
            return "skipped", None

        except frappe.ValidationError as e:
            rollback_to_savepoint(savepoint_name)
            reraise_if_job_timeout(e)
            self.logger.error(f"Row {row_num}: Validation error - {str(e)[:200]}")
            frappe.log_error(
                title=f"CSV Import Validation Error Row {row_num}", message=frappe.get_traceback()
            )
            return _failure_status(e), None

        except Exception as e:
            rollback_to_savepoint(savepoint_name)
            reraise_if_job_timeout(e)
            self.logger.error(f"Row {row_num}: Creation failed - {str(e)[:200]}")
            frappe.log_error(title=f"CSV Import Error Row {row_num}", message=frappe.get_traceback())
            return _failure_status(e), None

        finally:
            # Release lock if still held (e.g., on exception before normal release)
            if lock_acquired:
                self._release_advisory_lock(lock_name, row_num)

    def _set_dues_rate_fields(self, member_doc: Document, row_data: Dict[str, Any]) -> None:
        """Set dues rate related fields on member document."""
        dues_rate = None
        if "dues_rate" in row_data:
            dues_rate = row_data["dues_rate"]
            # Only look up membership type rate if dues_rate is None or empty string
            if dues_rate is None or (isinstance(dues_rate, str) and not dues_rate.strip()):
                membership_type = self._determine_membership_type(row_data)
                try:
                    mt_doc = frappe.get_doc("Membership Type", membership_type)
                    dues_rate = mt_doc.minimum_amount
                    self.logger.info(f"Using membership type '{membership_type}' minimum amount: {dues_rate}")
                except frappe.DoesNotExistError:
                    self.logger.error(f"Membership type '{membership_type}' not found")
                    dues_rate = None

        if dues_rate is not None:
            member_doc.csv_import_custom_fee = dues_rate
            member_doc.csv_import_custom_fee_reason = "MijnRood CSV import"
            member_doc._pending_dues_schedule_data = {
                "dues_rate": dues_rate,
                "payment_period": row_data.get("payment_period"),
                "override_reason": (
                    "Imported from CSV with custom rate"
                    if row_data.get("dues_rate")
                    else "Default membership type rate"
                ),
            }

    def _determine_membership_type(self, row_data: Dict[str, Any]) -> str:
        """Determine membership type for dues lookup."""
        # Default to Regular membership type
        return "Regular"

    def _set_member_since_date(self, member_doc: Document, row_data: Dict[str, Any]) -> None:
        """Set member_since date, preserving oldest date when updating."""
        new_member_since = row_data.get("member_since")
        if new_member_since:
            if member_doc.member_since:
                existing_date = getdate(member_doc.member_since)
                new_date = getdate(new_member_since)
                member_doc.member_since = min(existing_date, new_date)
            else:
                member_doc.member_since = new_member_since
        elif not member_doc.member_since:
            member_doc.member_since = today()


# Module-level singleton accessor
_service_instance: Optional[MemberImportService] = None


def get_member_import_service() -> MemberImportService:
    """Get singleton instance of MemberImportService.

    Returns:
        MemberImportService: The singleton instance
    """
    global _service_instance
    if _service_instance is None:
        _service_instance = MemberImportService()
    return _service_instance
