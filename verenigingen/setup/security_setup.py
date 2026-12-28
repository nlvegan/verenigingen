#!/usr/bin/env python3
"""
Security setup for Verenigingen application
Ensures proper security configuration during installation
"""

import secrets
import string
from functools import wraps

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import cint

from verenigingen.utils.secure_operations import secure_document_operation
from verenigingen.utils.security.api_security_framework import OperationType, critical_api
from verenigingen.utils.security.client_ip import get_client_ip_or_none
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

# Import and initialize the security logger configuration
try:
    from verenigingen.utils.logger_config import get_security_logger

    # Initialize the logger with proper file path configuration
    security_logger = get_security_logger()
except ImportError:
    # Fallback to standard Frappe logger if config not available
    security_logger = frappe.logger("verenigingen.security")


# Atomic increment-and-expire executed server-side in Redis. Replaces the
# previous check-then-set pattern (read count via get_value, compare, write
# count+1 via set_value) that allowed N concurrent workers reading the same
# sub-limit count to all proceed — effective ceiling became limit + (N-1).
#
# Semantics:
#   - INCR creates the key at 1 if absent, otherwise increments by 1.
#   - EXPIRE runs only on first INCR (count == 1) so the fixed window does
#     not slide forward on every hit. Without this guard, an attacker could
#     keep their counter alive indefinitely by hitting the endpoint just
#     under the limit every (seconds - 1) seconds.
#   - Returns the new count atomically.
_RATE_LIMIT_LUA = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return count
"""


def security_rate_limit(limit=5, seconds=60):
    """
    Custom rate limiter for security endpoints with enhanced logging.
    Default: 5 attempts per minute per user.
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            # Atomic INCR+EXPIRE bypasses the pickled get_value/set_value
            # layer entirely. We namespace explicitly via make_key so the
            # keys still match the frappe.cache.delete_keys('security_rate_limit:')
            # cleanup pattern used by tests. Raw INCR is incompatible with
            # set_value's pickle.dumps wrapping — the two paths must never
            # write to the same key, which is why we drop set_value/get_value
            # here entirely.
            #
            # Failure mode on Redis down: frappe.cache.eval raises
            # redis.exceptions.ConnectionError. We deliberately do NOT
            # suppress it the way the old set_value/get_value paths did.
            # The previous behavior was fail-open (rate limiter silently
            # bypassed); for a security endpoint fail-closed (the request
            # 500s) is preferable.
            from frappe.utils import cint
            from redis.exceptions import ResponseError

            logical_key = f"security_rate_limit:{frappe.session.user}:{func.__name__}"
            namespaced_key = frappe.cache.make_key(logical_key)

            try:
                count = cint(frappe.cache.eval(_RATE_LIMIT_LUA, 1, namespaced_key, seconds))
            except ResponseError as e:
                # Transition guard: a pre-existing pickled value left by
                # the prior implementation makes INCR fail with the Redis
                # error "value is not an integer or out of range" (wrapped
                # by EVAL into a script error message that still contains
                # the substring). Drop the stale key (via delete_value so
                # frappe.local.cache is also cleared) and retry once.
                #
                # TODO(remove after 2026-06-04): the longest configured
                # TTL is 300s; one week post-deploy any stale pickled
                # values are guaranteed evicted and this branch becomes
                # unreachable. Delete then.
                if "not an integer" in str(e):
                    frappe.cache.delete_value([namespaced_key], make_keys=False)
                    count = cint(frappe.cache.eval(_RATE_LIMIT_LUA, 1, namespaced_key, seconds))
                else:
                    raise

            if count > limit:
                # Log rate limit exceeded
                log_security_audit(
                    "Rate Limit Exceeded",
                    {
                        "function": func.__name__,
                        "user": frappe.session.user,
                        "limit": limit,
                        "seconds": seconds,
                    },
                )

                frappe.throw(
                    _("Too many security configuration attempts. Please wait before trying again."),
                    frappe.RateLimitExceededError,
                )

            return func(*args, **kwargs)

        return wrapper

    return decorator


