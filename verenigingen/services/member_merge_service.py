"""
Member Merge Service

Provides functionality to merge duplicate member records with field-level
selection control. Handles identity and contact data while preserving
complex financial and volunteer relationships.

ERROR HANDLING PATTERN: OperationResult Pattern
===============================================
All API methods return OperationResult[Dict] with type-safe error handling.
Never throws exceptions - all errors returned as OperationResult.fail().

Public API Methods:
- get_merge_preview: Returns OperationResult[Dict] (merge preview with field comparisons)
- execute_merge: Returns OperationResult[Dict] (merge execution result)

Migration Status: ✅ COMPLETE (2025-11-24)
- Both API methods migrated from dict-based to OperationResult pattern
- Exception handling wrapped in try-catch blocks
- Type-safe error handling with comprehensive metadata
- All security checks and validation preserved

Business Context:
- Occasionally duplicate member records are created before discovering an existing member
- Need to consolidate identity/contact data without disrupting financial history
- Financial, volunteer, and ERPNext integration data remains with original records
- Secondary emails are preserved in the Contact record

Architecture:
- Field-level merge with smart defaults (prefer populated fields)
- Target record preserved, source record deleted after data extraction
- Child table data (payment history, SEPA mandates) NOT merged
- Linked records (Customer, Employee, User) NOT transferred automatically

Security:
- Requires write permission on both members
- Validates no active financial conflicts
- Audit trail via comment on target record

See: docs/patterns/OPERATION_RESULT_PATTERN.md
"""

import json
from typing import Any, Dict, List, Optional

import frappe
from frappe import _
from frappe.model.document import Document

from verenigingen.repositories import DuesScheduleRepository
from verenigingen.services.infrastructure.base_service import StatelessService
from verenigingen.utils.escape_text import escape_text_once
from verenigingen.utils.operation_result import OperationResult
from verenigingen.utils.security.api_security_framework import OperationType, critical_api
from verenigingen.utils.transaction_errors import (
    NON_RESUMABLE_DB_ERRORS,
    release_savepoint_if_present,
    rollback_to_savepoint,
)


