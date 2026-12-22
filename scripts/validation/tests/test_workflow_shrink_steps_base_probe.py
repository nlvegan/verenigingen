"""The three "Every shrink was actually a fix" steps must fail closed on a bad base SHA (#4499).

Each step used to run only `git cat-file -e "$BASE_SHA:$BASELINE"` and `exit 0` on failure, so an
unresolvable base SHA read exactly like "baseline absent at the base" and the shrink check was
silently skipped. The steps are extracted from the real workflow and run against a toy repo whose
`python` is a stub that records the validator call.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
WORKFLOW = REPO / ".github/workflows/code-validation.yml"
STEP = "- name: Every shrink was actually a fix"


def shrink_steps():
    """[(baseline repo path, run script)] for every shrink-explainer step."""
    text = WORKFLOW.read_text()
    found = []
    for m in re.finditer(re.escape(STEP), text):
        block = re.split(r"\n  (?=\S)", text[m.start():], maxsplit=1)[0]
        base = re.search(r"^\s+BASELINE=(\S+)", block, re.M)
        if not base:
            continue
        run = block[block.index("run: |") + len("run: |"):]
        found.append((base[1], textwrap.dedent(run).strip("\n") + "\n"))
    return found


def _toy_git_4499(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")).stdout.strip()


class ShrinkStepBaseProbeTests(unittest.TestCase):
    def setUp(self):
        self.steps = shrink_steps()
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        # `python <validator> --check-shrink ...` just announces itself and succeeds.
        stub = self.bin / "python"
        # The canonical base probe (#4504) is the one script that must really run.
        probe = REPO / "scripts/validation/baseline_base_probe.py"
        stub.write_text(
            '#!/bin/sh\n'
            f'case "$1" in */baseline_base_probe.py) shift; exec {sys.executable} {probe} "$@";; esac\n'
            'echo "VALIDATOR-RAN $*"\n'
        )
        stub.chmod(0o755)

    def _repo(self, baseline, with_baseline):
        repo = self.tmp / "repo"
        shutil.rmtree(repo, ignore_errors=True)
        (repo / "scripts/validation").mkdir(parents=True)
        _toy_git_4499(repo, "init", "-q")
        (repo / "README").write_text("x\n")
        if with_baseline:
            (repo / baseline).write_text("entry\n")
        _toy_git_4499(repo, "add", "-A")
        _toy_git_4499(repo, "commit", "-qm", "base")
        return repo, _toy_git_4499(repo, "rev-parse", "HEAD")

    def _run(self, repo, script, base_sha):
        runner_temp = self.tmp / "rt"
        shutil.rmtree(runner_temp, ignore_errors=True)
        runner_temp.mkdir()
        env = dict(os.environ, BASE_SHA=base_sha, RUNNER_TEMP=str(runner_temp),
                   PATH=f"{self.bin}:{os.environ['PATH']}")
        return subprocess.run(["bash", "-e", "-c", script], cwd=repo, capture_output=True, text=True, env=env)

    def _each(self, check):
        self.assertEqual(len(self.steps), 3)
        for baseline, script in self.steps:
            with self.subTest(baseline=Path(baseline).name):
                check(baseline, script)

    def test_a_nonexistent_base_sha_fails_closed(self):
        def check(baseline, script):
            repo, _ = self._repo(baseline, True)
            done = self._run(repo, script, "0" * 40)
            out = done.stdout + done.stderr
            self.assertNotEqual(done.returncode, 0, out)
            self.assertIn("::error", out)
            self.assertNotIn("VALIDATOR-RAN", out)
        self._each(check)

    def test_an_empty_base_sha_fails_closed(self):
        def check(baseline, script):
            repo, _ = self._repo(baseline, True)
            done = self._run(repo, script, "")
            self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self._each(check)

    def test_control_baseline_absent_at_a_valid_base_still_skips_with_exit_0(self):
        def check(baseline, script):
            repo, base = self._repo(baseline, False)
            done = self._run(repo, script, base)
            out = done.stdout + done.stderr
            self.assertEqual(done.returncode, 0, out)
            self.assertNotIn("VALIDATOR-RAN", out)
        self._each(check)

    def test_control_the_normal_shrink_path_still_runs_the_validator(self):
        def check(baseline, script):
            repo, base = self._repo(baseline, True)
            done = self._run(repo, script, base)
            out = done.stdout + done.stderr
            self.assertEqual(done.returncode, 0, out)
            self.assertIn("VALIDATOR-RAN", out)
            self.assertIn("--check-shrink", out)
        self._each(check)


if __name__ == "__main__":
    unittest.main()
