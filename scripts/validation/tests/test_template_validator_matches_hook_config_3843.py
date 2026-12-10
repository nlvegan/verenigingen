#!/usr/bin/env python3
"""#3843: template_field_validator's no-argument scan must stay in step with its pre-commit hook.

The validator carries a copy of the hook's `exclude:` regex and its `files:` extensions so a
no-argument run scans what pre-commit would feed it. A copy drifts, so read the hook config and
compare, instead of trusting the comment.
"""
import importlib.util
import re
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "validation" / "production" / "template_field_validator.py"
EXTENSIONS_3843 = ("html", "js", "htm", "jsx", "mjs", "json", "py", "html.bak", "js.map")


def _hook_3843():
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())
    for repo in config["repos"]:
        for hook in repo.get("hooks", []):
            if hook["id"] == "template-field-validator":
                return hook
    raise AssertionError("template-field-validator hook not found")


def _module_3843():
    spec = importlib.util.spec_from_file_location("template_field_validator_3843", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TemplateValidatorMatchesHookConfig3843(unittest.TestCase):
    def test_exclude_pattern_equals_the_hook_exclude(self):
        self.assertEqual(_module_3843()._PRECOMMIT_EXCLUDE.pattern, _hook_3843()["exclude"])

    def test_walk_extensions_match_the_hook_files_regex(self):
        files_re = re.compile(_hook_3843()["files"])
        with tempfile.TemporaryDirectory() as tmp:
            names = [f"sample_3843.{ext}" for ext in EXTENSIONS_3843]
            for name in names:
                (Path(tmp) / name).write_text("")
            walked = {Path(p).name for p in _module_3843()._walk_scannable_files(tmp)}
        self.assertEqual(walked, {n for n in names if files_re.search(n)})
        self.assertIn("sample_3843.js", walked)  # control: the comparison is not vacuously empty


if __name__ == "__main__":
    unittest.main()
