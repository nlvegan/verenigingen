import frappe
from frappe import _
from frappe.utils import add_days, getdate, today

from verenigingen.utils.constants import terminated_member_statuses_sql
from verenigingen.utils.error_handling import SEPAError, handle_api_error, validate_required_fields
from verenigingen.utils.migration.migration_performance import BatchProcessor
from verenigingen.utils.performance_utils import performance_monitor

# Import comprehensive security framework
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    SecurityLevel,
    critical_api,
    high_security_api,
)
from verenigingen.utils.security.permission_existence_guard import permission_allowed_without_oracle
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.services.batch_processing_service import batch_processing_service
from verenigingen.verenigingen_payments.utils.mandate_candidates import (
    blank_ended_mandates,
    invoice_to_leave_out,
    left_out_message,
    log_ambiguous_mandate_refusal,
    unambiguous_active_mandate,
)
from verenigingen.verenigingen_payments.utils.sepa_constants import (
    COLLECTABLE_INVOICE_STATUSES,
    ROW_NOT_IN_FILE_CODE,
    non_locking_batch_sql_condition,
    row_returned_by_bank,
    stranded_batch_exclusion,
)
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id
from verenigingen.verenigingen_payments.utils.sepa_input_validation import SEPAInputValidator


def require_batch_read_permission(batch_name):
    """Refuse unless the caller holds READ on this Direct Debit Batch (#1090).

    The security-tier decorators only say the caller is a SEPA-capable role profile; they
    do not say the caller may read THIS batch's rows (member names, amounts, IBANs). An
    unknown name and a forbidden one are refused with the same exception and message, so
    the endpoint is not an existence oracle. Administrator short-circuits has_permission
    and so still reaches the caller's own not-found handling.
    """
    if not permission_allowed_without_oracle("Direct Debit Batch", "read", batch_name):
        frappe.throw(_("You do not have permission to access this batch."), frappe.PermissionError)


def open_for_batching_filters():
    """Base Sales Invoice filters for "can still be offered for batching".

    Shared by `load_unpaid_invoices` and `require_invoice_mandate_access` so the picker
    and the mandate endpoints agree on what an open invoice is (#1090). The EUR rule is
    #1218 (SEPA Direct Debit is EUR-only); the "not already in an open batch" half lives
    in `get_open_batch_invoice_names`.
    """
    return {"status": ["in", COLLECTABLE_INVOICE_STATUSES], "docstatus": 1, "currency": "EUR"}


def open_for_batching_or_filters():
    """The picker's "some link to a member or dues schedule" rule (#1218), shared with the gate.

    Without it a donation invoice would be refused by the picker yet answered by the
    mandate endpoints. The member-only branch keeps the real "Membership Fee" invoice that
    lacks only its schedule link (see the long comment in `load_unpaid_invoices`).
    """
    return [
        ["membership_dues_schedule_display", "is", "set"],
        ["member", "is", "set"],
    ]


def require_invoice_mandate_access(invoice, batch_name=None):
    """Gate for the invoice-keyed mandate endpoints (#1090, invoice half).

    1. Direct Debit Batch READ. With a `batch_name` (a saved batch) it is checked on that
       batch; without one (the form passes none for an unsaved new batch, which has no
       real name yet) it is the DocType-level read. An unknown batch and a forbidden one
       are refused alike (`permission_allowed_without_oracle`).
    2. The invoice must be bound to the batch flow: a row of `batch_name` itself, or open
       for batching (Unpaid/Overdue EUR, not spoken for by another open batch). Otherwise
       a reader of ANY batch could look up the IBAN of ANY member's invoice.

    An unknown invoice and an existing-but-unavailable one run the same queries and are
    refused with the same exception and message, so this is not an existence oracle.
    """
    if batch_name:
        require_batch_read_permission(batch_name)
    else:
        _require_batch_doctype_read()

    in_batch = bool(
        batch_name
        and frappe.db.exists("Direct Debit Batch Invoice", {"parent": batch_name, "invoice": invoice})
    )
    is_open = bool(
        frappe.get_all(
            "Sales Invoice",
            filters={**open_for_batching_filters(), "name": invoice},
            or_filters=open_for_batching_or_filters(),
        )
    )
    # Targeted: one indexed lookup for THIS invoice, not the whole open-batch set per call.
    # Not the pickers' rule: a returned debit can be collected again by hand (#4741).
    holders = get_open_batch_holders(invoices=[invoice])
    # An invoice that no batch holds is judged with an empty row, for the same queries as a held one.
    empty = frappe._dict(invoice=invoice, parent="", amount=0, status="", result_code="")
    spoken_for = bool(_still_asking(holders or [empty])) and bool(holders)
    if not (in_batch or (is_open and not spoken_for)):
        frappe.throw(_("This invoice is not available for batching."), frappe.PermissionError)


def _require_batch_doctype_read():
    if not permission_allowed_without_oracle("Direct Debit Batch", "read", None):
        frappe.throw(_("You do not have permission to access this batch."), frappe.PermissionError)


