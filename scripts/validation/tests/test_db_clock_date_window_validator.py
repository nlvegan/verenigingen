#!/usr/bin/env python3
"""Unit tests for scripts/validation/db_clock_date_window_validator.py.

Pure-Python (no bench/site needed): each case is a source snippet written to a
temp file and run through scan_file(). Run with:
    python -m pytest this_file.py
or plain:
    python scripts/validation/tests/test_db_clock_date_window_validator.py
"""
import contextlib
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_MOD_PATH = Path(__file__).resolve().parents[1] / "db_clock_date_window_validator.py"
_spec = importlib.util.spec_from_file_location("db_clock_date_window_validator", _MOD_PATH)
dcv = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = dcv
_spec.loader.exec_module(dcv)


def _scan(src: str):
    """Return (findings, bad_pragmas) for a snippet."""
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "snippet.py"
        p.write_text(src)
        return dcv.scan_file(p)


def _flagged(src: str) -> list:
    return _scan(src)[0]


class PlantedViolationTest(unittest.TestCase):
    """The CONTROL: the validator must reject the exact shapes #668 describes.

    Without this, a clean scan of the real tree is equally consistent with
    "there is nothing left to find" and "the detector cannot find anything" --
    see CLAUDE.md's rule 2 ("a check without a control proves nothing").
    """

    def test_the_sharpest_site_from_668_is_flagged(self):
        """security_monitoring.py's own rapid-SEPA-mandate-creation query,
        verbatim, before its fix."""
        findings = _flagged(
            "def check_sepa_operation_anomalies(self):\n"
            "    rapid_sepa = frappe.db.sql('''\n"
            "        SELECT owner, COUNT(*) as count\n"
            "        FROM `tabSEPA Mandate`\n"
            "        WHERE creation > DATE_SUB(NOW(), INTERVAL 1 HOUR)\n"
            "        GROUP BY owner\n"
            "        HAVING count > 5\n"
            "    ''')\n"
        )
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0][0], "check_sepa_operation_anomalies")

    def test_date_sub_curdate_is_flagged(self):
        findings = _flagged(
            "def f():\n"
            "    frappe.db.sql('SELECT * FROM t WHERE d >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)')\n"
        )
        self.assertEqual(len(findings), 1)

    def test_datediff_against_curdate_is_flagged(self):
        findings = _flagged(
            "def f():\n"
            "    frappe.db.sql('SELECT DATEDIFF(CURDATE(), next_invoice_date) FROM t')\n"
        )
        self.assertEqual(len(findings), 1)

    def test_timestampdiff_against_curdate_is_flagged(self):
        findings = _flagged(
            "def f():\n"
            "    frappe.db.sql('SELECT TIMESTAMPDIFF(YEAR, birth_date, CURDATE()) FROM t')\n"
        )
        self.assertEqual(len(findings), 1)

    def test_curdate_minus_interval_is_flagged(self):
        findings = _flagged(
            "def f():\n"
            "    frappe.db.sql('SELECT * FROM t WHERE d >= CURDATE() - INTERVAL 7 DAY')\n"
        )
        self.assertEqual(len(findings), 1)

    def test_direct_comparison_against_now_is_flagged(self):
        findings = _flagged(
            "def f():\n"
            "    frappe.db.sql('SELECT * FROM t WHERE last_execution < DATE_SUB(NOW(), INTERVAL 25 HOUR)')\n"
        )
        self.assertEqual(len(findings), 1)

    def test_year_curdate_equality_is_flagged(self):
        findings = _flagged(
            "def f():\n"
            "    frappe.db.sql('SELECT * FROM t WHERE YEAR(posting_date) = YEAR(CURDATE())')\n"
        )
        self.assertEqual(len(findings), 1)


