"""
Secure Operations Framework
==========================

Implements proper security patterns for document operations that require elevated permissions.
This corrects the fundamental flaws identified in the original secure context manager approach.

Key Security Principles:
1. EXPLICIT permission validation before any operation
2. Minimal privilege escalation scope
3. Comprehensive audit trail
4. Proper error handling and rollback
5. Document state management to prevent corruption

Usage:
    from verenigingen.utils.secure_operations import secure_document_operation

    # For document creation
    result = secure_document_operation(
        operation="create",
        doc=customer_doc,
        justification="Member customer creation during onboarding",
        required_permissions=["Customer:create"]
    )

    # For document updates
    result = secure_document_operation(
        operation="save",
        doc=member_doc,
        justification="Member update after customer creation",
        required_permissions=["Member:write"]
    )
"""

# =============================================================================
# Impersonation Stack - Prevents nested impersonation attacks
# =============================================================================
# Thread-local storage for tracking active impersonations
import math
import threading
import time
from contextlib import contextmanager
from typing import Dict, List

import frappe
from frappe import _
from frappe.utils import cint, get_datetime, now_datetime

from verenigingen.utils.constants import Roles
from verenigingen.utils.error_handling import (
    ConfigurationError,
    sanitize_audit_details,
)
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout

_impersonation_stack = threading.local()


def _get_impersonation_stack() -> list:
    """Get the current thread's impersonation stack."""
    if not hasattr(_impersonation_stack, "stack"):
        _impersonation_stack.stack = []
    return _impersonation_stack.stack


def _is_nested_impersonation() -> bool:
    """Check if we're already in an impersonation context."""
    return len(_get_impersonation_stack()) > 0


# =============================================================================
# Observability Metrics
# =============================================================================
# Simple counters for monitoring - can be exported to Prometheus/StatsD

_metrics = threading.local()


def _get_metrics() -> dict:
    """Get thread-local metrics counters."""
    if not hasattr(_metrics, "counters"):
        _metrics.counters = {
            "retries": 0,
            "impersonations": 0,
            "bypass_used": 0,
            "escalation_denied": 0,
            "bypass_denied": 0,
            "system_operation": 0,
        }
    return _metrics.counters


def increment_metric(name: str, value: int = 1):
    """Increment a metric counter and log it."""
    counters = _get_metrics()
    if name in counters:
        counters[name] += value
        # Log for observability tools that scrape logs
        frappe.logger("verenigingen.secure_ops.metrics").info(
            f"METRIC:{name}={counters[name]} increment={value}"
        )


# =============================================================================
# Security Configuration
# =============================================================================

# Roles allowed to trigger system user escalation
# These roles represent trusted internal staff who can request elevated operations
ESCALATION_ALLOWED_ROLES = frozenset(
    [
        Roles.SYSTEM_MANAGER,
        Roles.VERENIGINGEN_ADMIN,
        Roles.VERENIGINGEN_STAFF,
        "Verenigingen Treasurer",
    ]
)

# Roles allowed to use bypass_validations parameter
# This is more restrictive than escalation - only technical staff who understand
# the security implications should be allowed to bypass validations
BYPASS_VALIDATION_ALLOWED_ROLES = frozenset(
    [
        Roles.SYSTEM_MANAGER,
    ]
)

# Minimum justification length for audit compliance
MIN_JUSTIFICATION_LENGTH = 10

# Maximum justification length to prevent abuse
MAX_JUSTIFICATION_LENGTH = 500


def verify_document_integrity(doc, bypass_validations: List[str] = None) -> List[str]:
    """
    Verify document integrity after a save operation that used bypass_validations.

    This function checks for common integrity issues that might have been
    introduced by bypassing validations, such as broken links.

    Args:
        doc: Document that was saved with bypass
        bypass_validations: List of validations that were bypassed

    Returns:
        List of integrity violation messages (empty if document is valid)
    """
    violations = []

    if not bypass_validations:
        return violations

    known_links = {}

    def _link_exists(doctype, name):
        # Rows of one table mostly repeat the same links: look each one up once (#4655).
        if (doctype, name) not in known_links:
            known_links[doctype, name] = bool(frappe.db.exists(doctype, name))
        return known_links[doctype, name]

    try:
        # If link validation was bypassed, verify links are actually valid
        if "link_validation" in bypass_validations:
            # Check all Link fields in the document
            meta = frappe.get_meta(doc.doctype)
            for df in meta.get_link_fields():
                field_value = doc.get(df.fieldname)
                if field_value:
                    # Verify the linked document exists
                    if not _link_exists(df.options, field_value):
                        violations.append(
                            f"Broken link in {df.fieldname}: {df.options} '{field_value}' does not exist"
                        )

            # Check child tables for broken links
            for df in meta.get_table_fields():
                child_table = doc.get(df.fieldname) or []
                child_meta = frappe.get_meta(df.options)
                for i, row in enumerate(child_table):
                    for child_df in child_meta.get_link_fields():
                        field_value = row.get(child_df.fieldname)
                        if field_value:
                            if not _link_exists(child_df.options, field_value):
                                violations.append(
                                    f"Broken link in {df.fieldname}[{i}].{child_df.fieldname}: "
                                    f"{child_df.options} '{field_value}' does not exist"
                                )

        if violations:
            frappe.logger().warning(
                f"INTEGRITY_VIOLATION: Document {doc.doctype}:{doc.name} has {len(violations)} "
                f"integrity issues after bypass: {violations}"
            )

    except NON_RESUMABLE_DB_ERRORS:
        # 1213 rolled the transaction back, 1205 left it half-applied (transaction_errors.py):
        # reporting either as an "integrity violation" lets the caller carry on over that state.
        raise
    except Exception as e:
        frappe.logger().error(f"Error during integrity verification: {e}")
        violations.append(f"Integrity verification failed: {str(e)}")

    return violations


def validate_justification(justification: str, operation: str) -> str:
    """
    Validate and sanitize justification string for audit compliance.

    Args:
        justification: The justification string to validate
        operation: Operation name for error messages

    Returns:
        Sanitized justification string

    Raises:
        frappe.ValidationError: If justification is invalid
    """
    if not justification:
        raise frappe.ValidationError(_("Justification is required for operation '{0}'").format(operation))

    # Strip whitespace
    justification = justification.strip()

    if len(justification) < MIN_JUSTIFICATION_LENGTH:
        raise frappe.ValidationError(
            _("Justification must be at least {0} characters for operation '{1}'").format(
                MIN_JUSTIFICATION_LENGTH, operation
            )
        )

    if len(justification) > MAX_JUSTIFICATION_LENGTH:
        # Truncate with indicator rather than rejecting
        justification = justification[: MAX_JUSTIFICATION_LENGTH - 3] + "..."
        frappe.logger().warning(
            f"Justification truncated to {MAX_JUSTIFICATION_LENGTH} chars for operation {operation}"
        )

    return justification


