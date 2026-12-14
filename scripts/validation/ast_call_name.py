"""Shared stdlib-only AST helper (#2932): the name a Call node calls, as written.

Four `_call_name` copies lived in cache_guard_audit.py, cache_guard_validator.py,
vacuous_error_log_test_validator.py and weakened_test_validator.py. Three returned None for
an unnameable callee and one returned "". This module keeps the None form; the one caller
that needs "" (vacuous_error_log_test_validator) applies `or ""` at its call site.
`scripts/validation/tests/test_ast_call_name_2932.py` pins every node shape and caller.
Stdlib only, so the pre-commit-style CI job (no frappe) can import it.
"""

import ast


def call_name(node):
    """`self.foo(...)` -> "foo", `foo(...)` -> "foo".

    Returns None when the callee is neither a Name nor an Attribute: `f()()`,
    `fns[0](...)`, `(lambda: 1)()`.
    """
    f = node.func
    if isinstance(f, ast.Attribute):
        return f.attr
    if isinstance(f, ast.Name):
        return f.id
    return None
