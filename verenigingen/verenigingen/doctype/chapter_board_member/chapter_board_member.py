# verenigingen/verenigingen/doctype/chapter_board_member/chapter_board_member.py
import frappe
import frappe.utils
from frappe.model.document import Document

from verenigingen.permissions import clear_permission_cache
from verenigingen.utils.board_seat import count_live_seats
from verenigingen.utils.secure_operations import secure_document_operation


class ChapterBoardMember(Document):
    def after_insert(self):
        """Notify when someone joins a board.

        The Chapter Board Member role is not granted here (#1672): it comes from the board
        role profile, which the role-profile sync applies (``Chapter.on_update`` for a
        Chapter save, the account-creation pipeline's Phase 3 for a new account). A direct
        grant by the acting user was refused for anyone without User write and was
        replaced by the profile's roles on the next User save anyway.

        A row added through a Chapter save never reaches this hook (Frappe skips child
        controllers there), so running here means the row was inserted STANDALONE, e.g.
        an Administrator ``POST /api/resource/Chapter Board Member`` (#1922). No Chapter
        save follows to flush the deferred sync, so run it now.
        """
        # Clear permission cache when board membership changes
        clear_permission_cache()
        self._provision_standalone_seat()
        # Send notification to the new board member
        self._send_board_added_notification()

    def _provision_standalone_seat(self):
        """Run the Chapter save's board access flush for a row inserted outside it (#1922).

        Same queue and flush as ``Chapter.on_update``, so the sync, withdrawal check and
        lock-error propagation are one implementation. The row is already in the database
        here, which is what the flush reads.

        Fail closed, deliberately: ``Chapter.on_update`` wraps the flush in
        ``_safe_manager_operation`` (an unexpected failure is logged and the save goes on),
        this call is not. The only callers are Administrator-only REST/script inserts, so an
        unexpected failure refuses the insert rather than creating a seat with no role.
        Per-volunteer sync failures are still only logged (``_log_or_reraise``), as in the
        Chapter save. A row naming a Chapter that does not exist now raises
        DoesNotExistError here instead of inserting as an orphan.
        """
        self._flush_board_access_for(self.volunteer, inserting=True)

    def _flush_board_access_for(self, *volunteers, inserting=False, financial_before=()):
        """Recalculate board access for volunteers whose seat a standalone row write changed.

        Shared by after_insert, on_update and after_delete (#1922, #1953); all run only when
        the row is written OUTSIDE a Chapter save, which has its own flush. The database must
        already show the new state, hence ``after_delete`` rather than ``on_trash``.

        ``financial_before``: the volunteers who held an active Financial seat through the row
        before this write (#1682). The database already shows the new state here, so the
        board manager cannot read it and must be told; only these can leave a stale approver.
        """
        volunteers = [v for v in dict.fromkeys(volunteers) if v]
        if not (self.parent and self.parenttype == "Chapter" and volunteers):
            return
        if not inserting and not frappe.db.exists("Chapter", self.parent):
            # An orphan row (its Chapter is gone) must stay deletable and editable, and its
            # holder must still lose the access it conferred. The flush needs a Chapter only
            # for its per-chapter profile mapping; withdrawal needs none. (An orphan INSERT
            # is still refused, #1922.)
            for volunteer in volunteers:
                _withdraw_access_without_chapter(volunteer)
            return
        board_manager = frappe.get_doc("Chapter", self.parent).board_manager
        for volunteer in volunteers:
            board_manager._defer_board_access_recalculation(
                volunteer, held_financial_before=volunteer in financial_before
            )
        board_manager.flush_pending_board_profile_syncs()

    def on_trash(self):
        """Notify the removed board member; the access is withdrawn in ``after_delete``."""
        from verenigingen.services.chapter.board_table_write_rule import enforce_row_write, record_row_write

        enforce_row_write(self.parent, self, None)
        record_row_write(self.parent, self, None)
        # Clear permission cache when board membership changes
        clear_permission_cache()
        # Send notification to the removed board member
        self._send_board_removed_notification()

    def after_delete(self):
        """Withdraw the seat's board role and profile once the row is really gone (#1953).

        Runs only for a row deleted on its own (``frappe.delete_doc``, REST ``DELETE``);
        rows removed through a Chapter save never reach a child controller. ``on_trash``
        is too early: the row is still in the database there, so the flush would count it
        as a live seat, and the direct role removal it used to do is undone by the board
        role profile on the next User save (#211).
        """
        if self.is_active and self.volunteer:
            self._complete_assignment_history(self, frappe.utils.today())
        self._flush_board_access_for(
            self.volunteer, financial_before=(self.volunteer,) if self._is_financial_seat(self) else ()
        )

    def on_update(self):
        """Re-evaluate board access when a standalone row write changes the seat (#1953).

        Runs for a row saved on its own (``get_doc(row).save()``, REST ``PUT``, the board
        term ending in ``chapter_assignment_service``); a Chapter save never reaches it.
        The old body withdrew the Frappe role directly from a User still carrying the
        board role profile, which the profile re-applied (#211), so role and profile both
        stayed. The Chapter save's flush syncs the profile first and then withdraws.

        An insert is skipped: ``after_insert`` already flushed (#1922). The previous
        holder is flushed too when the row is handed to another volunteer.
        """
        from verenigingen.services.chapter.board_table_write_rule import record_row_write

        record_row_write(self.parent, self.get_doc_before_save(), self)
        # Clear permission cache when board member status changes
        clear_permission_cache()
        if self.flags.in_insert or not self._seat_changed():
            return
        before = self.get_doc_before_save()
        financial_before = (before.volunteer,) if before and self._is_financial_seat(before) else ()
        self._end_previous_holders_history(before)
        self._flush_board_access_for(
            self.volunteer, before.volunteer if before else None, financial_before=financial_before
        )

    def _end_previous_holders_history(self, before):
        """Complete the Volunteer Assignment entry of a seat this standalone save ended (#2607).

        A Chapter save does this in ``validate``; a standalone row write never reached it, so
        the entry stayed Active and ``has_current_assignment`` kept the volunteer Active even
        though the flush's status refresh ran. The seat ends when the row was active and is
        now inactive, or is handed to another volunteer. A role change keeps the seat.
        """
        if not (before and before.is_active and before.volunteer):
            return
        if self.is_active and self.volunteer == before.volunteer:
            return
        self._complete_assignment_history(
            before, (self.to_date if not self.is_active and self.to_date else None) or frappe.utils.today()
        )

    def _complete_assignment_history(self, row, end_date):
        """Complete ``row``'s Board Position entry and re-derive the holder's status.

        ``complete_assignment_history`` refreshes ``Volunteer.status`` itself, and this runs
        in a row hook, so the database already shows the seat gone (``after_delete``, and
        ``on_update`` after the row write), which is what the derivation reads.
        """
        from verenigingen.utils.assignment_history_manager import AssignmentHistoryManager

        if not frappe.db.exists("Chapter", self.parent):
            self._complete_orphan_assignment_history(row, end_date)
            return
        # The result is ignored on purpose: on failure the manager logs and returns, so a REST
        # PUT/DELETE reports success while the volunteer stays Active. Same as the Chapter route.
        AssignmentHistoryManager.complete_assignment_history(
            volunteer_id=row.volunteer,
            assignment_type="Board Position",
            reference_doctype="Chapter",
            reference_name=self.parent,
            role=row.chapter_role,
            start_date=row.from_date,
            end_date=end_date,
        )

    def _complete_orphan_assignment_history(self, row, end_date):
        """Complete the entry of a seat whose Chapter no longer exists (#2607).

        The entry's Dynamic Link names a missing Chapter, so a Volunteer save (which the
        normal completion and the status refresh both do) refuses it as a broken link. Close
        the child rows directly, then re-derive the status with link validation off.
        """
        from verenigingen.utils.assignment_history_manager import AssignmentHistoryManager

        for entry in frappe.get_all(
            "Volunteer Assignment",
            filters={
                "parent": row.volunteer,
                "parenttype": "Volunteer",
                "reference_doctype": "Chapter",
                "reference_name": self.parent,
                "role": row.chapter_role,
                "status": ["in", ["Active", "Paused", "On Hold"]],
            },
            pluck="name",
        ):
            frappe.db.set_value(
                "Volunteer Assignment",
                entry,
                {"status": "Completed", "end_date": end_date},
                update_modified=False,
            )
        AssignmentHistoryManager.refresh_volunteer_status(row.volunteer, ignore_links=True)

    @staticmethod
    def _is_financial_seat(row):
        """Whether the row is an active seat in an active Financial Chapter Role (#1682)."""
        if not (row.is_active and row.chapter_role):
            return False
        role = frappe.db.get_value(
            "Chapter Role", row.chapter_role, ["permissions_level", "is_active"], as_dict=True
        )
        level, active = (
            (role.permissions_level, role.is_active) if role else (None, 0)  # ast-skip: Chapter Role
        )
        return level == "Financial" and bool(active)

    def _seat_changed(self):
        return any(self.has_value_changed(f) for f in ("volunteer", "chapter_role", "is_active", "to_date"))

    def remove_board_member_role(self):
        """Remove Chapter Board Member role if user is no longer on any board.

        ``exclude_row=self.name`` because this runs from the row's own controller
        hooks (``on_trash``/``on_update``), where the row is still in the database
        and would otherwise count as a seat that justifies keeping the role.
        """
        withdraw_board_member_role_if_unseated(self.volunteer, exclude_row=self.name)

    def validate(self):  # child-validate-ok: this row is loaded and saved DIRECTLY
        # (not via chapter_doc.append()+chapter_doc.save()) by
        # services/chapter/chapter_assignment_service.py's board-term-ending code
        # (frappe.get_doc("Chapter Board Member", name); ...; .save()). Frappe's
        # child-table skip ONLY applies to a row saved as part of its parent's
        # save -- a standalone Document.save() runs the full normal lifecycle on
        # self regardless of istable, so validate() DOES run here. #596 originally
        # deleted this method entirely on the (incomplete) belief that a child
        # DocType's validate() never runs anywhere; it does, on this path.
        #
        # required-field/Link-existence checks are NOT repeated here -- those are
        # covered by Frappe's own mandatory + Link-field validation regardless of
        # this method. Date range, active-status-vs-past-end-date and email format
        # have no other enforcement and are what this delegates to, via the same
        # validator ChapterValidator.validate_all() uses for the parent.append()+
        # save() path (verenigingen/verenigingen/doctype/chapter/validators/
        # board_member_validator.py) -- one rule, one implementation, two call sites.
        from verenigingen.services.chapter.board_table_write_rule import (
            enforce_row_in_place,
            enforce_row_write,
        )
        from verenigingen.verenigingen.doctype.chapter.validators.board_member_validator import (
            BoardMemberValidator,
        )

        # A row written on its own meets the same rule as a Chapter save (a Chapter save never gets here).
        enforce_row_in_place(self)
        stored = None if self.is_new() else frappe.db.get_value(self.doctype, self.name, "*", as_dict=True)
        enforce_row_write(self.parent, stored, self)

        result = BoardMemberValidator().validate_single_board_member(self.as_dict())
        for warning in result.warnings:
            frappe.msgprint(warning, indicator="orange", alert=True)
        if not result.is_valid:
            frappe.throw("; ".join(result.errors))

    def _send_board_added_notification(self):
        """Send notification when a volunteer is added to the board."""
        from verenigingen.utils.notification_helpers import send_volunteer_email

        chapter_name = self.parent

        send_volunteer_email(
            volunteer=self.volunteer,
            template_name="chapter_board_notification",
            notification_key="chapter_board_added",
            subject=f"Board Appointment - {chapter_name}",
            extra_context={
                "chapter_name": chapter_name,
                "board_position": self.chapter_role,
                "from_date": frappe.utils.formatdate(self.from_date),
            },
            reference_doctype="Chapter Board Member",
            reference_name=self.name,
            cooldown_scope=chapter_name,
        )

    def _send_board_removed_notification(self):
        """Send notification when a volunteer is removed from the board."""
        from verenigingen.utils.notification_helpers import send_volunteer_email

        chapter_name = self.parent

        send_volunteer_email(
            volunteer=self.volunteer,
            template_name="chapter_board_notification",
            notification_key="chapter_board_removed",
            subject=f"Board Position Ended - {chapter_name}",
            extra_context={
                "chapter_name": chapter_name,
                "board_position": self.chapter_role,
                "to_date": frappe.utils.formatdate(self.to_date) if self.to_date else frappe.utils.today(),
            },
            reference_doctype="Chapter Board Member",
            reference_name=self.name,
            cooldown_scope=chapter_name,
        )


