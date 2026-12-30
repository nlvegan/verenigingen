"""The reconcile pool's own record of what it did to a draft Bank Transaction (#2082).

ERPNext owns ``Bank Transaction.status``: from version-16 7526af9b2 ``validate()`` resets a
DRAFT to "Pending" on every save, and a SUBMITTED row's status is derived from
``unallocated_amount``. The app used to stamp "Reconciled"/"Unreconciled" onto drafts to take
them out of ``reconcile_bank_transactions``' pool; the next ordinary save undid the stamp and
the pool picked the row up again.

Maintainer ruling (2026-11-05): follow ERPNext's model. The app never writes ``status``. The
pool's outcome lives in the app-owned ``custom_processing_status`` instead, which ERPNext does
not touch, and the pool takes in only drafts that carry no TERMINAL outcome there. The other
labels on that field ("SEPA Identified", "Partial - Manual Review Required", ...) mark work
still in progress, and such drafts stay in the pool, as they always did.

Maintainer ruling (2026-12-17, #4003): every importer SUBMITS its Bank Transactions, so the pool
takes SUBMITTED unreconciled rows as well as drafts. A submitted row's terminal outcome is
recorded in the same marker (``custom_processing_status`` is allow_on_submit, #4369), or a
failed row would be re-attempted by every daily run.
"""

FIELD = "custom_processing_status"

RECONCILED = "Fully Reconciled"
FAILED = "Reconciliation Failed"
# Not terminal: part of the work is booked, the row stays in the pool.
PARTIAL = "Partial - Manual Review Required"

# Outcomes that take a draft out of the pool for good. "Manually Reconciled" and
# "Mollie Settlement Processed" are written by the SEPA dashboard and the settlement branch.
TERMINAL_OUTCOMES = (RECONCILED, FAILED, "Manually Reconciled", "Mollie Settlement Processed")
RECONCILED_OUTCOMES = tuple(o for o in TERMINAL_OUTCOMES if o != FAILED)


def pool_filters():
    """Filters selecting the drafts and submitted rows the pool should still work on."""
    return {
        "docstatus": ["in", [0, 1]],
        "allocated_amount": ["in", [0, None]],
        FIELD: ["not in", list(TERMINAL_OUTCOMES)],
    }


def pool_or_filters():
    """The cut-off for SUBMITTED rows, as ``or_filters`` for ``pool_filters()`` (#4003).

    Verenigingen Settings ``reconcile_pool_submitted_from`` (a date, inclusive; empty = no
    limit) keeps the historical backlog out of the daily run. Drafts are never cut off.
    Returns None when no cut-off is set.

    Read with ``get_cached_value``: ``get_single_value`` casts an EMPTY Date to the truthy
    ``date(1, 1, 1)``, so the "no cut-off" guard below would never fire.
    """
    import frappe

    cutoff = frappe.get_cached_value("Verenigingen Settings", None, "reconcile_pool_submitted_from")
    if not cutoff:
        return None
    return [["docstatus", "=", 0], ["date", ">=", cutoff]]


RECONCILED_STATE = "reconciled"
UNRECONCILED_STATE = "unreconciled"
PENDING_STATE = "pending"


def row_outcome(docstatus, status, marker):
    """Classify one Bank Transaction for display: reconciled, unreconciled or pending (#2396).

    A submitted row's state is ERPNext's ``status``; a draft's is the pool's marker, because
    ERPNext keeps every draft at "Pending". A draft with no terminal marker (none, or an
    in-progress label such as "Partial - Manual Review Required") is still pending.
    """
    if docstatus == 2:
        return PENDING_STATE  # cancelled: no outcome, whatever marker it still carries
    if docstatus == 1:
        # A submitted "Settled" (or any other) status is deliberately pending, as in the counts.
        return {"Reconciled": RECONCILED_STATE, "Unreconciled": UNRECONCILED_STATE}.get(status, PENDING_STATE)
    if marker in RECONCILED_OUTCOMES:
        return RECONCILED_STATE
    if marker == FAILED:
        return UNRECONCILED_STATE
    return PENDING_STATE


def record_pool_outcome(bank_transaction, outcome):
    """Record ``outcome`` on a draft or submitted ``bank_transaction``; no-op once cancelled.

    A submitted row's ``status`` stays ERPNext's (derived from the allocation); only the
    pool's own marker is written, so a terminal outcome keeps the row out of the pool (#4003).
    A direct write: the caller may already have saved, and the marker must not depend on a
    further save succeeding.
    """
    if bank_transaction.docstatus not in (0, 1):
        return
    bank_transaction.db_set(FIELD, outcome, update_modified=False)


def count_reconciled(filters):
    """Count Bank Transactions matching ``filters`` that are reconciled (#2344).

    A submitted row's state is ERPNext's ``status``; a draft's is the pool's own marker,
    because ERPNext keeps every draft at "Pending".
    """
    import frappe

    return frappe.db.count("Bank Transaction", {**filters, "docstatus": 1, "status": "Reconciled"}) + (
        frappe.db.count(
            "Bank Transaction", {**filters, "docstatus": 0, FIELD: ["in", list(RECONCILED_OUTCOMES)]}
        )
    )


def count_unreconciled(filters):
    """Count Bank Transactions matching ``filters`` that are unreconciled (#2344).

    Submitted ``status = 'Unreconciled'`` plus drafts the pool gave up on (FAILED). A plain
    draft still in the pool is neither reconciled nor unreconciled: it is pending.
    """
    import frappe

    return frappe.db.count("Bank Transaction", {**filters, "docstatus": 1, "status": "Unreconciled"}) + (
        frappe.db.count("Bank Transaction", {**filters, "docstatus": 0, FIELD: FAILED})
    )
