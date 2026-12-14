"""#4091: one whitelisted `derive_bic_from_iban` wrapper, one return shape.

Two whitelisted wrappers shared a name with the core helper
(`utils.validation.iban_validator.derive_bic_from_iban`, `-> Optional[str]`):
`api/member/sepa_api.py` returned `{"bic": ...}` and `member_utils.py` returned a
bare str. The only browser caller (member.js, via the `...doctype.member.member.`
re-export) reads `r.message.bic`, i.e. the dict. #4071 was a Python caller reading
the str wrapper as a dict. The str copy had no non-test reader and is deleted.

These tests drive the real import path, the real whitelist registry and the real
dotted path the form script calls.
"""

import ast
import importlib
import os
import re

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase

MEMBER_UTILS = "verenigingen.verenigingen.doctype.member.member_utils"
SEPA_API = "verenigingen.api.member.sepa_api"
MEMBER_FORM_PATH = "verenigingen.verenigingen.doctype.member.member.derive_bic_from_iban"
CORE_HELPER = "verenigingen.utils.validation.iban_validator"
# ABNA bank code: the core helper derives ABNANL2A (asserted from the core helper below).
DUTCH_IBAN = "NL02ABNA0123456789"


class TestOneBicWrapper4091(VereningingenTestCase):
    def test_member_utils_no_longer_exposes_a_second_wrapper(self):
        module = importlib.import_module(MEMBER_UTILS)
        self.assertFalse(
            hasattr(module, "derive_bic_from_iban"),
            "member_utils must not carry its own str-returning derive_bic_from_iban",
        )

    def test_no_whitelisted_wrapper_besides_sepa_api_and_the_core_helper(self):
        """The core helper's own pre-existing POST-only whitelist (returns the bare str) is not
        a wrapper and is untouched here; see the PR body. The point is that member_utils is gone."""
        for name in (MEMBER_UTILS, SEPA_API, MEMBER_FORM_PATH.rsplit(".", 1)[0]):
            importlib.import_module(name)
        whitelisted = [
            fn for fn in frappe.whitelisted if getattr(fn, "__name__", "") == "derive_bic_from_iban"
        ]
        self.assertEqual(
            sorted(fn.__module__ for fn in whitelisted),
            sorted([CORE_HELPER, SEPA_API]),
            "only the sepa_api wrapper (plus the core helper itself) may be whitelisted under this name",
        )

    def test_exactly_two_definitions_in_the_app_the_core_helper_and_the_wrapper(self):
        import verenigingen

        root = os.path.dirname(os.path.abspath(verenigingen.__file__))
        found = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in ("tests", "node_modules", "__pycache__")]
            for fname in filenames:
                if not fname.endswith(".py") or fname.startswith("test_"):
                    continue
                path = os.path.join(dirpath, fname)
                with open(path, encoding="utf-8") as fh:
                    tree = ast.parse(fh.read())
                if any(
                    isinstance(n, ast.FunctionDef) and n.name == "derive_bic_from_iban"
                    for n in ast.walk(tree)
                ):
                    found.append(os.path.relpath(path, root))
        self.assertEqual(sorted(found), ["api/member/sepa_api.py", "utils/validation/iban_validator.py"])

    def test_form_dotted_path_is_whitelisted_and_returns_the_dict_shape(self):
        fn = frappe.get_attr(MEMBER_FORM_PATH)
        self.assertIn(fn, frappe.whitelisted)
        core = importlib.import_module(CORE_HELPER).derive_bic_from_iban
        expected = core(DUTCH_IBAN)
        self.assertEqual(expected, "ABNANL2A", "fixture IBAN must have a derivable BIC")
        self.assertEqual(frappe.call(MEMBER_FORM_PATH, iban=DUTCH_IBAN), {"bic": expected})

    def test_underivable_iban_returns_the_dict_with_none_not_a_bare_none(self):
        """Control: an unknown bank is `{"bic": None}`, which the form reads as 'enter manually'."""
        core = importlib.import_module(CORE_HELPER).derive_bic_from_iban
        unknown = "NL91UNKN0123456789"
        self.assertIsNone(core(unknown), "control: this IBAN must be underivable")
        self.assertEqual(frappe.call(MEMBER_FORM_PATH, iban=unknown), {"bic": None})

    def test_every_js_caller_of_a_derive_bic_path_reads_the_dict_shape(self):
        import verenigingen

        root = os.path.dirname(os.path.abspath(verenigingen.__file__))
        callers = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in ("tests", "node_modules", "__pycache__")]
            for fname in filenames:
                if not fname.endswith((".js", ".html")) or fname.endswith(".min.js"):
                    continue
                path = os.path.join(dirpath, fname)
                with open(path, encoding="utf-8", errors="ignore") as fh:
                    text = fh.read()
                for m in re.finditer(r"""['"]([\w.]*\.derive_bic_from_iban)['"]""", text):
                    callers.append((os.path.relpath(path, root), m.group(1), text[m.end() :][:1200]))
        self.assertTrue(callers, "control: member.js must be found calling the wrapper")
        for path, method, following in callers:
            with self.subTest(path=path):
                self.assertEqual(method, MEMBER_FORM_PATH)
                self.assertIn("r.message.bic", following, f"{path} must read the {{bic}} dict")