class PermissionCheckError(frappe.PermissionError):
    """The permission check itself broke; this is NOT a denial (#857).

    Raised by validate_permissions() so secure_document_operation() records
    "could not determine" (Error Log, success=False, no escalation attempt)
    instead of treating the failure as an ordinary "user lacks permission",
    which would route into the system-user escalation branch.
    """


def _permission_check_error_message(check: str, user: str, error: Exception) -> str:
    """Body of the Error Log row for a permission CHECK that errored (#857).

    frappe.logger() output is not read anywhere (file handler only), so a
    transient DB error looked identical to a legitimate "no". The handlers call
    frappe.log_error themselves (keyword form) and still fail closed.
    """
    return f"Check: {check}\nUser: {user}\nError: {error!r}\n\n{frappe.get_traceback()}"


def can_request_system_escalation(user: str = None) -> bool:
    """
    Check if the specified user is allowed to request system user escalation.

    This prevents unprivileged users from triggering operations that would
    run with elevated system user permissions.

    Args:
        user: Username to check (defaults to current session user)

    Returns:
        True if user can request escalation, False otherwise
    """
    if user is None:
        user = frappe.session.user

    # Administrator can always escalate (but won't be used as fallback anymore)
    if user == "Administrator":
        return True

    try:
        user_roles = set(frappe.get_roles(user))
        return bool(user_roles & ESCALATION_ALLOWED_ROLES)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        # Fail closed (never grants), but record that the check broke (#857).
        frappe.log_error(
            title="Permission check errored: can_request_system_escalation",
            message=_permission_check_error_message("can_request_system_escalation", user, e),
        )
        return False


def can_use_bypass_validations(user: str = None) -> bool:
    """
    Check if the specified user is allowed to use bypass_validations.

    This is more restrictive than escalation permissions - only technical staff
    who understand the security implications of bypassing validations should be
    allowed to use this feature.

    Args:
        user: Username to check (defaults to current session user)

    Returns:
        True if user can use bypass_validations, False otherwise. A check that
        itself errors also returns False (fail closed) and is recorded in the
        Error Log (#857); secure_document_operation() calls this outside its
        try block, so there an errored check surfaces as the ordinary "no
        permission to bypass" refusal.
    """
    if user is None:
        user = frappe.session.user

    # Administrator can always bypass validations
    if user == "Administrator":
        return True

    try:
        user_roles = set(frappe.get_roles(user))
        return bool(user_roles & BYPASS_VALIDATION_ALLOWED_ROLES)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        # Fail closed (never grants), but record that the check broke (#857).
        frappe.log_error(
            title="Permission check errored: can_use_bypass_validations",
            message=_permission_check_error_message("can_use_bypass_validations", user, e),
        )
        return False


# Text marker a duplicate-key failure carries in the formatted error string
# secure_document_operation() records on SecureOperationResult (see the
# `except Exception` handler below: `result.add_error(f"Operation failed:
# {str(e)}")`). That handler swallows EVERY exception it isn't explicitly told
# to re-raise -- including frappe.DuplicateEntryError / frappe.
# UniqueValidationError from a real create-time race -- and reports
# success=False instead. A caller written as `except (DuplicateEntryError,
# frappe.UniqueValidationError):` around a secure_document_operation() call
# therefore never reaches that except clause (#1336; the pattern was first
# found and fixed one call site at a time in bank_transaction_creator.py,
# #1267). Since the original exception object never leaves this function, a
# caller that needs to recover from the race must match on this formatted
# text instead of isinstance.
#
# Only "Duplicate entry" is actually load-bearing: both DuplicateEntryError
# and UniqueValidationError are raised as `ExceptionClass(doctype, name,
# inner_exc)`, so `str(e)` renders as the plain tuple repr
# `('DocType', 'name', IntegrityError(1062, "Duplicate entry '...' for key
# '...'"))` -- the exception CLASS NAME never appears in that text. The
# MariaDB IntegrityError nested inside is where "Duplicate entry" comes from.
# Confirmed 2026-09-25 by raising both exception types directly and reading
# str(e): neither produced the literal substring "DuplicateEntryError" or
# "UniqueValidationError". An earlier version of this tuple carried those two
# strings as markers too, on the (wrong) assumption that they would appear;
# they never matched anything and were pure dead weight.
DUPLICATE_KEY_ERROR_MARKERS = ("Duplicate entry",)


def is_duplicate_key_error(error_text: str) -> bool:
    """True if a secure_document_operation() failure was a swallowed
    duplicate-key violation rather than some other failure. Pass
    `"; ".join(result.errors)` (or any string containing the recorded error)
    from a `result.success is False` branch."""
    return any(marker in error_text for marker in DUPLICATE_KEY_ERROR_MARKERS)


class SecureOperationResult:
    """Result object for secure operations"""

    def __init__(self, success: bool, operation_id: str):
        self.success = success
        self.operation_id = operation_id
        self.errors = []
        self.warnings = []
        self.audit_trail = []
        self.doc_name = None
        self.document = None  # Add document reference
        self.duration = 0.0
        # See #385: on a failure, `success=False` alone cannot tell a caller
        # whether nothing was persisted (safe to retry) from a write that
        # already landed (e.g. submit flips docstatus to 1, then a
        # downstream hook like GL posting throws). These are populated only
        # on the failure path -- None/False mean "not applicable", not
        # "clean failure" -- so a caller must check `success` first.
        #
        # SCOPE: a DOCSTATUS transition (submit 0->1, cancel 1->2), a create
        # whose row now exists (#861), or a save whose `modified` stamp moved
        # (#861), read from the SAME, still-open transaction -- i.e. "written
        # in this transaction", not "committed" (a caller whose own exception
        # handler rolls back, e.g. via frappe.throw, makes this moot). Child
        # rows written without moving the parent's `modified` are not seen.
        self.persisted_docstatus = None
        self.partial_write = False

    @property
    def doc(self):
        """Loud-fail guard against the colloquial typo.

        The canonical attribute is `.document`. Several callers historically
        wrote `.doc`, which silently raised AttributeError that broad
        except-blocks swallowed (notably in the former web_form/donation_form and the
        Mollie chargeback webhook handler). Surfaces the typo at the call
        site so future regressions can't hide.
        """
        raise AttributeError(
            "SecureOperationResult has no attribute 'doc' — use '.document'. "
            "See verenigingen/utils/secure_operations.py:291."
        )

    def add_error(self, message: str):
        self.errors.append(message)
        self.success = False

    def add_warning(self, message: str):
        self.warnings.append(message)

    def add_audit_entry(self, operation: str, doc_type: str, doc_name: str, details: Dict = None):
        # Sanitize details to remove PII and sensitive data
        sanitized_details = sanitize_audit_details(details) if details else {}

        entry = {
            "timestamp": now_datetime(),
            "operation": operation,
            "doc_type": doc_type,
            "doc_name": doc_name,
            "details": sanitized_details,
            "user": frappe.session.user,
            "operation_id": self.operation_id,
        }
        self.audit_trail.append(entry)

        # Log for system monitoring (doc_name may contain PII, but this goes to
        # application logs which are access-controlled, not user-visible)
        frappe.logger().info(
            f"SECURE_OPERATION_AUDIT: {operation} {doc_type}:{doc_name} "
            f"by {frappe.session.user} [{self.operation_id}]"
        )


