"""
Secure SEPA Batch UI API with Comprehensive Security Hardening

This module provides secure API endpoints for SEPA batch operations with:
- CSRF protection
- Rate limiting
- Comprehensive audit logging
- Role-based authorization
- Input validation
"""

import frappe
from frappe import _
from frappe.utils import add_days, today

# Existing imports
from verenigingen.utils.error_handling import SEPAError, handle_api_error, validate_required_fields
from verenigingen.utils.migration.migration_performance import BatchProcessor
from verenigingen.utils.performance_utils import performance_monitor

# API Security Framework
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    critical_api,
    high_security_api,
    standard_api,
)
from verenigingen.utils.security.audit_logging import AuditEventType, AuditSeverity, audit_log, log_sepa_event
from verenigingen.utils.security.authorization import (
    SEPAOperation,
    require_sepa_create,
    require_sepa_permission,
    require_sepa_process,
    require_sepa_read,
)

# Security imports
from verenigingen.utils.security.csrf_protection import require_csrf_token
from verenigingen.verenigingen_payments.api.sepa_batch_ui import (
    get_batches_asking_for,
    get_open_batch_invoice_names,
    get_terminated_member_invoice_names,
    preview_message_id,
    require_batch_read_permission,
    require_creditor_name,
    resolve_batch_row_bank_data,
    set_membership_or_reason,
)
from verenigingen.verenigingen_payments.utils.mandate_candidates import (
    blank_ended_mandates,
    invoice_to_leave_out,
    left_out_message,
    log_ambiguous_mandate_refusal,
    unambiguous_active_mandate,
)
from verenigingen.verenigingen_payments.utils.sepa_constants import COLLECTABLE_INVOICE_STATUSES
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id
from verenigingen.verenigingen_payments.utils.sepa_input_validation import SEPAInputValidator


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def load_unpaid_invoices_secure(date_range="overdue", membership_type: str | None = None, limit=100):
    """
    Securely load unpaid invoices for batch processing

    Enhanced with comprehensive security measures:
    - CSRF protection
    - Rate limiting
    - Authorization checks
    - Input validation
    - Audit logging
    """

    # Input validation. A form POST sends `limit` as a string (#2843), and an explicit
    # limit=0 is invalid (it must not slip through a falsy short-circuit).
    limit = SEPAInputValidator.parse_batch_limit(limit)

    valid_date_ranges = ["overdue", "due_this_week", "due_this_month", "all"]
    if date_range not in valid_date_ranges:
        raise SEPAError(_(f'Invalid date_range. Valid options: {", ".join(valid_date_ranges)}'))

    # Log the operation
    log_sepa_event(
        AuditEventType.SEPA_INVOICE_LOADED.value,
        details={"date_range": date_range, "membership_type": membership_type, "limit": limit},
    )

    filters = {"status": ["in", COLLECTABLE_INVOICE_STATUSES], "docstatus": 1}

    # SEPA Direct Debit is EUR-only (#1218) -- the same rule
    # `create_sepa_batch_validated` already enforces per-invoice. Kept identical
    # to the non-secure twin (see its docstring for the measured veg11 counts).
    filters["currency"] = "EUR"

    # Require SOME link to a member or dues schedule (#1218): excludes a
    # donation invoice or a general sale (neither link), while an EUR invoice
    # that DOES reference a member -- even with a broken/missing dues-schedule
    # link -- still passes through, to preserve #1239's "report the reason, do
    # not silently drop a collectable invoice" rule. Kept identical to the
    # non-secure twin (see its docstring for the measured veg11 counts this is
    # based on).
    or_filters = [
        ["membership_dues_schedule_display", "is", "set"],
        ["member", "is", "set"],
    ]

    # Add date range filter
    if date_range == "overdue":
        filters["due_date"] = ["<", today()]
    elif date_range == "due_this_week":
        filters["due_date"] = ["between", [today(), add_days(today(), 7)]]
    elif date_range == "due_this_month":
        filters["due_date"] = ["between", [today(), add_days(today(), 30)]]

    # Add membership type filter if specified.
    #
    # `membership_dues_schedule_display` is a Link to **Membership Dues Schedule**, so
    # it must be resolved against that doctype -- this used to resolve the type to
    # **Membership** names and filter the schedule field against them. Those name
    # spaces never intersect, so the filter matched nothing and the endpoint returned
    # an empty list for every valid membership type. The non-secure twin was fixed for
    # exactly this and carries the explanation; this copy never got it (#597).
    #
    # The `if memberships:` guard was the more dangerous half: on an empty result it
    # applied NO filter at all, so a type with no schedules loaded EVERY unpaid
    # invoice on the site into the batch selector. Returning nothing is the safe
    # answer, and is what the non-secure twin does.
    if membership_type:
        # Validate membership type exists
        if not frappe.db.exists("Membership Type", membership_type):
            raise SEPAError(_(f"Invalid membership type: {membership_type}"))

        schedules = frappe.get_all(
            "Membership Dues Schedule", filters={"membership_type": membership_type}, pluck="name"
        )
        if not schedules:
            frappe.local.response["total_eligible"] = 0
            return []
        filters["membership_dues_schedule_display"] = ["in", schedules]

    # Exclude invoices already spoken for by an open Direct Debit Batch (#1217).
    # Not `@handle_api_error`-wrapped: an exception here propagates straight to
    # the caller, which is the desired fail-closed behaviour -- never fall back
    # to "exclude nothing" and silently re-offer an already-batched invoice.
    already_batched = get_open_batch_invoice_names() | get_terminated_member_invoice_names()
    if already_batched:
        filters["name"] = ["not in", list(already_batched)]

    # Get invoices with optimized query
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
            # Aliased `dues_schedule`, NOT `membership`: this column is a Link to
            # Membership Dues Schedule, and `Direct Debit Batch Invoice.membership`
            # is a required Link to Membership. #1227 restored parity with the
            # non-secure twin by copying the twin's alias; #1239 then established
            # that the alias was itself wrong in BOTH, so both now resolve the real
            # Membership below. Kept identical to `load_unpaid_invoices` on purpose
            # -- these two have diverged twice (#1227, #1244).
            #
            # This endpoint has NO JavaScript caller -- nothing in any .js file
            # references `load_unpaid_invoices_secure`, and the button's visibility
            # gate (`can_load_unpaid_invoices`) checks the non-secure function. It
            # is reachable only by direct RPC from a role its Critical Operation
            # Rule admits, so what is maintained here is twin parity.
            "membership_dues_schedule_display as dues_schedule",
        ],
        order_by="due_date",
        limit=limit,
    )

    # #1219: same truncation-visibility fix as the non-secure twin. This
    # endpoint is not `@handle_api_error`-wrapped, but `frappe.local.response`
    # is set the same way regardless of which decorator sits on top.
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
                    -- The real Membership this invoice bills (#1239); NOT
                    -- mds.name, and NOT si.membership, which is populated on
                    -- 0 of 1927 submitted unpaid invoices (measured on veg11).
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
def get_invoice_mandate_info_secure(invoice: str):
    """
    Securely get mandate information for an invoice

    Enhanced with security measures
    """

    # Validate invoice parameter
    if not invoice:
        raise SEPAError(_("Invoice parameter is required"))

    # Verify invoice exists and user has access
    if not frappe.db.exists("Sales Invoice", invoice):
        raise SEPAError(_("Invoice not found: {0}").format(invoice))

    # Log the operation
    log_sepa_event(
        AuditEventType.SEPA_MANDATE_VALIDATED.value,
        details={"invoice": invoice, "operation": "mandate_info_retrieval"},
    )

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
    choice = unambiguous_active_mandate(data.member, "SEPA Batch UI secure: ambiguous mandate (invoice row)")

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


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def validate_invoice_mandate_secure(invoice: str, member: str):
    """
    Securely validate mandate for a specific invoice

    Enhanced with comprehensive security and validation
    """

    # Validate parameters
    if not invoice:
        raise SEPAError(_("Invoice parameter is required"))
    if not member:
        raise SEPAError(_("Member parameter is required"))

    # Verify entities exist
    if not frappe.db.exists("Sales Invoice", invoice):
        raise SEPAError(_("Invoice not found: {0}").format(invoice))
    if not frappe.db.exists("Member", member):
        raise SEPAError(_("Member not found: {0}").format(member))

    # Log the operation
    log_sepa_event(
        AuditEventType.SEPA_MANDATE_VALIDATED.value,
        details={"invoice": invoice, "member": member, "operation": "mandate_validation"},
    )

    try:
        if not frappe.db.exists("Member", member):
            return {"valid": False, "error": _("Member not found")}

        # Same defect as `get_invoice_mandate_info` and, until #584, the same file:
        # the member is given BY NAME, so `ORDER BY sm.creation DESC LIMIT 1` was
        # picking among that member's Active mandates by recency. This one matters
        # more -- `direct_debit_batch.js:578` calls it in a loop over every invoice
        # in the batch and writes iban/bic/mandate_reference/mandate_date into each
        # child row, which is what the SEPA XML is generated from.
        choice = unambiguous_active_mandate(
            member, "SEPA Batch UI secure: ambiguous mandate (batch validation)"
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
def get_batch_analytics_secure(batch_name: str):
    """
    Get detailed analytics for a batch.

    Requires Direct Debit Batch READ on the named batch (#1090), on top of the
    security-tier gate. Writes an audit event. No per-chapter scoping.
    """

    # Validate batch parameter
    if not batch_name:
        raise SEPAError(_("Batch name is required"))

    # Direct Debit Batch READ first, so an unknown and a forbidden name are refused alike (#1090).
    # The exists() below is then only reachable by Administrator.
    require_batch_read_permission(batch_name)

    if not frappe.db.exists("Direct Debit Batch", batch_name):
        raise SEPAError(_("Batch not found: {0}").format(batch_name))

    # Log the operation
    log_sepa_event(
        AuditEventType.SEPA_BATCH_VALIDATED.value,
        details={"batch_name": batch_name, "operation": "analytics_retrieval"},
    )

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
def preview_sepa_xml_secure(batch_name: str):
    """
    Preview SEPA XML content before generation.

    Requires Direct Debit Batch READ on the named batch (#1090), on top of the
    security-tier gate. Writes an audit event. Debtor IBANs are masked (first and last
    4 characters shown); mandate ids and amounts are not. No per-chapter scoping.
    """

    # Validate batch parameter
    if not batch_name:
        raise SEPAError(_("Batch name is required"))

    # Direct Debit Batch READ first, so an unknown and a forbidden name are refused alike (#1090).
    # The exists() below is then only reachable by Administrator.
    require_batch_read_permission(batch_name)

    if not frappe.db.exists("Direct Debit Batch", batch_name):
        raise SEPAError(_("Batch not found: {0}").format(batch_name))

    # Log the operation
    log_sepa_event(
        AuditEventType.SEPA_XML_GENERATED.value,
        details={"batch_name": batch_name, "operation": "xml_preview"},
    )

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

    # Add transaction preview (first 5) with sensitive data protection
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


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def create_sepa_batch_validated_secure(**params):
    """
    Securely create SEPA batch with comprehensive security measures

    Enhanced with:
    - CSRF protection
    - Rate limiting
    - Authorization checks
    - Comprehensive input validation
    - Audit logging
    - Sensitive data handling
    """

    # Log the batch creation attempt
    log_sepa_event(
        AuditEventType.SEPA_BATCH_CREATED.value,
        details={
            "operation": "batch_creation_attempt",
            "params_count": len(params),
            "has_invoice_list": "invoice_list" in params,
            "invoice_count": (
                len(params.get("invoice_list", [])) if isinstance(params.get("invoice_list"), list) else 0
            ),
        },
        severity=AuditSeverity.INFO,
    )

    # Comprehensive input validation
    validation_result = SEPAInputValidator.validate_batch_creation_params(**params)

    if not validation_result["valid"]:
        log_sepa_event(
            "sepa_batch_creation_validation_failed",
            details={
                "errors": validation_result["errors"],
                "warnings": validation_result.get("warnings", []),
            },
            severity=AuditSeverity.WARNING,
        )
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
            log_sepa_event(
                "sepa_batch_creation_duplicate_date",
                details={
                    "batch_date": cleaned_params["batch_date"],
                    "existing_batches": [b.name for b in existing_batches],
                },
                severity=AuditSeverity.WARNING,
            )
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
            log_sepa_event(
                "sepa_batch_creation_invoice_validation_failed",
                details={
                    "validation_errors": invoice_validation_errors,
                    "failed_count": len(invoice_validation_errors),
                    "total_invoices": len(cleaned_params["invoice_list"]),
                },
                severity=AuditSeverity.WARNING,
            )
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

        # Log successful batch creation
        log_sepa_event(
            AuditEventType.SEPA_BATCH_CREATED.value,
            details={
                "batch_name": batch_doc.name,
                "batch_date": cleaned_params["batch_date"],
                "batch_type": cleaned_params["batch_type"],
                "invoice_count": len(validated_invoices),
                "left_out": left_out,
                "total_amount": total_amount,
                "operation": "batch_creation_success",
            },
            severity=AuditSeverity.INFO,
        )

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

    except Exception as e:
        # Log batch creation failure
        log_sepa_event(
            "sepa_batch_creation_system_error",
            details={
                "error_type": type(e).__name__,
                "error_message": str(e),
                "operation": "batch_creation_failed",
            },
            severity=AuditSeverity.ERROR,
        )

        frappe.log_error(f"SEPA batch creation error: {str(e)}", "SEPA Batch Creation")
        return {
            "success": False,
            "errors": [f"Batch creation failed: {str(e)}"],
            "message": "System error during batch creation",
        }


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def validate_batch_invoices_secure(invoice_list: str | list):
    """
    Securely validate a list of invoices for SEPA batch processing

    Enhanced with comprehensive security measures
    """

    import json

    # Log validation attempt
    log_sepa_event(
        AuditEventType.SEPA_BATCH_VALIDATED.value,
        details={
            "operation": "invoice_list_validation",
            "list_type": type(invoice_list).__name__,
            "list_length": len(invoice_list) if isinstance(invoice_list, list) else "unknown",
        },
    )

    # Handle JSON string input
    if isinstance(invoice_list, str):
        try:
            invoice_list = json.loads(invoice_list)
        except json.JSONDecodeError as e:
            log_sepa_event(
                "sepa_invoice_validation_json_error",
                details={
                    "error": str(e),
                    "input_preview": (
                        str(invoice_list)[:100] + "..." if len(str(invoice_list)) > 100 else str(invoice_list)
                    ),
                },
                severity=AuditSeverity.ERROR,
            )
            return {"valid": False, "errors": [f"Invalid JSON format: {str(e)}"], "validated_invoices": []}

    # Use the comprehensive validator
    result = SEPAInputValidator.validate_invoice_list(invoice_list)

    # Log validation result
    log_sepa_event(
        AuditEventType.SEPA_BATCH_VALIDATED.value,
        details={
            "operation": "invoice_list_validation_complete",
            "valid": result["valid"],
            "error_count": len(result.get("errors", [])),
            "warning_count": len(result.get("warnings", [])),
            "validated_count": len(result.get("validated_invoices", [])),
        },
        severity=AuditSeverity.INFO if result["valid"] else AuditSeverity.WARNING,
    )

    return result


# API endpoint to get SEPA validation constraints with security.
# Deliberately below its twin `get_sepa_validation_constraints` (HIGH, #1244): this only returns static
# validation constants (no member or financial data), so it needs neither an audit trail nor CSRF.
@frappe.whitelist()
@standard_api(operation_type=OperationType.UTILITY)
def get_sepa_validation_constraints_secure():
    """
    Securely get SEPA validation constraints for frontend validation

    Enhanced with authorization checks
    """
    from verenigingen.verenigingen_payments.utils.sepa_input_validation import get_sepa_validation_rules

    log_sepa_event(
        "sepa_validation_constraints_retrieved", details={"operation": "validation_constraints_request"}
    )

    return get_sepa_validation_rules()


# Health check endpoint for security monitoring
@frappe.whitelist(allow_guest=False)
@standard_api(operation_type=OperationType.UTILITY)
def sepa_security_health_check():
    """
    Security health check endpoint for monitoring

    Returns status of security systems
    """
    try:
        from verenigingen.utils.security.audit_logging import get_audit_logger
        from verenigingen.utils.security.authorization import get_auth_manager
        from verenigingen.utils.security.csrf_protection import get_csrf_token

        # Test each security component
        health_status = {
            "csrf_protection": {"status": "unknown", "details": {}},
            "rate_limiting": {"status": "unknown", "details": {}},
            "authorization": {"status": "unknown", "details": {}},
            "audit_logging": {"status": "unknown", "details": {}},
        }

        # Test CSRF protection
        try:
            csrf_result = get_csrf_token()
            health_status["csrf_protection"] = {
                "status": "healthy" if csrf_result.get("success") else "error",
                "details": {"token_generated": csrf_result.get("success", False)},
            }
        except Exception as e:
            health_status["csrf_protection"] = {"status": "error", "details": {"error": str(e)}}

        # Test rate limiting (now COR-based)
        try:
            cor_count = frappe.db.count("Critical Operation Rule", {"enabled": 1})
            health_status["rate_limiting"] = {
                "status": "healthy",
                "details": {"backend": "COR", "rules_count": cor_count},
            }
        except Exception as e:
            health_status["rate_limiting"] = {"status": "error", "details": {"error": str(e)}}

        # Test authorization
        try:
            auth_manager = get_auth_manager()
            permissions = auth_manager.get_user_permissions()
            health_status["authorization"] = {
                "status": "healthy",
                "details": {"permissions_count": len(permissions)},
            }
        except Exception as e:
            health_status["authorization"] = {"status": "error", "details": {"error": str(e)}}

        # Test audit logging
        try:
            audit_logger = get_audit_logger()
            health_status["audit_logging"] = {
                "status": "healthy",
                "details": {"logger_available": audit_logger is not None},
            }
        except Exception as e:
            health_status["audit_logging"] = {"status": "error", "details": {"error": str(e)}}

        # Overall health
        all_healthy = all(status["status"] == "healthy" for status in health_status.values())

        return {
            "success": True,
            "overall_health": "healthy" if all_healthy else "degraded",
            "components": health_status,
            "timestamp": frappe.utils.now(),
        }

    except Exception as e:
        return {"success": False, "overall_health": "error", "error": str(e), "timestamp": frappe.utils.now()}
