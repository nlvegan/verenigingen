"""
API endpoints for reviewing and managing membership applications
"""

import html
import json

import frappe
from frappe import _
from frappe.utils import getdate, now_datetime, today

from verenigingen.services.member.account.member_user_account_service import (
    create_secure_user_account_for_member,
)
from verenigingen.services.member.approval.member_approval_service import (
    create_member_iban_history,
    resolve_membership_type,
    validate_membership_type_for_approval,
)
from verenigingen.services.volunteer.volunteer_activation_service import activate_volunteer_record
from verenigingen.utils.constants import Roles
from verenigingen.utils.member_utils import get_volunteer_for_member
from verenigingen.utils.safe_error_logging import safe_log_error
from verenigingen.utils.secure_operations import authorised_follow_on_steps
from verenigingen.utils.security.api_security_framework import high_security_api, standard_api
from verenigingen.utils.security.audit_logging import log_security_event
from verenigingen.utils.status_transition_guard import owned_by_status_flow
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, rollback_to_savepoint
from verenigingen.utils.validation.api_validators import APIValidator
from verenigingen.verenigingen.doctype.membership.membership import ENDED_STATUSES, _lock_memberships


def _sanitize_application_name(application_name, operation_label):
    """Sanitize the raw application_name before anything uses it (the permission check, the advisory lock
    name, the lookup): HTML-escaped, and refused as invalid input past 255 characters rather than reaching
    the database. Applied first, so it cannot tell an unknown name from a foreign one.

    Raises:
        frappe.ValidationError: On sanitization failure.
    """
    try:
        return APIValidator.sanitize_text(str(application_name), max_length=255)
    except frappe.ValidationError:
        raise
    except Exception as e:
        log_security_event(
            "validation_failed",
            {"message": f"Input validation failed for {operation_label}: {str(e)}"},
            severity="warning",
        )
        frappe.throw(_("Invalid input data provided"))


def _refuse_unknown_chapter(chapter):
    """Refuse, before anything is written, an approval that names a chapter the caller may not
    assign. Shared with the application-record approval path (#1765), so both refuse alike.

    #1860 (maintainer ruling): a chapter that does not exist is refused (it used to approve the
    member with no chapter row).
    #1908 (maintainer ruling): a chapter-scoped approver (get_user_manageable_chapters() is not
    "all") may only assign a chapter it manages. Both cases get the SAME message, so a scoped
    caller cannot tell an unknown chapter from an existing one it does not manage (otherwise the
    refusal would reveal unpublished chapter names).
    """
    if not chapter:
        return
    from verenigingen.services.chapter.chapter_security import get_user_manageable_chapters

    manageable = get_user_manageable_chapters()
    assignable = frappe.db.exists("Chapter", chapter) and (
        manageable == "all" or chapter in (manageable or [])
    )
    if not assignable:
        frappe.throw(_("Chapter {0} cannot be assigned").format(chapter))


def _sanitize_text_fields(text_fields):
    """Sanitize text input fields for API endpoints.

    Args:
        text_fields: Dict of {field_name: (value, max_length, allow_html)} to sanitize.
            If allow_html is omitted, defaults to True.

    Returns:
        Dict of {field_name: sanitized_value}.
    """
    sanitized = {}
    if not text_fields:
        return sanitized

    for field_name, spec in text_fields.items():
        value, max_length = spec[0], spec[1]
        allow_html = spec[2] if len(spec) > 2 else True
        if value:
            sanitized[field_name] = APIValidator.sanitize_text(
                str(value), max_length=max_length, allow_html=allow_html
            )
        else:
            sanitized[field_name] = value

    return sanitized


def _raw_text_fields(text_fields):
    """Free text that is stored raw and escaped ONCE, where it is rendered (mail body, status page, timeline).

    Args:
        text_fields: Dict of {field_name: (value, max_length)}.

    The @high_security_api wrapper has already HTML-escaped every keyword argument (it decodes entities
    first, then escapes), so the entities are decoded here: left as they are they would be escaped again at
    render and the applicant would read "&amp;#x27;" for an apostrophe (#2391). ONLY for text that is
    escaped at every sink. Identifiers (membership type, chapter, template name) reach `frappe.throw`
    messages that Desk renders as HTML, so they stay on the decorator's escaping.
    """
    return {
        field_name: (
            APIValidator.sanitize_text(html.unescape(str(value)), max_length=max_length, allow_html=True)
            if value
            else value
        )
        for field_name, (value, max_length) in text_fields.items()
    }


def _activate_pending_chapter_memberships(member, applied_chapter):
    """Activate the Pending Chapter Member row of the chapter the application was for.

    ``materialise_member`` writes that row Pending when the application names a chapter (since #1765 the
    application form writes no row at submit time); approval flips it to ``Active`` so the member's chapter
    assignment is real. Only that chapter's row is touched (#2064): a Pending row in any OTHER chapter is a
    request that chapter's board has not decided (``request_to_join``), and approving an application does not
    decide it. No applied chapter (the applicant named none) means nothing to activate.

    Note on Chapter Member SQL: it is a child table on Chapter, so the chapter name lives in ``parent``.

    A row that cannot be activated FAILS the approval (#2975, maintainer ruling 2026-11-25, as #2133 for a
    missing dues schedule): the caller's savepoint rolls the whole approval back, so a member is never left
    Active and billed with the chapter row still Pending. The helper's own exception propagates (1213/1205
    included); a falsy answer, the helper's swallowed-failure shape, is raised here.
    """
    activated = []
    if not applied_chapter:
        return activated
    from verenigingen.utils.application_helpers import activate_pending_chapter_membership

    pending = frappe.db.sql(
        """
        SELECT parent AS chapter
        FROM `tabChapter Member`
        WHERE member = %s AND parent = %s AND status = 'Pending'
        """,
        (member.name, applied_chapter),
        as_dict=True,
    )
    for row in pending:
        if not activate_pending_chapter_membership(member, row.chapter):
            frappe.throw(
                _(
                    "The membership row in chapter {0} could not be activated, so the approval was not completed."
                ).format(row.chapter)
            )
        activated.append(row.chapter)
    return activated


def _activate_pending_rows_before_invoice(member, applied_chapter, reviewer_chapter):
    """Activate the Pending chapter rows an approval decides, BEFORE the first invoice is created (#2916).

    Every invoice attribution reader resolves the chapter through get_member_primary_chapter, which counts
    Active rows only, so a row activated after the invoice left custom_member_chapter empty.
    The application's own chapter is activated; so is the reviewer's chapter when it already holds a Pending
    row (the reviewer assigning it is the decision). Pending rows in any other chapter stay Pending (#2064).
    Returns the activated chapters: the Member is still Pending here, so Chapter.on_update sends no join mail
    (it tells the board only of an Active member) and the caller sends it once the Member is Active (#1843).
    """
    activated = _activate_pending_chapter_memberships(member, applied_chapter)
    if reviewer_chapter and reviewer_chapter != applied_chapter:
        activated += _activate_pending_chapter_memberships(member, reviewer_chapter)
    return activated


def _create_pending_row_for_reviewer_chapter(member, reviewer_chapter):
    """Write the reviewer's chapter row Pending BEFORE the first invoice when the applicant has none (#2943).

    assign_member_to_chapter cannot make it that early: #1797 needs the Member Active when add_member derives
    a new row's enabled/status. So the row is written the way the application flow writes its own
    (create_pending_chapter_membership) and activated by _activate_pending_rows_before_invoice. Any existing
    row, whatever its status (a rejoin's disabled row, #2210), is left for add_member: one row per member and
    chapter. Returns whether this call wrote the row; a write that fails FAILS the approval (#3204, as #2975
    does for the activation): the writer raises and the caller's savepoint rolls the approval back.
    """
    from verenigingen.utils.application_helpers import create_pending_chapter_membership

    if not reviewer_chapter or frappe.db.exists(
        "Chapter Member", {"member": member.name, "parent": reviewer_chapter}
    ):
        return False
    return bool(create_pending_chapter_membership(member, reviewer_chapter))


def _reenable_ended_row_before_invoice(member, chapters):
    """Reactivate a rejoining applicant's earlier disabled/Inactive row in the assigned chapters, BEFORE the
    first invoice (#2953, maintainer ruling 2026-11-25).

    #2943's writer leaves an existing row of any status for add_member (one row per member and chapter,
    #2210), which re-enables it only after the core, so the first invoice had no chapter. The row is
    brought back the way an application's row is written, enabled and Pending, so that
    _activate_pending_rows_before_invoice flips it Active through the same step (and its history entry).
    request_to_join cannot do this: it refuses a Member that is not Active (#2021). Rows that are Pending
    or already live are left alone, as are rows in chapters the approval does not name.
    Returns the chapters whose row was re-enabled; a failed write is logged and leaves the row for
    assign_member_to_chapter after the core, as before.
    """
    from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

    reenabled = []
    for chapter in dict.fromkeys(c for c in chapters if c):
        try:
            if _reenable_ended_row(member, chapter):
                reenabled.append(chapter)
        except NON_RESUMABLE_DB_ERRORS:
            # A 1213 rolled the whole transaction back: carrying on would approve against lost writes.
            raise
        except Exception:  # noqa: BLE001
            frappe.log_error(
                title="Approval Chapter Row Not Reactivated",
                message=f"Member {member.name}, chapter {chapter}:\n{frappe.get_traceback()}",
            )
    return reenabled