def _snapshot_link_values(doc) -> list:
    """(row, fieldname, value) for every non-empty Link/Dynamic Link value on doc and its child rows.

    Frappe's get_invalid_links() does setattr(row, fieldname, None) for a link it cannot find
    BEFORE reporting it, so after a failed save the in-memory dead reference is already gone (#1789).
    """
    snapshot = []
    for row in [doc, *doc.get_all_children()]:
        for df in row.meta.get_link_fields() + row.meta.get("fields", {"fieldtype": ("=", "Dynamic Link")}):
            if row.get(df.fieldname):
                snapshot.append((row, df.fieldname, row.get(df.fieldname)))
    return snapshot


# The ONLY dead Link value the update_child_table link_validation bypass tolerates (#1789):
# a Chapter Membership History row whose chapter was deleted. Widening this set persists every
# additional dead reference as written, so it is a design decision (#1844), not a text tweak.
_TOLERATED_DEAD_LINKS = {("Chapter Membership History", "chapter_name")}


def _classify_dead_links(snapshot: list) -> tuple:
    """(tolerated, refused) dead links among the pre-save snapshot, judged from the data itself.

    Frappe's LinkValidationError text is not a usable signal: it is translated per user language
    ("Kon Rij #90: Hoofdstuk: X niet vinden") and lists the parent's dead links before the rows'.
    A Dynamic Link whose doctype field is empty is the "Reference DocType must be set first" shape
    and counts as tolerated, as before; any other dead link is tolerated only if listed above.
    """
    tolerated, refused = [], []
    for row, fieldname, value in snapshot:
        df = row.meta.get_field(fieldname)
        if df.fieldtype == "Dynamic Link":
            linked_doctype = row.get(df.options)
            if not linked_doctype:
                tolerated.append((row, fieldname))
                continue
        else:
            linked_doctype = df.options
        if not linked_doctype or not frappe.db.exists("DocType", linked_doctype):
            refused.append((row, fieldname))
            continue
        if frappe.get_meta(linked_doctype).issingle or frappe.get_meta(linked_doctype).get("is_virtual"):
            continue
        if frappe.db.exists(linked_doctype, value):
            continue
        key = (row.doctype, fieldname)
        (tolerated if key in _TOLERATED_DEAD_LINKS else refused).append((row, fieldname))
    return tolerated, refused


def _link_error_is_within_bypass_scope(error, snapshot: list) -> bool:
    """True when the failed save was caused by dead links and EVERY dead link is tolerated.

    One dead link outside the tolerated set (the parent's own, a board row's) refuses the whole
    retry, whatever order Frappe listed them in. Fails closed: no dead link found -> refuse.
    """
    tolerated, refused = _classify_dead_links(snapshot)
    if refused or not tolerated:
        return False
    # EXACT types: Frappe raises TimestampMismatchError / DocumentLockedError (ValidationError
    # subclasses) BEFORE it validates links, and retrying those would overwrite a newer save.
    if type(error) is frappe.LinkValidationError:
        return True
    return type(error) is frappe.ValidationError and any(
        row.meta.get_field(fieldname).fieldtype == "Dynamic Link" for row, fieldname in tolerated
    )


def _restore_blanked_links(snapshot: list) -> None:
    """Put back the link values Frappe blanked while reporting them, so an ignore_links retry saves
    the legacy reference as it was instead of an empty (Mandatory-failing, or silently NULLed) field."""
    for row, fieldname, value in snapshot:
        if not row.get(fieldname):
            row.set(fieldname, value)


