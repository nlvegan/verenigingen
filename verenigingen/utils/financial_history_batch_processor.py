"""
Financial History Batch Processor

Implements 30-second batching for financial history updates to:
- Eliminate database lock contention
- Reduce I/O overhead
- Maintain atomic operations per member
- Provide better error recovery

This replaces immediate processing with intelligent batching.
"""

import time
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Set

import frappe
from frappe.utils import get_datetime, now

from verenigingen.utils.transaction_errors import (
    NON_RESUMABLE_DB_ERRORS,
    release_savepoint_if_present,
    rollback_to_savepoint,
)

# #829: how many times one (member, invoice) update may miss its invoice before
# Member._get_invoice_with_retry gives up and logs it. Counted across drains in
# the queued operation's own data ("attempts").
MAX_MISSING_INVOICE_ATTEMPTS = 3


class FinancialHistoryBatchProcessor:
    """
    Batches financial history updates with 10s processing windows.

    Operations are queued and processed in batches to reduce database
    contention while maintaining per-member atomicity.

    CAVEAT on "per-member atomicity": each member's work is wrapped in a savepoint,
    and since #411 the history manager no longer commits inside it. Since #421
    Member._get_invoice_with_retry no longer commits either: a not-yet-visible
    invoice enqueues a retry job instead (#2527), so the savepoint survives.

    So the guarantee to rely on is still the narrower one, which holds
    unconditionally: a failure never escalates into a transaction-wide rollback of
    other members or of the caller.

    The queues are per PROCESS, so nothing here may rely on a later drain finding
    an entry: a missing invoice is retried by an enqueued job instead (#2527).
    """

    # Class-level batch queues (shared across instances)
    _payment_queue = defaultdict(dict)  # member_name -> {invoice_name: operation_data}
    _expense_queue = defaultdict(dict)  # member_name -> {expense_name: operation_data}
    _last_processed = {}  # queue_type -> timestamp
    # #3426: savepoint name -> queue contents when it opened; see _track_savepoints.
    _savepoint_snapshots = {}
    # Queue contents when tracking was installed on this connection: what a savepoint
    # opened BEFORE the first queued entry (hence untracked) rolls back to.
    _savepoint_baseline = None

    @classmethod
    def queue_payment_operation(cls, member_name: str, invoice_name: str, operation: str, data: dict = None):
        """
        Queue a payment history operation for batched processing.

        Args:
            member_name: Member to update
            invoice_name: Invoice identifier
            operation: 'add_update', 'remove'
            data: Additional operation data
        """
        operation_data = {"operation": operation, "timestamp": now(), "data": data or {}}

        cls._track_savepoints()
        cls._payment_queue[member_name][invoice_name] = operation_data

        frappe.logger("financial_batch").debug(
            f"Queued payment operation {operation} for {member_name}:{invoice_name}"
        )

        # Trigger processing if enough time has passed
        cls._maybe_process_batches()
        cls._ensure_drain_before_commit()

    @classmethod
    def queue_expense_operation(cls, member_name: str, expense_name: str, operation: str, data: dict = None):
        """
        Queue an expense history operation for batched processing.

        Args:
            member_name: Member to update
            expense_name: Expense claim identifier
            operation: 'add_update', 'remove', 'update_payment'
            data: Additional operation data
        """
        operation_data = {"operation": operation, "timestamp": now(), "data": data or {}}

        cls._track_savepoints()
        cls._expense_queue[member_name][expense_name] = operation_data

        frappe.logger("financial_batch").debug(
            f"Queued expense operation {operation} for {member_name}:{expense_name}"
        )

        # Trigger processing if enough time has passed
        cls._maybe_process_batches()
        cls._ensure_drain_before_commit()

    @classmethod
    def _ensure_drain_before_commit(cls):
        """Make sure an entry still held after the 30 s gate is drained at commit (#2746).

        The queues are per PROCESS and the gate only drains when 30 s have passed since the
        previous drain, so an operation queued inside the window is held, and the process
        (request or job) can end before any later call drains it. The */5 cron runs in a
        fresh process with an empty queue and cannot rescue it. ``before_commit`` runs
        inside the owning transaction just before COMMIT, so the drained history rows commit
        with the work that queued them; a rollback drops the callback along with that work.
        """
        if not (cls._payment_queue or cls._expense_queue):
            return
        callbacks = frappe.db.before_commit
        if cls._drain_before_commit not in getattr(callbacks, "_functions", ()):
            callbacks.add(cls._drain_before_commit)
        # #3223: a rollback drops the drain callback above but not the in-memory entries,
        # which would then drain under an unrelated transaction and name rows the
        # rolled-back one created. Frappe runs before_rollback on every full rollback
        # (a rollback to a savepoint does not fire it) and resets it on commit.
        rollbacks = frappe.db.before_rollback
        if cls.reset_queues not in getattr(rollbacks, "_functions", ()):
            rollbacks.add(cls.reset_queues)

    @classmethod
    def _track_savepoints(cls):
        """Undo queued entries together with the savepoint that rolled their rows back (#3426).

        ``rollback(save_point=...)`` runs only ``ROLLBACK TO SAVEPOINT`` and fires no
        callback (frappe documents that rollback watchers cannot see savepoints), so the
        ``before_rollback`` hook of #3223 never runs for it. The only place to see a
        savepoint rolled back from ANY caller (``frappe.database.savepoint`` included) is
        the connection's own ``savepoint`` / ``rollback`` / ``release_savepoint``, so this
        wraps those on the live ``frappe.db`` once, before the first entry is queued on
        it. A savepoint remembers the queue as it was when opened; rolling back to it
        restores that, and anything it did not predate (opened before tracking began)
        restores the baseline taken at install. Raw ``frappe.db.sql("savepoint ...")`` is
        not seen. A rollback that raises (savepoint already gone, 1305) restores nothing.
        """
        db = frappe.db
        # Per-method marker, not a connection flag: tests (and a few fault injectors) swap
        # these attributes and restore the originals, which would silently strip a wrapper.
        missing = [n for n in ("savepoint", "rollback", "release_savepoint") if not cls._is_tracked(db, n)]
        if not missing:
            return
        if len(missing) == 3:
            cls._savepoint_baseline = cls._copy_queues()
        original_savepoint, original_rollback, original_release = (
            db.savepoint,
            db.rollback,
            db.release_savepoint,
        )

        def savepoint(save_point):
            original_savepoint(save_point)
            cls._savepoint_snapshots[save_point] = cls._copy_queues()

        def rollback(*args, save_point=None, **kwargs):
            original_rollback(*args, save_point=save_point, **kwargs)
            if not save_point:
                return  # full rollback: the before_rollback hook already reset the queues
            snapshots = cls._savepoint_snapshots
            if save_point in snapshots:
                # Rolling back to a savepoint discards those opened after it, keeps itself.
                names = list(snapshots)
                for later in names[names.index(save_point) + 1 :]:
                    del snapshots[later]
                cls._restore_queues(snapshots[save_point])
            elif cls._savepoint_baseline is not None:
                cls._restore_queues(cls._savepoint_baseline)

        def release_savepoint(save_point):
            original_release(save_point)
            snapshots = cls._savepoint_snapshots
            if save_point in snapshots:
                names = list(snapshots)
                for released in names[names.index(save_point) :]:
                    del snapshots[released]

        for name, wrapper in (
            ("savepoint", savepoint),
            ("rollback", rollback),
            ("release_savepoint", release_savepoint),
        ):
            if name in missing:
                wrapper._fin_hist_tracked = True
                setattr(db, name, wrapper)

    @staticmethod
    def _is_tracked(db, name):
        return getattr(getattr(db, name), "_fin_hist_tracked", False)

    @classmethod
    def _copy_queues(cls):
        return (
            {member: dict(ops) for member, ops in cls._payment_queue.items()},
            {member: dict(ops) for member, ops in cls._expense_queue.items()},
        )

    @classmethod
    def _restore_queues(cls, snapshot):
        payments, expenses = snapshot
        for queue, saved in ((cls._payment_queue, payments), (cls._expense_queue, expenses)):
            queue.clear()
            for member, ops in saved.items():
                queue[member] = dict(ops)

    @classmethod
    def _drain_before_commit(cls):
        """Fail-soft wrapper: history is a derived record, so a failed drain must not abort
        the caller's COMMIT (``CallbackManager.run`` has no try/except, so a raising callback
        would). A deadlock/timeout still propagates: the transaction is dead anyway."""
        # A commit ends every savepoint (#3426), so none may be rolled back to later.
        cls._savepoint_snapshots.clear()
        try:
            cls.force_process_all()
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception:
            frappe.log_error(
                title="Financial History Drain Before Commit Failed (#2746)",
                message=frappe.get_traceback(),
            )

    @classmethod
    def _maybe_process_batches(cls):
        """Check if it's time to process batches (every 30 seconds)."""
        current_time = get_datetime(now())

        # Process payment batches
        last_payment = cls._last_processed.get("payments")
        if not last_payment or (current_time - get_datetime(last_payment)).total_seconds() >= 30:
            if cls._payment_queue:
                cls._process_payment_batches()
                cls._last_processed["payments"] = now()

        # Process expense batches
        last_expense = cls._last_processed.get("expenses")
        if not last_expense or (current_time - get_datetime(last_expense)).total_seconds() >= 30:
            if cls._expense_queue:
                cls._process_expense_batches()
                cls._last_processed["expenses"] = now()

    @classmethod
    def _process_payment_batches(cls):
        """Process all queued payment operations in batches by member."""
        if not cls._payment_queue:
            return

        # Take snapshot and clear queue atomically
        payment_batches = dict(cls._payment_queue)
        cls._payment_queue.clear()

        processed_count = 0
        error_count = 0

        for member_name, operations in payment_batches.items():
            try:
                # Process all operations for this member atomically
                cls._process_member_payment_batch(member_name, operations)
                processed_count += len(operations)

            except Exception as e:
                error_count += len(operations)
                frappe.log_error(
                    f"Failed to process payment batch for {member_name}: {str(e)}",
                    "Financial History Batch Error",
                )

        frappe.logger("financial_batch").info(
            f"Processed payment batches: {processed_count} operations, {error_count} errors"
        )

    @classmethod
    def _process_expense_batches(cls):
        """Process all queued expense operations in batches by member."""
        if not cls._expense_queue:
            return

        # Take snapshot and clear queue atomically
        expense_batches = dict(cls._expense_queue)
        cls._expense_queue.clear()

        processed_count = 0
        error_count = 0

        for member_name, operations in expense_batches.items():
            try:
                # Process all operations for this member atomically
                cls._process_member_expense_batch(member_name, operations)
                processed_count += len(operations)

            except Exception as e:
                error_count += len(operations)
                frappe.log_error(
                    f"Failed to process expense batch for {member_name}: {str(e)}",
                    "Financial History Batch Error",
                )

        frappe.logger("financial_batch").info(
            f"Processed expense batches: {processed_count} operations, {error_count} errors"
        )

    @classmethod
    def _process_member_payment_batch(cls, member_name: str, operations: Dict[str, Dict]):
        """
        Process all payment operations for a single member atomically.

        This eliminates per-operation database locks by doing all operations
        for a member in one transaction.
        """
        if not frappe.db.exists("Member", member_name):
            # The member was deleted between queueing and this flush -- an expected
            # race, since entries accumulate across jobs within the batching window
            # before one drain processes them all. Not a failure, and it must not
            # reach the except-clause below.
            frappe.logger("financial_batch").info(f"Skipping payment batch for missing member {member_name}")
            return

        # Roll back to a SAVEPOINT, never the whole transaction. A bare
        # frappe.db.rollback() discards every OTHER member already processed in this
        # run plus whatever the caller had in flight -- and the dispatch loop swallows
        # the exception, so the run still reports success.
        #
        # Neither the history manager (#411) nor Member._get_invoice_with_retry
        # (#421; a miss enqueues a retry job, #2527) commits inside this scope. The
        # guarantee: a failure here NEVER escalates beyond the member that caused it.
        #
        # Explicit savepoint rather than the savepoint() context manager, which catches
        # Exception and would swallow the re-raise the caller's error accounting needs.
        sp = "fin_hist_pay_" + frappe.generate_hash(length=10)
        frappe.db.savepoint(sp)
        try:
            # Load member fresh from database to avoid timestamp conflicts
            member = frappe.get_doc("Member", member_name)
            if not member.customer:
                cls._release_savepoint(sp)
                return  # Skip members without customer records

            from verenigingen.utils.member_financial_history_manager import get_payment_history_manager

            manager = get_payment_history_manager(member)

            # Process each operation in the batch
            for invoice_name, op_data in operations.items():
                operation = op_data["operation"]

                if operation == "add_update":
                    # Build invoice entry
                    attempts = (op_data.get("data") or {}).get("attempts", 0)

                    def build_invoice_entry():
                        invoice = member._get_invoice_with_retry(invoice_name, attempts=attempts)
                        if invoice and invoice.customer == member.customer:
                            return member._build_payment_history_entry(invoice)
                        return None

                    manager.add_or_update_entry(invoice_name, build_invoice_entry, "invoice")

                elif operation == "remove":
                    manager.remove_entry(invoice_name, "invoice")

            # No commit: this queue is drained INLINE from
            # add_invoice_to_payment_history(), i.e. hook context, where durability
            # belongs to the request or job that owns the transaction. The history
            # manager one frame down no longer commits either (#411) -- but releasing
            # the savepoint still tolerates it being gone, because the invoice-retry
            # path can commit before we get here.
            cls._release_savepoint(sp)

        except Exception as e:
            # Undo only THIS member's operations; leave siblings and the caller's
            # transaction intact.
            cls._rollback_to_savepoint(sp, member_name)
            raise

    @classmethod
    def _process_member_expense_batch(cls, member_name: str, operations: Dict[str, Dict]):
        """
        Process all expense operations for a single member atomically.
        """
        if not frappe.db.exists("Member", member_name):
            # Same expected race as the payment path, and not a reason to unwind
            # anyone else's work.
            frappe.logger("financial_batch").info(f"Skipping expense batch for missing member {member_name}")
            return

        # Savepoint, never a transaction-wide rollback, and NOT full per-member
        # atomicity -- see _process_member_payment_batch for what that buys.
        sp = "fin_hist_exp_" + frappe.generate_hash(length=10)
        frappe.db.savepoint(sp)
        try:
            # Load member fresh from database to avoid timestamp conflicts

            member = frappe.get_doc("Member", member_name)
            if not hasattr(member, "volunteer_expenses"):
                cls._release_savepoint(sp)
                return  # Skip members without expense capability

            from verenigingen.utils.member_financial_history_manager import get_expense_history_manager

            manager = get_expense_history_manager(member)

            # Process each operation in the batch
            for expense_name, op_data in operations.items():
                operation = op_data["operation"]
                data = op_data.get("data", {})

                if operation == "add_update":
                    # Build expense entry using builder directly (avoids full Member doc dependency)
                    def build_expense_entry():
                        try:
                            from verenigingen.services.volunteer.expense_history_entry_builder import (
                                ExpenseHistoryEntryBuilder,
                            )

                            expense_doc = frappe.get_doc("Expense Claim", expense_name)
                            return ExpenseHistoryEntryBuilder.build_from_expense_doc(expense_doc, member_name)
                        except Exception:
                            return None

                    manager.add_or_update_entry(expense_name, build_expense_entry, "expense_claim")

                elif operation == "remove":
                    manager.remove_entry(expense_name, "expense_claim")

                elif operation == "update_payment":
                    # Update payment fields
                    payment_updates = data.get("payment_updates", {})
                    if payment_updates:
                        manager.update_entry_field(expense_name, payment_updates, "expense_claim")

            cls._release_savepoint(sp)

        except Exception:
            cls._rollback_to_savepoint(sp, member_name)
            raise

    @classmethod
    def force_process_all(cls):
        """Force immediate processing of all queued operations (for testing/shutdown)."""
        if cls._payment_queue:
            cls._process_payment_batches()
        if cls._expense_queue:
            cls._process_expense_batches()

    @staticmethod
    def _release_savepoint(save_point):
        """Release a savepoint, tolerating one that no longer exists.

        Inner code could still end the transaction (the invoice retry used to commit
        between attempts, #421) and MariaDB discards every savepoint when it does, so RELEASE then raises
        1305. The member's work is already durable at that point, so there is
        nothing to release.

        This used to fire on EVERY successful batch, because the history manager
        committed after `update_child_table`. That commit is gone (#411), so a 1305
        here now means some OTHER inner path committed -- which is worth the log
        line rather than being routine noise.
        """
        if not release_savepoint_if_present(save_point):
            # .error(), not .debug(): bare loggers default to ERROR under
            # `bench run-tests`, so a .debug() here would be invisible exactly where
            # it matters. The helper logs the generic fact; this adds the local why.
            frappe.logger("financial_batch").error(
                f"savepoint {save_point} already released by an inner commit "
                "(the invoice-retry path in payment_mixin still has one -- #421)"
            )

    @staticmethod
    def _rollback_to_savepoint(save_point, member_name):
        """Undo only this member's work, and never escalate if that is impossible.

        If inner code committed (see _release_savepoint), the savepoint is gone and
        this raises 1305. Escalating to a bare frappe.db.rollback() is exactly the
        behaviour these handlers exist to avoid -- it would discard every other
        member and the caller's in-flight work -- and it would be useless anyway,
        since the committed rows cannot be rolled back. Report it and let the
        ORIGINAL exception propagate rather than masking it with the 1305.
        """
        # 1213 (deadlock) and 2006 (server gone) reach the helper too, and they are a
        # different situation: the whole transaction is already gone, so continuing to feed
        # members into it would let each one "succeed" against a discarded transaction. The
        # helper re-raises those and swallows only the benign 1305.
        if not rollback_to_savepoint(save_point):
            frappe.logger("financial_batch").error(
                f"Could not roll back to {save_point} for {member_name}. "
                "An inner commit had already made this member's work durable, so there "
                "was nothing scoped left to undo; NOT escalated to a full rollback."
            )

    @classmethod
    def reset_queues(cls):
        """Drop every queued operation without processing it (testing/shutdown).

        The queues are class-level and therefore PROCESS-global: entries outlive the
        transaction that created them. A test whose transaction is rolled back leaves
        entries naming Members that no longer exist, and the next caller to drain the
        queue processes them. Test base classes call this per method so one test's
        residue cannot reach another's flush.
        """
        cls._payment_queue.clear()
        cls._expense_queue.clear()
        cls._savepoint_snapshots.clear()
        cls._savepoint_baseline = cls._copy_queues()

    @classmethod
    def get_queue_status(cls):
        """Get current queue status for monitoring."""
        return {
            "payment_queue_size": sum(len(ops) for ops in cls._payment_queue.values()),
            "expense_queue_size": sum(len(ops) for ops in cls._expense_queue.values()),
            "payment_members": len(cls._payment_queue),
            "expense_members": len(cls._expense_queue),
            "last_processed": dict(cls._last_processed),
        }