class AcceptsCorrectCallTest(unittest.TestCase):
    """The validator must NOT flag the fixed shape, or a Python-side `now()`."""

    def test_parameterized_boundary_is_not_flagged(self):
        """The actual fix shape: compute the boundary in Python, bind it."""
        findings = _flagged(
            "def f():\n"
            "    cutoff = add_to_date(now_datetime(), hours=-1)\n"
            "    frappe.db.sql('SELECT * FROM t WHERE creation > %s', (cutoff,))\n"
        )
        self.assertEqual(findings, [])

    def test_lowercase_now_python_call_is_not_flagged(self):
        """Lowercase now() is frappe.utils.now() -- the SITE clock, correct."""
        findings = _flagged(
            "def f(doc):\n"
            "    doc.last_updated = now()\n"
        )
        self.assertEqual(findings, [])

    def test_bare_now_with_no_comparison_is_not_flagged(self):
        """An instant with nothing to get wrong -- not a date WINDOW."""
        findings = _flagged(
            "def f():\n"
            "    return frappe.db.sql('SELECT NOW()')\n"
        )
        self.assertEqual(findings, [])

    def test_commented_out_predicate_is_not_flagged(self):
        findings = _flagged(
            "def f():\n"
            "    # WHERE creation > DATE_SUB(NOW(), INTERVAL 1 HOUR)\n"
            "    pass\n"
        )
        self.assertEqual(findings, [])

    def test_prose_mentioning_curdate_with_no_operator_is_not_flagged(self):
        """The exact false-positive #668 grep tripped on: prose in a docstring
        that merely NAMES the database's CURDATE(), with no comparison."""
        findings = _flagged(
            "def f():\n"
            "    '''today is passed as a parameter rather than left to\n"
            "    the database's ``CURDATE()``: the two name different days.\n"
            "    '''\n"
        )
        self.assertEqual(findings, [])

    def test_insert_values_now_is_not_flagged(self):
        """A raw INSERT writing creation/modified as NOW() is #453's WRITE-side
        bug, not this (READ-side) validator's concern."""
        findings = _flagged(
            "def f():\n"
            "    frappe.db.sql(\n"
            "        'INSERT INTO `tabMember` (name, creation, modified) "
            "VALUES (%s, NOW(), NOW())'\n"
            "    )\n"
        )
        self.assertEqual(findings, [])


class SuppressionMarkerTest(unittest.TestCase):
    def test_valid_reason_suppresses(self):
        findings, bad = _scan(
            "def f():\n"
            "    q = 'WHERE creation > DATE_SUB(NOW(), INTERVAL 1 HOUR)'  "
            "# db-clock-window-ok: false-positive\n"
        )
        self.assertEqual(findings, [])
        self.assertEqual(bad, [])

    def test_invalid_reason_is_reported_but_still_suppressed(self):
        findings, bad = _scan(
            "def f():\n"
            "    q = 'WHERE creation > DATE_SUB(NOW(), INTERVAL 1 HOUR)'  "
            "# db-clock-window-ok: because-reasons\n"
        )
        self.assertEqual(findings, [])
        self.assertEqual(len(bad), 1)
        self.assertEqual(bad[0][1], "because-reasons")


class ModuleLevelAndNestingTest(unittest.TestCase):
    def test_module_level_predicate_is_flagged_once(self):
        findings = _flagged("QUERY = 'WHERE creation > DATE_SUB(NOW(), INTERVAL 1 HOUR)'\n")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0][0], "<module>")

    def test_predicate_inside_method_is_attributed_to_the_method(self):
        findings = _flagged(
            "class Foo:\n"
            "    def bar(self):\n"
            "        return 'WHERE creation > DATE_SUB(NOW(), INTERVAL 1 HOUR)'\n"
        )
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0][0], "Foo.bar")


class RatchetMechanicsTest(unittest.TestCase):
    """The comparison `main()` actually runs -- see
    log_error_arg_order_validator's identical rationale: a second copy of the
    same one-line dict comprehension could pass even if `>` silently became
    `>=`."""

    def test_new_findings_only_reports_sites_over_baseline(self):
        counts = {"a.py::f": 2, "b.py::g": 1}
        baseline = {"a.py::f": 1}
        new = dcv.new_findings(counts, baseline)
        self.assertEqual(new, {"a.py::f": 2, "b.py::g": 1})

    def test_new_findings_empty_when_counts_match_baseline(self):
        counts = {"a.py::f": 2}
        baseline = {"a.py::f": 2}
        self.assertEqual(dcv.new_findings(counts, baseline), {})

    def test_new_findings_ignores_a_shrunk_site(self):
        counts = {"a.py::f": 0}
        baseline = {"a.py::f": 2}
        self.assertEqual(dcv.new_findings(counts, baseline), {})