def validate_csrf_token():
    """
    Validate CSRF token for security operations.

    The original `from frappe.sessions import validate_csrf_token` import was
    never valid — Frappe's CSRF check has lived on `LoginManager.validate_csrf_token`
    (`frappe/auth.py:81`) since 2015, never in `sessions.py`. Reimplement the
    saved-token comparison inline rather than depending on the framework helper.

    Intentionally stricter than the framework gate: we do NOT skip on a
    matching `Referer` (no `is_allowed_referrer()` call) and we don't gate on
    HTTP method. The sole caller (`enable_csrf_protection` below) is an admin
    POST endpoint where neither relaxation is wanted.
    """
    if frappe.conf.get("ignore_csrf", 0):
        return

    # `.pop` rather than `.get` to avoid leaking the token to downstream code,
    # matching Frappe's LoginManager pattern.
    csrf_token = frappe.local.form_dict.pop("csrf_token", None) or frappe.get_request_header(
        "X-Frappe-CSRF-Token"
    )
    if not csrf_token:
        frappe.throw(_("CSRF token missing"), frappe.CSRFTokenError)

    # `frappe.session` is a Werkzeug LocalProxy — attribute access on an unbound
    # proxy raises RuntimeError, which `getattr(..., default=None)` doesn't catch.
    # Pull the underlying value via `frappe.local.session` and bail cleanly when
    # there's no session context (background jobs, CLI), matching Frappe's
    # `or not frappe.session` short-circuit in auth.py.
    session = getattr(frappe.local, "session", None)
    if not session:
        return

    saved_token = getattr(getattr(session, "data", None), "csrf_token", None)
    if not saved_token or csrf_token != saved_token:
        frappe.throw(_("Invalid CSRF token"), frappe.CSRFTokenError)


def setup_csrf_protection():
    """
    Setup CSRF protection for the site during app installation.

    This function ensures:
    1. CSRF protection is enabled (ignore_csrf = 0)
    2. A secure CSRF token is generated if needed
    3. Session security settings are properly configured
    """
    try:
        print("🔒 Setting up CSRF protection...")

        # Get site config
        site = frappe.local.site

        # Load current site config
        site_config = frappe.get_site_config()

        # Check current CSRF setting
        ignore_csrf = site_config.get("ignore_csrf", 0)

        if ignore_csrf:
            print("   ⚠️  CSRF protection is currently disabled (ignore_csrf=1)")

            # In development mode, we might want to keep it disabled
            # but warn the user
            if site_config.get("developer_mode"):
                print("   ℹ️  Developer mode detected. CSRF protection remains disabled for development.")
                print("   ⚠️  WARNING: Enable CSRF protection in production!")
                print("   💡 To enable CSRF protection, run:")
                print("      bench --site {} set-config ignore_csrf 0".format(site))

                # Add a comment to site config about this
                return {
                    "status": "skipped",
                    "message": "CSRF protection skipped in developer mode",
                    "recommendation": "Enable CSRF protection before deploying to production",
                }
            else:
                # Production mode - enable CSRF protection
                print("   ✅ Enabling CSRF protection for production...")
                frappe.conf.ignore_csrf = 0

                # Update site config
                from frappe.installer import update_site_config

                update_site_config("ignore_csrf", 0)

                print("   ✅ CSRF protection enabled")

                return {"status": "enabled", "message": "CSRF protection enabled successfully"}
        else:
            print("   ✅ CSRF protection is already enabled")
            return {"status": "already_enabled", "message": "CSRF protection was already enabled"}

    except Exception as e:
        print(f"   ❌ Error setting up CSRF protection: {str(e)}")
        return {"status": "error", "message": str(e)}