def _reenable_ended_row(member, chapter):
    from verenigingen.utils.secure_operations import secure_document_operation

    chapter_doc = frappe.get_doc("Chapter", chapter)
    row = next((r for r in chapter_doc.members if r.member == member.name), None)
    if not row or row.status == "Pending" or (row.enabled and row.status != "Inactive"):
        return False
    row.enabled = 1
    row.status = "Pending"
    row.leave_reason = None
    result = secure_document_operation(
        operation="save",
        doc=chapter_doc,
        justification=f"Reactivate rejoining member {member.name} in chapter {chapter}",
        required_permissions=["Chapter:write"],
        allow_system_user=True,
    )
    if not result.success:
        frappe.throw(_("Failed to reactivate chapter member: {0}").format("; ".join(result.errors)))
    return True


def _finish_reviewer_chapter_row(member, chapter, reenabled=False):
    """What assign_member_to_chapter does for a NEW row, for a row written before the core (#2943).

    Once the row exists add_member answers already_exists and stops, which skips the tracking fields, the
    audit comment (#2196) and the member's welcome mail it writes for a new row. The Member is Active now,
    so a row still Pending is activated here, as it was when add_member wrote it (an early activation that
    fails fails the approval since #2975, so this is normally a no-op). As in add_member (#1842) the comment,
    tracking fields and mail follow only a row that really is Active and enabled: if it is still not, the
    failure is logged with the member and chapter and none of the three is written. add_member cannot be the fallback for it: the row exists, so it answers already_exists.
    A rejoiner's re-enabled row (#2953) gets what add_member's re-enable branch wrote: a "Re-enabled" comment,
    the tracking fields, and NO welcome mail.
    Returns the chapters this call activated, for the board join mail.
    """
    from verenigingen.services.chapter.chapter_membership_manager import ChapterMembershipManager

    activated = _activate_pending_chapter_memberships(member, chapter)
    row = frappe.db.get_value(
        "Chapter Member", {"member": member.name, "parent": chapter}, ["status", "enabled"]
    )
    if not row or row[0] != "Active" or not row[1]:
        # Deliberate post-core last resort: the #2975 ruling is enforced pre-core; raising after the core is worse.
        frappe.log_error(
            title="Approval Chapter Row Not Activated",
            message=f"Member {member.name}: the reviewer-assigned row in chapter {chapter} is still "
            f"{row and row[0]} (enabled={row and row[1]}) after approval, so no welcome mail, audit comment "
            "or tracking fields were written. Activate it by hand.",
        )
        return activated
    chapter_doc = frappe.get_doc("Chapter", chapter)
    chapter_doc.member_manager.create_comment(  # ast-skip: @property not field
        "Info",
        (_("Re-enabled member {0}") if reenabled else _("Added member {0} to chapter")).format(
            member.full_name
        ),
    )
    ChapterMembershipManager._update_member_tracking_fields(
        member_id=member.name, reason="Membership application approval", assigned_by=frappe.session.user
    )
    if not reenabled and ChapterMembershipManager._assignment_notifications_wanted(None):
        chapter_doc.communication_manager.notify_member_added(member.name)  # ast-skip: @property not field
    return activated


def _tell_boards_of_activated_joins(member, chapters):
    """The #1843 board join mail for rows activated before the Member became Active (see above)."""
    from verenigingen.verenigingen.doctype.chapter.managers.member_manager import MemberManager

    for chapter_name in chapters:
        MemberManager(frappe.get_doc("Chapter", chapter_name)).notify_board_of_activated_join(member.name)


def assign_member_to_chapter(member, chapter, notify=None):
    """
    Assign member to chapter using centralized ChapterMembershipManager.

    This ensures proper history tracking and avoids race conditions.

    Args:
        member: Member document
        chapter: Chapter name
        notify: Override for notification sending (None = use global setting)
    """
    if not chapter:
        return

    try:
        from verenigingen.services.chapter.chapter_membership_manager import ChapterMembershipManager

        result = ChapterMembershipManager.assign_member_to_chapter(
            member_id=member.name,
            chapter_name=chapter,
            reason="Membership application approval",
            assigned_by=frappe.session.user,
            notify=notify,  # Pass through notification override
        )

        # already_exists is the ordinary case of approving with the applicant's own chapter or a chapter
        # holding the member's Pending row (add_member leaves that row; _activate_pending_chapter_memberships
        # flips the applied and the reviewer's chapter before the core), so only other outcomes are failures. The
        # approval still proceeds, so they must reach the Error Log: frappe.logger() writes
        # nowhere anyone reads (#1797).
        if not result.get("success") and result.get("action") != "already_exists":
            frappe.log_error(
                title="Approval Chapter Assignment Failed",
                message=f"Member {member.name}, chapter {chapter}: "
                f"{result.get('error') or result.get('message') or 'unknown error'}",
            )

    except NON_RESUMABLE_DB_ERRORS:
        # Not "non-critical": after a 1213 the approval's own writes are gone too (#2652).
        raise
    except Exception:
        # Non-critical: the approval still proceeds, but the failure must be visible.
        frappe.log_error(
            title="Approval Chapter Assignment Failed",
            message=f"Member {member.name}, chapter {chapter}:\n{frappe.get_traceback()}",
        )


def _handle_idempotent_approval(member_name):
    """Check if member is already approved and return existing data if so.

    Returns dict with existing membership/invoice data if already approved, None otherwise.
    """
    # for_update performs a locking "current read" that returns the latest
    # COMMITTED application_status rather than this transaction's REPEATABLE READ
    # snapshot. This is what lets a concurrent approval (running under the
    # per-member advisory lock acquired by the caller) observe a racing winner's
    # committed Approved status and short-circuit, without committing the caller's
    # own transaction. Harmless for the direct unit-test callers (brief row lock).
    member_status = frappe.db.get_value(
        "Member", member_name, ["application_status", "status"], as_dict=True, for_update=True
    )
    if member_status and member_status.application_status == "Approved":
        frappe.logger().info(
            f"Member {member_name} already approved (application_status=Approved), returning existing approval"
        )
        existing_membership = frappe.db.get_value(
            "Membership", {"member": member_name, "status": "Active", "docstatus": 1}, "name"
        )
        existing_invoice = frappe.db.get_value(
            "Sales Invoice",
            {"customer": frappe.db.get_value("Member", member_name, "customer"), "docstatus": 1},
            "name",
            order_by="creation desc",
        )
        return {
            "success": True,
            "message": _("Member application already approved"),
            "membership": existing_membership,
            "invoice": existing_invoice,
            "idempotent": True,
        }
    return None


def _refuse_if_terminated_after_application(member):
    """Refuse approval when the member's most recent Executed termination
    postdates this application's application_date -- see the call site for
    why a silent approval would be wrong here."""
    termination = frappe.db.get_value(
        "Membership Termination Request",
        {"member": member.name, "status": "Executed"},
        ["name", "termination_date", "execution_date"],
        order_by="execution_date desc",
        as_dict=True,
    )
    if not termination or not member.application_date:
        return

    effective_date = termination.termination_date or termination.execution_date
    if effective_date and getdate(effective_date) > getdate(member.application_date):
        frappe.throw(
            _(
                "This member was terminated on {0}, after this application was submitted on {1}. "
                "Please review this case manually before approving."
            ).format(
                frappe.utils.format_date(effective_date),
                frappe.utils.format_date(member.application_date),
            )
        )


def _prepare_approval_fields(member, membership_type, notes):
    """Build approval fields dict for create_membership_on_approval().

    Includes conditional review_notes and fee_override_reason.
    """
    approval_fields = {
        "application_status": "Approved",
        "status": "Active",
        "member_since": today(),
        "reviewed_by": frappe.session.user,
        "review_date": now_datetime(),
        "selected_membership_type": membership_type,
    }
    if notes:
        approval_fields["review_notes"] = notes

    # If member has custom dues rate, set fee_override_reason to satisfy validation
    if hasattr(member, "dues_rate") and member.dues_rate:
        if not hasattr(member, "fee_override_reason") or not member.fee_override_reason:
            approval_fields["fee_override_reason"] = "Application approval"

    return approval_fields


def _calculate_billing_amount(member, invoice, membership_type_doc):
    """Calculate billing amount with 3-way fallback: invoice -> member rate -> membership type minimum."""
    billing_amount = 0
    if invoice and hasattr(invoice, "grand_total"):
        billing_amount = invoice.grand_total
    elif hasattr(member, "dues_rate") and member.dues_rate:
        billing_amount = member.dues_rate
    else:
        billing_amount = membership_type_doc.minimum_amount

    frappe.logger().info(
        f"Billing amount for approval response: {billing_amount} "
        f"(source: {'invoice' if invoice and hasattr(invoice, 'grand_total') else 'member_rate' if hasattr(member, 'dues_rate') and member.dues_rate else 'membership_type'})"
    )
    return billing_amount


