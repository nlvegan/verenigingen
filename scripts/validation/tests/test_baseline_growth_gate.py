"""Per-key "Baseline did not grow" gate (#4223).

Every count-baseline ratchet in ``code-validation.yml`` used to compare the SUM of its
baseline against the base's, so fixing one site and adding another, then regenerating the
baseline, passed (140 -> 140). ``baseline_growth_gate.py`` compares per key.

Three layers:

* unit tests of the parse / rename / growth functions;
* the CLI on a throwaway git repo, with a fake validator that really regenerates;
* ``WorkflowStepBehaviourTests``, which EXTRACTS each ratchet's "did not grow" step from the
  workflow and RUNS it on a throwaway repo, so it is the shipped YAML that is tested, not the
  helper next to it.

Stdlib only (CI's validation job has no PyYAML).
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
HELPER = REPO / "scripts/validation/baseline_growth_gate.py"
PROBE = REPO / "scripts/validation/baseline_base_probe.py"
WORKFLOW = REPO / ".github/workflows/code-validation.yml"

sys.path.insert(0, str(HELPER.parent))
import baseline_growth_gate as gate  # noqa: E402


class ParseTests(unittest.TestCase):
    def test_a_key_may_contain_double_colons_and_a_trailing_comment_is_ignored(self):
        got = gate.parse_counts("# header\n\na.py::Cls.test_x::KIND::2\n_helper::3  # clone family, 1 pair(s)\n")
        self.assertEqual(got, {"a.py::Cls.test_x::KIND": 2, "_helper": 3})

    def test_a_repeated_key_is_summed(self):
        self.assertEqual(gate.parse_counts("a::f::1\na::f::1\n"), {"a::f": 2})

    def test_marker_keeps_only_marked_lines(self):
        text = "_a::2  # clone family, x\n_b::5\n"
        self.assertEqual(gate.parse_counts(text, "# clone family"), {"_a": 2})


class GrowthTests(unittest.TestCase):
    def test_a_swap_with_an_unchanged_total_is_growth(self):
        base = {"a.py::f": 1, "b.py::g": 1}
        head = {"a.py::f": 1, "c.py::h": 1}
        self.assertEqual(gate.growth_problems(base, head), ["c.py::h: 0 -> 1"])
        self.assertEqual(sum(base.values()), sum(head.values()))

    def test_a_higher_count_on_an_existing_key_is_growth(self):
        self.assertEqual(gate.growth_problems({"a::f": 1}, {"a::f": 2}), ["a::f: 1 -> 2"])

    def test_shrinkage_is_not_growth(self):
        self.assertEqual(gate.growth_problems({"a::f": 2, "b::g": 1}, {"a::f": 1}), [])


class RenameTests(unittest.TestCase):
    NS = "R100\told/a.py\tnew/a.py\nM\tkeep.py\nD\tgone.py\nR087\tx.py\ty.py\n"

    def test_only_renames_are_parsed(self):
        self.assertEqual(gate.parse_renames(self.NS), {"old/a.py": "new/a.py", "x.py": "y.py"})

    def test_a_renamed_file_re_keys_every_entry_in_it(self):
        base = {"old/a.py::f::K": 1, "old/a.py::g::K": 2, "keep.py::f::K": 1}
        got = gate.apply_renames(base, gate.parse_renames(self.NS))
        self.assertEqual(got, {"new/a.py::f::K": 1, "new/a.py::g::K": 2, "keep.py::f::K": 1})

    def test_a_kind_prefixed_key_with_a_stripped_path_prefix_follows_the_rename(self):
        # the order-dependence baseline: `COMMIT <path relative to verenigingen/>::n`
        renames = {"verenigingen/old/t.py": "verenigingen/new/t.py"}
        got = gate.apply_renames({"COMMIT old/t.py": 3}, renames, "verenigingen/")
        self.assertEqual(got, {"COMMIT new/t.py": 3})

    def test_a_non_path_key_is_left_alone(self):
        self.assertEqual(gate.apply_renames({"_helper": 2}, {"x.py": "y.py"}), {"_helper": 2})


# ---------------------------------------------------------------------------------------
# A throwaway repo and a fake validator that REALLY regenerates its baseline, so the
# "validator changed" branch (which re-scans the base tree) is exercised end to end.
# ---------------------------------------------------------------------------------------

FAKE_VALIDATOR = '''\
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[{depth}]
WIDE = {wide}
LINE = {line!r}
args = sys.argv[1:]
out = ROOT / {baseline!r}
if "--baseline" in args:
    out = Path(args[args.index("--baseline") + 1])
if "--update-baseline" in args:
    nxt = args[args.index("--update-baseline") + 1:][:1]
    if nxt and not nxt[0].startswith("-"):
        out = Path(nxt[0])
rows = []
for f in sorted((ROOT / {scan_root!r}).rglob("*.py")):
    hits = sum(1 for ln in f.read_text().splitlines() if "BAD" in ln or (WIDE and "WIDE" in ln))
    if hits:
        rel = str(f.relative_to(ROOT / {key_root!r}))
        rows.append(LINE.format(rel=rel, stem=f.stem, n=hits))
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text("# header\\n" + "\\n".join(rows) + "\\n")
'''


def _toy_git(repo, *args, check=True):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, env=env)
    if check and done.returncode != 0:
        raise AssertionError(f"git {args}: {done.stderr}")
    return done.stdout.strip()


class ToyRepo:
    """base commit + head commit of a repo laid out like one ratchet's files."""

    def __init__(self, baseline, validator, line, scan_root="scan", key_root="", helper=True):
        self.dir = Path(tempfile.mkdtemp(prefix="growth4223-"))
        self.baseline, self.validator, self.scan_root = baseline, validator, scan_root
        self.line, self.key_root = line, key_root
        _toy_git(self.dir, "init", "-q")
        if helper:
            self.write("scripts/validation/baseline_growth_gate.py", HELPER.read_text())
            # The gate imports the shared base-probe sibling (#4504).
            self.write("scripts/validation/baseline_base_probe.py", PROBE.read_text())
        self.set_validator(wide=False)

    def write(self, rel, text):
        path = self.dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def set_validator(self, wide):
        self.write(self.validator, FAKE_VALIDATOR.format(
            wide=wide, line=self.line, baseline=self.baseline, scan_root=self.scan_root,
            key_root=self.key_root, depth=len(Path(self.validator).parts) - 1))

    def regenerate_baseline(self):
        subprocess.run([sys.executable, self.validator, "--update-baseline"], cwd=self.dir, check=True,
                       capture_output=True)

    def commit(self, message):
        _toy_git(self.dir, "add", "-A")
        _toy_git(self.dir, "commit", "-q", "-m", message)
        return _toy_git(self.dir, "rev-parse", "HEAD")

    def cleanup(self):
        shutil.rmtree(self.dir, ignore_errors=True)