class MemberMergeService(StatelessService):
    """Service for merging duplicate Member records with field-level control.

    Inherits from StatelessService for consistent logging, metrics, and error handling.
    """

    # Fields that can be merged (identity and contact data only)
    MERGEABLE_FIELDS = [
        # Identity
        "first_name",
        "middle_name",
        "tussenvoegsel",
        "last_name",
        # full_name is auto-calculated, not merged
        "pronouns",
        "aanhef",
        # Member ID (important for external references)
        "member_id",
        # Contact
        "email",
        "contact_number",
        "primary_address",
        # Personal
        "birth_date",
        # age is auto-calculated from birth_date, not merged
        "image",
        # Payment Details (basic info, not active integrations)
        "iban",
        "bic",
        "bank_account_name",
        "payment_method",
        "payment_reference",
        "credit_card_number",  # Last 4 digits only
        # Preferences
        "accepts_optional_communications",
        "permission_category",
        # Notes
        "notes",
    ]

    # Fields explicitly excluded (kept on target, not merged)
    EXCLUDED_FIELDS = [
        # Active Payment Integrations (require manual cancellation first)
        "mollie_customer_id",
        "mollie_mandate_id",
        "mollie_subscription_id",
        "subscription_status",
        "next_payment_date",
        "subscription_cancelled_date",
        # Membership
        "member_since",
        "member_end_date",
        "current_membership_plan",
        "current_membership_type",
        "current_dues_schedule",
        "dues_rate",
        "next_invoice_date",
        "cumulative_membership_duration",
        # Application
        "application_id",
        "application_status",
        "application_date",
        "reviewed_by",
        "review_date",
        "application_custom_fee",
        # ERPNext Links
        "customer",
        "contact",
        "user",
        "employee",
        "volunteer_record",
        # Status
        "status",
        "membership_status",
        # Chapter
        "current_chapter_display",
        "chapter_assigned_by",
        "previous_chapter",
        "chapter_change_reason",
    ]

    def __init__(self):
        """Initialize the merge service."""
        super().__init__(service_name="MemberMergeService")

    def get_merge_preview(self, source_name: str, target_name: str) -> Dict[str, Any]:
        """
        Generate a preview of the merge operation showing field-by-field comparison.

        Args:
            source_name: Name of the member record to be deleted after merge
            target_name: Name of the member record to keep

        Returns:
            Dictionary containing:
                - source: Source member data
                - target: Target member data
                - fields: List of mergeable fields with values and suggestions
                - warnings: List of warnings about excluded data

        Raises:
            frappe.PermissionError: If user lacks write permission
            frappe.ValidationError: If members have financial conflicts
        """
        # Load members with permission checks
        source = frappe.get_doc("Member", source_name)
        target = frappe.get_doc("Member", target_name)

        # Verify write permission
        source.check_permission("write")
        target.check_permission("write")

        # Check for conflicts
        warnings = self._check_merge_conflicts(source, target)

        # Build field comparison
        field_comparisons = []
        for fieldname in self.MERGEABLE_FIELDS:
            source_value = source.get(fieldname)
            target_value = target.get(fieldname)

            # Smart default: prefer populated over empty
            suggested = None
            if source_value and not target_value:
                suggested = "source"
            elif target_value and not source_value:
                suggested = "target"
            elif source_value == target_value:
                suggested = "target"  # Keep target if values match
            # If both populated but different, no suggestion - user must choose

            field_meta = source.meta.get_field(fieldname)
            field_comparisons.append(
                {
                    "fieldname": fieldname,
                    "label": field_meta.label if field_meta else fieldname,
                    "fieldtype": field_meta.fieldtype if field_meta else "Data",
                    "source_value": source_value,
                    "target_value": target_value,
                    "suggested": suggested,
                    "has_conflict": bool(source_value and target_value and source_value != target_value),
                }
            )

        return {
            "source": {
                "name": source.name,
                "full_name": source.full_name,
                "email": source.email,
                "member_id": source.member_id,
            },
            "target": {
                "name": target.name,
                "full_name": target.full_name,
                "email": target.email,
                "member_id": target.member_id,
            },
            "fields": field_comparisons,
            "warnings": warnings,
        }

    def _check_merge_conflicts(self, source: Document, target: Document) -> List[str]:
        """
        Check for conflicts that might complicate the merge.

        Returns list of warning messages.
        """
        warnings = []

        # #1325: warn up front if the source has a Membership Dues Schedule
        # that would refuse deletion (and so refuse the whole merge --
        # _ensure_source_deletable, called from execute_merge) -- staff
        # should see this BEFORE filling in field selections, not after
        # clicking through the whole dialog only to have the merge refused.
        blocked_schedules = self._find_blocked_dues_schedules(source.name)
        if blocked_schedules:
            schedule_list = ", ".join(blocked_schedules.keys())
            warnings.append(
                _(
                    "Source member has a Membership Dues Schedule still referenced by "
                    "another record ({0}). The merge will be REFUSED until this is resolved."
                ).format(schedule_list)
            )

        # Check for active memberships
        if source.current_membership_plan:
            warnings.append(
                f"Source member has active membership: {source.current_membership_plan}. "
                "This will NOT be transferred."
            )

        # Check for unpaid invoices
        unpaid_count = frappe.db.count(
            "Sales Invoice",
            filters={
                "member": source.name,
                "status": ["in", ["Unpaid", "Overdue", "Partly Paid"]],
            },
        )
        if unpaid_count > 0:
            warnings.append(
                f"Source member has {unpaid_count} unpaid invoice(s). "
                "These will remain linked to the source member."
            )

        # Check for volunteer record
        if source.volunteer_record:
            warnings.append(
                f"Source member has volunteer record: {source.volunteer_record}. "
                "This will NOT be transferred."
            )

        # Check for active Mollie subscriptions
        if source.mollie_subscription_id and source.subscription_status == "active":
            warnings.append(
                f"Source member has ACTIVE Mollie subscription ({source.mollie_subscription_id}). "
                "Cancel this subscription in Mollie BEFORE merging to avoid billing issues."
            )
        if target.mollie_subscription_id and target.subscription_status == "active":
            warnings.append(
                f"Target member has ACTIVE Mollie subscription ({target.mollie_subscription_id}). "
                "Mollie integration IDs will NOT be merged."
            )

        # Check for linked User account
        if source.user and target.user and source.user != target.user:
            warnings.append("Both members have different User accounts. Target's User account will be kept.")
        elif source.user and not target.user:
            warnings.append(
                f"Source has User account: {source.user}. This will NOT be transferred for security reasons. "
                "Please manually transfer if needed."
            )

        # Check for ERPNext Customer
        if source.customer and target.customer and source.customer != target.customer:
            warnings.append(
                "Both members have different Customer records. Invoices will remain on their respective Customers."
            )

        return warnings

    def execute_merge(
        self,
        source_name: str,
        target_name: str,
        field_selections: Dict[str, str],
    ) -> Dict[str, Any]:
        """
        Execute the merge operation with user's field selections.

        Args:
            source_name: Name of member to be deleted
            target_name: Name of member to keep
            field_selections: Dict mapping fieldname -> "source" or "target"

        Returns:
            Result dict with success status and merged member name

        Raises:
            frappe.ValidationError: If validation fails
        """
        # Load members
        source = frappe.get_doc("Member", source_name)
        target = frappe.get_doc("Member", target_name)

        # Verify permissions
        source.check_permission("write")
        target.check_permission("write")

        # #1325: refuse before any write if deleting the source would be
        # refused and converted into an anonymization (#1306). Checking this
        # up front -- before target.save() or any dependency delete -- means
        # a blocked merge changes NEITHER Member: the earlier shape let
        # target.save() and the anonymization's own frappe.db.commit() land
        # on the same connection before the eventual raise, so a merge that
        # was reported as a failure had already partially completed.
        self._ensure_source_deletable(source)

        # Track changes for audit
        changes = []
        secondary_emails = []
        member_id_changed = False

        # Apply field selections
        for fieldname, choice in field_selections.items():
            if fieldname not in self.MERGEABLE_FIELDS:
                continue

            if choice == "source":
                source_value = source.get(fieldname)
                target_value = target.get(fieldname)

                if source_value != target_value:
                    # Handle email specially - save secondary to Contact
                    if fieldname == "email" and target_value:
                        secondary_emails.append(target_value)

                    # Track if member_id is being changed (unique constraint issue)
                    if fieldname == "member_id":
                        member_id_changed = True

                    target.set(fieldname, source_value)
                    changes.append(
                        {
                            "field": fieldname,
                            "from": target_value,
                            "to": source_value,
                        }
                    )

        # If member_id is being changed, we must delete source BEFORE saving target
        # to avoid unique constraint violation
        if member_id_changed:
            self._delete_source_member_and_dependencies(source)

        # Save target with merged data
        target.flags.ignore_mandatory = True  # Some fields might be auto-calculated
        target.save()

        # Add secondary emails to Contact if exists
        if secondary_emails and target.contact:
            self._add_secondary_emails(target.contact, secondary_emails)

        # Add audit trail comment
        merge_comment = self._format_merge_comment(source.name, changes)
        target.add_comment("Info", merge_comment)

        # Delete source member if not already deleted
        if not member_id_changed:
            self._delete_source_member_and_dependencies(source)

        frappe.db.commit()

        return {
            "success": True,
            "merged_member": target.name,
            "changes_applied": len(changes),
            "secondary_emails_saved": len(secondary_emails),
        }

    def _find_blocked_dues_schedules(self, source_name: str) -> Dict[str, list]:
        """
        Read-only: which of `source_name`'s Membership Dues Schedules would
        Member.on_trash's handle_member_deletion (#1306) refuse to delete
        right now?

        Reuses MemberCleanupService._find_blocked_schedules -- the SAME
        predicate handle_member_deletion consults before deciding to
        anonymize instead of delete -- so "would this merge succeed" and
        "would a direct delete succeed" never disagree. Queries ALL of the
        source's dues schedules regardless of status, matching
        handle_member_deletion's own query exactly: DuesScheduleRepository.
        get_schedules_for_members filters to status="Active", which would
        miss a Cancelled-but-still-referenced schedule that
        handle_member_deletion would still catch.

        Called from three places, all needing the SAME up-to-date answer:
        _ensure_source_deletable (throws), _check_merge_conflicts (a preview
        warning, #1325 -- 58% of members on veg11 have an invoice-referenced
        schedule and so can never be a merge source, which staff should see
        before filling in the merge dialog, not after), and the second call
        in _delete_source_member_and_dependencies (closes the TOCTOU window
        between the first check and the actual delete).

        Returns {schedule_name: [(reference_doctype, reference_docname), ...]}
        for every blocked schedule; empty if none are blocked.
        """
        from verenigingen.services.member.lifecycle.member_cleanup_service import (
            get_member_cleanup_service,
        )

        schedule_names = frappe.get_all(
            "Membership Dues Schedule", filters={"member": source_name}, pluck="name"
        )
        if not schedule_names:
            return {}

        return get_member_cleanup_service()._find_blocked_schedules(source_name, schedule_names)

    def _ensure_source_deletable(self, source: Document) -> None:
        """
        Refuse the merge if deleting `source` would be refused right now.

        Called twice: once up front in execute_merge (before any write) and
        once again immediately before the final Member delete in
        _delete_source_member_and_dependencies (closing the window where a
        blocking reference could appear in between -- see that call site).

        Raises:
            frappe.ValidationError: if any schedule is still referenced by
                another document (e.g. a Sales Invoice), naming the schedule
                and its references so the caller knows what to resolve first.
        """
        blocked = self._find_blocked_dues_schedules(source.name)
        if not blocked:
            return

        refs_text = "; ".join(
            f"{schedule} ({', '.join(f'{dt} {dn}' for dt, dn in refs)})" for schedule, refs in blocked.items()
        )
        frappe.throw(
            _(
                "Cannot merge: source member {0} has a Membership Dues Schedule still "
                "referenced by another record ({1}). Resolve those references before merging."
            ).format(source.name, refs_text)
        )

    def _delete_source_member_and_dependencies(self, source: Document) -> None:
        """
        Delete source member and its dependent records in proper order.

        Deletion order:
        1. Membership Dues Schedules (depend on member and membership)
        2. Memberships (depend on member)
        3. Customer (if no invoices)
        4. Member itself

        Note: Does NOT delete User, Employee, Volunteer, Contact records

        Security:
            - Permission verified before calling this method (source.check_permission("write"))
            - @critical_api decorator on public API ensures audit logging
            - Child record deletes use ignore_permissions=True for cascade cleanup
            - Final member delete uses ignore_permissions=False to re-verify
        """
        from verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule_hooks import (
            delete_dues_schedule_with_backlink_cleanup,
        )

        # SECURITY JUSTIFICATION: ignore_permissions=True on child record deletes because:
        # 1. Write permission on source member already verified (line 308)
        # 2. @critical_api decorator provides audit logging
        # 3. These are child/linked records of the source member being deleted
        # 4. User may not have direct Dues Schedule/Membership permissions
        # 5. Final Member delete at line 419 uses ignore_permissions=False for re-verification

        # Delete Membership Dues Schedules first
        dues_repo = DuesScheduleRepository()
        dues_schedules = dues_repo.get_schedules_for_members([source.name], fields=["name"])
        for schedule in dues_schedules:
            try:
                # #1264: force=True bypassed the ordinary link-integrity check
                # (LinkExistsError), so a schedule still named by a Sales
                # Invoice's membership_dues_schedule_display was deleted
                # anyway -- an unintended side effect of the bypass, not
                # anything this merge's own design calls for: the merge
                # already documents (_check_merge_conflicts) that unpaid
                # invoices "remain linked to the source member" and are
                # deliberately NOT touched by the merge. Without force, a
                # still-referenced schedule raises LinkExistsError, caught
                # below and logged like any other per-schedule failure --
                # the schedule survives instead of orphaning the invoice,
                # mirroring the Customer-preservation branch a few lines
                # below (keep the record, log, move on).
                #
                # #1264 round 2: a real schedule's OWNING Member (source,
                # here) always carries its own current_dues_schedule/
                # application_dues_schedule back-link, which would otherwise
                # raise LinkExistsError for every ordinary (non-invoice) case
                # too -- clear it first so only a genuine external reference
                # (the invoice) can still block the delete.
                #
                # #1264 round 3: this loop is EXACTLY the "per-record
                # catch-and-continue caller" shape the review flagged as the
                # one where nothing else forces a rollback if a refused
                # delete leaves the back-link cleared -- clearing and
                # deleting now happen as one savepoint-wrapped unit instead.
                # Security: see the SECURITY JUSTIFICATION note above (write
                # permission on source member already verified).
                delete_dues_schedule_with_backlink_cleanup(
                    schedule.name, source.name, ignore_permissions=True
                )
            except NON_RESUMABLE_DB_ERRORS:
                # #3358: a 1213 has rolled the transaction back and a 1205 left the cascade
                # half-applied; carrying on to the Member delete and the commit is wrong.
                # execute_merge's wrapper (#561) re-raises it, but only if it gets here.
                raise
            except Exception as e:
                self.logger.error(f"Failed to delete Dues Schedule {schedule.name}: {str(e)}")

        # Delete Memberships
        memberships = frappe.get_all("Membership", filters={"member": source.name})
        for membership in memberships:
            try:
                # Security: see the SECURITY JUSTIFICATION note at the top of
                # this method -- write permission on source member already
                # verified (execute_merge, line 308) before this cascade runs.
                frappe.delete_doc("Membership", membership.name, force=True, ignore_permissions=True)
            except NON_RESUMABLE_DB_ERRORS:
                # #3358: a 1213 has rolled the transaction back and a 1205 left the cascade
                # half-applied; carrying on to the Member delete and the commit is wrong.
                # execute_merge's wrapper (#561) re-raises it, but only if it gets here.
                raise
            except Exception as e:
                self.logger.error(f"Failed to delete Membership {membership.name}: {str(e)}")

        # Delete Customer if exists and has no invoices
        if source.customer:
            try:
                has_invoices = frappe.db.exists("Sales Invoice", {"customer": source.customer})
                if has_invoices:
                    self.logger.info(
                        f"Cannot delete Customer {source.customer} - has invoices. Keeping Customer."
                    )
                else:
                    # Security: See justification at line 391 - cascade delete with verified permissions
                    frappe.delete_doc("Customer", source.customer, force=True, ignore_permissions=True)
            except NON_RESUMABLE_DB_ERRORS:
                # #3358: a 1213 has rolled the transaction back and a 1205 left the cascade
                # half-applied; carrying on to the Member delete and the commit is wrong.
                # execute_merge's wrapper (#561) re-raises it, but only if it gets here.
                raise
            except Exception as e:
                self.logger.error(f"Failed to delete Customer {source.customer}: {str(e)}")

        # #1325 TOCTOU: re-check immediately before the delete. The first
        # check (execute_merge, before target.save()) can be stale by the
        # time we get here -- a Sales Invoice could reference one of
        # source's schedules in the window between that check and this
        # delete. Nothing commits between target.save() and this point
        # (Pattern 4: execute_merge commits once, at the very end, after
        # this method returns), so raising here still rolls back cleanly.
        # Without this, frappe.delete_doc below would still trigger
        # Member.on_trash -> handle_member_deletion -> the SAME guard, but
        # THAT path anonymizes and calls its own frappe.db.commit() (#1306)
        # before raising -- which would persist target.save() despite the
        # eventual raise, reintroducing the exact partial-commit bug this
        # issue fixed, just via a narrower window instead of every time.
        self._ensure_source_deletable(source)

        # Finally, delete the Member itself
        # Note: This does NOT delete User, Employee, Volunteer records
        frappe.delete_doc(
            "Member",
            source.name,
            ignore_permissions=False,
            force=True,
        )

    def _add_secondary_emails(self, contact_name: str, emails: List[str]) -> None:
        """Add secondary emails to Contact record."""
        try:
            contact = frappe.get_doc("Contact", contact_name)

            # Get existing emails
            existing = {row.email_id for row in contact.email_ids}

            # Add new emails
            for email in emails:
                if email and email not in existing:
                    contact.append(
                        "email_ids",
                        {
                            "email_id": email,
                            "is_primary": 0,
                        },
                    )

            # SECURITY: ignore_permissions acceptable - permission verified on both
            # members at start of merge, and contact belongs to target member
            contact.save(ignore_permissions=True)

        except NON_RESUMABLE_DB_ERRORS:
            # #3493: a 1213 has rolled the transaction back (target's merged fields
            # included) and a 1205 left it half-applied; swallowing either let
            # execute_merge delete the source Member and commit. execute_merge's
            # wrapper (#561) re-raises it, but only if it gets here.
            raise
        except Exception as e:
            # #3893 (maintainer ruling 2026-12-05): losing the target's old email silently is
            # not acceptable, so ANY failure stops the merge. Nothing is committed yet (one
            # commit at the end of execute_merge) and the wrapper rolls back to its savepoint,
            # so staff see this message and can retry.
            self.logger.error(f"Failed to add secondary emails to Contact {contact_name}: {str(e)}")
            frappe.throw(
                _(
                    "Merge stopped: could not copy the email address(es) {0} to Contact {1}. "
                    "Nothing was merged or deleted; please try again."
                ).format(", ".join(addr for addr in emails if addr), contact_name)
            )

    def _format_merge_comment(self, source_name: str, changes: List[Dict[str, Any]]) -> str:
        """Format a human-readable merge audit comment."""
        comment_parts = [
            f"<strong>Merged from:</strong> {escape_text_once(source_name)}",
            f"<strong>Fields updated:</strong> {len(changes)}",
        ]

        if changes:
            comment_parts.append("<br><br><strong>Changes:</strong><ul>")
            for change in changes[:10]:  # Limit to first 10 for readability
                field = escape_text_once(change["field"])
                from_val = escape_text_once(change["from"]) if change["from"] else "(empty)"
                to_val = escape_text_once(change["to"]) if change["to"] else "(empty)"
                comment_parts.append(f"<li><code>{field}</code>: {from_val} → {to_val}</li>")
            if len(changes) > 10:
                comment_parts.append(f"<li>... and {len(changes) - 10} more</li>")
            comment_parts.append("</ul>")

        return "".join(comment_parts)