def _activate_volunteer_if_requested(member, activate_as_volunteer):
    """Handle volunteer activation based on interest flag and activation checkbox.

    4-way branch: interest+activate, interest-only, activate-only, neither.
    Returns should_activate_volunteer flag for role profile selection.
    """
    should_activate_volunteer = False
    has_volunteer_interest = (
        hasattr(member, "interested_in_volunteering") and member.interested_in_volunteering
    )

    if has_volunteer_interest and activate_as_volunteer:
        # Full activation: checkbox was checked for member with volunteer interest
        # Validate age requirement (volunteers must be 16+)
        if member.birth_date:
            from verenigingen.utils.validation_utilities import AgeValidator

            age_result = AgeValidator.validate_age(
                member.birth_date, context="volunteer", throw_on_error=False
            )
            # AgeValidator.validate_age returns an AgeValidationResult object
            # (attributes is_valid/message), not a dict — use attribute access.
            if not age_result.is_valid:
                frappe.throw(
                    _("Cannot activate as volunteer: {0}").format(
                        age_result.message or "Age requirement not met"
                    )
                )

        try:
            activate_volunteer_record(member)
            should_activate_volunteer = True
            frappe.logger().info(
                f"Activated volunteer record for {member.name} during approval (full activation)"
            )
        except NON_RESUMABLE_DB_ERRORS:
            # A 1213 rolled the whole transaction back: carrying on would approve against lost writes.
            raise
        except Exception:  # swallow-ok: the approval stands with a warning (ruling #3051, 2026-11-27)
            frappe.log_error(
                title="Volunteer activation failed",
                message=f"Member {member.name}:\n{frappe.get_traceback()}",
            )
            member.flags.volunteer_activation_failed = True
    elif has_volunteer_interest:
        # Interest-only: volunteer record exists but no full activation requested
        frappe.logger().info(
            f"Volunteer interest registered for {member.name} - full activation deferred (checkbox not checked)"
        )
    elif activate_as_volunteer:
        # Edge case: explicit activation requested but no volunteer interest flag
        frappe.logger().warning(
            f"Cannot activate as volunteer for {member.name} - no interested_in_volunteering flag set"
        )

    return should_activate_volunteer


def _account_meta(user_creation_result):
    """The account outcome's ``action`` / ``account_request`` live under ``meta``.

    ``create_secure_user_account_for_member`` returns ``OperationResult.to_dict()``, which
    nests them there; reading them at the top level never matched (#1739). The failure dicts
    built in ``_create_user_account_safe`` have no ``meta`` and yield ``{}``.
    """
    return user_creation_result.get("meta") or {}


def _create_user_account_safe(member, should_activate_volunteer):
    """Create user account with error handling. Non-critical - approval continues on failure."""
    user_creation_result = {"success": False, "error": "Not attempted"}
    try:
        user_creation_result = create_secure_user_account_for_member(
            member, activate_as_volunteer=should_activate_volunteer
        )
    except NON_RESUMABLE_DB_ERRORS:
        # 1213/1205 (#4443, #3002): the approval's transaction is gone or half-applied, so the approval
        # fails (maintainer ruling 2026-12-18); only ordinary errors let it continue.
        raise
    except Exception as e:
        safe_log_error(
            "User account creation failed", f"User account creation failed for {member.name}: {str(e)}"
        )
        user_creation_result = {"success": False, "error": "Account creation failed"}
        # Continue with approval - user accounts can be created manually later

    # AccountCreationManager handles all user document management
    # including role assignment, refreshing, and linking - no manual intervention needed
    account_meta = _account_meta(user_creation_result)
    if account_meta.get("action") == "queued_secure":
        frappe.logger().info(
            f"User account creation queued for member {member.name} - AccountCreationManager will handle all user setup"
        )
    elif user_creation_result.get("success"):
        frappe.logger().info(
            f"User account {'linked' if account_meta.get('action') == 'linked_existing' else 'processed'} for member {member.name}"
        )

    return user_creation_result


def _send_approval_email_safe(member, invoice, membership_type_doc):
    """Send approval email with nested error handling. Fire-and-forget for the approval.

    Returns (sent, skipped_reason). The mail service answers success with `skipped` set when it deliberately
    sent nothing (emails off, notification disabled, cooldown, opt-out): that is NOT sent, which the retry
    needs to know so it keeps its marker. The approval ignores the return value, and a skip is still silent
    there, as before.
    """
    sent = False
    skipped_reason = None
    try:
        email_result = send_approval_notification(member, invoice, membership_type_doc)
        data = email_result.data if email_result and email_result.success else None
        if isinstance(data, dict) and data.get("skipped"):
            skipped_reason = data.get("reason") or _("not specified")
        else:
            sent = bool(email_result and email_result.success)
        if not sent and not skipped_reason:
            frappe.log_error(
                f"Approval email failed for {member.name} ({member.email}): {'; '.join(email_result.errors or []) if email_result else 'No result returned'}",
                "Approval Email Failed",
            )
            frappe.msgprint(
                _(
                    "⚠️ Approval successful, but email notification failed. Please check error logs or send the approval email manually."
                ),
                title=_("Email Warning"),
                indicator="orange",
            )
    except Exception as e:
        frappe.log_error(
            f"Exception sending approval email for {member.name} ({member.email}): {str(e)}\n{frappe.get_traceback()}",
            "Approval Email Exception",
        )
        frappe.msgprint(
            _(
                "⚠️ Approval successful, but email notification encountered an error. Please check error logs."
            ),
            title=_("Email Error"),
            indicator="orange",
        )
        # Continue with approval - emails can be sent manually
    return sent, skipped_reason


def _request_mandate_signature_safe(member):
    """Mail a SEPA Direct Debit applicant that their authorisation waits for their signature (#1836).

    Fire-and-forget for the approval, like the approval mail: a failure is logged and never undoes the
    approval. Sends nothing when the member already has an Active membership mandate (or several, #607).
    """
    from verenigingen.services.communication.email_service import get_email_service
    from verenigingen.services.payment.sepa_mandate_manager import member_needs_mandate_signature

    try:
        if not member.email or not member_needs_mandate_signature(member.name):
            return False
        result = get_email_service().send_templated_email(
            template_name="sepa_mandate_signature_request",
            recipients=[member.email],
            context={
                "member": member,
                "dashboard_url": frappe.utils.get_url("/payment_dashboard"),
                "company": frappe.defaults.get_global_default("company"),
                "support_email": frappe.db.get_single_value("Verenigingen Settings", "member_contact_email")
                or "info@verenigingen.nl",
            },
            reference_doctype="Member",
            reference_name=member.name,
            notification_key="member_sepa_mandate_signature_requested",
        )
        if not result.success:
            frappe.log_error(
                title="SEPA Mandate Signature Request Failed",
                message=f"Could not mail {member.name} the mandate signature request: {'; '.join(result.errors or [])}",
            )
        return bool(result.success)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception:  # swallow-ok: best-effort (logged below; the approval must stand)
        frappe.log_error(
            title="SEPA Mandate Signature Request Exception",
            message=f"{member.name}: {frappe.get_traceback()}",
        )
        return False


def _build_approval_response(
    member,
    invoice,
    billing_amount,
    user_creation_result,
    invoice_requested=False,
    volunteer_activation_failed=False,
):
    """Build approval response dict with 5-way user account status branching.

    invoice_requested: the caller asked for an invoice. With no invoice then, the response
    says so instead of claiming one was sent (#1774); the Error Log row is written where
    the failure happens (MembershipCreationService._create_membership_invoice).
    """
    invoice_failed = bool(invoice_requested and not invoice)
    if invoice_failed:
        message = _(
            "Application approved, but the membership invoice could NOT be created, so no invoice "
            "and no approval email was sent to the applicant. See the Error Log, then create the "
            "invoice manually."
        )
    elif not invoice:
        # create_invoice=False: nothing was invoiced, so the approval mail has no payment link (#1900)
        message = _(
            "Application approved. No invoice was created, so the approval email has no payment link."
        )
    else:
        message = _("Application approved. Invoice sent to applicant.")
    user_account_status = "pending"
    user_account_error_code = None
    account_meta = _account_meta(user_creation_result)

    if user_creation_result.get("success"):
        if account_meta.get("action") in ["created_new", "created_new_immediate"]:
            message += _(" User account created for portal access.")
            user_account_status = "created"
            if account_meta.get("action") == "created_new_immediate":
                # Show success message for immediate processing
                frappe.msgprint(
                    _("✅ User account created successfully! The member can now log in to the portal."),
                    title=_("Account Created"),
                    indicator="green",
                )
        elif account_meta.get("action") == "linked_existing":
            message += _(" Linked to existing user account.")
            user_account_status = "linked"
        elif account_meta.get("action") == "queued_secure":
            message += _(
                " User account creation queued for secure background processing"
                " - member will receive portal access within 2-3 minutes."
            )
            user_account_status = "queued"
            # Add specific timing expectations
            frappe.msgprint(
                _(
                    "User account creation is being processed securely in the background."
                    " The member will receive login credentials via email within 2-3 minutes."
                ),
                title=_("Account Creation in Progress"),
                indicator="blue",
            )
    else:
        message += _(" Note: Could not create user account - member will need manual account creation.")
        user_account_status = "failed"
        user_account_error = user_creation_result.get("error")
        if isinstance(user_account_error, dict):
            # Fixed text only: the raw reason can carry exception text and is rendered by desk JS.
            # The detail is in the Error Log.
            user_account_error_code = user_account_error.get("code")
            if user_account_error_code:
                message += _(" Reason code: {0}. See the Error Log for details.").format(
                    user_account_error_code
                )

    # Volunteer activation is a follow-on step: when it fails the approval stands, with this warning (#3051).
    if volunteer_activation_failed:
        message += _(
            " Note: the volunteer could NOT be activated. See the Error Log, then activate the volunteer manually."
        )

    response = {
        "success": True,
        "message": message,
        "invoice": invoice.name if invoice else None,
        "invoice_failed": invoice_failed,
        "volunteer_activation_failed": volunteer_activation_failed,
        "amount": billing_amount,
        "user_account": user_creation_result,
        "user_account_status": user_account_status,
        # Enhanced progress tracking for better UX
        "progress_tracking": {
            "account_request_id": account_meta.get("account_request"),
            "estimated_completion": "2-3 minutes" if user_account_status == "queued" else None,
            "tracking_url": (
                f"/app/account-creation-request/{account_meta.get('account_request')}"
                if account_meta.get("account_request")
                else None
            ),
        },
    }
    if user_account_error_code:
        response["user_account_error_code"] = user_account_error_code
    return response


