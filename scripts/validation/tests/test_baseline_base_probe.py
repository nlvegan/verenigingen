#!/usr/bin/env python3
"""Unit tests for scripts/validation/baseline_base_probe.py (#4504).

Real `git` against throwaway temp repos. Exit codes: 0 present at base, 3 absent at
base (a legitimately new baseline), anything else fails closed.
"""
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_MOD_PATH = Path(__file__).resolve().parents[1] / "baseline_base_probe.py"
_spec = importlib.util.spec_from_file_location("baseline_base_probe", _MOD_PATH)
probe_mod = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = probe_mod
_spec.loader.exec_module(probe_mod)

BASELINE = "scripts/validation/x_baseline.txt"


def _probe_git_4504(*args, cwd):
    r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _probe_cli_4504(repo, sha, path):
    return subprocess.run(
        [sys.executable, str(_MOD_PATH), "--repo", str(repo), sha, path],
        capture_output=True, text=True, timeout=30,
    )


class TestBaselineBaseProbe(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        _probe_git_4504("init", "-q", cwd=self.repo)
        _probe_git_4504("config", "user.email", "t@example.invalid", cwd=self.repo)
        _probe_git_4504("config", "user.name", "t", cwd=self.repo)
        (self.repo / "other.txt").write_text("x\n")
        _probe_git_4504("add", "-A", cwd=self.repo)
        _probe_git_4504("commit", "-q", "-m", "no baseline", cwd=self.repo)
        self.without = _probe_git_4504("rev-parse", "HEAD", cwd=self.repo)
        (self.repo / BASELINE).parent.mkdir(parents=True)
        (self.repo / BASELINE).write_text("a::1\n")
        _probe_git_4504("add", "-A", cwd=self.repo)
        _probe_git_4504("commit", "-q", "-m", "with baseline", cwd=self.repo)
        self.withb = _probe_git_4504("rev-parse", "HEAD", cwd=self.repo)

    def test_present_at_base_is_0(self):
        self.assertEqual(probe_mod.probe(self.repo, self.withb, BASELINE), 0)
        self.assertEqual(_probe_cli_4504(self.repo, self.withb, BASELINE).returncode, 0)

    def test_absent_at_a_real_base_commit_is_3(self):
        self.assertEqual(probe_mod.probe(self.repo, self.without, BASELINE), 3)
        r = _probe_cli_4504(self.repo, self.without, BASELINE)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)

    def test_bad_sha_fails_closed(self):
        for bad in ("", "not-a-sha", "0" * 40):
            with self.subTest(sha=bad):
                self.assertNotIn(probe_mod.probe(self.repo, bad, BASELINE), (0, 3))
                r = _probe_cli_4504(self.repo, bad, BASELINE)
                self.assertNotIn(r.returncode, (0, 3))
                self.assertIn("::error", r.stdout + r.stderr)

    def test_base_commit_not_in_the_clone_fails_closed_not_absent(self):
        # A shallow clone that lacks the base: the baseline is absent from the HEAD tree
        # of that clone's view too, so a naive probe would read "absent" (exit 3).
        shallow = Path(self._tmp.name) / "shallow"
        subprocess.run(
            ["git", "clone", "-q", "--depth", "1", f"file://{self.repo}", str(shallow)],
            check=True, capture_output=True, timeout=60,
        )
        self.assertNotEqual(
            subprocess.run(["git", "cat-file", "-e", f"{self.without}^{{commit}}"], cwd=shallow).returncode, 0
        )
        self.assertNotIn(probe_mod.probe(shallow, self.without, BASELINE), (0, 3))
        r = _probe_cli_4504(shallow, self.without, BASELINE)
        self.assertNotIn(r.returncode, (0, 3))

    def test_not_a_git_repo_fails_closed(self):
        plain = Path(self._tmp.name) / "plain"
        plain.mkdir()
        self.assertNotIn(probe_mod.probe(plain, self.withb, BASELINE), (0, 3))

    def test_listed_but_blob_missing_fails_closed(self):
        blob = _probe_git_4504("rev-parse", f"{self.withb}:{BASELINE}", cwd=self.repo)
        loose = self.repo / ".git" / "objects" / blob[:2] / blob[2:]
        self.assertTrue(loose.exists(), "fresh commits are loose objects")
        loose.unlink()
        self.assertNotIn(probe_mod.probe(self.repo, self.withb, BASELINE), (0, 3))


class TestWorkflowSyncStepsUseTheProbe(unittest.TestCase):
    """The five "Baseline is in sync" steps: extracted probe block, run for real."""

    WORKFLOW = Path(__file__).resolve().parents[3] / ".github/workflows/code-validation.yml"

    def _blocks(self):
        import re

        text = self.WORKFLOW.read_text()
        full = re.findall(
            r'( *# #4504: one canonical probe: 0 present.*?elif \[ "\$rc" != 0 \]; then\n *exit 1\n *fi\n)',
            text, re.S,
        )
        self.assertEqual(len(full), 5)
        self.assertNotIn("cat-file", text)
        self.assertNotIn("ls-tree", text)
        import textwrap

        return [textwrap.dedent(b) for b in full]

    def _run(self, block, repo, sha):
        script = f'BASELINE={BASELINE}\n{block}echo REACHED-COMPARE\n'
        import os

        env = dict(os.environ, BASE_SHA=sha)
        probe = _MOD_PATH.parent
        # run from the real repo layout: the step calls scripts/validation/baseline_base_probe.py
        link = Path(repo) / "scripts/validation/baseline_base_probe.py"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.write_text((probe / "baseline_base_probe.py").read_text())
        return subprocess.run(["bash", "-e", "-c", script], cwd=repo, capture_output=True, text=True, env=env)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name)
        _probe_git_4504("init", "-q", cwd=self.repo)
        _probe_git_4504("config", "user.email", "t@example.invalid", cwd=self.repo)
        _probe_git_4504("config", "user.name", "t", cwd=self.repo)
        (self.repo / "o").write_text("x\n")
        _probe_git_4504("add", "-A", cwd=self.repo)
        _probe_git_4504("commit", "-q", "-m", "a", cwd=self.repo)
        self.absent = _probe_git_4504("rev-parse", "HEAD", cwd=self.repo)
        (self.repo / BASELINE).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / BASELINE).write_text("a::1\n")
        _probe_git_4504("add", BASELINE, cwd=self.repo)
        _probe_git_4504("commit", "-q", "-m", "b", cwd=self.repo)
        self.present = _probe_git_4504("rev-parse", "HEAD", cwd=self.repo)

    def test_present_goes_on_to_compare(self):
        for b in self._blocks():
            r = self._run(b, self.repo, self.present)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("REACHED-COMPARE", r.stdout)

    def test_absent_at_a_valid_base_self_heals_with_exit_0_and_a_warning(self):
        for b in self._blocks():
            r = self._run(b, self.repo, self.absent)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("::warning", r.stdout)
            self.assertNotIn("REACHED-COMPARE", r.stdout)

    def test_bad_sha_fails_closed(self):
        for b in self._blocks():
            for sha in ("0" * 40, ""):
                r = self._run(b, self.repo, sha)
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertNotIn("REACHED-COMPARE", r.stdout)


if __name__ == "__main__":
    unittest.main()