def generate_session_secret():
    """
    Generate a secure session secret if not already present.
    This is used for signing session cookies.
    """
    try:
        site_config = frappe.get_site_config()

        # Check if secret key already exists
        if not site_config.get("secret_key"):
            # Generate a secure random secret
            alphabet = string.ascii_letters + string.digits + "!@#$%^&*"
            secret_key = "".join(secrets.choice(alphabet) for _ in range(64))

            # Update site config
            from frappe.installer import update_site_config

            update_site_config("secret_key", secret_key)

            print("   ✅ Generated new session secret key")
            return True
        else:
            print("   ✅ Session secret key already exists")
            return False

    except Exception as e:
        print(f"   ⚠️  Could not generate session secret: {str(e)}")
        return False


def setup_security_headers():
    """
    Configure recommended security headers for the application.
    These are suggestions that can be added to nginx configuration.
    """
    security_recommendations = {
        "X-Frame-Options": "SAMEORIGIN",
        "X-Content-Type-Options": "nosniff",
        "X-XSS-Protection": "1; mode=block",
        "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
        "Content-Security-Policy": "default-src 'self' 'unsafe-inline' 'unsafe-eval'; img-src 'self' data: https:; font-src 'self' data:;",
    }

    print("   ℹ️  Recommended security headers for nginx configuration:")
    for header, value in security_recommendations.items():
        print(f'      add_header {header} "{value}";')

    return security_recommendations


# Hardcoded target: one number, no settings doctype for it. The policy is only ever raised to it.
MINIMUM_PASSWORD_SCORE = 3


def _system_settings_save_ready(system_settings):
    """Return (ready, missing_fields) for Frappe's System Settings Single.

    Frappe's System Settings has `language` and `time_zone` as `reqd=1`. On
    fresh sites those fields may be NULL before the operator has completed
    Frappe's Setup Wizard. Any `.save()` in that state cascades a
    MandatoryError into every downstream consumer.

    Centralised here so any verenigingen call site that wants to save
    System Settings can short-circuit cleanly. See setup_password_policy
    and the verenigingen_configure_security onboarding step.
    """
    missing = [f for f in ("language", "time_zone") if not getattr(system_settings, f, None)]
    return (not missing, missing)


def setup_password_policy():
    """
    Configure password policy settings for the verenigingen app.

    Skips silently if System Settings is missing required fields
    (language / time_zone). On fresh sites those fields may be NULL
    before the operator has completed Frappe's initial setup wizard.
    Saving in that state would cascade a MandatoryError into every
    test setUp that triggers an after_migrate hook — symptom in CI:
    17+ direct test failures + many cascades (PR #79 shard 4 inventory).

    The skip is recoverable: `bench migrate` re-fires `after_migrate`
    hooks, so once the operator configures System Settings the next
    migrate applies the policy. Operators who complete Setup Wizard via
    the UI without re-running migrate will sit on Frappe's weaker
    defaults; the WARNING message tells them what to do.

    Modifying Frappe's System Settings to populate language/time_zone
    is out of scope for this app; PR #81 demonstrated that defaulting
    framework-required fields silently undoes intentional security
    hardening (re-enabled Administrator fallback).
    """
    try:
        # Get or create System Settings
        system_settings = frappe.get_single("System Settings")

        ready, missing = _system_settings_save_ready(system_settings)
        if not ready:
            msg = (
                f"Skipping password policy setup — System Settings missing required field(s): "
                f"{', '.join(missing)}. Configure these via Frappe Setup Wizard or "
                f"Desk → System Settings, then re-run `bench migrate` to apply password policy."
            )
            print(f"   ⚠️  {msg}")
            security_logger.warning(msg)
            # Surface to Error Log too so silent skips are visible in audit / CI logs.
            try:
                frappe.log_error(message=msg, title="Password Policy Setup Skipped")
            except Exception as log_exc:
                # log_error itself can fail during early after_migrate if the
                # Error Log schema isn't migrated yet. Don't lose the signal.
                security_logger.warning(f"Password Policy Setup Skipped (Error Log unavailable: {log_exc})")
            return False

        if not cint(system_settings.enable_password_policy):
            # Frappe ships the policy ON, so an OFF policy is an administrator's choice.
            print("   ✅ Password policy is switched off by an administrator; left unchanged")
            return True

        if cint(system_settings.minimum_password_score) >= MINIMUM_PASSWORD_SCORE:
            print("   ✅ Password policy already configured")
            return True

        # Only the minimum score is raised, never lowered. The periodic-reset interval
        # (force_user_to_reset_password) is deliberately not touched: it is an administrator's choice.
        system_settings.minimum_password_score = str(MINIMUM_PASSWORD_SCORE)
        result = secure_document_operation(
            operation="save",
            doc=system_settings,
            justification="Configure system security settings - Verenigingen password policy",
            required_permissions=["System Settings:write"],
        )

        if not result.success:
            raise RuntimeError("; ".join(result.errors))
        print("   ✅ Password policy configured")
        return True

    except NON_RESUMABLE_DB_ERRORS:
        # A 1213/1205 leaves the transaction dead or half-applied: logging on it would write
        # to a broken transaction, so let the migrate's owner abandon the unit of work.
        raise
    except Exception as e:
        # A failed save must not abort `bench migrate`, and must not pass unseen.
        print(f"   ⚠️  Could not configure password policy: {e}")
        security_logger.error(f"Password policy setup failed: {e}")
        frappe.log_error(title="Password Policy Setup Failed", message=str(e))
        return False


