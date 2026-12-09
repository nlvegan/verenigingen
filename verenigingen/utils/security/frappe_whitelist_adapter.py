"""
Frappe Whitelist Adapter for API Security Framework

Façade for Frappe whitelist registration. Encapsulates the complex logic
for registering decorated functions with Frappe's whitelist system.

DEPENDENCY RULES:
- MAY use Frappe for whitelist registration
- MUST NOT import from api_security_framework.py (to avoid circular imports)
- MUST NOT import from other security modules (standalone adapter)
"""

from typing import Callable, List, Optional

import frappe

# What frappe.whitelist() registers when ``methods=`` is not given (frappe/__init__.py whitelist()).
FRAPPE_DEFAULT_HTTP_METHODS = ("GET", "POST", "PUT", "DELETE", "QUERY")
POST_ONLY_METHODS = ("POST",)


def _safe_debug_log(message: str) -> None:
    """Safely log debug messages, handling cases where Frappe isn't fully initialized.

    This is needed because decorators execute at import time, before Frappe has
    a site context. frappe.logger() fails without a site context.
    """
    try:
        # Check if we have a valid site context
        if hasattr(frappe.local, "site") and frappe.local.site:
            frappe.logger("verenigingen.security").debug(message)
    except Exception:
        # Silently ignore logging failures during import
        pass


class FrappeWhitelistAdapter:
    """
    Façade for Frappe whitelist registration.

    This class encapsulates the complex logic for registering decorated
    functions with Frappe's whitelist system. It handles:
    - Attribute preservation through decorator chains
    - Adding wrappers to frappe.whitelisted collection
    - Registering HTTP methods in allowed_http_methods_for_whitelisted_func

    INVARIANTS:
    - Never adds non-whitelisted functions to Frappe's whitelist (fail-closed)
    - Preserves HTTP method restrictions from inner function
    - Defaults to POST-only unless the inner @frappe.whitelist(methods=[...]) named methods (opt-in)
    """

    def preserve_whitelist_attribute(self, wrapper: Callable, func: Callable) -> None:
        """
        Preserve __func_is_whitelisted__ attribute from inner function to wrapper.

        This handles the complex chain of decorators and wrapped functions
        that may occur in real-world usage.
        """
        # First, check direct attribute
        if hasattr(func, "__func_is_whitelisted__"):
            wrapper.__func_is_whitelisted__ = func.__func_is_whitelisted__
            _safe_debug_log(f"Preserved __func_is_whitelisted__ from func: {func.__func_is_whitelisted__}")
            return

        # Check for allow_guest attribute (legacy pattern)
        if hasattr(func, "allow_guest") and func.allow_guest:
            wrapper.__func_is_whitelisted__ = True
            _safe_debug_log("Set __func_is_whitelisted__ from allow_guest")
            return

        # Check wrapped function if exists
        if hasattr(func, "__wrapped__"):
            wrapped_func = func.__wrapped__
            if hasattr(wrapped_func, "__func_is_whitelisted__"):
                wrapper.__func_is_whitelisted__ = wrapped_func.__func_is_whitelisted__
                _safe_debug_log(
                    f"Preserved __func_is_whitelisted__ from wrapped: {wrapped_func.__func_is_whitelisted__}"
                )
                return

            # Go deeper if needed
            if hasattr(wrapped_func, "__wrapped__") and hasattr(
                wrapped_func.__wrapped__, "__func_is_whitelisted__"
            ):
                wrapper.__func_is_whitelisted__ = wrapped_func.__wrapped__.__func_is_whitelisted__
                _safe_debug_log(
                    f"Preserved __func_is_whitelisted__ from deep wrapped: "
                    f"{wrapped_func.__wrapped__.__func_is_whitelisted__}"
                )
                return

        # Fallback: check if function is in Frappe's whitelist registry
        if not hasattr(wrapper, "__func_is_whitelisted__"):
            method_path = f"{func.__module__}.{func.__name__}"
            if method_path in getattr(frappe, "_whitelisted_methods", set()):
                wrapper.__func_is_whitelisted__ = True
                _safe_debug_log(f"Set __func_is_whitelisted__ from whitelist registry for {method_path}")
            else:
                # SECURITY FIX: Fail-closed behavior - do NOT assume whitelisted
                frappe.logger("verenigingen.api_security").warning(
                    f"Security decorator applied to function {method_path} which is not in "
                    f"Frappe's whitelist registry. Function will NOT be treated as whitelisted. "
                    f"Ensure @frappe.whitelist() is applied BEFORE security decorators."
                )
                _safe_debug_log(f"Fail-closed: NOT setting __func_is_whitelisted__ for {method_path}")

    def preserve_common_attributes(self, wrapper: Callable, func: Callable) -> None:
        """Preserve other common Frappe attributes from inner function."""
        for attr in ["allow_guest", "_original_func_name"]:
            if hasattr(func, attr):
                setattr(wrapper, attr, getattr(func, attr))

    def is_inner_whitelisted(self, func: Callable) -> bool:
        """Check if the inner function was whitelisted."""
        if not hasattr(frappe, "whitelisted"):
            return False
        return (
            func in frappe.whitelisted
            or getattr(func, "__func_is_whitelisted__", False)
            or (hasattr(func, "__wrapped__") and func.__wrapped__ in frappe.whitelisted)
        )

    def register_wrapper_in_whitelist(self, wrapper: Callable, func: Callable) -> None:
        """
        Add wrapper to Frappe's whitelist collection.

        Frappe's is_whitelisted() checks `if method not in whitelisted`,
        NOT function attributes. We must explicitly add our wrapper.
        """
        if not hasattr(frappe, "whitelisted"):
            return

        if self.is_inner_whitelisted(func):
            # Handle both set and list types (Frappe version differences)
            if isinstance(frappe.whitelisted, set):
                frappe.whitelisted.add(wrapper)
            elif isinstance(frappe.whitelisted, list):
                if wrapper not in frappe.whitelisted:
                    frappe.whitelisted.append(wrapper)
            _safe_debug_log(f"Added wrapper to frappe.whitelisted for {func.__name__}")

    def get_allowed_http_methods(self, func: Callable) -> Optional[List[str]]:
        """Get allowed HTTP methods for a function from Frappe's registry."""
        if not hasattr(frappe, "allowed_http_methods_for_whitelisted_func"):
            return None

        http_methods_dict = frappe.allowed_http_methods_for_whitelisted_func

        if func in http_methods_dict:
            return http_methods_dict[func]
        if hasattr(func, "__wrapped__") and func.__wrapped__ in http_methods_dict:
            return http_methods_dict[func.__wrapped__]

        return None

    def register_http_methods(self, wrapper: Callable, func: Callable) -> None:
        """
        Register allowed HTTP methods for wrapper in Frappe's dict.

        SECURITY: POST-only unless the endpoint opted in explicitly. Frappe's dispatcher
        (frappe.handler.is_valid_http_method) reads this registry, so a GET/PUT/DELETE/QUERY
        for a decorated endpoint is refused there, before the wrapper runs.

        ``@frappe.whitelist()`` without ``methods=`` registers Frappe's all-methods default, which
        used to be copied onto the wrapper verbatim (so even critical_api endpoints were registered
        for GET and only the wrapper's profile check refused it). An explicit ``methods=[...]`` on
        the inner function is the opt-in (reads, PSP/OAuth redirect callbacks) and is passed through.
        """
        if not hasattr(frappe, "allowed_http_methods_for_whitelisted_func"):
            return

        http_methods_dict = frappe.allowed_http_methods_for_whitelisted_func
        allowed_methods = self.get_allowed_http_methods(func)

        if allowed_methods is not None and set(allowed_methods) != set(FRAPPE_DEFAULT_HTTP_METHODS):
            http_methods_dict[wrapper] = allowed_methods
            _safe_debug_log(
                f"Added wrapper to allowed_http_methods_for_whitelisted_func for {func.__name__}: {allowed_methods}"
            )
        elif self.is_inner_whitelisted(func):
            http_methods_dict[wrapper] = list(POST_ONLY_METHODS)
            _safe_debug_log(
                f"Added wrapper to allowed_http_methods_for_whitelisted_func with "
                f"security default (POST only) for {func.__name__}"
            )

    def register_wrapper(self, wrapper: Callable, func: Callable) -> None:
        """
        Complete registration of wrapper with Frappe's whitelist system.

        This is the main entry point that performs all registration steps.
        """
        self.preserve_whitelist_attribute(wrapper, func)
        self.preserve_common_attributes(wrapper, func)
        self.register_wrapper_in_whitelist(wrapper, func)
        self.register_http_methods(wrapper, func)


