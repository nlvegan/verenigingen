#!/usr/bin/env python3
"""#3849: the Jinja-in-JS check must ignore comments but still flag code and string literals.

The real script is run as a subprocess on seeded files under verenigingen/ (the check only
applies to app files). Jinja in a // or block comment is documentation, not injection; Jinja
in code or in a string literal is the real hazard, and a `//` inside a string ("http://x")
must not hide Jinja that follows it on the same line.

Run with:
    python -m unittest scripts.validation.tests.test_template_validator_jinja_in_js_comments_3849
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_TEMPLATE = _REPO / "scripts" / "validation" / "production" / "template_field_validator.py"
_MSG = "Jinja2 template syntax found"

_CASES = {
    "block": "/**\n * Jinja {{ _(\"x\") }} replaced by text\n */\nvar a = 1;\n",
    "line": "var a = 1; // {{ _(\"x\") }} is rendered server side\n// {{ title|upper }}\n",
    "code": "var a = {{ title|upper }};\n",
    "string": "var a = '{{ _(\"x\") }}';\n",
    "slashes_in_string": "var u = 'http://x'; var t = '{{ _(\"x\") }}';\n",
    # a regex literal must never make the blanker hide real Jinja (fail safe)
    "regex_split": "var p = s.split(/\\//); x = {{ frappe.session.user }};\n",
    "regex_replace": "s.replace(/\\/\\//g, '{{ frappe.session.user }}');\n",
    "regex_class": "s.match(/[//]/); x = {{ y }};\n",
    "stray_backtick": "var r = /`/;\nvar t = `{{ frappe.session.user }}`;\n",
    "stray_quote": "var r = /'/;\nvar a = {{ title|upper }};\n",
    "after_block_on_line": "/* c */ var t = '{{ _(\"x\") }}';\n",
}


class TestTemplateValidatorJinjaInJsComments3849(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(dir=_REPO / "verenigingen", prefix="seed3849_")
        cls.addClassCleanup(tmp.cleanup)
        cls.out = {}
        for name, body in _CASES.items():
            path = Path(tmp.name) / f"{name}_3849.js"
            path.write_text(body)
            cls.out[name] = subprocess.run(
                [sys.executable, str(_TEMPLATE), str(path)],
                cwd=tempfile.gettempdir(), capture_output=True, text=True, timeout=120,
            ).stdout

    def test_jinja_in_a_block_comment_is_not_flagged(self):
        self.assertNotIn(_MSG, self.out["block"])

    def test_jinja_in_line_comments_is_not_flagged(self):
        self.assertNotIn(_MSG, self.out["line"])

    def test_jinja_in_code_is_flagged(self):
        self.assertIn(_MSG, self.out["code"])

    def test_jinja_in_a_string_literal_is_flagged(self):
        self.assertIn(_MSG, self.out["string"])

    def test_slashes_inside_a_string_do_not_hide_later_jinja(self):
        self.assertIn(_MSG, self.out["slashes_in_string"])

    def test_jinja_after_a_closed_block_comment_on_the_same_line_is_flagged(self):
        self.assertIn(_MSG, self.out["after_block_on_line"])

    def test_jinja_after_a_regex_literal_is_flagged(self):
        for name in ("regex_split", "regex_replace", "regex_class"):
            with self.subTest(name):
                self.assertIn(_MSG, self.out[name])

    def test_a_stray_backtick_in_a_regex_does_not_hide_a_later_template_literal(self):
        self.assertIn("Line 2: " + _MSG, self.out["stray_backtick"])

    def test_a_stray_quote_in_a_regex_is_reset_at_the_newline(self):
        self.assertIn("Line 2: " + _MSG, self.out["stray_quote"])

    def test_flagged_line_number_survives_a_preceding_block_comment(self):
        # block comment spans lines 1-3; the finding must still say line 5
        path_body = "/*\n a\n b\n*/\nvar t = '{{ _(\"x\") }}';\n"
        with tempfile.TemporaryDirectory(dir=_REPO / "verenigingen", prefix="seed3849_") as d:
            p = Path(d) / "lines_3849.js"
            p.write_text(path_body)
            out = subprocess.run(
                [sys.executable, str(_TEMPLATE), str(p)],
                cwd=tempfile.gettempdir(), capture_output=True, text=True, timeout=120,
            ).stdout
        self.assertIn("Line 5: " + _MSG, out)


if __name__ == "__main__":
    unittest.main()