def setup_verenigingen_security_policies():
    """
    Validate and configure existing Verenigingen security framework.
    This ensures the sophisticated audit logging and API security systems are properly enabled.

    Returns:
        dict: Results of security framework validation and configuration
    """
    try:
        results = {
            "validations_passed": 0,
            "configurations_enabled": 0,
            "errors": [],
            "warnings": [],
            "success": True,
        }

        print("   📋 Validating and configuring Verenigingen security framework...")

        # 1. Validate API Security Framework is operational
        try:
            from verenigingen.utils.security.api_security_framework import get_security_framework

            framework = get_security_framework()
            if framework.audit_logger is not None:
                results["validations_passed"] += 1
                print("   ✅ API Security Framework operational with audit logging")
            else:
                results["warnings"].append("API Security Framework lacks audit logger")
                print("   ⚠️  API Security Framework missing audit logger")
        except Exception as e:
            results["errors"].append(f"API Security Framework validation failed: {str(e)}")
            print(f"   ❌ API Security Framework validation failed: {str(e)}")

        # 2. Validate Audit Logging System is functional
        try:
            from verenigingen.utils.security.audit_logging import get_audit_logger, log_security_event

            get_audit_logger()  # Test that audit logger is accessible

            # Test audit logging with a security setup event
            log_security_event(
                "security_system_initialized",
                details={"module": "security_setup", "validation": "system_startup"},
                severity="info",
            )
            results["validations_passed"] += 1
            print("   ✅ Audit logging system functional")
        except Exception as e:
            results["errors"].append(f"Audit logging validation failed: {str(e)}")
            print(f"   ❌ Audit logging validation failed: {str(e)}")

        # 3. Check if API Audit Log DocType exists and is accessible
        try:
            frappe.get_all("API Audit Log", limit=1)  # Test API Audit Log access
            results["validations_passed"] += 1
            print("   ✅ API Audit Log DocType accessible")
        except Exception as e:
            results["errors"].append(f"API Audit Log DocType validation failed: {str(e)}")
            print(f"   ❌ API Audit Log DocType validation failed: {str(e)}")

        # 3b. Check if SEPA Audit Log DocType exists and is accessible
        try:
            frappe.get_all("SEPA Audit Log", limit=1)  # Test SEPA Audit Log access
            results["validations_passed"] += 1
            print("   ✅ SEPA Audit Log DocType accessible")
        except Exception as e:
            results["errors"].append(f"SEPA Audit Log DocType validation failed: {str(e)}")
            print(f"   ❌ SEPA Audit Log DocType validation failed: {str(e)}")

        # 4. Validate that critical APIs are using security decorators across multiple modules
        decorator_count = 0
        modules_checked = 0
        try:
            import importlib
            import inspect

            # Check multiple API modules for comprehensive coverage
            api_modules = [
                "verenigingen.services.billing.invoice_management",
                "verenigingen.api.member_management",
                "verenigingen.api.payment_processing",
                "verenigingen.utils.sepa_operations",
            ]

            for module_name in api_modules:
                try:
                    module = importlib.import_module(module_name)
                    modules_checked += 1
                    for name, func in inspect.getmembers(module):
                        if hasattr(func, "_security_protected") and func._security_protected:
                            decorator_count += 1
                except ImportError:
                    continue  # Module doesn't exist, skip

            if decorator_count > 0:
                results["validations_passed"] += 1
                print(
                    f"   ✅ Found {decorator_count} API functions with security decorators across {modules_checked} modules"
                )
            else:
                results["warnings"].append("No API functions found with security decorators")
                print("   ⚠️  No API functions found with security decorators")
        except Exception as e:
            results["warnings"].append(f"Security decorator validation incomplete: {str(e)}")
            print(f"   ⚠️  Security decorator validation incomplete: {str(e)}")

        # 5. Validate audit logging functionality through direct testing
        try:
            from verenigingen.utils.security.audit_logging import log_security_event

            # Test audit logging by creating a test log entry
            log_security_event(
                "audit_system_initialized",
                details={"test": True, "validation_run": frappe.utils.now()},
                severity="info",
            )
            results["configurations_enabled"] += 1
            print("   ✅ System audit logging verified through test log")
        except Exception as e:
            results["warnings"].append(f"System audit test failed: {str(e)}")
            print(f"   ⚠️  System audit test failed: {str(e)}")

        # 6. Log successful security framework validation
        if results["validations_passed"] > 0:
            from verenigingen.utils.security.audit_logging import log_security_event

            log_security_event(
                "security_system_initialized",
                details={
                    "validations_passed": results["validations_passed"],
                    "configurations_enabled": results["configurations_enabled"],
                    "setup_timestamp": frappe.utils.now(),
                },
                severity="info",
            )

        return results

    except Exception as e:
        frappe.log_error(f"Security framework validation failed: {str(e)}", "Security Framework Validation")
        print(f"   ❌ Security framework validation failed: {str(e)}")
        return {
            "success": False,
            "error": str(e),
            "validations_passed": 0,
            "configurations_enabled": 0,
            "errors": [str(e)],
            "warnings": [],
        }


