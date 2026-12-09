"""Shared stdlib-only AST helper (#1557): resolve a Name/Attribute chain to a dotted string.

Three near-identical `_dotted_name` copies lived in test_quality_enforcer.py (returning ""),
submittability_drift_validator.py and verenigingen/tests/security/test_log_security_event_valid_types.py
(returning None). They were behaviourally identical apart from that sentinel. This module keeps
the None form; `scripts/validation/tests/test_ast_dotted_name_1557.py` pins every node shape.
Stdlib only, so the pre-commit-style CI job (no frappe) can import it.
"""

import ast


def dotted_name(node):
    """`frappe.db.exists` (Attribute of Attribute of Name) -> "frappe.db.exists".

    Returns None for anything that is not a plain Name/Attribute chain: a Call result,
    a Subscript (`a[0].b`), a constant, or a chain whose root is not a Name.
    """
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None
