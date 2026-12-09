#!/usr/bin/env python3
"""The pre-push whole-tree ratchet runner runs its checks concurrently and fails if any fails.

Six always_run whole-tree validators ran one after another at pre-push: 590 s of a measured
1134 s push (2026-12-09, load ~23). ``run_whole_tree_ratchets.py`` runs them as one hook,
concurrently. This pins the contract that makes that a safe swap:

* any failing check fails the hook, and every check still runs (no fail-fast);
* every check's output is printed under its own id;
* ``SKIP=<old hook id>`` still skips that one check, as it did when each was its own hook;
* the checks really overlap in time.

    python -m unittest discover -s scripts/validation/tests -p 'test_run_whole_tree_ratchets.py' -v
"""

import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parents[1] / "run_whole_tree_ratchets.py"
PY = sys.executable


def _run(checks, env_extra=None):
    """Run the runner with explicit (id, command) checks; return (exit code, combined output)."""
    args = [PY, str(RUNNER)]
    for check_id, code in checks:
        args += ["--check", check_id, PY, "-c", code]
    env = dict(os.environ)
    env.pop("SKIP", None)
    env.update(env_extra or {})
    proc = subprocess.run(args, capture_output=True, text=True, env=env, timeout=120)
    return proc.returncode, proc.stdout + proc.stderr


class TestRunWholeTreeRatchets(unittest.TestCase):
    def test_all_passing_checks_exit_zero(self):
        rc, out = _run([("alpha", "print('alpha ok')"), ("beta", "print('beta ok')")])
        self.assertEqual(rc, 0, out)
        self.assertIn("alpha ok", out)
        self.assertIn("beta ok", out)

    def test_one_failing_check_fails_the_hook_and_the_others_still_run(self):
        rc, out = _run(
            [
                ("alpha", "import sys; print('alpha broke'); sys.exit(3)"),
                ("beta", "print('beta ran')"),
            ]
        )
        self.assertNotEqual(rc, 0, out)
        self.assertIn("alpha broke", out)
        self.assertIn("beta ran", out)  # no fail-fast: every check reports

    def test_each_checks_output_is_under_its_own_id(self):
        _, out = _run([("alpha", "print('from-alpha')"), ("beta", "print('from-beta')")])
        alpha_at, beta_at = out.index("alpha"), out.index("beta")
        self.assertLess(alpha_at, out.index("from-alpha"))
        self.assertLess(beta_at, out.index("from-beta"))
        # alpha's output sits between alpha's header and beta's header (no interleaving)
        self.assertLess(out.index("from-alpha"), beta_at)

    def test_skip_env_skips_only_the_named_check(self):
        rc, out = _run(
            [("alpha", "import sys; sys.exit(1)"), ("beta", "print('beta ran')")],
            env_extra={"SKIP": "something-else,alpha"},
        )
        self.assertEqual(rc, 0, out)  # the failing check was skipped
        self.assertIn("beta ran", out)
        self.assertIn("alpha", out)  # the skip is reported, not silent

    def test_control_skip_of_an_unrelated_id_skips_nothing(self):
        rc, _ = _run([("alpha", "import sys; sys.exit(1)")], env_extra={"SKIP": "alphabet"})
        self.assertNotEqual(rc, 0)

    def test_checks_run_concurrently(self):
        sleep = "import time; time.sleep(2)"
        start = time.monotonic()
        rc, out = _run([("a", sleep), ("b", sleep), ("c", sleep)])
        elapsed = time.monotonic() - start
        self.assertEqual(rc, 0, out)
        self.assertLess(elapsed, 5.0, f"3 x 2 s checks took {elapsed:.1f} s: they ran serially")

    def test_default_checks_are_the_six_whole_tree_ratchets(self):
        out = subprocess.run([PY, str(RUNNER), "--list"], capture_output=True, text=True, timeout=30).stdout
        for check_id in (
            "duplicate-helper-validator",
            "harness-method-shadow-validator",
            "reimported-testcase-validator",
            "harness-super-skip-validator",
            "harness-factory-shadow-validator",
            "submittability-drift-validator",
        ):
            self.assertIn(check_id, out)


MARKER = "# pre-push runs it via whole-tree-ratchets"


def _config_hooks(config_text):
    """{hook id: (stages line, entry)} from .pre-commit-config.yaml read as text (stdlib only)."""
    hooks = {}
    for block in config_text.split("- id: ")[1:]:
        hook_id = block.split()[0]
        stages = next((ln.strip() for ln in block.splitlines() if ln.strip().startswith("stages:")), "")
        entry = next((ln.split("entry:", 1)[1].strip() for ln in block.splitlines() if "entry:" in ln), "")
        hooks[hook_id] = (stages, entry)
    return hooks


def _contract_problems(config_text, default_checks):
    """Every way the config and the runner's DEFAULT_CHECKS can disagree."""
    hooks = _config_hooks(config_text)
    problems = []
    delegated = {h for h, (stages, _) in hooks.items() if MARKER in stages}
    runner_ids = {check_id for check_id, _ in default_checks}
    if delegated != runner_ids:
        problems.append(f"hooks marked for the runner {sorted(delegated)} != DEFAULT_CHECKS {sorted(runner_ids)}")
    for check_id, cmd in default_checks:
        stages, entry = hooks.get(check_id, ("", ""))
        if "[manual]" not in stages:
            problems.append(f"{check_id} is still not manual-stage ({stages!r}): it would run twice")
        if entry != "python " + " ".join(cmd[1:]):
            problems.append(f"{check_id}: hook entry {entry!r} != runner command {cmd[1:]!r}")
    if "[pre-push]" not in hooks.get("whole-tree-ratchets", ("", ""))[0]:
        problems.append("whole-tree-ratchets is not a pre-push hook")
    return problems


class TestRunnerMatchesTheConfig(unittest.TestCase):
    """The runner's DEFAULT_CHECKS and .pre-commit-config.yaml must describe the same six checks."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(RUNNER.parent))
        import run_whole_tree_ratchets

        cls.default_checks = run_whole_tree_ratchets.DEFAULT_CHECKS
        cls.config = (RUNNER.parents[2] / ".pre-commit-config.yaml").read_text(encoding="utf-8")

    def test_the_config_and_the_runner_agree(self):
        self.assertEqual(_contract_problems(self.config, self.default_checks), [])

    def test_control_a_typoed_runner_path_is_caught(self):
        bad = [(i, [c[0], c[1].replace("_validator.py", "_validatr.py")]) for i, c in self.default_checks]
        self.assertTrue(_contract_problems(self.config, bad))

    def test_control_a_seventh_delegated_hook_is_caught(self):
        self.assertTrue(_contract_problems(self.config, self.default_checks[:-1]))

    def test_control_a_hook_left_at_pre_push_is_caught(self):
        check_id = self.default_checks[0][0]
        start = self.config.index(f"- id: {check_id}")
        end = self.config.index(MARKER, start)
        stage_at = self.config.rindex("stages:", start, end)
        undone = self.config[:stage_at] + "stages: [pre-push]" + self.config[end + len(MARKER) :]
        self.assertTrue(_contract_problems(undone, self.default_checks))


if __name__ == "__main__":
    unittest.main()