def get_open_batch_invoice_names(invoice=None):
    """Sales Invoice names already spoken for by an open Direct Debit Batch (#1217).

    An invoice is "already spoken for" while its `Direct Debit Batch Invoice`
    child row is not itself cancelled (docstatus != 2) AND the parent batch is not Cancelled
    or Rolled Back. A Failed batch STILL holds its invoices at every docstatus (#2946, ruling
    2026-12-01): a submitted Failed batch's file already went to the bank, so re-offering the
    invoice could collect it twice. Only a cancelled (docstatus 2) Failed batch releases.

    ALSO excludes a batch that is "stranded" -- Draft, with no SEPA file
    generated, dated before today -- from counting as "open", via the
    canonical `sepa_constants.stranded_batch_exclusion()` predicate (already
    used by `dd_batch_optimizer`, `sepa_mandate_service`, and `payment_retry`;
    see its docstring for the full rationale). Without this, a Draft batch
    whose collection date has simply passed would PERMANENTLY hide its
    invoice from every future call here: `DirectDebitBatch.before_submit`
    refuses to submit a past-dated batch, so it can never leave Draft through
    the real UI path, and an ordinary staff user has no recovery route either
    -- removing the child row and saving fails with ValidationError "No
    invoices added to batch" when it is the batch's only row, and this
    doctype's `delete` permission is System-Manager-only. Measured live on
    veg11 (read-only) during review of the first version of this fix: 6 of 13
    invoices it excluded were exactly this trap.

    Used by `load_unpaid_invoices` and `load_unpaid_invoices_secure`
    (sepa_batch_ui_secure.py) so "already spoken for" is defined once for the
    "what can still be offered for batching" endpoints. What staff put in a batch by hand
    is judged by `get_batches_asking_for`, which lets a returned debit through (#4741).

    Callers must not swallow an error from this call: a caller that fell back to
    "no exclusions" on failure would silently re-offer invoices this predicate
    exists to hide (fails open on a money path). Let it raise.

    `invoice` narrows the lookup to that one name (same predicate, one row at most), for the
    per-invoice gate in `require_invoice_mandate_access` (#1090).
    """
    rows = get_open_batch_holders(invoices=[invoice] if invoice else None)
    # Defensive: `ddi.invoice` is a required Link and should never be NULL, but a
    # `None` slipping into a frappe "not in" filter list matches ZERO rows (an
    # empty-result trap, not merely a missed exclusion), so it is filtered here
    # rather than trusted.
    return {row.invoice for row in rows if row.invoice}


def get_terminated_member_invoice_names():
    """Unpaid invoices of members who have quit, died or been banned (#4648): never offered for batching.

    The member is the one the invoice's own dues schedule names, as the collection queries resolve it
    (`Sales Invoice.member` is a fetch_from field and unreliable, see `dd_batch_api`); only an invoice with
    no schedule falls back to it. Like `get_open_batch_invoice_names`, callers must let an error raise: a
    fallback to "exclude nothing" would re-offer a terminated member's invoice.
    """
    rows = frappe.db.sql(
        f"""
        SELECT DISTINCT si.name
        FROM `tabSales Invoice` si
        LEFT JOIN `tabMembership Dues Schedule` mds ON mds.name = si.membership_dues_schedule_display
        JOIN `tabMember` mem ON mem.name = COALESCE(mds.member, NULLIF(si.member, ''))
        WHERE si.docstatus = 1
          AND si.status IN %(statuses)s
          AND mem.status IN ({terminated_member_statuses_sql()})
        """,
        {"statuses": COLLECTABLE_INVOICE_STATUSES},
        as_dict=True,
    )
    return {row.name for row in rows if row.name}


def get_open_batch_holders(invoices=None, exclude_batch=None, for_share=False):
    """(invoice, parent, amount, status, result_code) rows of the open batches that hold `invoices` (#1222).

    THE predicate for "is this invoice already in an open Direct Debit Batch". One SQL
    text, used by `get_open_batch_invoice_names` (the pickers' bulk exclusion) and by
    `DirectDebitBatch.validate` (the refusal that no caller can skip); do not write another
    copy. `invoices=None` means every invoice; `exclude_batch` leaves one batch's own rows
    out (a batch does not conflict with itself).

    A row stops holding its invoice when it is cancelled (docstatus 2) or left out of the
    file (Failed + NOT_IN_FILE). A row the bank RETURNED (Failed + RETURNED) still holds it:
    for the pickers, the optimizer, the monthly flow and retry that is the #4005 unlock slice.
    `get_batches_asking_for` drops such a row, and one that is booked in full, so staff can put the
    invoice in a new batch by hand (#4741). A batch
    stops holding its invoices when it is cancelled (docstatus 2 or status), Rolled Back or a
    stranded draft (see `get_open_batch_invoice_names`). A Failed batch still holds them
    (#2946 ruling 2026-12-01).

    `for_share=True` appends LOCK IN SHARE MODE: a locking read sees the LATEST committed
    rows, not this transaction's REPEATABLE READ snapshot, which is what a check run after
    waiting on a competitor's lock needs. The lookup is by the indexed `ddi.invoice`.
    """
    if invoices is not None and not invoices:
        return []
    rows = frappe.db.sql(
        f"""
        SELECT ddi.invoice, ddi.parent, ddi.amount, ddi.status, ddi.result_code
        FROM `tabDirect Debit Batch Invoice` ddi
        JOIN `tabDirect Debit Batch` ddb ON ddi.parent = ddb.name
        WHERE ddi.docstatus != 2
          AND ddb.docstatus != 2
          AND NOT {non_locking_batch_sql_condition("ddb")}
          AND NOT (ddi.status = 'Failed' AND ddi.result_code = %(not_in_file)s)
          AND {stranded_batch_exclusion("ddb")}
          AND (%(no_filter)s = 1 OR ddi.invoice IN %(invoices)s)
        {"LOCK IN SHARE MODE" if for_share else ""}
        """,
        {
            "today": getdate(today()),
            "not_in_file": ROW_NOT_IN_FILE_CODE,
            "no_filter": 1 if invoices is None else 0,
            "invoices": tuple(invoices) if invoices else ("",),
        },
        as_dict=True,
    )
    # Filtered here, not as `ddi.parent != %s` in the SQL: that range predicate lets the
    # optimizer pick the `parent` index on a small table, and a locking read then locks the
    # rows of EVERY other batch (measured: an unrelated batch's UPDATE died with 1205).
    return [row for row in rows if row.parent != exclude_batch] if exclude_batch else rows


