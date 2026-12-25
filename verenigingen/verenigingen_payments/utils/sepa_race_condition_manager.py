"""
SEPA Race Condition Prevention Manager

This module provides comprehensive race condition prevention for SEPA batch operations,
including distributed locking, transaction isolation, and conflict resolution.

Implements Week 3 Day 1-2 requirements from the SEPA billing improvements project.
"""

import hashlib
import random
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

import frappe
from frappe import _
from frappe.utils import add_to_date, get_datetime, now

from verenigingen.utils.constants import Roles
from verenigingen.utils.error_handling import SEPAError, handle_api_error, log_error
from verenigingen.utils.performance_utils import performance_monitor
from verenigingen.utils.security.api_security_framework import OperationType, critical_api
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout
from verenigingen.verenigingen_payments.utils.mandate_candidates import (
    invoice_to_leave_out,
    left_out_message,
)
from verenigingen.verenigingen_payments.utils.sepa_constants import (
    COLLECTABLE_INVOICE_STATUSES,
    batch_is_submitted,
    non_locking_batch_sql_condition,
)
from verenigingen.verenigingen_payments.utils.shared.backoff import calculate_backoff_delay


@dataclass
class LockInfo:
    """Information about a distributed lock"""

    lock_id: str
    resource: str
    owner: str
    acquired_at: datetime
    expires_at: datetime
    lock_type: str
    metadata: Dict[str, Any]


