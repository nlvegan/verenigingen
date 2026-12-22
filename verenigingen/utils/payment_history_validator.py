#!/usr/bin/env python3
"""
Payment History Validator - Scheduled Task for Data Integrity

This module provides scheduled validation and repair of payment history entries
to ensure invoices generated through bulk operations are properly synced.

Key Features:
- Detects invoices missing from payment history
- Automatically enqueues per-member drain jobs to repair missing entries
- Provides detailed logging and reporting
- Designed to catch edge cases where bulk payment history updates fail
"""

import frappe
from frappe import _
from frappe.utils import add_days, add_to_date, getdate, now_datetime, today

from verenigingen.utils.security.api_security_framework import OperationType, critical_api, high_security_api

# Scan window for the reconciliation (#3190). 90 days covers the longest short
# billing cycle (quarterly) plus a full cycle of grace, so a lost drain after a
# payment on a quarterly invoice is still caught on its next cycle; it was 7.
# Annual invoices outside it are not scanned: the cost is one more row per member
# per period, and no measurement here shows lost drains clustering later.
RECONCILIATION_WINDOW_DAYS = 90

# Upper bound on drain jobs enqueued per hourly run, so a wide window with many
# gaps cannot flood the short queue. The remainder is picked up by later runs
# (most recent invoices first); a drained member stops being a gap.
MAX_MEMBER_DRAINS_PER_RUN = 200

# The System Alert's condition name. create_alert dedups on alert_type alone (#3774), so this
# must name this one condition: the generic "Warning" it replaces would merge unrelated alerts.
PAYMENT_HISTORY_ALERT_TYPE = "PAYMENT_HISTORY_SYNC"


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def validate_and_repair_payment_history():
    """
    Scheduled validation and repair of payment history entries.

    This function:
    1. Checks for recent invoices missing from payment history
    2. Enqueues a per-member drain job (deduplicated by job_id) for each member with a gap
    3. Logs detailed information for monitoring
    4. Returns summary statistics

    Designed to run every few hours as a safety net for the bulk processing system.
    """

    try:
        cutoff_date = add_days(today(), -RECONCILIATION_WINDOW_DAYS)

        # Single batched query: every in-window submitted, member-linked invoice,
        # LEFT JOINed against Member Payment History so "missing from payment
        # history" is a plain NULL check -- no per-invoice get_value/get_doc calls.
        recent_invoices = frappe.db.sql(
            """
            SELECT
                si.name as invoice_name,
                si.customer,
                si.posting_date,
                si.grand_total,
                si.outstanding_amount,
                si.status,
                si.docstatus,
                si.creation,
                si.modified,
                si.custom_coverage_end_date,
                m.name as member_name,
                mph.name as history_row,
                mph.outstanding_amount as history_outstanding,
                mph.status as history_status,
                mph.payment_status as history_payment_status,
                mph.paid_amount as history_paid_amount
            FROM `tabSales Invoice` si
            LEFT JOIN `tabMember` m ON si.customer = m.customer
            LEFT JOIN `tabMember Payment History` mph
                ON mph.parenttype = 'Member'
                AND mph.parent = m.name
                AND mph.invoice = si.name
            WHERE si.creation >= %s
            AND si.docstatus = 1
            AND m.name IS NOT NULL
            ORDER BY si.creation DESC
        """,
            (cutoff_date,),
            as_dict=True,
        )

        frappe.logger("payment_history_validator").info(
            f"Validating payment history for {len(recent_invoices)} recent invoices"
        )

        # Partition on the pre-joined columns -- no further queries needed.
        missing_invoices = _drop_unplaceable_missing([row for row in recent_invoices if not row.history_row])
        stale_invoices = [row for row in recent_invoices if row.history_row and _is_stale_row(row)]
        gap_invoices = missing_invoices + stale_invoices
        validated_count = len(recent_invoices) - len(gap_invoices)

        # Log summary statistics
        frappe.logger("payment_history_validator").info(
            f"Payment history validation: {validated_count} verified, {len(missing_invoices)} missing, "
            f"{len(stale_invoices)} stale"
        )

        # Reconcile against source-of-truth: drive the real drain job once per
        # member with a gap (deduplicated by job_id), instead of the circular
        # member_doc.add_invoice_to_payment_history() re-enqueue, which merely
        # re-queues through the batch processor and always returns True without
        # verifying a row ever lands.
        members_with_gaps = {}
        for invoice_data in sorted(gap_invoices, key=lambda r: r.creation, reverse=True):
            members_with_gaps.setdefault(invoice_data.member_name, invoice_data.customer)

        deferred_members = max(len(members_with_gaps) - MAX_MEMBER_DRAINS_PER_RUN, 0)
        members_with_gaps = dict(list(members_with_gaps.items())[:MAX_MEMBER_DRAINS_PER_RUN])

        success_count = 0
        error_count = 0

        for member_name, customer in members_with_gaps.items():
            try:
                frappe.enqueue(
                    "verenigingen.utils.background_jobs.drain_member_payment_history",
                    queue="short",
                    job_id=f"fin_history_payment_{member_name}",
                    deduplicate=True,
                    member=member_name,
                    customer=customer,
                )

                success_count += 1
                frappe.logger("payment_history_validator").info(
                    f"Queued payment history drain for member {member_name}"
                )

            except Exception as e:
                error_count += 1
                frappe.logger("payment_history_validator").error(
                    f"Failed to queue payment history drain for member {member_name}: {e}"
                )
                frappe.log_error(
                    f"Payment history repair failed for member {member_name}: {str(e)}",
                    "Payment History Validator Error",
                )

        # Create alert if significant issues found
        if len(gap_invoices) > 10:  # Alert threshold
            _create_payment_history_alert(len(gap_invoices), success_count, error_count)

        return {
            "success": True,
            "total_invoices": len(recent_invoices),
            "validated": validated_count,
            "missing_found": len(missing_invoices),
            "stale_found": len(stale_invoices),
            "deferred_members": deferred_members,
            "repaired": success_count,
            "errors": error_count,
            "timestamp": now_datetime(),
        }

    except Exception as e:
        frappe.logger("payment_history_validator").error(f"Payment history validation failed: {e}")
        frappe.log_error(str(e), "Payment History Validator Critical Error")
        return {"success": False, "error": str(e), "timestamp": now_datetime()}