def check_security_status():
    """
    Check the current security configuration status.
    Returns a dict with security status information.
    """
    site_config = frappe.get_site_config()

    status = {
        "csrf_protection": not site_config.get("ignore_csrf", 0),
        "developer_mode": site_config.get("developer_mode", 0),
        "encryption_key": bool(site_config.get("encryption_key")),
        "secret_key": bool(site_config.get("secret_key")),
        "session_expiry": site_config.get("session_expiry", "06:00:00"),
        "session_expiry_mobile": site_config.get("session_expiry_mobile", "720:00:00"),
        "allow_tests": site_config.get("allow_tests", False),
    }

    # Calculate security score
    score = 0
    max_score = 0

    # CSRF protection (critical)
    max_score += 3
    if status["csrf_protection"]:
        score += 3

    # Encryption key (critical)
    max_score += 2
    if status["encryption_key"]:
        score += 2

    # Secret key (important)
    max_score += 2
    if status["secret_key"]:
        score += 2

    # Developer mode off (important for production)
    max_score += 2
    if not status["developer_mode"]:
        score += 2

    # Tests disabled (minor)
    max_score += 1
    if not status["allow_tests"]:
        score += 1

    status["security_score"] = f"{score}/{max_score}"
    status["security_percentage"] = (score / max_score * 100) if max_score > 0 else 0

    # Add recommendations
    recommendations = []
    if not status["csrf_protection"]:
        recommendations.append("Enable CSRF protection (set ignore_csrf to 0)")
    if status["developer_mode"]:
        recommendations.append("Disable developer mode in production")
    if status["allow_tests"]:
        recommendations.append("Disable test mode in production")
    if not status["encryption_key"]:
        recommendations.append("Generate an encryption key for sensitive data")
    if not status["secret_key"]:
        recommendations.append("Generate a secret key for session security")

    status["recommendations"] = recommendations

    return status