def _execute_document_operation(
    doc,
    operation: str,
    bypass_validations: List[str] = None,
    justification: str = "",
    ignore_permissions: bool = False,
):
    """
    Execute the correct document operation method

    Frappe documents have different method names than the operation strings.
    This function maps operations to the correct document methods.

    Args:
        doc: Document to operate on
        operation: Operation string ("create", "save", "submit", etc.)
        bypass_validations: List of validations to bypass (e.g., ["link_validation"])
        justification: Business justification for the operation
        ignore_permissions: When True, skip Frappe's DocPerm check on the underlying
            write (system-level operations only — see secure_document_operation's
            system_operation mode). Business rules / controller validate() still run.
    """
    operation = operation.lower()

    # System-level writes bypass DocPerm on the underlying operation. Set the flag
    # once so every branch below (insert/save/submit/cancel/delete) honours it.
    if ignore_permissions:
        doc.flags.ignore_permissions = True

    if operation in ["create", "insert"]:
        doc.insert()
    elif operation in ["save", "update"]:
        # Flags like ignore_version should already be set by caller if needed
        # Just call save() and let Frappe respect the flags

        # Monitoring/tracking doctypes tolerate stale reads and can retry a few
        # times on a concurrent-update conflict. The Bulk Operation Tracker's hot
        # per-batch path no longer uses save() (atomic SQL — issue #172), so the
        # previous 10-retry / 32s-cap backoff is gone: holding a row lock across a
        # multi-second sleep is what pushed OTHER writers past
        # innodb_lock_wait_timeout and produced (1205) errors. A short, bounded
        # retry is enough for the remaining single writes (start/complete/mark_failed).
        tolerant = doc.doctype in ["Bulk Operation Tracker", "API Audit Log"]
        max_retries = 3 if tolerant else 5
        retry_count = 0

        while retry_count <= max_retries:
            try:
                doc.save()
                break  # Success - exit retry loop
            except frappe.TimestampMismatchError as e:
                retry_count += 1
                increment_metric("retries")  # Track retry attempts for observability

                if not tolerant:
                    # For critical documents, re-raise immediately with context
                    raise frappe.ValidationError(
                        f"Document {doc.doctype} {doc.name} was modified by another process. "
                        f"Please reload and try again."
                    ) from e

                if retry_count > max_retries:
                    frappe.logger().error(
                        f"Max retries ({max_retries}) exceeded for {doc.doctype} {doc.name} "
                        f"due to persistent timestamp conflicts"
                    )
                    raise frappe.ValidationError(
                        f"Document {doc.doctype} {doc.name} has persistent concurrent update conflicts. "
                        f"Failed after {max_retries} retry attempts."
                    ) from e

                frappe.logger().warning(
                    f"Timestamp mismatch on {doc.doctype} {doc.name} (attempt {retry_count}/{max_retries}) "
                    f"during concurrent updates, reloading and retrying"
                )
                try:
                    doc.reload()
                except NON_RESUMABLE_DB_ERRORS:
                    # Not "could not be reloaded": the transaction is gone (1213) or half-applied
                    # (1205), and wrapping it into a ValidationError becomes success=False.
                    raise
                except Exception as reload_error:
                    frappe.logger().error(
                        f"Failed to reload {doc.doctype} {doc.name} after timestamp mismatch: {reload_error}"
                    )
                    raise frappe.ValidationError(
                        f"Document {doc.doctype} {doc.name} could not be reloaded after concurrent update"
                    ) from reload_error

                # Short, bounded backoff with jitter — capped so no writer holds a
                # lock long enough to time out other writers (issue #172).
                import random
                import time

                base_delay = min(2 ** (retry_count - 1), 2)  # cap at 2s
                sleep_time = base_delay + random.uniform(0, 0.5 * base_delay)  # <= 3s
                frappe.logger().info(
                    f"Waiting {sleep_time:.1f}s before retry {retry_count}/{max_retries} for {doc.doctype} {doc.name}"
                )
                time.sleep(sleep_time)
    elif operation == "update_child_table":
        # Specialized operation for child table updates that need to bypass
        # specific problematic validations while maintaining security

        # SECURITY: Only skip version control for data updates (not structural changes)
        doc.flags.ignore_version = True

        # SECURITY: Instead of blanket ignore_links, we'll catch and handle
        # specific link validation errors for known problematic fields
        link_values = _snapshot_link_values(doc)
        try:
            doc.save()
        except (frappe.LinkValidationError, frappe.ValidationError) as e:
            error_msg = str(e)
            # Check if this is a link validation error that should be bypassed
            is_link_validation_error = _link_error_is_within_bypass_scope(e, link_values)

            if is_link_validation_error:
                # Check if link validation bypass is explicitly allowed
                if bypass_validations and "link_validation" in bypass_validations:
                    # Temporarily bypass links for this specific case with monitoring
                    try:
                        doc.flags.ignore_links = True
                        _restore_blanked_links(link_values)

                        # CRITICAL: Reload the current modified timestamp from DB
                        # The first save attempt updated the DB timestamp, so we need to reload it
                        # before retry. Frappe's set_user_and_timestamp() will then use this current
                        # value instead of the stale one, preventing timestamp mismatch errors.
                        current_modified = frappe.db.get_value(doc.doctype, doc.name, "modified")
                        if current_modified:
                            doc.modified = current_modified
                            # Also update doc_before_save if it exists to prevent other conflicts
                            if hasattr(doc, "_doc_before_save") and doc._doc_before_save:
                                doc._doc_before_save.modified = current_modified

                        frappe.logger().warning(f"SECURITY: Bypassing link validation: {error_msg}")
                        frappe.logger().info(
                            f"SECURITY AUDIT: Link validation bypassed for {doc.doctype} {doc.name} "
                            f"- User: {frappe.session.user} - Justification: {justification}"
                        )
                        doc.save()
                    finally:
                        # Always clear the flag, even if save fails
                        doc.flags.ignore_links = False
                else:
                    # Re-raise if bypass not explicitly allowed
                    frappe.logger().error("SECURITY: Link validation bypass denied - not in allowed bypasses")
                    raise
            else:
                # Re-raise for other validation errors
                raise
    elif operation == "submit":
        doc.submit()
    elif operation == "cancel":
        doc.cancel()
    elif operation == "delete":
        doc.delete()
    else:
        # Fallback to direct method call for unknown operations
        operation_func = getattr(doc, operation)
        operation_func()


def validate_permissions(doc, operation: str, required_permissions: List[str] = None) -> bool:
    """
    Validate that current user has required permissions for operation

    Args:
        doc: Document to operate on
        operation: Operation type (create, save, delete, etc.)
        required_permissions: List of specific permissions to check

    Returns:
        bool: True if permissions are sufficient, False if denied

    Raises:
        PermissionCheckError: the check itself errored (not a denial)
    """
    try:
        # Standard Frappe permission check for the operation
        operation_map = {
            "create": "create",
            "insert": "create",
            "save": "write",
            "update": "write",
            "update_child_table": "write",  # Child table updates require write permission
            "delete": "delete",
            "submit": "submit",
            "cancel": "cancel",
        }

        frappe_operation = operation_map.get(operation.lower(), "read")

        # Check basic DocType permission
        if not frappe.has_permission(doc.doctype, frappe_operation, doc):
            frappe.logger().warning(
                f"Permission check failed: {frappe.session.user} lacks {frappe_operation} "
                f"permission for {doc.doctype}:{getattr(doc, 'name', 'new')}"
            )
            return False

        # Check any additional specific permissions
        if required_permissions:
            for perm in required_permissions:
                if ":" in perm:
                    doctype, perm_type = perm.split(":", 1)
                    # SECURITY FIX: Check DocType existence first
                    if not frappe.db.exists("DocType", doctype):
                        frappe.logger().warning(
                            f"Security validation failed: DocType '{doctype}' does not exist"
                        )
                        return False

                    # SECURITY FIX: Pass document context when checking permissions
                    # for the same DocType as the operation document. This ensures
                    # owner-based and document-specific permissions are respected.
                    perm_doc = doc if doctype == doc.doctype else None
                    if not frappe.has_permission(doctype, perm_type, doc=perm_doc):
                        frappe.logger().warning(
                            f"Specific permission check failed: {frappe.session.user} "
                            f"lacks {perm_type} permission for {doctype}"
                            f"{' (with doc context)' if perm_doc else ''}"
                        )
                        return False

        return True

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        # NOT a denial: raise so the caller cannot mistake "unknown" for "no"
        # and fall into the escalation branch. Still fail closed (#857).
        raise PermissionCheckError(
            _("Permission check for {0} on {1} could not be completed").format(operation, doc.doctype)
        ) from e