def _drop_unplaceable_missing(missing_rows):
    """Drop 'missing' invoices the trim would drop again (#4568).

    A member at the cap (`get_max_payment_history_entries()`, the one cap the trim and
    the rebuild use, #4547) has had its lowest-ranked rows trimmed away on purpose
    (ranking: payment_history_rank_date, #3240/#4454). A missing invoice that ranks BELOW
    the member's lowest kept row would be inserted and trimmed straight away, so it would
    be re-reported every hour: skip it. One that outranks the lowest kept row is a real
    loss (a failed drain of the newest invoice) and is kept, because the drain would insert
    it and trim the lowest row instead. The cap is read per call so it always equals the
    trim's. One query over the members concerned.
    """
    from verenigingen.utils.member_financial_history_manager import (
        get_max_payment_history_entries,
        payment_history_rank_date,
    )

    members = sorted({row.member_name for row in missing_rows})
    if not members:
        return missing_rows
    cap = get_max_payment_history_entries()
    kept_keys = {}
    for r in frappe.db.sql(
        """
        SELECT parent, invoice, posting_date, coverage_end_date FROM `tabMember Payment History`
        WHERE parenttype = 'Member' AND parent IN %s
        """,
        (members,),
        as_dict=True,
    ):
        kept_keys.setdefault(r.parent, []).append(
            _history_rank_key(
                payment_history_rank_date(r.coverage_end_date, r.posting_date), r.posting_date, r.invoice
            )
        )
    lowest_kept = {m: min(keys) for m, keys in kept_keys.items() if len(keys) >= cap}
    return [
        row
        for row in missing_rows
        if row.member_name not in lowest_kept
        or _history_rank_key(
            payment_history_rank_date(row.custom_coverage_end_date, row.posting_date),
            row.posting_date,
            row.invoice_name,
        )
        > lowest_kept[row.member_name]
    ]


def _history_rank_key(rank_date, own_date, invoice):
    """The trim's sort key (`_newest_entries`): rank date, posting date, then invoice id."""
    return (getdate(rank_date or "1900-01-01"), getdate(own_date or "1900-01-01"), str(invoice or ""))


def _is_stale_row(row):
    """True when an existing history row disagrees with its Sales Invoice (#3190).

    Compares outstanding amount, invoice status and the derived payment status.
    The payment status is derived exactly as the row writer derives it (same
    util, the row's own paid_amount), so an up-to-date row never compares stale.
    """
    from frappe.utils import flt

    from verenigingen.utils import determine_payment_status

    if flt(row.history_outstanding) != flt(row.outstanding_amount):
        return True
    # A row written by the last-resort `_minimal_entry` fallback carries no status at
    # all; comparing it would flag that row stale on every run, forever.
    if row.history_status and row.history_status != (row.status or ""):
        return True
    invoice_shim = frappe._dict(
        docstatus=row.docstatus,
        status=row.status,
        outstanding_amount=flt(row.outstanding_amount),
        grand_total=flt(row.grand_total),
    )
    expected = determine_payment_status(invoice_shim, flt(row.history_paid_amount))
    return (row.history_payment_status or "") != expected