def log_security_audit(action, details, user=None):
    """
    Log security-related actions for audit purposes.

    Args:
        action: The security action taken
        details: Dictionary with action details
        user: User performing the action (defaults to current user)
    """
    try:
        user = user or frappe.session.user

        # Create comment for audit trail (more flexible than Activity Log)
        frappe.get_doc(
            {
                "doctype": "Comment",
                "comment_type": "Info",
                "reference_doctype": "System Settings",
                "reference_name": "System Settings",
                "subject": f"Security Configuration: {action}",
                "content": f"<b>Security Action:</b> {action}<br>"
                f"<b>User:</b> {user}<br>"
                f"<b>Details:</b> <pre>{frappe.as_json(details, indent=2)}</pre>",
                "comment_by": user,
                "ip_address": get_client_ip_or_none(),
            }
        ).insert()

        # Also log to security-specific log file using configured logger
        security_logger.info(f"SECURITY AUDIT: {action} by {user} - {frappe.as_json(details)}")

    except NON_RESUMABLE_DB_ERRORS:
        # #4699: a 1213/1205 is not resumable; let the transaction owner abandon the unit of work
        raise
    except Exception as e:
        # Don't fail the main operation if logging fails
        security_logger.error(f"Failed to log security audit: {str(e)}")


def setup_all_security():
    """
    Main function to set up all security configurations.
    Called during app installation.
    """
    print("🔐 Setting up security configurations...")

    # Log the security setup initiation
    log_security_audit(
        "Security Setup Started",
        {"triggered_by": "app_installation", "timestamp": frappe.utils.now_datetime()},
    )

    results = {
        "csrf": setup_csrf_protection(),
        "session_secret": generate_session_secret(),
        "password_policy": setup_password_policy(),
        "security_headers": setup_security_headers(),
        "security_policies": setup_verenigingen_security_policies(),
    }

    # Check final status
    final_status = check_security_status()
    results["final_status"] = final_status

    print(
        f"   📊 Security Score: {final_status['security_score']} ({final_status['security_percentage']:.0f}%)"
    )

    if final_status["recommendations"]:
        print("   ⚠️  Security Recommendations:")
        for rec in final_status["recommendations"]:
            print(f"      - {rec}")

    # Log the completion with results
    log_security_audit(
        "Security Setup Completed",
        {
            "results": results,
            "security_score": final_status["security_score"],
            "recommendations": final_status.get("recommendations", []),
        },
    )

    print("✅ Security setup completed")

    return results