def schedule_financial_history_processing():
    """
    Scheduled function to ensure batches are processed regularly.

    Add to hooks.py:
    "cron": {
        "*/30 * * * * *": [  # Every 30 seconds
            "verenigingen.utils.financial_history_batch_processor.schedule_financial_history_processing"
        ]
    }
    """
    try:
        FinancialHistoryBatchProcessor.force_process_all()
    except Exception as e:
        frappe.log_error(f"Scheduled financial history processing failed: {e}")


def validate_donor_history_integrity(donor_names=None):
    """
    Scheduled integrity sweep for ``donor_history`` (#425).

    Before this, ``donor_history`` was one of two history tables (the other is
    ``fee_change_history``) with NO periodic safety net at all. Its writers
    (Donation's ``after_insert``/``on_update`` hooks) ride whatever transaction
    is open, same as ``payment_history`` and ``volunteer_expenses`` -- but
    unlike those two, nothing ever re-checked it, so a write lost to a rolled
    back transaction (an unhandled exception, or any GET request, per
    ``frappe/app.py``) stayed lost forever.

    Calls the existing, already-tested ``DonationHistoryManager.sync_donation_history()``
    (``donation_history_manager.py``) per donor, which rebuilds that donor's
    ENTIRE ``donor_history`` child table from ``Donation`` records -- the
    source of truth -- and commits per donor here, the same scope
    ``sync_all_donor_histories()`` already commits at and for the same reason
    (a lock per donor row, not a durability boundary of its own). This calls
    the manager directly rather than going through that whitelisted endpoint
    so an optional ``donor_names`` can scope the run -- used by tests to
    avoid rewriting every donor on a shared site, and available for chunking
    a production run later. The scheduled entry point always omits it and
    sweeps every donor.

    The rebuild is total (not a diff against a prior snapshot), so one pass catches
    BOTH a missing entry (lost write) and a stale/orphaned entry (the donation was
    later deleted). It only runs for a donor whose history is actually inconsistent:
    ``DonationHistoryManager.donor_history_is_consistent()`` is a read-only check
    built from the same row builder the rebuild uses, so a healthy donor gets no
    write and no Donor Version row (#850; Donor has ``track_changes=1``).
    """
    from verenigingen.utils.donation_history_manager import DonationHistoryManager

    donors = donor_names if donor_names is not None else frappe.get_all("Donor", pluck="name")

    resynced = 0
    unchanged = 0
    errors = 0

    for donor_name in donors:
        try:
            # Read-only check first (#850): a rebuild deletes and re-inserts every child
            # row and Donor has track_changes=1, so rebuilding a consistent donor wrote
            # a Version row per donor per week for nothing.
            if DonationHistoryManager.donor_history_is_consistent(donor_name):
                unchanged += 1
                continue
            result = DonationHistoryManager.sync_donation_history(donor_name)
            if result.get("success"):
                frappe.db.commit()
                resynced += 1
            else:
                frappe.db.rollback()
                errors += 1
                frappe.logger("financial_batch").error(
                    f"Donor history sync reported failure for {donor_name}: {result.get('error')}"
                )
        except Exception as e:
            frappe.db.rollback()
            errors += 1
            frappe.log_error(
                title="Donor History Integrity Sweep Error",
                message=f"Failed to resync donor history for {donor_name}: {e}",
            )

    frappe.logger("financial_batch").info(
        f"Donor history integrity sweep: {resynced} resynced, {unchanged} unchanged, "
        f"{errors} errors, {len(donors)} total"
    )
    return {"total": len(donors), "resynced": resynced, "unchanged": unchanged, "errors": errors}