class BaselineIsSelfConsistentTest(unittest.TestCase):
    """The committed baseline must equal a fresh scan of this tree, and the
    validator must never flag its OWN documentation.

    CLAUDE.md's own history names the failure mode this guards against: "a
    ratchet whose allowlist names 3 files covered 0 of 93 occurrences" -- a
    baseline that quietly stops matching reality is worse than no ratchet at
    all, because it reads as green.
    """

    @classmethod
    def setUpClass(cls):
        cls.repo_root = dcv.REPO_ROOT
        cls.baseline = dcv.load_baseline(dcv.DEFAULT_BASELINE)
        cls.counts, cls.problems = dcv._counts(
            [str(cls.repo_root / root) for root in dcv.SCAN_ROOTS]
        )

    def test_baseline_file_exists_and_is_non_trivial(self):
        self.assertTrue(dcv.DEFAULT_BASELINE.exists())
        self.assertGreater(len(self.baseline), 0)

    def test_fresh_scan_matches_the_committed_baseline_exactly(self):
        self.assertEqual(
            self.counts,
            self.baseline,
            "the committed baseline has drifted from a fresh scan of the tree -- "
            "regenerate with `python scripts/validation/db_clock_date_window_"
            "validator.py --update-baseline` and review the diff before committing",
        )

    def test_baseline_total_matches_the_documented_count(self):
        """Pinned so a silent change to either the tree OR the detection rules
        is visible in a diff, not just in the baseline file."""
        # 89 / 44, was 90 / 45: #1765 rewrote the pending-applications report onto
        # pending_review_applications, so pending_membership_applications.py::get_data left the baseline.
        # 79 / 44, was 89 / 44 (#672): the Member Age Groups report and the address matchers now read the
        # age from member_age_service, so ten hand-written date windows left the baseline.
        # 66 / 42, was 79 / 44 (#3832): the membership analytics snapshot (calculate_segmentation_data, 6)
        # and page age filter (get_age_group_condition, 7) now age members via member_age_service.
        # 62 / 41, was 66 / 42 (#4408): the email segmentation age_range branch (_get_built_in_segment_recipients,
        # 6 -> 3) and the optimizer's future-birth-date guard (_validate_member_data_bulk, 1) now age members
        # via member_age_service.
        # 60 / 41, was 62 / 41 (#4408): get_segment_suggestions (4 -> 2) counts young members via the owner.
        # 55 / 36, was 60 / 41 (#4956): the analytics forecast (4) and alert rules (1) now count members with
        # the dates of the page Membership Analytics.
        self.assertEqual(sum(self.counts.values()), 55)
        self.assertEqual(len(self.counts), 36)

    def test_the_validators_own_file_is_never_a_finding(self):
        """The self-exclusion this file's docstrings need (they quote the bad
        shape as worked examples) must not silently swallow real findings
        from anywhere else."""
        self.assertFalse(
            any(key.startswith("db_clock_date_window_validator.py::") for key in self.counts)
        )

    def test_no_bad_pragmas_in_the_real_tree(self):
        self.assertEqual(self.problems, [])