@owned_by_status_flow("member_application_approval")
def _approve_membership_application_locked(
    member_name,
    membership_type,
    chapter,
    notes,
    create_invoice,
    activate_as_volunteer,
    application_name=None,
    applied_chapter=None,
):
    """Core approval logic, run by approve_application while it holds the per-application advisory lock.

    Split out of approve_application so the whole critical section (idempotency re-check through
    membership creation) runs under the lock. See approve_application for why a GET_LOCK advisory
    lock and a locking read are required. The core is keyed on the Member materialise_member created
    (or updated); its idempotency guard is what makes a retry after a partial failure safe.
    """
    # Idempotency check - if already approved, return success
    idempotent_result = _handle_idempotent_approval(member_name)
    if idempotent_result:
        return idempotent_result

    member = frappe.get_doc("Member", member_name)

    # Validate application can be approved
    if member.application_status not in ["Pending"]:
        frappe.throw(_("This application cannot be approved in its current state"))

    # #1544/#1548 follow-up: refuse rather than silently reactivate a member
    # who was terminated WHILE this application was still Pending.
    # validate_termination_request() does not block creating a termination
    # against a Pending member, so this is reachable: approval always resets
    # member_since to today, which (correctly, per #1544's own rule) makes
    # that termination look superseded to member_utils.
    # update_termination_status_display -- but it is NOT a genuine rejoin. A
    # genuine rejoin's application_date is set to now() by
    # materialise_member, strictly AFTER the termination it
    # responds to; here the application predates the termination, so this is
    # the SAME still-open application, not a new one. Whether it should
    # proceed with the member reactivated, left Quit, or something else is a
    # product decision nobody has made -- refuse instead of guessing.
    _refuse_if_terminated_after_application(member)

    # Chapter permission was already checked in approve_application, before
    # the advisory lock (#1414) -- do not re-check here.

    # Resolve and validate membership type
    membership_type = resolve_membership_type(member, membership_type)
    validate_membership_type_for_approval(membership_type, member, is_application_approval=True)

    # Set the selected membership type in memory (will be saved during membership creation)
    try:
        member.selected_membership_type = membership_type
    except AttributeError:
        frappe.logger().warning(f"Could not set selected_membership_type field on member {member.name}")

    # Log volunteer record info for AccountCreationManager
    if hasattr(member, "interested_in_volunteering") and member.interested_in_volunteering:
        volunteer_record = get_volunteer_for_member(member.name)
        if volunteer_record:
            frappe.logger().info(
                f"Volunteer record {volunteer_record} exists - AccountCreationManager will handle employee creation"
            )

    create_member_iban_history(member)

    reviewer_row_written = _create_pending_row_for_reviewer_chapter(member, chapter)
    # The applied chapter's ended row is reactivated too (#3272, ruling 2026-11-25), before the invoice so that
    # the primary-chapter rule (#2966) sees both rows Active. Chapters the approval does not name are untouched.
    reenabled_chapters = _reenable_ended_row_before_invoice(member, [chapter, applied_chapter])
    reviewer_row_reenabled = chapter in reenabled_chapters
    applied_row_reenabled = applied_chapter != chapter and applied_chapter in reenabled_chapters
    activated_chapters = _activate_pending_rows_before_invoice(member, applied_chapter, chapter)

    approval_fields = _prepare_approval_fields(member, membership_type, notes)
    # Honor the caller's create_invoice flag. Historically this was hardcoded to
    # True, silently ignoring create_invoice=False (e.g. historic CSV imports or
    # approvals where billing is handled separately). The bug was masked while
    # invoice creation failed silently; thread the parameter through so the
    # documented flag actually takes effect.
    # The approver was authorised above (approve_application, before the lock), so the dues schedule and
    # invoice writes run with permission checks bypassed, still as the approver: a chapter board approver's
    # own DocPerms refuse them (#1930).
    create_invoice = _invoice_due_at_approval(member, create_invoice)
    membership = member.create_membership_on_approval(
        create_invoice=create_invoice, approval_fields=approval_fields, system_follow_on=True
    )

    # Assign the reviewer's chapter only now that the Member is saved as Active (#1797).
    # add_member derives a NEW row's enabled/status from the Member's current status; run
    # before the flip, it read 'Pending' and wrote the row enabled=0/Inactive, which the
    # activation step (it only flips 'Pending' rows) never repaired.
    assign_member_to_chapter(member, chapter)
    if reviewer_row_written or reviewer_row_reenabled:
        activated_chapters += _finish_reviewer_chapter_row(member, chapter, reenabled=reviewer_row_reenabled)
    if applied_row_reenabled:
        activated_chapters += _finish_reviewer_chapter_row(member, applied_chapter, reenabled=True)
    _tell_boards_of_activated_joins(member, activated_chapters)
    if chapter:
        member.reload()
        member.update_current_chapter_display()
        # Persist only the stored Link this refresh computes (current_chapter_display is an
        # unstored HTML field). A full member.save() here ran as the approver: a non-admin board
        # member may write a PENDING applicant but not the now-ACTIVE member, so the approval
        # raised PermissionError after activation. The caller was already authorized for this
        # member by validate_chapter_permission_or_throw.
        member.db_set("current_chapter", member.current_chapter, update_modified=False)

    # Get invoice and membership type docs for downstream steps
    invoice = None
    if hasattr(member, "application_invoice") and member.application_invoice:
        invoice = frappe.get_doc("Sales Invoice", member.application_invoice)
    membership_type_doc = frappe.get_doc("Membership Type", membership.membership_type)

    _mark_invoice_failed(application_name, create_invoice, invoice, membership.flags.get("first_invoice"))
    billing_amount = _calculate_billing_amount(member, invoice, membership_type_doc)
    should_activate_volunteer = _activate_volunteer_if_requested(member, activate_as_volunteer)
    with authorised_follow_on_steps():
        user_creation_result = _create_user_account_safe(member, should_activate_volunteer)
    # The approval mail carries the payment link, so when an invoice was requested but could not be created
    # it WAITS for the invoice (#1900, ruling 2026-11-03 round 2). Only create_invoice=False sends it without one.
    if invoice or not create_invoice:
        _send_approval_email_safe(member, invoice, membership_type_doc)
    # A SEPA applicant gets NO mandate from approval: a mandate is the member's own authorisation (#1836
    # ruling). Approval asks them to sign one instead; until then the first invoice is paid by transfer.
    _request_mandate_signature_safe(member)

    # Queue background job to update payment history with initial invoice
    if invoice:
        frappe.enqueue(
            "verenigingen.api.membership_application_review.update_payment_history_for_invoice",
            queue="default",
            timeout=300,
            member_name=member.name,
            invoice_name=invoice.name,
            enqueue_after_commit=True,
        )

    log_security_event(
        "data_modification",
        {"message": f"Membership approved: {member_name} status change Pending -> Approved/Active"},
        severity="info",
    )

    return _build_approval_response(
        member,
        invoice,
        billing_amount,
        user_creation_result,
        invoice_requested=create_invoice,
        volunteer_activation_failed=bool(member.flags.get("volunteer_activation_failed")),
    )


@frappe.whitelist()
@high_security_api()  # Application approval: creates the Member (#1765)
def approve_application(
    application_name: str,
    membership_type: str = None,
    chapter: str = None,
    notes: str = None,
    create_invoice: bool = True,
    activate_as_volunteer: bool = False,
):
    """Approve a Membership Application Submission: create (or update) the Member, then run the approval core.

    The permission check comes first and refuses an unknown application exactly like a foreign one
    (Ruling M: loading the application first would answer DoesNotExist for the unknown name only).

    Concurrency: the whole approval runs under a MySQL advisory lock per application (GET_LOCK), and the
    application is re-read with FOR UPDATE inside it. A row lock alone is not enough: the membership
    creation service and the account-creation pattern issue intermediate commits, which release any
    FOR UPDATE lock mid-operation, whereas an advisory lock is NOT released by a commit. The locking read
    matters because under REPEATABLE READ a plain read returns this transaction's snapshot, taken before a
    racing winner committed; a locking "current read" sees the latest committed status, so the loser is
    refused instead of approving the same application twice. (One Pending Review application per email can
    exist: a newer one supersedes the older, so the per-application lock also serialises the email.)
    """
    return _approve_application(
        application_name, membership_type, chapter, notes, create_invoice, activate_as_volunteer
    )