def validate_fee_change_history_integrity(member_names=None):
    """
    Scheduled integrity sweep for ``fee_change_history`` (#425).

    Fee changes are recorded from several call sites (dues schedule creation,
    cancellation, resumption, and amendment approval), so unlike
    ``payment_history``/``volunteer_expenses``/``donor_history`` there is no
    single doctype whose rows map 1:1 to a fee change. This sweep finds two
    kinds of gap directly in SQL -- a ``Membership Dues Schedule`` with no
    matching ``Member Fee Change History`` row, and an ``Applied``
    ``Contribution Amendment Request`` with no matching row (the latter
    catches members whose ONLY fee-change record is an amendment, with no
    dues schedule of their own to key a sweep off) -- and repairs each by
    calling the "new entry" builders directly.

    Deliberately does NOT call ``MemberHistoryUpdateService.refresh_fee_change_history()``,
    which looked like the obvious reuse (it already reconstructs this same
    picture): its reconciliation path for an EXISTING entry
    (``_process_fee_schedule``'s ``needs_update`` check) compares
    ``existing_entry.reason`` against ``f"Dues schedule: {schedule_name}"`` --
    a string the live writer (``FeeChangeTrackingService``, which writes
    ``f"New schedule - {...}"`` or a custom reason) never actually produces.
    Every pre-existing row therefore looks "stale" and gets overwritten --
    change_date, change_type, reason and changed_by -- silently, on every run.
    Measured on veg11: 560 of 565 rows have ``change_type='New Schedule'``,
    and 476 carry ``reason='MijnRood CSV import'`` -- import provenance a
    single scheduled run of that path would erase. This sweep instead calls
    ``MemberHistoryUpdateService._process_fee_schedule``/``_process_fee_amendments``
    (the same two @staticmethod builders ``refresh_fee_change_history`` uses)
    but ONLY for rows already confirmed missing by the SQL above, passing an
    empty existing-entries map so the "already have one, check if it needs
    updating" branch is structurally unreachable from here. It never rewrites
    a row that already exists.
    """
    from verenigingen.services.member.history.member_history_update_service import (
        MemberHistoryUpdateService,
    )
    from verenigingen.utils.history_manager_utils import safe_child_table_update

    missing_schedules = frappe.db.sql(
        """
        SELECT mds.name AS name, mds.member AS member, mds.schedule_name AS schedule_name,
               mds.dues_rate AS dues_rate, mds.billing_frequency AS billing_frequency,
               mds.creation AS creation
        FROM `tabMembership Dues Schedule` mds
        LEFT JOIN `tabMember Fee Change History` mfch
            ON mfch.dues_schedule = mds.name
        WHERE mds.is_template = 0
          AND mds.member IS NOT NULL AND mds.member != ''
          AND mfch.name IS NULL
        """,
        as_dict=True,
    )

    missing_amendments = frappe.db.sql(
        """
        SELECT car.name AS name, car.member AS member, car.requested_amount AS requested_amount,
               car.current_amount AS current_amount, car.reason AS reason,
               car.applied_date AS applied_date, car.effective_date AS effective_date,
               car.applied_by AS applied_by
        FROM `tabContribution Amendment Request` car
        LEFT JOIN `tabMember Fee Change History` mfch
            ON mfch.amendment_request = car.name
        WHERE car.status = 'Applied'
          AND car.member IS NOT NULL AND car.member != ''
          AND mfch.name IS NULL
        """,
        as_dict=True,
    )

    by_member = defaultdict(lambda: {"schedules": [], "amendments": []})
    for row in missing_schedules:
        if member_names is None or row.member in member_names:
            by_member[row.member]["schedules"].append(row)
    for row in missing_amendments:
        if member_names is None or row.member in member_names:
            by_member[row.member]["amendments"].append(row)

    repaired = 0
    errors = 0
    skipped = 0

    for member_name, gaps in by_member.items():
        if not frappe.db.exists("Member", member_name):
            # The member was deleted after the schedule/amendment that named
            # it -- the same expected race _process_member_payment_batch
            # already tolerates for the batch queues. Not a failure.
            skipped += 1
            continue

        try:
            member_doc = frappe.get_doc("Member", member_name)
            for row in gaps["schedules"]:
                MemberHistoryUpdateService._process_fee_schedule(member_doc, row, None)
            if gaps["amendments"]:
                MemberHistoryUpdateService._process_fee_amendments(member_doc, gaps["amendments"], {})

            result = safe_child_table_update(
                member_doc,
                "fee_change_history",
                justification="Fee change history integrity sweep (#425): repair missing entries",
                doctype_permission="Member:write",
                auto_cleanup=True,
            )
            if result.success:
                frappe.db.commit()
                repaired += 1
            else:
                frappe.db.rollback()
                errors += 1
                frappe.logger("financial_batch").error(
                    f"Fee change history repair failed for {member_name}: {result.errors}"
                )
        except Exception as e:
            frappe.db.rollback()
            errors += 1
            frappe.log_error(
                title="Fee Change History Integrity Sweep Error",
                message=f"Failed to repair fee change history for {member_name}: {e}",
            )

    frappe.logger("financial_batch").info(
        f"Fee change history integrity sweep: {repaired} members repaired, {errors} errors, "
        f"{skipped} skipped (member deleted), {len(by_member)} members with gaps"
    )
    return {
        "members_with_gaps": len(by_member),
        "repaired": repaired,
        "errors": errors,
        "skipped": skipped,
    }


