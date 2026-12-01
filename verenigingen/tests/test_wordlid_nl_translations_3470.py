"""/word-lid is guest-facing and aimed at Dutch applicants (#3470).

Every literal ``_("...")`` / ``__("...")`` in the sign-up flow must have a row in
``translations/nl.csv``, or the applicant gets English refusals and labels.
"""

import ast
import csv
import os
import re

import frappe

from verenigingen.services.member.application.short_application_validation import REQUIRED_FIELDS
from verenigingen.tests.utils.base import VereningingenTestCase

APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NL_CSV = os.path.join(APP_ROOT, "translations", "nl.csv")
WORDLID_FILES = (
    "services/member/application/short_application_validation.py",
    "api/short_application.py",
    "www/word_lid.py",
    "www/word-lid.html",
    "public/js/short_application.js",
    "www/word-lid-bevestig.html",
    "services/member/application/door_plans.py",
)
#: Borrowed/identical in Dutch (loanword), so an identity row is legitimate.
IDENTITY_ALLOWED = {"Magazine", "IBAN"}
#: Strings whose source text is already Dutch; a nl row would be an identity mapping.
DUTCH_SOURCE = {
    "Er ging iets mis. Probeer het later opnieuw.",
    "Bekijk de status van je aanmelding",
}
_TEMPLATE_CALL = re.compile(r"""\b_{1,2}\(\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')""")


def _literal_strings(relpath):
    with open(os.path.join(APP_ROOT, relpath), encoding="utf-8") as handle:
        text = handle.read()
    if relpath.endswith(".py"):
        found = []
        for node in ast.walk(ast.parse(text)):
            is_call = isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_"
            if is_call and node.args and isinstance(node.args[0], ast.Constant):
                found.append(node.args[0].value)
        return found
    return [ast.literal_eval(m.group(1)) for m in _TEMPLATE_CALL.finditer(text)]


def _nl_rows():
    with open(NL_CSV, encoding="utf-8", newline="") as handle:
        return {row[0]: row[1] for row in csv.reader(handle) if len(row) >= 2}


class TestWordLidNlTranslations(VereningingenTestCase):
    def test_every_literal_wordlid_string_has_a_dutch_row(self):
        rows = _nl_rows()
        scanned = {path: _literal_strings(path) for path in WORDLID_FILES}
        self.assertGreater(sum(map(len, scanned.values())), 80, "scan found too few strings (control)")
        missing = sorted(
            {s for strings in scanned.values() for s in strings if s not in rows and s not in DUTCH_SOURCE}
        )
        self.assertEqual(missing, [], f"{len(missing)} /word-lid strings missing from nl.csv")

    def test_wordlid_translations_are_real_translations(self):
        rows = _nl_rows()
        for path in WORDLID_FILES:
            for source in _literal_strings(path):
                if source in DUTCH_SOURCE:
                    continue
                translation = rows.get(source, "").strip()
                self.assertTrue(translation, f"blank translation: {source!r}")
                if source not in IDENTITY_ALLOWED:
                    self.assertNotEqual(translation, source, f"identity row: {source!r}")

    def test_translations_keep_their_placeholders(self):
        rows = _nl_rows()
        for path in WORDLID_FILES:
            for source in _literal_strings(path):
                if source in rows:
                    self.assertEqual(
                        sorted(re.findall(r"\{\d+\}", source)),
                        sorted(re.findall(r"\{\d+\}", rows[source])),
                        f"placeholder mismatch: {source!r}",
                    )

    def test_required_field_labels_translated_at_runtime_are_in_nl_csv(self):
        # validation does _(label) on a variable, which no extractor can see
        rows = _nl_rows()
        for label in REQUIRED_FIELDS.values():
            self.assertIn(label, rows)

    def test_refusal_renders_in_dutch_for_a_dutch_session(self):
        source = "This payment plan is not available."
        previous = frappe.local.lang
        try:
            frappe.local.lang = "nl"
            frappe.local.lang_full_dict = None
            self.assertNotEqual(frappe._(source), source)
        finally:
            frappe.local.lang = previous
            frappe.local.lang_full_dict = None
