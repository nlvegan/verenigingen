# Copyright (c) 2025, Frappe Technologies and contributors
# For license information, please see license.txt

"""
ChapterAssignmentService - Chapter member assignment operations

This service handles administrative chapter assignment operations, including
assignment with automatic cleanup of existing memberships and board roles.

Extracted from chapter.py:
- assign_member_to_chapter() - Lines 1050-1117 (68 LOC)
- assign_member_to_chapter_with_cleanup() - Lines 1160-1270 (111 LOC)
Total extraction: ~179 LOC

Note: join_chapter() and leave_chapter() operations remain delegated to
ChapterMembershipManager (utils/chapter_membership_manager.py) as they
handle member-initiated portal operations with different security context.

Architecture:
- Static methods for stateless operations
- Secure document operations for all updates
- Comprehensive cleanup logic for reassignments
- Member tracking field updates
- Comment/audit trail creation

Security:
- Uses secure_document_operation for all document modifications
- Required permissions: Member:write; the audit Comment is written as a system_operation
  owned by the acting user (#2218 ruling, #2572), so it does not need Comment:create
- Proper justification logging for all privileged operations
- No permission bypasses

Dependencies:
- frappe.db for membership queries
- secure_document_operation for secure updates
- Chapter.add_member() for membership creation
- Member document for tracking updates
"""

from typing import TYPE_CHECKING, Any, Dict, Optional

import frappe
from frappe import _
from frappe.utils import today

from verenigingen.services.chapter.board_table_write_rule import board_seat_service_scope
from verenigingen.services.infrastructure.base_service import StatelessService
from verenigingen.utils.transaction_errors import (
    NON_RESUMABLE_DB_ERRORS,
    release_savepoint_if_present,
    rollback_to_savepoint,
)

if TYPE_CHECKING:
    from frappe.model.document import Document