LINE_FORMATS = {
    "path": "{rel}::fn::{n}",
    "clone": "_{stem}::{n}  # clone family, 1 near-identical pair(s)",
    "order": "COMMIT {rel}::{n}  # order-dependence",
    "orphan": "critical_operation_rule.json::{stem}::{n}",
    "nocount": "{rel}::fn::form",  # one line per entry, no `::<count>`
}


class GateCliTests(unittest.TestCase):
    """The helper CLI, on a 'path' baseline with a fake validator."""

    def setUp(self):
        self.repo = ToyRepo("scripts/validation/x_baseline.txt", "scripts/validation/x_validator.py",
                            LINE_FORMATS["path"])
        self.addCleanup(self.repo.cleanup)
        self.repo.write("scan/a.py", "BAD\nWIDE\n")  # a widened rule finds a 2nd hit here
        self.repo.write("scan/b.py", "BAD\n")
        self.repo.regenerate_baseline()
        self.base = self.repo.commit("base")

    def run_gate(self, *extra):
        return subprocess.run(
            [sys.executable, "scripts/validation/baseline_growth_gate.py", "--base-sha", self.base,
             "--baseline", self.repo.baseline, "--validator", self.repo.validator, *extra],
            cwd=self.repo.dir, capture_output=True, text=True)

    def test_fix_one_add_one_with_a_regenerated_baseline_fails(self):
        self.repo.write("scan/a.py", "fixed\n")
        self.repo.write("scan/c.py", "BAD\n")
        self.repo.regenerate_baseline()
        self.repo.commit("swap")
        done = self.run_gate()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("scan/c.py::fn: 0 -> 1", done.stdout)

    def test_control_fixing_one_site_passes(self):
        self.repo.write("scan/a.py", "fixed\n")
        self.repo.regenerate_baseline()
        self.repo.commit("fix")
        self.assertEqual(self.run_gate().returncode, 0)

    def test_a_pure_file_rename_passes(self):
        _toy_git(self.repo.dir, "mv", "scan/a.py", "scan/renamed.py")
        self.repo.regenerate_baseline()
        self.repo.commit("rename")
        done = self.run_gate()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_rename_plus_a_new_site_fails(self):
        _toy_git(self.repo.dir, "mv", "scan/a.py", "scan/renamed.py")
        self.repo.write("scan/new.py", "BAD\n")
        self.repo.regenerate_baseline()
        self.repo.commit("rename and add")
        self.assertEqual(self.run_gate().returncode, 1)

    def test_a_genuinely_widened_validator_with_a_regenerated_baseline_passes(self):
        self.repo.set_validator(wide=True)
        self.repo.regenerate_baseline()
        self.repo.commit("widen validator")
        self.assertIn("scan/a.py::fn::2", (self.repo.dir / self.repo.baseline).read_text())
        done = self.run_gate()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("re-scanning the base tree", done.stdout)

    def test_a_widened_validator_does_not_excuse_a_site_added_in_the_same_pr(self):
        self.repo.set_validator(wide=True)
        self.repo.write("scan/c.py", "BAD\n")
        self.repo.regenerate_baseline()
        self.repo.commit("widen and add")
        done = self.run_gate()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("scan/c.py::fn: 0 -> 1", done.stdout)

    def test_a_validator_that_crashes_on_the_base_tree_fails_closed(self):
        self.repo.write(self.repo.validator, "raise SystemExit(3)\n")
        self.repo.commit("break validator")
        done = self.run_gate()
        self.assertEqual(done.returncode, gate.EXIT_FAILED_CLOSED, done.stdout + done.stderr)
        self.assertEqual(gate.EXIT_FAILED_CLOSED, 2)  # the workflow tells growth (1) from a failed comparison (2)
        self.assertNotIn("new or higher", done.stdout)
        self.assertIn("failed closed", done.stdout)

    def test_a_head_baseline_that_cannot_be_read_fails_closed_not_as_growth(self):
        # Not a RuntimeError: the head baseline is read OUTSIDE base_counts, so deleting it raised
        # FileNotFoundError, which used to escape as a traceback with exit 1 ("baseline grew").
        (self.repo.dir / self.repo.baseline).unlink()
        self.repo.commit("delete baseline")
        done = self.run_gate()
        self.assertEqual(done.returncode, gate.EXIT_FAILED_CLOSED, done.stdout + done.stderr)
        self.assertIn("failed closed", done.stdout)
        self.assertIn("FileNotFoundError", done.stdout)
        self.assertNotIn("new or higher", done.stdout)
        self.assertNotIn("Traceback", done.stderr)

    def _main_with_base_counts_raising(self, exc):
        argv = ["--base-sha", self.base, "--baseline", self.repo.baseline,
                "--validator", self.repo.validator, "--repo", str(self.repo.dir)]
        with mock.patch.object(gate, "base_counts", side_effect=exc):
            return gate.main(argv)

    def test_any_unexpected_exception_type_fails_closed(self):
        for exc in (OSError("disk"), ValueError("parse"), KeyError("k"),
                    subprocess.CalledProcessError(1, "git")):
            with self.subTest(exc=type(exc).__name__):
                self.assertEqual(self._main_with_base_counts_raising(exc), gate.EXIT_FAILED_CLOSED)

    def test_ctrl_c_and_system_exit_still_propagate(self):
        # Control for the catch-all: it must be `except Exception`, not BaseException.
        for exc in (KeyboardInterrupt(), SystemExit(7)):
            with self.subTest(exc=type(exc).__name__):
                with self.assertRaises(type(exc)):
                    self._main_with_base_counts_raising(exc)

    def test_no_baseline_at_the_base_is_nothing_to_compare(self):
        done = subprocess.run(
            [sys.executable, "scripts/validation/baseline_growth_gate.py", "--base-sha", self.base,
             "--baseline", "scripts/validation/never_existed.txt", "--validator", self.repo.validator],
            cwd=self.repo.dir, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("No baseline on the base branch yet", done.stdout)

    # #4431: only "the path is absent at a VALID base" may read as no baseline yet.
    def _run_gate_at(self, base_sha):
        return subprocess.run(
            [sys.executable, "scripts/validation/baseline_growth_gate.py", "--base-sha", base_sha,
             "--baseline", self.repo.baseline, "--validator", self.repo.validator],
            cwd=self.repo.dir, capture_output=True, text=True)

    def test_a_base_sha_that_does_not_exist_fails_closed_not_as_no_baseline(self):
        done = self._run_gate_at("0" * 40)
        self.assertEqual(done.returncode, gate.EXIT_FAILED_CLOSED, done.stdout + done.stderr)
        self.assertNotIn("No baseline on the base branch yet", done.stdout)

    def test_a_base_ref_that_is_not_a_commit_fails_closed(self):
        tree_sha = _toy_git(self.repo.dir, "rev-parse", f"{self.base}^{{tree}}")
        done = self._run_gate_at(tree_sha)
        self.assertEqual(done.returncode, gate.EXIT_FAILED_CLOSED, done.stdout + done.stderr)

    def test_control_a_valid_base_with_an_unchanged_baseline_passes_and_compares(self):
        done = self._run_gate_at(self.base)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Baseline did not grow.", done.stdout)

    def test_a_baseline_whose_blob_is_missing_at_the_base_fails_closed(self):
        blob = _toy_git(self.repo.dir, "rev-parse", f"{self.base}:{self.repo.baseline}")
        loose = self.repo.dir / ".git" / "objects" / blob[:2] / blob[2:]
        self.assertTrue(loose.exists(), "toy repo blob is expected to be loose")
        loose.chmod(0o644)
        loose.unlink()
        done = self._run_gate_at(self.base)
        self.assertEqual(done.returncode, gate.EXIT_FAILED_CLOSED, done.stdout + done.stderr)
        self.assertNotIn("No baseline on the base branch yet", done.stdout)

    def test_a_repo_argument_that_is_not_a_git_repository_fails_closed(self):
        # Outside the toy repo, or git would discover it as the parent repository.
        broken = Path(tempfile.mkdtemp(prefix="growth4431-notrepo-"))
        self.addCleanup(shutil.rmtree, broken, True)
        done = subprocess.run(
            [sys.executable, str(self.repo.dir / "scripts/validation/baseline_growth_gate.py"),
             "--base-sha", self.base, "--baseline", self.repo.baseline,
             "--validator", self.repo.validator, "--repo", str(broken)],
            capture_output=True, text=True)
        self.assertEqual(done.returncode, gate.EXIT_FAILED_CLOSED, done.stdout + done.stderr)


# ---------------------------------------------------------------------------------------
# The shipped workflow: extract every "did not grow" step and run it.
# ---------------------------------------------------------------------------------------

_STEP_SPLIT = re.compile(r"^    - name: (?P<name>.+)$", re.M)

# kind of baseline line and whether keys are file paths a rename can follow. The prefix the
# baseline strips from repo paths is read from the step's own --path-prefix, so the toy repo
# cannot drift from the YAML (round 2 of #4223: it did, and a broken step passed).
STEP_KINDS = {
    "submittability_drift_baseline.txt": ("path", True),
    "field_reference_baseline.txt": ("path", True),
    "javascript_form_field_baseline.txt": ("path", True),
    "failed_write_baseline.txt": ("path", True),
    "error_swallow_baseline.txt": ("path", True),
    "log_error_arg_order_baseline.txt": ("path", True),
    "db_clock_date_window_baseline.txt": ("path", True),
    "critical_operation_rule_orphan_baseline.txt": ("orphan", False),
    "test_quality_baseline.txt": ("path", True),
    "duplicate_helper_baseline.txt": ("clone", False),
    "duplicate_helper_scripts_baseline.txt": ("clone", False),
    "order_dependence_baseline.txt": ("order", True),
    "harness_super_skip_baseline.txt": ("nocount", True),
    "harness_factory_shadow_baseline.txt": ("nocount", True),
    "teardown_delete_loop_baseline.txt": ("nocount", True),
    "admin_label_tier_baseline.txt": ("nocount", True),
    "validation_context_gate_baseline.txt": ("nocount", True),
}


def growth_steps_4223():
    """[(step name, baseline repo path, validator repo path, run script)] for every ratchet step."""
    text = WORKFLOW.read_text()
    found = []
    starts = list(_STEP_SPLIT.finditer(text))
    for i, m in enumerate(starts):
        end = starts[i + 1].start() if i + 1 < len(starts) else len(text)
        block = re.split(r"\n  (?=\S)", text[m.start():end], maxsplit=1)[0]  # stop at the next job / job comment
        base = re.search(r"^\s+BASELINE=(\S+)", block, re.M)
        tool = re.search(r"^\s+(?:VALIDATOR|SCANNER)=(\S+)", block, re.M)
        if not (base and tool and "BASE_SHA" in block and "did not grow" in m["name"]):
            continue
        if "--check-growth" in block:
            continue  # a ratchet with its own base-tree census (guarded-assert, #4202/#4228)
        run = block[block.index("run: |") + len("run: |"):]
        found.append((m["name"], base[1], tool[1], textwrap.dedent(run).strip("\n") + "\n"))
    return found


def step_path_prefix(script):
    found = re.search(r"--path-prefix\s+(\S+)", script)
    return found[1] if found else ""


def baseline_key_paths(baseline_rel, kind):
    """File paths named by the keys of a committed baseline ([] for non-path kinds)."""
    if kind in ("orphan", "clone"):
        return []
    out = []
    for line in (REPO / baseline_rel).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(line.split("::", 1)[0].rpartition(" ")[2])
    return out


class WorkflowStepBehaviourTests(unittest.TestCase):
    """Run each shipped step on a throwaway repo (the shell is the thing under test)."""

    @classmethod
    def setUpClass(cls):
        cls.steps = growth_steps_4223()
        cls.bin = Path(tempfile.mkdtemp(prefix="growth4223bin-"))
        (cls.bin / "python").symlink_to(sys.executable)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.bin, ignore_errors=True)

    def test_every_count_baseline_ratchet_step_is_found(self):
        # Control: a scan that finds no steps would pass every test below.
        got = sorted(Path(b).name for _, b, _, _ in self.steps)
        self.assertEqual(got, sorted(STEP_KINDS), got)

    def test_every_job_that_compares_with_the_base_checks_out_full_history(self):
        # A depth-1 checkout has no base commit, so the gate fails closed on every PR (#4661 review).
        jobs = re.split(r"\n(?=  [\w-]+:\n)", WORKFLOW.read_text())
        gated = [job for job in jobs if re.search(r"^ +python scripts/validation/baseline_growth_gate\.py", job, re.M)]
        self.assertGreater(len(gated), 5)
        for job in gated:
            with self.subTest(job=job.strip().split(":", 1)[0]):
                self.assertRegex(job, r"uses: actions/checkout@v\d+\n +with:\n(?: +.*\n)*? +fetch-depth: 0\n")

    def test_each_steps_path_prefix_matches_the_validators_real_key_root(self):
        # The toy repo takes its prefix from the YAML, so the YAML itself needs an independent
        # check: every file named by a key in the REAL committed baseline must exist under
        # REPO / prefix. A step that omits `--path-prefix verenigingen/` for a validator keyed
        # relative to verenigingen/ fails here, and renames then read as growth.
        checked = {}
        for name, baseline, _validator, script in self.steps:
            kind, _ = STEP_KINDS[Path(baseline).name]
            paths = baseline_key_paths(baseline, kind)
            prefix = step_path_prefix(script)
            checked[Path(baseline).name] = len(paths)
            for path in paths:
                with self.subTest(step=name, baseline=Path(baseline).name, key_path=path):
                    self.assertTrue((REPO / (prefix + path)).exists(), f"prefix {prefix!r}")
        # Control 1: the committed baselines exercise the check at all.
        self.assertGreater(checked["teardown_delete_loop_baseline.txt"], 0, checked)
        # Control 2: the check can fail. With the prefix the buggy step had, those keys do not exist.
        wrong = [p for p in baseline_key_paths("scripts/validation/teardown_delete_loop_baseline.txt", "nocount")
                 if not (REPO / p).exists()]
        self.assertTrue(wrong)

    def test_prefix_follows_the_validators_scan_root_even_when_its_baseline_is_empty(self):
        # harness_super_skip and harness_factory_shadow have EMPTY baselines today, so the
        # existence check above cannot see them. Their source names the root their keys are
        # relative to: `SCAN_ROOT` (= verenigingen/) means a prefix is needed; the others key
        # relative to the repo root.
        for name, baseline, validator, script in self.steps:
            kind, _ = STEP_KINDS[Path(baseline).name]
            if kind in ("orphan", "clone", "order"):
                continue
            source = (REPO / validator).read_text(encoding="utf-8")
            expected = "verenigingen/" if re.search(r"\bSCAN_ROOT\b", source) else ""
            with self.subTest(step=name, baseline=Path(baseline).name):
                self.assertEqual(step_path_prefix(script), expected)

    def test_a_validator_that_crashes_fails_closed_with_exit_2_and_does_not_claim_growth(self):
        def scenario(repo, script, baseline_name):
            if baseline_name == "order_dependence_baseline.txt":
                self.skipTest("its validator-changed branch is order_dependence_scanner_edit_gate.py (#950)")
            base = self._seed(repo)
            repo.write(repo.validator, "raise SystemExit(3)\n")
            repo.commit("break the validator")
            done = self._run_step_4223(repo, base, script)
            out = done.stdout + done.stderr
            self.assertEqual(done.returncode, 2, out)
            self.assertIn("failed closed", out)
            self.assertNotIn("new or higher", out)
            self.assertNotIn("recorded into the baseline", out)
        self._for_each_step(scenario)

    def test_the_census_arguments_each_step_passes_are_flags_the_real_validator_defines(self):
        # The fake validator accepts anything; this ties the argument shape to the real source.
        for name, baseline, validator, script in self.steps:
            census = re.search(r"--validator \"\$\w+\".*? -- (.*?) \|\| rc", script)
            flags = re.findall(r"--[a-z-]+", census[1]) if census else ["--update-baseline"]
            source = (REPO / validator).read_text(encoding="utf-8")
            for flag in flags:
                with self.subTest(step=name, flag=flag):
                    self.assertIn(f"{flag}", source)

    def _toy(self, baseline, validator, script):
        kind, _ = STEP_KINDS[Path(baseline).name]
        prefix = step_path_prefix(script)
        scan_root = "verenigingen/scan" if prefix else "scan"
        return ToyRepo(baseline, validator, LINE_FORMATS[kind], scan_root=scan_root,
                       key_root=prefix.rstrip("/"))

    def _run_step_4223(self, repo, base_sha, script):
        env = dict(os.environ, BASE_SHA=base_sha, PATH=f"{self.bin}:{os.environ['PATH']}")
        return subprocess.run(["bash", "-e", "-c", script], cwd=repo.dir, capture_output=True, text=True, env=env)

    def _for_each_step(self, scenario):
        self.assertTrue(self.steps)
        for name, baseline, validator, script in self.steps:
            with self.subTest(step=name, baseline=Path(baseline).name):
                repo = self._toy(baseline, validator, script)
                self.addCleanup(repo.cleanup)
                scenario(repo, script, Path(baseline).name)

    def _seed(self, repo):
        root = repo.scan_root
        repo.write(f"{root}/a.py", "BAD\n")
        repo.write(f"{root}/b.py", "BAD\n")
        repo.regenerate_baseline()
        return repo.commit("base")

    def test_fix_one_add_one_with_a_regenerated_baseline_fails_every_step(self):
        def scenario(repo, script, _):
            base = self._seed(repo)
            repo.write(f"{repo.scan_root}/a.py", "fixed\n")
            repo.write(f"{repo.scan_root}/c.py", "BAD\n")
            repo.regenerate_baseline()
            repo.commit("swap")
            done = self._run_step_4223(repo, base, script)
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self._for_each_step(scenario)

    def test_control_fixing_one_site_passes_every_step(self):
        def scenario(repo, script, _):
            base = self._seed(repo)
            repo.write(f"{repo.scan_root}/a.py", "fixed\n")
            repo.regenerate_baseline()
            repo.commit("fix")
            done = self._run_step_4223(repo, base, script)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self._for_each_step(scenario)

    def test_a_pure_file_rename_passes_every_path_keyed_step(self):
        def scenario(repo, script, baseline_name):
            if not STEP_KINDS[baseline_name][1]:
                self.skipTest("keys are not file paths")
            base = self._seed(repo)
            _toy_git(repo.dir, "mv", f"{repo.scan_root}/a.py", f"{repo.scan_root}/renamed.py")
            repo.regenerate_baseline()
            repo.commit("rename")
            done = self._run_step_4223(repo, base, script)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self._for_each_step(scenario)

    def test_a_widened_validator_alone_passes_every_step(self):
        # Control for the next test: the widening itself is not growth.
        def scenario(repo, script, baseline_name):
            if baseline_name == "order_dependence_baseline.txt":
                self.skipTest("its validator-changed branch is order_dependence_scanner_edit_gate.py (#950)")
            repo.write(f"{repo.scan_root}/a.py", "BAD\nWIDE\n")
            repo.write(f"{repo.scan_root}/b.py", "BAD\n")
            repo.regenerate_baseline()
            base = repo.commit("base")
            repo.set_validator(wide=True)
            repo.regenerate_baseline()
            repo.commit("widen")
            self.assertNotEqual((repo.dir / repo.baseline).read_text().count("\n"), 0)
            done = self._run_step_4223(repo, base, script)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self._for_each_step(scenario)

    def test_a_validator_change_does_not_excuse_a_new_site_in_any_step(self):
        def scenario(repo, script, baseline_name):
            if baseline_name == "order_dependence_baseline.txt":
                self.skipTest("its validator-changed branch is order_dependence_scanner_edit_gate.py (#950)")
            base = self._seed(repo)
            repo.set_validator(wide=True)
            repo.write(f"{repo.scan_root}/c.py", "BAD\n")
            repo.regenerate_baseline()
            repo.commit("widen validator and add a site")
            done = self._run_step_4223(repo, base, script)
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self._for_each_step(scenario)


class WorkflowShapeTests(unittest.TestCase):
    """The steps must call the shared helper, and must not skip."""

    def test_no_step_keeps_a_sum_only_comparison_or_a_validator_changed_skip(self):
        text = WORKFLOW.read_text()
        for needle in ("total()", "count()", "Validator changed in this PR", "Enforcer changed in this PR"):
            with self.subTest(needle=needle):
                self.assertNotIn(needle, text)

    def test_every_growth_step_calls_the_helper_and_has_no_early_exit_0(self):
        steps = growth_steps_4223()
        self.assertTrue(steps)
        for name, baseline, validator, script in steps:
            with self.subTest(step=name):
                # Any `exit 0` here is a skip, whatever its wording.
                self.assertNotRegex(script, r"\bexit\s+0\b")
                self.assertIn("scripts/validation/baseline_growth_gate.py", script)
                self.assertIn('--base-sha "$BASE_SHA"', script)
                self.assertIn('--baseline "$BASELINE"', script)
                self.assertIn('--validator "$VALIDATOR"' if "VALIDATOR=" in script else '--validator "$SCANNER"', script)
                self.assertIn("exit 1", script)


if __name__ == "__main__":
    unittest.main()
