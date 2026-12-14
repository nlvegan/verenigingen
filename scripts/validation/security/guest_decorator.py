"""Shared reading of ``allow_guest`` from a ``frappe.whitelist`` decorator (#1077).

Real signature (``frappe/__init__.py``): ``whitelist(allow_guest=False,
xss_safe=False, methods=None)``, so ``@frappe.whitelist(True)`` is a guest
endpoint exactly like ``@frappe.whitelist(allow_guest=True)``. The three AST
security validators each read only the keyword form of a *literal*, which made
the positional form and any non-literal value (``allow_guest=SOME_CONST``,
``**opts``, ``*args``) look like "not a guest endpoint" (the #1063 blind spots).

An access scanner must fail closed: a value that cannot be resolved statically
counts as guest-reachable, never as safe.
"""
import ast


def _is_whitelist_call(decorator: ast.expr) -> bool:
    target = decorator.func
    name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
    return name == "whitelist"


def decorator_allows_guest(decorator: ast.expr) -> bool:
    """True when the decorator is, or may be, ``allow_guest=True``.

    The keyword form is honoured on any call decorator (the validators' existing
    behaviour). The positional form and ``*args`` only mean allow_guest on
    ``whitelist``; on another decorator the first positional is something else.
    """
    if not isinstance(decorator, ast.Call):
        return False
    for keyword in decorator.keywords:
        if keyword.arg is None:  # **kwargs: could carry allow_guest
            return True
        if keyword.arg == "allow_guest":
            return _may_be_true(keyword.value)
    if _is_whitelist_call(decorator) and decorator.args:
        return _may_be_true(decorator.args[0])
    return False


def _may_be_true(value: ast.expr) -> bool:
    if isinstance(value, ast.Constant):
        return bool(value.value)
    return True  # Starred, Name, Attribute, call...: unverifiable, fail closed


def function_allows_guest(node) -> bool:
    return any(decorator_allows_guest(d) for d in node.decorator_list)
