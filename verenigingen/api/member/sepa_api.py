# Copyright (c) 2025, Verenigingen
# For license information, please see license.txt

"""
SEPA Mandate API - Member SEPA mandate management endpoints.

Extracted from member.py module-level functions for better organization.
All functions maintain backward compatibility through re-exports.

Functions:
    - refresh_sepa_mandates: Sync SEPA mandates child table with actual records
    - get_active_sepa_mandate: Get active mandate for a member (deprecated)
    - create_and_link_mandate_enhanced: Create and link a new mandate (deprecated)
    - derive_bic_from_iban: Derive BIC from IBAN (deprecated)
    - deactivate_old_sepa_mandates: Deactivate old mandates on IBAN change (deprecated)
    - validate_mandate_creation: Validate mandate creation parameters (deprecated)
"""

import frappe
from frappe import _
from frappe.utils import today

from verenigingen.utils.boolean_utils import cbool
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    critical_api,
    high_security_api,
    self_service_api,
)
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.utils.mandate_candidates import (
    cancel_active_mandates,
    carry_forward_purposes,
)


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def refresh_sepa_mandates(member: str):
    """Refresh the SEPA mandates child table by syncing with actual SEPA Mandate records"""
    try:
        member_doc = frappe.get_doc("Member", member)
        result = member_doc.refresh_sepa_mandates_table()
        return result

    except NON_RESUMABLE_DB_ERRORS:
        # sync_member_mandates re-raises 1213/1205 (#2869); do not turn them back into a result.
        raise
    except Exception as e:
        frappe.log_error(f"Error refreshing SEPA mandates for member {member}: {str(e)}")
        return {"success": False, "error": str(e)}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def get_active_sepa_mandate(member: str, iban: str = None):
    """
    Get active SEPA mandate for a member.

    .. deprecated:: 2025-10-14
        Use :func:`verenigingen.services.payment.sepa_mandate_manager.SEPAMandateManager.get_active_mandates` instead.
        This function will be removed in a future version.
    """
    import warnings

    from verenigingen.services.payment.sepa_mandate_manager import get_sepa_mandate_manager

    warnings.warn(
        "get_active_sepa_mandate() is deprecated. Use SEPAMandateManager.get_active_mandates() instead.",
        DeprecationWarning,
        stacklevel=2,
    )

    # Delegate to service. Membership-scoped (#605): the `get_active_sepa_mandate`
    # call in `sepa-utils.js` hides the "Create SEPA Mandate" button when this
    # returns something, so answering with a
    # member's DONATION mandate hid the button that would have created the
    # membership mandate their dues collection needs.
    # Ambiguity is decided per member + purpose, WITHOUT the form's IBAN -- the canonical
    # #607/#2289 rule (`get_active_sepa_mandate_choice`). The form always passes its IBAN,
    # so filtering first would miss two mandates on different IBANs, and an unrelated IBAN
    # would get None, which `sepa-utils.js` reads as "no mandate" and offers Create (#2405).
    from verenigingen.services.payment.sepa_mandate_manager import get_active_sepa_mandate_choice

    manager = get_sepa_mandate_manager()
    if get_active_sepa_mandate_choice(member, "used_for_memberships").is_ambiguous:
        candidates = manager.get_active_mandates(member, purpose="used_for_memberships")
        return {"mandate_ambiguous": True, "mandates": [m.name for m in candidates]}

    mandates = manager.get_active_mandates(member, iban=iban, purpose="used_for_memberships")

    # Return the single mandate or None (legacy API returned single mandate)
    if mandates:
        m = mandates[0]  # SEPA Mandate document, not Member
        return {
            "name": m.name,
            "mandate_id": m.mandate_id,  # ast-skip: SEPA Mandate field
            "status": m.status,
            "iban": m.iban,
            "account_holder_name": m.account_holder_name,  # ast-skip: SEPA Mandate field
        }
    return None


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def create_and_link_mandate_enhanced(
    member: str,
    mandate_id,
    iban: str,
    bic="",
    account_holder_name: str = "",
    mandate_type="Recurring",
    sign_date=None,
    used_for_memberships=1,
    used_for_donations=0,
    notes="",
):
    """
    Create a new SEPA mandate and link it to the member.

    .. deprecated:: 2025-10-14
        Use :func:`verenigingen.services.payment.sepa_mandate_manager.SEPAMandateManager.create_mandate` instead.
        This function will be removed in a future version.

    Note: This function delegates to SEPAMandateManager.create_mandate() which creates mandates in Draft status.
    For Active status, activate the mandate after creation.
    """
    import warnings

    from verenigingen.services.payment.sepa_mandate_manager import get_sepa_mandate_manager

    warnings.warn(
        "create_and_link_mandate_enhanced() is deprecated. Use SEPAMandateManager.create_mandate() instead.",
        DeprecationWarning,
        stacklevel=2,
    )

    # Validate mandatory fields for backward compatibility
    # (Legacy API required these; service auto-generates mandate_id if empty)
    if not mandate_id or not str(mandate_id).strip():
        return {"success": False, "valid": False, "error": _("Mandate ID is required")}
    if not iban or not str(iban).strip():
        return {"success": False, "valid": False, "error": _("IBAN is required for SEPA mandate creation")}
    if not account_holder_name or not str(account_holder_name).strip():
        return {"success": False, "valid": False, "error": _("Account holder name is required")}

    # Convert mandate type to internal format with unknown type warning
    type_mapping = {"One-off": "OOFF", "One-of": "OOFF", "Recurring": "RCUR"}
    if mandate_type not in type_mapping:
        frappe.log_error(
            f"Unknown mandate type '{mandate_type}' for member {member}, defaulting to RCUR",
            "SEPA Mandate Type Warning",
        )
    internal_type = type_mapping.get(mandate_type, "RCUR")

    # Delegate to service with allow_duplicate_iban=True for legacy compatibility
    # Legacy function allowed creating mandates even with existing IBAN
    manager = get_sepa_mandate_manager()
    result = manager.create_mandate(
        member=member,
        iban=iban,
        bic=bic or None,
        account_holder_name=account_holder_name or None,
        mandate_id=mandate_id,
        sign_date=sign_date,
        used_for_memberships=cbool(used_for_memberships),
        used_for_donations=cbool(used_for_donations),
        mandate_type=internal_type,
        notes=notes or None,
        allow_duplicate_iban=True,
    )

    # Convert ValidationResult to legacy dict format (standardized response)
    if result.valid:
        # Activate the mandate for backward compatibility (service creates as Draft)
        # Use get_doc + save to trigger proper hooks and validation
        response_data = dict(result.data) if result.data else {}
        if response_data.get("mandate_name"):
            mandate_doc = frappe.get_doc("SEPA Mandate", response_data["mandate_name"])
            # Cancel first: a member may hold at most one Active mandate (#584), and
            # this flow used to activate without cancelling anything -- which is how
            # two Active mandates came to exist and `get_invoice_mandate_info` came
            # to pick between them by recency. Purposes are carried forward so a
            # donations-only replacement cannot silently end membership collections.
            wanted = [f for f in ("used_for_memberships", "used_for_donations") if mandate_doc.get(f)]
            superseded = cancel_active_mandates(
                member,
                f"Replaced by mandate {mandate_doc.mandate_id} on {today()}",
                purposes=wanted,
            )
            carry_forward_purposes(mandate_doc, superseded["purposes"])
            mandate_doc.status = "Active"
            mandate_doc.is_active = 1
            mandate_doc.save()
            response_data["status"] = "Active"  # Update return data to reflect actual status

            # Also mark this mandate as current in the member's sepa_mandates child table
            # (Legacy API expected is_current=1 for newly created mandates)
            member_doc = frappe.get_doc("Member", member)
            for link in member_doc.sepa_mandates:
                if link.sepa_mandate == mandate_doc.name:
                    link.is_current = 1
                    link.status = "Active"
                    break
            member_doc.save()

        return {"success": True, "valid": True, **response_data}
    else:
        response = {"success": False, "valid": False, "error": result.message}
        if result.errors:
            response["errors"] = result.errors
        return response


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def derive_bic_from_iban(iban: str):
    """
    Derive BIC from IBAN for Dutch banks.

    .. deprecated:: 2025-10-14
        Use :func:`verenigingen.utils.validation.iban_validator.derive_bic_from_iban` instead.
        This function will be removed in a future version.
    """
    import warnings

    from verenigingen.utils.validation.iban_validator import derive_bic_from_iban as _derive_bic

    warnings.warn(
        "member.derive_bic_from_iban() is deprecated. Use iban_validator.derive_bic_from_iban() instead.",
        DeprecationWarning,
        stacklevel=2,
    )

    # Delegate to canonical implementation
    bic = _derive_bic(iban)
    return {"bic": bic} if bic else {"bic": None}


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def deactivate_old_sepa_mandates(member: str, new_iban):
    """
    Deactivate old SEPA mandates when IBAN changes.

    .. deprecated:: 2025-10-14
        Use :func:`verenigingen.services.payment.sepa_mandate_manager.SEPAMandateManager.deactivate_mandates_for_iban_change` instead.
        This function will be removed in a future version.
    """
    import warnings

    from verenigingen.services.payment.sepa_mandate_manager import get_sepa_mandate_manager

    warnings.warn(
        "deactivate_old_sepa_mandates() is deprecated. Use SEPAMandateManager.deactivate_mandates_for_iban_change() instead.",
        DeprecationWarning,
        stacklevel=2,
    )

    # Delegate to service
    manager = get_sepa_mandate_manager()
    result = manager.deactivate_mandates_for_iban_change(member, new_iban)

    # Convert ValidationResult to legacy dict format (standardized response)
    if result.valid:
        return {"success": True, "valid": True, **(result.data or {})}
    else:
        response = {"success": False, "valid": False, "error": result.message}
        if result.errors:
            response["errors"] = result.errors
        return response


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def validate_mandate_creation(
    member: str, iban: str, mandate_id, used_for_memberships=1, used_for_donations=0
):
    """
    Validate mandate creation parameters and check for existing mandates.

    .. deprecated:: 2025-10-14
        Use :func:`verenigingen.services.payment.sepa_mandate_manager.SEPAMandateManager.validate_mandate_creation` instead.
        This function will be removed in a future version.
    """
    import warnings

    from verenigingen.services.payment.sepa_mandate_manager import get_sepa_mandate_manager

    warnings.warn(
        "validate_mandate_creation() is deprecated. Use SEPAMandateManager.validate_mandate_creation() instead.",
        DeprecationWarning,
        stacklevel=2,
    )

    # Delegate to service with allow_duplicate_iban=True for legacy behavior
    # Legacy API returned valid=True with warning for duplicate IBAN
    manager = get_sepa_mandate_manager()
    result = manager.validate_mandate_creation(member, iban, mandate_id, allow_duplicate_iban=True)

    # Convert ValidationResult to legacy dict format (standardized response)
    if result.valid:
        response = {"success": True, "valid": True, **(result.data or {})}
        # Check for existing mandate with same IBAN and add warning (legacy behavior)
        # Only a mandate OVERLAPPING what the caller is about to create counts as
        # one that "will be replaced" -- which is what `create_mandate_with_values`
        # in `sepa-utils.js` says on this key before calling
        # `create_and_link_mandate_enhanced`, whose supersession is itself
        # purpose-scoped. Unscoped, this named the
        # member's donation mandate, which is left alone; hard-coded to memberships
        # it would name their membership mandate on a donation-only creation. The
        # purposes come from the same two values the caller passes to the create
        # call (#605).
        wanted = [
            flag
            for flag, on in (
                ("used_for_memberships", used_for_memberships),
                ("used_for_donations", used_for_donations),
            )
            if cbool(on)
        ]
        existing_mandates = manager.get_active_mandates(member, iban=iban)
        if wanted:
            existing_mandates = [m for m in existing_mandates if any(getattr(m, flag, 0) for flag in wanted)]
        if existing_mandates:
            response["existing_mandate"] = existing_mandates[0].mandate_id
            response["warning"] = _("An active mandate already exists for this IBAN: {0}").format(
                existing_mandates[0].mandate_id
            )
        return response
    else:
        response = {"success": False, "valid": False, "error": result.message}
        if result.errors:
            response["errors"] = result.errors
        return response