def get_system_user_for_operation(operation_context: str) -> str:
    """
    Get appropriate system user for the operation context.

    SECURITY: This function no longer falls back to Administrator.
    If creation_user is not properly configured, operations will fail
    with a clear error message rather than silently elevating to Administrator.

    Args:
        operation_context: Description of the operation requiring system privileges

    Returns:
        str: Username of system user to use

    Raises:
        ConfigurationError: If creation_user is not configured or invalid
    """
    try:
        settings = frappe.get_single("Verenigingen Settings")

        if not settings.creation_user:
            frappe.logger().error(
                f"SECURITY: creation_user not configured in Verenigingen Settings. "
                f"Operation '{operation_context}' cannot proceed with system privileges."
            )
            raise ConfigurationError(
                _(
                    "System user for automated operations is not configured. "
                    "Please set 'Creation User' in Verenigingen Settings."
                )
            )

        if not frappe.db.exists("User", settings.creation_user):
            frappe.logger().error(
                f"SECURITY: Configured creation_user '{settings.creation_user}' does not exist. "
                f"Operation '{operation_context}' cannot proceed."
            )
            raise ConfigurationError(
                _(
                    "Configured system user '{0}' does not exist. "
                    "Please update 'Creation User' in Verenigingen Settings."
                ).format(settings.creation_user)
            )

        user_doc = frappe.get_doc("User", settings.creation_user)
        if not user_doc.enabled:
            frappe.logger().error(
                f"SECURITY: Configured creation_user '{settings.creation_user}' is disabled. "
                f"Operation '{operation_context}' cannot proceed."
            )
            raise ConfigurationError(
                _(
                    "Configured system user '{0}' is disabled. "
                    "Please enable this user or update 'Creation User' in Verenigingen Settings."
                ).format(settings.creation_user)
            )

        return settings.creation_user

    except (ConfigurationError, *NON_RESUMABLE_DB_ERRORS):
        # Re-raise configuration errors without wrapping; a 1213/1205 is not a configuration
        # problem and must reach whoever owns the transaction boundary.
        raise
    except Exception as e:
        frappe.logger().error(f"SECURITY: Failed to get system user for operation '{operation_context}': {e}")
        raise ConfigurationError(
            _(
                "Could not determine system user for operation. "
                "Please check Verenigingen Settings configuration."
            )
        ) from e


@contextmanager
def secure_user_context_with_validation(target_user: str, operation_description: str):
    """
    Secure context manager that switches users WITH proper permission validation.

    This corrects the fundamental flaw in the original implementation by ensuring
    permission validation occurs within the secure context.

    Security Features:
    - Prevents nested impersonation attacks
    - Restores full session state (not just user)
    - Emits observability metrics
    - Comprehensive audit logging
    """
    operation_id = f"{operation_description}_{int(time.time() * 1000)}"
    original_user = frappe.session.user
    start_time = time.time()

    # SECURITY: Prevent nested impersonation attacks
    # Nested impersonation can lead to privilege confusion and audit trail issues
    if _is_nested_impersonation():
        current_stack = _get_impersonation_stack()
        frappe.logger().error(
            f"SECURITY: Nested impersonation attempt blocked. "
            f"Current stack: {current_stack}, attempted: {target_user} [{operation_id}]"
        )
        raise frappe.PermissionError(
            _("Nested impersonation is not allowed. Complete the current operation first.")
        )

    # Capture full session state for restoration
    original_session_data = {
        "user": frappe.session.user,
        "sid": getattr(frappe.session, "sid", None),
        "data": dict(frappe.session.data) if hasattr(frappe.session, "data") else {},
    }

    frappe.logger().info(
        f"SECURE_CONTEXT_START: {original_user} -> {target_user} "
        f"for {operation_description} [{operation_id}]"
    )

    # Track this impersonation in the stack
    impersonation_entry = {
        "original_user": original_user,
        "target_user": target_user,
        "operation_id": operation_id,
        "timestamp": time.time(),
    }
    _get_impersonation_stack().append(impersonation_entry)

    try:
        # Validate target user
        if not frappe.db.exists("User", target_user):
            raise frappe.ValidationError(f"Target user {target_user} does not exist")

        target_user_doc = frappe.get_doc("User", target_user)
        if not target_user_doc.enabled:
            raise frappe.ValidationError(f"Target user {target_user} is disabled")

        # Switch context
        frappe.set_user(target_user)

        # Emit impersonation metric
        increment_metric("impersonations")

        # Create result object for tracking
        result = SecureOperationResult(True, operation_id)

        yield result

    except Exception as e:
        frappe.logger().error(f"SECURE_CONTEXT_ERROR: {str(e)} [{operation_id}]")
        raise

    finally:
        # Always pop from impersonation stack
        stack = _get_impersonation_stack()
        if stack and stack[-1]["operation_id"] == operation_id:
            stack.pop()

        try:
            # Restore original user context
            frappe.set_user(original_session_data["user"])

            # Restore additional session data if it was present
            if original_session_data["sid"]:
                frappe.session.sid = original_session_data["sid"]

            duration = time.time() - start_time

            frappe.logger().info(
                f"SECURE_CONTEXT_END: Restored to {original_user} "
                f"after {duration * 1000:.1f}ms [{operation_id}]"
            )

        except Exception as restore_error:
            frappe.logger().critical(
                f"CRITICAL: Failed to restore user context: {restore_error} [{operation_id}]"
            )
            # Force session restoration
            frappe.session.user = original_session_data["user"]
            if original_session_data["sid"]:
                frappe.session.sid = original_session_data["sid"]


_FOLLOW_ON_FLAG = "authorised_follow_on_steps"


@contextmanager
def authorised_follow_on_steps():
    """Run the enclosed steps with permission checks bypassed, still AS the acting user (#1930).

    For the follow-on steps of an approval whose approver the caller has ALREADY authorised (dues schedule,
    membership invoice and its lazily created Item, account creation request): a chapter board approver may
    start them, but their own DocPerms refuse the individual writes. Maintainer ruling 2026-11-12: bypass the
    checks for exactly those steps; do NOT impersonate the configured Creation User (it holds no rights on
    these records). The session user, and so `owner`, stay the approver.

    This authorises nothing: the caller checks the approver BEFORE entering. The write sites that belong to
    those steps read `follow_on_ignore_permissions()`; `secure_document_operation` treats a call made inside
    the scope as a system_operation. The flag lives on the request's local flags and is restored in
    `finally`, so it never outlives the block (nested scopes restore the outer value).
    """
    flags = frappe.local.flags
    previous = flags.get(_FOLLOW_ON_FLAG)
    flags[_FOLLOW_ON_FLAG] = True
    try:
        yield
    finally:
        if previous is None:
            flags.pop(_FOLLOW_ON_FLAG, None)
        else:
            flags[_FOLLOW_ON_FLAG] = previous


def follow_on_ignore_permissions():
    """True inside `authorised_follow_on_steps`, else None (insert/save then keep their normal check)."""
    return True if frappe.local.flags.get(_FOLLOW_ON_FLAG) else None


