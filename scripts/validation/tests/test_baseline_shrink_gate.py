#!/usr/bin/env python3
"""Unit tests for scripts/validation/baseline_shrink_gate.py.

Stdlib-only plus real `git` invocations against throwaway temp repos -- same
shape as test_bench_resolution.py, and for the same reason: this runs in the
Code Validation workflow's stdlib-only job, no bench or site needed.

Every positive case pairs with a control: a pure shrink that self-heals is
tested alongside a genuine addition that must still fail (the direction the
whole ratchet exists to catch), so a change that broke growth-detection
while "fixing" shrink-detection would be caught here too.
"""
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_MOD_PATH = Path(__file__).resolve().parents[1] / "baseline_shrink_gate.py"
_spec = importlib.util.spec_from_file_location("baseline_shrink_gate", _MOD_PATH)
gate = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gate
_spec.loader.exec_module(gate)


def _git(*args, cwd):
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=30
    )


class TestParseBaseline(unittest.TestCase):
    def test_path_qualname_count(self):
        text = "scripts/a.py::Foo.bar::2\nscripts/b.py::baz::1\n"
        self.assertEqual(
            gate.parse_baseline(text),
            {"scripts/a.py::Foo.bar": 2, "scripts/b.py::baz": 1},
        )

    def test_path_qualname_reason_count(self):
        """test_quality_baseline.txt's 4-segment key -- rpartition still isolates the count."""
        text = "verenigingen/tests/test_x.py::Test.test_y::PERMISSION BYPASS::3\n"
        self.assertEqual(
            gate.parse_baseline(text),
            {"verenigingen/tests/test_x.py::Test.test_y::PERMISSION BYPASS": 3},
        )

    def test_count_with_trailing_comment(self):
        """duplicate_helper_baseline.txt's `N  # clone family, ...` shape."""
        text = "_account::3  # clone family, 33% of pairs near-identical\n"
        self.assertEqual(gate.parse_baseline(text), {"_account": 3})

    def test_trailing_comment_containing_its_own_double_colon(self):
        """A marker that itself contains '::' must not be swallowed into the key.

        duplicate_helper_validator.load_baseline strips the comment BEFORE
        rpartition-ing on '::' for exactly this reason -- an earlier version of
        this parser matched only leading digits on the raw tail, which would
        misparse this into {"_account::3  # see a::b": 5}.
        """
        text = "_account::3  # clone family, see a::b::5 for detail\n"
        self.assertEqual(gate.parse_baseline(text), {"_account": 3})

    def test_comments_and_blank_lines_ignored(self):
        text = "# a header comment\n\nfoo::1\n"
        self.assertEqual(gate.parse_baseline(text), {"foo": 1})

    def test_line_with_no_separator_is_skipped(self):
        self.assertEqual(gate.parse_baseline("not-a-baseline-line\n"), {})


class TestRealBaselinesAreFullyParsed(unittest.TestCase):
    """The four baselines actually wired to this gate must parse COMPLETELY.

    A silent partial parse is exactly the shape that made the gate blind to
    growth (see main()'s coverage check) -- this pins the four real files so a
    future baseline-format change is caught here, at low cost, rather than by
    the gate quietly passing on a PR that changed the format AND added a site.
    """

    WIRED_BASELINES = (
        "error_swallow_baseline.txt",
        "log_error_arg_order_baseline.txt",
        "test_quality_baseline.txt",
        "duplicate_helper_baseline.txt",
    )

    def test_every_data_line_parses(self):
        val_dir = Path(__file__).resolve().parents[1]
        for name in self.WIRED_BASELINES:
            path = val_dir / name
            text = path.read_text(encoding="utf-8")
            lines = gate.data_lines(text)
            covered = sum(1 for line in lines if gate._parse_line(line) is not None)
            with self.subTest(baseline=name):
                self.assertEqual(
                    covered, len(lines),
                    f"{name}: only {covered} of {len(lines)} data lines parsed as "
                    f"'<key>::<count>' -- the gate would refuse to run on this file.",
                )
                self.assertGreater(len(lines), 0, f"{name}: no data lines found at all")

    def test_harness_logger_teardown_baseline_is_NOT_wired_and_does_not_parse(self):
        """Confirms the deliberate exclusion: this format is aggregate prose
        ("teardowns 11", "calls 19", ...), not <key>::<count>, so wiring it to
        this gate would silently parse to {} and always self-heal -- exactly
        the C2 shape. It must stay unwired; see code-validation.yml.
        """
        val_dir = Path(__file__).resolve().parents[1]
        text = (val_dir / "harness_logger_teardown_baseline.txt").read_text(encoding="utf-8")
        self.assertEqual(gate.parse_baseline(text), {})