@frappe.whitelist(allow_guest=False)
@self_service_api(operation_type=OperationType.FINANCIAL, implicit_allowed=True)
def setup_sepa_direct_debit(
    iban: str = None, account_holder_name: str = None, consent=None, consent_text_hash: str = None
):
    """
    Set up SEPA Direct Debit for the current member.

    Creates or updates bank details and creates a new SEPA mandate.

    Args:
        iban: International Bank Account Number
        account_holder_name: Name on the bank account
        consent: Explicit consent to the mandate text (#2464). Anything but an
            explicit yes is refused, before any write.
        consent_text_hash: Hash of the mandate text the member was shown; a changed
            Settings text is refused so consent is never recorded to unseen text.

    Returns:
        Dict with success status and mandate details
    """
    from frappe.utils import today

    from verenigingen.services.payment.sepa_mandate_consent import (
        check_member_consent,
        record_member_consent,
    )
    from verenigingen.utils.member_utils import (
        get_current_user_member_name_required,
        validate_member_ownership,
    )
    from verenigingen.utils.validation.iban_validator import derive_bic_from_iban, validate_iban

    # Server-side consent gate (#2464). First, so a refusal is the same whatever else is
    # wrong with the request, and nothing below has been written yet.
    consent_text, refusal = check_member_consent(consent, consent_text_hash)
    if refusal:
        return refusal

    # Get form data if not provided as parameters
    if not iban:
        iban = frappe.local.form_dict.get("iban", "")
    if not account_holder_name:
        account_holder_name = frappe.local.form_dict.get("account_holder_name", "")

    # Clean input
    iban = iban.replace(" ", "").upper().strip() if iban else ""
    account_holder_name = account_holder_name.strip() if account_holder_name else ""

    # Validate required fields
    if not iban:
        return {"success": False, "error": _("IBAN is required")}
    if not account_holder_name:
        return {"success": False, "error": _("Account holder name is required")}

    # Validate IBAN format
    validation_result = validate_iban(iban)
    if not validation_result.get("valid"):
        return {"success": False, "error": validation_result.get("message", _("Invalid IBAN format"))}

    # Get and validate member
    member_name = get_current_user_member_name_required()
    # allow_admin=True per #1101 (staff may act on a member's behalf). NOTE:
    # member_name above is always the CALLER's own record (no target-member
    # parameter exists on this endpoint), so this can never see a mismatch and
    # allow_admin has no observable effect here today -- a staff caller with no
    # Member record of their own still fails one line earlier, at
    # get_current_user_member_name_required(). Making this endpoint actually
    # actionable on another member's behalf needs a caller-supplied target
    # parameter, tracked separately (#1101 comment).
    validate_member_ownership(member_name, _("You can only update your own bank details"), allow_admin=True)

    member = frappe.get_doc("Member", member_name)

    # Derive BIC for Dutch IBANs
    bic = derive_bic_from_iban(iban) or ""

    try:
        # Update member bank details with ignore_permissions: the Member write
        # DocPerm for plain members is if_owner-gated, but member records are owned
        # by the staff who created them, so a self-service member can never satisfy
        # the framework write check on their OWN record (and secure_document_operation
        # can't help — it escalates to a system user, which plain members may not
        # request). Ownership was already verified via validate_member_ownership
        # above, and Member.validate() (IBAN history, etc.) still runs under
        # ignore_permissions — only the mis-fitting if_owner perm check is skipped.
        member.iban = iban
        member.bic = bic
        member.bank_account_name = account_holder_name
        member.payment_method = "SEPA Direct Debit"
        # Security: self-service caller verified as the record owner via
        # validate_member_ownership above; ignore_permissions only skips the
        # mis-fitting if_owner DocPerm, Member.validate() still runs.
        member.save(ignore_permissions=True)

        # Check for an existing active MEMBERSHIP mandate with the same IBAN. The
        # block below creates `used_for_memberships: 1`, and the supersede call
        # under it is already purpose-scoped -- this guard was not, so a member's
        # donation mandate on the same account would have suppressed the membership
        # mandate this endpoint exists to set up (#605).
        #
        # `iban` here is the cleaned (unspaced, uppercase) input, but
        # `SEPAMandate.validate_iban` reformats the stored value WITH spaces
        # before saving -- so filtering the DB query on `iban` directly never
        # matched, and this guard was unreachable: every repeat call cancelled
        # the mandate it had just created and minted a new mandate_id for no
        # reason (#624). Compare the normalized form instead, in Python, the
        # same way `member_utils.need_new_mandate` already does.
        #
        # No `is_active` filter, for the same reason the supersede call below
        # drops it: `status` is the field this guard and the batch query both
        # read, and a row with status Active but is_active 0 would otherwise
        # slip past this guard and get superseded and re-minted.
        active_membership_mandates = frappe.get_all(
            "SEPA Mandate",
            filters={
                "member": member_name,
                "status": "Active",
                "used_for_memberships": 1,
            },
            fields=["name", "mandate_id", "iban"],
        )
        existing_mandate = next(
            (m for m in active_membership_mandates if (m.iban or "").replace(" ", "").upper() == iban),
            None,
        )

        if existing_mandate:
            # Mandate already exists for this IBAN
            return {
                "success": True,
                "message": _("Bank details updated. Your existing SEPA mandate remains active."),
                "mandate_id": existing_mandate.mandate_id,
                "redirect": "/payment_dashboard?success=bank_details_updated",
            }

        # Deactivate any other active mandates for this member. Note the filter no
        # longer requires is_active=1: `status` is the field the guard and the batch
        # query both read, and a row with status Active but is_active 0 would have
        # been left behind to block the new mandate.
        # Membership self-service: supersede only the membership mandate, so a
        # member's separate donation mandate keeps collecting (#584).
        superseded = cancel_active_mandates(
            member_name,
            f"Replaced by a new mandate on {today()}",
            purposes=["used_for_memberships"],
        )

        # Generate unique mandate ID
        mandate_id = _generate_sepa_mandate_id(member_name)

        # Create new SEPA mandate
        mandate = frappe.get_doc(
            {
                "doctype": "SEPA Mandate",
                "mandate_id": mandate_id,
                "member": member_name,
                "account_holder_name": account_holder_name,
                "iban": iban,
                "bic": bic,
                "status": "Active",
                "is_active": 1,
                "mandate_type": "RCUR",
                "scheme": "SEPA",
                "sign_date": today(),
                # This is the membership self-service flow, so memberships stays on
                # (set below); donations/other are carried forward from whatever was
                # superseded, so a replacement cannot silently narrow what the member
                # is collected for (#584).
                "used_for_donations": 1 if superseded["purposes"]["used_for_donations"] else 0,
                "used_for_other": 1 if superseded["purposes"]["used_for_other"] else 0,
                "first_collection_date": frappe.utils.add_days(today(), 5),
                "used_for_memberships": 1,
                "frequency": "Monthly",
            }
        )
        record_member_consent(mandate, consent_text)
        mandate.insert()

        frappe.db.commit()

        frappe.logger().info(
            f"SEPA mandate {mandate_id} created for member {member_name} by user {frappe.session.user}"
        )

        return {
            "success": True,
            "message": _("SEPA Direct Debit has been set up successfully. Your mandate is now active."),
            "mandate_id": mandate_id,
            "mandate_name": mandate.name,
            "redirect": "/payment_dashboard?success=sepa_mandate_created",
        }

    except Exception as e:
        frappe.log_error(f"SEPA setup failed for member {member_name}: {str(e)}", "SEPA Setup Error")
        return {"success": False, "error": _("Failed to set up SEPA Direct Debit: {0}").format(str(e))}


def _generate_sepa_mandate_id(member_name: str) -> str:
    """Generate a unique SEPA mandate ID for this member.

    Delegates to `SEPAMandateManager.generate_mandate_reference`, which locks
    the per-member-per-day sequence (`FOR UPDATE`) before allocating it. The
    former implementation counted ALL mandates created today with no member
    scoping and no locking -- so `member_name` was accepted but never read --
    and two members completing SEPA setup in the same window could read the
    same count and mint the same `mandate_id`, which is `unique: 1` on SEPA
    Mandate (#624).
    """
    from verenigingen.services.payment.sepa_mandate_manager import get_sepa_mandate_manager

    return get_sepa_mandate_manager().generate_mandate_reference(member_name)