def _create_payment_history_alert(missing_count, repaired_count, error_count):
    """
    Create an alert when significant payment history issues are detected.

    This helps administrators monitor the health of the payment history system.
    """
    try:
        # Check if we have an alert system in place
        if frappe.db.exists("DocType", "System Alert"):
            from verenigingen.verenigingen.doctype.system_alert.system_alert import SystemAlert

            # System Alert has no "subject" field -- only alert_type + message. Put the
            # summary line at the top of message so it is actually persisted and
            # searchable (previously written to a non-existent subject -> dropped).
            message = f"""
Payment History Sync Issues Detected ({missing_count} missing entries)

Payment History Validator found {missing_count} missing entries during scheduled validation.

Repair Results:
- Successfully repaired: {repaired_count}
- Repair errors: {error_count}
- Remaining issues: {missing_count - repaired_count}

This may indicate issues with the bulk invoice generation payment history updates.
Please review the Payment History Validator logs for details.
            """.strip()

            # Through create_alert, not a direct insert: while this alert is open (Active or
            # Acknowledged) the next hourly run re-fires it instead of adding a row (#4331, #3774).
            # LOW is the severity the direct insert got from the field's first Select option.
            # No commit here: the alert is the last write of the hourly job (or of a
            # whitelisted request), which commits at its end. A bare commit made the
            # alert durable at once, so tests could not roll it back (#4218).
            alert = SystemAlert.create_alert(PAYMENT_HISTORY_ALERT_TYPE, "LOW", message)
            if alert is None:
                # create_alert swallows its own failure (and logs it under its own title);
                # without this row staff would not know the integrity alert was not raised (#4238).
                frappe.log_error(
                    title="Payment History Alert Creation Failed",
                    message=(
                        f"Could not create the System Alert for {missing_count} missing payment history "
                        f"entries (repaired {repaired_count}, repair errors {error_count}); "
                        "SystemAlert.create_alert returned None, see its 'Failed to create system alert' "
                        "Error Log row for the cause."
                    ),
                )

    except Exception as e:
        # frappe.logger() goes to a rotating file nobody reads; an Error Log row is what staff see (#4238).
        frappe.log_error(
            title="Payment History Alert Creation Failed",
            message=(
                f"Could not create the System Alert for {missing_count} missing payment history "
                f"entries (repaired {repaired_count}, repair errors {error_count}): {e}\n\n"
                f"{frappe.get_traceback()}"
            ),
        )


@frappe.whitelist()
@high_security_api(operation_type=OperationType.REPORTING)
def get_payment_history_validation_stats():
    """
    Get statistics about payment history validation over the past week.

    Useful for monitoring the effectiveness of the validation system.
    """
    try:
        cutoff_date = add_days(today(), -7)

        # Get total recent invoices
        total_invoices = frappe.db.count(
            "Sales Invoice", filters={"creation": (">=", cutoff_date), "docstatus": 1}
        )

        # Get invoices with member associations
        invoices_with_members = frappe.db.sql(
            """
            SELECT COUNT(*) as count
            FROM `tabSales Invoice` si
            LEFT JOIN `tabMember` m ON si.customer = m.customer
            WHERE si.creation >= %s
            AND si.docstatus = 1
            AND m.name IS NOT NULL
        """,
            (cutoff_date,),
        )[0][0]

        # Get member-linked invoices that have at least one payment history entry
        # in the same period. We count DISTINCT invoices (not raw payment history
        # rows) and require the invoice's customer to map to a Member, so this
        # value is directly comparable to invoices_with_members and the resulting
        # sync_rate can never exceed 100%.
        payment_history_entries = frappe.db.sql(
            """
            SELECT COUNT(DISTINCT si.name) as count
            FROM `tabMember Payment History` mph
            INNER JOIN `tabSales Invoice` si ON mph.invoice = si.name
            INNER JOIN `tabMember` m ON si.customer = m.customer
            WHERE si.creation >= %s
            AND si.docstatus = 1
        """,
            (cutoff_date,),
        )[0][0]

        return {
            "success": True,
            "period_days": 7,
            "total_invoices": total_invoices,
            "invoices_with_members": invoices_with_members,
            "payment_history_entries": payment_history_entries,
            "sync_rate": round((payment_history_entries / max(invoices_with_members, 1)) * 100, 2),
            "timestamp": now_datetime(),
        }

    except Exception as e:
        frappe.logger("payment_history_validator").error(f"Failed to get validation stats: {e}")
        return {"success": False, "error": str(e), "timestamp": now_datetime()}


def validate_payment_history_integrity():
    """
    Scheduled task wrapper for payment history validation.

    This is the function that should be called by the scheduler.
    It includes additional error handling and logging for scheduled execution.
    """
    try:
        frappe.logger("payment_history_validator").info("Starting scheduled payment history validation")

        result = validate_and_repair_payment_history()

        if result["success"]:
            frappe.logger("payment_history_validator").info(
                f"Scheduled validation complete: {result['repaired']} repairs, {result['errors']} errors"
            )
        else:
            frappe.logger("payment_history_validator").error(
                f"Scheduled validation failed: {result.get('error', 'Unknown error')}"
            )

    except Exception as e:
        frappe.logger("payment_history_validator").error(f"Scheduled payment history validation crashed: {e}")
        frappe.log_error(str(e), "Payment History Validator Scheduler Error")