def _approve_application(
    application_name, membership_type, chapter, notes, create_invoice, activate_as_volunteer
):
    """The body of approve_application, undecorated: chapter_dashboard_api.quick_approve_application
    calls this so one dashboard approval ticks one rate-limit bucket and writes one audit row (#2280).
    The permission check is part of this body, so it still runs first for every caller."""
    from verenigingen.services.chapter.chapter_security import validate_application_permission_or_throw
    from verenigingen.utils.db_advisory_lock import advisory_lock

    application_name = _sanitize_application_name(application_name, "approval")
    sanitized = _sanitize_text_fields({"membership_type": (membership_type, 255), "chapter": (chapter, 255)})
    sanitized.update(_raw_text_fields({"notes": (notes, 2000)}))
    validate_application_permission_or_throw(application_name, "approve")
    with advisory_lock(f"approve_application:{application_name}", timeout=30):
        return _approve_application_locked(
            application_name,
            sanitized["membership_type"],
            sanitized["chapter"],
            sanitized["notes"],
            create_invoice,
            activate_as_volunteer,
        )


def _approve_application_locked(
    application_name, membership_type, chapter, notes, create_invoice, activate_as_volunteer
):
    from verenigingen.services.member.application.application_materialiser import materialise_member

    application = _lock_pending_review_application(
        application_name, _("This application cannot be approved in its current state")
    )
    _refuse_unless_approvable(application, chapter)

    savepoint = f"approve_{frappe.generate_hash(length=10)}"
    frappe.db.savepoint(savepoint)
    try:
        member = materialise_member(application)
        # The outcome is written BEFORE the core: the core commits once (member_user_account_service,
        # Pattern 1) for a Member that already has a User, and that commit must find Member Active and
        # application Approved together, never Member Active with an application no retry can approve.
        # A failure in the core before that commit rolls both back through the savepoint; one after it
        # leaves the application Approved with a partly approved Member, as the member-keyed approval did.
        application.set_status("Approved")
        application.db_set(
            {
                "member": member.name,
                "reviewed_by": frappe.session.user,
                "review_date": now_datetime(),
                "review_notes": notes,
            }
        )
        response = _approve_membership_application_locked(
            member.name,
            membership_type,
            chapter,
            notes,
            create_invoice,
            activate_as_volunteer,
            application_name=application.name,
            applied_chapter=application.chapter,
        )
    except NON_RESUMABLE_DB_ERRORS:
        raise  # the server already discarded the transaction, and the savepoint with it
    except Exception:  # swallow-ok: re-raised below
        if not rollback_to_savepoint(savepoint):
            frappe.db.rollback()  # savepoint already gone (a nested commit): nothing was undone
        raise
    response["member"] = member.name
    response["application"] = application.name
    return response


def _invoice_due_at_approval(member, create_invoice):
    """False when the applicant's Fixed date plan starts billing at an anchor still ahead (#3450): approval
    then behaves as create_invoice=False (no invoice, no failure marker, the mail goes without a payment
    link) and the scheduler invoices the period that begins at the anchor."""
    if not create_invoice:
        return create_invoice
    from verenigingen.services.member.approval.membership_creation_service import MembershipCreationService

    anchor = MembershipCreationService().fixed_date_anchor(member)
    return not (anchor and anchor > getdate(today()))


def _mark_invoice_failed(application_name, create_invoice, invoice, first_invoice=None):
    """Persist the retry marker (#1900) for an application whose REQUESTED invoice could not be created, with
    what that invoice was to bill, so that the retry has nothing to work out (#4904).

    Called inside the core right after the invoice step and BEFORE the account step, whose own commit
    (member_user_account_service, Pattern 1) persists it together with the Approval. Written after the core
    returned (#2055) it came after that commit, so a crash in between left an Approved application with a
    failed invoice and no marker: never in the retry list, its held approval mail never sent. Staff can retry
    only a marked application; create_invoice=False is never marked. The core is also called without an
    application (tests only; one production caller), which has nothing to mark.
    """
    if application_name and create_invoice and not invoice:
        frappe.db.set_value(
            "Membership Application Submission",
            application_name,
            {
                "invoice_failed_on": now_datetime(),
                "first_invoice": frappe.as_json(first_invoice) if first_invoice else None,
            },
            update_modified=False,
        )


def _lock_pending_review_application(application_name, refusal):
    """Row-lock the application (fresh read) and refuse unless it is Pending Review; shared by approve and reject."""
    try:
        application = frappe.get_doc("Membership Application Submission", application_name, for_update=True)
    except frappe.DoesNotExistError:
        # Only a caller whose chapter access is "all" reaches here for an unknown name (the permission check
        # refuses everyone else identically to a foreign one), so the distinguishable error tells them nothing new.
        from verenigingen.services.chapter.chapter_security import record_application_security_event

        record_application_security_event(
            "unauthorized_access_attempt",
            "error",
            f"Attempted review of non-existent application: {application_name}",
        )
        raise
    if application.status != "Pending Review":
        frappe.throw(refusal)
    return application


def _refuse_unless_approvable(application, chapter):
    from verenigingen.api.membership_application import _handle_existing_member

    # After the application permission check (Ruling M) and before any write. One rule with the
    # member-keyed path (#1860, #1908, Ruling AR): a scoped approver may assign any chapter it manages,
    # the application's own or another, never an unknown or unmanaged one.
    _refuse_unknown_chapter(chapter)
    existing = frappe.db.get_value(
        "Member", {"email": application.email}, ["name", "status", "application_status"], as_dict=True
    )
    if existing:
        _action, blocked = _handle_existing_member(existing, {})
        if blocked:  # became Active, or was terminated, since the application was confirmed
            frappe.throw(_("This application cannot be approved in its current state"))


@frappe.whitelist()
@standard_api()  # Read-only preview of what approving would change (#1765)
def get_application_changes(application_name: str) -> list[dict]:
    """Rows `{field, label, current, proposed}`: what approving this application would change on the
    existing Member ([] for a new applicant). Any active seat on the application's chapter may read it;
    the IBAN is shown in full only to a Verenigingen Administrator or System Manager, masked for everyone
    else, in both columns. The permission check comes first (Ruling M): an unknown application is refused
    exactly like a foreign one."""
    from verenigingen.services.chapter.chapter_security import validate_application_permission_or_throw
    from verenigingen.services.member.application.application_materialiser import application_changes
    from verenigingen.utils.error_handling import mask_iban

    application_name = _sanitize_application_name(application_name, "change preview")
    validate_application_permission_or_throw(application_name, "read")
    application = frappe.get_doc("Membership Application Submission", application_name)
    rows = application_changes(application)
    if not Roles.ADMIN_PAIR.intersection(frappe.get_roles()):
        for row in rows:
            if row["field"] == "iban":
                row["current"], row["proposed"] = mask_iban(row["current"]), mask_iban(row["proposed"])
    return rows


@frappe.whitelist()
@high_security_api()  # Application rejection: touches only the application (#1765)
def reject_application(
    application_name: str,
    reason: str,
    email_template: str = None,
    rejection_category: str = None,
    internal_notes: str = None,
):
    """Reject a Membership Application Submission. No Member is read or written, and nothing is refunded
    (an application never holds an invoice). Same permission order as approve_application (Ruling M)."""
    from verenigingen.services.chapter.chapter_security import validate_application_permission_or_throw
    from verenigingen.utils.db_advisory_lock import advisory_lock

    application_name = _sanitize_application_name(application_name, "rejection")
    sanitized = _sanitize_text_fields(
        {"email_template": (email_template, 255), "rejection_category": (rejection_category, 255)}
    )
    sanitized.update(_raw_text_fields({"reason": (reason, 1000), "internal_notes": (internal_notes, 2000)}))
    validate_application_permission_or_throw(application_name, "reject")
    if sanitized["email_template"] and not frappe.db.exists("Email Template", sanitized["email_template"]):
        frappe.throw(_("Invalid email template specified"))
    with advisory_lock(f"reject_application:{application_name}", timeout=30):
        application = _lock_pending_review_application(
            application_name, _("This application cannot be rejected in its current state")
        )
        application.set_status("Rejected")
        application.db_set(
            {
                "reviewed_by": frappe.session.user,
                "review_date": now_datetime(),
                "review_notes": _rejection_review_notes(sanitized),
                "rejection_category": sanitized["rejection_category"],
            }
        )
    if not _notify_rejection_reporting_failure(application, sanitized):
        message = _(
            "Application rejected, but the notification mail could not be sent. Contact the applicant."
        )
        frappe.msgprint(message, indicator="orange", alert=True)
        return {"success": True, "mail_sent": False, "message": message}
    return {
        "success": True,
        "mail_sent": True,
        "message": _("Application rejected. Notification sent to applicant."),
    }