def _withdraw_access_without_chapter(volunteer: str) -> None:
    """Recalculate a volunteer's board access when the row's Chapter no longer exists (#1953).

    Profile first, then the role, for the same reason as BoardManager's flush (#211).
    """
    from verenigingen.services.member.account.user_role_profile_calculator import sync_user_role_profile

    member = frappe.db.get_value("Volunteer", volunteer, "member")
    user = frappe.db.get_value("Member", member, "user") if member else None
    if user:
        sync_user_role_profile(user)
    withdraw_board_member_role_if_unseated(volunteer)


def withdraw_board_member_role_if_unseated(volunteer: str, exclude_row: str = None) -> None:
    """Drop the Chapter Board Member role unless the volunteer still holds a live seat.

    Split out of ChapterBoardMember.remove_board_member_role() so BoardManager can run
    the same decision from Chapter.on_update, i.e. *after* the child rows are written.
    Run from validate() the decision reads a database that still shows the seat being
    withdrawn and — worse — the User.save() below is undone by Frappe itself: with a
    board role profile still attached, User.populate_role_profile_roles() resets
    ``roles`` to exactly the attached profiles' roles, putting the role straight back.
    See issue #211.

    Args:
        volunteer: Volunteer whose board access is being re-evaluated.
        exclude_row: Chapter Board Member row to ignore when counting live seats. Pass
            the row's own name from a row controller hook (the row is still in the
            database there); pass None once the parent save has persisted the change.
    """
    if not volunteer:
        return

    volunteer_doc = frappe.get_doc("Volunteer", volunteer)
    if not volunteer_doc.member:
        return

    user = frappe.db.get_value("Member", volunteer_doc.member, "user")
    if not user:
        return

    total_active_positions = count_live_seats(volunteer, exclude_row=exclude_row)

    # Only remove the role if they are not on any other active board
    if total_active_positions:
        return

    # Has Role is a child table with no permissions defined — direct
    # delete fails for every user (including System Manager and the
    # background service user). Remove the role row from the parent
    # User document and save it instead.
    if not frappe.db.exists("Has Role", {"parent": user, "role": "Verenigingen Chapter Board Member"}):
        return

    user_doc = frappe.get_doc("User", user)
    existing = {d.role: d for d in user_doc.roles}
    row_to_remove = existing.get("Verenigingen Chapter Board Member")
    if not row_to_remove:
        return
    user_doc.roles.remove(row_to_remove)

    save_result = secure_document_operation(
        operation="save",
        doc=user_doc,
        justification=f"Remove Chapter Board Member role from user {user} (no longer on any board)",
        required_permissions=["User:write"],
    )

    if save_result.success:
        frappe.msgprint(f"Removed Chapter Board Member role from {user}")
    else:
        # Report what actually failed rather than assuming a permission refusal:
        # secure_document_operation() flattens every non-fatal exception into
        # success=False, and this log is the only record of it.
        frappe.log_error(
            f"Could not remove board member role from user {user}: "
            f"{'; '.join(save_result.errors) or 'no reason reported'}"
        )