def _read_persisted_docstatus_best_effort(doctype, name):
    """Best-effort read of a document's current DB docstatus, for the #385
    partial-write comparison. Raises ONLY the non-resumable DB errors (1213/1205,
    #2996): those mean the unit of work is dead or half-applied, and swallowing one
    here would let the caller report success=False and carry on. Anything else MUST
    NOT raise: this is a diagnostic signal,
    not the operation itself, and a caller can legitimately pass a doc whose
    `.doctype`/`.name` are not real strings (a test double standing in for a
    real document -- see test_setup_password_policy_new, which regressed
    exactly this way against a MagicMock). Real Singles are fine here
    (measured: frappe.db.exists("System Settings", "System Settings") and
    get_value(..., "docstatus") both behave normally, docstatus reads 0) --
    this guard is for non-document inputs, not Singles specifically.

    Returns None when the row cannot be determined to exist or read (missing
    doctype/name, DocType not registered, a mock, or any other failure).
    """
    if not isinstance(doctype, str) or not name:
        return None
    try:
        if not frappe.db.exists(doctype, name):
            return None
        return frappe.db.get_value(doctype, name, "docstatus")
    except NON_RESUMABLE_DB_ERRORS:
        # 1213 rolled the transaction back; 1205 left it half-applied (transaction_errors.py).
        # Either way returning None would let the caller's failure handler report
        # success=False and carry on over discarded or partial state (#2996).
        raise
    except Exception:  # swallow-ok: best-effort
        return None


def _read_persisted_modified_best_effort(doctype, name):
    """Best-effort read of a row's DB `modified` stamp (#861), or None when the row
    is absent / unreadable / a Single. Same contract as
    _read_persisted_docstatus_best_effort: re-raises only the non-resumable DB errors."""
    if not isinstance(doctype, str) or not name:
        return None
    try:
        return frappe.db.get_value(doctype, name, "modified")
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception:  # swallow-ok: best-effort diagnostic
        return None


def _persisted_creation_matches(doc):
    """True when the DB row `doc` names carries the `creation` stamp this doc was given (#861)."""
    try:
        persisted = frappe.db.get_value(doc.doctype, doc.name, "creation") if doc.name else None
        return persisted is not None and get_datetime(persisted) == get_datetime(doc.creation)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception:  # swallow-ok: best-effort diagnostic
        return False