def get_batches_asking_for(invoices, exclude_batch=None, for_share=False):
    """The rows of `get_open_batch_holders` that stop the invoice from going in a new batch by hand (#4741).

    Without the rows the bank returned, and those whose Payment Entries stand for the whole row: what the
    invoice still owes is then not asked by that batch. The same two exceptions as
    `SEPAXMLAdapter._other_files_asking`, so a batch that can be saved can also get its file. Used by the
    check on save, by the mandate endpoints of the form and by both `create_sepa_batch_validated`.
    """
    return _still_asking(get_open_batch_holders(invoices, exclude_batch, for_share))


def _still_asking(holders):
    return [
        holder
        for holder in holders
        if not row_returned_by_bank(holder.status, holder.result_code)
        and not batch_processing_service.row_is_booked_in_full(holder)
    ]


def set_membership_or_reason(row, membership):
    """Put the real Membership on a loader row, or say why there isn't one (#1239).

    `Direct Debit Batch Invoice.membership` is a reqd Link -> Membership, and
    `direct_debit_batch.js` feeds these rows into `frm.add_child('invoices', inv)`
    verbatim, so whatever lands in this key is what the batch is saved with.

    An unresolvable row is returned WITH a reason rather than dropped. Dropping it
    would silently remove a collectable invoice from the operator's picker with no
    signal -- the failure mode #1228 nearly shipped, where an exclusion stranded 6
    real invoices. Measured on veg11 (read-only, production copy, 2026-09-22): 134
    of the 565 unpaid invoices carrying a dues-schedule link point at a Membership
    Dues Schedule row that no longer exists, so this is a live population, not a
    hypothetical. This mirrors how the ambiguous-mandate path above already returns
    a row with a blank IBAN and a logged reason instead of debiting against a guess.

    NOTE: this reports only the MEMBERSHIP half. `member`, `iban` and
    `mandate_reference` are reqd on the same child row and can independently block
    the save; they are not covered here. See #1218.
    """
    if membership:
        row.update({"membership": membership, "unbatchable_reason": ""})
        return

    dues_schedule = row.get("dues_schedule")
    if not dues_schedule:
        reason = _("Invoice has no membership dues schedule, so no membership can be resolved")
    else:
        reason = _("Membership dues schedule {0} is missing or has no membership").format(dues_schedule)
    row.update({"membership": "", "unbatchable_reason": reason})


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
@handle_api_error
def load_unpaid_invoices(date_range="overdue", membership_type: str | None = None, limit=100):
    """Load unpaid invoices for batch processing"""

    # Input validation. A form POST sends `limit` as a string (#2843), and an explicit
    # limit=0 is invalid (it must not slip through a falsy short-circuit).
    limit = SEPAInputValidator.parse_batch_limit(limit)

    valid_date_ranges = ["overdue", "due_this_week", "due_this_month", "all"]
    if date_range not in valid_date_ranges:
        raise SEPAError(_(f'Invalid date_range. Valid options: {", ".join(valid_date_ranges)}'))

    # Unpaid/Overdue, submitted, EUR (#1218; see below) -- shared with the mandate endpoints (#1090).
    filters = open_for_batching_filters()

    # SEPA Direct Debit is EUR-only (#1218) -- the same rule
    # `create_sepa_batch_validated` already enforces per-invoice below. Reject
    # non-EUR invoices at the query level so the picker never offers one in the
    # first place. Measured on veg11 (read-only, 2026-09-23): all 8 of the
    # site's Unpaid/Overdue non-EUR invoices are also unrelated to any
    # membership (no dues-schedule link, no member) -- excluding them here
    # drops zero real dues invoices.

    # Require SOME link to a member or dues schedule (#1218): a donation
    # invoice or a general sale carries neither, and was otherwise
    # indistinguishable from a real dues invoice except by blank enrichment
    # fields once loaded. Excluding a row with NEITHER link is safe without
    # repeating #1228 (an exclusion silently stranding real invoices):
    # `set_membership_or_reason` below already handles an invoice whose
    # `membership_dues_schedule_display` IS set but points at a broken/missing
    # schedule, by returning the row WITH a reason instead of dropping it
    # (#1239) -- this guard only removes rows that could never reach that
    # branch in the first place. Measured on veg11 (read-only, 2026-09-23): of
    # 1362 EUR/non-EUR Unpaid/Overdue invoices with no dues-schedule link,
    # exactly ONE (a real "Membership Fee" invoice missing only its schedule
    # link) carries a non-blank `member`; the OR keeps that one visible while
    # excluding the other 1361 unrelated invoices.
    or_filters = open_for_batching_or_filters()

    # Add date range filter
    if date_range == "overdue":
        filters["due_date"] = ["<", today()]
    elif date_range == "due_this_week":
        filters["due_date"] = ["between", [today(), add_days(today(), 7)]]
    elif date_range == "due_this_month":
        filters["due_date"] = ["between", [today(), add_days(today(), 30)]]

    # Add membership type filter if specified.
    #
    # Invoices link to their billing schedule via `membership_dues_schedule_display`
    # (Sales Invoice has no `membership` field - filtering on it raised
    # DataError: "Field not permitted in query: membership", so this filter never
    # worked). The Membership Dues Schedule carries `membership_type`, so resolve
    # the type to its schedules and constrain the invoice query on that link.
    # A type with no matching schedules returns nothing, rather than silently
    # falling through and loading every unpaid invoice into the batch selector.
    if membership_type:
        schedules = frappe.get_all(
            "Membership Dues Schedule", filters={"membership_type": membership_type}, pluck="name"
        )
        if not schedules:
            frappe.local.response["total_eligible"] = 0
            return []
        filters["membership_dues_schedule_display"] = ["in", schedules]

    # Exclude invoices already spoken for by an open Direct Debit Batch (#1217).
    # Not swallowed on error: an exclusion lookup that failed and fell back to
    # "exclude nothing" would silently re-offer an already-batched invoice, which
    # is exactly the double-collection risk this filter exists to close.
    already_batched = get_open_batch_invoice_names() | get_terminated_member_invoice_names()
    if already_batched:
        filters["name"] = ["not in", list(already_batched)]

    # Get invoices
    invoices = frappe.get_all(
        "Sales Invoice",
        filters=filters,
        or_filters=or_filters,
        fields=[
            "name as invoice",
            "customer",
            "outstanding_amount as amount",
            "currency",
            "due_date",
            # Aliased explicitly, NOT as `membership`: this is a Link to Membership
            # Dues Schedule, not to Membership. It used to be selected as
            # `membership`, and `direct_debit_batch.js` feeds these rows straight
            # into `frm.add_child('invoices', inv)`, so a dues-schedule name landed
            # in `Direct Debit Batch Invoice.membership` (Link -> Membership, reqd)
            # and the SAVE died with LinkValidationError (#1239). The real
            # Membership is resolved below, from the same link
            # `create_sepa_batch_validated` calls AUTHORITATIVE.
            "membership_dues_schedule_display as dues_schedule",
        ],
        order_by="due_date",
        limit=limit,
    )

    # #1219: report the true eligible count so the caller (the "Load Unpaid
    # Invoices" dialog) can tell "loaded everything" from "silently truncated
    # at the limit". Set as a SIBLING response key -- frappe/handler.py does
    # `frappe.response["message"] = data`, which only overwrites "message" and
    # leaves other keys already on `frappe.local.response` alone -- rather than
    # folded into the return value, so every existing caller that treats the
    # result as a plain list (~30 test call sites, plus other Python callers)
    # keeps working unchanged. Only re-queries when the page came back exactly
    # `limit` long: anything shorter already proves there was nothing left to
    # truncate.
    if limit is not None and len(invoices) == limit:
        total_eligible = len(
            frappe.get_all("Sales Invoice", filters=filters, or_filters=or_filters, pluck="name")
        )
    else:
        total_eligible = len(invoices)
    frappe.local.response["total_eligible"] = total_eligible

    # Optimized: Get member and mandate information in single batch query
    if invoices:
        membership_ids = [inv.dues_schedule for inv in invoices if inv.dues_schedule]

        if membership_ids:
            # Single query to get all member and mandate data
            member_mandate_data = frappe.db.sql(
                """
                SELECT
                    mds.name as dues_schedule,
                    -- The real Membership this invoice bills (#1239). NOT
                    -- mds.name, and NOT si.membership: measured on veg11
                    -- 2026-09-22, si.membership is populated on 0 of 1927
                    -- submitted unpaid invoices, so it resolves nothing.
                    mds.membership as membership,
                    mem.name as member,
                    mem.full_name as member_name,
                    sm.iban,
                    sm.bic,
                    sm.mandate_id,
                    sm.sign_date,
                    sm.expiry_date
                FROM `tabMembership Dues Schedule` mds
                JOIN `tabMember` mem ON mds.member = mem.name
                -- Purpose filter, not a refinement: a member may legitimately hold an
                -- Active membership mandate AND an Active donation mandate, so
                -- `status = 'Active'` alone is ambiguous by construction and this join
                -- returned two rows for one membership (#597). These columns become the
                -- Direct Debit Batch row that the SEPA XML is generated from.
                LEFT JOIN `tabSEPA Mandate` sm
                    ON sm.member = mem.name
                    AND sm.status = 'Active'
                    AND sm.used_for_memberships = 1
                WHERE mds.name IN %(memberships)s
                ORDER BY mds.name, sm.creation DESC
            """,
                {"memberships": membership_ids},
                as_dict=True,
            )

            # Build lookup dictionary for O(1) access.
            #
            # The join is purpose-filtered (above), so under
            # `validate_single_active_mandate_per_purpose` there is at most ONE row
            # per membership and this loop is a no-op. It used to be a silent
            # tiebreak -- "keep the first (most recent)" across ALL Active mandates,
            # which handed a dues batch the IBAN of a newer donation-only mandate
            # (#597).
            #
            # A SECOND row for one membership now means two Active mandates sharing a
            # purpose, which `save()` refuses but `frappe.db.set_value` on `status`
            # still reaches. That is genuinely ambiguous, so the mandate fields are
            # blanked and the candidates logged rather than one being picked: an
            # operator sees an invoice with no IBAN and a reason, instead of a debit
            # against a guess. Mirrors `unambiguous_active_mandate` (#584).
            member_data_lookup = {}
            ambiguous = {}
            for row in blank_ended_mandates(member_mandate_data, "dues_schedule"):
                existing = member_data_lookup.get(row.dues_schedule)
                if existing is None:
                    member_data_lookup[row.dues_schedule] = row
                    continue
                ambiguous.setdefault(row.dues_schedule, [existing]).append(row)

            for dues_schedule, candidates in ambiguous.items():
                chosen = member_data_lookup[dues_schedule]
                # LOG BEFORE BLANKING. `candidates[0]` IS `chosen` -- the same dict
                # object -- so blanking first destroyed half the evidence the log
                # exists to carry, and the Error Log read
                # "Candidates: None (None), MAND-NEW (NL02...)". The whole point of
                # refusing instead of guessing is that an operator can see WHICH
                # mandates collided.
                log_ambiguous_mandate_refusal(
                    chosen.member,
                    candidates,
                    "used_for_memberships",
                    "Ambiguous SEPA mandate in batch invoice list",
                )
                chosen.iban = None
                chosen.bic = None
                chosen.mandate_id = None
                chosen.sign_date = None

            # Apply data to invoices in single loop
            for invoice in invoices:
                if invoice.dues_schedule and invoice.dues_schedule in member_data_lookup:
                    data = member_data_lookup[invoice.dues_schedule]
                    invoice.update(
                        {
                            "member": data.member,
                            "member_name": data.member_name,
                            "iban": data.iban or "",
                            "bic": data.bic or "",
                            "mandate_reference": data.mandate_id or "",
                            "mandate_date": str(data.sign_date) if data.sign_date else "",
                        }
                    )
                    set_membership_or_reason(invoice, data.membership)
                    invoice.unbatchable_reason = invoice.unbatchable_reason or data.mandate_problem or ""
                else:
                    # No membership or member data found
                    invoice.update(
                        {
                            "member": "",
                            "member_name": "",
                            "iban": "",
                            "bic": "",
                            "mandate_reference": "",
                            "mandate_date": "",
                        }
                    )
                    set_membership_or_reason(invoice, None)
        else:
            # No memberships found, set empty values
            for invoice in invoices:
                invoice.update(
                    {
                        "member": "",
                        "member_name": "",
                        "iban": "",
                        "bic": "",
                        "mandate_reference": "",
                        "mandate_date": "",
                    }
                )
                set_membership_or_reason(invoice, None)

    return invoices


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def get_invoice_mandate_info(invoice: str, batch_name: str | None = None, batch_date: str | None = None):
    """Get mandate information for an invoice (whitelisted wrapper).

    Requires Direct Debit Batch READ and an invoice bound to the batch flow (#1090);
    `batch_name` is the saved batch the form is editing, omitted for an unsaved one. `batch_date` is
    the date on the form: a mandate that ended before it is not used (#4905).
    """
    require_invoice_mandate_access(invoice, batch_name)
    return resolve_invoice_mandate_info(invoice, batch_date)