class SEPADistributedLock:
    """
    Distributed locking system for SEPA operations using database-backed locks

    This system prevents race conditions in batch processing by implementing
    Redis-style distributed locks using Frappe's database infrastructure.
    """

    # Lock types
    BATCH_CREATION_LOCK = "batch_creation"
    INVOICE_PROCESSING_LOCK = "invoice_processing"
    XML_GENERATION_LOCK = "xml_generation"
    BATCH_SUBMISSION_LOCK = "batch_submission"

    # Default timeouts (seconds)
    DEFAULT_TIMEOUT = 300  # 5 minutes
    ACQUISITION_TIMEOUT = 30  # 30 seconds to acquire lock
    HEARTBEAT_INTERVAL = 60  # 1 minute heartbeat

    def __init__(self):
        self.session_id = self._generate_session_id()
        # Table existence is guaranteed by
        # verenigingen.verenigingen_payments.utils.shared.sepa_ops_tables
        # .ensure_sepa_ops_tables(), called from after_install/after_migrate
        # (see #1510). Creating it here via ensure_table_exists() risked two
        # separate failures: an ImplicitCommitError as soon as a caller had a
        # pending write, and ensure_table_exists() rolling back on error --
        # discarding that caller's pending writes entirely.

    def _generate_session_id(self) -> str:
        """Generate unique session ID for this lock instance"""
        timestamp = str(int(time.time() * 1000))
        user = frappe.session.user if frappe.session else "system"
        site = frappe.local.site if frappe.local else "default"
        random_part = str(random.randint(1000, 9999))

        session_data = f"{user}:{site}:{timestamp}:{random_part}"
        return hashlib.sha256(session_data.encode()).hexdigest()[:16]

    @contextmanager
    def acquire_lock(
        self,
        resource: str,
        lock_type: str = None,
        timeout: int = None,
        metadata: Dict[str, Any] = None,
        acquisition_timeout: int = None,
    ):
        """
        Context manager to acquire and release distributed lock

        Args:
            resource: Resource identifier to lock
            lock_type: Type of lock (batch_creation, invoice_processing, etc.)
            timeout: Lock timeout in seconds (how long the lock is held)
            metadata: Additional metadata to store with lock
            acquisition_timeout: How long to keep retrying to acquire the lock
                before giving up. Defaults to ``ACQUISITION_TIMEOUT``. Callers
                that must fail fast on contention can pass a small value.

        Yields:
            LockInfo object if lock acquired successfully

        Raises:
            SEPAError: If lock cannot be acquired
        """
        lock_info = None
        try:
            lock_info = self._acquire_lock_internal(
                resource=resource,
                lock_type=lock_type or self.BATCH_CREATION_LOCK,
                timeout=timeout or self.DEFAULT_TIMEOUT,
                metadata=metadata or {},
                acquisition_timeout=acquisition_timeout,
            )
            yield lock_info

        except Exception:
            if lock_info:
                # Ensure cleanup on error
                self._release_lock_internal(lock_info.lock_id)
            raise

        finally:
            if lock_info:
                self._release_lock_internal(lock_info.lock_id)

    def _acquire_lock_internal(
        self,
        resource: str,
        lock_type: str,
        timeout: int,
        metadata: Dict[str, Any],
        acquisition_timeout: int = None,
    ) -> LockInfo:
        """
        Internal method to acquire distributed lock

        Args:
            resource: Resource to lock
            lock_type: Type of lock
            timeout: Lock timeout in seconds
            metadata: Lock metadata
            acquisition_timeout: How long to keep retrying (defaults to
                ``ACQUISITION_TIMEOUT``).

        Returns:
            LockInfo if lock acquired

        Raises:
            SEPAError: If lock cannot be acquired
        """
        lock_id = self._generate_lock_id(resource, lock_type)
        start_time = time.time()
        attempt = 0
        max_wait = acquisition_timeout if acquisition_timeout is not None else self.ACQUISITION_TIMEOUT

        while time.time() - start_time < max_wait:
            attempt += 1

            try:
                # Clean up expired locks first
                self._cleanup_expired_locks()

                # Try to acquire lock atomically
                acquired_at = get_datetime(now())
                expires_at = acquired_at + timedelta(seconds=timeout)

                # Use INSERT ... ON DUPLICATE KEY UPDATE for atomicity
                frappe.db.sql(
                    """
                    INSERT INTO `tabSEPA_Distributed_Lock`
                    (name, creation, modified, modified_by, owner,
                     lock_id, resource, lock_owner, acquired_at, expires_at,
                     lock_type, metadata, is_active)
                    VALUES (%(name)s, %(now)s, %(now)s, %(user)s, %(user)s,
                            %(lock_id)s, %(resource)s, %(owner)s, %(acquired_at)s, %(expires_at)s,
                            %(lock_type)s, %(metadata)s, 1)
                    ON DUPLICATE KEY UPDATE
                    lock_id = IF(expires_at < %(now)s OR is_active = 0,
                                VALUES(lock_id), lock_id),
                    lock_owner = IF(expires_at < %(now)s OR is_active = 0,
                                   VALUES(lock_owner), lock_owner),
                    acquired_at = IF(expires_at < %(now)s OR is_active = 0,
                                    VALUES(acquired_at), acquired_at),
                    expires_at = IF(expires_at < %(now)s OR is_active = 0,
                                   VALUES(expires_at), expires_at),
                    modified = %(now)s,
                    is_active = IF(expires_at < %(now)s OR is_active = 0, 1, is_active)
                """,
                    {
                        "name": f"SEPA_LOCK_{resource}",
                        "now": acquired_at,
                        "user": frappe.session.user if frappe.session else "system",
                        "lock_id": lock_id,
                        "resource": resource,
                        "owner": self.session_id,
                        "acquired_at": acquired_at,
                        "expires_at": expires_at,
                        "lock_type": lock_type,
                        "metadata": frappe.as_json(metadata),
                    },
                )

                # Check if we got the lock. tabSEPA_Distributed_Lock is a raw
                # table (no registered DocType), so frappe.db.get_value raises
                # "DocType SEPA_Distributed_Lock not found" in v16 — read it with
                # raw SQL instead.
                _rows = frappe.db.sql(
                    """
                    SELECT lock_id, lock_owner, acquired_at, expires_at, is_active
                    FROM `tabSEPA_Distributed_Lock`
                    WHERE name = %s
                    """,
                    (f"SEPA_LOCK_{resource}",),
                    as_dict=True,
                )
                current_lock = _rows[0] if _rows else None

                if (
                    current_lock
                    and current_lock.lock_id == lock_id
                    and current_lock.lock_owner == self.session_id
                    and current_lock.is_active
                ):
                    # Successfully acquired lock
                    frappe.db.commit()

                    return LockInfo(
                        lock_id=lock_id,
                        resource=resource,
                        owner=self.session_id,
                        acquired_at=current_lock.acquired_at,
                        expires_at=current_lock.expires_at,
                        lock_type=lock_type,
                        metadata=metadata,
                    )

                # Lock is held by someone else
                if current_lock and current_lock.is_active:
                    owner_info = current_lock.lock_owner
                    expires_info = current_lock.expires_at

                    frappe.logger().debug(
                        f"Lock acquisition attempt {attempt} failed: "
                        f"resource={resource}, current_owner={owner_info}, "
                        f"expires_at={expires_info}"
                    )

                # Wait with exponential backoff
                wait_time = min(2**attempt * 0.1, 2.0)  # Max 2 seconds
                time.sleep(wait_time)

            except Exception as e:
                reraise_if_job_timeout(e)  # #2112
                frappe.db.rollback()
                frappe.logger().error(f"Lock acquisition error on attempt {attempt}: {str(e)}")

                if attempt >= 3:  # Give up after 3 attempts on errors
                    break

                time.sleep(0.5)

        # Failed to acquire lock
        current_lock_info = self._get_current_lock_info(resource)
        error_msg = (
            f"Failed to acquire lock for resource '{resource}' after {attempt} attempts. "
            f"Lock held by: {current_lock_info.get('lock_owner', 'unknown')} "
            f"since {current_lock_info.get('acquired_at', 'unknown')}"
        )

        raise SEPAError(_(error_msg))

    def _release_lock_internal(self, lock_id: str):
        """
        Release distributed lock

        Args:
            lock_id: Lock ID to release
        """
        try:
            frappe.db.sql(
                """
                UPDATE `tabSEPA_Distributed_Lock`
                SET is_active = 0, modified = %s
                WHERE lock_id = %s AND lock_owner = %s
            """,
                (now(), lock_id, self.session_id),
            )

            frappe.db.commit()

        except Exception as e:
            reraise_if_job_timeout(e)  # #2112
            frappe.logger().error(f"Error releasing lock {lock_id}: {str(e)}")

    def _generate_lock_id(self, resource: str, lock_type: str) -> str:
        """Generate unique lock ID"""
        timestamp = str(int(time.time() * 1000))
        lock_data = f"{resource}:{lock_type}:{self.session_id}:{timestamp}"
        return hashlib.sha256(lock_data.encode()).hexdigest()

    def _cleanup_expired_locks(self):
        """Clean up expired locks"""
        try:
            current_time = now()

            # Mark expired locks as inactive
            frappe.db.sql(
                """
                UPDATE `tabSEPA_Distributed_Lock`
                SET is_active = 0, modified = %s
                WHERE expires_at < %s AND is_active = 1
            """,
                (current_time, current_time),
            )

            # Delete very old inactive locks (older than 24 hours)
            cleanup_time = add_to_date(current_time, seconds=-86400)  # 24 hours ago
            frappe.db.sql(
                """
                DELETE FROM `tabSEPA_Distributed_Lock`
                WHERE modified < %s AND is_active = 0
            """,
                (cleanup_time,),
            )

        except Exception as e:
            reraise_if_job_timeout(e)  # #2112: the acquire loop calls this each attempt
            frappe.logger().warning(f"Lock cleanup error: {str(e)}")

    def _get_current_lock_info(self, resource: str) -> Dict[str, Any]:
        """Get information about current lock on resource"""
        try:
            # Raw table (no registered DocType) -> use raw SQL, not get_value.
            rows = frappe.db.sql(
                """
                SELECT lock_owner, acquired_at, expires_at, lock_type, is_active
                FROM `tabSEPA_Distributed_Lock`
                WHERE name = %s
                """,
                (f"SEPA_LOCK_{resource}",),
                as_dict=True,
            )
            return (rows[0] if rows else {}) or {}
        except Exception:
            return {}

    def force_release_lock(self, resource: str, admin_override: bool = False) -> bool:
        """
        Force release a lock (admin function)

        Args:
            resource: Resource to unlock
            admin_override: Allow admin to force unlock

        Returns:
            True if lock was released
        """
        if not admin_override and Roles.SYSTEM_MANAGER not in frappe.get_roles():
            raise SEPAError(_("Only system managers can force release locks"))

        try:
            frappe.db.sql(
                """
                UPDATE `tabSEPA_Distributed_Lock`
                SET is_active = 0, modified = %s
                WHERE resource = %s AND is_active = 1
            """,
                (now(), resource),
            )

            frappe.db.commit()
            return True

        except Exception as e:
            frappe.logger().error(f"Error force releasing lock for {resource}: {str(e)}")
            return False


