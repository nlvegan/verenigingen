# Copyright (c) 2025, Verenigingen
# For license information, please see license.txt

"""
Member Event Emission Service

Handles emitting events when member status changes occur.
Extracted from Member DocType's on_update() method.

This service:
- Checks if event emission should be skipped (bulk ops, imports, tests)
- Emits application status change events
- Emits membership status change events
- Triggers status change notifications
"""

from typing import TYPE_CHECKING, Optional

import frappe

from verenigingen.services.infrastructure.base_service import StatelessService

if TYPE_CHECKING:
    from frappe.model.document import Document


class MemberEventEmissionService(StatelessService):
    """Service for emitting member status change events."""

    def should_skip_event_emission(self) -> bool:
        """Check if event emission should be skipped.

        Event emission is skipped during:
        - Bulk member operations
        - CSV/bulk imports
        - Test runs

        Returns:
            bool: True if events should be skipped
        """
        return (
            getattr(frappe.flags, "bulk_member_operations", False)
            or getattr(frappe.flags, "in_bulk_import", False)
            or getattr(frappe.flags, "in_test", False)
        )

    def emit_status_change_events(self, member_doc: "Document") -> dict:
        """Emit events for status changes on a member document.

        Args:
            member_doc: The Member document that was updated

        Returns:
            dict: Summary of events emitted
        """
        result = {
            "skipped": False,
            "application_status_event": False,
            "membership_status_event": False,
            "notification_sent": False,
            "errors": [],
        }

        try:
            # Check if we should skip
            if self.should_skip_event_emission():
                result["skipped"] = True
                return result

            # An INSERT is not a status change (#4481, maintainer ruling 2026-12-18: no status
            # mail/event on insert). Say so explicitly: before this, a Member inserted with a
            # preset Customer, or whose Customer creation failed, read old_status=None and queued
            # "updated from None to X". Frappe loads the before-save doc on every update; None = insert.
            if member_doc.get_doc_before_save() is None:
                result["skipped"] = True
                return result

            # Handle application status changes
            if member_doc.has_value_changed("application_status"):
                self._emit_application_status_event(member_doc)
                result["application_status_event"] = True

            # Handle membership status changes
            if member_doc.has_value_changed("status"):
                self._emit_membership_status_event(member_doc)
                result["membership_status_event"] = True

                # Send notification for membership status changes
                self._send_status_notification(member_doc)
                result["notification_sent"] = True

        except Exception as e:
            # Event emission should never block member updates
            frappe.log_error(
                f"Failed to emit member events for {member_doc.name}: {str(e)}",
                "Member Event Emission Error",
            )
            result["errors"].append(str(e))

        return result

    @staticmethod
    def _previous_value(member_doc: "Document", fieldname: str):
        """The value ``fieldname`` held before this save (#2180).

        Runs from ``on_update``, after the row is written, so ``get_db_value`` already
        returns the NEW value and every payload read ``old == new``. Frappe loads
        ``get_doc_before_save()`` before the write; it is None on insert.
        """
        before = member_doc.get_doc_before_save()
        return before.get(fieldname) if before else None

    def _emit_application_status_event(self, member_doc: "Document") -> None:
        """Emit event for application status change.

        Args:
            member_doc: The Member document
        """
        from verenigingen.events.member_events import emit_member_status_changed

        old_status = self._previous_value(member_doc, "application_status")
        new_status = member_doc.application_status

        frappe.logger().info(
            f"Member {member_doc.name} application status changed: {old_status} -> {new_status}"
        )

        emit_member_status_changed(
            member_doc.name,
            {"old_status": old_status, "new_status": new_status, "status_type": "application"},
        )

    def _emit_membership_status_event(self, member_doc: "Document") -> None:
        """Emit event for membership status change.

        Args:
            member_doc: The Member document
        """
        from verenigingen.events.member_events import emit_member_lifecycle_changed

        old_status = self._previous_value(member_doc, "status")
        new_status = member_doc.status

        frappe.logger().info(f"Member {member_doc.name} status changed: {old_status} -> {new_status}")

        emit_member_lifecycle_changed(
            member_doc.name,
            {"old_status": old_status, "new_status": new_status, "status_type": "membership"},
        )

    def _send_status_notification(self, member_doc: "Document") -> None:
        """Queue the status mail to run after the save commits (#2735).

        Sent inline, EmailService sets the Redis cooldown key at once; a rollback to a savepoint
        undoes the Email Queue row but not that key, and the later genuine mail was then suppressed
        as "in cooldown". The job re-checks the member still holds the new status.

        Args:
            member_doc: The Member document
        """
        frappe.enqueue(
            method="verenigingen.services.member.lifecycle.member_status_notification_service."
            "send_status_change_notification_job",
            queue="short",
            enqueue_after_commit=True,
            member_name=member_doc.name,
            old_status=self._previous_value(member_doc, "status"),
            new_status=member_doc.status,
        )


# Module-level singleton accessor
_service_instance: Optional[MemberEventEmissionService] = None


def get_member_event_emission_service() -> MemberEventEmissionService:
    """Get or create the MemberEventEmissionService singleton.

    Returns:
        MemberEventEmissionService: The service instance
    """
    global _service_instance
    if _service_instance is None:
        _service_instance = MemberEventEmissionService()
    return _service_instance
