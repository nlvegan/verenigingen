# verenigingen/verenigingen/doctype/chapter/managers/member_manager.py

import json
import time
from typing import Dict, List

import frappe
from frappe import _
from frappe.utils import now, today

from verenigingen.utils.chapter_membership_history_manager import ChapterMembershipHistoryManager
from verenigingen.utils.secure_operations import secure_document_operation
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config

from .base_manager import BaseManager


class MemberManager(BaseManager):
    """Manager for chapter member operations"""

    def __init__(self, chapter_doc):
        super().__init__(chapter_doc)
        self.member_cache = {}

    def add_member(
        self,
        member_id: str,
        introduction: str = None,
        website_url: str = None,
        enabled: bool = True,
        notify: bool = True,
        join_date: str = None,
    ) -> Dict:
        """
        Add a member to this chapter

        Args:
            member_id: Member ID
            introduction: Member introduction text
            website_url: Member website URL
            enabled: Whether member is enabled
            notify: Whether to send notification
            join_date: Chapter join date (defaults to today if not provided)

        Returns:
            Dict with operation result
        """
        self.validate_chapter_doc()

        if not member_id:
            frappe.throw(_("Member ID is required"))

        try:
            # Check if member exists
            if not frappe.db.exists("Member", member_id):
                frappe.throw(_("Member {0} does not exist").format(member_id))

            # Check if member already exists in chapter
            existing_member = self._find_chapter_member(member_id)
            if existing_member:
                if not existing_member.enabled and enabled:
                    # Re-enable disabled member. Derive `enabled`/`status` from the
                    # member's CURRENT status, exactly as the new-row branch below
                    # does (#1547) -- otherwise a member terminated after their
                    # first add stays `status='Inactive'` forever: re-adding them
                    # only ever restored `enabled`, leaving `enabled=1,
                    # status='Inactive'`, a combination invisible to the board on
                    # every list and doc-level channel.
                    #
                    # EXCEPT a row whose status is currently 'Pending' AND whose
                    # member is STILL mid-application (member_doc.status is
                    # 'Pending' or 'Active'): that is an application-time
                    # placeholder (real submission always writes it enabled=1 --
                    # see create_pending_chapter_membership -- so reaching HERE
                    # with enabled=0 means an application in progress is being
                    # re-touched, e.g. via remove_member(permanent=False) disabling
                    # a Pending row that is then re-added. (Approval no longer
                    # reaches this with a Pending member: since #1797 it assigns the
                    # chapter after the status flip. The guard is still live; do not
                    # delete it as dead.) Deriving from member_doc.status there
                    # reads the PRE-approval status and stamps 'Inactive' over
                    # 'Pending', stranding the row before
                    # _activate_pending_chapter_memberships ever runs to flip it to
                    # Active once approval completes (#1547 follow-up regression).
                    # Leave 'Pending' rows for that dedicated step to resolve --
                    # UNLESS the member has since moved to some other status
                    # (Suspended, Quit, ...), in which case this is not really
                    # "mid-approval" any more and must derive normally, or a
                    # Suspended member with a stale Pending row would be silently
                    # restored to enabled=1 (found in review; #1547's own
                    # opposite-harm guarantee must hold for Pending rows too).
                    member_doc = frappe.get_doc("Member", member_id)
                    if existing_member.status == "Pending" and member_doc.status in ("Pending", "Active"):
                        existing_member.enabled = 1
                    else:
                        existing_member.enabled, existing_member.status = self._derive_membership_status(
                            member_doc, enabled
                        )
                    existing_member.leave_reason = None

                    # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
                    save_result = secure_document_operation(
                        operation="save",
                        doc=self.chapter_doc,
                        justification=f"Re-enable member {member_id} in chapter {self.chapter_name}",
                        required_permissions=["Chapter:write"],
                    )

                    if not save_result.success:
                        frappe.throw(_("Unable to re-enable member. Please check permissions."))

                    # Report what the branch above actually derived, not that it
                    # merely ran (#1564). A Suspended/Quit/Deceased member's row
                    # comes out of _derive_membership_status still enabled=0 --
                    # that is not a re-enable, and claiming "success" here left
                    # the member exactly as invisible to the board as before the
                    # call while every caller (bulk_add_members, the
                    # assign_member_to_chapter whitelisted API, its JS report
                    # button) treated it as one.
                    if not existing_member.enabled:
                        return {
                            "success": False,
                            "message": _(
                                "Member {0} was not re-enabled: their current status ({1}) keeps them"
                                " disabled in this chapter"
                            ).format(self._get_member_name(member_id), member_doc.status),
                            "action": "not_reenabled",
                        }

                    self.create_comment(
                        "Info", _("Re-enabled member {0}").format(self._get_member_name(member_id))
                    )

                    return {
                        "success": True,
                        "message": _("Member re-enabled successfully"),
                        "action": "re-enabled",
                    }
                else:
                    return {
                        "success": False,
                        "message": _("Member is already in this chapter"),
                        "action": "already_exists",
                    }

            # Get member details
            member_doc = frappe.get_doc("Member", member_id)

            # Validate member data
            self._validate_member_data(member_doc, introduction, website_url)

            # Determine enabled and status based on member's actual status
            # Members who are Terminated, Deceased, or Suspended should be disabled in chapter
            chapter_enabled, chapter_status = self._derive_membership_status(member_doc, enabled)

            # Add to members table
            new_member = self.chapter_doc.append(
                "members",
                {
                    "member": member_id,
                    "enabled": chapter_enabled,
                    "status": chapter_status,
                    "chapter_join_date": join_date or today(),  # Use provided date or default to today
                },
            )

            # Note: Primary chapter concept is handled through Chapter Member ordering
            # The first (most recent) chapter membership is considered primary

            # Clean up stale member references before saving
            # This prevents FK validation errors when members from previous imports were deleted
            self._remove_stale_member_links()

            # Save chapter - let Frappe's connection pool handle connection issues
            # Retry logic for timestamp mismatches and transient errors (broken pipe, connection resets)
            max_retries = 3
            for attempt in range(max_retries):
                try:
                    self.chapter_doc.save()
                    break  # Success
                except frappe.TimestampMismatchError:
                    if attempt < max_retries - 1:
                        # Reload and retry once for concurrency conflicts
                        frappe.logger().warning(
                            f"Timestamp mismatch adding member {member_id} to chapter {self.chapter_name}, "
                            f"retrying... (attempt {attempt + 1}/{max_retries})"
                        )
                        self.chapter_doc.reload()
                        # Re-add the member to the reloaded document if not exists
                        if not any(m.member == member_id for m in self.chapter_doc.members):
                            self.chapter_doc.append(
                                "members",
                                {
                                    "member": member_id,
                                    "enabled": chapter_enabled,
                                    "status": chapter_status,
                                    "chapter_join_date": join_date or today(),
                                },
                            )
                    else:
                        # Max retries exceeded
                        frappe.throw(
                            _("Unable to add member due to concurrent modifications. Please try again.")
                        )
                except Exception as e:
                    # Handle transient errors (broken pipe, connection resets, etc.)
                    error_str = str(e).lower()
                    is_transient = any(
                        indicator in error_str
                        for indicator in ["broken pipe", "errno 32", "connection reset", "connection refused"]
                    )

                    if is_transient and attempt < max_retries - 1:
                        # Log and retry for transient errors
                        wait_time = (2**attempt) * 0.1  # Exponential backoff: 0.1s, 0.2s, 0.4s
                        frappe.logger().warning(
                            f"Transient error adding member {member_id} to chapter {self.chapter_name}: {str(e)}, "
                            f"retrying in {wait_time}s... (attempt {attempt + 1}/{max_retries})"
                        )
                        time.sleep(wait_time)
                        # Reload chapter doc to get fresh state
                        self.chapter_doc.reload()
                        # Re-add the member to the reloaded document if not exists
                        if not any(m.member == member_id for m in self.chapter_doc.members):
                            self.chapter_doc.append(
                                "members",
                                {
                                    "member": member_id,
                                    "enabled": chapter_enabled,
                                    "status": chapter_status,
                                    "chapter_join_date": join_date or today(),
                                },
                            )
                    else:
                        # Non-transient error or max retries exceeded - re-raise
                        raise

            # Add membership history tracking
            ChapterMembershipHistoryManager.add_membership_history(
                member_id=member_id,
                chapter_name=self.chapter_name,
                assignment_type="Member",
                start_date=join_date or today(),  # Use the same date as chapter_join_date
                reason=f"Added to {self.chapter_name} chapter",
            )

            # Create audit comment - don't fail member addition if this fails
            try:
                self.create_comment("Info", _("Added member {0} to chapter").format(member_doc.full_name))
            except NON_RESUMABLE_DB_ERRORS:
                # Best-effort only for ordinary errors: a 1213/1205 means the roster write above
                # is lost or half-applied, and reporting success would hide it (#2652).
                raise
            except Exception as e:
                # Log but don't fail - broken pipe errors during bulk imports shouldn't prevent member addition
                frappe.logger().warning(f"Failed to create audit comment for member {member_id}: {str(e)}")

            # Send notification - don't fail member addition if this fails. Only when the
            # member actually joined: a disabled row (non-Active member) is hidden from the
            # roster, so "welcome to the chapter" would be false (#1842, as #1798 for the board).
            if notify and chapter_enabled:
                try:
                    self.chapter_doc.communication_manager.notify_member_added(member_id)
                except NON_RESUMABLE_DB_ERRORS:
                    raise  # #3263: a lock error is not a failed email
                except Exception as e:
                    # Log but don't fail - notification failures shouldn't prevent member addition
                    frappe.logger().warning(f"Failed to send notification for member {member_id}: {str(e)}")

            # The board is told of the join by Chapter.on_update -> notify_board_of_joins,
            # which sees every writer of an enabled row (#1843); nothing to send here, or
            # an Active member's add would mail the board twice.

            self.log_action(
                "Member added", {"member": member_id, "member_name": member_doc.full_name, "enabled": enabled}
            )

            # Report what was actually written, not that the branch ran (#1582, same
            # contract as the re-enable branch above). The row exists, but when the
            # caller asked for an enabled member and the derived row is disabled the
            # member is as invisible to the board as before the call, so every
            # consumer (assign_member_to_chapter's tracking-field update and its
            # "has been assigned" toast, bulk_add_members' count) must not read it as
            # a success. A caller who asked for enabled=False got what they asked for.
            if enabled and not chapter_enabled:
                return {
                    "success": False,
                    "message": self._added_disabled_message(member_doc),
                    "member": new_member,
                    "action": "added_disabled",
                }

            return {
                "success": True,
                "message": _("Member added successfully"),
                "member": new_member,
                "action": "added",
            }

        except Exception as e:
            self.log_action("Failed to add member", {"member": member_id, "error": str(e)}, "error")
            raise

    def request_to_join(
        self,
        member_id: str,
        introduction: str = None,
        website_url: str = None,
        notify: bool = True,
        acting_as_member: bool = False,
    ) -> Dict:
        """
        Request to join this chapter (creates pending membership)

        Args:
            member_id: Member ID
            introduction: Member introduction text
            website_url: Member website URL
            notify: Whether to send notification
            acting_as_member: The caller was already proved to BE `member_id` (Member.user);
                a rejoin writes the member's own existing row and needs no Chapter:write
                (#2165, #2210), as the first-time request already does not.

        Returns:
            Dict with operation result
        """
        self.validate_chapter_doc()

        if not member_id:
            frappe.throw(_("Member ID is required"))

        try:
            # Check if member exists
            if not frappe.db.exists("Member", member_id):
                frappe.throw(_("Member {0} does not exist").format(member_id))

            # #2021: only Active members may request a chapter (as Chapter Join Request.validate
            # already requires), so no Pending row is ever written for anyone else. Placed before
            # the rejoin branch, which is a second writer of a Pending row. The message omits the
            # status on purpose (#1590).
            if frappe.db.get_value("Member", member_id, "status") != "Active":
                return {
                    "success": False,
                    "message": _("Only active members can request to join a chapter"),
                    "action": "not_active",
                }

            # Check if member already exists in chapter
            existing_member = self._find_chapter_member(member_id)
            if existing_member and existing_member.enabled:
                if existing_member.status == "Pending":
                    return {
                        "success": False,
                        "message": _("Your membership request is already pending approval"),
                        "action": "already_pending",
                    }
                elif existing_member.status == "Active":
                    return {
                        "success": False,
                        "message": _("You are already a member of this chapter"),
                        "action": "already_member",
                    }
            if existing_member:
                # #2210: the member's row is still there but they are not in the chapter: they left
                # (remove_member leaves status Active, enabled=0), were terminated and reinstated
                # (Inactive), or withdrew a request (Pending, enabled=0). A rejoin REACTIVATES that
                # row, never a second one (maintainer ruling 2026-11-11). The earlier period stays recorded
                # in Member.chapter_membership_history (its Quit entry, with the leave reason); the
                # row only carries the current period. The new period's history entry is written by
                # Chapter.handle_member_changes when the save flips enabled 0 -> 1.
                existing_member.status = "Pending"
                existing_member.enabled = 1
                existing_member.chapter_join_date = None
                existing_member.leave_reason = None

                save_result = secure_document_operation(
                    operation="save",
                    doc=self.chapter_doc,
                    justification=f"Reactivate membership request for {member_id} in chapter {self.chapter_name}",
                    required_permissions=["Chapter:write"],
                    system_operation=acting_as_member,
                )

                if not save_result.success:
                    frappe.throw(_("Unable to reactivate membership request. Please check permissions."))

                self.create_comment(
                    "Info",
                    _("Member {0} requested to rejoin chapter").format(self._get_member_name(member_id)),
                )

                if notify:
                    self._notify_board_of_join_request(member_id)

                return {
                    "success": True,
                    "message": _("Your request to rejoin has been submitted for approval"),
                    "action": "rejoin_requested",
                }

            # Get member details
            member_doc = frappe.get_doc("Member", member_id)

            # Add to members table with Pending status
            frappe.log_error(f"About to append member {member_id} to chapter {self.chapter_name}")

            # Verify member exists before appending
            if not frappe.db.exists("Member", member_id):
                frappe.throw(_("Member {0} does not exist in database").format(member_id))

            # Use direct database insert to bypass validation issues.
            # `creation`/`modified` are passed as parameters, not written with MariaDB's
            # NOW(): NOW() is the DATABASE SERVER's clock at SECOND precision, while
            # Frappe fills these datetime(6) columns from the SITE clock with microseconds
            # -- so NOW() produced a row that looked created hours earlier or later than it
            # was, depending on the two clocks' skew (#453).
            chapter_member_name = frappe.generate_hash(length=10)
            stamp = now()
            frappe.db.sql(
                """
                INSERT INTO `tabChapter Member`
                (name, parent, parenttype, parentfield, member, enabled, status, creation, modified, owner, modified_by)
                VALUES (%s, %s, 'Chapter', 'members', %s, 1, 'Pending', %s, %s, %s, %s)
            """,
                (
                    chapter_member_name,
                    self.chapter_name,
                    member_id,
                    stamp,
                    stamp,
                    frappe.session.user,
                    frappe.session.user,
                ),
            )
            frappe.db.commit()

            frappe.log_error(f"Inserted chapter member record directly: {chapter_member_name}")

            # Add membership history tracking
            ChapterMembershipHistoryManager.add_membership_history(
                member_id=member_id,
                chapter_name=self.chapter_name,
                assignment_type="Member",
                start_date=today(),
                reason=f"Requested to join {self.chapter_name} chapter",
                # WHY: add_membership_history accepts `status=`, not `new_status=`.
                # Passing the wrong kwarg raised a TypeError that was swallowed by
                # the surrounding try/except, silently breaking join requests.
                status="Pending",
            )

            # Create audit comment
            self.create_comment(
                "Info", _("Member {0} requested to join chapter").format(member_doc.full_name)
            )

            # Send notification to board members
            if notify:
                self._notify_board_of_join_request(member_id)

            return {
                "success": True,
                "message": _("Your request to join has been submitted for approval"),
                "action": "requested",
            }

        except Exception as e:
            frappe.log_error(f"Error in request_to_join: {str(e)}")
            return {"success": False, "message": str(e)}

    def _notify_board_of_join_request(self, member_id: str):
        """Notify chapter board members of a new join request"""
        try:
            member_doc = frappe.get_doc("Member", member_id)

            # Get board members. WHY: Chapter Board Member has no `member` field
            # (only `volunteer`/`email`/`is_active`), so the old `board_member.member`
            # read raised AttributeError -- swallowed below -- and the board was
            # never notified. Mirror communication_manager: use the row's own email
            # and skip inactive rows.
            board_members = []
            for board_member in self.chapter_doc.board_members:
                if not board_member.is_active:
                    continue
                if board_member.email:
                    board_members.append(board_member.email)

            if board_members:
                from verenigingen.services.communication.email_service import get_email_service

                context = {
                    "member": member_doc,
                    "member_name": member_doc.full_name,
                    "chapter": self.chapter_doc,
                    "chapter_name": self.chapter_name,
                    "request_type": _("Join Request"),
                    "base_url": frappe.utils.get_url(),
                }

                # WHY send_templated_email, not send_notification("chapter_assignment"): that
                # type is not in send_notification's map, so it returned fail() and the board
                # was never mailed (#2007). The result is checked: a failure must be logged.
                result = get_email_service().send_templated_email(
                    template_name="Chapter Assignment Notification",
                    recipients=board_members,
                    context=context,
                    reference_doctype="Chapter",
                    reference_name=self.chapter_name,
                    notification_key="chapter_join_request_submitted",
                    # Per applicant: the key's 60 minute per-recipient cooldown would otherwise
                    # swallow the board mail for every applicant after the first.
                    cooldown_scope=member_id,
                )
                if not result.success:
                    frappe.log_error(
                        title="Chapter join request board mail failed",
                        message=f"{self.chapter_name}: member {member_id}: {result.error_message}",
                    )
        except Exception as e:
            frappe.log_error(f"Error sending join request notification: {str(e)}")

    def approve_member_request(self, member_id: str, approved_by: str = None) -> Dict:
        """
        Approve a pending member request

        Args:
            member_id: Member ID to approve
            approved_by: User who approved the request

        Returns:
            Dict with operation result
        """
        self.validate_chapter_doc()

        try:
            # A Member that is not Active has no join request to approve (#1964): its Pending row is an
            # application (approved from the application, which materialises and activates it) or a request
            # that Chapter.join_chapter wrote without looking at the status. Answer exactly as for no
            # request at all, so the caller learns nothing about the Member's status or existence, and read
            # the status before the row so both cost the same queries.
            member_is_active = frappe.db.get_value("Member", member_id, "status") == "Active"

            # Find pending member request
            existing_member = self._find_chapter_member(member_id)
            if not existing_member or not member_is_active:
                return {"success": False, "message": _("No membership request found")}

            if existing_member.status != "Pending":
                return {"success": False, "message": _("Member request is not pending approval")}

            # Approve the member
            existing_member.status = "Active"
            existing_member.chapter_join_date = today()

            # handle_member_changes activates the history entry inside this save (#2499, it also adds an
            # Active one when none exists); hand it the approver so the reason names them.
            self.chapter_doc.flags.history_activation_reason = self._approval_reason(approved_by)
            self.chapter_doc.save()

            # Create audit comment
            member_doc = frappe.get_doc("Member", member_id)
            self.create_comment(
                "Info",
                _("Approved membership request for {0} by {1}").format(
                    member_doc.full_name, approved_by or frappe.session.user
                ),
            )

            # Notify member of approval
            self._notify_member_approved(member_id)

            return {"success": True, "message": _("Member request approved successfully")}

        except NON_RESUMABLE_DB_ERRORS:
            # 1213/1205: the request's writes are lost or half-applied; a failure dict would let the
            # caller carry on (#3263, ruling on #3263).
            raise
        except Exception as e:
            frappe.log_error(f"Error approving member request: {str(e)}")
            return {"success": False, "message": str(e)}

    @staticmethod
    def _approval_reason(approved_by: str = None) -> str:
        return f"Membership approved by {approved_by or frappe.session.user}"

    def _activate_history_entry(self, member_id: str, approved_by: str = None, reason: str = None):
        """Move the member's Pending history entry for this chapter to Active (#2430).

        request_to_join / a rejoin leave a Pending entry, and add_membership_history refuses to add an
        Active one beside it (returning False, which used to be ignored), so the entry stayed Pending for
        an Active member. Update the Pending entry; only when there is none (history never written) add an
        Active one. A failure of both is logged, not raised: the row is already Active and saved.
        """
        reason = reason or self._approval_reason(approved_by)
        if ChapterMembershipHistoryManager.update_membership_status(
            member_id=member_id,
            chapter_name=self.chapter_name,
            assignment_type="Member",
            new_status="Active",
            reason=reason,
        ):
            return
        added = ChapterMembershipHistoryManager.add_membership_history(
            member_id=member_id,
            chapter_name=self.chapter_name,
            assignment_type="Member",
            start_date=today(),
            reason=reason,
            status="Active",
        )
        if not added:
            frappe.log_error(
                title="Chapter join approval: history not activated",
                message=f"Approved {member_id} in {self.chapter_name} but no history entry became Active",
            )

    def reject_member_request(self, member_id: str, reason: str = None, rejected_by: str = None) -> Dict:
        """
        Reject a pending member request

        Args:
            member_id: Member ID to reject
            reason: Reason for rejection
            rejected_by: User who rejected the request

        Returns:
            Dict with operation result
        """
        self.validate_chapter_doc()

        try:
            # Find pending member request
            existing_member = self._find_chapter_member(member_id)
            if not existing_member:
                return {"success": False, "message": _("No membership request found")}

            if existing_member.status != "Pending":
                return {"success": False, "message": _("Member request is not pending approval")}

            # Remove the pending request
            for i, member in enumerate(self.chapter_doc.members):
                if member.member == member_id:
                    self.chapter_doc.members.pop(i)
                    break

            self.chapter_doc.save()

            # Update membership history
            ChapterMembershipHistoryManager.add_membership_history(
                member_id=member_id,
                chapter_name=self.chapter_name,
                assignment_type="Member",
                start_date=today(),
                # WHY: "Rejected" is not a valid status option for the Chapter
                # Membership History child table (Active/Pending/Completed/
                # Inactive/Quit), so the rejection is recorded as Inactive -- the
                # request was declined and the relationship did not start. It is
                # an audit record, so it is closed on the rejection date rather
                # than left open (#2500).
                end_date=today(),
                reason=f"Membership request rejected: {reason or 'No reason provided'}",
                status="Inactive",
            )

            # Create audit comment
            member_doc = frappe.get_doc("Member", member_id)
            self.create_comment(
                "Info",
                _("Rejected membership request for {0} by {1}. Reason: {2}").format(
                    member_doc.full_name, rejected_by or frappe.session.user, reason or "No reason provided"
                ),
            )

            # Notify member of rejection
            self._notify_member_rejected(member_id, reason)

            return {"success": True, "message": _("Member request rejected successfully")}

        except NON_RESUMABLE_DB_ERRORS:
            # 1213/1205: the request's writes are lost or half-applied; a failure dict would let the
            # caller carry on (#3263, ruling on #3263).
            raise
        except Exception as e:
            frappe.log_error(f"Error rejecting member request: {str(e)}")
            return {"success": False, "message": str(e)}

    def _notify_member_approved(self, member_id: str):
        """Notify member that their request was approved"""
        try:
            member_doc = frappe.get_doc("Member", member_id)
            if member_doc.email:
                # MIGRATED: Use unified EmailService for chapter membership approval
                from verenigingen.services.communication.email_service import get_email_service

                email_service = get_email_service()

                # Prepare context for chapter-specific approval template
                context = {
                    "member": member_doc,
                    "member_name": member_doc.full_name,
                    "chapter": self.chapter_doc,
                    "chapter_name": self.chapter_name,
                    "company": get_mollie_config().get_default_company(),
                }

                # Send using chapter-specific notification type
                email_service.send_notification(
                    notification_type="chapter_membership_approval",
                    recipients=[member_doc.email],
                    data=context,
                    reference_doctype="Chapter",
                    reference_name=self.chapter_name,
                )
        except Exception as e:
            frappe.log_error(f"Error sending approval notification: {str(e)}")

    def _notify_member_rejected(self, member_id: str, reason: str = None):
        """Notify member that their request was rejected"""
        try:
            member_doc = frappe.get_doc("Member", member_id)
            if member_doc.email:
                # MIGRATED: Use unified EmailService for chapter membership rejection
                from verenigingen.services.communication.email_service import get_email_service

                email_service = get_email_service()

                # Prepare context for chapter rejection template
                context = {
                    "member": member_doc,
                    "member_name": member_doc.full_name,
                    "chapter": self.chapter_doc,
                    "chapter_name": self.chapter_name,
                    "reason": reason,
                    "rejection_type": "chapter_membership",
                }

                # Send using member rejection notification
                email_service.send_notification(
                    notification_type="member_rejection",
                    recipients=[member_doc.email],
                    data=context,
                    reference_doctype="Chapter",
                    reference_name=self.chapter_name,
                )
        except Exception as e:
            frappe.log_error(f"Error sending rejection notification: {str(e)}")

    def remove_member(
        self,
        member_id: str,
        leave_reason: str = None,
        permanent: bool = False,
        notify: bool = True,
        acting_as_member: bool = False,
    ) -> Dict:
        """
        Remove or disable a member from this chapter

        Args:
            member_id: Member ID
            leave_reason: Reason for leaving
            permanent: Whether to remove completely or just disable
            notify: Whether to send notification
            acting_as_member: The caller was already proved to BE `member_id` (Member.user), so
                the Chapter save skips the permission check: a member's own leave needs no
                Chapter:write (#2166). Only this member's own row is touched.

        Returns:
            Dict with operation result
        """
        self.validate_chapter_doc()

        if not member_id:
            frappe.throw(_("Member ID is required"))

        try:
            # Find the member in the table
            member_row = self._find_chapter_member(member_id)
            if not member_row:
                return {
                    "success": False,
                    "message": _("Member is not in this chapter"),
                    "action": "not_found",
                }

            member_name = self._get_member_name(member_id)

            if permanent:
                # Remove completely
                self.chapter_doc.members.remove(member_row)
                action = "removed"
                message = _("Member removed permanently")
            else:
                # Disable with reason
                member_row.enabled = 0
                member_row.leave_reason = leave_reason or _("Left on {0}").format(today())
                action = "disabled"
                message = _("Member disabled")

            # Note: Primary chapter is determined by Chapter Member ordering
            # No need to clear a specific primary_chapter field

            # Save chapter
            # Security: acting_as_member is True only when the caller was already proved to be this member (#2166); see the docstring.
            self.chapter_doc.save(ignore_permissions=acting_as_member)

            # Update membership history tracking
            if permanent:
                # End the membership history for permanent removal
                ChapterMembershipHistoryManager.end_chapter_membership(
                    member_id=member_id,
                    chapter_name=self.chapter_name,
                    assignment_type="Member",
                    start_date=today(),  # We'll find the actual start date
                    end_date=today(),
                    reason=leave_reason or f"Permanently removed from {self.chapter_name}",
                )
            else:
                # Terminate the membership history for disabled member
                ChapterMembershipHistoryManager.terminate_chapter_membership(
                    member_id=member_id,
                    chapter_name=self.chapter_name,
                    assignment_type="Member",
                    end_date=today(),
                    reason=leave_reason or f"Disabled in {self.chapter_name}",
                )

            # Create audit comment - don't fail member removal if this fails
            try:
                self.create_comment(
                    "Info",
                    _("{0} member {1}").format(action.title(), member_name)
                    + (f". Reason: {leave_reason}" if leave_reason else ""),
                )
            except NON_RESUMABLE_DB_ERRORS:
                # 1213/1205 means the removal above is lost or half-applied; success would hide it (#3263)
                raise
            except Exception as e:
                # Log but don't fail - broken pipe errors during bulk operations shouldn't prevent removal
                frappe.logger().warning(
                    f"Failed to create audit comment for member removal {member_id}: {str(e)}"
                )

            # Send notification - don't fail member removal if this fails
            if notify:
                try:
                    self.chapter_doc.communication_manager.notify_member_removed(member_id, leave_reason)
                except NON_RESUMABLE_DB_ERRORS:
                    raise  # #3263: a lock error is not a failed email
                except Exception as e:
                    # Log but don't fail - notification failures shouldn't prevent removal
                    frappe.logger().warning(
                        f"Failed to send removal notification for member {member_id}: {str(e)}"
                    )

            # Notify the board of the member leaving (independent of member's own notification)
            try:
                self.chapter_doc.communication_manager.notify_board_of_member_left(member_id, leave_reason)
            except NON_RESUMABLE_DB_ERRORS:
                raise  # #3263: a lock error is not a failed email
            except Exception as e:
                frappe.logger().warning(
                    f"Failed to send board notification for member leave {member_id}: {str(e)}"
                )

            self.log_action(
                f"Member {action}",
                {
                    "member": member_id,
                    "member_name": member_name,
                    "reason": leave_reason,
                    "permanent": permanent,
                },
            )

            return {"success": True, "message": message, "action": action}

        except Exception as e:
            self.log_action("Failed to remove member", {"member": member_id, "error": str(e)}, "error")
            raise

    def update_member_info(
        self, member_id: str, introduction: str = None, website_url: str = None, enabled: bool = None
    ) -> Dict:
        """
        Update member information in the chapter

        Args:
            member_id: Member ID
            introduction: New introduction
            website_url: New website URL
            enabled: New enabled status

        Returns:
            Dict with operation result
        """
        self.validate_chapter_doc()

        try:
            member_row = self._find_chapter_member(member_id)
            if not member_row:
                frappe.throw(_("Member is not in this chapter"))

            # Track changes
            changes = []

            if enabled is not None and member_row.enabled != enabled:
                member_row.enabled = enabled
                if not enabled and not member_row.leave_reason:
                    member_row.leave_reason = _("Disabled on {0}").format(today())
                elif enabled:
                    member_row.leave_reason = None
                changes.append("enabled status")

            if not changes:
                return {"success": True, "message": _("No changes to update"), "action": "no_changes"}

            # Save chapter
            self.chapter_doc.save()

            # Create audit comment
            self.create_comment(
                "Info",
                _("Updated member {0}: {1}").format(self._get_member_name(member_id), ", ".join(changes)),
            )

            self.log_action("Member info updated", {"member": member_id, "changes": changes})

            return {
                "success": True,
                "message": _("Member information updated"),
                "changes": changes,
                "action": "updated",
            }

        except Exception as e:
            self.log_action("Failed to update member info", {"member": member_id, "error": str(e)}, "error")
            raise

    def bulk_add_members(self, member_data_list: List[Dict]) -> Dict:
        """
        Bulk add members to chapter

        Args:
            member_data_list: List of member data dicts

        Returns:
            Dict with operation results
        """
        self.validate_chapter_doc()

        if isinstance(member_data_list, str):
            member_data_list = json.loads(member_data_list)

        if not member_data_list:
            return {"success": False, "error": "No members specified"}

        processed_count = 0
        errors = []
        added_members = []

        try:
            for member_data in member_data_list:
                try:
                    member_id = member_data.get("member_id")
                    introduction = member_data.get("introduction", "")
                    website_url = member_data.get("website_url", "")

                    if not member_id:
                        errors.append("Missing member ID")
                        continue

                    result = self.add_member(
                        member_id=member_id,
                        introduction=introduction,
                        website_url=website_url,
                        notify=False,  # Don't send individual notifications
                    )

                    if result["success"]:
                        processed_count += 1
                        added_members.append(member_id)
                    else:
                        errors.append(f"Failed to add {member_id}: {result.get('message', 'Unknown error')}")

                except NON_RESUMABLE_DB_ERRORS:
                    raise
                except Exception as e:
                    errors.append(
                        f"Error processing member {member_data.get('member_id', 'unknown')}: {str(e)}"
                    )

            # Create summary comment
            self.create_comment(
                "Info",
                _("Bulk member addition: {0} members added").format(processed_count)
                + (f", {len(errors)} errors" if errors else ""),
            )

            self.log_action(
                "Bulk member addition",
                {
                    "processed": processed_count,
                    "errors": len(errors),
                    "total_requested": len(member_data_list),
                },
            )

            return {
                "success": True,
                "processed": processed_count,
                "errors": errors,
                "added_members": added_members,
            }

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as e:
            self.log_action(
                "Critical error in bulk member addition",
                {"error": str(e), "processed": processed_count},
                "error",
            )
            return {"success": False, "error": str(e), "processed": processed_count}

    def get_members(self, include_disabled: bool = False, with_details: bool = False) -> List[Dict]:
        """
        Get list of chapter members

        Args:
            include_disabled: Whether to include disabled members
            with_details: Whether to include detailed member information

        Returns:
            List of member dictionaries
        """
        self.validate_chapter_doc()

        members = []

        for member in self.chapter_doc.members or []:
            if include_disabled or member.enabled:
                member_data = {
                    "member_id": member.member,
                    "member_name": self._get_member_name(member.member),
                    "introduction": "",  # Field doesn't exist in doctype
                    "website_url": "",  # Field doesn't exist in doctype
                    "enabled": member.enabled,
                    "leave_reason": member.leave_reason,
                }

                if with_details:
                    try:
                        member_doc = frappe.get_doc("Member", member.member)
                        member_data.update(
                            {
                                "email": member_doc.email,
                                "status": member_doc.status,
                                "member_since": member_doc.member_since,
                            }
                        )
                    except Exception:
                        # Handle case where member might have been deleted
                        pass

                members.append(member_data)

        return members

    def get_member_statistics(self) -> Dict:
        """
        Get statistics about chapter members

        Returns:
            Dict with member statistics
        """
        self.validate_chapter_doc()

        members = self.chapter_doc.members or []
        enabled_members = [m for m in members if m.enabled]
        disabled_members = [m for m in members if not m.enabled]

        # Count members with additional info
        with_introduction = 0  # Field doesn't exist in doctype
        with_website = 0  # Field doesn't exist in doctype

        # Get primary vs secondary members
        # Primary members are determined by Chapter Member ordering (first entry is primary)
        primary_members = 0
        try:
            for member in enabled_members:
                # Check if this is the member's primary chapter (first/most recent)
                member_name = member.member
                member_chapters = frappe.get_all(
                    "Chapter Member",
                    filters={"member": member_name, "enabled": 1},
                    fields=["parent", "chapter_join_date"],
                )
                # Latest join date, the applied chapter on a tie (#2966).
                from verenigingen.services.chapter.chapter_utils import order_chapters_primary_first

                member_chapters = order_chapters_primary_first(member_name, member_chapters)
                if member_chapters and member_chapters[0].parent == self.chapter_name:
                    primary_members += 1
        except Exception:
            pass

        return {
            "total_members": len(members),
            "enabled_members": len(enabled_members),
            "disabled_members": len(disabled_members),
            "primary_members": primary_members,
            "secondary_members": len(enabled_members) - primary_members,
            "with_introduction": with_introduction,
            "with_website": with_website,
            "completion_rate": {
                "introduction": (with_introduction / len(enabled_members) * 100) if enabled_members else 0,
                "website": (with_website / len(enabled_members) * 100) if enabled_members else 0,
            },
        }

    def search_members(self, query: str, include_disabled: bool = False) -> List[Dict]:
        """
        Search chapter members by name or introduction

        Args:
            query: Search query
            include_disabled: Whether to include disabled members

        Returns:
            List of matching members
        """
        self.validate_chapter_doc()

        if not query:
            return self.get_members(include_disabled)

        query_lower = query.lower()
        matching_members = []

        for member in self.chapter_doc.members or []:
            if not include_disabled and not member.enabled:
                continue

            # Search in name and introduction
            if query_lower in (self._get_member_name(member.member) or "").lower():
                matching_members.append(
                    {
                        "member_id": member.member,
                        "member_name": self._get_member_name(member.member),
                        "introduction": "",  # Field doesn't exist in doctype
                        "website_url": "",  # Field doesn't exist in doctype
                        "enabled": member.enabled,
                    }
                )

        return matching_members

    def export_members(self, format: str = "csv", include_disabled: bool = False) -> str:
        """
        Export chapter members data

        Args:
            format: Export format ('csv' or 'json')
            include_disabled: Whether to include disabled members

        Returns:
            Exported data as string
        """
        self.validate_chapter_doc()

        members = self.get_members(include_disabled, with_details=True)

        if format.lower() == "json":
            return json.dumps(members, indent=2, default=str)

        elif format.lower() == "csv":
            if not members:
                return "No members to export"

            # CSV headers
            headers = [
                "Member ID",
                "Name",
                "Email",
                "Status",
                "Introduction",
                "Website",
                "Enabled",
                "Leave Reason",
            ]

            lines = [",".join(f'"{h}"' for h in headers)]

            for member in members:
                row = [
                    member.get("member_id", ""),
                    self._get_member_name(member.get("member", "")),
                    member.get("email", ""),
                    member.get("status", ""),
                    member.get("introduction", ""),
                    member.get("website_url", ""),
                    str(member.get("enabled", True)),
                    member.get("leave_reason", ""),
                ]
                # Fix unterminated string literal by properly escaping quotes
                escaped_values = []
                for val in row:
                    str_val = str(val)
                    escaped_val = str_val.replace('"', '""')
                    escaped_values.append(f'"{escaped_val}"')
                lines.append(",".join(escaped_values))

            return "\n".join(lines)

        else:
            frappe.throw(_("Unsupported export format: {0}").format(format))

    # Private helper methods

    def _remove_stale_member_links(self):
        """
        Remove chapter member entries that reference deleted members.

        When reusing chapters from previous imports, they may have member entries
        pointing to members that were deleted by cleanup. These stale references
        cause FK validation errors when trying to save the chapter.
        """
        if not hasattr(self.chapter_doc, "members") or not self.chapter_doc.members:
            return

        members_to_remove = []
        for idx, member_entry in enumerate(self.chapter_doc.members):
            # Check if the referenced member still exists
            if member_entry.member and not frappe.db.exists("Member", member_entry.member):
                frappe.logger().info(
                    f"Removing stale member reference {member_entry.member} from chapter {self.chapter_name}"
                )
                members_to_remove.append(idx)

        # Remove stale entries in reverse order to preserve indices
        for idx in reversed(members_to_remove):
            self.chapter_doc.members.pop(idx)

        if members_to_remove:
            frappe.logger().info(
                f"Removed {len(members_to_remove)} stale member reference(s) from chapter {self.chapter_name}"
            )

    @staticmethod
    def _derive_membership_status(member_doc, enabled: bool):
        """Derive the (enabled, status) pair a Chapter Member row should carry from
        the Member's CURRENT `status`, regardless of whether the row is being
        created or re-enabled (#1547). A member who is not Active in Frappe
        (Terminated/Quit/Deceased/Suspended/...) must not read `status='Active'`
        in the chapter, and must not read `enabled=1` either -- both channels
        agree, on every code path that writes them.

        Shared by BoardManager._add_to_chapter_members, which reaches the same
        re-enable shape when seating a board member as a chapter member.
        """
        is_active_member = member_doc.status == "Active"
        chapter_enabled = enabled if is_active_member else 0
        chapter_status = "Active" if is_active_member else "Inactive"
        return chapter_enabled, chapter_status

    def _find_chapter_member(self, member_id: str):
        """Find chapter member by ID"""
        for member in self.chapter_doc.members or []:
            if member.member == member_id:
                return member
        return None

    def _get_member_name(self, member_id: str) -> str:
        """Get member name, with caching"""
        if member_id not in self.member_cache:
            try:
                # One row, not the whole Member and its child tables (#1743). A missing
                # Member gives None here where get_doc raised, so it falls back the same way.
                row = frappe.db.get_value("Member", member_id, ["name", "full_name"], as_dict=True)
                self.member_cache[member_id] = row.full_name if row else member_id
            except Exception:
                self.member_cache[member_id] = member_id

        return self.member_cache[member_id]

    @staticmethod
    def _caller_may_read_member(member_doc) -> bool:
        """Whether the current user may see this Member's status (#1590). A chapter
        board approver can reach add_member without read access to the Member."""
        return bool(frappe.has_permission("Member", "read", doc=member_doc.name))

    def _added_disabled_message(self, member_doc) -> str:
        """The failure text for a new row that came out disabled. The member's status
        is named only to a caller who may read the Member, as #1591 does for
        not_reenabled; anyone else gets the same refusal without it."""
        if not self._caller_may_read_member(member_doc):
            return _("The member was added to this chapter, but disabled")
        return _(
            "Member {0} was added to this chapter disabled: their status ({1}) keeps them disabled"
        ).format(self._get_member_name(member_doc.name), member_doc.status)

    def _validate_member_data(self, member_doc, introduction: str = None, website_url: str = None):
        """Validate member data"""
        if member_doc.status != "Active" and self._caller_may_read_member(member_doc):
            frappe.msgprint(
                _("Warning: Member {0} is not active (status: {1})").format(
                    member_doc.full_name, member_doc.status
                ),
                indicator="orange",
            )

        if introduction and len(introduction) > 500:
            frappe.throw(_("Introduction exceeds maximum length of 500 characters"))

        if website_url and not self._validate_url(website_url):
            frappe.throw(_("Invalid website URL format"))

    def _validate_url(self, url: str) -> bool:
        """Validate URL format"""
        import re

        url_pattern = re.compile(
            r"^https?://"  # http:// or https://
            r"(?:(?:[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?\.)+[A-Z]{2,6}\.?|"  # domain...
            r"localhost|"  # localhost...
            r"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})"  # ...or ip
            r"(?::\d+)?"  # optional port
            r"(?:/?|[/?]\S+)$",
            re.IGNORECASE,
        )

        return url_pattern.match(url) is not None

    def get_summary(self) -> Dict:
        """
        Get summary of member management status

        Returns:
            Dict with member summary information
        """
        self.validate_chapter_doc()

        stats = self.get_member_statistics()
        recent_additions = self._get_recent_member_changes("added")
        recent_removals = self._get_recent_member_changes("removed")

        return {
            **stats,
            "recent_additions": recent_additions,
            "recent_removals": recent_removals,
            "last_updated": now(),
        }

    def _get_recent_member_changes(self, change_type: str, days: int = 30) -> List[Dict]:
        """Get recent member changes from comments"""
        try:
            cutoff_date = frappe.utils.add_days(today(), -days)

            comments = frappe.get_all(
                "Comment",
                filters={
                    "reference_doctype": "Chapter",
                    "reference_name": self.chapter_name,
                    "creation": [">=", cutoff_date],
                    "content": ["like", f"%{change_type} member%"],
                },
                fields=["content", "creation"],
                order_by="creation desc",
                limit=10,
            )

            return [{"content": comment.content, "date": comment.creation} for comment in comments]

        except Exception:
            return []

    def _members_needing_history_update(self, old_doc):
        """Member names this save's three handle_member_* passes will call
        ChapterMembershipHistoryManager for -- the precise candidate set for
        prelock_members_for_save.

        Deliberately NOT "every member in old_doc.members or self.chapter_doc.members":
        on a chapter with a large roster (measured on veg11: some chapters carry 100+
        enabled members), locking the whole roster on every save -- including one that
        touches zero memberships, e.g. editing the chapter description -- turns a rare
        AB-BA deadlock into a guaranteed broad lock-wait surface for every concurrent
        write to any member on that roster. Locking only the rows a pass will actually
        touch keeps the fix's footprint the same as before #469 on the common case.

        Mirrors the three predicates below EXACTLY (enabled state changed on a
        row matched by child-row name, a row deleted, a newly-enabled row not
        previously enabled) -- if handle_member_changes / handle_member_deletions /
        handle_member_additions change what makes them call the history manager,
        this must change with them, or the pre-lock's candidate set silently narrows
        below what the passes touch and #469 reopens for the missed case.
        """
        touched = set()

        # Mirrors handle_member_changes: a current row matched to an old row by
        # child-row name whose enabled state flipped either way.
        old_members_by_row = {m.name: m for m in old_doc.members or [] if m.name}
        for member in self.chapter_doc.members or []:
            if not member.name:
                continue
            old_member = old_members_by_row.get(member.name)
            if not old_member:
                continue
            if bool(old_member.enabled) != bool(member.enabled) or self._is_pending_to_active(
                old_member, member
            ):
                touched.add(member.member)

        # Mirrors handle_member_deletions: an old enabled row whose child-row name
        # no longer exists in the current table.
        current_row_names = {m.name for m in self.chapter_doc.members or [] if m.member and m.name}
        for old_member in old_doc.members or []:
            if (
                old_member.name
                and old_member.name not in current_row_names
                and old_member.enabled
                and old_member.member
            ):
                touched.add(old_member.member)

        # Mirrors handle_member_additions (the old_doc branch): a currently-enabled
        # member who was not enabled in the old roster.
        old_member_ids = {m.member for m in old_doc.members or [] if m.member and m.enabled}
        for member in self.chapter_doc.members or []:
            if member.enabled and member.member and member.member not in old_member_ids:
                touched.add(member.member)

        touched.discard(None)
        touched.discard("")
        return touched

    def prelock_members_for_save(self, old_doc):
        """Take a FOR UPDATE lock on every Member row this save's history handlers
        will touch, in ONE sorted pass, before any of them runs (#469).

        `handle_member_changes`, `handle_member_deletions` and `handle_member_additions`
        each sort their OWN loop by Member name -- but they are three separate passes,
        dispatched one after another from `Chapter._handle_document_changes`. A save
        that disables member P in the "changes" pass and adds member Q in the later
        "additions" pass still locks P then Q, in PASS order, not name order. A second
        chapter whose save disables Q and adds P would lock them the other way round
        and deadlock -- sorting within a pass cannot fix an ordering problem that spans
        passes. (Measured during #469's review with `ParentLockRecorder`: two chapters
        sharing the same two members, one save disabling+adding them in one order and
        the other save disabling+adding the same two the other way round, produced
        inverted lock sequences before this pre-lock existed -- for both the (changes,
        additions) pass-pair and the (deletions, additions) pass-pair.)

        Locking `_members_needing_history_update(old_doc)`, sorted, before any pass
        runs, collapses the three passes into the one order that matters: by the time
        a pass's own `_with_doc` call asks for the same row, this transaction already
        holds it, and re-locking an already-held row is a no-op.

        Called EXACTLY ONCE per save, from `Chapter._handle_document_changes`, before
        `handle_member_changes`/`handle_member_additions` run and only AFTER
        `seat_board_members_as_chapter_members` (which takes no row lock of its own) --
        so this is still the first row lock the save takes, preserving the
        Donor -> Member -> Volunteer canonical order from #459.

        NOTE (#885): this used to also be called defensively from inside
        `handle_member_changes` and `handle_member_additions`, on the reasoning that a
        second, idempotent call is a harmless no-op re-lock protecting a future direct
        caller of either method. It IS idempotent -- but "harmless" was true only for
        correctness, not for cost: each of those two in-handler calls re-issued a
        `SELECT ... FOR UPDATE` round-trip per touched Member, on every save. Measured
        on `test_bulk_member_operations_performance` (10 members, all newly added, one
        `Chapter.save()`): 277 queries with both in-handler calls present, 267 with
        this method's single call site as the only one -- exactly the 10 redundant
        lock queries one whole extra pass costs, confirmed by also measuring the
        pre-#844 tree (before this pre-lock existed at all) in the same environment at
        257. Both in-handler calls were removed; `handle_member_changes` and
        `handle_member_additions` are no longer safe to call directly without this
        method having run first for the same `old_doc` (see `_handle_document_changes`).
        """
        for member_id in sorted(self._members_needing_history_update(old_doc)):
            frappe.db.get_value("Member", member_id, "name", for_update=True)

    def handle_member_changes(self, old_doc):
        """
        Handle member changes between document versions

        Args:
            old_doc: Previous version of the chapter document

        Requires `prelock_members_for_save(old_doc)` to have already run this save
        (see `Chapter._handle_document_changes`) -- this method no longer takes that
        lock itself (#885).
        """
        if not old_doc:
            return

        # Create lookup for old members
        old_members = {m.name: m for m in old_doc.members if m.name}

        # Check each current member for changes, in Member-name order. This sort is
        # no longer what makes lock order deterministic across the WHOLE save --
        # prelock_members_for_save (called once by _handle_document_changes before
        # this pass runs, #885) does that -- but it is kept because it also makes
        # the per-pass `log_action` emission order deterministic, and because a
        # single pass touching two members still benefits if the pre-lock is ever
        # removed (#469).
        for member in sorted(self.chapter_doc.members or [], key=lambda m: m.member or ""):
            if not member.name:
                continue

            old_member = old_members.get(member.name)
            if not old_member:
                continue

            # Check if member was disabled
            if old_member.enabled and not member.enabled:
                # Member was disabled - update history
                ChapterMembershipHistoryManager.end_chapter_membership(
                    member_id=member.member,
                    chapter_name=self.chapter_name,
                    assignment_type="Member",
                    start_date=member.chapter_join_date or member.creation,
                    end_date=today(),
                    reason=member.leave_reason or "Membership disabled",
                )

                self.log_action(
                    "Member disabled",
                    {
                        "member": member.member,
                        "member_name": self._get_member_name(member.member),
                        "reason": member.leave_reason,
                    },
                )

            # Check if member was re-enabled
            elif not old_member.enabled and member.enabled:
                # Member was re-enabled - add new history entry
                self._record_reenabled_history(member)

                self.log_action(
                    "Member re-enabled",
                    {"member": member.member, "member_name": self._get_member_name(member.member)},
                )

            # A live row whose status went Pending -> Active (a Desk edit, or any writer that saves the
            # row without touching history): its Pending history entry must follow (#2499).
            elif self._is_pending_to_active(old_member, member):
                self._activate_history_entry(
                    member.member, reason=self.chapter_doc.flags.get("history_activation_reason")
                )

                self.log_action(
                    "Member activated",
                    {"member": member.member, "member_name": self._get_member_name(member.member)},
                )

        # Handle deleted members
        self.handle_member_deletions(old_doc)

    @staticmethod
    def _is_pending_to_active(old_member, member) -> bool:
        return bool(
            old_member.enabled
            and member.enabled
            and old_member.status == "Pending"
            and member.status == "Active"
        )

    def _record_reenabled_history(self, member):
        """History for a row that went enabled 0 -> 1. A row coming back Active goes through
        _activate_history_entry: add_membership_history refuses an Active entry beside a Pending one
        (returning False, ignored here), which left the entry Pending (#2499)."""
        if (member.status or "Active") == "Active":
            self._activate_history_entry(member.member, reason="Membership re-enabled")
            return
        ChapterMembershipHistoryManager.add_membership_history(
            member_id=member.member,
            chapter_name=self.chapter_name,
            assignment_type="Member",
            start_date=today(),
            status=member.status,
            reason="Membership re-enabled",
        )

    def handle_member_deletions(self, old_doc):
        """
        Handle members that were deleted from the chapter

        Args:
            old_doc: Previous version of the chapter document
        """
        if not old_doc:
            return

        # Get current member identifiers
        current_members = set()
        for m in self.chapter_doc.members or []:
            if m.member and m.name:
                current_members.add(m.name)

        # Check for deleted members, in Member-name order. As with
        # handle_member_changes, cross-pass lock ordering is established by
        # MemberManager.prelock_members_for_save, called once by
        # _handle_document_changes before this pass runs (#469, #885); this sort
        # only orders emission within THIS pass.
        for old_member in sorted(old_doc.members or [], key=lambda m: m.member or ""):
            if (
                old_member.name
                and old_member.name not in current_members
                and old_member.enabled
                and old_member.member
            ):
                # Member was deleted - update history
                ChapterMembershipHistoryManager.end_chapter_membership(
                    member_id=old_member.member,
                    chapter_name=self.chapter_name,
                    assignment_type="Member",
                    start_date=old_member.chapter_join_date or old_member.creation,
                    end_date=today(),
                    reason="Removed from chapter (row deleted)",
                )

                self.log_action(
                    "Member deleted from chapter",
                    {
                        "member": old_member.member,
                        "member_name": self._get_member_name(old_member.member),
                        "end_date": today(),
                    },
                )

    def notify_board_of_joins(self, old_doc):
        """Tell the board about every real join in this save (#1843).

        A join is a row that is ``enabled`` with status Active now and was not before:
        a new row, a re-enabled row, or a Pending row flipped Active at application
        approval. Diffing the saved table is the one place that sees every writer
        (add_member, activation, direct append + save, board seating), so no caller
        sends its own mail. A row that was already live and is re-saved is not a join,
        and a row for a non-Active member (the roster hides it, #1798) is not one either.
        Best effort: a mail failure must not fail the chapter save.
        """
        if not old_doc:
            return
        seated = self.chapter_doc.flags.pop("board_seated_member_ids", None) or set()
        # Gate first: with the (default-off) setting off, a chapter save pays only the
        # setting read -- no Member query, no communication manager (its construction
        # selects from Email Account).
        if self._join_notifications_suppressed() or not self._board_join_mail_enabled():
            return
        old_live = {m.name for m in old_doc.members or [] if m.name and self._is_live_row(m)}
        candidates = [
            member.member
            for member in sorted(self.chapter_doc.members or [], key=lambda m: m.member or "")
            if member.member
            and member.member not in seated
            and member.name not in old_live
            and self._is_live_row(member)
        ]
        if not candidates:
            return
        # One query per save, not one per row (the bulk-add query-count cap)
        active = set(
            frappe.get_all("Member", filters={"name": ["in", candidates], "status": "Active"}, pluck="name")
        )
        for member_id in candidates:
            if member_id not in active:
                continue
            self._send_board_join_notice(member_id)

    def notify_board_of_activated_join(self, member_id):
        """Tell the board of a join whose row was activated while the Member was still Pending (#2916).

        Application approval activates the applicant's Pending row BEFORE the first invoice, so the
        Member is not yet Active when Chapter.on_update runs notify_board_of_joins and that sends nothing.
        The approval calls this once the Member is Active; the same gates apply.
        """
        if self._join_notifications_suppressed() or not self._board_join_mail_enabled():
            return
        if frappe.db.get_value("Member", member_id, "status") != "Active":
            return
        self._send_board_join_notice(member_id)

    def _send_board_join_notice(self, member_id):
        try:
            self.chapter_doc.communication_manager.notify_board_of_member_joined(member_id)
        except NON_RESUMABLE_DB_ERRORS:
            # a broken transaction must not be logged past and reported as success
            raise
        except Exception as e:
            frappe.log_error(
                title=f"Board join notification failed: {self.chapter_name}",
                message=f"member={member_id}: {e}\n{frappe.get_traceback()}",
            )

    @staticmethod
    def _join_notifications_suppressed():
        """Imports and patches save many chapters; they must not mail every board (#1843)."""
        flags = frappe.flags
        return bool(flags.in_import or flags.in_bulk_import or flags.is_bulk_import or flags.in_patch)

    @staticmethod
    def _board_join_mail_enabled():
        """The existing board lifecycle gate, read without building the communication manager."""
        from .communication_manager import CommunicationManager

        return CommunicationManager._board_lifecycle_notifications_enabled()

    @staticmethod
    def _is_live_row(row):
        """enabled and Active (a blank status is the field default, Active)."""
        return bool(row.enabled) and (row.status or "Active") == "Active"

    def handle_member_additions(self, old_doc):
        """
        Handle new member additions

        Args:
            old_doc: Previous version of the chapter document

        Requires `prelock_members_for_save(old_doc)` to have already run this save
        (see `Chapter._handle_document_changes`) -- this method no longer takes that
        lock itself (#885).
        """
        if not old_doc:
            # For new chapters, add all enabled members to history, in Member-name
            # order. This branch is reachable only when old_doc is falsy -- and in
            # production Chapter._handle_document_changes never calls into
            # MemberManager at all unless old_doc is truthy (chapter.py's
            # `if old_doc:` gate), so this branch runs only via a direct call (see
            # test_member_manager_coverage.py), never from a real save. It is kept
            # sorted for consistency with the other three loops, not because a
            # brand-new chapter can deadlock against anything yet (#469).
            for member in sorted(self.chapter_doc.members or [], key=lambda m: m.member or ""):
                if member.enabled and member.member:
                    ChapterMembershipHistoryManager.add_membership_history(
                        member_id=member.member,
                        chapter_name=self.chapter_name,
                        assignment_type="Member",
                        start_date=member.chapter_join_date or today(),
                        reason="Added to chapter",
                    )
            return

        # Create lookup for old members
        old_member_ids = {m.member for m in old_doc.members if m.member and m.enabled}

        # Check for new members, in Member-name order. As with handle_member_changes,
        # cross-pass lock ordering is established by
        # MemberManager.prelock_members_for_save, called once by
        # _handle_document_changes before this pass runs (#469, #885); this sort
        # only orders emission within THIS pass.
        for member in sorted(self.chapter_doc.members or [], key=lambda m: m.member or ""):
            if member.enabled and member.member and member.member not in old_member_ids:
                # New member added - create history entry with actual status
                ChapterMembershipHistoryManager.add_membership_history(
                    member_id=member.member,
                    chapter_name=self.chapter_name,
                    assignment_type="Member",
                    start_date=member.chapter_join_date or today(),
                    status=member.status if hasattr(member, "status") and member.status else "Active",
                    reason="Added to chapter",
                )

                self.log_action(
                    "Member added to chapter",
                    {
                        "member": member.member,
                        "member_name": self._get_member_name(member.member),
                        "join_date": member.chapter_join_date or today(),
                    },
                )