# API Endpoints for manual security management


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
# Decorator stack note: ``@rate_limit`` is Frappe's built-in IP-based
# best-effort limiter; ``@security_rate_limit`` is the user-based atomic
# (Lua INCR+EXPIRE) gate added here. The custom one is the authoritative
# limit — do not remove it on the assumption that the framework version
# is sufficient; the framework version has its own check-then-set race
# (see apps/frappe/frappe/rate_limiter.py).
@rate_limit(limit=5, seconds=60)  # 5 attempts per minute
@security_rate_limit(limit=3, seconds=300)  # Additional: 3 attempts per 5 minutes
def enable_csrf_protection():
    """Manually enable CSRF protection."""
    # Validate CSRF token if protection is enabled
    validate_csrf_token()

    # Check permissions
    if not frappe.has_permission("System Settings", "write"):
        frappe.throw(_("Insufficient permissions"), frappe.PermissionError)

    try:
        # Log the attempt
        log_security_audit(
            "CSRF Protection Enable Attempted",
            {"user": frappe.session.user, "timestamp": frappe.utils.now_datetime()},
        )

        from frappe.installer import update_site_config

        update_site_config("ignore_csrf", 0)

        frappe.clear_cache()

        # Log success
        log_security_audit("CSRF Protection Enabled", {"user": frappe.session.user, "success": True})

        return {
            "success": True,
            "message": "CSRF protection enabled successfully",
            "note": "You may need to restart the bench for changes to take full effect",
        }
    except NON_RESUMABLE_DB_ERRORS:
        # #4699: a 1213/1205 is not resumable; let the transaction owner abandon the unit of work
        raise
    except Exception as e:
        # Log failure
        log_security_audit("CSRF Protection Enable Failed", {"user": frappe.session.user, "error": str(e)})

        return {"success": False, "message": str(e)}


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
@rate_limit(limit=10, seconds=60)  # 10 attempts per minute (read-only, less restrictive)
def check_current_security_status():
    """Check current security configuration status."""
    # No CSRF validation needed for read-only operation
    try:
        # Log the security status check for audit purposes
        # Even read operations should be logged for reconnaissance detection
        log_security_audit(
            "Security Status Check",
            {
                "user": frappe.session.user,
                "timestamp": frappe.utils.now_datetime(),
                "ip_address": get_client_ip_or_none(),
            },
        )

        status = check_security_status()

        # Log if any critical security issues are found
        if status.get("security_percentage", 100) < 50:
            log_security_audit(
                "Low Security Score Detected",
                {
                    "user": frappe.session.user,
                    "score": status.get("security_score"),
                    "percentage": status.get("security_percentage"),
                },
            )

        return {"success": True, "status": status}
    except NON_RESUMABLE_DB_ERRORS:
        # #4699: a 1213/1205 is not resumable; let the transaction owner abandon the unit of work
        raise
    except Exception as e:
        # Log failed attempts as well
        log_security_audit("Security Status Check Failed", {"user": frappe.session.user, "error": str(e)})
        return {"success": False, "message": str(e)}


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def apply_production_security():
    """Apply recommended security settings for production."""
    # Check permissions
    if not frappe.has_permission("System Settings", "write"):
        frappe.throw(_("Insufficient permissions"), frappe.PermissionError)

    try:
        # Log the attempt
        log_security_audit(
            "Production Security Apply Attempted",
            {
                "user": frappe.session.user,
                "timestamp": frappe.utils.now_datetime(),
                "current_mode": "developer" if frappe.conf.developer_mode else "production",
            },
        )

        from frappe.installer import update_site_config

        changes = []

        # Disable developer mode
        if frappe.conf.developer_mode:
            update_site_config("developer_mode", 0)
            changes.append("Disabled developer mode")

        # Enable CSRF protection
        if frappe.conf.get("ignore_csrf"):
            update_site_config("ignore_csrf", 0)
            changes.append("Enabled CSRF protection")

        # Disable tests
        if frappe.conf.get("allow_tests"):
            update_site_config("allow_tests", 0)
            changes.append("Disabled test mode")

        # Generate session secret if missing
        if not frappe.conf.get("secret_key"):
            if generate_session_secret():
                changes.append("Generated session secret")

        # Clear cache
        frappe.clear_cache()

        # Log success with changes
        log_security_audit(
            "Production Security Applied", {"user": frappe.session.user, "changes": changes, "success": True}
        )

        return {
            "success": True,
            "message": f"Applied {len(changes)} security changes",
            "changes": changes,
            "note": "Restart bench for all changes to take effect",
        }

    except NON_RESUMABLE_DB_ERRORS:
        # #4699: a 1213/1205 is not resumable; let the transaction owner abandon the unit of work
        raise
    except Exception as e:
        # Log failure
        log_security_audit("Production Security Apply Failed", {"user": frappe.session.user, "error": str(e)})

        return {"success": False, "message": str(e)}


if __name__ == "__main__":
    # Run security setup
    setup_all_security()