# Singleton instance for convenience
_frappe_whitelist_adapter: Optional[FrappeWhitelistAdapter] = None


def get_frappe_whitelist_adapter() -> FrappeWhitelistAdapter:
    """Get singleton FrappeWhitelistAdapter instance."""
    global _frappe_whitelist_adapter
    if _frappe_whitelist_adapter is None:
        _frappe_whitelist_adapter = FrappeWhitelistAdapter()
    return _frappe_whitelist_adapter


def _carries_security_wrapper(fn: Callable) -> bool:
    """True if ``fn`` or anything it wraps was produced by this app's security decorators."""
    seen = 0
    while fn is not None and seen < 20:
        if getattr(fn, "_security_protected", False) or getattr(fn, "_security_level", None) is not None:
            return True
        fn = getattr(fn, "__wrapped__", None)
        seen += 1
    return False


class PostOnlyByDefaultRegistry(dict):
    """``frappe.allowed_http_methods_for_whitelisted_func`` with a POST-only default for secured endpoints.

    The usual stack is ``@frappe.whitelist()`` OUTSIDE ``@<security decorator>``. Frappe registers the
    outer result last, with its all-methods default, so a registration made by the security decorator
    (the adapter above) is overwritten and the registry that Frappe's dispatcher consults would let a
    GET through; only the wrapper's profile check refused it, and the HIGH/MEDIUM/LOW/PUBLIC profiles
    allow GET. Whatever the decorator order, the registration passes through here: an endpoint that
    carries one of this app's security wrappers and did not name ``methods=`` is stored as POST-only.
    ``@frappe.whitelist(methods=[...])`` is the explicit opt-in and is stored as given.
    An explicit ``methods=`` naming ALL of Frappe's default methods on a secured endpoint is indistinguishable
    from the default (Frappe stores the same tuple) and therefore becomes POST-only too.
    """

    def __setitem__(self, fn, methods):
        if set(methods) == set(FRAPPE_DEFAULT_HTTP_METHODS) and _carries_security_wrapper(fn):
            methods = list(POST_ONLY_METHODS)
        super().__setitem__(fn, methods)


def install_post_only_default_registry() -> None:
    """Swap Frappe's registry for the POST-only-default one (idempotent, keeps existing entries)."""
    current = frappe.allowed_http_methods_for_whitelisted_func
    if not isinstance(current, PostOnlyByDefaultRegistry):
        frappe.allowed_http_methods_for_whitelisted_func = PostOnlyByDefaultRegistry(current)


# Installed at import: every endpoint module imports api_security_framework (and so this module)
# before its decorators run, so the registry is swapped before the first secured registration.
install_post_only_default_registry()
