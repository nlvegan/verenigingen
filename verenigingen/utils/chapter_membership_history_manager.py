# Chapter Membership History Manager - Centralized chapter membership tracking
from typing import Dict

import frappe
from frappe.utils import now

from verenigingen.utils.base_history_manager import BaseHistoryManager
from verenigingen.utils.history_manager_utils import (
    check_duplicate_entry,
    ensure_doc_exists,
    find_entry_by_criteria,
    get_request_cache,
    log_history_error,
    make_cache_key,
)


class ChapterMembershipHistoryManager(BaseHistoryManager):
    """
    Centralized manager for chapter membership history tracking.

    Handles chapter membership history for both regular members and board members
    in a consistent way, similar to volunteer assignment history.
    """

    PARENT_DOCTYPE = "Member"
    CHILD_TABLE = "chapter_membership_history"
    PERMISSION = "Member:write"
    RECURSION_FLAG = "_updating_chapter_membership_history"
    CHILD_TABLE_ONLY = True  # all five callbacks use only member.chapter_membership_history
    CACHE_NAME = "chapter_history_cache"

    @staticmethod
    def add_membership_history(
        member_id: str,
        chapter_name: str,
        assignment_type: str,
        start_date: str,
        reason: str = None,
        status: str = "Active",
        end_date: str = None,
        distinguish_by_reason: bool = False,
    ) -> bool:
        """
        Add membership to member history when starting a chapter relationship

        Args:
            member_id: Member ID
            chapter_name: Chapter name
            assignment_type: Type of assignment ("Member" or "Board Member")
            start_date: Start date of membership
            reason: Reason for assignment (optional)
            status: Status of the membership ("Active", "Pending", etc.)
            end_date: Close the entry on creation (e.g. a rejected join request, #2500)
            distinguish_by_reason: Treat the reason as part of the dedupe identity, for callers whose
                reason names the originating record (a rejection row per request, #2500). Off by
                default so every other writer keeps the (chapter, type, status, start_date) dedupe.

        Returns:
            bool: Success status
        """
        # Request-level cache stays OUTSIDE _with_doc — no behavioural change
        cache = get_request_cache(ChapterMembershipHistoryManager.CACHE_NAME)
        key_parts = [member_id, chapter_name, assignment_type, status, start_date]
        if distinguish_by_reason:
            key_parts.append(reason)
        history_key = make_cache_key(*key_parts)
        # A hit is only honoured while the row it remembers still exists: a rollback (a savepoint
        # in a request, the test rollback in a test process) removes the row but not this set (#4293).
        if history_key in cache:
            row_filters = {
                "parent": member_id,
                "parenttype": ChapterMembershipHistoryManager.PARENT_DOCTYPE,
                "chapter_name": chapter_name,
                "assignment_type": assignment_type,
                "status": status,
                "start_date": start_date,
            }
            if distinguish_by_reason:
                row_filters["reason"] = reason
            if frappe.db.exists("Chapter Membership History", row_filters):
                frappe.logger().debug(
                    f"Skipping duplicate membership history within same request: {member_id} at {chapter_name}"
                )
                return True
            cache.discard(history_key)

        def _callback(member):
            # Check for existing duplicate in database
            match_fields = {
                "chapter_name": chapter_name,
                "assignment_type": assignment_type,
                "status": status,
                "start_date": start_date,
            }
            if distinguish_by_reason:
                match_fields["reason"] = reason
            existing = check_duplicate_entry(member.chapter_membership_history, match_fields)
            if existing:
                frappe.logger().debug(
                    f"Skipping duplicate membership history for member {member_id} at {chapter_name}"
                )
                return True  # skip save

            # Check if we're trying to add "Active" when "Pending" exists
            if status == "Active":
                pending_match = {
                    "chapter_name": chapter_name,
                    "assignment_type": assignment_type,
                    "status": "Pending",
                }
                if check_duplicate_entry(member.chapter_membership_history, pending_match):
                    frappe.logger().warning(
                        f"Attempted to add Active membership when Pending exists for member {member_id} in {chapter_name}. "
                        "Use update_membership_status() instead."
                    )
                    return False

            # Add new membership
            member.append(
                ChapterMembershipHistoryManager.CHILD_TABLE,
                {
                    "chapter_name": chapter_name,
                    "assignment_type": assignment_type,
                    "start_date": start_date,
                    "end_date": end_date,
                    "status": status,
                    "reason": reason or f"Assigned to {chapter_name} as {assignment_type}",
                },
            )

            frappe.logger().info(
                f"Added membership history for member {member_id}: {assignment_type} at {chapter_name} with status {status}"
            )
            return None  # save needed

        success = ChapterMembershipHistoryManager._with_doc(
            member_id,
            f"add chapter membership history: {assignment_type} at {chapter_name}",
            _callback,
            error_title="Chapter Membership History Add Failed",
        )

        # Only cache after save succeeds to avoid stale cache on save failure
        if success:
            cache.add(history_key)

        return success

    @staticmethod
    def end_chapter_membership(
        member_id: str,
        chapter_name: str,
        assignment_type: str,
        start_date: str,
        end_date: str,
        reason: str = None,
    ) -> bool:
        """
        End member chapter membership history when ending a relationship normally.

        Handles both Active and Pending memberships - both should be ended when
        a member leaves or is disabled.

        Args:
            member_id: Member ID
            chapter_name: Chapter name
            assignment_type: Type of assignment ("Member" or "Board Member")
            start_date: Start date of original membership
            end_date: End date of membership
            reason: Reason for ending (optional)

        Returns:
            bool: Success status
        """

        def _callback(member):
            # Look for matching membership (Active or Pending)
            criteria = {
                "chapter_name": chapter_name,
                "assignment_type": assignment_type,
                "start_date": start_date,
            }
            target = find_entry_by_criteria(
                member.chapter_membership_history, criteria, status_values=["Active", "Pending"]
            )

            if target:
                original_status = target.status
                target.end_date = end_date
                target.status = "Quit"
                if reason:
                    target.reason = reason
                frappe.logger().info(
                    f"Updated membership history for member {member_id}: {assignment_type} at {chapter_name} "
                    f"(was {original_status})"
                )
                return None  # save needed

            # Fallback: look for any Active/Pending membership at this chapter
            fallback_criteria = {"chapter_name": chapter_name, "assignment_type": assignment_type}
            fallback = find_entry_by_criteria(
                member.chapter_membership_history,
                fallback_criteria,
                status_values=["Active", "Pending"],
            )

            if fallback:
                original_status = fallback.status
                fallback.end_date = end_date
                fallback.status = "Quit"
                if reason:
                    fallback.reason = reason
                frappe.logger().info(
                    f"Updated fallback membership history for member {member_id}: {assignment_type} at {chapter_name} "
                    f"(was {original_status})"
                )
                return None  # save needed

            # Check if already terminated (idempotency)
            terminated = find_entry_by_criteria(
                member.chapter_membership_history,
                fallback_criteria,
                status_values=["Quit", "Completed"],
            )
            if terminated:
                frappe.logger().info(
                    f"Membership already ended for member {member_id}: {assignment_type} at {chapter_name} "
                    f"(status={terminated.status})"
                )
                return True  # skip save

            # Create new completed entry (reconstruct missing history)
            member.append(
                ChapterMembershipHistoryManager.CHILD_TABLE,
                {
                    "chapter_name": chapter_name,
                    "assignment_type": assignment_type,
                    "start_date": start_date,
                    "end_date": end_date,
                    "status": "Completed",
                    "reason": reason or f"Left {chapter_name} as {assignment_type}",
                },
            )
            frappe.logger().info(
                f"Created new completed membership history for member {member_id}: {assignment_type} at {chapter_name}"
            )
            return None  # save needed

        return ChapterMembershipHistoryManager._with_doc(
            member_id,
            f"end chapter membership: {assignment_type} at {chapter_name}",
            _callback,
            error_title="Chapter Membership End Failed",
        )

    @staticmethod
    def get_chapters_at_date(member_id: str, reference_date, closed_on=None) -> list:
        """Chapters the member belonged to (as a member, not a board seat) on `reference_date`.

        Reads Member.chapter_membership_history, which keeps a membership after it ends (a
        termination closes the entry as Quit with end_date = the leave date; the Chapter Member
        row is disabled and stops saying where the member was). Pending applicants (not yet
        members) and Inactive entries (rejected requests, #2500) are not memberships. An entry
        covers the day it ends on, so a termination dated D belongs to the chapter it closed on D.

        `closed_on` additionally counts a Quit entry that ended on that day whatever its start_date:
        the termination backup (terminate_chapter_membership) closes an entry with the request's
        termination_date, which may precede the execution day and even the entry's own start_date.
        """
        from frappe.utils import getdate

        day = getdate(reference_date)
        rows = frappe.get_all(
            "Chapter Membership History",
            filters={
                "parent": member_id,
                "parenttype": "Member",
                "assignment_type": "Member",
                "status": ["in", ["Active", "Quit", "Completed"]],
            },
            fields=["chapter_name", "status", "start_date", "end_date"],
            order_by="start_date asc, idx asc",
        )
        chapters = []
        for row in rows:
            starts = row.start_date and getdate(row.start_date) > day
            ended = row.end_date and getdate(row.end_date) < day
            closed_then = (
                closed_on
                and row.status == "Quit"
                and row.end_date
                and getdate(row.end_date) == getdate(closed_on)
            )
            if (closed_then or (not starts and not ended)) and row.chapter_name not in chapters:
                chapters.append(row.chapter_name)
        return chapters

    @staticmethod
    def get_active_memberships(member_id: str, assignment_type: str = None, chapter_name: str = None) -> list:
        """
        Get active chapter memberships for a member

        Args:
            member_id: Member ID
            assignment_type: Filter by assignment type (optional)
            chapter_name: Filter by chapter name (optional)

        Returns:
            list: List of active memberships
        """
        try:
            if not ensure_doc_exists("Member", member_id, "get active memberships"):
                return []

            member = frappe.get_doc("Member", member_id)
            active_memberships = []

            for membership in member.chapter_membership_history or []:
                if membership.status == "Active":
                    if assignment_type and membership.assignment_type != assignment_type:
                        continue
                    if chapter_name and membership.chapter_name != chapter_name:
                        continue
                    active_memberships.append(membership)

            return active_memberships

        except Exception as e:
            log_history_error(
                title="Chapter Membership Query Error",
                message=f"Error getting active memberships for member {member_id}: {str(e)}",
            )
            return []

    @staticmethod
    def cancel_chapter_membership(
        member_id: str, chapter_name: str, assignment_type: str, start_date: str
    ) -> bool:
        """
        Cancel membership history entry (for cases where membership is cancelled before completion)

        Args:
            member_id: Member ID
            chapter_name: Chapter name
            assignment_type: Type of assignment
            start_date: Start date of original membership

        Returns:
            bool: Success status
        """

        def _callback(member):
            # Find the specific membership to remove
            criteria = {
                "chapter_name": chapter_name,
                "assignment_type": assignment_type,
                "start_date": start_date,
            }
            membership_to_remove = find_entry_by_criteria(
                member.chapter_membership_history, criteria, status_values=["Active"]
            )

            if membership_to_remove:
                member.chapter_membership_history.remove(membership_to_remove)
                frappe.logger().info(
                    f"Removed membership history for member {member_id}: {assignment_type} at {chapter_name}"
                )
                return None  # save needed

            frappe.logger().warning(
                f"Membership to remove not found for member {member_id}: {assignment_type} at {chapter_name}"
            )
            return False  # not found

        return ChapterMembershipHistoryManager._with_doc(
            member_id,
            f"cancel chapter membership: {assignment_type} at {chapter_name}",
            _callback,
            error_title="Chapter Membership Cancel Failed",
        )

    @staticmethod
    def terminate_chapter_membership(
        member_id: str, chapter_name: str, assignment_type: str, end_date: str, reason: str
    ) -> bool:
        """
        Terminate chapter membership (different from normal end - implies involuntary end)

        Handles both Active and Pending memberships - both should be terminated when
        a member is terminated.

        Args:
            member_id: Member ID
            chapter_name: Chapter name
            assignment_type: Type of assignment
            end_date: End date of membership
            reason: Reason for termination

        Returns:
            bool: Success status
        """

        def _callback(member):
            # Find membership to terminate (Active or Pending)
            criteria = {"chapter_name": chapter_name, "assignment_type": assignment_type}
            target = find_entry_by_criteria(
                member.chapter_membership_history, criteria, status_values=["Active", "Pending"]
            )

            if target:
                target.end_date = end_date
                target.status = "Quit"
                target.reason = reason
                frappe.logger().info(
                    f"Terminated membership history for member {member_id}: {assignment_type} at {chapter_name}"
                )
                return None  # save needed

            # Check if already terminated (idempotency)
            terminated = find_entry_by_criteria(
                member.chapter_membership_history, criteria, status_values=["Quit"]
            )
            if terminated:
                frappe.logger().info(
                    f"Membership already terminated for member {member_id}: {assignment_type} at {chapter_name}"
                )
                return True  # skip save

            frappe.logger().info(
                f"No active/pending membership found to terminate for member {member_id}: "
                f"{assignment_type} at {chapter_name}"
            )
            return False  # not found

        return ChapterMembershipHistoryManager._with_doc(
            member_id,
            f"terminate chapter membership: {assignment_type} at {chapter_name}",
            _callback,
            error_title="Chapter Membership Terminate Failed",
        )

    @staticmethod
    def get_membership_history_summary(member_id: str) -> Dict:
        """
        Get summary of member's chapter membership history

        Args:
            member_id: Member ID

        Returns:
            Dict: Summary information
        """
        try:
            if not ensure_doc_exists("Member", member_id, "get membership history summary"):
                return {
                    "total_memberships": 0,
                    "active_memberships": 0,
                    "completed_memberships": 0,
                    "terminated_memberships": 0,
                    "chapters_associated": [],
                    "error": "Member does not exist",
                }

            member = frappe.get_doc("Member", member_id)

            # Safe handling of chapter membership history
            membership_history = getattr(member, "chapter_membership_history", None)
            if not membership_history or not isinstance(membership_history, list):
                membership_history = []

            total_memberships = len(membership_history)
            active_memberships = len(
                [m for m in membership_history if hasattr(m, "status") and m.status == "Active"]
            )
            completed_memberships = len(
                [m for m in membership_history if hasattr(m, "status") and m.status == "Completed"]
            )
            terminated_memberships = len(
                [m for m in membership_history if hasattr(m, "status") and m.status == "Quit"]
            )

            # Get unique chapters the member has been associated with
            chapters = list(
                {m.chapter_name for m in membership_history if hasattr(m, "chapter_name") and m.chapter_name}
            )

            return {
                "total_memberships": total_memberships,
                "active_memberships": active_memberships,
                "completed_memberships": completed_memberships,
                "terminated_memberships": terminated_memberships,
                "chapters_associated": chapters,
                "last_updated": now(),
            }

        except Exception as e:
            log_history_error(
                title="Chapter Membership Summary Error",
                message=f"Error getting membership history summary for member {member_id}: {str(e)}",
            )
            return {
                "total_memberships": 0,
                "active_memberships": 0,
                "completed_memberships": 0,
                "terminated_memberships": 0,
                "chapters_associated": [],
                "error": str(e),
            }

    @staticmethod
    def update_membership_status(
        member_id: str, chapter_name: str, assignment_type: str, new_status: str, reason: str = None
    ) -> bool:
        """
        Update the status of an existing membership history entry

        Args:
            member_id: Member ID
            chapter_name: Chapter name
            assignment_type: Type of assignment ("Member" or "Board Member")
            new_status: New status ("Active", "Pending", "Completed", etc.)
            reason: Reason for status change (optional)

        Returns:
            bool: Success status
        """

        def _callback(member):
            # Look for existing pending membership to update
            criteria = {"chapter_name": chapter_name, "assignment_type": assignment_type}
            target = find_entry_by_criteria(
                member.chapter_membership_history, criteria, status_values=["Pending"]
            )

            if target:
                target.status = new_status
                if reason:
                    target.reason = reason
                frappe.logger().info(
                    f"Updated membership status for member {member_id}: {assignment_type} at {chapter_name} "
                    f"from Pending to {new_status}"
                )
                return None  # save needed

            # Check if there's already an entry with the desired status
            existing = find_entry_by_criteria(
                member.chapter_membership_history, criteria, status_values=[new_status]
            )
            if existing:
                frappe.logger().info(
                    f"Membership already has status {new_status} for member {member_id} in {chapter_name} - no update needed"
                )
                return True  # skip save

            frappe.logger().warning(
                f"No pending membership found to update for member {member_id} in {chapter_name} "
                f"(assignment_type={assignment_type}). Available entries: "
                f"{[(m.chapter_name, m.assignment_type, m.status) for m in member.chapter_membership_history or []]}"
            )
            return False  # not found

        return ChapterMembershipHistoryManager._with_doc(
            member_id,
            f"update membership status: {assignment_type} at {chapter_name} to {new_status}",
            _callback,
            error_title="Chapter Membership Status Update Failed",
        )