def resolve_invoice_mandate_info(invoice: str, on_date=None):
    """Get mandate information for an invoice, collected on `on_date` (default: today).

    The invoice/member half is one query; the mandate is resolved separately so an
    ambiguous pick can be REFUSED rather than ordered by recency (#584).

    Undecorated so `DirectDebitBatch.before_validate` can fill a row added without the
    form JS (#1262) through the SAME resolution the picker uses. The access gate lives
    in the whitelisted wrapper above; a save is gated by the document's own permissions.
    """

    # Single query to get invoice, membership dues schedule, member, and mandate data.
    #
    # Aliased `dues_schedule`, NOT `membership` (#1252): this is a Membership Dues
    # Schedule name, not a Link to Membership. Matches the convention already used by
    # `load_unpaid_invoices` (#1239) and `sepa_race_condition_manager`.
    result = frappe.db.sql(
        """
        SELECT
            si.name as invoice,
            si.membership_dues_schedule_display as dues_schedule,
            mem.name as member,
            mem.full_name as member_name
        FROM `tabSales Invoice` si
        LEFT JOIN `tabMembership Dues Schedule` mds ON si.membership_dues_schedule_display = mds.name
        LEFT JOIN `tabMember` mem ON mds.member = mem.name
        WHERE si.name = %(invoice)s
    """,
        {"invoice": invoice},
        as_dict=True,
    )

    if not result:
        return None

    data = result[0]

    if not data.dues_schedule:
        return None

    if not data.member:
        return None

    # Resolve the mandate separately, and REFUSE rather than order: the invoice was
    # given by name, so the old `ORDER BY sm.creation DESC LIMIT 1` was picking among
    # Active mandates, not among invoices, and its result is written straight into the
    # Direct Debit Batch row the SEPA XML is generated from (#584).
    choice = unambiguous_active_mandate(
        data.member, "SEPA Batch UI: ambiguous mandate (invoice row)", on_date=on_date or None
    )

    if choice.is_ambiguous:
        return {
            "valid": False,
            "error": _(
                "Member {0} has {1} active SEPA mandates; refusing to guess which IBAN "
                "to debit. Cancel all but one."
            ).format(data.member_name or data.member, choice.candidates),
        }

    if choice and choice.mandate.iban and choice.mandate.mandate_id:
        return {
            "iban": choice.mandate.iban,
            "bic": choice.mandate.bic,
            "mandate_reference": choice.mandate.mandate_id,
            "mandate_date": str(choice.mandate.sign_date) if choice.mandate.sign_date else "",
            "valid": True,
        }

    return {"valid": False, "error": choice.ended_reason or _("No active SEPA mandate found")}


