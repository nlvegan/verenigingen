#!/usr/bin/env python3
"""#1557: one shared `dotted_name` AST helper, pinned for every node shape.

Three byte-near-identical `_dotted_name` copies (two returning None, one returning "")
were consolidated into scripts/validation/ast_dotted_name.py. Pure stdlib; run with
`python -m unittest discover -s scripts/validation/tests`.
"""
import ast
import importlib.util
import re
import sys
import unittest
from pathlib import Path

_VALIDATION = Path(__file__).resolve().parents[1]
_REPO = _VALIDATION.parents[1]


def _load_shared_module_1557():
    spec = importlib.util.spec_from_file_location("ast_dotted_name", _VALIDATION / "ast_dotted_name.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _expr_1557(src):
    return ast.parse(src, mode="eval").body


class TestSharedDottedName1557(unittest.TestCase):
    def setUp(self):
        self.dotted_name = _load_shared_module_1557().dotted_name

    def test_name(self):
        self.assertEqual(self.dotted_name(_expr_1557("frappe")), "frappe")

    def test_attribute_chain(self):
        self.assertEqual(self.dotted_name(_expr_1557("frappe.db.exists")), "frappe.db.exists")
        self.assertEqual(self.dotted_name(_expr_1557("a.b")), "a.b")

    def test_call_result_is_not_a_chain(self):
        self.assertIsNone(self.dotted_name(_expr_1557("f()")))
        self.assertIsNone(self.dotted_name(_expr_1557("f().x")))
        self.assertIsNone(self.dotted_name(_expr_1557("a.f().x.y")))

    def test_subscript_is_not_a_chain(self):
        self.assertIsNone(self.dotted_name(_expr_1557("a[0]")))
        self.assertIsNone(self.dotted_name(_expr_1557("a[0].b")))

    def test_constant_and_other_nodes(self):
        self.assertIsNone(self.dotted_name(_expr_1557("'a.b'")))
        self.assertIsNone(self.dotted_name(_expr_1557("(a, b)")))
        self.assertIsNone(self.dotted_name(None))

    def test_no_local_copy_survives(self):
        """Every former copy now uses the shared helper (control: the shared module itself
        is the only definer of a `def dotted_name`)."""
        consumers = [
            _VALIDATION / "test_quality_enforcer.py",
            _VALIDATION / "submittability_drift_validator.py",
            _REPO / "verenigingen/tests/security/test_log_security_event_valid_types.py",
        ]
        for path in consumers:
            text = path.read_text()
            self.assertIsNone(re.search(r"^\s*def _dotted_name\(", text, re.M), path)
            self.assertIn("ast_dotted_name", text, path)
        self.assertRegex((_VALIDATION / "ast_dotted_name.py").read_text(), r"(?m)^def dotted_name\(")


if __name__ == "__main__":
    unittest.main()
