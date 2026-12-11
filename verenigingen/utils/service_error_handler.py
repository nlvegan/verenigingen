"""
Service Error Handler - Standardized error handling for extracted services.

This module provides consistent error handling patterns for all services
extracted from member.py to ensure uniform behavior and logging.

Functions:
    - handle_service_error(): Standard error handler with logging
    - safe_import(): Safe import with fallback handling
    - ServiceError: Custom exception class for service-specific errors
"""

import logging

import frappe
from frappe import _

from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS


class ServiceError(Exception):
    """Custom exception for service-specific errors with context."""

    def __init__(self, message, service_name=None, context=None, original_error=None):
        self.service_name = service_name
        self.context = context
        self.original_error = original_error
        super().__init__(message)


def loggable_context(context):
    """The call context as a value that is safe to write to the Error Log (#4134).

    ``scrub_metadata`` redacts by dict KEY, so it has to run before the context is
    stringified. It runs inside the caller's except handler, so it must never raise:
    it calls ``key.lower()`` and fails on a non-string nested key. Then keep the keys and drop every value.
    Positional arguments carry no name and are not redacted (only #4030's bind-to-parameter
    helper can name them; converge on it once it is on develop).
    """
    # Imported here because error_handling imports a great deal and this module is imported early.
    from verenigingen.utils.error_handling import scrub_metadata

    try:
        return scrub_metadata(context)
    except Exception:
        if isinstance(context, dict):
            return {str(key): "***UNSCRUBBABLE***" for key in context}
        return "***UNSCRUBBABLE***"


def handle_service_error(
    error,
    service_name,
    operation,
    context=None,
    raise_error=True,
    log_level="error",
    propagate_non_resumable=True,
):
    """Standardized error handling for all services.

    Args:
        error (Exception): The original error
        service_name (str): Name of the service where error occurred
        operation (str): Description of the operation that failed
        context (dict, optional): Additional context information
        raise_error (bool): Whether to re-raise the error after logging
        log_level (str): Logging level (error, warning, info)
        propagate_non_resumable (bool): Re-raise a 1213/1205 as itself whatever ``raise_error``
            says (#2817). No production caller passes False since #3659 (EmailService now
            propagates 1205 too); the opt-out remains only for a caller with a recorded reason.

    Returns:
        dict: Error result with success=False and error details

    Raises:
        ServiceError: If raise_error is True
    """
    if propagate_non_resumable and isinstance(error, NON_RESUMABLE_DB_ERRORS):
        # #1190: a 1213/1205 must reach the caller as itself. Wrapping it in a
        # ServiceError made every downstream `except NON_RESUMABLE_DB_ERRORS` dead.
        # #2817: raise_error=False does not change that. 1213 rolled the whole transaction
        # back; 1205 undoes only the failed statement but leaves the unit of work half-applied,
        # which is why it propagates too (see transaction_errors.py).
        # Not logged here either: the Error Log insert would be issued on the
        # transaction the server just destroyed (see transaction_errors.py).
        raise error

    error_message = str(error)
    context_str = f" | Context: {loggable_context(context)}" if context else ""
    full_message = f"[{service_name}] {operation} failed: {error_message}{context_str}"

    # Log the error with appropriate level
    # Use keyword args to avoid positional confusion across Frappe versions
    # Truncate title to 140 chars (Frappe Error Log constraint)
    if log_level == "error":
        title = f"{service_name} Error"[:140]
        frappe.log_error(message=full_message, title=title)
    elif log_level == "warning":
        frappe.logger().warning(full_message)
    else:
        frappe.logger().info(full_message)

    # Create standardized error result. ``errors`` (a list) mirrors the shape of
    # the success envelope produced by ``BaseService.create_result`` so callers
    # can read a uniform ``errors`` field regardless of outcome; ``error`` is
    # kept for backward compatibility.
    error_result = {
        "success": False,
        "error": error_message,
        "errors": [error_message],
        "service": service_name,
        "operation": operation,
        "context": context,
    }

    if raise_error:
        raise ServiceError(
            f"{operation} failed: {error_message}",
            service_name=service_name,
            context=context,
            original_error=error,
        )

    return error_result


def safe_import(module_name, fallback_factory=None, service_name="Unknown"):
    """Safely import a module with fallback handling.

    Args:
        module_name (str): Module to import
        fallback_factory (callable, optional): Function that returns fallback object
        service_name (str): Name of service attempting import

    Returns:
        module: Imported module or fallback object

    Raises:
        ServiceError: If import fails and no fallback provided
    """
    try:
        # Dynamic import
        if "." in module_name:
            module_parts = module_name.split(".")
            module = __import__(module_name, fromlist=[module_parts[-1]])
            return module
        else:
            return __import__(module_name)
    except ImportError as e:
        if fallback_factory:
            frappe.logger().warning(
                f"[{service_name}] Failed to import {module_name}, using fallback: {str(e)}"
            )
            return fallback_factory()
        else:
            handle_service_error(e, service_name, f"Import {module_name}", {"module": module_name})


def create_service_result(success=True, data=None, error=None, service_name=None, operation=None):
    """Create standardized service result object.

    Args:
        success (bool): Whether operation succeeded
        data: Result data if successful
        error (str): Error message if failed
        service_name (str): Name of service
        operation (str): Operation performed

    Returns:
        dict: Standardized result object
    """
    result = {
        "success": success,
        "timestamp": frappe.utils.now(),
    }

    if success:
        result["data"] = data
    else:
        result["error"] = error
        if service_name:
            result["service"] = service_name
        if operation:
            result["operation"] = operation

    return result


def validate_required_fields(doc, required_fields, service_name, operation="validation"):
    """Validate that required fields are present on a document.

    Args:
        doc: Document object to validate
        required_fields (list): List of required field names
        service_name (str): Name of service performing validation
        operation (str): Operation being performed

    Returns:
        dict: Validation result

    Raises:
        ServiceError: If validation fails
    """
    missing_fields = []

    for field in required_fields:
        if not hasattr(doc, field) or not getattr(doc, field):
            missing_fields.append(field)

    if missing_fields:
        error_message = f"Missing required fields: {', '.join(missing_fields)}"
        handle_service_error(
            ValueError(error_message),
            service_name,
            operation,
            {"missing_fields": missing_fields, "doc_name": getattr(doc, "name", "Unknown")},
        )

    return create_service_result(success=True, service_name=service_name, operation=operation)