class ShrinkExplainerTest(unittest.TestCase):
    """`explain_shrink` must report a shrink that is NOT a fix, and only that (#1802).

    Ported from log_error_arg_order_validator (#1631, #1796). The probe files are
    written inside the repo because `explain_shrink` resolves `REPO_ROOT / rel`.
    """

    BAD = "WHERE creation > DATE_SUB(NOW(), INTERVAL 1 HOUR)"
    GOOD = "WHERE creation > %(since)s"

    def _probe(self, source: str, subdir: str) -> str:
        """Write source to scripts/validation/<subdir>/probe_mod.py; return its repo-relative path."""
        d = dcv.REPO_ROOT / "scripts" / "validation" / subdir
        d.mkdir(exist_ok=True)
        probe = d / "probe_mod.py"
        self.addCleanup(d.rmdir)
        self.addCleanup(probe.unlink, missing_ok=True)
        probe.write_text(source)
        return str(probe.relative_to(dcv.REPO_ROOT))

    def _explain(self, source: str, known: int, subdir: str = "_shrink_probe_scanned"):
        rel = self._probe(source, subdir)
        found = dcv.explain_shrink({f"{rel}::f": known}, [str(dcv.REPO_ROOT / "scripts")])
        return [(u.lineno, u.reason) for u in found]

    def test_partial_genuine_fix_is_not_reported(self):
        """Two bad sites, one fixed: the survivor is still COUNTED, so nothing is unexplained."""
        got = self._explain(
            f"def f():\n    a = '{self.GOOD}'\n    b = '{self.BAD}'\n",
            known=2,
        )
        self.assertEqual(got, [])

    def test_partial_shrink_by_pragma_is_still_reported(self):
        """Control: one site hidden behind a pragma must be reported as suppressed."""
        got = self._explain(
            f"def f():\n    a = '{self.BAD}'  # db-clock-window-ok: false-positive\n"
            f"    b = '{self.BAD}'\n",
            known=2,
        )
        self.assertEqual(got, [(2, "suppressed")])

    def test_unchanged_site_outside_the_count_is_reported_as_unscanned(self):
        """A /tests/ dir is skipped by `_counts`: an unchanged site there left the scan."""
        got = self._explain_under_tests(f"def f():\n    a = '{self.BAD}'\n", known=1)
        self.assertEqual(got, [(2, "unscanned")])

    def test_every_uncounted_site_is_reported_not_just_one(self):
        got = self._explain_under_tests(
            f"def f():\n    a = '{self.BAD}'\n    b = '{self.BAD}'\n", known=2
        )
        self.assertEqual(got, [(2, "unscanned"), (3, "unscanned")])

    def _explain_under_tests(self, source: str, known: int):
        d = dcv.REPO_ROOT / "scripts" / "validation" / "_shrink_probe" / "tests"
        d.parent.mkdir(exist_ok=True)
        d.mkdir(exist_ok=True)
        probe = d / "probe_mod.py"
        self.addCleanup(d.parent.rmdir)
        self.addCleanup(d.rmdir)
        self.addCleanup(probe.unlink, missing_ok=True)
        probe.write_text(source)
        rel = str(probe.relative_to(dcv.REPO_ROOT))
        found = dcv.explain_shrink({f"{rel}::f": known}, [str(dcv.REPO_ROOT / "scripts")])
        return [(u.lineno, u.reason) for u in found]


