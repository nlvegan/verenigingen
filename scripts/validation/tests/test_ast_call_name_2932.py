#!/usr/bin/env python3
"""#2932 (first slice): four `_call_name` clones became one `ast_call_name.call_name`.

Each caller keeps its own old behaviour, frozen below as a reference copy of the
pre-consolidation body, and is compared on the SAME AST inputs. Pure stdlib; run with
`python -m unittest discover -s scripts/validation/tests`.
"""
import ast
import importlib.util
import sys
import unittest
from pathlib import Path

_VALIDATION = Path(__file__).resolve().parents[1]

# Every callee shape: Name, Attribute, nested Attribute, and the unnameable ones.
_SHAPES = [
    "foo(1)",
    "self.foo(1)",
    "a.b.c.set_user('x')",
    "f()()",
    "fns[0](1)",
    "(lambda: 1)()",
    "a.b().c()",
    "super().setUp()",
    "(a if b else c)(1)",
]


def _calls():
    return [ast.parse(src, mode="eval").body for src in _SHAPES]


def _old_none(node):  # cache_guard_audit / cache_guard_validator / weakened_test_validator
    f = node.func
    if isinstance(f, ast.Attribute):
        return f.attr
    if isinstance(f, ast.Name):
        return f.id
    return None


def _old_empty(node):  # vacuous_error_log_test_validator
    return _old_none(node) or ""


def _load_module_2932(name):
    spec = importlib.util.spec_from_file_location(name, _VALIDATION / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestSharedCallName2932(unittest.TestCase):
    def test_shared_helper_pins_every_shape(self):
        call_name = _load_module_2932("ast_call_name").call_name
        got = [call_name(c) for c in _calls()]
        self.assertEqual(got, ["foo", "foo", "set_user", None, None, None, "c", "setUp", None])

    def test_each_caller_matches_its_old_behaviour(self):
        for mod in ("cache_guard_audit", "cache_guard_validator", "weakened_test_validator"):
            fn = _load_module_2932(mod)._call_name
            self.assertEqual([fn(c) for c in _calls()], [_old_none(c) for c in _calls()], mod)

    def test_vacuous_validator_keeps_empty_string_sentinel(self):
        # _own_calls is the only reader of the name; it must still yield "" (not None)
        mod = _load_module_2932("vacuous_error_log_test_validator")
        fn = ast.parse("def t():\n    f()()\n    self.foo()\n    fns[0]()\n").body[0]
        names = [n for n, _ in mod._own_calls(fn)]
        self.assertTrue(all(isinstance(n, str) for n in names), names)
        self.assertEqual(sorted(names), ["", "", "f", "foo"])

    def test_no_clone_definitions_remain(self):
        for mod in (
            "cache_guard_audit",
            "cache_guard_validator",
            "vacuous_error_log_test_validator",
            "weakened_test_validator",
        ):
            tree = ast.parse((_VALIDATION / f"{mod}.py").read_text())
            defs = [n.name for n in tree.body if isinstance(n, ast.FunctionDef)]
            self.assertNotIn("_call_name", defs, mod)
            self.assertTrue(
                any(
                    isinstance(n, ast.ImportFrom) and n.module == "ast_call_name"
                    for n in tree.body
                ),
                mod,
            )


if __name__ == "__main__":
    unittest.main()