def resolve_batch_row_bank_data(member: str, invoice_row: dict, on_date=None):
    """Bank data for one batch row, from the member's mandate -- never the payload (#2813).

    The row's IBAN / BIC / mandate id / name end up verbatim in the SEPA XML, and
    nothing downstream checks them against the member (the batch only checks that SOME
    Active mandate has that id). So the caller's `invoice_row` is a CLAIM about which
    mandate it expects: it must agree with the member's single Active mandate or the
    row is refused. A stale picker row (mandate changed since it was loaded) is refused
    for the same reason a forged one is. Returns `(data, None)` or `(None, error)`.
    """
    choice = unambiguous_active_mandate(
        member, "SEPA Batch creation: ambiguous mandate (batch row)", on_date=on_date
    )
    invoice = invoice_row["invoice"]
    if choice.is_ambiguous:
        return None, (
            f"Invoice {invoice}: member {member} has {choice.candidates} active SEPA mandates; "
            "refusing to guess which IBAN to debit"
        )
    if choice.ended_reason:
        return None, f"Invoice {invoice}: {choice.ended_reason}"
    mandate = choice.mandate
    if not mandate or not mandate.iban or not mandate.mandate_id:
        return None, f"Invoice {invoice}: No active SEPA mandate found for member {member}"

    mandate_iban = str(mandate.iban).replace(" ", "").upper()
    claimed_iban = str(invoice_row["iban"]).replace(" ", "").upper()
    if claimed_iban != mandate_iban or invoice_row["mandate_reference"] != mandate.mandate_id:
        # Deliberately does not echo the mandate's own IBAN / id back to the caller.
        return None, (
            f"Invoice {invoice}: the IBAN / mandate reference does not match the active SEPA mandate "
            f"of member {member}"
        )

    return {
        "iban": mandate_iban,
        "bic": mandate.bic or "",
        "mandate_reference": mandate.mandate_id,
        "member_name": frappe.db.get_value("Member", member, "full_name") or member,
    }, None


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def validate_invoice_mandate(
    invoice: str, member: str | None = None, batch_name: str | None = None, batch_date: str | None = None
):
    """Validate the mandate of the member an invoice belongs to.

    Requires Direct Debit Batch READ and an invoice bound to the batch flow (#1090). The
    member is DERIVED from the invoice; `member` is accepted only so older callers do not
    break and is ignored -- honouring it returned any member's full IBAN.
    """

    require_invoice_mandate_access(invoice, batch_name)
    try:
        # COALESCE: the picker also offers a member-only invoice (no dues schedule, see
        # `load_unpaid_invoices`); still derived from the invoice, never from the caller.
        member = frappe.db.sql(
            """
            SELECT COALESCE(mds.member, si.member)
            FROM `tabSales Invoice` si
            LEFT JOIN `tabMembership Dues Schedule` mds ON si.membership_dues_schedule_display = mds.name
            WHERE si.name = %s
            """,
            invoice,
        )
        member = member[0][0] if member else None
        if not member:
            return {"valid": False, "error": _("No active SEPA mandate")}

        # Same defect as `get_invoice_mandate_info` and, until #584, the same file:
        # the member is given BY NAME, so `ORDER BY sm.creation DESC LIMIT 1` was
        # picking among that member's Active mandates by recency. This one matters
        # more -- `direct_debit_batch.js:578` calls it in a loop over every invoice
        # in the batch and writes iban/bic/mandate_reference/mandate_date into each
        # child row, which is what the SEPA XML is generated from.
        choice = unambiguous_active_mandate(
            member, "SEPA Batch UI: ambiguous mandate (batch validation)", on_date=batch_date or None
        )

        if choice.is_ambiguous:
            return {
                "valid": False,
                "error": _(
                    "Member {0} has {1} active SEPA mandates; refusing to guess which "
                    "IBAN to debit. Cancel all but one."
                ).format(member, choice.candidates),
            }

        if not choice:
            return {"valid": False, "error": choice.ended_reason or _("No active SEPA mandate")}

        data = choice.mandate

        if not data.iban or not data.mandate_id:
            return {"valid": False, "error": _("No active SEPA mandate")}

        # Validate IBAN
        from verenigingen.utils.validation.iban_validator import validate_iban

        iban_validation = validate_iban(data.iban)

        if not iban_validation["valid"]:
            return {"valid": False, "error": iban_validation["message"]}

        return {
            "valid": True,
            "iban": data.iban,
            "bic": data.bic,
            "mandate_reference": data.mandate_id,
            "mandate_date": str(data.sign_date) if data.sign_date else "",
        }

    except Exception as e:
        return {"valid": False, "error": str(e)}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