class SEPABatchRaceConditionManager:
    """
    Main manager for preventing race conditions in SEPA batch operations

    This class orchestrates distributed locking, transaction isolation,
    and conflict detection for SEPA batch processing.
    """

    def __init__(self):
        self.lock_manager = SEPADistributedLock()
        self.retry_config = {"max_attempts": 3, "base_delay": 1.0, "max_delay": 10.0, "exponential_base": 2.0}

    @performance_monitor(threshold_ms=2000)
    def create_batch_with_race_protection(self, batch_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create SEPA batch with comprehensive race condition protection

        Args:
            batch_data: Batch creation data

        Returns:
            Result dictionary with batch information
        """
        invoice_list = batch_data.get("invoice_list", [])
        if not invoice_list:
            raise SEPAError(_("No invoices provided for batch creation"))

        # Extract invoice names for locking
        invoice_names = [inv.get("invoice") for inv in invoice_list if inv.get("invoice")]
        if not invoice_names:
            raise SEPAError(_("No valid invoice names found"))

        # Create resource identifier for this batch operation
        batch_resource = (
            f"batch_creation_{hashlib.sha256(str(sorted(invoice_names)).encode()).hexdigest()[:16]}"
        )

        # Metadata for lock
        lock_metadata = {
            "batch_date": batch_data.get("batch_date"),
            "batch_type": batch_data.get("batch_type"),
            "invoice_count": len(invoice_names),
            "invoices": invoice_names[:5],  # Store first 5 for debugging
            "user": frappe.session.user if frappe.session else "system",
            "timestamp": now(),
        }

        # Use distributed lock for batch creation
        with self.lock_manager.acquire_lock(
            resource=batch_resource,
            lock_type=SEPADistributedLock.BATCH_CREATION_LOCK,
            timeout=600,  # 10 minutes for batch creation
            metadata=lock_metadata,
        ) as lock_info:
            frappe.logger().info(f"Acquired batch creation lock: {lock_info.lock_id}")

            # Execute batch creation with transaction isolation
            return self._execute_batch_creation_with_isolation(batch_data, invoice_names)

    def _execute_batch_creation_with_isolation(
        self, batch_data: Dict[str, Any], invoice_names: List[str]
    ) -> Dict[str, Any]:
        """
        Execute batch creation with transaction isolation

        Args:
            batch_data: Batch creation data
            invoice_names: List of invoice names

        Returns:
            Result dictionary
        """
        # Neither a SET TRANSACTION ISOLATION LEVEL nor a frappe.db.begin() here.
        #
        # SET TRANSACTION ISOLATION LEVEL is only legal with no transaction open,
        # and there is ALWAYS one open: frappe.db.commit() is `COMMIT` followed by
        # `begin()` (frappe/database/database.py), so even the distributed-lock
        # acquisition immediately above leaves a fresh transaction running. It
        # raised MySQL 1568 "Transaction characteristics can't be changed while a
        # transaction is in progress" on every call, and @handle_api_error on the
        # public entry point turned that into a generic failure response.
        #
        # Nothing is lost: phantom reads are prevented by the SELECT ... FOR UPDATE
        # in _lock_invoices_for_processing below, which is the real serialisation
        # mechanism. The commit()/rollback() on the exit paths still bracket the
        # work and release the row locks.
        try:
            # Step 1: Lock invoice records to prevent concurrent access
            locked_invoices = self._lock_invoices_for_processing(invoice_names)

            # Step 2: Validate invoice availability and state
            validation_result = self._validate_invoice_availability(locked_invoices, batch_data)

            if not validation_result["valid"]:
                frappe.db.rollback()
                return {
                    "success": False,
                    "errors": validation_result["errors"],
                    "message": "Invoice validation failed",
                }

            # Step 3: Check for conflicts with existing batches
            conflict_result = self._detect_batch_conflicts(invoice_names, batch_data)

            if conflict_result["conflicts"]:
                frappe.db.rollback()
                return {
                    "success": False,
                    "errors": [f"Conflicts detected: {'; '.join(conflict_result['conflicts'])}"],
                    "message": "Batch conflicts detected",
                }

            # Step 4: Create the batch document with its invoice rows. The rows
            # must be in place BEFORE insert(): Direct Debit Batch validation
            # rejects a batch with none ("No invoices added to batch"), so the old
            # insert-then-link order could never succeed.
            left_out = validation_result["left_out"]
            batch_doc = self._create_batch_document(
                batch_data, validation_result["validated_invoices"], left_out
            )

            # Commit transaction
            frappe.db.commit()

            frappe.logger().info(
                f"Successfully created batch {batch_doc.name} with {len(validation_result['validated_invoices'])} invoices"
            )

            return {
                "success": True,
                "batch_name": batch_doc.name,
                "batch_id": batch_doc.name,
                "total_amount": batch_doc.total_amount,
                "invoice_count": len(validation_result["validated_invoices"]),
                "left_out": left_out,
                "message": f"Batch created successfully with {len(validation_result['validated_invoices'])} "
                f"invoices. {left_out_message(left_out)}".strip(),
            }

        except NON_RESUMABLE_DB_ERRORS:
            # #958: a 1213/1205 here must reach `handle_api_error` (on the public
            # `create_sepa_batch_with_race_protection` endpoint) as itself, not as a
            # SEPAError -- that decorator has a dedicated guard which re-raises a
            # non-resumable DB error instead of returning it as an ordinary
            # OperationResult.fail(...), specifically so the request cannot reach its
            # success path and commit half-applied work (#481). A SEPAError is a
            # VerenigingenException, which that guard cannot distinguish from an
            # ordinary batch-validation failure.
            frappe.db.rollback()
            raise
        except Exception as e:
            frappe.db.rollback()
            error_msg = f"Batch creation failed: {str(e)}"
            log_error(
                e,
                context={"batch_data": batch_data, "invoice_count": len(invoice_names)},
                module="sepa_race_condition_manager",
            )

            raise SEPAError(_(error_msg))

    def _lock_invoices_for_processing(self, invoice_names: List[str]) -> List[Dict[str, Any]]:
        """
        Lock invoices for processing using SELECT FOR UPDATE

        Args:
            invoice_names: List of invoice names to lock

        Returns:
            List of locked invoice records
        """
        try:
            locked_invoices = frappe.db.sql(
                """
                SELECT
                    si.name,
                    si.status,
                    si.outstanding_amount,
                    si.docstatus,
                    si.currency,
                    si.member,
                    si.membership,
                    -- Aliased explicitly: this is a Link to Membership Dues
                    -- Schedule, NOT to Membership. It used to be selected as
                    -- `membership`, which shadowed the real si.membership column
                    -- and fed a dues-schedule name into a Link->Membership field.
                    -- si.membership itself is populated on 0 of 1927 submitted
                    -- unpaid invoices measured on veg11 (#1249, 2026-09-22), so
                    -- it cannot be relied on either -- see
                    -- _attach_resolved_membership below, which resolves the real
                    -- Membership from THIS column instead.
                    si.membership_dues_schedule_display as dues_schedule,
                    si.posting_date,
                    si.due_date
                FROM `tabSales Invoice` si
                WHERE si.name IN %(invoices)s
                AND si.docstatus = 1
                FOR UPDATE
            """,
                {"invoices": invoice_names},
                as_dict=True,
            )

            self._attach_resolved_membership(locked_invoices)
            return locked_invoices

        except NON_RESUMABLE_DB_ERRORS:
            # #958: this is the SELECT ... FOR UPDATE that actually contends for row
            # locks, so it is the most likely site in the batch-creation path for a
            # real 1213/1205. Let it propagate as itself -- see the matching guard
            # in _execute_batch_creation_with_isolation for why the type must survive.
            raise
        except Exception as e:
            raise SEPAError(_(f"Failed to lock invoices for processing: {str(e)}"))

    @staticmethod
    def _attach_resolved_membership(locked_invoices: List[Dict[str, Any]]) -> None:
        """Resolve each row's real Membership through its dues schedule (#1249).

        `si.membership` is populated on 0 of 1927 submitted unpaid invoices
        measured on veg11 (read-only production copy, 2026-09-22), so it cannot
        be used as a source. The AUTHORITATIVE link --
        `sepa_batch_ui.create_sepa_batch_validated`'s own description of it, and
        the one `dd_batch_optimizer` and (#1248) `load_unpaid_invoices` already
        use -- is `Membership Dues Schedule.membership`, reached from the
        dues-schedule name this query already selects as `dues_schedule`.

        Deliberately a SEPARATE, non-locking query rather than a JOIN folded
        into the `SELECT ... FOR UPDATE` above: joining would extend the row
        lock to matching `Membership Dues Schedule` rows too, widening the
        serialisation this method exists to provide beyond the Sales Invoice
        rows it is scoped to lock.
        """
        dues_schedule_names = {row["dues_schedule"] for row in locked_invoices if row.get("dues_schedule")}
        if not dues_schedule_names:
            return
        schedules = frappe.get_all(
            "Membership Dues Schedule",
            filters={"name": ["in", list(dues_schedule_names)]},
            fields=["name", "membership"],
        )
        membership_by_schedule = {s.name: s.membership for s in schedules if s.membership}
        for row in locked_invoices:
            row["membership_from_schedule"] = membership_by_schedule.get(row.get("dues_schedule"))

    def _validate_invoice_availability(
        self, locked_invoices: List[Dict[str, Any]], batch_data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Validate that locked invoices are available for batch processing

        Args:
            locked_invoices: List of locked invoice records
            batch_data: Batch creation data

        Returns:
            Validation result
        """
        result = {"valid": True, "errors": [], "validated_invoices": [], "left_out": []}

        invoice_lookup = {inv["name"]: inv for inv in locked_invoices}
        requested_invoices = {inv["invoice"]: inv for inv in batch_data.get("invoice_list", [])}

        # Check each requested invoice
        for invoice_name, invoice_data in requested_invoices.items():
            if invoice_name not in invoice_lookup:
                result["errors"].append(f"Invoice not found or not locked: {invoice_name}")
                continue

            db_invoice = invoice_lookup[invoice_name]

            # Validate currency. SEPA Core Direct Debit is EUR-only (#1218, #1286,
            # #1440). Compare the LOCKED invoice's own currency, not a caller-
            # supplied value: this check exists precisely because callers cannot be
            # trusted to have applied it themselves. `!= "EUR"` (not
            # `currency and currency != "EUR"`) so a blank/None currency is refused
            # rather than falling through as if it were EUR-safe (#1442's lesson).
            invoice_currency = db_invoice.get("currency")
            if invoice_currency != "EUR":
                result["errors"].append(
                    f"Invoice {invoice_name} is not in EUR "
                    f"(currency: {invoice_currency or 'not set'}); "
                    "SEPA Direct Debit only supports EUR"
                )
                continue

            # Validate invoice status
            if db_invoice["status"] not in COLLECTABLE_INVOICE_STATUSES:
                result["errors"].append(
                    f"Invoice {invoice_name} is not unpaid (status: {db_invoice['status']})"
                )
                continue

            # Validate outstanding amount
            expected_amount = float(invoice_data.get("amount", 0))
            actual_amount = float(db_invoice["outstanding_amount"] or 0)

            if abs(expected_amount - actual_amount) > 0.01:  # Allow 1 cent difference
                result["errors"].append(
                    f"Amount mismatch for {invoice_name}: "
                    f"expected {expected_amount}, actual {actual_amount}"
                )
                continue

            stopped = invoice_to_leave_out(
                invoice_name,
                db_invoice.get("member"),
                invoice_data.get("mandate_reference"),
                batch_data.get("batch_date"),
            )
            if stopped:
                result["left_out"].append(stopped)
                continue

            # Invoice is valid. Carry the AUTHORITATIVE, just-validated currency
            # forward rather than trusting invoice_data's own (caller-supplied,
            # possibly absent) "currency" key -- this is what lets
            # _create_batch_document below drop its "or EUR" fallback (#1464).
            validated_invoice = {**invoice_data}
            validated_invoice["currency"] = invoice_currency
            validated_invoice["db_record"] = db_invoice
            result["validated_invoices"].append(validated_invoice)

        if result["left_out"] and (result["errors"] or not result["validated_invoices"]):
            result["errors"].append(left_out_message(result["left_out"]))
        result["valid"] = len(result["errors"]) == 0
        return result

    def _detect_batch_conflicts(self, invoice_names: List[str], batch_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Detect conflicts with existing batches

        Args:
            invoice_names: List of invoice names
            batch_data: Batch creation data

        Returns:
            Conflict detection result
        """
        result = {"conflicts": [], "warnings": []}

        try:
            # Check for invoices already in active batches
            existing_assignments = frappe.db.sql(
                f"""
                SELECT
                    ddi.invoice,
                    ddb.name as batch_name,
                    ddb.status as batch_status,
                    ddb.batch_date
                FROM `tabDirect Debit Batch Invoice` ddi
                JOIN `tabDirect Debit Batch` ddb ON ddi.parent = ddb.name
                WHERE ddi.invoice IN %(invoices)s
                AND ddb.docstatus != 2  -- Not cancelled
                AND NOT {non_locking_batch_sql_condition("ddb")}
                FOR UPDATE
            """,
                {"invoices": invoice_names},
                as_dict=True,
            )

            if existing_assignments:
                for assignment in existing_assignments:
                    result["conflicts"].append(
                        f"Invoice {assignment.invoice} already in batch "
                        f"{assignment.batch_name} (status: {assignment.batch_status})"
                    )

            # Check for batches on the same date
            batch_date = batch_data.get("batch_date")
            if batch_date:
                same_date_batches = frappe.db.sql(
                    """
                    SELECT name, status, submitted_on, total_amount, entry_count
                    FROM `tabDirect Debit Batch`
                    WHERE batch_date = %s
                    AND docstatus != 2
                    AND status NOT IN ('Failed', 'Cancelled')
                """,
                    (batch_date,),
                    as_dict=True,
                )

                if same_date_batches:
                    for existing_batch in same_date_batches:
                        # #774: 'Partially Collected' is unsubmitted the same
                        # way 'Draft'/'Generated' are -- it must still warn
                        # about a same-date collision instead of silently
                        # dropping out of view.
                        if existing_batch.status in [
                            "Draft",
                            "Generated",
                            "Partially Collected",
                        ] and not batch_is_submitted(existing_batch):
                            result["warnings"].append(
                                f"Another batch exists for date {batch_date}: "
                                f"{existing_batch.name} (status: {existing_batch.status})"
                            )

        except Exception as e:
            result["conflicts"].append(f"Error detecting conflicts: {str(e)}")

        return result

    def _create_batch_document(
        self,
        batch_data: Dict[str, Any],
        validated_invoices: List[Dict[str, Any]],
        left_out: Optional[List[Dict[str, str]]] = None,
    ) -> Any:
        """
        Create the Direct Debit Batch document

        Args:
            batch_data: Batch creation data
            validated_invoices: List of validated invoices
            left_out: Invoices left out because of their mandate, for the batch log

        Returns:
            Created batch document
        """
        batch_doc = frappe.new_doc("Direct Debit Batch")
        batch_doc.batch_date = batch_data["batch_date"]
        batch_doc.batch_type = batch_data["batch_type"]
        # The mandatory field is batch_description; `description` is not a field on
        # Direct Debit Batch, so the old assignment was silently dropped and the
        # insert failed its mandatory check.
        batch_doc.batch_description = (
            batch_data.get("batch_description", batch_data.get("description"))
            or f"SEPA Batch {batch_data['batch_date']}"
        )
        # No "or 'EUR'" fallback (#1464): a blank currency here would previously
        # default to EUR-safe rather than refuse. It is not reachable in practice
        # once _validate_invoice_availability has run, since every validated
        # invoice now carries its own already-checked-EUR currency (set there,
        # not trusted from the caller) -- but a blank batch_data["currency"] with
        # no validated invoices at all must still surface as a missing mandatory
        # field rather than silently becoming EUR.
        batch_doc.currency = batch_data.get("currency") or (
            validated_invoices[0].get("currency") if validated_invoices else None
        )
        batch_doc.status = "Draft"

        # Calculate totals
        total_amount = sum(float(inv.get("amount", 0)) for inv in validated_invoices)
        batch_doc.total_amount = total_amount
        batch_doc.entry_count = len(validated_invoices)

        # Invoice rows go on BEFORE insert(): Direct Debit Batch validation
        # rejects a batch with no rows.
        self._append_invoice_rows(batch_doc, validated_invoices)
        if left_out:
            batch_doc.add_to_batch_log(left_out_message(left_out))

        batch_doc.insert()

        # Metadata about race-condition protection, AFTER insert() -- add_comment
        # needs a saved document to reference.
        batch_doc.add_comment(
            "Info",
            f"Batch created with race condition protection. "
            f"Processed {len(validated_invoices)} invoices. "
            f"Session: {self.lock_manager.session_id}",
        )

        return batch_doc

    def _link_invoices_to_batch(self, batch_doc: Any, validated_invoices: List[Dict[str, Any]]):
        """
        Append validated invoices to an ALREADY-SAVED batch document and save it.

        _create_batch_document populates its own rows before insert(), so the
        creation path does not call this. Kept for callers that add rows to an
        existing batch; calling it on a freshly created batch would duplicate
        every row.

        Args:
            batch_doc: Direct Debit Batch document
            validated_invoices: List of validated invoices
        """
        self._append_invoice_rows(batch_doc, validated_invoices)
        batch_doc.save()

    @staticmethod
    def _append_invoice_rows(batch_doc: Any, validated_invoices: List[Dict[str, Any]]):
        """Append invoice child rows to a batch document without saving it."""
        for invoice_data in validated_invoices:
            # member and membership are mandatory on Direct Debit Batch Invoice.
            # Prefer what the caller passed, else fall back to the locked Sales
            # Invoice row (_lock_invoices_for_processing selects all three).
            #
            # membership resolution order, and why (#1249):
            #   1. invoice_data["membership"]     -- caller-supplied, e.g. an
            #      already-resolved sepa_batch_ui.load_unpaid_invoices row.
            #   2. db_record["membership_from_schedule"] -- the AUTHORITATIVE
            #      link (sepa_batch_ui.create_sepa_batch_validated's own
            #      description of it), resolved by
            #      _attach_resolved_membership from the invoice's dues
            #      schedule. Same source dd_batch_optimizer and (#1248)
            #      load_unpaid_invoices already use, so a caller that omits
            #      `membership` gets the same answer those two would give it.
            #   3. db_record["membership"] -- the raw Sales Invoice column.
            #      Kept as a last-resort fallback only: measured on veg11
            #      (2026-09-22), it is populated on 0 of 1927 submitted unpaid
            #      invoices, so in practice this never fires today.
            db_record = invoice_data.get("db_record") or {}
            member = invoice_data.get("member") or db_record.get("member")
            membership = (
                invoice_data.get("membership")
                or db_record.get("membership_from_schedule")
                or db_record.get("membership")
            )
            if not member or not membership:
                # Fail with the field and the invoice named, rather than letting
                # Frappe raise a bare MandatoryError from inside insert().
                missing = ", ".join(n for n, v in (("member", member), ("membership", membership)) if not v)
                raise SEPAError(
                    _(
                        "Invoice {0}: {1} missing. Supply it in invoice_list, or set it on the Sales Invoice."
                    ).format(invoice_data["invoice"], missing)
                )
            # Currency: same EUR-only invariant as _validate_invoice_availability
            # (#1463/#1464), fourth instance of the class -- this method is also
            # reached by _link_invoices_to_batch, which is kept for callers
            # adding rows to an ALREADY-SAVED batch and therefore receives
            # invoice_data dicts _validate_invoice_availability never touched, so
            # nothing upstream guarantees "currency" is present or checked.
            # Refuse here, named, rather than defaulting to "EUR" (the #1464
            # shape) or letting a blank value fall through to a bare
            # MandatoryError from Direct Debit Batch Invoice's `reqd: 1` at
            # save() -- same reasoning as the member/membership check above.
            invoice_currency = invoice_data.get("currency")
            if invoice_currency != "EUR":
                raise SEPAError(
                    _(
                        "Invoice {0}: currency is not EUR (currency: {1}); "
                        "SEPA Direct Debit only supports EUR."
                    ).format(invoice_data["invoice"], invoice_currency or "not set")
                )
            batch_invoice = batch_doc.append("invoices", {})
            batch_invoice.invoice = invoice_data["invoice"]
            batch_invoice.member = member
            batch_invoice.membership = membership
            batch_invoice.amount = invoice_data["amount"]
            batch_invoice.currency = invoice_currency
            batch_invoice.member_name = invoice_data.get("member_name", "")
            batch_invoice.iban = invoice_data.get("iban", "")
            batch_invoice.bic = invoice_data.get("bic", "")
            batch_invoice.mandate_reference = invoice_data.get("mandate_reference", "")
            batch_invoice.status = "Pending"

    @handle_api_error
    def retry_failed_operation(self, operation_func, *args, **kwargs) -> Any:
        """
        Retry failed operations with exponential backoff

        Args:
            operation_func: Function to retry
            *args: Function arguments
            **kwargs: Function keyword arguments

        Returns:
            Operation result
        """
        last_exception = None

        for attempt in range(self.retry_config["max_attempts"]):
            try:
                return operation_func(*args, **kwargs)

            except Exception as e:
                reraise_if_job_timeout(e)  # #2112
                last_exception = e

                if attempt < self.retry_config["max_attempts"] - 1:
                    # Calculate delay with exponential backoff. ``attempt`` is
                    # 0-based here (attempt 0 -> base_delay); the shared helper is
                    # 1-based, so pass ``attempt + 1``. No jitter (matching the
                    # legacy inline math).
                    delay = calculate_backoff_delay(
                        attempt + 1,
                        base_delay=self.retry_config["base_delay"],
                        max_delay=self.retry_config["max_delay"],
                        strategy="exponential",
                        exponential_base=self.retry_config["exponential_base"],
                        jitter_factor=0.0,
                    )

                    frappe.logger().warning(
                        f"Operation failed on attempt {attempt + 1}, "
                        f"retrying in {delay:.2f} seconds: {str(e)}"
                    )

                    time.sleep(delay)
                else:
                    frappe.logger().error(
                        f"Operation failed after {self.retry_config['max_attempts']} attempts: {str(e)}"
                    )

        # All attempts failed
        raise SEPAError(
            _(f"Operation failed after {self.retry_config['max_attempts']} attempts: {str(last_exception)}")
        )


# API Functions


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
@handle_api_error
def create_sepa_batch_with_race_protection(**batch_data) -> Dict[str, Any]:
    """
    API endpoint to create SEPA batch with race condition protection

    Args:
        **batch_data: Batch creation parameters

    Returns:
        Batch creation result
    """
    manager = SEPABatchRaceConditionManager()
    return manager.create_batch_with_race_protection(batch_data)


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
@handle_api_error
def get_batch_lock_status(resource: str) -> Dict[str, Any]:
    """
    Get lock status for a batch resource

    Args:
        resource: Resource identifier

    Returns:
        Lock status information
    """
    lock_manager = SEPADistributedLock()
    lock_info = lock_manager._get_current_lock_info(resource)

    return {"locked": bool(lock_info.get("is_active")), "lock_info": lock_info}


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
@handle_api_error
def force_release_batch_lock(resource: str) -> Dict[str, Any]:
    """
    Force release a batch lock (admin only)

    Args:
        resource: Resource to unlock

    Returns:
        Release result
    """
    if Roles.SYSTEM_MANAGER not in frappe.get_roles():
        raise SEPAError(_("Only system managers can force release locks"))

    lock_manager = SEPADistributedLock()
    success = lock_manager.force_release_lock(resource, admin_override=True)

    return {
        "success": success,
        "message": "Lock released successfully" if success else "Failed to release lock",
    }