def secure_document_operation(
    operation: str,
    doc,
    justification: str,
    required_permissions: List[str] = None,
    allow_system_user: bool = True,
    validate_business_rules: bool = True,
    bypass_validations: List[str] = None,
    system_operation: bool = False,
) -> SecureOperationResult:
    """
    Perform a document operation with proper security validation

    This is the CORRECTED secure operation pattern that includes:
    1. Explicit permission validation
    2. Proper audit trail
    3. Error handling and rollback
    4. Document state management
    5. Justification validation for audit compliance
    6. Role-based escalation gating
    7. Role-based bypass_validations gating

    Args:
        operation: Operation to perform ("create", "save", "delete", etc.)
        doc: Document to operate on
        justification: Business justification for the operation (min 10 chars required)
        required_permissions: Additional permissions to validate
        allow_system_user: Whether to fall back to system user if current user lacks permissions
        validate_business_rules: Whether to validate business rules before operation
        bypass_validations: List of validations to bypass (e.g., ["link_validation"]).
            SECURITY: Only System Manager and Verenigingen System Administrator roles
            can use this parameter.
        system_operation: When True, treat this as a SYSTEM-LEVEL write that is NOT the
            acting user's discretionary operation — an audit sink, event log, hook, or
            background-job bookkeeping record that must be written regardless of who
            triggered it. The acting user's DocPerm check is skipped and the underlying
            write runs with ignore_permissions, while the justification is still
            validated/recorded and the operation is audited with
            permission_source="system_operation". Content MUST be system-constructed
            (never raw user input) so there is no forgery surface. Do NOT use this for
            user-facing discretionary operations — use the normal permission/escalation
            path for those. Mutually exclusive with the allow_system_user escalation
            path (this bypasses it entirely).

    Returns:
        SecureOperationResult with success status and audit information. On a
        failure (success=False), check `.partial_write` and
        `.persisted_docstatus` before treating it as a clean no-op: an
        operation whose docstatus changed despite failing (e.g. a submit that
        flipped docstatus to 1 before a downstream hook raised) sets
        `partial_write=True` and `persisted_docstatus` to the value read back
        from the DB in the still-open transaction, distinguishing it from a
        failure that left docstatus unchanged (see #385). A failed create
        whose row now exists, or a failed save whose row's `modified` stamp
        moved, also sets `partial_write=True` (#861). Child-table-only writes
        that do not move the parent's `modified` are not detected.

    Raises:
        frappe.ValidationError: If justification is invalid
        frappe.PermissionError: If user cannot request escalation or bypass_validations
        ConfigurationError: If system user is not properly configured
    """
    # Inside authorised_follow_on_steps (#1930) the caller was already authorised: a system_operation.
    system_operation = system_operation or bool(follow_on_ignore_permissions())
    operation_id = f"{operation}_{doc.doctype}_{int(time.time() * 1000)}"
    start_time = time.time()
    original_user = frappe.session.user
    # See #385: snapshot the docstatus the document carried BEFORE the
    # operation, so a failure handler can tell "nothing changed" from
    # "the write partially landed" by comparing against what actually
    # persisted. Read from the DB when the row already exists rather than
    # trusting doc.docstatus in memory -- an in-memory doc can be stale
    # (loaded earlier, reloaded elsewhere, or mutated by the caller without
    # saving), which would otherwise skew the comparison in either direction.
    # This read is best-effort (see _read_persisted_docstatus_best_effort) and
    # runs BEFORE the try/except below, so it must never itself raise.
    pre_operation_docstatus = _read_persisted_docstatus_best_effort(
        getattr(doc, "doctype", None), getattr(doc, "name", None)
    )
    # #861: whether the row existed (and when it was last written) BEFORE the
    # operation, so a failed create/save whose row landed is detectable even
    # though docstatus never moved.
    row_existed_before = pre_operation_docstatus is not None
    pre_operation_modified = _read_persisted_modified_best_effort(
        getattr(doc, "doctype", None), getattr(doc, "name", None)
    )
    if pre_operation_docstatus is None:
        pre_operation_docstatus = getattr(doc, "docstatus", None)

    # Step 0: Validate justification upfront for audit compliance
    validated_justification = validate_justification(justification, operation)

    # Step 0.5: Validate role-gating for bypass_validations
    # Only System Manager and Verenigingen System Administrator can use bypass_validations
    if bypass_validations and not can_use_bypass_validations(original_user):
        increment_metric("bypass_denied")
        frappe.logger().warning(
            f"SECURITY: User {original_user} attempted to use bypass_validations={bypass_validations} "
            f"for {operation} on {doc.doctype} but lacks bypass privileges [{operation_id}]"
        )
        raise frappe.PermissionError(
            _(
                "You do not have permission to bypass validations. "
                "This feature is restricted to System Administrators."
            )
        )

    # Track bypass usage for metrics
    if bypass_validations:
        increment_metric("bypass_used")

    result = SecureOperationResult(True, operation_id)
    result.add_audit_entry(
        "operation_start",
        doc.doctype,
        getattr(doc, "name", "new"),
        {
            "operation": operation,
            "justification": validated_justification,
            "original_user": original_user,
            "bypass_validations": bypass_validations or [],  # AUDIT: Record bypasses
        },
    )

    try:
        # Step 1: Validate current user permissions. A system_operation is a
        # non-discretionary system-level write (audit sink, hook, background
        # bookkeeping) that must succeed regardless of the actor, so it skips the
        # actor DocPerm check and runs the underlying write with ignore_permissions.
        current_user_has_permissions = system_operation or validate_permissions(
            doc, operation, required_permissions
        )

        if current_user_has_permissions:
            if system_operation:
                increment_metric("system_operation")
                frappe.logger().info(
                    f"SECURE_OP: system-level {operation} on {doc.doctype} "
                    f"(actor={frappe.session.user}) [{operation_id}]"
                )
            else:
                # Current user has sufficient permissions - proceed directly
                frappe.logger().info(
                    f"SECURE_OP: {frappe.session.user} has permissions for {operation} "
                    f"on {doc.doctype} [{operation_id}]"
                )

            # Perform operation (system_operation bypasses DocPerm on the write)
            _execute_document_operation(
                doc, operation, bypass_validations, justification, ignore_permissions=system_operation
            )

            # SECURITY: Post-validation after bypass to verify document integrity
            if bypass_validations:
                integrity_violations = verify_document_integrity(doc, bypass_validations)
                for violation in integrity_violations:
                    result.add_warning(f"INTEGRITY: {violation}")

            result.doc_name = doc.name
            result.document = doc  # Add document reference to result
            result.add_audit_entry(
                "operation_success",
                doc.doctype,
                doc.name,
                {
                    "performed_by": frappe.session.user,
                    "permission_source": "system_operation" if system_operation else "current_user",
                    "bypass_validations": bypass_validations or [],
                    "integrity_warnings": len(integrity_violations) if bypass_validations else 0,
                },
            )

        elif allow_system_user:
            # Current user lacks permissions - check if they can request escalation
            if not can_request_system_escalation(original_user):
                increment_metric("escalation_denied")
                frappe.logger().warning(
                    f"SECURITY: User {original_user} attempted system escalation for "
                    f"{operation} on {doc.doctype} but lacks escalation privileges [{operation_id}]"
                )
                raise frappe.PermissionError(
                    _(
                        "You do not have permission to request elevated system operations. "
                        "Please contact an administrator."
                    )
                )

            # User is authorized to request escalation - get system user
            system_user = get_system_user_for_operation(validated_justification)

            frappe.logger().info(
                f"SECURE_OP: {original_user} lacks permissions, "
                f"using system user {system_user} for {operation} [{operation_id}]"
            )

            with secure_user_context_with_validation(system_user, f"{operation}_{doc.doctype}") as ctx:
                # Validate system user has required permissions
                if not validate_permissions(doc, operation, required_permissions):
                    raise frappe.PermissionError(
                        f"Even system user {system_user} lacks required permissions "
                        f"for {operation} on {doc.doctype}"
                    )

                # Perform operation as system user
                _execute_document_operation(doc, operation, bypass_validations, justification)

                # SECURITY: Post-validation after bypass to verify document integrity
                integrity_warnings_count = 0
                if bypass_validations:
                    integrity_violations = verify_document_integrity(doc, bypass_validations)
                    integrity_warnings_count = len(integrity_violations)
                    for violation in integrity_violations:
                        result.add_warning(f"INTEGRITY: {violation}")

                result.doc_name = doc.name
                result.document = doc  # Add document reference to result
                result.add_audit_entry(
                    "operation_success",
                    doc.doctype,
                    doc.name,
                    {
                        "performed_by": frappe.session.user,
                        "original_user": ctx.audit_trail[0]["user"] if ctx.audit_trail else "unknown",
                        "permission_source": "system_user",
                        "system_user": system_user,
                        "justification": justification,
                        "bypass_validations": bypass_validations or [],
                        "integrity_warnings": integrity_warnings_count,
                    },
                )
        else:
            # No system user fallback allowed - operation fails
            raise frappe.PermissionError(
                f"Insufficient permissions for {operation} on {doc.doctype}:{getattr(doc, 'name', 'new')} "
                f"and system user fallback not allowed"
            )

    except NON_RESUMABLE_DB_ERRORS:
        # Do not convert a broken transaction into success=False. Callers treat that
        # as "this one document did not save" and carry on with the rest of their
        # unit of work -- but after a deadlock there is no transaction left to carry
        # on in, so everything they do next silently operates on discarded state.
        # Note this must come BEFORE the generic handler below: that handler's own
        # add_audit_entry/frappe.log_error are writes, issued on exactly the
        # transaction the server has already thrown away.
        raise

    except Exception as e:
        # #2235: an RQ job timeout is raised once; do not turn it into success=False
        reraise_if_job_timeout(e)

        # Capture full traceback for debugging
        error_traceback = frappe.get_traceback()

        # See #385: Document.save() writes db_update() (which flips
        # docstatus for a submit) BEFORE run_post_save_methods() invokes
        # on_submit -- so a submit whose on_submit hook raises (e.g. a
        # Journal Entry's GL posting hitting a group account) has already
        # persisted docstatus=1 to the DB by the time we land here. Re-read
        # the actual persisted state rather than trusting doc.docstatus in
        # memory, so the caller can distinguish a clean failure (nothing
        # written) from a partial write.
        doc_name = getattr(doc, "name", None)
        persisted_docstatus = _read_persisted_docstatus_best_effort(getattr(doc, "doctype", None), doc_name)

        result.persisted_docstatus = persisted_docstatus
        docstatus_moved = (
            persisted_docstatus is not None
            and pre_operation_docstatus is not None
            and cint(persisted_docstatus) != cint(pre_operation_docstatus)
        )
        # #861: Document.insert()/save() write the row (db_insert/db_update) BEFORE
        # after_insert/on_update run, so a hook that raises leaves the row behind
        # with docstatus unchanged. A create is partial when the row now exists and
        # did not before; a save is partial when the row's `modified` stamp moved.
        row_landed = False
        if not docstatus_moved and persisted_docstatus is not None:
            op = operation.lower()
            if op in ("create", "insert"):
                # The row must be OURS: a duplicate-name insert fails with a row
                # already present, and a name assigned by autoname inside insert()
                # is unknown beforehand. Document.insert() stamps doc.creation before
                # db_insert, so a row carrying that exact stamp is the one we wrote.
                row_landed = (
                    not row_existed_before
                    and getattr(doc, "creation", None) is not None
                    and _persisted_creation_matches(doc)
                )
            elif op in ("save", "update"):
                post_modified = _read_persisted_modified_best_effort(getattr(doc, "doctype", None), doc_name)
                row_landed = (
                    pre_operation_modified is not None
                    and post_modified is not None
                    and post_modified != pre_operation_modified
                )
        result.partial_write = docstatus_moved or row_landed

        # A caller reading partial_write=True needs to be able to NAME the
        # row -- these are only set on the success branches above otherwise,
        # leaving a partial-write result with document=None/doc_name=None.
        if doc_name:
            result.doc_name = doc_name
            result.document = doc

        if result.partial_write:
            result.add_warning(
                f"PARTIAL_WRITE: {doc.doctype} {doc_name} has persisted docstatus="
                f"{persisted_docstatus} (was {pre_operation_docstatus}"
                f"{'; row landed' if row_landed else ''}) despite the "
                f"'{operation}' operation failing. Downstream effects of that state "
                "change (e.g. ledger postings) may be incomplete -- this is NOT a "
                "clean failure that can simply be retried; check whether "
                "compensation or manual reconciliation is required."
            )

        result.add_error(f"Operation failed: {str(e)}")
        result.add_audit_entry(
            "operation_failed",
            doc.doctype,
            doc_name or "new",
            {
                "error": str(e),
                "operation": operation,
                "traceback": error_traceback,
                "persisted_docstatus": persisted_docstatus,
                "partial_write": result.partial_write,
            },
        )

        frappe.logger().error(
            f"SECURE_OP_FAILED: {operation} on {doc.doctype} failed: {str(e)} [{operation_id}]\n{error_traceback}"
        )

        # Also log to Error Log for visibility
        frappe.log_error(
            title=f"Secure Operation Failed: {operation} on {doc.doctype}",
            message=f"Operation: {operation}\nDocument: {doc.doctype} {getattr(doc, 'name', 'new')}\nError: {str(e)}\n\n{error_traceback}",
        )

    finally:
        result.duration = time.time() - start_time

        frappe.logger().info(
            f"SECURE_OP_COMPLETE: {operation} on {doc.doctype} "
            f"completed in {result.duration * 1000:.1f}ms "
            f"(success: {result.success}) [{operation_id}]"
        )

    return result