@frappe.whitelist()
@high_security_api()  # Asks the applicant a question: touches no Member, changes no status (#1765, #1874)
def request_more_info(application_name: str, info_needed: str):
    """Ask the applicant for more information by mail, and record who asked and when on the application.

    The mail is a Communication referencing the application, so the thread (and the applicant's reply)
    attaches to it. There is no status for this: the application stays Pending Review and can still be
    approved or rejected. Same permission order as reject_application (Ruling M).
    """
    from verenigingen.services.chapter.chapter_security import validate_application_permission_or_throw
    from verenigingen.utils.db_advisory_lock import advisory_lock

    application_name = _sanitize_application_name(application_name, "information request")
    # allow_html: the text is kept raw and escaped once, where it is rendered (mail body, timeline note)
    info_needed = _raw_text_fields({"info_needed": (info_needed, 2000)})["info_needed"]
    validate_application_permission_or_throw(application_name, "manage")
    if not info_needed:
        frappe.throw(_("Describe the information you need from the applicant"))
    with advisory_lock(f"reject_application:{application_name}", timeout=30):
        application = _lock_pending_review_application(
            application_name, _("This application cannot be asked for more information in its current state")
        )
        application.add_comment(
            "Info",
            _("{0} asked the applicant for more information: {1}").format(
                frappe.utils.escape_html(frappe.session.user), frappe.utils.escape_html(info_needed)
            ),
        )
    if not _mail_information_request(application, info_needed):
        message = _("Request recorded, but the mail could not be sent. Contact the applicant another way.")
        frappe.msgprint(message, indicator="orange", alert=True)
        return {"success": True, "mail_sent": False, "message": message}
    return {"success": True, "mail_sent": True, "message": _("Request sent to the applicant.")}


def _mail_information_request(application, info_needed) -> bool:
    """Send the request as a Communication on the application; False (and an Error Log row) on failure.

    `_make` rather than `make`: `make` re-checks the Frappe "email" permission on the application, which a
    chapter board member does not hold; the application's own manage check has already passed. The call sits
    in a savepoint so a failure after the Communication was inserted leaves no "Sent" row behind.
    """
    from frappe.core.doctype.communication.email import _make

    escape = frappe.utils.escape_html
    content = "".join(
        (
            "<p>{}</p>".format(_("Dear {0},").format(escape(application.applicant_name))),
            "<p>{}</p>".format(
                _(
                    "Thank you for your membership application. We need some additional information to process it:"
                )
            ),
            "<p><strong>{}</strong></p>".format(escape(info_needed).replace("\n", "<br>")),
            "<p>{}</p>".format(_("Please reply to this email with the requested information.")),
            "<p>{}<br>{}</p>".format(_("Best regards,"), _("The Membership Team")),
        )
    )
    savepoint = f"info_request_{frappe.generate_hash(length=10)}"
    frappe.db.savepoint(savepoint)
    try:
        _make(
            doctype="Membership Application Submission",
            name=application.name,
            content=content,
            subject=_("Additional Information Required for Your Membership Application"),
            recipients=application.email,
            send_email=True,
        )
    except NON_RESUMABLE_DB_ERRORS:
        raise  # the server already discarded the transaction: the recorded request is gone, so do not report it
    except Exception:  # swallow-ok: caller-checks (False is reported to the reviewer; traceback logged)
        rollback_to_savepoint(savepoint)
        frappe.log_error(
            title=f"Information request mail failed for application {application.name}",
            message=frappe.get_traceback(),
        )
        return False
    return True


def _notify_rejection_reporting_failure(application, sanitized) -> bool:
    """Mail the applicant; False when the mail was skipped (no Error Log row), failed or the service raised (one).

    The rejection stays committed either way: the decision is made, a mail is a side effect, and rolling
    back would make the reviewer redo a decision because an SMTP-side service failed. The reviewer is told
    instead (the caller turns False into a visible message).
    """
    try:
        result = send_application_rejection_notification(
            application, sanitized["reason"], sanitized["email_template"], sanitized["rejection_category"]
        )
    except NON_RESUMABLE_DB_ERRORS:
        raise  # the server already discarded the transaction: the rejection is gone, so do not report success
    except Exception:  # swallow-ok: caller-checks (False is reported to the reviewer; traceback logged)
        frappe.log_error(
            title=f"Rejection mail raised for application {application.name}", message=frappe.get_traceback()
        )
        return False
    if result.skip_reason:
        # Emails off, key disabled, cooldown or opt-out: nothing was sent, and that is not an error, but the
        # reviewer must still be told the applicant got no mail (#2096)
        return False
    if result.success:
        return True
    frappe.log_error(
        title=f"Rejection mail failed for application {application.name}",
        message="; ".join(result.errors or [])
        or result.error_message
        or "no error detail from the email service",
    )
    return False


def _rejection_review_notes(sanitized):
    notes = f"Rejection Category: {sanitized['rejection_category'] or 'Not specified'}\n"
    notes += f"Reason: {sanitized['reason']}\n"
    if sanitized["internal_notes"]:
        notes += f"Internal Notes: {sanitized['internal_notes']}\n"
    return notes + f"Email Template Used: {sanitized['email_template'] or 'Default'}"


@frappe.whitelist()
@standard_api  # User chapter access - read-only
def get_user_chapter_access(**kwargs):
    """Get user's chapter access for filtering applications"""
    user = frappe.session.user

    # Admin roles see all chapters
    admin_roles = Roles.ADMIN_ROLES
    if any(role in frappe.get_roles(user) for role in admin_roles):
        return {"restrict_to_chapters": False, "chapters": [], "is_admin": True}

    # Get user's member record
    user_member = frappe.db.get_value("Member", {"user": user}, "name")
    if not user_member:
        return {
            "restrict_to_chapters": True,
            "chapters": [],
            "is_admin": False,
            "message": "User is not a member",
        }

    # Get chapters where user has board access with membership permissions
    # Single query replaces N+1 pattern (was: 1 + N volunteers + M board positions)
    user_chapters = []
    volunteer_names = frappe.get_all("Volunteer", filters={"member": user_member}, pluck="name")
    if volunteer_names:
        board_positions = frappe.get_all(
            "Chapter Board Member",
            filters={"volunteer": ["in", volunteer_names], "is_active": 1},
            fields=["parent", "chapter_role"],
        )
        if board_positions:
            role_names = list({p.chapter_role for p in board_positions})
            role_levels = {
                r.name: r.permissions_level
                for r in frappe.get_all(
                    "Chapter Role",
                    filters={"name": ["in", role_names]},
                    fields=["name", "permissions_level"],
                )
            }
            for position in board_positions:
                level = role_levels.get(position.chapter_role)
                if level == "Admin" and position.parent not in user_chapters:
                    user_chapters.append(position.parent)

    # Check national chapter access
    national_access = False
    try:
        national_chapter = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
        if national_chapter and national_chapter in user_chapters:
            national_access = True
    except Exception:
        pass

    return {
        "restrict_to_chapters": len(user_chapters) > 0 and not national_access,
        "chapters": user_chapters,
        "is_admin": False,
        "has_national_access": national_access,
    }


def send_approval_notification(member, invoice, membership_type):
    """Send the approval notification - MIGRATED to unified EmailService.

    The mail never carries a payment link (#2486, maintainer ruling 2026-12-04): the old
    /payment/membership/<member>/<invoice> URL is served by nothing, and a just-approved member may have
    no portal account. The member pays from the invoice mail or later via the portal. The template omits
    its payment section when ``payment_url`` is empty (#1900), so it is left unset here.
    """
    payment_url = None
    payment_amount = None

    # MIGRATED: Use unified EmailService instead of direct frappe.sendmail
    from verenigingen.services.communication.compatibility import send_member_notification

    # Prepare context with all necessary variables
    context = {
        "member": member,
        "invoice": invoice,
        "membership_type": membership_type,
        "payment_url": payment_url,
        "payment_amount": payment_amount,
        "application_id": getattr(member, "application_id", member.name),
        "company": frappe.defaults.get_global_default("company"),
        "support_email": frappe.db.get_single_value("Verenigingen Settings", "member_contact_email")
        or "info@verenigingen.nl",
        "base_url": frappe.utils.get_url(),
    }

    # Send using unified EmailService - it will automatically use the template we created
    result = send_member_notification(
        member_name=member.name,
        notification_type="approval",  # This will map to "member_approval" template
        context=context,
    )

    if not result.success:
        frappe.log_error(
            title="Approval Notification Failed",
            message=f"Failed to send approval notification to {member.email}: {'; '.join(result.errors or [])}",
        )

    return result


def send_application_rejection_notification(
    application, reason, email_template=None, rejection_category=None
):
    """Rejection mail for a Membership Application Submission: no Member exists to read the names from (#1765)."""
    payload = json.loads(application.payload or "{}")
    applicant = frappe._dict(
        name=application.name,
        email=application.email,
        first_name=payload.get("first_name"),
        full_name=application.applicant_name,
    )
    return _send_rejection_email(
        applicant,
        reason,
        email_template,
        rejection_category,
        application_id=application.application_id or application.name,
        reference_doctype="Membership Application Submission",
        reference_name=application.name,
    )


def _send_rejection_email(
    member, reason, email_template, rejection_category, application_id, reference_doctype, reference_name
):
    from verenigingen.services.communication.email_service import get_email_service

    # Prepare context with all necessary variables
    context = {
        "member": member,
        "reason": reason,
        "rejection_category": rejection_category or "Not specified",
        "company": frappe.defaults.get_global_default("company"),
        "member_name": member.full_name,
        "first_name": member.first_name,
        "application_id": application_id,
        "support_email": frappe.db.get_single_value("Verenigingen Settings", "member_contact_email")
        or "info@verenigingen.nl",
        "base_url": frappe.utils.get_url(),
    }

    email_service = get_email_service()

    # Use specified template if provided, otherwise use default rejection template
    template_name = email_template if email_template else "membership_application_rejected"

    result = email_service.send_templated_email(
        template_name=template_name,
        recipients=[member.email],
        context=context,
        reference_doctype=reference_doctype,
        reference_name=reference_name,
        notification_key="member_application_rejected",
    )

    return result


