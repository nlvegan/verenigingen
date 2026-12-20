"""
Account Creation Request DocType Controller

This module handles secure account creation requests for the Verenigingen system.
It provides proper audit trails, permission validation, and status tracking
for all user account creation operations.

Key Features:
- Proper permission validation (no ignore_permissions bypasses)
- Complete audit trail for security compliance
- Status tracking with detailed failure reporting
- Integration with background job processing
- Retry capability for failed requests

Security Model:
- Only authorized users can create account requests
- All operations follow proper Frappe permission patterns
- Complete logging for security audit purposes
- No permission bypasses or security shortcuts

Author: Verenigingen Development Team
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_to_date, now

from verenigingen.utils.constants import Roles
from verenigingen.utils.flag_restore import restored_flags
from verenigingen.utils.secure_operations import follow_on_ignore_permissions
from verenigingen.utils.security.api_security_framework import OperationType, critical_api, high_security_api
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

ACCOUNT_JOB = "verenigingen.services.member.account.account_creation_api.process_account_creation_request"
# The job of a request queued by an authorised approval (#1930): not whitelisted, and it proves the approval
# from the database before it runs, so a board member cannot start it for any other request.
APPROVED_ACCOUNT_JOB = (
    "verenigingen.services.member.account.account_creation_api.process_approved_account_creation_request"
)
# The job of a request queued from the Member form's user-account buttons (#3544). Not whitelisted; it
# re-proves the caller's ADMIN tier and that the request is the caller's own member-level request.
BUTTON_ACCOUNT_JOB = (
    "verenigingen.services.member.account.account_creation_api.process_button_account_creation_request"
)


def safe_log_error(message, title=None):
    """Helper to log errors; the message is kept in full (#1138), the title is never empty."""
    # frappe.log_error(title=None, message=<truthy>) raises TypeError inside
    # frappe's own swap-detection heuristic (`"\n" in title`) -- title must
    # never be None/empty here (#1121 follow-up). Fall back to the message's
    # own first line so the fallback itself can never look like a multi-line
    # traceback and re-trigger that same heuristic.
    safe_title = title or message.split("\n")[0][:140]
    frappe.log_error(title=safe_title, message=message)


class AccountCreationCancelled(frappe.ValidationError):
    """Raised by the pipeline when the request was cancelled: stop, create nothing more.

    A ValidationError so callers that only know ValidationError still refuse; the
    pipeline catches it by name and must NOT mark the request Failed or retry it.
    ``expected_stop`` tells retry helpers this is a normal stop, not an error to log.
    """

    expected_stop = True


class AccountCreationRequest(Document):
    """Account Creation Request DocType Controller"""

    # Class constants
    MAX_RETRIES = 3  # Maximum number of retry attempts for failed requests

    def validate(self):
        """Validate account creation request"""
        self.validate_cancelled_stays_cancelled()
        self.sanitize_inputs()
        self.validate_permissions()
        self.validate_email_uniqueness()
        self.validate_source_record()
        self.set_defaults()

    def validate_cancelled_stays_cancelled(self):
        """A Cancelled request cannot be revived by a save (e.g. frappe.client.set_value) (#1709)."""
        if self.is_new():
            return
        if (
            frappe.db.get_value(self.doctype, self.name, "status") == "Cancelled"
            and self.status != "Cancelled"
        ):
            frappe.throw(_("Request {0} was cancelled and cannot be reopened").format(self.name))

    def sanitize_inputs(self):
        """Sanitize inputs to prevent XSS and SQL injection"""
        import re

        # List of dangerous patterns that indicate XSS attempts
        xss_patterns = [
            r"<script",
            r"javascript:",
            r"onerror=",
            r"onload=",
            r"onclick=",
            r"<iframe",
            r"<object",
            r"<embed",
        ]

        # List of SQL injection patterns
        sql_patterns = [
            r"'.*OR.*'.*=.*'",  # ' OR '1'='1
            r"';.*DROP.*TABLE",  # '; DROP TABLE
            r"UNION.*SELECT",  # UNION SELECT attacks
            r"--",  # SQL comments
            r"/\*.*\*/",  # SQL block comments
        ]

        # Fields to sanitize
        text_fields = ["full_name", "email", "source_record"]

        for field in text_fields:
            value = getattr(self, field, None)
            if not value:
                continue

            # Check for XSS patterns
            for pattern in xss_patterns:
                if re.search(pattern, str(value), re.IGNORECASE):
                    frappe.throw(
                        _("Invalid input detected in {0}. HTML/JavaScript content is not allowed.").format(
                            field
                        ),
                        frappe.ValidationError,
                    )

            # Check for SQL injection patterns
            for pattern in sql_patterns:
                if re.search(pattern, str(value), re.IGNORECASE):
                    frappe.throw(
                        _("Invalid input detected in {0}. SQL characters are not allowed.").format(field),
                        frappe.ValidationError,
                    )

    def before_insert(self):
        """Set audit fields before insertion - prevents mass assignment attacks"""
        self.requested_by = frappe.session.user
        # Always force status to "Requested" for new documents (security: prevent mass assignment)
        self.status = "Requested"
        # Clear fields that should only be set by the system
        self.created_user = None
        self.created_employee = None
        self.completed_at = None
        self.processed_by = None

    # No approval mail is sent from here (#2041). The applicant's approval mail has two senders only:
    # approve_application and the staff retry of a failed invoice (#1900). An ACR completing used to send
    # it a second time when its status was saved as Completed.

    def autoname(self):
        """Generate naming for account creation requests"""
        self.name = f"ACR-{self.request_type}-{frappe.utils.now()[:10]}-{frappe.generate_hash()[:8]}"

    def validate_permissions(self):
        """Validate that current user can create account requests"""
        # An approval's own request (#1930) is inserted with ignore_permissions inside
        # authorised_follow_on_steps, after the approver was authorised; its roles are built by the system.
        if follow_on_ignore_permissions():
            return

        # Check if user has permission to create user accounts
        if not frappe.has_permission("User", "create"):
            frappe.throw(_("Insufficient permissions to create user account requests"))

        # Additional validation for role assignments
        if self.requested_roles:
            for role_row in self.requested_roles:
                if not self.can_request_role(role_row.role):
                    frappe.throw(_("Insufficient permissions to request role: {0}").format(role_row.role))

    def validate_email_uniqueness(self):
        """Validate that email doesn't already have a user account"""
        if frappe.db.exists("User", self.email):
            # Check if this is a retry of existing request using standardized existence validation
            from verenigingen.utils.validation_utilities import DocumentExistenceValidator

            if not self.name or not DocumentExistenceValidator.validate_document_exists(
                "Account Creation Request", self.name, throw_on_error=False
            ):
                # User already exists - record it on the request but DON'T mark as completed
                # The pipeline needs to run to handle linking, role assignment, and employee creation
                existing_user = frappe.get_doc("User", self.email)
                self.created_user = existing_user.name
                self.processing_notes = (
                    f"User account already exists for {self.email}. Will link during processing."
                )
                frappe.logger().info(f"Account creation request will link to existing user: {self.email}")
                # Don't set status='Completed' - let the pipeline run to complete linking/employee creation

    def validate_source_record(self):
        """Validate that source record exists and is valid"""
        # Only validate source record on creation - status updates shouldn't re-validate
        # This prevents validation errors when source records are rolled back during error handling
        if not self.is_new():
            return

        if not frappe.db.exists(self.request_type, self.source_record):
            frappe.throw(_("{0} {1} does not exist").format(self.request_type, self.source_record))

    def set_defaults(self):
        """Set default values for the request"""
        if not self.priority:
            self.priority = "Normal"
        if not self.pipeline_stage:
            self.pipeline_stage = "Validation"

    def can_request_role(self, role_name):
        """Check if current user can request assignment of this role"""
        # Restrict System Manager role assignment - requires explicit role manager permission
        if role_name == Roles.SYSTEM_MANAGER:
            # Only allow if user has explicit role manager permission
            if frappe.has_permission("Role", "write"):
                return True
            raise frappe.PermissionError(_("Cannot assign System Manager role without Role write permission"))

        # System managers can assign non-system-manager roles
        if Roles.SYSTEM_MANAGER in frappe.get_roles():
            return True

        # Verenigingen administrators can assign verenigingen roles
        if Roles.VERENIGINGEN_ADMIN in frappe.get_roles():
            verenigingen_roles = [
                "Verenigingen Member",
                "Verenigingen Volunteer",
                "Verenigingen Chapter Board Member",
                "Employee",
                "Employee Self Service",
            ]
            return role_name in verenigingen_roles

        # Default deny
        return False

    def _get_queue_depth(self, queue_name="long"):
        """Get current depth of specified Redis queue"""
        try:
            import redis
            from frappe.utils.background_jobs import get_redis_conn

            conn = get_redis_conn()
            queue_key = f"rq:queue:{queue_name}"

            # Get queue length (number of jobs waiting to be processed)
            queue_length = conn.llen(queue_key)
            return queue_length
        except Exception as e:
            frappe.logger().warning(f"Could not check queue depth: {str(e)}")
            return 0  # Assume empty if we can't check

    def _wait_for_queue_capacity(self, max_queue_depth=200, max_wait_seconds=60):
        """
        Wait for queue to have capacity before queueing new job.

        This prevents queue overload during bulk imports by throttling when
        the queue gets too full. Uses exponential backoff with maximum wait time.

        Args:
            max_queue_depth: Maximum queue size before throttling (default: 200)
            max_wait_seconds: Maximum total time to wait (default: 60s)
        """
        import time

        # Skip throttling during tests
        if frappe.flags.in_test:
            return

        current_depth = self._get_queue_depth()

        if current_depth < max_queue_depth:
            # Queue has capacity - proceed immediately
            return

        # Queue is full - need to wait
        frappe.logger().info(
            f"Queue throttling: {current_depth} jobs queued (max: {max_queue_depth}), "
            f"waiting for capacity before queueing {self.name}"
        )

        wait_start = time.time()
        retry_delay = 1.0  # Start with 1 second delay
        max_retry_delay = 10.0  # Cap at 10 seconds between checks

        while True:
            # Check if we've exceeded maximum wait time
            elapsed = time.time() - wait_start
            if elapsed >= max_wait_seconds:
                frappe.logger().warning(
                    f"Queue throttling timeout after {elapsed:.1f}s for {self.name}, "
                    f"proceeding anyway (queue depth: {current_depth})"
                )
                break

            # Wait before checking again
            time.sleep(retry_delay)

            # Check queue depth again
            current_depth = self._get_queue_depth()

            if current_depth < max_queue_depth:
                # Queue now has capacity
                frappe.logger().info(
                    f"Queue capacity available after {elapsed:.1f}s wait "
                    f"(depth: {current_depth}/{max_queue_depth}), proceeding with {self.name}"
                )
                break

            # Still full - increase retry delay (exponential backoff)
            retry_delay = min(retry_delay * 1.5, max_retry_delay)

            frappe.logger().debug(
                f"Queue still full ({current_depth} jobs), waiting {retry_delay:.1f}s before retry"
            )

    @frappe.whitelist()
    @critical_api(operation_type=OperationType.ADMIN)
    def queue_processing(self):
        """Queue this request for background processing with intelligent throttling"""
        return self._queue_for_processing()

    def _queue_for_processing(self, job=None):
        """The body of queue_processing, without its security-tier gate.

        Inside `authorised_follow_on_steps` (an approval's own request, #1930) the job queued is the
        approval-proving one: the standard job needs an administrator, which the approver is not.
        `job` names another job (the Member-form buttons', #3544).
        """
        # Get fresh status from database to avoid stale data
        current_status = frappe.db.get_value(self.doctype, self.name, "status")
        if current_status not in ["Requested", "Failed"]:
            frappe.throw(_("Request cannot be processed in status: {0}").format(current_status))

        # Check queue depth and throttle if necessary (prevent queue overload)
        self._wait_for_queue_capacity()

        # The wait above can sleep for a minute: a cancel may have landed in it. Re-read
        # under the row lock right before the write so it cannot be overwritten (#1709).
        current_status = self._locked_status()
        if current_status not in ["Requested", "Failed"]:
            frappe.throw(_("Request cannot be processed in status: {0}").format(current_status))

        # Update status using direct DB operation to avoid timestamp conflicts
        updates = {
            "status": "Queued",
        }
        # Only set processing_started_at if not already set
        if not self.processing_started_at:
            updates["processing_started_at"] = now()

        frappe.db.set_value(self.doctype, self.name, updates, update_modified=True)

        # Commit changes (skip during tests for proper isolation)
        if not frappe.flags.in_test:
            frappe.db.commit()

        # Reload to get updated values
        self.reload()

        # Queue background job
        frappe.enqueue(
            job or (APPROVED_ACCOUNT_JOB if follow_on_ignore_permissions() else ACCOUNT_JOB),
            request_name=self.name,
            queue="long",
            timeout=600,
            job_name=f"account_creation_{self.name}",
        )

        frappe.logger().info(f"Queued account creation request: {self.name}")
        return {"success": True, "message": _("Account creation request queued for processing")}

    @frappe.whitelist()
    @critical_api(operation_type=OperationType.ADMIN)
    def retry_processing(self):
        """Retry a failed account creation request"""
        # Get fresh data from database to avoid timestamp conflicts
        # (locked, so a cancel cannot land between this check and the write below)
        current_status = self._locked_status()
        if current_status != "Failed":
            frappe.throw(_("Only failed requests can be retried"))

        # Validate retry limits using class constant
        current_retry_count = frappe.db.get_value(self.doctype, self.name, "retry_count") or 0
        if current_retry_count >= self.MAX_RETRIES:
            frappe.throw(_("Maximum retry attempts exceeded ({0})").format(self.MAX_RETRIES))

        # Reset for retry using direct database updates to avoid timestamp conflicts
        # This bypasses the ORM .save() which checks modified timestamps
        frappe.db.set_value(
            self.doctype,
            self.name,
            {
                "status": "Requested",
                "failure_reason": None,
                "last_retry_at": now(),
                "retry_count": current_retry_count + 1,
            },
            update_modified=True,
        )

        # Commit changes (skip during tests for proper isolation)
        if not frappe.flags.in_test:
            frappe.db.commit()

        # Reload the document with fresh data
        self.reload()

        # Queue for processing
        return self.queue_processing()

    def mark_processing(self, stage=None):
        """Mark request as processing and update stage"""
        # A cancelled request must never be flipped back to Processing (#1709). The row
        # lock taken here is held until the pipeline's next commit, so a cancel cannot
        # slip in between this check and the write below.
        if self._locked_status() == "Cancelled":
            raise AccountCreationCancelled(_("Account creation request {0} was cancelled").format(self.name))

        # Use db_set to avoid validation and timestamp issues
        try:
            updates = {
                "status": "Processing",
                "processed_by": frappe.session.user,
            }
            if stage:
                updates["pipeline_stage"] = stage
            if not self.processing_started_at:
                updates["processing_started_at"] = now()

            # Update database directly to avoid validation race conditions
            for field, value in updates.items():
                frappe.db.set_value(self.doctype, self.name, field, value, update_modified=True)

            # Reload to get updated values
            self.reload()

            frappe.logger().info(
                f"Account creation request marked as processing: {self.name} (stage: {stage or 'unknown'})"
            )

        except NON_RESUMABLE_DB_ERRORS:
            # 1213/1205 reaches the caller unchanged, not as a ValidationError it cannot tell apart (#4437, #3002).
            raise
        except Exception as e:
            frappe.logger().error(f"Failed to mark request as processing: {str(e)}")
            frappe.throw(_("Failed to mark request as processing: {0}").format(str(e)))

    def mark_completed(self, user=None, employee=None):
        """Mark request as completed successfully.

        Returns True if the request is now Completed, False if it was cancelled in the
        meantime: the status then stays Cancelled (#1709) and only the user/employee that
        WERE created are recorded, so the operator can see what the cancel came too late for.
        """
        if self._locked_status() == "Cancelled":
            self._record_created_records_on_cancelled(user, employee)
            return False
        # Use db_set to avoid validation and timestamp issues during completion
        # This is safe because we're only updating status fields, not business logic
        try:
            updates = {
                "status": "Completed",
                "pipeline_stage": "Completed",
                "completed_at": now(),
                # A retried request completes with the failed attempt's error still set (#4490), as
                # retry_processing clears it. The pipeline writes its PARTIAL SUCCESS marker AFTER this call.
                "failure_reason": None,
            }
            if user:
                updates["created_user"] = user
            if employee:
                updates["created_employee"] = employee

            # Update database directly to avoid validation race conditions
            for field, value in updates.items():
                frappe.db.set_value(self.doctype, self.name, field, value, update_modified=True)

            # ALWAYS commit completion status - even during tests for proper status validation
            # This ensures test assertions can verify completion tracking
            frappe.db.commit()

            # Reload to get updated values
            self.reload()

            frappe.logger().info(f"Account creation request completed: {self.name}")
            return True

        except NON_RESUMABLE_DB_ERRORS:
            # 1213/1205 reaches the caller unchanged, not as a ValidationError it cannot tell apart (#4437, #3002).
            raise
        except Exception as e:
            frappe.logger().error(f"Failed to mark request as completed: {str(e)}")
            frappe.throw(_("Failed to mark request as completed: {0}").format(str(e)))

    def mark_failed(self, error_message, stage=None):
        """Mark request as failed with error details"""
        # Use db_set to avoid validation and timestamp issues during failure marking
        # This is critical for error handling - we must succeed even if source record is gone
        try:
            # Never overwrite a cancel (and its reason) with a late pipeline error (#1709).
            # Inside the try so a lock timeout cannot mask the original error being handled.
            if self._locked_status() == "Cancelled":
                frappe.logger().info(f"Not marking cancelled request {self.name} as failed: {error_message}")
                return

            updates = {
                "status": "Failed",
                "failure_reason": str(error_message)[:1000],  # Truncate to avoid DB field limits
            }
            if stage:
                updates["pipeline_stage"] = stage

            # Update database directly to avoid validation race conditions
            for field, value in updates.items():
                frappe.db.set_value(self.doctype, self.name, field, value, update_modified=True)

            # ALWAYS commit failure status - even during tests for proper error handling validation
            # This ensures test assertions can verify failure tracking
            frappe.db.commit()

            # Reload to get updated values
            self.reload()

            frappe.logger().error(f"Account creation request failed: {self.name} - {error_message}")
            # frappe.logger() reaches only logs/frappe.log, which nobody reads (#2066). The Error Log
            # row is written after the commit above, so it never leaves the failure status unsaved.
            frappe.log_error(
                title=f"Account Creation Request failed: {self.name}",
                message=(
                    f"Request {self.name} ({self.request_type} {self.source_record}) failed at stage "
                    f"{stage or 'unknown'}: {error_message}"
                ),
            )

        except Exception as e:
            # Critical: If we can't even mark as failed, log to error log
            frappe.logger().critical(
                f"CRITICAL: Failed to mark request {self.name} as failed: {str(e)}. "
                f"Original error: {error_message}"
            )
            frappe.log_error(
                f"Failed to mark ACR as failed: {str(e)}\nOriginal error: {error_message}",
                "Critical ACR Failure Marking Error",
            )

    def _locked_status(self):
        """Current status read from the DB under a row lock, never from this in-memory copy."""
        return frappe.db.get_value(self.doctype, self.name, "status", for_update=True)

    def _record_created_records_on_cancelled(self, user, employee):
        updates = {
            field: value
            for field, value in {"created_user": user, "created_employee": employee}.items()
            if value
        }
        if not updates:
            return
        frappe.db.set_value(self.doctype, self.name, updates, update_modified=True)
        frappe.db.commit()

    @frappe.whitelist()
    @critical_api(operation_type=OperationType.ADMIN)
    def cancel_request(self, reason=None):
        """Cancel an account creation request.

        The pipeline honours Cancelled (#1709). Note a job already past its last
        ``mark_processing`` check can still finish: see AccountCreationManager.
        """
        # One locked (current, not snapshot) read of both fields: the decision and the
        # error we must keep come from the DB, not from this possibly stale copy.
        row = frappe.db.get_value(
            self.doctype, self.name, ["status", "failure_reason"], for_update=True, as_dict=True
        )
        if row.status == "Completed":
            frappe.throw(_("Cannot cancel completed request"))
        if row.status == "Cancelled":
            frappe.throw(_("Request is already cancelled"))

        updates = {"status": "Cancelled"}
        # Keep the original error: it is the diagnostic (#1710). The cancel reason goes
        # to a comment then; with no error to protect it stays in failure_reason.
        if reason and not row.failure_reason:
            updates["failure_reason"] = f"Cancelled: {reason}"

        # A plain write, not save(): after a blocked FOR UPDATE a reload() would read the
        # REPEATABLE READ snapshot and save() would then fail TimestampMismatchError
        # against the real row when the job committed meanwhile.
        modified = now()
        frappe.db.set_value(self.doctype, self.name, updates, modified=modified)
        self.update(updates)
        self.modified = modified
        if reason and row.failure_reason:
            self.add_comment("Info", _("Cancelled: {0}").format(reason))

        frappe.logger().info(f"Account creation request cancelled: {self.name}")


@frappe.whitelist(methods=["POST"])
def cancel_account_creation_request(request_name: str, reason: str | None = None):
    """Dashboard entry point: cancel through ``cancel_request`` so the original error is kept."""
    request = frappe.get_doc("Account Creation Request", request_name)
    request.check_permission("write")
    request.cancel_request(reason=reason)
    return {"success": True, "status": "Cancelled"}


@frappe.whitelist(methods=["POST"])
def queue_account_creation_request(request_name: str):
    """Dashboard entry point: queue through ``queue_processing`` (status guarded, enqueued)."""
    request = frappe.get_doc("Account Creation Request", request_name)
    request.check_permission("write")
    return request.queue_processing()


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def get_pending_requests():
    """Get pending account creation requests for admin dashboard"""
    if not frappe.has_permission("Account Creation Request", "read"):
        frappe.throw(_("Insufficient permissions"))

    return frappe.get_all(
        "Account Creation Request",
        filters={"status": ["in", ["Requested", "Failed"]]},
        fields=[
            "name",
            "request_type",
            "email",
            "full_name",
            "status",
            "failure_reason",
            "retry_count",
            "creation",
            "priority",
        ],
        order_by="priority desc, creation desc",
    )


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def bulk_queue_requests(request_names):
    """Queue multiple account creation requests for processing"""
    import html
    import json

    if not frappe.has_permission("Account Creation Request", "write"):
        frappe.throw(_("Insufficient permissions"))

    # Handle HTML entity encoding from frontend
    if isinstance(request_names, str):
        unescaped = html.unescape(request_names)
        try:
            request_names = json.loads(unescaped)
        except json.JSONDecodeError:
            # Try stripping outer quotes if double-encoded
            cleaned = unescaped.strip('"').strip("'")
            try:
                request_names = json.loads(cleaned)
            except json.JSONDecodeError:
                frappe.throw(_("Invalid request_names format"))

    queued_count = 0
    errors = []

    # Flag a bulk operation so nested queue_processing() calls are not rate limited
    # individually. #2577: restore the caller's value (the #2559 endpoints already set it), not False.
    with restored_flags("bulk_account_creation"):
        frappe.flags.bulk_account_creation = True
        for name in request_names:
            try:
                doc = frappe.get_doc("Account Creation Request", name)

                # Validate status
                if doc.status != "Requested":
                    errors.append(f"{name}: Cannot queue (status: {doc.status})")
                    continue

                doc.queue_processing()
                queued_count += 1
            except Exception as e:
                errors.append(f"{name}: {str(e)}")

    return {
        "success": len(errors) == 0,
        "queued_count": queued_count,
        "total_requested": len(request_names),
        "error_count": len(errors),
        "errors": errors[:20] if errors else [],
    }


@frappe.whitelist()
@high_security_api(operation_type=OperationType.REPORTING)
def get_request_statistics():
    """Get statistics for account creation requests dashboard"""
    if not frappe.has_permission("Account Creation Request", "read"):
        frappe.throw(_("Insufficient permissions"))

    stats = frappe.db.sql(
        """
        SELECT
            status,
            COUNT(*) as count
        FROM `tabAccount Creation Request`
        WHERE creation >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)
        GROUP BY status
    """,
        as_dict=True,
    )

    return stats