# Whitelisted API methods


@frappe.whitelist()
@critical_api(operation_type=OperationType.MEMBER_DATA)
def get_merge_preview(source_name: str, target_name: str) -> Dict[str, Any]:
    """
    API endpoint to get merge preview.

    Returns:
        Dict: Preview data with field comparisons and warnings (OperationResult.to_dict() format)

    Security:
        - Requires write permission on both members
        - Never throws exceptions (returns failed OperationResult)
    """
    service = MemberMergeService()
    try:
        preview_data = service.get_merge_preview(source_name, target_name)
        return OperationResult.ok(
            preview_data, message=f"Generated merge preview for {source_name} → {target_name}"
        ).to_dict()
    except frappe.PermissionError as e:
        return OperationResult.fail(
            _("Insufficient permissions to merge members"),
            errors=[str(e)],
            source=source_name,
            target=target_name,
        ).to_dict()
    except frappe.ValidationError as e:
        return OperationResult.fail(str(e), errors=[str(e)], source=source_name, target=target_name).to_dict()
    except Exception as e:
        service.logger.error(f"Unexpected error in merge preview for {source_name} → {target_name}: {str(e)}")
        return OperationResult.fail(
            _("An error occurred while generating merge preview"),
            errors=[str(e)],
            source=source_name,
            target=target_name,
        ).to_dict()


