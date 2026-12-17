"""#3941: ONE IBAN normalisation rule (strip all whitespace, upper-case, nothing else).

The rule lives in ``verenigingen.utils.validation.iban_validator.normalize_iban``. The
copies it replaced (``_normalise_iban`` in the Member payment mixin, ``normalize_iban`` in the
DD batch controller, ``SEPAMandateManager._normalize_iban``) are gone; the census test fails
if one comes back under any of those names.
"""

import ast
import pathlib
import unittest

import verenigingen
from verenigingen.utils.validation.iban_validator import normalize_iban

COPY_NAMES = {"_normalise_iban", "_normalize_iban", "normalise_iban"}
APP_ROOT = pathlib.Path(verenigingen.__file__).resolve().parent


class TestNormalizeIbanRule(unittest.TestCase):
    def test_strips_every_kind_of_whitespace_and_uppercases(self):
        for raw in (
            "nl91 abna 0417 1643 00",
            "NL91\tABNA\n0417\r\n1643 00",
            "  nl91abna0417164300  ",
            "NL91ABNA0417164300",
        ):
            self.assertEqual(normalize_iban(raw), "NL91ABNA0417164300", repr(raw))

    def test_nothing_else_is_stripped(self):
        """Control: a hyphen is not formatting (the SEPAMandateManager copy used to drop it)."""
        self.assertEqual(normalize_iban("nl91-abna"), "NL91-ABNA")
        self.assertNotEqual(normalize_iban("NL91-ABNA0417164300"), normalize_iban("NL91ABNA0417164300"))

    def test_empty_and_none(self):
        self.assertEqual(normalize_iban(None), "")
        self.assertEqual(normalize_iban(""), "")
        self.assertEqual(normalize_iban(" \t "), "")


class TestNoIbanNormaliserCopies(unittest.TestCase):
    def _definitions(self):
        for path in APP_ROOT.rglob("*.py"):
            if "/tests/" in path.as_posix() or "node_modules" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield path, node.name

    def test_no_second_iban_normaliser_is_defined(self):
        found = [(str(p.relative_to(APP_ROOT)), n) for p, n in self._definitions() if n in COPY_NAMES]
        self.assertEqual(found, [])

    def test_no_other_normalize_iban_definition(self):
        defs = [str(p.relative_to(APP_ROOT)) for p, n in self._definitions() if n == "normalize_iban"]
        self.assertEqual(defs, ["utils/validation/iban_validator.py"])

    def test_census_sees_a_copy_when_one_exists(self):
        """Control for the two tests above: the walker finds a definition by name."""
        names = {n for _, n in self._definitions()}
        self.assertIn("normalize_iban", names)