@handle_api_error
def get_batch_analytics(batch_name: str):
    """Get detailed analytics for a batch"""

    require_batch_read_permission(batch_name)
    batch = frappe.get_doc("Direct Debit Batch", batch_name)

    analytics = {
        "summary": {
            "total_invoices": len(batch.invoices),
            "total_amount": batch.total_amount,
            "status": batch.status,
        },
        "by_status": {},
        "by_member": {},
        "issues": [],
    }

    # Analyze by status
    status_counts = {}
    status_amounts = {}

    for inv in batch.invoices:
        status = inv.status or "Pending"
        status_counts[status] = status_counts.get(status, 0) + 1
        status_amounts[status] = status_amounts.get(status, 0) + inv.amount

        # Check for issues
        if not inv.iban:
            analytics["issues"].append(
                {"invoice": inv.invoice, "member": inv.member_name, "issue": "Missing IBAN"}
            )
        elif not inv.mandate_reference:
            analytics["issues"].append(
                {"invoice": inv.invoice, "member": inv.member_name, "issue": "Missing mandate reference"}
            )

    analytics["by_status"] = [
        {"status": status, "count": count, "amount": status_amounts.get(status, 0)}
        for status, count in status_counts.items()
    ]

    return analytics


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def preview_sepa_xml(batch_name: str):
    """Preview SEPA XML content before generation"""

    require_batch_read_permission(batch_name)
    batch = frappe.get_doc("Direct Debit Batch", batch_name)

    # Generate preview data
    preview = {
        "header": {
            "message_id": preview_message_id(batch),
            "creation_datetime": frappe.utils.now(),
            "number_of_transactions": len(batch.invoices),
            "control_sum": batch.total_amount,
        },
        "payment_info": {
            "collection_date": str(batch.batch_date),
            "batch_type": batch.batch_type,
            "creditor_name": require_creditor_name(),
            "creditor_iban": frappe.db.get_single_value("Verenigingen Payments Settings", "company_iban"),
            "creditor_id": frappe.db.get_single_value("Verenigingen Payments Settings", "creditor_id"),
        },
        "transactions": [],
    }

    # Add transaction preview (first 5)
    for i, inv in enumerate(batch.invoices[:5]):
        preview["transactions"].append(
            {
                "end_to_end_id": build_end_to_end_id(inv.invoice),
                "amount": inv.amount,
                "debtor_name": inv.member_name,
                "debtor_iban": inv.iban[:4] + "****" + inv.iban[-4:] if inv.iban else "Missing",
                "mandate_id": inv.mandate_reference or "Missing",
                "description": f"Invoice {inv.invoice}",
            }
        )

    if len(batch.invoices) > 5:
        preview["more_transactions"] = len(batch.invoices) - 5

    return preview