class CriticalOperationsRegistry:
    """
    Registry for critical operations with DocType-based configuration

    Integrates with Critical Operation Rule DocType to provide runtime configuration
    of security rules for critical business operations.
    """

    def __init__(self):
        self.operation_configs = {}
        self._load_configs()

    def _load_configs(self):
        """Load operation configurations from DocType (cached)

        A load error propagates (#2295). It used to become an empty rule set, which the
        gate reads as "nothing is critical", and the singleton then kept that answer for
        the life of the process. Letting it raise leaves the singleton unset, so the next
        request retries the load.
        """
        # Import here to avoid circular dependencies
        from verenigingen.verenigingen.doctype.critical_operation_rule.critical_operation_rule import (
            CriticalOperationRule,
        )

        self.operation_configs = CriticalOperationRule.get_all_rules()

    def get_operation_config(self, operation_name: str) -> dict:
        """Get configuration for a specific operation

        Returns None only when the operation has no rule. A failed lookup raises (#2295):
        None means "no rule", and the caller must not be able to confuse the two.
        """
        if operation_name not in self.operation_configs:
            # Try to load fresh config for this operation
            from verenigingen.verenigingen.doctype.critical_operation_rule.critical_operation_rule import (
                CriticalOperationRule,
            )

            config = CriticalOperationRule.get_rule_config(operation_name)
            if config:
                self.operation_configs[operation_name] = config

        return self.operation_configs.get(operation_name)

    def is_critical_operation(self, operation_name: str) -> bool:
        """Check if an operation is registered as critical"""
        config = self.get_operation_config(operation_name)
        return config is not None and config.get("security_level") in ["critical", "high"]

    def validate_business_rules(self, operation_name: str, **kwargs) -> List[str]:
        """
        Validate business rules for an operation

        Incorporates the reviewer's suggestion for business logic validation
        """
        config = self.get_operation_config(operation_name)
        if not config or not config.get("business_rules", {}).get("enabled"):
            return []

        violations = []

        # Amount threshold validation (following reviewer's pattern)
        amount_threshold = config.get("business_rules", {}).get("amount_threshold")
        if amount_threshold:
            # Check for amount in various possible kwargs
            amount = kwargs.get("amount") or kwargs.get("total_amount") or kwargs.get("grand_total")
            amount_value = float(amount) if amount else 0.0
            if not math.isfinite(amount_value):
                # nan/inf compare False against any threshold and would slip past it (#2282).
                # An evaluation error, so a critical rule refuses it.
                raise ValueError("non-finite amount")
            if amount and amount_value > amount_threshold:
                violations.append(
                    f"Amount {amount} exceeds threshold {amount_threshold} for operation {operation_name}"
                )

        return violations

    def get_monitoring_thresholds(self, operation_name: str) -> dict:
        """Get monitoring thresholds for an operation"""
        config = self.get_operation_config(operation_name)
        if not config:
            return {}

        return config.get("monitoring", {})


# Global registry instance
_critical_operations_registry = None


def get_critical_operations_registry() -> CriticalOperationsRegistry:
    """Get global critical operations registry"""
    global _critical_operations_registry
    if _critical_operations_registry is None:
        _critical_operations_registry = CriticalOperationsRegistry()
    return _critical_operations_registry


# Legacy compatibility - deprecated
@contextmanager
def secure_user_context(target_user: str, operation_description: str):
    """
    DEPRECATED: Use secure_document_operation() instead

    This function is kept for backward compatibility but should not be used
    for new code as it lacks proper permission validation.
    """
    frappe.logger().warning(
        f"DEPRECATED: secure_user_context() used for {operation_description}. "
        f"Use secure_document_operation() instead for proper security."
    )

    with secure_user_context_with_validation(target_user, operation_description) as result:
        yield result


def save_as_system_user(doc, operation: str, operation_context: str, description: str):
    """Save/insert/submit a document as the configured system user.

    PUBLIC-FORM FLOW: Guest (and other unprivileged) callers cannot use
    secure_document_operation(allow_system_user=True) — that path requires the
    ACTING session user to hold a role in ESCALATION_ALLOWED_ROLES
    (see can_request_system_escalation() above), which Guest never does. This
    switches to the configured system user via secure_user_context() instead,
    the pattern already used by the public donation/donor/chapter-join flows.

    Args:
        doc: Document to operate on (already populated, not yet saved)
        operation: Document method to call, e.g. "insert", "save", "submit"
        operation_context: Passed to get_system_user_for_operation() to resolve
            which configured system user performs the write
        description: Human-readable justification recorded by secure_user_context
    """
    system_user = get_system_user_for_operation(operation_context)
    with secure_user_context(system_user, description):
        getattr(doc, operation)()
        frappe.db.commit()