class TestClassify(unittest.TestCase):
    def test_pure_shrink_removed_key(self):
        grown, appeared, shrunk = gate.classify({"a": 1, "b": 2}, {"a": 1})
        self.assertEqual(grown, {})
        self.assertEqual(appeared, {})
        self.assertEqual(shrunk, {"b": (2, 0)})

    def test_pure_shrink_lower_count(self):
        grown, appeared, shrunk = gate.classify({"a": 3}, {"a": 1})
        self.assertEqual(grown, {})
        self.assertEqual(appeared, {})
        self.assertEqual(shrunk, {"a": (3, 1)})

    def test_growth_new_key(self):
        grown, appeared, shrunk = gate.classify({"a": 1}, {"a": 1, "b": 1})
        self.assertEqual(appeared, {"b": 1})
        self.assertEqual(grown, {})
        self.assertEqual(shrunk, {})

    def test_growth_higher_count(self):
        grown, appeared, shrunk = gate.classify({"a": 1}, {"a": 2})
        self.assertEqual(grown, {"a": (1, 2)})
        self.assertEqual(appeared, {})
        self.assertEqual(shrunk, {})

    def test_mixed_shrink_and_growth_both_reported(self):
        grown, appeared, shrunk = gate.classify({"a": 1, "b": 2}, {"a": 2})
        self.assertEqual(grown, {"a": (1, 2)})
        self.assertEqual(appeared, {})
        self.assertEqual(shrunk, {"b": (2, 0)})