@frappe.whitelist()
@high_security_api()  # Same authority as approving the application (#1900)
def retry_application_invoice(application_name: str):
    """Retry the invoice of an application whose approval invoice FAILED (#1900).

    An approval whose invoice could not be created holds the approval mail back (it carries the payment
    link) and marks the application (`invoice_failed_on`). This is the staff action that finishes it: it
    creates the invoice through the helper the approval uses, for the membership, amount and period that the
    approval stored (`first_invoice`, #4904), sends the held mail with the link, and only once that mail went out
    clears the marker (so a failed send can be retried without creating anything). An invoice that already
    exists is not duplicated: a submitted one is mailed as it is, a draft one (a failed submit) is refused.
    Nothing is invoiced or mailed for a membership that has ended, also when the member came back (#4648).
    Only a marked application can be retried: an approval with create_invoice=False (billed elsewhere) is
    never marked, so it never gets a retry.

    Permission: exactly approve_application's (an Admin-level seat on the application's chapter, or an
    administrator), checked first, so an unknown and a foreign application are refused identically (Ruling M).

    Concurrency, as approve_application: a MySQL advisory lock per application (GET_LOCK), because the
    invoice creation commits mid-operation and a row lock would be released by it. The state is read AGAIN
    after the lock is taken, with a locking read: a plain read would return this transaction's snapshot,
    taken before a racing winner committed, and the loser would create a second invoice and send a second
    mail. The marker clear is a write to the application row, so a loser's locking read waits for the
    winner's commit and then sees the marker gone.
    """
    from verenigingen.services.chapter.chapter_security import validate_application_permission_or_throw
    from verenigingen.utils.db_advisory_lock import advisory_lock

    application_name = _sanitize_application_name(application_name, "invoice retry")
    validate_application_permission_or_throw(application_name, "approve")
    with advisory_lock(f"retry_application_invoice:{application_name}", timeout=30):
        return _retry_application_invoice_locked(application_name)


def _retry_application_invoice_locked(application_name):
    application = _application_awaiting_invoice(application_name)
    member = frappe.get_doc("Member", application.member)
    membership = _membership_of_first_invoice(application)
    _refuse_if_membership_ended(member, membership, application.memberships)
    membership_type = frappe.get_doc("Membership Type", membership.membership_type)

    # The caller was authorised in retry_application_invoice, so the invoice step (and the membership Item it
    # may create lazily) runs with permission checks bypassed, as the caller (#1930, #2538).
    with authorised_follow_on_steps():
        invoice, created = _existing_or_new_membership_invoice(
            member, membership, membership_type, application.first_invoice
        )
    if not invoice:
        message = _(
            "The membership invoice could NOT be created again, so no invoice and no approval email was "
            "sent to the applicant. See the Error Log, fix the cause, then retry."
        )
        frappe.msgprint(message, indicator="orange")
        return _retry_response(application_name, member, None, False, message, invoice_failed=True)

    mail_sent, skipped_reason = _send_approval_email_safe(member, invoice, membership_type)
    if mail_sent:
        # Cleared only once the mail went out, and in the same request as the invoice: the marker is what a
        # racing retry reads, and what lets a later retry resend a mail that failed.
        frappe.db.set_value(
            "Membership Application Submission",
            application_name,
            "invoice_failed_on",
            None,
            update_modified=False,
        )
    if created:
        frappe.enqueue(
            "verenigingen.api.membership_application_review.update_payment_history_for_invoice",
            queue="default",
            timeout=300,
            member_name=member.name,
            invoice_name=invoice.name,
            enqueue_after_commit=True,
        )
    if skipped_reason:
        message = _(
            "The invoice exists, but the approval email was skipped: {0}. Fix that, then retry: the retry "
            "sends the email and creates no new invoice."
        ).format(skipped_reason)
    elif not mail_sent:
        message = _(
            "The invoice exists, but the approval email could NOT be sent. See the Error Log, then retry: "
            "the retry sends the email and creates no new invoice."
        )
    elif created:
        message = _("Invoice created and the approval email sent to the applicant.")
    else:
        message = _("The invoice already existed; the held approval email was sent to the applicant.")
    return _retry_response(application_name, member, invoice, mail_sent, message)


def _refuse_while_a_cancelled_invoice_has_a_live_ledger(member, membership):
    """A failed cancel can write docstatus=2 and still leave the GL rows live (#938, #926's shape). A fresh
    invoice would then sit beside a second live ledger, so staff must reverse the cancelled one first."""
    for row in _invoices_of_this_membership(member, membership, docstatus=2):
        if frappe.db.exists(
            "GL Entry", {"voucher_type": "Sales Invoice", "voucher_no": row.name, "is_cancelled": 0}
        ):
            frappe.throw(
                _(
                    "Invoice {0} was cancelled but its ledger entries are still live. Reverse them by hand "
                    "(or cancel the invoice again), then retry; creating a new invoice now would leave two "
                    "live ledgers."
                ).format(row.name)
            )


def _invoices_of_this_membership(member, membership, docstatus=None):
    """Non-cancelled (or, with `docstatus`, exactly that docstatus) membership invoices of THIS membership,
    first period first.

    A rejoining member keeps the same Customer and its older (often paid) invoices, so the Customer alone says
    nothing. The key is the invoice's own `membership` link: approval sets it (`create_membership_invoice_with_
    amount`) and so does the dues generator (the live membership that its schedule bills), and a
    rejoin creates a NEW Membership. An invoice with no `membership` link is attributed by its coverage start
    (on or after this membership's start); one with neither a link nor a coverage start cannot be attributed
    and is ignored, so it cannot make a retry mail an old invoice or refuse on an old draft.
    """
    if not member.customer:
        return []
    base = {
        "customer": member.customer,
        "is_membership_invoice": 1,
        "docstatus": ["<", 2] if docstatus is None else docstatus,
    }
    fields = ["name", "docstatus", "custom_coverage_start_date", "remarks"]
    # LOCKING reads (#2090): the retry runs under an advisory lock, but a plain read returns this
    # transaction's snapshot, taken before a racing winner committed its invoice. When the winner's mail
    # failed its marker stays set, so the loser gets this far and would create a second invoice.
    rows = frappe.db.get_values(
        "Sales Invoice", {**base, "membership": membership.name}, fields, as_dict=True, for_update=True
    )
    if membership.start_date:
        rows += frappe.db.get_values(
            "Sales Invoice",
            {
                **base,
                "membership": ["is", "not set"],
                "custom_coverage_start_date": [">=", membership.start_date],
            },
            fields,
            as_dict=True,
            for_update=True,
        )
    return sorted(
        rows,
        key=lambda row: (row.custom_coverage_start_date is None, row.custom_coverage_start_date, row.name),
    )


def _existing_or_new_membership_invoice(member, membership, membership_type, first_invoice):
    """(invoice, created). A SUBMITTED invoice of this membership (made by the scheduler, a
    manual run, or an earlier retry whose mail failed) is used as it is, and nothing is created. Only a DRAFT
    one (a submit that failed) is refused: creating another would bill the member twice. Otherwise create."""
    from verenigingen.services.member.approval.membership_creation_service import MembershipCreationService

    existing = _invoices_of_this_membership(member, membership)
    submitted = [row.name for row in existing if row.docstatus == 1]
    if submitted:
        if not frappe.db.exists("Sales Invoice", submitted[0]):
            # The locking read found it, this transaction's snapshot does not: it was committed after this
            # request began (#2090), by a racing retry or the dues scheduler. Refuse, as a loser is refused
            # when that winner's mail went out; a retry started now sees the invoice and sends its mail
            # without creating another.
            frappe.throw(
                _(
                    "Invoice {0} was created a moment ago, by another retry or the invoice scheduler. Retry "
                    "again to send its approval email."
                ).format(submitted[0])
            )
        return frappe.get_doc("Sales Invoice", submitted[0]), False
    if existing:
        frappe.throw(
            _("A draft membership invoice exists ({0}): submit or delete it, then retry.").format(
                existing[0].name
            )
        )

    _refuse_while_a_cancelled_invoice_has_a_live_ledger(member, membership)
    _refuse_after_a_termination_cancelled_the_invoice(member, membership)
    _refuse_if_membership_was_changed(membership, first_invoice)

    savepoint = f"retry_invoice_{frappe.generate_hash(length=10)}"
    frappe.db.savepoint(savepoint)
    invoice = MembershipCreationService()._create_membership_invoice(
        member, membership, membership_type, first_invoice=first_invoice
    )
    if not invoice and not rollback_to_savepoint(savepoint):
        frappe.db.rollback()  # savepoint already gone (a nested commit): nothing of ours to keep
    return invoice, True


def _membership_of_first_invoice(application):
    """The membership in what the approval stored; never another one of the member (#4904)."""
    first_invoice = application.first_invoice
    if not first_invoice:
        _refuse_retry(_("what the approval meant to invoice was not stored with this application"))
    if first_invoice.membership not in {row.name for row in application.memberships}:
        _refuse_retry(
            _("membership {0}, which the approval made, no longer exists").format(first_invoice.membership)
        )
    return frappe.get_doc("Membership", first_invoice.membership)