class ChapterAssignmentService(StatelessService):
    """
    Service for managing administrative chapter member assignments.

    This service handles:
    - Direct member assignment to chapters (admin operation)
    - Assignment with automatic cleanup of existing memberships
    - Board membership cleanup during reassignment
    - Member tracking field updates
    - Audit trail creation via comments
    """

    def __init__(self) -> None:
        """Initialize the chapter assignment service."""
        super().__init__(service_name="ChapterAssignmentService")

    # ========================================================================
    # PUBLIC ASSIGNMENT METHODS
    # ========================================================================

    def assign_member(
        self, member: str, chapter: str, note: Optional[str] = None, join_date: Optional[str] = None
    ) -> Dict[str, Any]:
        """Assign a member to a chapter.

        This is the basic assignment operation for administrative use.
        Does not perform cleanup of existing memberships - use
        assign_with_cleanup() for that.

        Args:
            member: Member ID to assign
            chapter: Chapter name to assign to
            note: Optional note explaining the assignment
            join_date: Optional chapter join date (defaults to today if not provided)

        Returns:
            Dict with:
                - success: bool (False when the member was not assigned)
                - added_to_members: bool
                - message: str (reason, when nothing was added)

        Raises:
            frappe.ValidationError: If member or chapter missing/invalid
        """
        if not member or not chapter:
            frappe.throw(_("Member and Chapter are required"))

        # Chained (no `chapter_doc` variable): the ast-field-analyzer hook reads
        # `chapter_doc.member_manager`, a property, as a missing field.
        result = frappe.get_doc("Chapter", chapter).member_manager.add_member(member, join_date=join_date)

        if result.get("action") == "already_exists":
            # Nothing changed, so there is nothing to record: rewriting the tracking
            # fields or adding "Changed chapter to ..." would assert a change that
            # did not happen (#1584).
            return {
                "success": True,
                "added_to_members": False,
                "message": _("Member is already assigned to {0}").format(chapter),
            }

        if not self._is_enabled_in_chapter(member, chapter) or not result.get("success"):
            # add_member refused, or (first-time add of a non-Active member) wrote a
            # disabled row: either way the member is not assigned, and the tracking
            # fields and audit comment must not say they are (#1584).
            return {
                "success": False,
                "added_to_members": False,
                "message": self._not_assigned_reason(member, chapter, result),
            }

        self._update_member_tracking_fields(member=member, chapter=chapter, note=note)

        # Create audit comment if note provided
        if note:
            self._create_assignment_comment(member=member, chapter=chapter, note=note)

        return {"success": True, "added_to_members": True}

    @staticmethod
    def _is_enabled_in_chapter(member: str, chapter: str) -> bool:
        """Whether the member now holds an enabled row in the chapter."""
        return bool(frappe.db.exists("Chapter Member", {"parent": chapter, "member": member, "enabled": 1}))

    @staticmethod
    def _not_assigned_reason(member: str, chapter: str, result: Dict[str, Any]) -> str:
        """Why the member was not assigned.

        The reason names the Member's current status, which a caller who cannot read
        that Member must not learn (#1590); they get a generic reason instead.
        add_member's own message is used only when add_member itself refused: when
        it reported success but left a disabled row (a non-Active member's first add,
        until #1582), its message is the success text and would read as the reason.
        """
        if not frappe.has_permission("Member", "read", doc=member):
            return _("The member could not be assigned to {0}").format(chapter)
        if not result.get("success"):
            return result.get("message") or result.get("error") or _("Member could not be assigned")
        return _(
            "Member {0} was not assigned: their current status ({1}) keeps them disabled in this chapter"
        ).format(member, frappe.db.get_value("Member", member, "status"))

    def assign_with_cleanup(
        self, member: str, chapter: str, note: Optional[str] = None, join_date: Optional[str] = None
    ) -> Dict[str, Any]:
        """Assign a member to a chapter with automatic cleanup.

        This method:
        1. Removes member from all other chapters
        2. Ends all board memberships
        3. Assigns to target chapter
        4. Updates tracking fields

        Use this for member reassignment scenarios where the member
        should only belong to the target chapter.

        Args:
            member: Member ID to assign
            chapter: Chapter name to assign to
            note: Optional note explaining the assignment
            join_date: Optional chapter join date (defaults to today if not provided)

        Returns:
            Dict with:
                - success: bool
                - added_to_members: bool
                - cleanup_performed: bool
                - message: str

        Raises:
            frappe.ValidationError: If member or chapter missing/invalid
        """
        if not member or not chapter:
            frappe.throw(_("Member and Chapter are required"))

        # The cleanup removes the member from every other chapter and ends their board
        # seats BEFORE the add is attempted, and add_member can then refuse (a
        # non-Active member, #1582/#1564) by RETURNING success False, not by raising.
        # Everything below is one unit: a refusal or an exception rolls it back, so a
        # refused move leaves the member's rows and seats as they were (#1793). Attempting
        # the add first would not do: the already-in-target branches below key on the
        # post-cleanup state, and a pre-check would duplicate add_member's refusal rules.
        savepoint = f"assign_with_cleanup_{frappe.generate_hash(length=10)}"
        frappe.db.savepoint(savepoint)
        try:
            cleanup_performed = False

            # 1. Cleanup existing chapter memberships
            cleanup_performed = (
                self._cleanup_chapter_memberships(member=member, target_chapter=chapter) or cleanup_performed
            )

            # 2. Cleanup board memberships
            cleanup_performed = (
                self._cleanup_board_memberships(member=member, reassignment_reason=f"Reassigned to {chapter}")
                or cleanup_performed
            )

            # 3. Check if already in target chapter
            existing_memberships = frappe.get_all(
                "Chapter Member", filters={"member": member, "enabled": 1}, fields=["parent"]
            )

            already_in_target = any(m.parent == chapter for m in existing_memberships)

            # 4. Handle different scenarios
            if already_in_target and len(existing_memberships) == 1:
                # Already in target, no other chapters
                result = {"success": True, "added_to_members": False, "cleanup_performed": cleanup_performed}

                if cleanup_performed:
                    result["message"] = _("Member was already in {0}. Board roles have been ended.").format(
                        chapter
                    )
                else:
                    result["message"] = _("Member is already assigned to {0}").format(chapter)

            elif already_in_target and len(existing_memberships) > 1:
                # In target plus others - cleanup performed
                result = {"success": True, "added_to_members": False, "cleanup_performed": True}
                result["message"] = _(
                    "Member was already in {0}. Other chapter memberships and board roles have been ended."
                ).format(chapter)

            else:
                # Not in target - perform assignment
                result = self.assign_member(member, chapter, note, join_date=join_date)
                result["cleanup_performed"] = cleanup_performed

                # A refusal keeps its own reason; "successfully assigned" would be false.
                if result["success"] and cleanup_performed:
                    result["message"] = _(
                        "Member successfully assigned to {0}. Previous memberships and board roles have been ended."
                    ).format(chapter)
                elif result["success"]:
                    result["message"] = _("Member successfully assigned to {0}").format(chapter)

            if result["success"]:
                release_savepoint_if_present(savepoint)
            else:
                rollback_to_savepoint(savepoint)
                result["cleanup_performed"] = False
            return result

        except NON_RESUMABLE_DB_ERRORS as e:
            # Propagate (#561), but a 1205 keeps the transaction and its savepoints alive,
            # so the cleanup would otherwise stay applied with no add and a later commit
            # would make that durable. A 1213 has already destroyed the savepoint;
            # rollback_to_savepoint tolerates that.
            if isinstance(e, frappe.QueryTimeoutError):
                rollback_to_savepoint(savepoint)
            raise
        except Exception as e:
            rollback_to_savepoint(savepoint)
            self.logger.error(f"Error in assign_with_cleanup: {str(e)}")
            return {"success": False, "message": str(e)}

    # ========================================================================
    # CLEANUP HELPER METHODS (Private)
    # ========================================================================

    def _cleanup_chapter_memberships(self, member: str, target_chapter: str) -> bool:
        """Remove member from all chapters except target.

        Args:
            member: Member ID
            target_chapter: Chapter to keep membership in

        Returns:
            True if any cleanup was performed
        """
        cleanup_performed = False

        existing_memberships = frappe.get_all(
            "Chapter Member", filters={"member": member, "enabled": 1}, fields=["parent", "name"]
        )

        for membership in existing_memberships:
            if membership.parent != target_chapter:
                self._remove_from_old_chapter(member, membership.parent, target_chapter)
                cleanup_performed = True
            else:
                self.logger.info(f"Member {member} is already in target chapter {target_chapter}")

        return cleanup_performed

    def _remove_from_old_chapter(self, member: str, old_chapter: str, target_chapter: str) -> None:
        """Remove the member from one old chapter through the full path, or refuse the move.

        Chapter.remove_member records the termination history and tells both boards. It
        raises when the old chapter cannot be saved: a deliberate refusal (the National
        Board chapter for a Verenigingen Administrator), a chapter that fails its own
        validation, or a lock timeout. A direct ``set_value(enabled=0)`` fallback used to
        disable the row anyway: no history, no "Member left" mail, and the refusal
        bypassed (#1945). The raise now ends the move; assign_with_cleanup rolls back.
        """
        logged_before = len(frappe.local.message_log)
        try:
            frappe.get_doc("Chapter", old_chapter).remove_member(
                member, leave_reason=f"Reassigned to {target_chapter}"
            )
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            reason = str(e) or self._last_logged_message(logged_before) or type(e).__name__
            # frappe.throw() queues the raw reason too; the caller must see one message.
            del frappe.local.message_log[logged_before:]
            frappe.throw(
                _("{0} could not be removed from chapter {1}, so the move to {2} was not made: {3}").format(
                    member, old_chapter, target_chapter, reason
                )
            )
        self.logger.info(f"Removed member {member} from chapter {old_chapter}")

    @staticmethod
    def _last_logged_message(since: int) -> str:
        """Text of the newest message queued since ``since`` (a throw with no exception text)."""
        for entry in reversed(frappe.local.message_log[since:]):
            if isinstance(entry, str):
                entry = frappe.parse_json(entry)
            text = (entry or {}).get("message")
            if text:
                return str(text)
        return ""

    def _cleanup_board_memberships(self, member: str, reassignment_reason: str) -> bool:
        """End all board memberships for a member.

        Args:
            member: Member ID
            reassignment_reason: Reason text for audit trail

        Returns:
            True if any cleanup was performed
        """
        cleanup_performed = False

        # Get volunteer linked to member
        volunteer_name = frappe.db.get_value("Volunteer", {"member": member}, "name")
        if not volunteer_name:
            return False

        board_memberships = frappe.get_all(
            "Chapter Board Member",
            filters={"volunteer": volunteer_name, "is_active": 1},
            fields=["name", "parent"],
        )

        # Each seat is ended through its parent Chapter, one save per chapter: a standalone
        # save of the child row never runs Chapter.validate(), so the volunteer's assignment
        # history stayed Active (#738). Same route as termination's end_board_positions_safe.
        rows_by_chapter: Dict[str, list] = {}
        for board_membership in board_memberships:
            rows_by_chapter.setdefault(board_membership.parent, []).append(board_membership.name)

        for chapter_name, row_names in rows_by_chapter.items():
            # A save that fails after the row write must not leave a half-ended seat (#832).
            # The failure is re-raised and assign_with_cleanup rolls the whole move back, so
            # this savepoint serves direct callers of this method.
            savepoint = f"end_board_{frappe.generate_hash(length=10)}"
            frappe.db.savepoint(savepoint)
            logged_before = len(frappe.local.message_log)
            try:
                chapter_doc = frappe.get_doc("Chapter", chapter_name)
                for row in chapter_doc.board_members:
                    if row.name in row_names:
                        row.is_active = 0
                        row.to_date = today()
                        row.notes = (row.notes or "") + f"\nEnded due to member {reassignment_reason}"
                with board_seat_service_scope():
                    chapter_doc.save()
                release_savepoint_if_present(savepoint)
                cleanup_performed = True

                self.logger.info(f"Ended board memberships {row_names} of {chapter_name} for member {member}")

            except NON_RESUMABLE_DB_ERRORS:
                # A deadlock or lock timeout has already destroyed the savepoint.
                raise
            except Exception as e:
                # A seat the Chapter save cannot end must refuse the move, not be skipped: the
                # old standalone row save could not fail on Chapter validation, so skipping
                # here would report success with the seat still active (#738). A failed
                # WITHDRAWAL (#1953) takes the same route. assign_with_cleanup rolls back and
                # returns the failure. frappe.throw() queues the raw reason too; the caller
                # must see one message, so the queue is trimmed as _remove_from_old_chapter does.
                rollback_to_savepoint(savepoint)
                reason = str(e) or self._last_logged_message(logged_before) or type(e).__name__
                del frappe.local.message_log[logged_before:]
                frappe.throw(
                    _("Board seat(s) of {0} in {1} could not be ended, so the move was not made: {2}").format(
                        member, chapter_name, reason
                    )
                )

        return cleanup_performed

    # ========================================================================
    # MEMBER UPDATE HELPER METHODS (Private)
    # ========================================================================

    def _update_member_tracking_fields(self, member: str, chapter: str, note: Optional[str] = None):
        """Update member tracking fields after assignment.

        Args:
            member: Member ID
            chapter: Chapter assigned to
            note: Optional assignment note
        """
        from verenigingen.utils.secure_operations import secure_document_operation

        member_doc = frappe.get_doc("Member", member)
        member_doc.chapter_change_reason = note or f"Assigned to {chapter}"
        member_doc.chapter_assigned_by = frappe.session.user

        # Force update chapter display
        member_doc._chapter_assignment_in_progress = True
        member_doc.update_current_chapter_display()

        # Use secure operation for save
        member_update_result = secure_document_operation(
            operation="save",
            doc=member_doc,
            justification=f"Update member {member} chapter display after assignment to {chapter}",
            required_permissions=["Member:write"],
        )

        if not member_update_result.success:
            error_msg = "; ".join(member_update_result.errors)
            self.logger.error(f"Failed to update member chapter display: {error_msg}")
            frappe.throw(_("Failed to update member chapter display: {0}").format(error_msg))

    def _create_assignment_comment(self, member: str, chapter: str, note: str):
        """Create audit comment for chapter assignment.

        Args:
            member: Member ID
            chapter: Chapter assigned to
            note: Assignment note
        """
        from verenigingen.utils.secure_operations import secure_document_operation

        comment_doc = frappe.get_doc(
            {
                "doctype": "Comment",
                "comment_type": "Info",
                "reference_doctype": "Member",
                "reference_name": member,
                # escape_html: the note is typed by staff and this insert is elevated, so a mention span
                # in it would otherwise survive sanitising and notify the mentioned user (#2492 review).
                "content": _("Changed chapter to {0}. Note: {1}").format(
                    frappe.utils.escape_html(chapter), frappe.utils.escape_html(note)
                ),
            }
        )

        # WHY system_operation: audit sink on a Member whose chapter move the caller was just authorised
        # to make. A staff actor without Comment:create was either dropped or recorded as the shared
        # system user, not the actor (#2572, ruling #2218). Only this insert skips the DocPerm check;
        # the Comment stays owned by the acting user and Comment permissions are unchanged.
        note_result = secure_document_operation(
            operation="insert",
            doc=comment_doc,
            justification=f"Add chapter change note for member {member}",
            system_operation=True,
        )

        if not note_result.success:
            error_msg = "; ".join(note_result.errors)
            self.logger.error(f"Failed to create chapter change note: {error_msg}")
            # Don't fail main operation for note creation failure


def get_chapter_assignment_service() -> ChapterAssignmentService:
    """Get singleton instance of ChapterAssignmentService."""
    return ChapterAssignmentService()
