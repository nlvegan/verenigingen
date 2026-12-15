#!/usr/bin/env python3
"""Unit tests for scripts/testing/retry_known_flaky_failures.py and the --forgiven
hook it feeds in scripts/testing/check_new_test_failures.py.

Pure Python (no bench, no site). Fixtures:

  fixtures/shard_red_three_known_flaky.txt  the tail of a REAL shard log (run 46548940412,
      job 142312555459: test_memory_* of #3489 failing, "Tests: 2639, Failing: 3").
  fixtures/retry_run_tests_green.txt        REAL `bench run-tests --module --case --test`
      output of one test (captured on a local site; ANSI stripped).

The red/unjudgeable retry outputs below are hand-written in unittest's standard shape and
are labelled as such: no real red single-test run was captured.

Run with:  python -m unittest discover -s scripts/testing/tests -p 'test_retry_known_flaky_failures.py'
"""

import importlib.util
import re
import sys
import tempfile
import unittest
from pathlib import Path

_TESTING = Path(__file__).resolve().parents[1]
_FIXTURES = Path(__file__).resolve().parent / "fixtures"
_REPO = _TESTING.parents[1]


def _load_script_krf(name):
    spec = importlib.util.spec_from_file_location(name, _TESTING / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


gate = _load_script_krf("check_new_test_failures")
retry = _load_script_krf("retry_known_flaky_failures")

MEM = "verenigingen.tests.sepa.test_sepa_week4_monitoring.TestSEPAMemoryOptimization"
LISTED = [f"{MEM}.test_memory_cleanup", f"{MEM}.test_memory_monitoring_context", f"{MEM}.test_memory_snapshot"]
FLAKY_TEXT = "\n".join(f"{t}  #3489" for t in LISTED) + "\n"
RED_SHARD = (_FIXTURES / "shard_red_three_known_flaky.txt").read_text(encoding="utf-8")
GREEN_RETRY = (_FIXTURES / "retry_run_tests_green.txt").read_text(encoding="utf-8")
# Hand-written, standard unittest shape.
RED_RETRY = "Ran 1 test in 0.5s\n\nFAILED (failures=1)\n"
NO_SUMMARY_RETRY = "Traceback (most recent call last):\nImportError: boom\n"
UNLISTED_LINE = (
    " FAIL  test_other (verenigingen.tests.zzz.test_zzz.TestZzz.test_other)\n"
)


def _shard(extra=""):
    """The real red shard, optionally with an extra failure line spliced in before the sentinel."""
    if not extra:
        return RED_SHARD
    return RED_SHARD.replace("Tests: 2639, Failing: 3", extra + "Tests: 2639, Failing: 4")


class TestParseFlakyList(unittest.TestCase):
    def test_parses_entry_with_issue(self):
        self.assertEqual(
            retry.parse_flaky_list(f"{LISTED[0]}  #3489 reason text\n"),
            {LISTED[0]: 3489},
        )

    def test_comments_and_blank_lines_ignored(self):
        self.assertEqual(retry.parse_flaky_list("# c\n\n" + FLAKY_TEXT).keys(), set(LISTED))

    def test_refuses_line_without_issue(self):
        with self.assertRaises(ValueError):
            retry.parse_flaky_list(f"{LISTED[0]}\n")

    def test_refuses_wildcards_and_regexes(self):
        for bad in (
            f"{MEM}.test_memory_*  #1",
            f"{MEM}.test_memory_(snapshot|cleanup)  #1",
            f"{MEM}.test_.+  #1",
            f"{MEM}  #1",  # a class, not a test
            "test_memory_cleanup  #1",  # not fully qualified
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                retry.parse_flaky_list(bad + "\n")

    def test_refuses_duplicate(self):
        with self.assertRaises(ValueError):
            retry.parse_flaky_list(FLAKY_TEXT + f"{LISTED[0]}  #3489\n")

    def test_committed_list_is_valid_and_every_entry_exists(self):
        path = _REPO / "verenigingen" / "tests" / "known_flaky_tests.txt"
        entries = retry.parse_flaky_list(path.read_text(encoding="utf-8"))
        self.assertTrue(entries, "the list is empty: delete the retry step instead of keeping it armed")
        for dotted in entries:
            parts = dotted.split(".")
            source = _REPO.joinpath(*parts[:-2]).with_suffix(".py").read_text(encoding="utf-8")
            with self.subTest(test=dotted):
                self.assertRegex(source, rf"(?m)^class {re.escape(parts[-2])}\b")
                self.assertRegex(source, rf"(?m)^    def {re.escape(parts[-1])}\(")


class TestDecide(unittest.TestCase):
    def setUp(self):
        self.flaky = retry.parse_flaky_list(FLAKY_TEXT)

    def test_all_new_failures_listed_means_retry_each(self):
        verdict = retry.decide(RED_SHARD, set(), self.flaky)
        self.assertEqual(verdict.action, "retry")
        self.assertEqual(sorted(verdict.to_retry), sorted(LISTED))

    def test_one_unlisted_failure_means_no_retry_at_all(self):
        verdict = retry.decide(_shard(UNLISTED_LINE), set(), self.flaky)
        self.assertEqual(verdict.action, "skip")
        self.assertEqual(verdict.to_retry, [])

    def test_setupclass_error_is_not_retried_as_a_test(self):
        line = f" ERROR  setUpClass ({MEM})\n"
        verdict = retry.decide(_shard(line), set(), self.flaky)
        self.assertEqual(verdict.action, "skip")

    def test_no_sentinel_means_skip(self):
        truncated = RED_SHARD.split("Tests: 2639")[0]
        self.assertEqual(retry.decide(truncated, set(), self.flaky).action, "skip")

    def test_unparsed_failures_in_sentinel_mean_skip(self):
        # The suite reports 4 failing but only 3 ids parse: something is invisible to us.
        lying = RED_SHARD.replace("Failing: 3", "Failing: 4")
        self.assertEqual(retry.decide(lying, set(), self.flaky).action, "skip")

    def test_nothing_failed_means_nothing_to_do(self):
        green = "Tests: 10, Failing: 0, Errors: 0\n"
        self.assertEqual(retry.decide(green, set(), self.flaky).action, "skip")

    def test_baseline_failures_are_not_new(self):
        base = {f"{t.rsplit('.', 1)[1]} ({t})" for t in LISTED}
        self.assertEqual(retry.decide(RED_SHARD, base, self.flaky).action, "skip")


class TestJudge(unittest.TestCase):
    def test_real_green_output(self):
        self.assertEqual(retry.judge_retry(0, GREEN_RETRY), "green")

    def test_red_output(self):
        self.assertEqual(retry.judge_retry(1, RED_RETRY), "red")

    def test_no_summary_is_unjudgeable(self):
        self.assertEqual(retry.judge_retry(1, NO_SUMMARY_RETRY), "unjudgeable")
        self.assertEqual(retry.judge_retry(0, NO_SUMMARY_RETRY), "unjudgeable")

    def test_zero_tests_ran_is_not_green(self):
        self.assertNotEqual(retry.judge_retry(0, "Ran 0 tests in 0.0s\n\nOK\n"), "green")

    def test_exit_zero_with_failed_line_is_not_green(self):
        self.assertNotEqual(retry.judge_retry(0, GREEN_RETRY + "\nFAILED (failures=1)\n"), "green")

    def test_nonzero_exit_with_ok_line_is_not_green(self):
        self.assertNotEqual(retry.judge_retry(1, GREEN_RETRY), "green")


class TestJudgeSkipsAreNotGreen(unittest.TestCase):
    def test_skipped_ok_is_not_green(self):
        out = GREEN_RETRY.replace("\nOK\n", "\nOK (skipped=1)\n")
        self.assertIn("OK (skipped=1)", out)  # control: the replace hit
        self.assertNotEqual(retry.judge_retry(0, out), "green")

    def test_expected_failures_ok_is_not_green(self):
        out = GREEN_RETRY.replace("\nOK\n", "\nOK (expected failures=1)\n")
        self.assertIn("expected failures", out)
        self.assertNotEqual(retry.judge_retry(0, out), "green")


class TestBenchRunner(unittest.TestCase):
    def _capture(self, side_effect=None):
        import unittest.mock as mock

        proc = mock.Mock(returncode=0, stdout=GREEN_RETRY)
        patcher = mock.patch.object(retry.subprocess, "run", return_value=proc, side_effect=side_effect)
        run = patcher.start()
        self.addCleanup(patcher.stop)
        return run

    def test_argv_pins_module_class_and_method(self):
        run = self._capture()
        retry.bench_runner(LISTED[0], "verenigingen", "test_site")
        argv = run.call_args.args[0]
        self.assertEqual(
            argv,
            ["bench", "--site", "test_site", "run-tests", "--app", "verenigingen",
             "--module", "verenigingen.tests.sepa.test_sepa_week4_monitoring",
             "--case", "TestSEPAMemoryOptimization", "--test", "test_memory_cleanup"],
        )
        self.assertIsInstance(argv, list)  # never a shell string

    def test_timeout_is_passed_and_is_unjudgeable(self):
        import subprocess

        self._capture(side_effect=subprocess.TimeoutExpired(cmd="bench", timeout=1))
        rc, out = retry.bench_runner(LISTED[0], "verenigingen", "test_site")
        self.assertEqual(retry.judge_retry(rc, out), "unjudgeable")
        run = self._capture()
        retry.bench_runner(LISTED[0], "verenigingen", "test_site")
        self.assertTrue(run.call_args.kwargs.get("timeout"))


class TestDecideMatchesFullyQualified(unittest.TestCase):
    def test_same_method_name_in_another_class_or_module_is_not_listed(self):
        flaky = retry.parse_flaky_list(FLAKY_TEXT)
        for other in (
            "verenigingen.tests.other.test_other.TestOther.test_memory_snapshot",
            f"{MEM.rsplit('.', 1)[0]}.TestSomethingElse.test_memory_snapshot",
        ):
            line = f" FAIL  test_memory_snapshot ({other})\n"
            text = RED_SHARD.replace("Tests: 2639, Failing: 3", line + "Tests: 2639, Failing: 4")
            with self.subTest(other=other):
                verdict = retry.decide(text, set(), flaky)
                self.assertEqual(verdict.action, "skip")
                self.assertEqual(verdict.to_retry, [])


class _MainCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.baseline = self.tmp / "baseline.txt"
        self.baseline.write_text("# empty\n")
        self.flaky = self.tmp / "flaky.txt"
        self.flaky.write_text(FLAKY_TEXT)
        self.forgiven = self.tmp / "forgiven.txt"
        self.summary = self.tmp / "summary.md"
        self.calls = []
        import contextlib
        import io

        quiet = contextlib.ExitStack()
        quiet.enter_context(contextlib.redirect_stderr(io.StringIO()))
        # The retry judge echoes each retry's unittest output; unswallowed, a line starting `FAILED (`
        # reaches this module's own output and rule24's whole-output green check reads it as THIS
        # module failing (#3528 held 2026-12-01). Tests that assert on stdout capture their own buffer.
        quiet.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.addCleanup(quiet.close)

    def _results(self, text):
        p = self.tmp / "results.txt"
        p.write_text(text)
        return p

    def _run_krf(self, text, outputs):
        """outputs: callable(dotted) -> (rc, out)"""

        def runner(dotted, app, site):
            self.calls.append(dotted)
            return outputs(dotted)

        argv = [
            "--results", str(self._results(text)),
            "--baseline", str(self.baseline),
            "--flaky-list", str(self.flaky),
            "--forgiven-out", str(self.forgiven),
            "--summary-file", str(self.summary),
            "--app", "verenigingen",
            "--site", "test_site",
        ]
        return retry.main(argv, runner=runner)


class TestMain(_MainCase):
    def test_all_green_forgives_every_failure_and_annotates(self):
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self._run_krf(RED_SHARD, lambda d: (0, GREEN_RETRY))
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(self.calls), sorted(LISTED))
        forgiven = set(self.forgiven.read_text().split("\n")) - {""}
        self.assertEqual(forgiven, {f"{t.rsplit('.', 1)[1]} ({t})" for t in LISTED})
        out = buf.getvalue()
        for t in LISTED:
            self.assertRegex(out, rf"::warning::.*{re.escape(t)}.*#3489.*green")
        self.assertIn("#3489", self.summary.read_text())

    def test_mutant_a_unlisted_failure_present_never_retries(self):
        rc = self._run_krf(_shard(UNLISTED_LINE), lambda d: (0, GREEN_RETRY))
        self.assertEqual(self.calls, [])
        self.assertFalse(self.forgiven.exists())
        self.assertEqual(rc, 0)  # not this step's call: the gate fails on the unlisted one

    def test_mutant_b_a_red_retry_forgives_nothing(self):
        self._run_krf(RED_SHARD, lambda d: (1, RED_RETRY))
        self.assertFalse(self.forgiven.exists())

    def test_one_red_among_green_forgives_nothing(self):
        def out(d):
            return (1, RED_RETRY) if d.endswith("test_memory_snapshot") else (0, GREEN_RETRY)

        self._run_krf(RED_SHARD, out)
        self.assertFalse(self.forgiven.exists())

    def test_mutant_c_unparseable_retry_output_forgives_nothing(self):
        self._run_krf(RED_SHARD, lambda d: (0, NO_SUMMARY_RETRY))
        self.assertFalse(self.forgiven.exists())

    def test_red_retry_is_still_announced(self):
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self._run_krf(RED_SHARD, lambda d: (1, RED_RETRY))
        self.assertRegex(buf.getvalue(), r"::warning::.*test_memory_snapshot.*#3489.*red")

    def test_unreadable_flaky_list_fails_closed(self):
        self.flaky.unlink()
        self.assertEqual(self._run_krf(RED_SHARD, lambda d: (0, GREEN_RETRY)), 2)
        self.assertEqual(self.calls, [])
        self.assertFalse(self.forgiven.exists())

    def test_malformed_flaky_list_fails_closed(self):
        self.flaky.write_text("verenigingen.tests.x.TestX.test_y\n")
        self.assertEqual(self._run_krf(RED_SHARD, lambda d: (0, GREEN_RETRY)), 2)

    def test_stale_forgiven_file_is_removed_when_not_retrying(self):
        self.forgiven.write_text("test_x (a.b.C.test_x)\n")
        self._run_krf(_shard(UNLISTED_LINE), lambda d: (0, GREEN_RETRY))
        self.assertFalse(self.forgiven.exists())


class TestGateHonoursForgiven(unittest.TestCase):
    def _gate_krf(self, forgiven_lines):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        res, base = tmp / "r.txt", tmp / "b.txt"
        res.write_text(RED_SHARD)
        base.write_text("")
        argv = ["--results", str(res), "--baseline", str(base)]
        if forgiven_lines is not None:
            f = tmp / "f.txt"
            f.write_text("\n".join(forgiven_lines))
            argv += ["--forgiven", str(f)]
        return gate.main(argv)

    def test_without_forgiven_the_known_flakes_fail_the_gate(self):
        self.assertEqual(self._gate_krf(None), 1)

    def test_all_forgiven_passes(self):
        self.assertEqual(self._gate_krf([f"{t.rsplit('.', 1)[1]} ({t})" for t in LISTED]), 0)

    def test_partially_forgiven_still_fails(self):
        self.assertEqual(self._gate_krf([f"{LISTED[0].rsplit('.', 1)[1]} ({LISTED[0]})"]), 1)

    def test_missing_forgiven_file_means_none_forgiven(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        (tmp / "r.txt").write_text(RED_SHARD)
        (tmp / "b.txt").write_text("")
        rc = gate.main(["--results", str(tmp / "r.txt"), "--baseline", str(tmp / "b.txt"),
                        "--forgiven", str(tmp / "absent.txt")])
        self.assertEqual(rc, 1)

    def test_garbage_forgiven_file_fails_closed(self):
        with self.assertRaises(SystemExit) as cm:
            self._gate_krf(["this is not a test id"])
        self.assertEqual(cm.exception.code, 2)


if __name__ == "__main__":
    unittest.main()


class TestModuleOutputDoesNotImpersonateAFailure(unittest.TestCase):
    """rule24 judges a module green only when its WHOLE output has an `OK` line and no `FAILED (` line.
    The retry judge's scenarios print nested unittest results, so this module must keep them off stdout."""

    def test_running_this_module_prints_no_failed_summary_line(self):
        import os
        import subprocess
        import sys

        if os.environ.get("KRF_OUTPUT_PROBE_NESTED"):
            self.skipTest("nested probe run")
        root = Path(__file__).resolve().parents[3]
        proc = subprocess.run(
            [sys.executable, "-m", "unittest", "scripts.testing.tests.test_retry_known_flaky_failures"],
            cwd=root, capture_output=True, text=True, timeout=300,
            env={**os.environ, "KRF_OUTPUT_PROBE_NESTED": "1"},
        )
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, out[-2000:])
        self.assertNotRegex(out, r"(?m)^FAILED \(")