def _refuse_if_membership_ended(member, membership, memberships):
    """Somebody who left is not invoiced for the old membership, also not after coming back: the new one has its
    own first invoice (#4648). No mail either: it welcomes to a membership that is over.

    `memberships` are the member's, read under lock. One that was only replaced (Amend) goes on in the new one.
    """
    rows = {row.name: row for row in memberships}
    successor = {row.amended_from: row for row in memberships if row.amended_from and row.docstatus != 0}
    current = rows[membership.name]
    while current.name in successor:
        current = successor[current.name]
    if current.docstatus == 1 and current.status not in ENDED_STATUSES:
        return
    status = current.status if current.status in ENDED_STATUSES else "Cancelled"
    invoices = _invoices_of_this_membership(member, membership)
    if invoices:
        frappe.throw(
            _(
                "No approval email is sent: membership {0}, which this application was for, has ended ({1}). "
                "Invoice {2} stays as it is; cancel it by hand if the member does not owe it."
            ).format(current.name, _(status), invoices[0].name)
        )
    _refuse_retry(
        _("membership {0}, which this application was for, has ended ({1})").format(current.name, _(status))
    )


def _refuse_after_a_termination_cancelled_the_invoice(member, membership):
    """The termination decided that this period is not owed. Only its own cancel counts: after another one (a
    failed submit, a mistake of staff) the retry makes a fresh invoice."""
    from verenigingen.services.termination.termination_integration import TERMINATION_INVOICE_NOTE

    for row in _invoices_of_this_membership(member, membership, docstatus=2):
        if TERMINATION_INVOICE_NOTE in (row.remarks or ""):
            _refuse_retry(_("invoice {0} was cancelled when the member left").format(row.name))


def _refuse_if_membership_was_changed(membership, first_invoice):
    """Before a new invoice only."""
    amended = frappe.db.get_value("Membership", {"amended_from": membership.name}, "name")
    if amended:
        _refuse_retry(_("membership {0} was replaced by {1}").format(membership.name, amended))
    if membership.membership_type != first_invoice.membership_type:
        _refuse_retry(_("the type of membership {0} was changed after the approval").format(membership.name))


def _refuse_retry(reason):
    frappe.throw(
        _(
            "No invoice is created: {0}. If the member still owes the first period, make a Sales Invoice by "
            "hand, with the right amount and period, and send it to them."
        ).format(reason)
    )


def _retry_response(application_name, member, invoice, mail_sent, message, invoice_failed=False):
    return {
        "success": True,
        "invoice": invoice.name if invoice else None,
        "invoice_failed": invoice_failed,
        "mail_sent": mail_sent,
        "message": message,
        "member": member.name,
        "application": application_name,
    }


def _application_awaiting_invoice(application_name):
    """A marked application with its Member, after the advisory lock: a locking read of the application (the
    latest COMMITTED marker, not this transaction's snapshot), then refuse anything that cannot be retried."""
    application = frappe.db.get_value(
        "Membership Application Submission",
        application_name,
        ["status", "member", "invoice_failed_on", "first_invoice"],
        as_dict=True,
        for_update=True,
    )
    if not application:
        # Only an administrator reaches here for an unknown name (everyone else is refused by the permission
        # check, identically to a foreign one), so this tells them nothing new.
        frappe.throw(_("Application not found"), frappe.DoesNotExistError)
    if application.status != "Approved":
        frappe.throw(_("This application has not been approved, so there is no invoice to retry"))
    if not application.invoice_failed_on:
        frappe.throw(_("There is no failed invoice to retry for this application"))
    # Under lock, so that a termination or cancellation that was just committed counts. Before the Member, as a
    # termination and a cancellation lock them (#4904).
    application.memberships = _lock_memberships(application.member) if application.member else []
    row = application.member and frappe.db.get_value(
        "Member",
        application.member,
        ["name", "status"],
        as_dict=True,
        for_update=True,
    )
    if not row:
        frappe.throw(_("The member of this application no longer exists"))
    # The marker is kept on a refusal: the invoice was never created, and a suspended member can be retried later.
    if row.status != "Active":
        frappe.throw(
            _(
                "The member is {0}, so no invoice is created. If the member still owes it, make the invoice by hand."
            ).format(row.status)
        )
    application.first_invoice = frappe._dict(frappe.parse_json(application.first_invoice) or {})
    return application


@frappe.whitelist()
@high_security_api()  # Mails the applicant and restarts the confirmation window (#4248)
def resend_application_confirmation(application_name: str):
    """Staff: send an Unconfirmed application's confirmation link again, with a fresh confirmation window.

    Staff roles only (Roles.ADMIN_ROLES). An Unconfirmed application has no chapter yet, so no board member
    can hold it; the role check comes first and answers the same for an unknown and a real name.
    """
    from verenigingen.services.member.application.application_record import resend_confirmation

    _require_staff_for_unconfirmed()
    return resend_confirmation(_sanitize_application_name(application_name, "confirmation resend"))


@frappe.whitelist()
@high_security_api()  # Moves an application to review without the applicant's email proof (#4248)
def confirm_application_manually(application_name: str, reason: str):
    """Staff: confirm an Unconfirmed application without the applicant proving the email. The reason is
    required and stored with the acting user. Same checks as the applicant's own confirmation."""
    from verenigingen.services.member.application.application_record import (
        confirm_application_manually as confirm_manually,
    )

    _require_staff_for_unconfirmed()
    return confirm_manually(_sanitize_application_name(application_name, "manual confirmation"), reason)


def _require_staff_for_unconfirmed():
    if not Roles.ADMIN_ROLES.intersection(frappe.get_roles()):
        frappe.throw(
            _("You don't have permission to act on unconfirmed applications"), frappe.PermissionError
        )


@frappe.whitelist()
@standard_api()  # Read-only list for the review page's retry section (#1900)
def get_approved_applications_without_invoice():
    """Applications approved while the invoice FAILED (the marker), for the applications the caller may
    approve (the same chapter scope as approving), whose Member is still Active. Newest first, capped at 100.
    """
    from verenigingen.services.chapter.chapter_security import get_user_manageable_chapters

    chapters = get_user_manageable_chapters(frappe.session.user)
    if not chapters:
        return []
    application = frappe.qb.DocType("Membership Application Submission")
    member = frappe.qb.DocType("Member")
    query = (
        frappe.qb.from_(application)
        .join(member)
        .on(member.name == application.member)
        .select(
            application.name,
            application.applicant_name,
            application.email,
            application.chapter,
            application.member,
            application.review_date,
        )
        .where((application.status == "Approved") & application.invoice_failed_on.isnotnull())
        .where(member.status == "Active")
        .orderby(application.review_date, order=frappe.qb.desc)
        .limit(100)
    )
    if chapters != "all":
        query = query.where(application.chapter.isin(chapters))
    return query.run(as_dict=True)


@frappe.whitelist()
@standard_api()  # Application listing - read-only
def get_pending_applications(chapter: str | None = None, days_overdue: int | None = None):
    """Pending Review applications (not Members) the caller may read (#1765).

    Rows: name, application_id, applicant_name, email, membership_type, chapter, application_date
    (the confirmation time), days_pending. The scope is the MAS permission query, applied by
    `frappe.get_list`: a board member sees the chapters they hold a seat in, an admin everything.
    """
    from verenigingen.services.member.application.pending_applications import pending_review_applications

    return pending_review_applications(chapter=chapter, days_overdue=days_overdue)


def update_payment_history_for_invoice(member_name: str, invoice_name: str):
    """
    Background job to update member payment history with initial invoice.

    This runs after approval to ensure the invoice is fully committed and
    the member payment history is updated with the new invoice entry.

    Args:
        member_name: Member document name
        invoice_name: Sales Invoice document name
    """
    try:
        # Get member document
        member = frappe.get_doc("Member", member_name)

        # Get invoice document
        invoice = frappe.get_doc("Sales Invoice", invoice_name)

        # Verify invoice belongs to this member
        if invoice.customer != member.customer:
            # Pass the long detail as `message` (longtext) and keep a short `title`:
            # frappe.log_error maps the FIRST positional arg to the Error Log `method`
            # field (Data, max 140), so a long first arg raises CharacterLengthExceededError
            # under strict validation — defeating this swallow path.
            frappe.log_error(
                title="Payment History Update Error",
                message=(
                    f"Invoice {invoice_name} customer ({invoice.customer}) does not match "
                    f"member {member_name} customer ({member.customer})"
                ),
            )
            return

        # Get payment history manager
        from verenigingen.utils.member_financial_history_manager import get_payment_history_manager

        manager = get_payment_history_manager(member)

        # Build entry using the member's method
        def build_invoice_entry():
            return member._build_payment_history_entry(invoice)

        # Add or update the entry
        success = manager.add_or_update_entry(invoice_name, build_invoice_entry, "invoice")

        if success:
            frappe.logger().info(
                f"Successfully updated payment history for member {member_name} with invoice {invoice_name}"
            )
        else:
            frappe.log_error(
                title="Payment History Update Error",
                message=f"Failed to update payment history for member {member_name} with invoice {invoice_name}",
            )

    except NON_RESUMABLE_DB_ERRORS:
        raise  # 1213/1205 must reach the job runner, not become an Error Log row (#4313)
    except Exception as e:
        frappe.log_error(
            title="Payment History Update Error",
            message=f"Error updating payment history for member {member_name} with invoice {invoice_name}: {str(e)}",
        )