#: Shown in the preview until the generator has minted the MsgId (#4079).
MESSAGE_ID_PENDING_PLACEHOLDER = "(assigned when the SEPA file is generated)"


def preview_message_id(batch):
    """The MsgId a preview shows: the one the generator stored, else a placeholder.

    The generator mints ``BATCH-<batch>-<rand8>`` on first generation (``build_message_id``) and
    stores it on ``sepa_message_id``. The random suffix means no id built before then can be the
    real one, so an ungenerated batch gets a placeholder, never a made-up id. Shared by the
    ``_secure`` twin.
    """
    return batch.get("sepa_message_id") or MESSAGE_ID_PENDING_PLACEHOLDER


def require_creditor_name():
    """The creditor name a preview shows: exactly what the generated SEPA file carries (#4150).

    The export names the creditor from ``Company.company_name`` of Settings.company
    (``sepa_config_service``) and sanitises it (``_sanitize_sepa_name``); the preview reads the
    same source through the same two calls, so it never shows a name the bank will not receive.
    Refuses when there is none. Shared by the ``_secure`` twin.
    """
    from verenigingen.verenigingen_payments.services.sepa_configuration_service import sepa_config_service
    from verenigingen.verenigingen_payments.services.sepa_xml_adapter import _sanitize_sepa_name

    name = ""
    if frappe.db.get_single_value("Verenigingen Settings", "company"):
        name = _sanitize_sepa_name(
            sepa_config_service.get_sepa_settings()["organization_name"], "creditorName"
        )
    if not name:
        frappe.throw(
            _(
                "No creditor name is configured. Set the company in Verenigingen Settings "
                "before generating SEPA files."
            ),
            title=_("Creditor name missing"),
        )
    return name


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
@handle_api_error
def create_sepa_batch_validated(**params):
    """
    Create SEPA batch with comprehensive input validation

    Args:
        **params: Batch creation parameters including:
            - batch_date: Collection date (ISO format)
            - batch_type: SEPA batch type (CORE, B2B, COR1)
            - invoice_list: List of invoice dictionaries
            - description: Optional batch description

    Returns:
        Dictionary with batch creation result
    """
    # Comprehensive input validation
    validation_result = SEPAInputValidator.validate_batch_creation_params(**params)

    if not validation_result["valid"]:
        return {
            "success": False,
            "errors": validation_result["errors"],
            "warnings": validation_result.get("warnings", []),
            "message": "Input validation failed",
        }

    cleaned_params = validation_result["cleaned_params"]

    try:
        # Check for existing batches on the same date
        existing_batches = frappe.get_all(
            "Direct Debit Batch",
            filters={"batch_date": cleaned_params["batch_date"], "docstatus": ["!=", 2]},  # Not cancelled
            fields=["name", "status", "total_amount"],
        )

        if existing_batches:
            return {
                "success": False,
                "errors": [f"Batch already exists for date {cleaned_params['batch_date']}"],
                "existing_batches": existing_batches,
                "message": "Duplicate batch date detected",
            }

        # Additional business validation
        invoice_validation_errors = []
        validated_invoices = []
        left_out = []

        for invoice in cleaned_params["invoice_list"]:
            # Check if invoice exists and is unpaid
            invoice_doc = frappe.db.get_value(
                "Sales Invoice",
                invoice["invoice"],
                [
                    "name",
                    "status",
                    "outstanding_amount",
                    "docstatus",
                    "member",
                    "membership_dues_schedule_display",
                    "currency",
                ],
                as_dict=True,
            )

            if not invoice_doc:
                invoice_validation_errors.append(f"Invoice not found: {invoice['invoice']}")
                continue

            if invoice_doc.docstatus != 1:
                invoice_validation_errors.append(f"Invoice not submitted: {invoice['invoice']}")
                continue

            if invoice_doc.status not in COLLECTABLE_INVOICE_STATUSES:
                invoice_validation_errors.append(
                    f"Invoice not unpaid: {invoice['invoice']} (status: {invoice_doc.status})"
                )
                continue

            # SEPA Direct Debit is EUR-only. Reject non-EUR invoices rather than silently
            # batching them under the hardcoded EUR batch currency, which would otherwise
            # mis-state the collected amount. Fails closed on a blank/missing currency
            # too (#1442): `invoice_doc.currency and ...` let a blank value fall through
            # as if it were EUR-safe, the opposite of fail-closed on a money path.
            if invoice_doc.currency != "EUR":
                invoice_validation_errors.append(
                    f"Invoice {invoice['invoice']} is not in EUR "
                    f"(currency: {invoice_doc.currency or 'not set'}); "
                    "SEPA Direct Debit only supports EUR"
                )
                continue

            if float(invoice_doc.outstanding_amount) != float(invoice["amount"]):
                invoice_validation_errors.append(
                    f"Amount mismatch for {invoice['invoice']}: "
                    f"Expected {invoice_doc.outstanding_amount}, got {invoice['amount']}"
                )
                continue

            # Check if invoice is already in another active batch
            asking = get_batches_asking_for([invoice["invoice"]])
            if asking:
                invoice_validation_errors.append(
                    f"Invoice {invoice['invoice']} already in batch {asking[0].parent}"
                )
                continue

            # Resolve the membership from the AUTHORITATIVE link: the invoice's dues
            # schedule (membership_dues_schedule_display -> Membership Dues Schedule)
            # points to the exact Membership this invoice bills. Only fall back to an
            # arbitrary member lookup if that link is absent, and in the fallback prefer
            # an Active membership so we never mark an expired/wrong membership as paid.
            member_name = invoice_doc.member
            membership_name = None
            mds = invoice_doc.membership_dues_schedule_display
            if mds:
                membership_name = frappe.db.get_value("Membership Dues Schedule", mds, "membership")

            if not membership_name and member_name:
                # Fallback: dues-schedule link absent. Prefer an Active membership.
                membership_name = frappe.db.get_value(
                    "Membership", {"member": member_name, "status": "Active", "docstatus": 1}, "name"
                ) or frappe.db.get_value("Membership", {"member": member_name, "docstatus": 1}, "name")
                if membership_name:
                    frappe.logger().warning(
                        f"SEPA batch: invoice {invoice['invoice']} has no dues-schedule link; "
                        f"fell back to membership {membership_name} for member {member_name}"
                    )

            if not member_name or not membership_name:
                invoice_validation_errors.append(
                    f"Could not resolve member/membership for invoice {invoice['invoice']}"
                )
                continue

            stopped = invoice_to_leave_out(
                invoice["invoice"], member_name, invoice["mandate_reference"], cleaned_params["batch_date"]
            )
            if stopped:
                left_out.append(stopped)
                continue

            bank_data, bank_error = resolve_batch_row_bank_data(
                member_name, invoice, cleaned_params["batch_date"]
            )
            if bank_error:
                invoice_validation_errors.append(bank_error)
                continue

            enriched = dict(invoice)
            enriched.update(bank_data)
            enriched["member"] = member_name
            enriched["membership"] = membership_name
            validated_invoices.append(enriched)

        if invoice_validation_errors:
            return {
                "success": False,
                "errors": invoice_validation_errors + ([left_out_message(left_out)] if left_out else []),
                "message": f"Invoice validation failed for {len(invoice_validation_errors)} invoices",
            }

        if not validated_invoices:
            return {
                "success": False,
                "errors": [left_out_message(left_out) or "No valid invoices to process"],
                "message": "No invoices available for batch creation",
            }

        # Create the SEPA batch document
        batch_doc = frappe.new_doc("Direct Debit Batch")
        batch_doc.batch_date = cleaned_params["batch_date"]
        batch_doc.batch_type = cleaned_params["batch_type"]
        # Reqd field is `batch_description` (not `description`); `currency` is also reqd.
        batch_doc.batch_description = cleaned_params.get(
            "description", f"SEPA Batch {cleaned_params['batch_date']}"
        )
        batch_doc.currency = "EUR"
        batch_doc.status = "Draft"

        # Add invoices to batch
        total_amount = 0
        for invoice in validated_invoices:
            batch_invoice = batch_doc.append("invoices", {})
            batch_invoice.invoice = invoice["invoice"]
            batch_invoice.amount = invoice["amount"]
            batch_invoice.currency = invoice.get("currency", "EUR")
            batch_invoice.member = invoice["member"]
            batch_invoice.membership = invoice["membership"]
            batch_invoice.member_name = invoice["member_name"]
            batch_invoice.iban = invoice["iban"]
            batch_invoice.bic = invoice.get("bic", "")
            batch_invoice.mandate_reference = invoice["mandate_reference"]
            batch_invoice.status = "Pending"

            total_amount += float(invoice["amount"])

        batch_doc.total_amount = total_amount
        if left_out:
            batch_doc.add_to_batch_log(left_out_message(left_out))
        batch_doc.insert()

        return {
            "success": True,
            "batch_name": batch_doc.name,
            "total_amount": total_amount,
            "invoice_count": len(validated_invoices),
            "left_out": left_out,
            "warnings": validation_result.get("warnings", []),
            "message": f"SEPA batch created successfully with {len(validated_invoices)} invoices. "
            f"{left_out_message(left_out)}".strip(),
        }

    # #505: this catch-all sits below @handle_api_error, right after
    # batch_doc.insert() -- without this a 1205/1213 here is logged and returned as
    # a plain failure dict one frame below the decorator's own guard (#504).
    # Re-raise unconditionally.
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.log_error(f"SEPA batch creation error: {str(e)}", "SEPA Batch Creation")
        return {
            "success": False,
            "errors": [f"Batch creation failed: {str(e)}"],
            "message": "System error during batch creation",
        }


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
@handle_api_error
def validate_batch_invoices(invoice_list: str | list):
    """
    Validate a list of invoices for SEPA batch processing

    Args:
        invoice_list: List of invoice dictionaries or JSON string

    Returns:
        Validation result with detailed feedback
    """
    import json

    # Handle JSON string input
    if isinstance(invoice_list, str):
        try:
            invoice_list = json.loads(invoice_list)
        except json.JSONDecodeError as e:
            return {"valid": False, "errors": [f"Invalid JSON format: {str(e)}"], "validated_invoices": []}

    # Use the comprehensive validator
    return SEPAInputValidator.validate_invoice_list(invoice_list)


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
@handle_api_error
def get_sepa_validation_constraints():
    """
    Get SEPA validation constraints for frontend validation

    Returns:
        Dictionary of validation rules and constraints
    """
    from verenigingen.verenigingen_payments.utils.sepa_input_validation import get_sepa_validation_rules

    return get_sepa_validation_rules()
