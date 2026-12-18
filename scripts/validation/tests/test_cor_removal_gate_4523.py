#!/usr/bin/env python3
"""#4523: a Critical Operation Rule fixture row may not be deleted without a removal patch.

Each case builds a REAL throwaway git repo (base commit, then a HEAD edit), copies the
validator into it (it derives its repo root from its own location) and runs it as the CI
step does: `critical_operation_rule_orphan_validator.py --base-sha <base>`.
Set COR_GATE_VALIDATOR to point the tests at another copy of the script (used for the red run).
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

_VALIDATOR = Path(
    os.environ.get(
        "COR_GATE_VALIDATOR",
        Path(__file__).resolve().parents[1] / "critical_operation_rule_orphan_validator.py",
    )
)
_FIXTURE = "verenigingen/fixtures/critical_operation_rule.json"
_SIBLING = "verenigingen/fixtures/critical_operation_rule_ponto_debug.json"
_PATCH = "verenigingen/patches/v2_2/remove_dead_x_critical_operation_rule_9999.py"


def _cor4523_git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _cor4523_write_rows(repo, rel, names):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([{"doctype": "Critical Operation Rule", "operation_name": n} for n in names]))


def _cor4523_write_patch(repo, source):
    path = repo / _PATCH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)


class CorRemovalGateTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        _cor4523_git(self.repo, "init", "-q")
        _cor4523_write_rows(self.repo, _FIXTURE, ["keep_me", "drop_me"])
        _cor4523_write_rows(self.repo, _SIBLING, ["sibling_rule"])
        target = self.repo / "scripts/validation/critical_operation_rule_orphan_validator.py"
        target.parent.mkdir(parents=True)
        shutil.copyfile(_VALIDATOR, target)
        _cor4523_git(self.repo, "add", "-A")
        _cor4523_git(self.repo, "commit", "-qm", "base")
        self.base = _cor4523_git(self.repo, "rev-parse", "HEAD")

    def tearDown(self):
        self._tmp.cleanup()

    def _run_cor_removal_gate(self, base=None):
        return subprocess.run(
            ["python3", "scripts/validation/critical_operation_rule_orphan_validator.py",
             "--base-sha", base or self.base],
            cwd=self.repo, capture_output=True, text=True,
        )

    def test_removal_without_a_patch_fails_and_names_the_row(self):
        _cor4523_write_rows(self.repo, _FIXTURE, ["keep_me"])
        ran = self._run_cor_removal_gate()
        self.assertEqual(ran.returncode, 1, ran.stdout + ran.stderr)
        self.assertIn("'drop_me'", ran.stdout)
        self.assertNotIn("keep_me", ran.stdout)

    def test_removal_listed_in_a_dead_rules_list_passes(self):
        _cor4523_write_rows(self.repo, _FIXTURE, ["keep_me"])
        _cor4523_write_patch(self.repo, 'DEAD_RULES = [\n    "drop_me",\n]\n\ndef execute():\n    pass\n')
        ran = self._run_cor_removal_gate()
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)

    def test_removal_listed_as_a_lone_string_constant_passes(self):
        _cor4523_write_rows(self.repo, _FIXTURE, ["keep_me"])
        _cor4523_write_patch(self.repo, 'DEAD_RULE = "drop_me"\n')
        self.assertEqual(self._run_cor_removal_gate().returncode, 0)

    def test_a_name_only_in_prose_or_a_function_body_is_not_a_declaration(self):
        # Control: the name appears in the patch file, but not as a module-level literal.
        _cor4523_write_rows(self.repo, _FIXTURE, ["keep_me"])
        _cor4523_write_patch(self.repo, '"""Removes drop_me."""\n\ndef execute():\n    x = ["drop_me"]\n')
        self.assertEqual(self._run_cor_removal_gate().returncode, 1)

    def test_a_patch_for_a_different_name_does_not_cover_the_removal(self):
        _cor4523_write_rows(self.repo, _FIXTURE, ["keep_me"])
        _cor4523_write_patch(self.repo, 'DEAD_RULES = ["some_other_rule"]\n')
        self.assertEqual(self._run_cor_removal_gate().returncode, 1)

    def test_no_removal_passes(self):
        _cor4523_write_rows(self.repo, _FIXTURE, ["keep_me", "drop_me", "brand_new"])
        self.assertEqual(self._run_cor_removal_gate().returncode, 0)

    def test_a_rename_without_a_patch_fails(self):
        _cor4523_write_rows(self.repo, _FIXTURE, ["keep_me", "drop_me_renamed"])
        ran = self._run_cor_removal_gate()
        self.assertEqual(ran.returncode, 1, ran.stdout + ran.stderr)
        self.assertIn("'drop_me'", ran.stdout)

    def test_moving_a_row_to_a_sibling_fixture_file_is_not_a_removal(self):
        _cor4523_write_rows(self.repo, _FIXTURE, ["keep_me"])
        _cor4523_write_rows(self.repo, _SIBLING, ["sibling_rule", "drop_me"])
        self.assertEqual(self._run_cor_removal_gate().returncode, 0)

    def test_a_removal_from_a_sibling_fixture_file_is_caught(self):
        _cor4523_write_rows(self.repo, _SIBLING, [])
        ran = self._run_cor_removal_gate()
        self.assertEqual(ran.returncode, 1)
        self.assertIn("'sibling_rule'", ran.stdout)

    def test_a_bad_base_sha_fails_closed(self):
        _cor4523_write_rows(self.repo, _FIXTURE, ["keep_me"])
        ran = self._run_cor_removal_gate(base="0" * 40)
        self.assertEqual(ran.returncode, 2, ran.stdout + ran.stderr)
        self.assertIn("failed closed", ran.stdout)

    def test_a_base_commit_without_a_fixture_dir_fails_closed(self):
        _cor4523_git(self.repo, "checkout", "-q", "--orphan", "bare")
        _cor4523_git(self.repo, "rm", "-rqf", "--cached", "verenigingen")
        (self.repo / "empty.txt").write_text("x")
        _cor4523_git(self.repo, "add", "empty.txt")
        _cor4523_git(self.repo, "commit", "-qm", "no fixtures")
        bare = _cor4523_git(self.repo, "rev-parse", "HEAD")
        _cor4523_git(self.repo, "checkout", "-q", "-f", self.base)
        ran = self._run_cor_removal_gate(base=bare)
        self.assertEqual(ran.returncode, 2, ran.stdout + ran.stderr)


if __name__ == "__main__":
    unittest.main()