class RelocatedPredicateTest(unittest.TestCase):
    """`explain_shrink(..., base_root=...)` must see a predicate that MOVED, not only one pragma'd in place (#1858).

    Each case is a base checkout plus a head checkout in temp dirs, with `REPO_ROOT` pointed at
    the head -- the gate compares a base baseline and base tree against the head tree.
    """

    BAD = "WHERE creation > DATE_SUB(NOW(), INTERVAL 1 HOUR)"
    OTHER = "AND modified < DATE_SUB(NOW(), INTERVAL 1 DAY)"
    GOOD = "WHERE creation > %(since)s"

    def _src(self, *lines: str, fn: str = "f") -> str:
        # A line may end in a trailing pragma, placed AFTER the closing quote as in real code.
        body = "".join(
            f"    q{i} = '{line.partition('#')[0].rstrip()}'{('  #' + line.partition('#')[2]) if '#' in line else ''}\n"
            for i, line in enumerate(lines)
        )
        return f"def {fn}():\n{body}"

    def _explain(self, base: dict, head: dict, baseline: dict):
        with tempfile.TemporaryDirectory() as b, tempfile.TemporaryDirectory() as h:
            for root, files in ((Path(b), base), (Path(h), head)):
                for rel, src in files.items():
                    f = root / rel
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_text(src)
            with mock.patch.object(dcv, "REPO_ROOT", Path(h)):
                found = dcv.explain_shrink(
                    baseline, [str(Path(h) / "verenigingen"), str(Path(h) / "scripts")], base_root=Path(b)
                )
        return [(u.key, u.reason) for u in found]

    # -- the gaps: each exits 0 on develop's head-only check -----------------------------------

    def test_file_moved_under_tests_is_reported(self):
        src = self._src(self.BAD)
        got = self._explain(
            {"verenigingen/mod.py": src},
            {"verenigingen/tests/test_mod.py": src},
            {"verenigingen/mod.py::f": 1},
        )
        self.assertEqual(got, [("verenigingen/mod.py::f", "relocated")])

    def test_file_renamed_to_test_prefix_is_reported(self):
        src = self._src(self.BAD)
        got = self._explain(
            {"verenigingen/mod.py": src}, {"verenigingen/test_mod.py": src}, {"verenigingen/mod.py::f": 1}
        )
        self.assertEqual(got, [("verenigingen/mod.py::f", "relocated")])

    def test_file_moved_out_of_scan_roots_is_reported(self):
        src = self._src(self.BAD)
        got = self._explain({"verenigingen/mod.py": src}, {"docs/mod.py": src}, {"verenigingen/mod.py::f": 1})
        self.assertEqual(got, [("verenigingen/mod.py::f", "relocated")])

    def test_file_moved_into_archived_is_reported(self):
        src = self._src(self.BAD)
        got = self._explain(
            {"verenigingen/mod.py": src}, {"verenigingen/archived/mod.py": src}, {"verenigingen/mod.py::f": 1}
        )
        self.assertEqual(got, [("verenigingen/mod.py::f", "relocated")])

    def test_renamed_function_then_pragmad_is_reported(self):
        got = self._explain(
            {"verenigingen/mod.py": self._src(self.BAD)},
            {"verenigingen/mod.py": self._src(self.BAD + "  # db-clock-window-ok: false-positive", fn="g")},
            {"verenigingen/mod.py::f": 1},
        )
        self.assertEqual(got, [("verenigingen/mod.py::f", "relocated")])

    def test_pragma_on_one_site_plus_a_new_plain_site_is_reported(self):
        """The function's count never dropped (2 -> 2), but a baselined line is now hidden."""
        got = self._explain(
            {"verenigingen/mod.py": self._src(self.BAD, self.OTHER)},
            {
                "verenigingen/mod.py": self._src(
                    self.BAD + "  # db-clock-window-ok: false-positive",
                    self.OTHER,
                    "AND creation > NOW()",
                )
            },
            {"verenigingen/mod.py::f": 2},
        )
        self.assertEqual(got, [("verenigingen/mod.py::f", "relocated")])

    # -- the controls: none of these may be reported --------------------------------------------

    def test_a_genuine_fix_is_not_reported(self):
        got = self._explain(
            {"verenigingen/mod.py": self._src(self.BAD)},
            {"verenigingen/mod.py": self._src(self.GOOD)},
            {"verenigingen/mod.py::f": 1},
        )
        self.assertEqual(got, [])

    def test_a_genuine_file_deletion_is_not_reported(self):
        got = self._explain({"verenigingen/mod.py": self._src(self.BAD)}, {}, {"verenigingen/mod.py::f": 1})
        self.assertEqual(got, [])

    def test_a_move_inside_scan_roots_is_not_reported_the_site_is_still_counted(self):
        src = self._src(self.BAD)
        got = self._explain(
            {"verenigingen/mod.py": src}, {"verenigingen/sub/moved.py": src}, {"verenigingen/mod.py::f": 1}
        )
        self.assertEqual(got, [])

    def test_a_function_rename_that_stays_counted_is_not_reported(self):
        got = self._explain(
            {"verenigingen/mod.py": self._src(self.BAD)},
            {"verenigingen/mod.py": self._src(self.BAD, fn="g")},
            {"verenigingen/mod.py::f": 1},
        )
        self.assertEqual(got, [])

    def test_a_fix_beside_an_identical_line_that_was_already_uncounted_is_not_reported(self):
        """The same text sits in a test file in BOTH trees: it did not newly appear, so it hides nothing."""
        probe = self._src(self.BAD, fn="probe")
        got = self._explain(
            {"verenigingen/mod.py": self._src(self.BAD), "verenigingen/tests/test_probe.py": probe},
            # The probe file CHANGES (an unrelated function is added), so it is re-scanned in both trees.
            {"verenigingen/mod.py": self._src(self.GOOD), "verenigingen/tests/test_probe.py": probe + "\ndef extra():\n    return 1\n"},
            {"verenigingen/mod.py::f": 1},
        )
        self.assertEqual(got, [])

    def test_without_a_base_tree_a_moved_predicate_is_still_invisible(self):
        """Pins the documented limit: the head tree alone cannot tell a move from a deletion."""
        with tempfile.TemporaryDirectory() as h:
            f = Path(h) / "verenigingen" / "tests" / "test_mod.py"
            f.parent.mkdir(parents=True)
            f.write_text(self._src(self.BAD))
            with mock.patch.object(dcv, "REPO_ROOT", Path(h)):
                found = dcv.explain_shrink({"verenigingen/mod.py::f": 1}, [str(Path(h) / "verenigingen")])
        self.assertEqual(found, [])

    def test_counted_by_path_agrees_with_counts(self):
        """`_db_clock_counted_by_path` is a copy of `_counts`' path rules; they must not drift."""
        src = self._src(self.BAD)
        rels = [
            "verenigingen/a.py",
            "verenigingen/tests/test_a.py",
            "verenigingen/sub/tests/helper.py",
            "verenigingen/test_b.py",
            "verenigingen/archived/c.py",
            "scripts/d.py",
            "scripts/db_clock_date_window_validator.py",
            "docs/e.py",
        ]
        with tempfile.TemporaryDirectory() as h, mock.patch.object(dcv, "REPO_ROOT", Path(h)):
            for rel in rels:
                f = Path(h) / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(src)
            counts, _ = dcv._counts([str(Path(h) / "verenigingen"), str(Path(h) / "scripts")])
            for rel in rels:
                self.assertEqual(dcv._db_clock_counted_by_path(rel), f"{rel}::f" in counts, rel)

    def test_the_cli_exits_nonzero_for_a_moved_predicate(self):
        src = self._src(self.BAD)
        with tempfile.TemporaryDirectory() as b, tempfile.TemporaryDirectory() as h:
            (Path(b) / "verenigingen").mkdir()
            (Path(b) / "verenigingen" / "mod.py").write_text(src)
            (Path(h) / "verenigingen" / "tests").mkdir(parents=True)
            (Path(h) / "verenigingen" / "tests" / "test_mod.py").write_text(src)
            base_baseline = Path(b) / "baseline.txt"
            base_baseline.write_text("verenigingen/mod.py::f::1\n")
            with mock.patch.object(dcv, "REPO_ROOT", Path(h)):
                with mock.patch("builtins.print"):
                    rc = dcv.main(["x", "--check-shrink", str(base_baseline), "--base-tree", b])
        self.assertEqual(rc, 1)

    def test_the_relocated_report_says_how_a_fix_pr_gets_out(self):
        src = self._src(self.BAD)
        with tempfile.TemporaryDirectory() as b, tempfile.TemporaryDirectory() as h:
            (Path(b) / "verenigingen").mkdir()
            (Path(b) / "verenigingen" / "mod.py").write_text(src)
            (Path(h) / "verenigingen" / "tests").mkdir(parents=True)
            (Path(h) / "verenigingen" / "tests" / "test_mod.py").write_text(src)
            base_baseline = Path(b) / "baseline.txt"
            base_baseline.write_text("verenigingen/mod.py::f::1\n")
            out = io.StringIO()
            with mock.patch.object(dcv, "REPO_ROOT", Path(h)), contextlib.redirect_stdout(out):
                rc = dcv.main(["x", "--check-shrink", str(base_baseline), "--base-tree", b])
        self.assertEqual(rc, 1)
        self.assertIn("[relocated]", out.getvalue())
        self.assertIn("reword the", " ".join(out.getvalue().split()))

    def test_without_a_base_tree_the_success_line_does_not_claim_moves_were_checked(self):
        with tempfile.TemporaryDirectory() as b, tempfile.TemporaryDirectory() as h:
            (Path(h) / "verenigingen").mkdir()
            base_baseline = Path(b) / "baseline.txt"
            base_baseline.write_text("")
            out = io.StringIO()
            with mock.patch.object(dcv, "REPO_ROOT", Path(h)), contextlib.redirect_stdout(out):
                rc = dcv.main(["x", "--check-shrink", str(base_baseline)])
        self.assertEqual(rc, 0)
        self.assertNotIn("moved out of scan range", out.getvalue())
        self.assertIn("was NOT checked", " ".join(out.getvalue().split()))


