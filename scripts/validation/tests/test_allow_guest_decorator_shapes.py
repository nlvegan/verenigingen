#!/usr/bin/env python3
"""#1077: the three AST security validators read ``allow_guest`` from the keyword
literal only, so ``@frappe.whitelist(True)`` (real signature:
``whitelist(allow_guest=False, xss_safe=False, methods=None)``) and a
non-literal value (``allow_guest=SOME_CONST``, ``**opts``, ``*args``) read as
"not a guest endpoint". Each shape is driven through each validator's own
per-function entry point, with real False/non-guest controls.

Pure Python; run: python -m unittest discover -s scripts/validation/tests -p 'test_allow_guest_decorator_shapes.py'
"""
import ast
import importlib.util
import sys
import textwrap
import unittest
from pathlib import Path

_SEC = Path(__file__).resolve().parents[1] / "security"


def _load_guest_validator_module(name):
    spec = importlib.util.spec_from_file_location(name, _SEC / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


api_sec = _load_guest_validator_module("api_security_validator")
detector = _load_guest_validator_module("insecure_api_detector")
typesafe = _load_guest_validator_module("whitelist_type_safety_validator")

# (label, decorator source, expected guest?)
SHAPES = [
    ("keyword True (control)", "@frappe.whitelist(allow_guest=True)", True),
    ("keyword False (control)", "@frappe.whitelist(allow_guest=False)", False),
    ("no args (control)", "@frappe.whitelist()", False),
    ("positional True", "@frappe.whitelist(True)", True),
    ("positional False (control)", "@frappe.whitelist(False)", False),
    ("positional + methods (control)", "@frappe.whitelist(False, methods=['POST'])", False),
    ("positional non-literal", "@frappe.whitelist(GUEST_FLAG)", True),
    ("keyword non-literal", "@frappe.whitelist(allow_guest=GUEST_FLAG)", True),
    ("keyword attribute", "@frappe.whitelist(allow_guest=settings.GUEST)", True),
    ("**kwargs", "@frappe.whitelist(**OPTS)", True),
    ("*args", "@frappe.whitelist(*OPTS)", True),
    ("keyword after other kw", "@frappe.whitelist(methods=['GET'], allow_guest=True)", True),
    # first positional of a non-whitelist decorator is NOT allow_guest
    ("other decorator positional (control)", "@frappe.whitelist()\n@rate_limit(True)", False),
]


def _function_source(decorators):
    return "import frappe\n\n" + decorators + "\ndef endpoint(member_id: str):\n    return member_id\n"


def _function_node(decorators):
    src = _function_source(decorators)
    tree = ast.parse(src)
    return next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)), src


def _api_security_guest(decorators):
    node, src = _function_node(decorators)
    profile = api_sec.APISecurityValidator()._create_security_profile(node, Path("x.py"), src, set())
    return not profile.requires_authentication


def _detector_guest(decorators):
    node, src = _function_node(decorators)
    endpoint = detector.InsecureAPIDetector()._analyze_function(node, Path("x.py"), src)
    return bool(endpoint.allow_guest)


def _typesafety_guest(decorators):
    node, src = _function_node(decorators)
    return bool(typesafe.WhitelistTypeSafetyValidator()._analyze_function(node, "x.py", src).has_allow_guest)


READERS = {
    "api_security_validator": _api_security_guest,
    "insecure_api_detector": _detector_guest,
    "whitelist_type_safety_validator": _typesafety_guest,
}


class AllowGuestShapesTest(unittest.TestCase):
    def test_every_shape_through_every_validator(self):
        for validator, reader in READERS.items():
            for label, decorators, expected in SHAPES:
                with self.subTest(validator=validator, shape=label):
                    self.assertEqual(reader(decorators), expected)

    def test_control_the_shape_table_has_guest_and_non_guest_rows(self):
        flags = {expected for _, _, expected in SHAPES}
        self.assertEqual(flags, {True, False})


if __name__ == "__main__":
    unittest.main()