# Convenience functions for immediate use
def queue_payment_update(member_name: str, invoice_name: str, attempts: int = 0):
    """Queue a payment history add/update operation.

    ``attempts`` is how many times this update has already missed its invoice
    (#829); a fresh event leaves it at 0.
    """
    FinancialHistoryBatchProcessor.queue_payment_operation(
        member_name, invoice_name, "add_update", {"attempts": attempts} if attempts else None
    )


def queue_payment_removal(member_name: str, invoice_name: str):
    """Queue a payment history removal operation."""
    FinancialHistoryBatchProcessor.queue_payment_operation(member_name, invoice_name, "remove")


def queue_expense_update(member_name: str, expense_name: str):
    """Queue an expense history add/update operation."""
    FinancialHistoryBatchProcessor.queue_expense_operation(member_name, expense_name, "add_update")


def queue_expense_removal(member_name: str, expense_name: str):
    """Queue an expense history removal operation."""
    FinancialHistoryBatchProcessor.queue_expense_operation(member_name, expense_name, "remove")


def queue_expense_payment_update(member_name: str, expense_name: str, payment_updates: dict):
    """Queue an expense payment status update operation."""
    FinancialHistoryBatchProcessor.queue_expense_operation(
        member_name, expense_name, "update_payment", {"payment_updates": payment_updates}
    )
