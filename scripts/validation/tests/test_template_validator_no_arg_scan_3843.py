#!/usr/bin/env python3
"""#3843: a no-argument run of template_field_validator must scan the app, not scripts/validation.

main() took parent.parent of production/ (scripts/validation) as its base, so the "scan the tree"
mode saw 2 files and reported nothing. The real script is run as a subprocess from an unrelated
cwd, with seeded files inside the checkout: one naming a field that does not exist, one naming a
real field (must not be reported), and one under node_modules and a *.test.js (pre-commit's exclude; neither may be
scanned).

Run with:
    python -m unittest scripts.validation.tests.test_template_validator_no_arg_scan_3843
"""
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_TEMPLATE = _REPO / "scripts" / "validation" / "production" / "template_field_validator.py"
_BOGUS = "no_such_field_3843"
_MIN_FILES = 100  # the app has ~320 html/js files in scope; the old base_dir scanned 2

_JS = """frappe.call({
	method: 'frappe.client.get_list',
	args: {doctype: 'Chapter Board Member', fields: ['parent', '%s']},
});
"""


class TestTemplateValidatorNoArgScan3843(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(dir=_REPO, prefix="seed3843_")
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "bad_3843.js").write_text(_JS % _BOGUS)
        (root / "good_3843.js").write_text(_JS % "chapter_role")
        (root / "bad_3843.test.js").write_text(_JS % _BOGUS)
        (root / "node_modules").mkdir()
        (root / "node_modules" / "vendored_3843.js").write_text(_JS % _BOGUS)
        cls.out = subprocess.run(
            [sys.executable, str(_TEMPLATE)],
            cwd=tempfile.gettempdir(), capture_output=True, text=True, timeout=600,
        ).stdout

    def test_no_arg_run_scans_the_app_tree(self):
        match = re.search(r"Files scanned: (\d+)", self.out)
        self.assertIsNotNone(match, self.out[:500])
        self.assertGreater(int(match.group(1)), _MIN_FILES)

    def test_no_arg_run_reports_a_seeded_unknown_field(self):
        self.assertIn("bad_3843.js", self.out)
        self.assertIn(_BOGUS, self.out)

    def test_no_arg_run_spares_a_real_field_and_honours_the_precommit_exclude(self):
        self.assertNotIn("good_3843.js", self.out)
        self.assertNotIn("vendored_3843.js", self.out)
        self.assertNotIn("bad_3843.test.js", self.out)


if __name__ == "__main__":
    unittest.main()