class QueryBuilderDateWindowTest(unittest.TestCase):
    """#946: a frappe.qb / pypika date window is invisible to the line regex.

    The CONTROL is the verbatim shape from membership_analytics.py. Without it, a
    clean scan is equally consistent with "no qb windows exist" and "the pass sees
    none".
    """

    QB_HEAD = (
        "def seg():\n"
        "    from pypika import CustomFunction\n"
        "    DateDiff = CustomFunction('DATEDIFF', ['end_date', 'start_date'])\n"
        "    CurDate = CustomFunction('CURDATE', [])\n"
    )

    def test_the_known_membership_analytics_shape_is_flagged(self):
        findings = _flagged(
            self.QB_HEAD + "    q = frappe.qb.from_(M).select(Avg(DateDiff(CurDate(), M.member_since)))\n"
        )
        self.assertEqual([f[0] for f in findings], ["seg"])

    def test_functions_module_spellings_are_flagged(self):
        for expr in (
            "fn.DateDiff(fn.Now(), M.creation)",
            "M.creation > fn.Now()",
            "M.creation.lt(Now())",
            "M.creation >= Now() - Interval(hours=1)",
            "Year(CurrentDate()) == Year(M.creation)",
        ):
            with self.subTest(expr=expr):
                self.assertEqual(len(_flagged(f"def f():\n    q = {expr}\n")), 1)

    def test_import_aliases_and_keyword_custom_function_are_flagged(self):
        # Review nit on #946: an `as` alias or a `name=` keyword hid the clock call.
        for src in (
            "from frappe.query_builder.functions import CurDate as cd\n"
            "def f():\n    q = M.creation > cd()\n",
            "from frappe.query_builder.functions import Now as n, DateDiff as dd\n"
            "def f():\n    q = dd(n(), M.creation)\n",
            "def f():\n    X = CustomFunction(name='CURDATE', params=[])\n"
            "    q = M.creation >= X()\n",
        ):
            with self.subTest(src=src):
                self.assertEqual(len(_flagged(src)), 1)

    def test_python_side_date_math_is_not_flagged(self):
        for expr in (
            "frappe.qb.from_(M).where(M.creation > add_days(today(), -7))",
            "DateDiff(today(), M.member_since)",
            "M.creation > now_datetime()",
            "datetime.now() - timedelta(days=1)",
        ):
            with self.subTest(expr=expr):
                self.assertEqual(_flagged(f"def f():\n    q = {expr}\n"), [])

    def test_a_bare_write_side_now_is_not_a_window(self):
        self.assertEqual(_flagged("def f():\n    q = frappe.qb.update(M).set(M.modified, Now())\n"), [])

    def test_the_pragma_suppresses_a_qb_finding(self):
        src = "def f():\n    q = M.creation > Now()  # db-clock-window-ok: intentional\n"
        self.assertEqual(_flagged(src), [])

    def test_a_line_matched_by_both_passes_counts_once(self):
        src = "def f():\n    q = M.creation > Now() and frappe.db.sql('WHERE x > NOW()')\n"
        self.assertEqual(len(_flagged(src)), 1)


if __name__ == "__main__":
    unittest.main()