@frappe.whitelist()
@critical_api(operation_type=OperationType.MEMBER_DATA)
def execute_merge(
    source_name: str,
    target_name: str,
    field_selections: str | Dict[str, str],
) -> Dict[str, Any]:
    """
    API endpoint to execute member merge.

    Args:
        field_selections: JSON string or dict mapping fieldname -> "source"|"target"

    Returns:
        Dict: Merge result with merged member name and statistics (OperationResult.to_dict() format)

    Security:
        - Requires write permission on both members
        - Never throws exceptions (returns failed OperationResult)
    """
    service = MemberMergeService()
    try:
        # Parse field_selections if it's a JSON string
        if isinstance(field_selections, str):
            field_selections = json.loads(field_selections)
    except json.JSONDecodeError as e:
        return OperationResult.fail(
            _("Invalid field selections format"), errors=[str(e)], source=source_name, target=target_name
        ).to_dict()

    # #1325 TOCTOU: a savepoint scoped to THIS merge attempt, not a whole-
    # transaction frappe.db.rollback() -- which would also discard anything
    # unrelated already pending earlier on the same connection (a real
    # request typically has nothing pending here, but a whole-transaction
    # rollback is still a blunter instrument than it needs to be, and it is
    # what let the wrapper's own rollback wipe a test's own uncommitted
    # fixtures in an earlier version of this fix). Every branch below either
    # rolls back to this savepoint (a caught failure) or releases it (the
    # success path); "Never throws exceptions - all errors returned as
    # OperationResult.fail()" (module docstring) means "a failure changes
    # nothing", not just "a failure doesn't crash".
    #
    # rollback_to_savepoint tolerates a MISSING savepoint (MariaDB 1305)
    # instead of raising and replacing the real error with it. Two things
    # can make it missing by the time we get here: the pre-existing
    # MemberAnonymizedInsteadOfDeleted path (#1306), whose own internal
    # frappe.db.commit() clears the whole savepoint stack (any commit does;
    # rollback_to_savepoint cannot undo an already-committed transaction
    # either way), and a NON_RESUMABLE_DB_ERRORS condition (MariaDB 1213,
    # which the server resolves by rolling the ENTIRE transaction back,
    # savepoints included -- frappe/utils/transaction_errors.py's module
    # docstring). Both land in the generic `except Exception` branch below
    # and are handled by the same tolerant helper, not a separate branch --
    # rollback_to_savepoint's 1305 handling does not depend on which
    # exception triggered it.
    savepoint = f"execute_merge_{frappe.generate_hash(length=10)}"
    frappe.db.savepoint(savepoint)
    try:
        merge_result = service.execute_merge(source_name, target_name, field_selections)
    except frappe.DoesNotExistError as e:
        rollback_to_savepoint(savepoint)
        return OperationResult.fail(
            _("Member not found"), errors=[str(e)], source=source_name, target=target_name
        ).to_dict()
    except frappe.PermissionError as e:
        rollback_to_savepoint(savepoint)
        return OperationResult.fail(
            _("Insufficient permissions to merge members"),
            errors=[str(e)],
            source=source_name,
            target=target_name,
        ).to_dict()
    except frappe.ValidationError as e:
        # The ONLY branch reachable after execute_merge has already written
        # (target.save(), etc.) via a normal (non-DB-error) code path -- the
        # second _ensure_source_deletable check, or MemberAnonymizedInstead
        # OfDeleted (#1306). Frappe's own request layer only rolls back an
        # UNCAUGHT exception (frappe/app.py's `except Exception: db.rollback()`);
        # since this function catches ValidationError and returns a normal
        # dict, the request looks SUCCESSFUL from the outside and
        # frappe/app.py's sync_database() would otherwise COMMIT whatever is
        # pending -- durably persisting target.save() despite this being a
        # reported failure.
        rollback_to_savepoint(savepoint)
        return OperationResult.fail(str(e), errors=[str(e)], source=source_name, target=target_name).to_dict()
    except AttributeError as e:
        # Handle pre-existing bugs in service methods
        rollback_to_savepoint(savepoint)
        service.logger.error(f"AttributeError in member merge {source_name} → {target_name}: {str(e)}")
        return OperationResult.fail(
            _("An internal error occurred. Please contact support."),
            errors=[str(e)],
            source=source_name,
            target=target_name,
        ).to_dict()
    except NON_RESUMABLE_DB_ERRORS:
        # #561: a 1213 deadlock (which also destroys the savepoint above,
        # making rollback_to_savepoint's tolerance of a missing savepoint
        # load-bearing here) or a 1205 lock-wait timeout leaves the
        # transaction in a state this handler is not equipped to clean up
        # after or meaningfully report as "the merge failed" -- propagate
        # unconditionally rather than flattening it into the generic
        # `except Exception` message below, which would hide that this was
        # specifically a non-resumable DB condition. The caller owns the
        # transaction boundary; this is the one exception class this
        # otherwise "never throws" wrapper does not convert to a fail dict.
        raise
    except Exception as e:
        rollback_to_savepoint(savepoint)
        service.logger.error(f"Unexpected error in member merge {source_name} → {target_name}: {str(e)}")
        return OperationResult.fail(
            _("An error occurred while merging members"),
            errors=[str(e)],
            source=source_name,
            target=target_name,
        ).to_dict()
    else:
        release_savepoint_if_present(savepoint)
        return OperationResult.ok(
            merge_result, message=f"Successfully merged {source_name} into {merge_result['merged_member']}"
        ).to_dict()