class TestGateEndToEnd(unittest.TestCase):
    """Exercises main() directly (in-process) against a real committed baseline,
    then a real `git show` -- the one piece parse_baseline()/classify() alone
    cannot cover.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        _git("init", "-q", cwd=self.repo)
        _git("config", "user.email", "t@example.com", cwd=self.repo)
        _git("config", "user.name", "t", cwd=self.repo)
        self.baseline = self.repo / "some_baseline.txt"

    def tearDown(self):
        self._tmp.cleanup()

    def _commit(self, text: str):
        self.baseline.write_text(text, encoding="utf-8")
        _git("add", "some_baseline.txt", cwd=self.repo)
        r = _git("commit", "-q", "-m", "baseline", cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)

    def _run_gate(self, *extra_args):
        # `--already-regenerated`: every test in this class simulates "the
        # caller already ran `--update-baseline`" by writing the post-
        # regeneration content directly to `self.baseline` -- it never wires
        # up a real, runnable regenerate_cmd (the placeholder string below
        # isn't an executable). #1013's own auto-regenerate tests below cover
        # the flag's absence with a real command.
        return subprocess.run(
            [
                sys.executable, str(_MOD_PATH), str(self.baseline),
                "regen-cmd --update-baseline", "--already-regenerated", *extra_args,
            ],
            cwd=str(self.repo),
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_unchanged_baseline_passes(self):
        self._commit("a.py::foo::1\nb.py::bar::1\n")
        result = self._run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("matches the tree", result.stdout)

    def test_pure_deletion_self_heals(self):
        """The #750 shape: a baselined site's function was deleted entirely."""
        self._commit("a.py::foo::1\nb.py::bar::1\n")
        self.baseline.write_text("a.py::foo::1\n", encoding="utf-8")  # b.py::bar deleted
        result = self._run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("self-healing", result.stdout)
        self.assertIn("b.py::bar", result.stdout)

    def test_fail_on_shrink_flag_fails_pure_shrink_instead_of_healing(self):
        """The `push` CI shape (see code-validation.yml): a pure shrink still
        fails, but with the exact entries and command -- option (b), not a
        silent pass -- because nothing downstream is blocked by this failure
        and it is the only thing left that forces the baseline to tighten."""
        self._commit("a.py::foo::1\nb.py::bar::1\n")
        self.baseline.write_text("a.py::foo::1\n", encoding="utf-8")  # b.py::bar deleted
        result = self._run_gate("--fail-on-shrink")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("self-healing", result.stdout)
        self.assertIn("b.py::bar", result.stdout)
        self.assertIn("regen-cmd --update-baseline", result.stdout)

    def test_fail_on_shrink_flag_does_not_change_growth_handling(self):
        """The flag only changes the SHRINK branch -- growth still fails
        exactly as it does without the flag (this is not a "make everything
        stricter" switch)."""
        self._commit("a.py::foo::1\n")
        self.baseline.write_text("a.py::foo::1\nc.py::new_bad::1\n", encoding="utf-8")
        with_flag = self._run_gate("--fail-on-shrink")
        without_flag = self._run_gate()
        self.assertEqual(with_flag.returncode, 1, with_flag.stdout)
        self.assertEqual(without_flag.returncode, 1, without_flag.stdout)
        self.assertEqual(with_flag.stdout, without_flag.stdout)

    def test_pure_count_reduction_self_heals(self):
        self._commit("a.py::foo::3\n")
        self.baseline.write_text("a.py::foo::1\n", encoding="utf-8")
        result = self._run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("self-healing", result.stdout)
        self.assertIn("a.py::foo  (3 -> 1)", result.stdout)

    def test_new_site_fails(self):
        """Control: growth must still redden the build."""
        self._commit("a.py::foo::1\n")
        self.baseline.write_text("a.py::foo::1\nc.py::new_bad::1\n", encoding="utf-8")
        result = self._run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("out of sync", result.stdout)
        self.assertIn("c.py::new_bad", result.stdout)
        self.assertIn("regen-cmd --update-baseline", result.stdout)

    def test_higher_count_fails(self):
        """Control: an existing site's count rising must still redden the build."""
        self._commit("a.py::foo::1\n")
        self.baseline.write_text("a.py::foo::2\n", encoding="utf-8")
        result = self._run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("a.py::foo::1 -> a.py::foo::2", result.stdout)

    def test_mixed_growth_and_shrink_fails(self):
        """One key shrinking must not mask another key growing."""
        self._commit("a.py::foo::1\nb.py::bar::1\n")
        self.baseline.write_text("a.py::foo::2\n", encoding="utf-8")  # bar gone, foo grew
        result = self._run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        # The shrunk side is worth reporting too, so a reviewer of a mixed change
        # (some sites fixed, one added) doesn't have to re-derive it from the diff.
        self.assertIn("b.py::bar", result.stdout)

    def test_wipe_to_empty_does_not_self_heal(self):
        """A validator that silently found nothing must not be trusted."""
        self._commit("a.py::foo::1\nb.py::bar::1\n")
        self.baseline.write_text("", encoding="utf-8")
        result = self._run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("EMPTY", result.stdout)

    def test_no_committed_copy_is_not_an_error(self):
        # No commit at all -- HEAD is unborn, so `git show HEAD:...` cannot
        # resolve anything, but `git rev-parse --show-toplevel` still can
        # (it needs no commits) -- this must not be confused with the
        # toplevel-resolution failure, which IS a hard error.
        self.baseline.write_text("a.py::foo::1\n", encoding="utf-8")
        result = self._run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_baseline_new_in_this_change_is_not_an_error(self):
        """HEAD exists (an unrelated file was committed) but this baseline
        path never appeared in any past commit -- a different code path from
        "no commits at all" (HEAD is unborn there)."""
        (self.repo / "unrelated.txt").write_text("x", encoding="utf-8")
        _git("add", "unrelated.txt", cwd=self.repo)
        r = _git("commit", "-q", "-m", "unrelated", cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.baseline.write_text("a.py::foo::1\n", encoding="utf-8")  # never committed
        result = self._run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_unresolvable_toplevel_is_a_hard_error(self):
        """Not a git repo at all is a different, harder failure than 'file is
        new' -- self-healing THAT would risk silently accepting anything."""
        import tempfile as _tempfile
        with _tempfile.TemporaryDirectory() as not_a_repo:
            baseline = Path(not_a_repo) / "some_baseline.txt"
            baseline.write_text("a.py::foo::1\n", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(_MOD_PATH), str(baseline), "regen-cmd", "--already-regenerated"],
                cwd=not_a_repo, capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_non_shrink_non_growth_drift_fails(self):
        """A header/comment-only edit is not shrinkage -- must not self-heal."""
        self._commit("# a header comment\na.py::foo::1\n")
        self.baseline.write_text("# a DIFFERENT header comment\na.py::foo::1\n", encoding="utf-8")
        result = self._run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("self-healing", result.stdout)

    def test_duplicate_helper_style_percentage_only_change_fails(self):
        """The recomputed clone-share percentage changing with no count change
        is real drift (S2): not shrinkage, must not silently self-heal."""
        self._commit("_account::3  # clone family, 33% of pairs near-identical\n")
        self.baseline.write_text(
            "_account::3  # clone family, 67% of pairs near-identical\n", encoding="utf-8"
        )
        result = self._run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("self-healing", result.stdout)

    def test_totally_unparseable_baseline_on_both_sides_is_a_hard_error(self):
        """If neither side parses as <key>::<count> (e.g. the aggregate
        harness_logger_teardown shape, or any future format this gate is not
        wired for), classify() sees no changed keys at all. Caught by the
        non-shrink/non-growth drift guard (S2) either way, but this pins the
        specific "Cannot parse" message so the two failure reasons stay
        distinguishable to a reader.
        """
        self._commit("teardowns 11\ncalls 19\n")
        self.baseline.write_text("teardowns 99\ncalls 42\n", encoding="utf-8")
        result = self._run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Cannot parse", result.stdout)
        self.assertNotIn("self-healing", result.stdout)

    def test_partial_parse_does_not_mask_growth_behind_a_real_shrink(self):
        """C2's actual target: a real shrink in a parseable key alongside
        GROWTH hidden in a line that fails to parse. `classify()` alone would
        see only the shrink (the growth is invisible to it) and self-heal --
        the coverage guard must refuse before classify() is trusted at all.
        This is NOT redundant with the "totally unparseable" case above: there
        every dict is empty and the non-shrink/non-growth guard (S2) already
        catches it; here `shrunk` is genuinely non-empty, so S2 does not fire,
        and only the coverage guard stands between this and a false self-heal.
        """
        self._commit("a.py::foo::5\nteardowns 11\n")
        # foo genuinely shrank 5 -> 1; "teardowns" silently grew 11 -> 99,
        # invisible to parse_baseline because it never matches <key>::<count>.
        self.baseline.write_text("a.py::foo::1\nteardowns 99\n", encoding="utf-8")
        result = self._run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Cannot parse", result.stdout)
        self.assertNotIn("self-healing", result.stdout)


class TestAutoRegenerate(unittest.TestCase):
    """#1013: two people independently ran the exact invocation
    `code-validation.yml` shows for a single ratchet -- baseline path,
    regenerate_cmd, `--require-marker`, `--fail-on-shrink` -- WITHOUT the
    separate `<validator> --update-baseline` step CI runs immediately before
    it, on a tree CI had just rejected with "Baseline census shrank". Disk
    still equalled the committed copy (nobody had touched it), so the fast
    equality check at the top of `main()` reported "matches the tree, exit
    0" on the exact commit CI had failed.

    The fix: by default `main()` now runs `regenerate_cmd` itself before
    comparing, so copying that same invocation verbatim is self-sufficient.
    `--already-regenerated` opts back out for a caller (namely CI, and the
    other test classes in this module) that already ran the command in a
    separate step and does not want to pay for it twice.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        _git("init", "-q", cwd=self.repo)
        _git("config", "user.email", "t@example.com", cwd=self.repo)
        _git("config", "user.name", "t", cwd=self.repo)
        self.baseline = self.repo / "some_baseline.txt"

    def tearDown(self):
        self._tmp.cleanup()

    def _commit(self, text: str):
        self.baseline.write_text(text, encoding="utf-8")
        _git("add", "some_baseline.txt", cwd=self.repo)
        r = _git("commit", "-q", "-m", "baseline", cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)

    def _write_regen_script(self, name: str, new_content: str) -> str:
        """A real, runnable "regenerate" command: overwrite the baseline
        with `new_content` when invoked, exactly like `<validator>
        --update-baseline` overwrites it in the real callers."""
        script = self.repo / name
        script.write_text(
            "import pathlib\n"
            f"pathlib.Path({str(self.baseline)!r}).write_text({new_content!r}, encoding='utf-8')\n",
            encoding="utf-8",
        )
        return f"{sys.executable} {script}"

    def _run_gate(self, regenerate_cmd, *extra_args):
        return subprocess.run(
            [sys.executable, str(_MOD_PATH), str(self.baseline), regenerate_cmd, *extra_args],
            cwd=str(self.repo),
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_reported_false_pass_is_closed_by_running_the_regenerate_cmd(self):
        """The exact #1013 shape: disk == committed (nobody ran the separate
        update-baseline step), but the regenerate command -- if actually run,
        as CI's separate step would have -- produces a genuinely NEW key.
        Copying the invocation with no `--already-regenerated` flag must
        catch that, not silently report a pass."""
        self._commit("a.py::foo::1\n")
        # Disk still equals the committed copy -- the reported misuse.
        self.assertEqual(self.baseline.read_text(encoding="utf-8"), "a.py::foo::1\n")
        regen_cmd = self._write_regen_script(
            "_regen.py", "a.py::foo::1\nc.py::new_bad::1\n"
        )
        result = self._run_gate(regen_cmd)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("out of sync", result.stdout)
        self.assertIn("c.py::new_bad", result.stdout)

    def test_reported_false_pass_shrink_shape_is_also_closed(self):
        """The literal shape from the issue's own repro: `--fail-on-shrink`
        on a tree CI already rejected with "Baseline census shrank". Disk
        equals committed; the regenerate command would remove a key."""
        self._commit("a.py::foo::1\nb.py::bar::1\n")
        regen_cmd = self._write_regen_script("_regen.py", "a.py::foo::1\n")
        result = self._run_gate(regen_cmd, "--fail-on-shrink")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("shrank", result.stdout)
        self.assertIn("b.py::bar", result.stdout)

    def test_already_regenerated_flag_skips_execution_and_trusts_disk(self):
        """CI's shape: the regeneration already ran in a separate step, so
        `--already-regenerated` must both (a) never invoke the (here,
        deliberately failing) command again, and (b) still correctly compare
        whatever is already on disk."""
        self._commit("a.py::foo::1\n")
        self.baseline.write_text("a.py::foo::1\nc.py::new_bad::1\n", encoding="utf-8")
        regen_cmd = f"{sys.executable} -c \"import sys; sys.exit('should not run')\""
        result = self._run_gate(regen_cmd, "--already-regenerated")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("c.py::new_bad", result.stdout)

    def test_regenerate_cmd_failure_is_a_hard_error(self):
        """If the regenerate command itself fails, that is a harder problem
        than any baseline drift -- refuse rather than compare stale/partial
        output."""
        self._commit("a.py::foo::1\n")
        broken_cmd = f"{sys.executable} -c \"import sys; sys.exit(3)\""
        result = self._run_gate(broken_cmd)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)


class TestRequireMarker(unittest.TestCase):
    """#769: duplicate_helper_baseline.txt mixes marked (`# clone family`,
    genuinely near-identical) and unmarked (name collision only, advisory)
    entries. Before `--require-marker`, this gate diffed the whole file, so an
    unmarked count going up looked exactly like a marked one and failed the
    build the same way -- forcing a rename to dodge the diff, even though the
    validator's own `--report` called the collision a coincidence. Every
    positive case here pairs with a control that a REAL clone-family growth
    still fails with the flag active, so a change that widened the exemption
    too far would be caught here too.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        _git("init", "-q", cwd=self.repo)
        _git("config", "user.email", "t@example.com", cwd=self.repo)
        _git("config", "user.name", "t", cwd=self.repo)
        self.baseline = self.repo / "some_baseline.txt"

    def tearDown(self):
        self._tmp.cleanup()

    def _commit(self, text: str):
        self.baseline.write_text(text, encoding="utf-8")
        _git("add", "some_baseline.txt", cwd=self.repo)
        r = _git("commit", "-q", "-m", "baseline", cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)

    def _run_gate(self, *extra_args):
        # See TestGateEndToEnd._run_gate: these tests also simulate an
        # already-regenerated baseline via a direct write, not a real command.
        return subprocess.run(
            [
                sys.executable, str(_MOD_PATH), str(self.baseline),
                "regen-cmd --update-baseline", "--already-regenerated", *extra_args,
            ],
            cwd=str(self.repo),
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_unmarked_count_growth_is_ignored(self):
        """The #769 shape exactly: `_row::6 -> _row::7`, no marker."""
        self._commit("_row::6\n_persist::2  # clone family, 100% of pairs near-identical\n")
        self.baseline.write_text(
            "_row::7\n_persist::2  # clone family, 100% of pairs near-identical\n",
            encoding="utf-8",
        )
        result = self._run_gate("--require-marker", "# clone family")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("matches the tree", result.stdout)

    def test_marked_count_growth_still_fails(self):
        """Control: a real clone-family copy landing alongside the unmarked
        growth above must still redden the build, and the message must name
        only the marked entry -- not the unmarked one riding along with it."""
        self._commit("_row::6\n_persist::2  # clone family, 100% of pairs near-identical\n")
        self.baseline.write_text(
            "_row::7\n_persist::3  # clone family, 100% of pairs near-identical\n",
            encoding="utf-8",
        )
        result = self._run_gate("--require-marker", "# clone family")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("_persist", result.stdout)
        self.assertNotIn("_row", result.stdout)

    def test_new_unmarked_key_is_ignored(self):
        self._commit("_persist::2  # clone family, 100% of pairs near-identical\n")
        self.baseline.write_text(
            "_persist::2  # clone family, 100% of pairs near-identical\n_new_collision::2\n",
            encoding="utf-8",
        )
        result = self._run_gate("--require-marker", "# clone family")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_new_marked_key_still_fails(self):
        """Control for the case above: a brand-new MARKED family must still fail."""
        self._commit("_persist::2  # clone family, 100% of pairs near-identical\n")
        self.baseline.write_text(
            "_persist::2  # clone family, 100% of pairs near-identical\n"
            "_new_clone::2  # clone family, 100% of pairs near-identical\n",
            encoding="utf-8",
        )
        result = self._run_gate("--require-marker", "# clone family")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("_new_clone", result.stdout)

    def test_percentage_only_change_on_a_marked_line_still_fails(self):
        """Drift WITHIN the marked subset (the existing S2 shape) must not be
        widened into a false pass just because scoping was added."""
        self._commit("_account::3  # clone family, 33% of pairs near-identical\n")
        self.baseline.write_text(
            "_account::3  # clone family, 67% of pairs near-identical\n", encoding="utf-8"
        )
        result = self._run_gate("--require-marker", "# clone family")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("self-healing", result.stdout)

    def test_marked_shrink_self_heals_while_unmarked_growth_is_ignored(self):
        """A mixed change: a clone family consolidated away (marked, shrunk),
        a DIFFERENT clone family untouched (marked, unchanged -- keeps the
        filtered census non-empty so this does not trip the separate "scan
        found nothing" guard tested elsewhere), and a coincidental name
        collision growing a lot (unmarked). Only the marked shrink may appear
        in the outcome."""
        self._commit(
            "_account::3  # clone family, 33% of pairs near-identical\n"
            "_other::2  # clone family, 100% of pairs near-identical\n"
            "_row::6\n"
        )
        self.baseline.write_text(
            "_other::2  # clone family, 100% of pairs near-identical\n_row::99\n",
            encoding="utf-8",
        )
        result = self._run_gate("--require-marker", "# clone family")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("self-healing", result.stdout)
        self.assertIn("_account", result.stdout)
        self.assertNotIn("_row", result.stdout)

    def test_fail_on_shrink_flag_still_applies_within_the_marked_scope(self):
        self._commit(
            "_account::3  # clone family, 33% of pairs near-identical\n"
            "_other::2  # clone family, 100% of pairs near-identical\n"
            "_row::6\n"
        )
        self.baseline.write_text(
            "_other::2  # clone family, 100% of pairs near-identical\n_row::99\n",
            encoding="utf-8",
        )
        result = self._run_gate("--require-marker", "# clone family", "--fail-on-shrink")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("self-healing", result.stdout)
        self.assertIn("_account", result.stdout)
        self.assertNotIn("_row", result.stdout)

    def test_without_the_flag_unmarked_growth_still_fails_as_before(self):
        """Confirms the flag is opt-in: the other three callers of this gate
        pass nothing for it, and must keep failing on ANY growth exactly as
        they did before this change."""
        self._commit("_row::6\n")
        self.baseline.write_text("_row::7\n", encoding="utf-8")
        result = self._run_gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("_row::6 -> _row::7", result.stdout)

    def test_marker_matching_nothing_on_either_side_is_refused(self):
        """A skeptical review of #769 found this exact hole: if the marker
        string drifts out of sync with what actually gets written (renamed in
        the validator, not updated in the caller of this gate), filtering
        finds NOTHING on either side, and the naive fast-path would report a
        clean "matches the tree" even though real, unfiltered growth exists in
        a file this run was supposed to be scoped to -- a scan that silently
        found nothing, wearing the "SCOPING TO A SUBSET OF LINES" hat instead
        of the whole-census one. Must refuse, not self-heal.
        """
        self._commit("_persist::2  # OLD-MARKER-TEXT, 100% of pairs near-identical\n")
        # Real growth (2 -> 9) that --require-marker was supposed to catch,
        # but under a marker string the flag below no longer matches.
        self.baseline.write_text(
            "_persist::9  # OLD-MARKER-TEXT, 100% of pairs near-identical\n", encoding="utf-8"
        )
        result = self._run_gate("--require-marker", "# clone family")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("matches the tree", result.stdout)
        self.assertIn("matched no line", result.stdout)

    def test_marker_matching_nothing_on_a_genuinely_empty_baseline_still_passes(self):
        """Control for the refusal above: an empty baseline on both sides (no
        data lines at all -- nothing to scope in the first place) must still
        pass. The refusal is keyed on "real content exists but none of it
        matched", not on "the filtered result happens to be empty"."""
        self._commit("# just a header comment, no data lines\n")
        self.baseline.write_text("# just a header comment, no data lines\n", encoding="utf-8")
        result = self._run_gate("--require-marker", "# clone family")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("matches the tree", result.stdout)

    def test_marked_header_comment_drift_does_not_leak_into_the_filtered_compare(self):
        """The filter must scope to DATA lines containing the marker, not to
        `.splitlines()` -- duplicate_helper_baseline.txt's own header contains
        the literal `# clone family` in prose (see its `write_baseline()`
        comment), so a naive `splitlines()` filter would let a header-only
        edit into the compared text and fail with a confusing "no key changed"
        message instead of self-healing/passing on real data being unchanged.
        """
        self._commit(
            "# A change fails only if it adds a copy of a name marked `# clone family`\n"
            "_persist::2  # clone family, 100% of pairs near-identical\n"
        )
        self.baseline.write_text(
            "# A change fails only if it adds a copy of a name marked `# clone family` NOW\n"
            "_persist::2  # clone family, 100% of pairs near-identical\n",
            encoding="utf-8",
        )
        result = self._run_gate("--require-marker", "# clone family")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("matches the tree", result.stdout)


class TestShrinkOnPullRequest(unittest.TestCase):
    """#1641: on `pull_request` a shrink used to self-heal unconditionally, so a PR
    that fixed a baselined site without regenerating the baseline went green and
    develop went red on the push after merge.

    `--base-sha` fails ONLY the keys the PR itself pushed below the base tree's
    census. The fixture is a real mini-validator (`census.py`, one baseline line
    per file = number of `SWALLOW` lines in it) and a real git history, so the
    gate really regenerates at HEAD and really regenerates again in a worktree
    of the base commit -- nothing here sets a baseline directly.
    """

    CENSUS = (
        "import pathlib, sys\n"
        "root = pathlib.Path(__file__).resolve().parent\n"
        "lines = []\n"
        "for f in sorted(root.glob('*.py')):\n"
        "    n = f.read_text().count('SWALLOW')\n"
        "    if n:\n"
        "        lines.append(f'{f.name}::{n}')\n"
        "(root / 'census_baseline.txt').write_text('\\n'.join(lines) + '\\n')\n"
    )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        # `git init -b` needs git >= 2.28; the self-hosted runners have 2.25 (#4118).
        _git("init", "-q", cwd=self.repo)
        _git("symbolic-ref", "HEAD", "refs/heads/develop", cwd=self.repo)
        _git("config", "user.email", "t@example.com", cwd=self.repo)
        _git("config", "user.name", "t", cwd=self.repo)
        (self.repo / "census.py").write_text(self.CENSUS, encoding="utf-8")
        self.baseline = self.repo / "census_baseline.txt"

    def tearDown(self):
        self._tmp.cleanup()

    def _commit_all(self, msg):
        _git("add", "-A", cwd=self.repo)
        r = _git("commit", "-q", "-m", msg, cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        return _git("rev-parse", "HEAD", cwd=self.repo).stdout.strip()

    def _write(self, name, swallows):
        (self.repo / name).write_text("SWALLOW\n" * swallows + "x = 1\n", encoding="utf-8")

    def _regenerate_and_commit_baseline(self, msg):
        subprocess.run([sys.executable, "census.py"], cwd=str(self.repo), check=True)
        return self._commit_all(msg)

    def _base_with(self, **swallows):
        for name, n in swallows.items():
            self._write(name, n)
        return self._regenerate_and_commit_baseline("base")

    def _pr_merge(self, base_sha, edit):
        """A PR branch off `base_sha` applying `edit()`, merged back with --no-ff:
        GitHub's test-merge commit, which is what actions/checkout checks out."""
        _git("checkout", "-q", "-b", "pr", base_sha, cwd=self.repo)
        edit()
        self._commit_all("pr")
        _git("checkout", "-q", "develop", cwd=self.repo)
        r = _git("merge", "--no-ff", "-q", "-m", "test-merge", "pr", cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def _gate(self, *extra, regen=None):
        return subprocess.run(
            [
                sys.executable, str(_MOD_PATH), "census_baseline.txt",
                regen or f"{sys.executable} census.py", *extra,
            ],
            cwd=str(self.repo), capture_output=True, text=True, timeout=60,
        )

    def test_pr_that_cleans_a_site_without_regenerating_fails(self):
        """THE simulated PR diff: `a.py` loses its SWALLOW line, the baseline is
        not touched. Without --base-sha this is the green-PR/red-develop shape."""
        base = self._base_with(**{"a.py": 1, "b.py": 1})
        self._pr_merge(base, lambda: self._write("a.py", 0))
        without = self._gate()
        self.assertEqual(without.returncode, 0, without.stdout)  # status quo: self-heals
        with_base = self._gate("--base-sha", base)
        self.assertEqual(with_base.returncode, 1, with_base.stdout + with_base.stderr)
        self.assertIn("  - a.py  (removed entirely", with_base.stdout)
        self.assertIn("census.py", with_base.stdout)  # prints the regenerate command

    def test_pr_that_regenerates_the_shrunk_baseline_passes(self):
        base = self._base_with(**{"a.py": 1, "b.py": 1})

        def edit():
            self._write("a.py", 0)
            subprocess.run([sys.executable, "census.py"], cwd=str(self.repo), check=True)

        self._pr_merge(base, edit)
        result = self._gate("--base-sha", base)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("matches the tree", result.stdout)

    def test_drift_already_stale_at_the_base_is_not_blamed_on_the_pr(self):
        """The control that keeps this from being 'fail on any shrink': develop
        already carries a stale baseline (b.py was cleaned by an earlier merge
        that never regenerated). An UNRELATED PR must stay green."""
        base = self._base_with(**{"a.py": 1, "b.py": 1})
        self._write("b.py", 0)
        drifted_base = self._commit_all("develop: b cleaned, baseline not regenerated")
        self._pr_merge(drifted_base, lambda: (self.repo / "unrelated.py").write_text("y = 2\n"))
        result = self._gate("--base-sha", drifted_base)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("not caused by this PR", result.stdout)
        # --fail-on-shrink (the push shape) still fails on the very same tree
        self.assertEqual(self._gate("--fail-on-shrink").returncode, 1)

    def test_pr_is_blamed_only_for_its_own_keys_when_drift_is_also_present(self):
        base = self._base_with(**{"a.py": 1, "b.py": 1})
        self._write("b.py", 0)
        drifted_base = self._commit_all("develop drift")
        self._pr_merge(drifted_base, lambda: self._write("a.py", 0))
        result = self._gate("--base-sha", drifted_base)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("  - a.py  (removed entirely", result.stdout)
        self.assertNotIn("  - b.py", result.stdout)
        self.assertIn("already stale at the base", result.stdout)

    def test_pr_that_reduces_an_already_drifted_key_further_is_blamed(self):
        """base census 2 < committed 3 (drift); the PR takes it to 1. The PR is
        responsible for the 2 -> 1 and must regenerate."""
        self._base_with(**{"a.py": 3})
        self._write("a.py", 2)
        drifted_base = self._commit_all("develop drift 3 -> 2")
        self._pr_merge(drifted_base, lambda: self._write("a.py", 1))
        result = self._gate("--base-sha", drifted_base)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("a.py", result.stdout)
        self.assertIn("base tree census: 2", result.stdout)

    def test_base_sha_does_not_soften_growth(self):
        base = self._base_with(**{"a.py": 1})
        self._pr_merge(base, lambda: self._write("c.py", 1))
        result = self._gate("--base-sha", base)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("out of sync", result.stdout)

    def test_unresolvable_base_is_a_hard_error(self):
        """With fetch-depth 0 the PR base always resolves, so failing to resolve it is
        a broken checkout, not a reason to wave the PR through."""
        base = self._base_with(**{"a.py": 1, "b.py": 1})
        self._pr_merge(base, lambda: self._write("a.py", 0))
        result = self._gate("--base-sha", "0" * 40)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("does not resolve", result.stdout)

    def test_validator_absent_at_base_warns_and_self_heals(self):
        """A validator introduced by the PR has no base census; that is the one
        legitimate reason to fall back to self-healing."""
        (self.repo / "README").write_text("x\n")
        base = self._commit_all("base without the validator")

        def edit():
            (self.repo / "census.py").write_text(self.CENSUS, encoding="utf-8")
            self._write("a.py", 1)
            self._write("b.py", 1)
            subprocess.run([sys.executable, "census.py"], cwd=str(self.repo), check=True)

        self._pr_merge(base, edit)
        self._write("a.py", 0)  # uncommitted: the regenerate step sees a shrink
        result = self._gate("--base-sha", base)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("::warning", result.stdout)
        self.assertIn("absent at the base", result.stdout)

    def test_validator_that_fails_at_base_fails_and_shows_its_stderr(self):
        """A validator that exists at the base but exits non-zero there cannot be
        attributed; failing closed (with its stderr) beats a silent pass."""
        self._base_with(**{"a.py": 1, "b.py": 1})
        (self.repo / "census.py").write_text(
            "import sys\nsys.stderr.write('boom from base validator')\nsys.exit(3)\n", encoding="utf-8"
        )
        broken_base = self._commit_all("base validator broken")

        def edit():
            (self.repo / "census.py").write_text(self.CENSUS, encoding="utf-8")
            self._write("a.py", 0)

        self._pr_merge(broken_base, edit)
        result = self._gate("--base-sha", broken_base)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("boom from base validator", result.stdout)

    def test_fail_on_shrink_takes_precedence_over_base_sha(self):
        base = self._base_with(**{"a.py": 1})
        self._write("a.py", 0)
        drifted = self._commit_all("drift")
        result = self._gate("--fail-on-shrink", "--base-sha", drifted)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Baseline census shrank", result.stdout)

    def test_unmarked_shrink_is_still_out_of_scope_with_require_marker(self):
        """Control: --require-marker scoping (#769) is unchanged by --base-sha, so a
        PR that only shrinks an UNMARKED entry is not asked to regenerate."""
        script = (
            "import pathlib\n"
            "root = pathlib.Path(__file__).resolve().parent\n"
            "n = sum(f.read_text().count('SWALLOW') for f in root.glob('[ab].py'))\n"
            "lines = ['marked_fn::' + str((root/'a.py').read_text().count('SWALLOW')) + '  # clone family',"
            " 'plain::' + str((root/'b.py').read_text().count('SWALLOW'))]\n"
            "(root / 'census_baseline.txt').write_text('\\n'.join(lines) + '\\n')\n"
        )
        (self.repo / "census.py").write_text(script, encoding="utf-8")
        base = self._base_with(**{"a.py": 1, "b.py": 1})
        self._pr_merge(base, lambda: self._write("b.py", 0))  # only the UNMARKED key shrinks
        result = self._gate("--base-sha", base, "--require-marker", "# clone family")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


    def test_marked_shrink_is_blamed_with_require_marker(self):
        """Pair of the control above: the MARKED key shrinking is the PR's to commit."""
        script = (
            "import pathlib\n"
            "root = pathlib.Path(__file__).resolve().parent\n"
            "lines = ['marked_fn::' + str((root/'a.py').read_text().count('SWALLOW')) + '  # clone family',"
            " 'plain::' + str((root/'b.py').read_text().count('SWALLOW'))]\n"
            "(root / 'census_baseline.txt').write_text('\\n'.join(lines) + '\\n')\n"
        )
        (self.repo / "census.py").write_text(script, encoding="utf-8")
        base = self._base_with(**{"a.py": 2, "b.py": 1})
        self._pr_merge(base, lambda: self._write("a.py", 1))
        result = self._gate("--base-sha", base, "--require-marker", "# clone family")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("marked_fn  (2 -> 1", result.stdout)


class TestWorkflowWiresBaseShaOnPullRequests(unittest.TestCase):
    """#1641 class sweep, pinned: every baseline-shrink step in code-validation.yml
    must give a pull_request run a way to catch its own shrink. Three shapes exist:
    the shared gate (`--base-sha`), and two hand-rolled bash steps. The latter
    used `FAIL_ON_SHRINK: ${{ github.event_name != 'pull_request' }}` and then
    `[ -n "$FAIL_ON_SHRINK" ]`; the env value is the STRING 'false' on a PR, which
    is non-empty, so they failed any shrink on a PR too (drift included)."""

    WORKFLOW = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "code-validation.yml"

    def setUp(self):
        self.text = self.WORKFLOW.read_text(encoding="utf-8")

    def _gate_steps(self):
        import re
        # one "- name:" step per chunk
        chunks = re.split(r"\n    - name: ", self.text)
        return [c for c in chunks if "baseline_shrink_gate.py" in c and "--already-regenerated" in c]

    def test_every_gate_invocation_passes_base_sha_on_pull_requests(self):
        steps = self._gate_steps()
        self.assertGreaterEqual(len(steps), 8, "expected the 8 shared-gate callers")
        for step in steps:
            with self.subTest(step=step.splitlines()[0] + " / " + step.split("baseline_shrink_gate.py")[1][:80]):
                self.assertIn("$BASE_SHA_ARG", step)  # used in the command, not just declared
                self.assertIn("github.event.pull_request.base.sha", step)
                self.assertIn("--base-sha", step)

    def test_no_boolean_fail_on_shrink_env_that_is_truthy_when_false(self):
        self.assertNotIn("FAIL_ON_SHRINK: ${{ github.event_name != 'pull_request' }}", self.text)


if __name__ == "__main__":
    unittest.main()
