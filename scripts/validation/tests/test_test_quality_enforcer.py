#!/usr/bin/env python3
"""Unit tests for scripts/validation/test_quality_enforcer.py.

Pure-Python (no bench/site needed): each case is a source snippet written to a temp
file and run through the enforcer. Run with:  python -m pytest this_file.py
or plain:  python scripts/validation/tests/test_test_quality_enforcer.py

The cases here are deliberately split into two halves:

* **detection** -- the enforcer still finds what it is supposed to find. These exist
  because the false-positive fixes below are the kind that quietly delete a rule
  rather than narrow it: 14 of the enforcer's 18 patterns REQUIRE a quote, so any
  "ignore matches inside strings" implementation silences most of the gate while
  every false-positive test still passes. A ratchet cannot notice -- a shrinking
  baseline is the celebrated direction.
* **keying** -- the baseline key is stable and correct. A key that rots (line
  numbers) or lies (wrong enclosing function) makes the ratchet report noise on
  untouched code, which is how a gate stops being run.
"""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

_MOD_PATH = Path(__file__).resolve().parents[1] / "test_quality_enforcer.py"
_spec = importlib.util.spec_from_file_location("test_quality_enforcer", _MOD_PATH)
tqe = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = tqe
_spec.loader.exec_module(tqe)


# Assembled rather than written out. This originally dodged
# `scripts/validation/archived/block_inappropriate_mocks.py`, which was wired live in
# .pre-commit-config.yaml and matched the pattern anywhere on a line, including inside
# a string. That hook was deleted in #793 (it detected 1 of 225 prohibited-target
# mocks app-wide), so the dodge is no longer required -- kept because the enforcer's
# own containment logic is what these tests exercise, and the snippets handed to it
# are byte-identical either way.
_PATCH_DB = 'patch("frappe.db.get_value")'


def _findings(src: str, name: str = "test_snippet.py"):
    """Return the enforcer's structured findings for a snippet."""
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / name
        p.write_text(src)
        enforcer = tqe.TestQualityEnforcer()
        enforcer.validate_file(str(p))
        return list(enforcer.findings)


def _kinds(src: str, name: str = "test_snippet.py"):
    return sorted(f.kind for f in _findings(src, name))


def _qualnames(src: str, name: str = "test_snippet.py"):
    return sorted(f.qualname for f in _findings(src, name))


# --------------------------------------------------------------------------
# Detection must survive the false-positive fixes
# --------------------------------------------------------------------------


class DetectionSurvivesTest(unittest.TestCase):
    def test_set_user_administrator_is_still_detected(self):
        """The single most important control in this file.

        This pattern REQUIRES the quotes:
            r"frappe\\.set_user\\s*\\(\\s*['\\\"]Administrator['\\\"]"
        so it only ever matches text that ``tokenize`` sees inside a STRING token.
        A string-blanking false-positive fix silences it -- along with all 9
        database_mock_targets and all 3 never_mock_targets -- and every other test in
        this file still passes.
        """
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        frappe.set_user('Administrator')\n"
        )
        self.assertEqual(["PERMISSION BYPASS"], _kinds(src))

    def test_database_mock_is_still_detected(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            f"        with {_PATCH_DB}:\n"
            "            pass\n"
        )
        self.assertIn("DATABASE MOCK", _kinds(src))

    def test_bypass_on_a_line_that_also_carries_a_comment_is_detected(self):
        """A trailing comment must not launder the line."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        doc.insert(ignore_permissions=True)  # arrangement: foreign donor\n"
        )
        self.assertEqual(["PERMISSION BYPASS"], _kinds(src))

    def test_bypass_on_a_line_that_also_carries_a_string_is_detected(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            '        doc.insert(ignore_permissions=True, comment="why")\n'
        )
        self.assertEqual(["PERMISSION BYPASS"], _kinds(src))


# --------------------------------------------------------------------------
# False positives
# --------------------------------------------------------------------------


class FalsePositiveTest(unittest.TestCase):
    def test_a_whole_line_comment_is_not_a_finding(self):
        """Two of the four checks skipped only docstrings, not comments."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            f"        # This replaces multiple @{_PATCH_DB} with real queries\n"
            "        pass\n"
        )
        self.assertEqual([], _kinds(src))

    def test_a_single_line_string_literal_is_not_a_finding(self):
        """``_docstring_line_numbers`` only ever tracked triple-quoted blocks."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            '        banned = ["NO ignore_permissions=True"]\n'
        )
        self.assertEqual([], _kinds(src))

    def test_a_docstring_is_not_a_finding(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            '        """Do not write doc.insert(ignore_permissions=True) here."""\n'
        )
        self.assertEqual([], _kinds(src))


# --------------------------------------------------------------------------
# Duplicates
# --------------------------------------------------------------------------


class DuplicateTest(unittest.TestCase):
    def test_one_site_matched_by_subset_patterns_is_reported_once(self):
        """``.insert(ignore_permissions=True)`` matched 2 of 4 overlapping regexes.

        ``ignore_permissions\\s*=\\s*True`` is a strict superset of the
        ``.insert``/``.save``/``.delete`` variants, and the match loop had no
        ``break``.
        """
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        doc.insert(ignore_permissions=True)\n"
        )
        self.assertEqual(1, len(_findings(src)))

    def test_a_line_matched_by_two_different_checks_is_reported_twice(self):
        """Collapsing per line would silently drop one of two real findings.

        A Tier 3 file mocking a `validate_*` target trips both the security-tier
        rule and the never-mock rule on the same line. This is not hypothetical:
        `verenigingen/tests/security/test_security_setup.py:651` is exactly this.
        The `break` that de-duplicates overlapping *permission* patterns must not
        be generalised into a per-line cap.

        The filename matters -- Tier 3 is what enables the security check.
        """
        src = (
            "class TestSecurity:\n"
            "    def test_it(self):\n"
            '        with patch("verenigingen.utils.validate_thing"):\n'
            "            pass\n"
        )
        self.assertEqual(
            ["BUSINESS LOGIC MOCK PROHIBITED", "MOCK"],
            _kinds(src, "test_permission_thing.py"),
        )


# --------------------------------------------------------------------------
# The baseline key
# --------------------------------------------------------------------------


class QualnameKeyTest(unittest.TestCase):
    def test_a_method_is_qualified_by_its_class(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        frappe.set_user('Administrator')\n"
        )
        self.assertEqual(["TestThing.test_it"], _qualnames(src))

    def test_a_finding_on_a_decorator_belongs_to_the_function_it_decorates(self):
        """The backward ``def`` scan attributed decorators to the PREVIOUS function.

        Mock findings land on decorator lines by construction, so this was
        systematic, not an edge case.
        """
        src = (
            "class TestThing:\n"
            "    def helper(self):\n"
            "        pass\n"
            "\n"
            f"    @{_PATCH_DB}\n"
            "    def test_it(self, m):\n"
            "        pass\n"
        )
        self.assertEqual(["TestThing.test_it"], _qualnames(src))

    def test_module_level_code_is_not_attributed_to_the_last_function(self):
        """Otherwise adding any function above it silently changes the key.

        That is precisely the key-rot that dropping line numbers was meant to
        avoid.
        """
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        pass\n"
            "\n"
            "if __name__ == '__main__':\n"
            "    frappe.set_user('Administrator')\n"
        )
        self.assertEqual(["<module>"], _qualnames(src))

    def test_a_nested_function_is_qualified_by_its_parent(self):
        """The bleed here manufactures a violation.

        ``_ensure_user`` is allowlisted; a nested ``_apply_role_profile`` is not, so
        a bypass written in the OUTER function was reported against the inner one.
        """
        src = (
            "class TestThing:\n"
            "    def _ensure_user(self):\n"
            "        def _apply_role_profile():\n"
            "            pass\n"
            "        frappe.set_user('Administrator')\n"
        )
        self.assertEqual([], _kinds(src))

    def test_an_async_function_is_keyed(self):
        src = (
            "class TestThing:\n"
            "    async def test_it(self):\n"
            "        frappe.set_user('Administrator')\n"
        )
        self.assertEqual(["TestThing.test_it"], _qualnames(src))


class PathKeyTest(unittest.TestCase):
    def test_the_key_path_is_repo_relative_however_the_file_was_passed(self):
        """``--update-baseline`` walked ``.`` and wrote ``./``-prefixed keys while
        pre-commit passed bare relative paths, so every key the hook computed was
        absent from the baseline."""
        repo_file = Path(tqe.REPO_ROOT) / "scripts" / "validation" / "test_quality_enforcer.py"
        self.assertEqual(
            "scripts/validation/test_quality_enforcer.py", tqe._rel(str(repo_file))
        )
        self.assertEqual(
            "scripts/validation/test_quality_enforcer.py",
            tqe._rel("./scripts/validation/test_quality_enforcer.py"),
        )


# --------------------------------------------------------------------------
# The ratchet itself
# --------------------------------------------------------------------------


class RatchetTest(unittest.TestCase):
    def test_a_violation_absent_from_the_baseline_fails(self):
        counts = {"a.py::T.test_it::PERMISSION BYPASS": 1}
        self.assertTrue(tqe.regressions(counts, {}))

    def test_a_violation_present_in_the_baseline_passes(self):
        key = "a.py::T.test_it::PERMISSION BYPASS"
        self.assertFalse(tqe.regressions({key: 1}, {key: 1}))

    def test_a_count_above_the_baseline_fails(self):
        key = "a.py::T.test_it::PERMISSION BYPASS"
        self.assertTrue(tqe.regressions({key: 2}, {key: 1}))

    def test_a_count_below_the_baseline_passes(self):
        """Fires upward only, so a partial pre-commit scan cannot produce a false
        'count decreased' verdict for files it never looked at."""
        key = "a.py::T.test_it::PERMISSION BYPASS"
        self.assertFalse(tqe.regressions({key: 1}, {key: 2}))

    def test_a_kind_swap_at_the_same_count_is_caught(self):
        """One mock removed and one bypass added leaves a kind-free count
        unchanged. The kind segment is what makes that visible."""
        base = {"a.py::T.test_it::DATABASE MOCK": 1}
        now = {"a.py::T.test_it::PERMISSION BYPASS": 1}
        self.assertTrue(tqe.regressions(now, base))


class ScanScopeTest(unittest.TestCase):
    def test_the_walk_prunes_worktrees_and_vendor_directories(self):
        """``--update-baseline`` walked '.' unpruned: 12,574 files against 1,398,
        the difference being agent worktrees under .claude/. A developer's
        regenerated baseline then differs from CI's, making the drift check
        unusable."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "verenigingen" / "tests").mkdir(parents=True)
            (root / "verenigingen" / "tests" / "test_real.py").write_text("x = 1\n")
            for pruned in (".claude", "node_modules", "__pycache__"):
                sub = root / pruned / "tests"
                sub.mkdir(parents=True)
                (sub / "test_copy.py").write_text("x = 1\n")

            found = sorted(Path(p).name for p in tqe.iter_test_files(str(root)))
            self.assertEqual(["test_real.py"], found)


class FactoryFileScopeTest(unittest.TestCase):
    """#798: `"_factory" in path.name` excluded any test module whose SUBJECT is a
    factory, not just fixture helpers -- e.g. `test_payment_entry_factory.py`,
    which is a real test module, was invisible to every check the enforcer runs.

    A `test_`-prefixed filename is a test module by this repo's own convention,
    whatever its subject; a helper is named without that prefix (or lives under a
    path already excluded above, e.g. `tests/fixtures/`). This is the positive
    control #798 asked for: a `test_*_factory*.py`-shaped name IS scanned, an
    `*_factory.py`-shaped helper name is NOT.
    """

    def test_a_test_prefixed_factory_module_is_scanned(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            f"        with {_PATCH_DB}:\n"
            "            pass\n"
        )
        self.assertIn(
            "DATABASE MOCK", _kinds(src, name="test_payment_entry_factory.py")
        )

    def test_a_helper_factory_module_is_still_skipped(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            f"        with {_PATCH_DB}:\n"
            "            pass\n"
        )
        self.assertEqual([], _kinds(src, name="enhanced_test_factory.py"))

    def test_a_factory_prefixed_helper_module_is_still_skipped(self):
        """`factory_*.py` never starts with `test_`, so it stays excluded."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            f"        with {_PATCH_DB}:\n"
            "            pass\n"
        )
        self.assertEqual([], _kinds(src, name="factory_helper.py"))


class DirectoryMarkerScopeTest(unittest.TestCase):
    """#801: `/tests/fixtures/` and `/tests/utils/` (and the other
    `helper_path_markers`) excluded anything under those paths outright, with no
    `test_`-prefix carve-out -- same shape as #798's `_factory` substring bug,
    just keyed on a directory instead of a substring.

    This is the positive control #801 asks for: a `test_`-prefixed module planted
    under a marker directory (`tests/utils/`, here) IS scanned and its violation IS
    flagged; a non-`test_`-prefixed helper alongside it is still skipped. Proven by
    breaking the fix (removing the `not path.name.startswith("test_")` guard) and
    watching `test_a_real_test_under_a_marker_directory_is_scanned` go red -- see
    the reproduction steps in the PR description.
    """

    def _write_and_scan(self, tmp_root: Path, rel_path: str, src: str):
        p = tmp_root / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src)
        enforcer = tqe.TestQualityEnforcer()
        enforcer.validate_file(str(p))
        return enforcer, p

    def test_a_real_test_under_a_marker_directory_is_scanned(self):
        """`verenigingen/tests/utils/test_something.py` is a real test module by
        this repo's own `test_`-prefix convention, even though it lives under a
        `helper_path_markers` directory -- it must be scanned, and a DB mock in it
        must be flagged."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            f"        with {_PATCH_DB}:\n"
            "            pass\n"
        )
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            enforcer, p = self._write_and_scan(
                root, "verenigingen/tests/utils/test_something.py", src
            )
            self.assertTrue(
                enforcer._is_test_file(str(p)),
                "a test_-prefixed module under tests/utils/ must not be excluded",
            )
            self.assertIn("DATABASE MOCK", [f.kind for f in enforcer.findings])

    def test_a_helper_under_a_marker_directory_is_still_skipped(self):
        """A non-`test_`-prefixed helper alongside it (`db_helpers.py`) is the
        shape these markers exist to skip, and must stay skipped."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            f"        with {_PATCH_DB}:\n"
            "            pass\n"
        )
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            enforcer, p = self._write_and_scan(
                root, "verenigingen/tests/utils/db_helpers.py", src
            )
            self.assertFalse(
                enforcer._is_test_file(str(p)),
                "a non-test_-prefixed helper under tests/utils/ must stay excluded",
            )
            self.assertEqual([], enforcer.findings)

    def test_a_real_test_under_fixtures_marker_is_also_scanned(self):
        """Same guard, the other marker directory named in #801."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            f"        with {_PATCH_DB}:\n"
            "            pass\n"
        )
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            enforcer, p = self._write_and_scan(
                root, "verenigingen/tests/fixtures/test_something.py", src
            )
            self.assertTrue(enforcer._is_test_file(str(p)))
            self.assertIn("DATABASE MOCK", [f.kind for f in enforcer.findings])


class WholeTreeTotalsTest(unittest.TestCase):
    """The control that makes 'detection broke' visible.

    Every other test in this file is satisfied by an enforcer that finds NOTHING.
    That is not a theoretical worry: the first version of this change proposed
    blanking string contents before matching, which would have silenced 58 of 120
    findings while leaving all the false-positive tests green -- and a ratchet
    cannot notice, because a shrinking baseline is the direction it celebrates.

    These numbers are expected to DROP as the debt is paid. Update them
    deliberately, in the same commit as the fix that moved them, and never upward
    except when the enforcer's own rules change.
    """

    @classmethod
    def setUpClass(cls):
        enforcer = tqe.TestQualityEnforcer()
        enforcer.validate_files(sorted(tqe.iter_test_files(str(tqe.REPO_ROOT))))
        cls.findings = enforcer.findings

    def test_the_permission_bypass_family_is_still_detected(self):
        """`set_user("Administrator")` and friends require the quotes, so they match
        inside a STRING token by construction. If a false-positive fix ever
        suppresses matches that merely touch a string, this is what goes to zero."""
        hits = [
            f
            for f in self.findings
            if "set_user" in f.message and "Administrator" in f.message
        ]
        self.assertGreater(len(hits), 25, "the set_user family stopped being detected")

    def test_every_kind_is_still_detected(self):
        kinds = {f.kind for f in self.findings}
        self.assertEqual(
            {
                "PERMISSION BYPASS",
                "DATABASE MOCK",
                "BUSINESS LOGIC MOCK PROHIBITED",
                "MOCK",
            },
            kinds,
            "a whole check stopped producing findings",
        )

    def test_the_totals_are_what_the_baseline_was_generated_from(self):
        # Moved UPWARD by #793, which this docstring sanctions only when the
        # enforcer's own rules change -- they did. Three changes lifted it:
        #
        #   * mock targets are now resolved from the AST, so a Black-wrapped
        #     decorator, an f-string target and `patch.object` are all visible;
        #     none had a working rule before (patch.object never had one at all).
        #   * the database-mock targets are SUFFIX-anchored (with a left-hand
        #     `(?:^|\.)` guard), so the idiomatic module-qualified form
        #     patch("<module>.frappe.db.sql") is caught, not only a bare
        #     patch("frappe.db.sql").
        #   * the per-line dedup between the old line regexes and the AST pass was
        #     dropping a second prohibited target on the same line; there is now a
        #     single detector, so that cannot happen.
        #
        # 118 -> 201 findings, 107 -> 184 keys. 77 keys added, 0 removed, and
        # exactly ONE pre-existing key's count rose:
        # test_anbi_donation_summary_report.py::TestANBIDonationSummaryReport
        # .test_agreement_type_determination::DATABASE MOCK, 1 -> 2, because that
        # method holds both an already-caught `frappe.get_doc` and a
        # newly-caught module-qualified `frappe.db.sql`. An earlier revision of
        # this comment claimed no count rose; that was wrong, and measuring the
        # baselines key-by-key rather than line-by-line is what showed it.
        #
        # None of this is new debt -- it is debt that was always there and could
        # not be measured.
        #
        # 201 -> 203 findings, 184 -> 186 keys (#798): the `_factory` substring
        # rule in `_is_test_file()` excluded any test module with `_factory` in
        # its name, not just fixture helpers. Un-excluding `test_*_factory*.py`
        # modules brings 7 previously-invisible real test files into scope; only
        # one of them, `test_payment_entry_factory.py`, was carrying a violation
        # -- 2 DATABASE MOCK findings (its own f-string mock targets, cited in
        # #798 as the concrete cost of the blind spot). The other 6 are clean.
        #
        # 203 -> 213 findings, 186 -> 194 keys (#801): same shape of bug, one
        # level up -- the `/tests/fixtures/` and `/tests/utils/` (and other)
        # `helper_path_markers` directory checks excluded anything under those
        # paths outright, with no `test_`-prefix carve-out. Un-excluding the 40
        # `test_`-prefixed modules that live under a marker directory (measured
        # against current develop; the issue's own count was ~38 and had already
        # grown by 2 by the time this landed) brings 8 new keys / 10 new findings
        # into scope, all in 3 files: `tests/utils/csv/test_base_csv_import.py`
        # (8 findings across 6 keys: 5 PERMISSION BYPASS, 3 DATABASE MOCK),
        # `tests/utils/test_api_classifier.py` (1 PERMISSION BYPASS) and
        # `tests/utils/test_email_mocking.py` (1 PERMISSION BYPASS, keyed to
        # `<module>`). The other 37 newly-scanned files are clean.
        #
        # 213 -> 229 findings, 194 -> 203 keys (#1542): `_patch_targets` only ever
        # saw a call to `unittest.mock.patch`/`patch.object`; a manual monkeypatch
        # (`frappe.get_all = spy`, restored with `frappe.get_all = original`) is an
        # ast.Assign, not a call, so the whole idiom was invisible to every rule
        # built on it. `_reassign_targets` closes this for attribute chains rooted
        # at the literal name `frappe` (matching the base every pattern list here
        # already keys on), applying the SAME database-mock / business-logic-mock
        # policy a `patch()` call would get. 9 keys added, 0 removed, 0 grown --
        # all 16 new findings are DATABASE MOCK, split across the setup line and
        # (where present) its `finally:`-block restore line, in 7 files:
        # `tests/doctype/test_procurios_membership_import_row_atomicity.py` (1),
        # `tests/donor/test_donor_security_core.py` (3 keys, 2 each -- setup +
        # restore of `frappe.db.get_value`), `tests/integration/
        # test_query_optimization_suite.py` (2, `frappe.db.sql`), `tests/member/
        # test_member_performance_optimization.py` (1, a deliberate
        # self-assignment `frappe.db.sql = frappe.db.sql` used to simulate a
        # polluted fixture state -- still a reassignment of a database-mock
        # target by the same rule a `patch()` call would be held to),
        # `tests/test_delete_audit_selftest.py` (2), `tests/test_harness.py` (2,
        # `frappe.get_doc` / `frappe.get_all`, no restore at all) and
        # `verenigingen_payments/mollie/tests/test_mollie_payment_orchestrator_sweep.py`
        # (2). None of this is new debt -- it is debt that was always there and
        # could not be measured; each site was read and confirmed to be a genuine
        # `frappe.*` reassignment, not a false positive.
        #
        # 229 -> 221 findings, 203 -> 199 keys (#1542 review, maintainer ruling
        # "BASELINE 5, FIX 4"): of the 9 keys #1542 newly exposed, 4 were FIXED in
        # the same PR rather than baselined -- rewritten onto real fixtures/rows
        # instead of a mock, per this repo's own "Database mocks BLOCKED -- use
        # real operations" policy, with a red/green mutation proving each rewrite
        # still catches the defect it claims to:
        #   * `tests/donor/test_donor_security_core.py`'s 3 keys
        #     (test_sql_injection_prevention_core, test_escape_function_validation,
        #     test_address_permission_sql_injection) now create a REAL Member via
        #     the Enhanced Test Factory, `frappe.rename_doc()`'d onto the injection
        #     payload (Member's docname is unrestricted beyond `<`/`>`), linked to a
        #     real User holding the Verenigingen Member role -- no
        #     frappe.db.get_value/frappe.get_roles fake at all. Reverting
        #     `frappe.db.escape()` to a raw f-string in permissions.py reddens all
        #     3 (mutation-tested); the address test's original loose
        #     "contains an escaped-looking quote" assertion did NOT redden under
        #     that mutation (the payload's own leading quote made the naive,
        #     unescaped `''` coincidentally look like a correctly-doubled escape),
        #     so it was tightened to assert the exact escaped token and assert the
        #     naive token's absence.
        #   * `verenigingen_payments/mollie/tests/test_mollie_payment_orchestrator_sweep.py`
        #     ::TestProcessOrphanedPaymentCustomerLinked (moved onto
        #     EnhancedTestCase) now uses a fresh, real `payment_id` that genuinely
        #     has no matching Bank Transaction row, instead of faking
        #     frappe.db.get_value to return None -- plus a decoy real Bank
        #     Transaction under a different reference_number, so the test also
        #     proves the idempotency lookup is a FILTERED query. Dropping that
        #     filter in mollie_payment_orchestrator.py (mutation) makes the decoy
        #     get matched and reddens the test.
        # The other 5 keys are baselined as pre-existing debt this PR's detection
        # fix newly measures but did not create -- see the baseline file's own
        # header on why a detection-rule change is the one legitimate reason it
        # grows.
        #
        # 221 -> 332 findings, 199 -> 265 keys (#1558): `_check_all_mocks_blocked`
        # (Tier 3 / security tests -- policy "ALL mocks blocked") is a SEPARATE,
        # text/`patch(`-window-based mechanism that never called
        # `_matching_ast_targets`, so it stayed blind to a manual
        # `frappe.db.get_value = mock` reassignment even after #1542 closed the
        # same gap for the database/business-workflow/never-mock checks. It now
        # also walks `_reassign_targets(content)`, applying the SAME
        # infrastructure-allowlist-plus-justification policy to a reassignment
        # target by wrapping it exactly as those patterns already expect to see
        # one (``patch("<target>")``), rather than maintaining a second copy of
        # the allowlist.
        #
        # 67 keys moved (66 brand new + 1 pre-existing key whose count grew: see
        # below), 0 removed, 111 new findings, across 17 Tier-3 files -- NONE
        # baselined or fixed by this change; each is debt that was always there
        # and could not be measured. Per file (keys / new findings):
        # tests/backend/security/test_security_comprehensive.py (1/2),
        # tests/backend/security/test_sepa_security_validation.py (2/4, one key
        # of which already had a baseline patch()-based MOCK finding and grew),
        # tests/chapter/test_chapter_board_permissions_comprehensive.py (2/3),
        # tests/donor/test_donor_permissions_security.py (3/8 -- the file named
        # in the issue: `frappe.db.get_value`/`frappe.db.exists` reassigned with
        # no `# Mock justified:` comment, install AND restore each counted, same
        # as #1542's own precedent for the database-mock checks),
        # tests/member/test_approval_progress_permission_check.py (1/2),
        # tests/security/test_admin_tools_security.py (3/3),
        # tests/security/test_api_security_framework.py (9/25 -- the largest
        # single file, mostly `frappe.local.request = MagicMock()` /
        # `frappe.flags.in_*` toggles simulating execution context),
        # tests/security/test_api_security_framework_coverage.py (4/4),
        # tests/security/test_auth_hooks_critical_security.py (2/3),
        # tests/security/test_auth_hooks_security.py (3/3),
        # tests/security/test_authorization_coverage.py (4/5),
        # tests/security/test_client_ip_coverage.py (4/4),
        # tests/security/test_cor_rate_limiting.py (7/14),
        # tests/security/test_csrf_ratelimit_cache_coverage.py (5/7),
        # tests/security/test_integrated_security_payment_system.py (1/1),
        # tests/security/test_security_modules.py (1/1),
        # tests/security/test_security_setup.py (14/20 -- the most keys in one
        # file, mostly `frappe.session.user = ...` in setUp/tearDown), and
        # verenigingen_payments/ing_checkout/tests/test_webhook_security.py (1/2).
        #
        # Each was spot-read, not merely counted: every sampled site is a genuine
        # `frappe.*` reassignment (`frappe.session.user = "..."`,
        # `frappe.local.request = MagicMock()`, `frappe.flags.in_test = False`,
        # `frappe.db.get_value = lambda ...`), matching the SAME policy a
        # `patch(...)` call at that target would already be held to in this
        # file -- this is a visibility fix, not a stricter rule. Reported to the
        # coordinator for a maintainer ruling (as #1542's 9 keys were: "BASELINE
        # 5, FIX 4").
        #
        # 332 -> 227 findings, 265 -> 201 keys (#1558 round 2, maintainer ruling
        # "land it with NO baseline growth"). Of the 67 keys / 111 findings the
        # detection fix surfaced, 65 keys / 105 findings were resolved without
        # baselining anything:
        #   * 4 keys / 17 findings (donor `frappe.db.get_value`/`frappe.db.exists`
        #     x2 methods, `frappe.whitelisted` x2 files) were genuine mocks,
        #     rewritten onto real fixtures -- `create_member_named()` (extracted
        #     to `verenigingen/tests/utils/donor_security_fixtures.py`, shared
        #     with `test_donor_security_core.py`, #1542's own precedent) creates
        #     a real Member/User pair instead of faking the lookup; the two
        #     `frappe.whitelisted` sites were dead reassignments (the adapter's
        #     `is_inner_whitelisted()` already returns True via
        #     `__func_is_whitelisted__` alone, confirmed by running both tests
        #     with the reassignment deleted -- unchanged, still green).
        #   * `frappe.session.user = X` (19 findings, 4 files) became
        #     `frappe.set_user(X)` -- the bare form skips `set_user`'s resets of
        #     `role_permissions`/`user_perms`/`local.cache`/`session.data`. No
        #     swap reddened a test (one file's 2 pre-existing failures were
        #     independently reproduced on the UNCHANGED file too -- environment
        #     noise, not this change).
        #   * `frappe.flags.`/`frappe.conf.` joined `infrastructure_for_security`
        #     (see `_check_all_mocks_blocked`) and the remaining `frappe.local.*`/
        #     `frappe.request`/`frappe.flags.*`/`frappe.conf.*` sites (the other
        #     ~65 findings) got a real `# Mock justified: <reason>` naming what
        #     each one drives (an execution-context flag, a simulated HTTP
        #     request, a config toggle) -- the same exemption a `patch(...)` call
        #     at that target already had.
        #
        # The remaining 2 keys / 6 findings got a second maintainer ruling
        # (round 2 review): annotate both rather than baseline or force a
        # rewrite that would fake the thing under test.
        #   * `test_approval_progress_permission_check.py::..._measure_query_count`
        #     (2): wraps `frappe.db.__class__.sql` to capture the raw query LIST
        #     so two branches (unknown vs. foreign member id) can be diffed
        #     against each other. Frappe's OWN core `assertQueryCount`
        #     (frappe/tests/classes/integration_test_case.py) does the identical
        #     reassignment internally and only exposes a ceiling
        #     (`assertLessEqual`), not the query list, so it cannot do this
        #     comparison; `frappe.recorder`'s own `Recorder._patch_sql()` also
        #     monkeypatches `frappe.db.sql` for the same structural reason --
        #     there is no other interception point. `frappe.db.` is already on
        #     `infrastructure_for_security`, so a `# Mock justified:` comment
        #     naming this closes it cleanly.
        #   * `test_donor_permissions_security.py::
        #     TestDonorPermissionsEdgeCases.test_database_connection_failure_
        #     simulation` (4): annotated as fault injection (a real DB outage
        #     cannot be safely reproduced on this shared test connection).
        #     A first pass at tightening the assertion required the check to
        #     CATCH the DB error and return `False` -- wrong: a raised
        #     `frappe.DataError` refuses the request, which IS fail-closed;
        #     catching a DB error inside a permission hook merely to keep
        #     going is the anti-pattern this repo has already fixed at
        #     several other layers (a caught-and-continued DB error can leave
        #     an aborted transaction running). The corrected assertion states
        #     the real property: under the fault, the check must never return
        #     a truthy result: either it raises (any exception, including the
        #     raw `frappe.DataError`, is accepted) or it returns something
        #     falsy. Mutation-tested: wrapping the disabled-user check in
        #     `permissions.py` to swallow the DB error and `return True`
        #     turns this test red; reverting makes it green. #1598, filed
        #     against the earlier (wrong) premise, was corrected in place
        #     with this finding and left for the maintainer to close.
        #
        # 332 -> 221 findings, 265 -> 199 keys: every key the detection fix
        # surfaced is now accounted for -- fixed with a real fixture, or
        # annotated -- with test_quality_baseline.txt untouched throughout
        # (still 221/199, byte-identical `git diff`). Independent whole-branch
        # review then narrowed `frappe.flags.`/`frappe.conf.` from a bare
        # prefix to an enumerated alternation of exactly the names this PR's
        # own annotations used (a bare prefix would also have exempted
        # `frappe.flags.ignore_permissions = True` -- a real permission
        # bypass -- with nothing more than a comment); the count here is
        # unaffected since every annotated site used an enumerated name.
        # 221 -> 220 findings, 199 -> 198 keys (#2125): the deleted
        # test_existing_account_currency_mismatch_is_fixed took its BUSINESS LOGIC
        # MOCK finding with it (the method it tested, _fix_bank_account_currency,
        # was removed by the #2125 ruling). Baseline shrink committed with the code.
        # 220 -> 217 findings, 198 -> 196 keys (#2099): deleting the dead `tests/test_harness.py`
        # removed its 3 baselined findings (2 DATABASE MOCK + 1 BUSINESS LOGIC MOCK, 2 keys).
        # 217 -> 213 findings, 196 -> 194 keys (#2053): both `_enable_notifications` copies
        # (2 PERMISSION BYPASS findings each, 2 keys) were deleted with the move to
        # own_notification_keys. Baseline shrink committed with the code.
        # 213 -> 211 findings, 194 -> 192 keys (#2284): TestSecureDocumentOperationAuthorization's
        # two BUSINESS LOGIC MOCK findings went with its rewrite onto real users and roles.
        # 211 -> 255 findings, 192 -> 225 keys (#1493): `patch.object(frappe.db, "sql")`
        # resolved to "db.sql" (only the base's last segment was kept), so every
        # 3-segment `frappe.db.<m>` rule missed it. 75 findings surfaced; 31 sites
        # (fault injection and call-through spies) now carry a per-site
        # `# Mock justified: <reason>` marker, and 44 findings / 33 keys (return-value
        # fakes, whole-fake suites) were baselined. See the baseline file's header.
        # 255 -> 248 findings, 225 -> 219 keys (#2787): deleting the dead test_volunteer_journey.py
        # removed its 6 PERMISSION BYPASS keys (7 findings). Totals re-derived from
        # `test_quality_enforcer.py --update-baseline` output after merging develop (#1493).
        # 248 -> 247 findings, 219 -> 218 keys (#1080): deleting the manual script
        # scripts/validation/features/test_member_portal_fix.py removed its one
        # PERMISSION BYPASS key (1 finding); its baseline line went with it.
        # 247 -> 246 findings, 218 -> 217 keys (#3883, PR #4336): removing the dead
        # `frappe.init/connect("dev.veganisme.net")` __main__ block from
        # test_per_type_minimum_period.py removed its one `<module>` PERMISSION BYPASS
        # key (1 finding); its baseline line went with it.
        # 246 -> 243 findings, 217 -> 215 keys (#4232): two fault-injection call-through
        # stubs (`_break_membership_tag_write`, 1; DeleteAuditControl.test_5, 2) moved from
        # `frappe.db.<m> = stub` to swap_db_attr/patch_db_attr, which this enforcer does not
        # see as a DATABASE MOCK. Both raise on one call and pass through otherwise (the
        # `# Mock justified:` class of #1493). Baseline shrink committed with the code.
        # The enforcer's blindness to those helpers was #4588: it now reads a call to
        # swap_db_attr/patch_db_attr (first arg a string literal) as `frappe.db.<arg>`. That
        # surfaced 6 findings / 5 keys (Procurios + DeleteAuditControl fault injections, 4 in
        # test_db_attr_restore_4232.py, whose subject is the helper itself); each carries a
        # per-site `# Mock justified:` marker, so the totals do NOT move (243 / 215).
        # 243 -> 242 findings, 215 -> 214 keys: test_dues_schedule_sync.py no longer sets
        # `schedule._ignore_permissions = True` (that attribute has no effect any more) and
        # enters `server_context(DUES_SCHEDULE_IGNORE_PERMISSIONS)` instead. The enforcer does
        # not read server_context as a bypass; the test still relaxes the same check.
        # 242 -> 239 findings, 214 -> 211 keys (dead-code removal of the unused debug/test
        # endpoints): the two DATABASE MOCK keys of TestRunTerminationDiagnostics (a whole
        # test class that only exercised run_termination_diagnostics) and the PERMISSION BYPASS
        # key of TestClassifierWhitelistedAPIs._strip_admin_roles went with the tests that
        # exercised the deleted functions. Their baseline lines went with them; none was added.
        self.assertEqual(239, len(self.findings), "finding count moved")
        self.assertEqual(211, len(tqe.counts_of(self.findings)), "key count moved")

    def test_findings_are_keyed_to_a_named_scope(self):
        """A key of '<module>' is legitimate but should stay rare; a flood of them
        means the AST scope map stopped resolving."""
        unnamed = [f for f in self.findings if f.qualname == "<module>"]
        self.assertLess(len(unnamed), 5)



# --------------------------------------------------------------------------
# #793: mock targets the LINE rules cannot see
# --------------------------------------------------------------------------


class StructuralMockDetectionTest(unittest.TestCase):
    """Every mock rule here is a line regex needing `patch(` and the quoted target
    on ONE line. Black wraps a long decorator onto two, and `patch.object` never
    carried a rule at all. Measured before the fix: 225 mocks in the app name a
    prohibited target, the line rules saw 167, and the deleted
    block_inappropriate_mocks.py -- the hook nominally responsible -- reported 1.
    """

    def test_a_wrapped_decorator_is_detected(self):
        src = (
            "from unittest.mock import patch\n"
            "@patch(\n"
            '    "frappe.db.get_value"\n'
            ")\n"
            "def test_x(m):\n"
            "    pass\n"
        )
        self.assertIn("DATABASE MOCK", _kinds(src))

    def test_a_module_qualified_target_is_detected(self):
        """The idiomatic form: patch where the name is looked up.

        The line patterns demand a quote immediately before `frappe`, so they only
        ever matched a bare patch("frappe.db.sql"). This shape was the one finding
        the deleted hook still reported, and anchoring the AST targets to the START
        of the string would have dropped it along with the hook.
        """
        src = (
            "from unittest.mock import patch\n"
            "@patch(\n"
            '    "verenigingen.some.module.frappe.db.sql"\n'
            ")\n"
            "def test_x(m):\n"
            "    pass\n"
        )
        self.assertIn("DATABASE MOCK", _kinds(src))

    def test_patch_object_is_detected(self):
        src = (
            "from unittest.mock import patch\n"
            "import frappe\n"
            "def test_x():\n"
            '    with patch.object(frappe, "new_doc"):\n'
            "        pass\n"
        )
        self.assertIn("DATABASE MOCK", _kinds(src))

    def test_patch_object_on_a_dotted_base_is_detected(self):
        """#1493: `patch.object(frappe.db, "exists")` resolved to "db.exists" (only the
        base's LAST segment was kept), so every 3-segment `frappe.db.<m>` rule missed it.
        Each spelling of the base below must produce a DATABASE MOCK finding.
        """
        for base_expr in ("frappe.db", "mod.frappe.db"):
            src = (
                "from unittest.mock import patch\n"
                "import frappe\n"
                "def test_x():\n"
                f'    with patch.object({base_expr}, "exists"):\n'
                "        pass\n"
            )
            self.assertIn("DATABASE MOCK", _kinds(src), base_expr)

    def test_patch_object_target_keeps_the_full_dotted_base(self):
        """Control for the above: the resolved target itself, not just the finding."""
        src = (
            "from unittest.mock import patch\n"
            "import frappe\n"
            "def test_x():\n"
            '    with patch.object(frappe.db, "exists"):\n'
            "        pass\n"
        )
        self.assertEqual([(4, "frappe.db.exists")], tqe._patch_targets(src))

    def test_patch_object_on_an_unrelated_dotted_base_is_not_detected(self):
        """Control: the longer target must not turn into a substring match."""
        src = (
            "from unittest.mock import patch\n"
            "import frappe\n"
            "def test_x():\n"
            '    with patch.object(frappe.dbx, "exists"):\n'
            "        pass\n"
        )
        self.assertNotIn("DATABASE MOCK", _kinds(src))

    # ---- #1493: per-site `# Mock justified:` marker for Tier 2 DATABASE MOCK ----

    _JUST_HEAD = (
        "from unittest.mock import patch\n"
        "import frappe\n"
        "def test_x():\n"
    )

    def _db_kinds(self, body: str):
        return _kinds(self._JUST_HEAD + body)

    def test_a_trailing_justification_suppresses_its_own_site(self):
        body = (
            '    with patch.object(frappe.db, "sql", side_effect=RuntimeError("x")):'
            "  # Mock justified: fault injection, a real outage cannot be staged\n"
            "        pass\n"
        )
        self.assertNotIn("DATABASE MOCK", self._db_kinds(body))

    def test_a_justification_on_the_line_directly_above_counts(self):
        body = (
            "    # Mock justified: fault injection, a real outage cannot be staged\n"
            '    with patch.object(frappe.db, "sql", side_effect=RuntimeError("x")):\n'
            "        pass\n"
        )
        self.assertNotIn("DATABASE MOCK", self._db_kinds(body))

    def test_a_justification_covers_only_its_own_site(self):
        body = (
            '    with patch.object(frappe.db, "sql"):  # Mock justified: spy, calls through\n'
            "        pass\n"
            '    with patch.object(frappe.db, "exists"):\n'
            "        pass\n"
        )
        findings = _findings(self._JUST_HEAD + body)
        self.assertEqual([("DATABASE MOCK", 6)], [(f.kind, f.lineno) for f in findings])

    def test_a_justification_above_cannot_be_borrowed_by_the_next_patch_line(self):
        """#1601 shape: the comment-only line justifies the line directly below it,
        not the patch line after that, and a TRAILING comment on a patch line does
        not reach down to the next line either."""
        body = (
            '    with patch.object(frappe.db, "sql"):  # Mock justified: spy\n'
            '        with patch.object(frappe.db, "exists"):\n'
            "            pass\n"
        )
        findings = _findings(self._JUST_HEAD + body)
        self.assertEqual([("DATABASE MOCK", 5)], [(f.kind, f.lineno) for f in findings])

    def test_one_marker_covers_only_one_db_patch_on_its_line(self):
        """Chosen: the EXTRA patch is reported (the marker is not refused), so a
        return-value fake cannot hide beside a fault-injection marker."""
        body = (
            "    # Mock justified: fault injection\n"
            '    with patch.object(frappe.db, "sql", side_effect=RuntimeError("x")), '
            'patch.object(frappe.db, "exists", return_value=True):\n'
            "        pass\n"
        )
        findings = _findings(self._JUST_HEAD + body)
        self.assertEqual([("DATABASE MOCK", 5)], [(f.kind, f.lineno) for f in findings])

    def test_a_decorator_with_the_marker_directly_above_is_honoured(self):
        src = (
            "from unittest.mock import patch\n"
            "import frappe\n"
            "# Mock justified: fault injection\n"
            '@patch.object(frappe.db, "sql", side_effect=RuntimeError("x"))\n'
            "def test_x(m):\n"
            "    pass\n"
        )
        self.assertNotIn("DATABASE MOCK", _kinds(src))

    def test_two_stacked_decorators_with_one_marker_report_the_second(self):
        src = (
            "from unittest.mock import patch\n"
            "import frappe\n"
            "# Mock justified: fault injection\n"
            '@patch.object(frappe.db, "sql", side_effect=RuntimeError("x"))\n'
            '@patch.object(frappe.db, "exists", return_value=True)\n'
            "def test_x(m, n):\n"
            "    pass\n"
        )
        findings = _findings(src)
        self.assertEqual([("DATABASE MOCK", 5)], [(f.kind, f.lineno) for f in findings])

    def test_a_multiline_patch_object_with_the_marker_above_its_first_line_is_honoured(self):
        body = (
            "    # Mock justified: fault injection\n"
            "    with patch.object(\n"
            '        frappe.db, "sql", side_effect=RuntimeError("x")\n'
            "    ):\n"
            "        pass\n"
        )
        self.assertNotIn("DATABASE MOCK", self._db_kinds(body))

    def test_a_marker_on_an_argument_line_is_not_honoured_and_reports_the_first_line(self):
        body = (
            "    with patch.object(\n"
            '        frappe.db, "sql", side_effect=RuntimeError("x")  # Mock justified: fault injection\n'
            "    ):\n"
            "        pass\n"
        )
        findings = _findings(self._JUST_HEAD + body)
        self.assertEqual([("DATABASE MOCK", 4)], [(f.kind, f.lineno) for f in findings])

    def test_a_justification_two_lines_away_does_not_count(self):
        body = (
            "    # Mock justified: fault injection\n"
            "    x = 1\n"
            '    with patch.object(frappe.db, "sql"):\n'
            "        pass\n"
        )
        self.assertIn("DATABASE MOCK", self._db_kinds(body))

    def test_an_empty_reason_is_refused(self):
        for comment in ("# Mock justified:", "# Mock justified:   "):
            body = (
                f'    with patch.object(frappe.db, "sql"):  {comment}\n'
                "        pass\n"
            )
            self.assertIn("DATABASE MOCK", self._db_kinds(body), comment)

    def test_marker_text_inside_a_string_does_not_count(self):
        body = (
            '    with patch.object(frappe.db, "sql", return_value="# Mock justified: x"):\n'
            "        pass\n"
        )
        self.assertIn("DATABASE MOCK", self._db_kinds(body))

    def test_an_unmarked_site_is_still_reported(self):
        body = '    with patch.object(frappe.db, "sql"):\n        pass\n'
        self.assertIn("DATABASE MOCK", self._db_kinds(body))

    def test_a_lookalike_name_is_not_detected(self):
        """Suffix anchoring must not degrade into a substring match.

        The first case passes on a trailing suffix alone and so proves little; the
        other two end exactly at the method boundary and are what the left-hand
        `(?:^|\\.)` guard exists for. Without it, any identifier merely ENDING in
        "frappe" matched -- `wrap_frappe.get_doc` and `notfrappe.db.count` both did.
        """
        for target in (
            "some_vendor.client.my_frappe.get_doc_helper",
            "foo.wrap_frappe.get_doc",
            "notfrappe.db.count",
        ):
            src = (
                "from unittest.mock import patch\n"
                "@patch(\n"
                '    "' + target + '"\n'
                ")\n"
                "def test_x(m):\n"
                "    pass\n"
            )
            with self.subTest(target=target):
                self.assertNotIn("DATABASE MOCK", _kinds(src))

    def test_two_prohibited_targets_on_one_line_are_both_reported(self):
        """The defect that made keeping two detectors untenable.

        The old line loop reported only the FIRST pattern matching a line and then
        suppressed the AST pass for that whole line, so this recorded one finding
        and silently dropped the other. Chaining several patches per `with` is a
        common idiom here.
        """
        src = (
            "from unittest.mock import patch\n"
            "def test_x():\n"
            '    with patch("frappe.get_doc") as a, patch("frappe.get_all") as b:\n'
            "        pass\n"
        )
        self.assertEqual(["DATABASE MOCK", "DATABASE MOCK"], _kinds(src))

    def test_an_fstring_target_is_detected(self):
        """Live blind spot before the fix: two files patch f-string targets.

        Only the literal segments are resolvable, so f"{MODULE}.frappe.get_doc"
        yields ".frappe.get_doc" -- which is why the rules must stay SUFFIX-anchored.
        """
        src = (
            "from unittest.mock import patch\n"
            'M = "some.module"\n'
            '@patch(f"{M}.frappe.get_doc")\n'
            "def test_x(m):\n"
            "    pass\n"
        )
        self.assertIn("DATABASE MOCK", _kinds(src))

    def test_an_fstring_ending_in_a_placeholder_is_not_detected(self):
        """The false positive the literal-segment approach would otherwise cause.

        Every rule here is suffix-anchored, so f"frappe.get_doc{suffix}" would
        resolve to exactly "frappe.get_doc" and be flagged -- while at runtime the
        target may be frappe.get_doc_helper. Refusing to resolve a placeholder-
        terminated f-string is a false negative; resolving it fails an innocent PR.
        """
        src = (
            "from unittest.mock import patch\n"
            'suffix = "_helper"\n'
            '@patch(f"frappe.get_doc{suffix}")\n'
            "def test_x(m):\n"
            "    pass\n"
        )
        self.assertEqual([], _kinds(src))

    def test_an_aliased_patch_import_is_detected(self):
        src = (
            "from unittest.mock import patch as p\n"
            "@p(\n"
            '    "frappe.db.sql"\n'
            ")\n"
            "def test_x(m):\n"
            "    pass\n"
        )
        self.assertIn("DATABASE MOCK", _kinds(src))

    def test_the_known_gaps_are_still_gaps(self):
        """Pins what is NOT detected, so the limitation is visible rather than assumed.

        A target built from a variable is not statically knowable; `patch.multiple`
        takes its attributes as kwargs and `patch.dict` patches a mapping, so
        neither is a target-and-attribute patch. If any of these ever starts being
        detected, this test should be deleted in the same commit -- it exists to
        stop the docstring's disclosure list drifting away from the behaviour.
        """
        variable_target = (
            "from unittest.mock import patch\n"
            'TARGET = "frappe.get_doc"\n'
            "@patch(TARGET)\n"
            "def test_x(m):\n"
            "    pass\n"
        )
        multiple = (
            "from unittest.mock import patch\n"
            "def test_x():\n"
            '    with patch.multiple("frappe", get_doc=1):\n'
            "        pass\n"
        )
        concatenated = (
            "from unittest.mock import patch\n"
            '@patch("frappe." + "get_doc")\n'
            "def test_x(m):\n"
            "    pass\n"
        )
        self.assertEqual([], _kinds(variable_target))
        self.assertEqual([], _kinds(multiple))
        self.assertEqual([], _kinds(concatenated))

    def test_an_external_service_mock_is_not_detected(self):
        src = (
            "from unittest.mock import patch\n"
            "@patch(\n"
            '    "frappe.sendmail"\n'
            ")\n"
            "def test_x(m):\n"
            "    pass\n"
        )
        self.assertEqual([], _kinds(src))

    def test_a_single_line_target_is_reported_once(self):
        """One mock, one finding.

        This used to guard a per-line dedup between two detectors. There is now a
        single detector, so double counting is impossible by construction -- kept
        because a future second mechanism would break exactly here.
        """
        src = (
            "from unittest.mock import patch\n"
            '@patch("frappe.db.get_value")\n'
            "def test_x(m):\n"
            "    pass\n"
        )
        self.assertEqual(["DATABASE MOCK"], _kinds(src))


# --------------------------------------------------------------------------
# #1576: seven further monkeypatch shapes `_reassign_targets` could not see
# --------------------------------------------------------------------------


def _reassign_snippet(stmt: str, header: str = "") -> str:
    return (
        header
        + "class TestThing:\n"
        + "    def test_it(self):\n"
        + f"        {stmt}\n"
    )


class ReassignEvasionShapesTest(unittest.TestCase):
    """Each shape installs a policed Tier-2 database target without `patch()` or a
    plain `frappe.x = y`. Every one must now be found (and, being a plain finding at
    its own line, can be justified per site by the `# Mock justified:` marker)."""

    def _assert_db_mock(self, stmt, header="", target=None):
        src = _reassign_snippet(stmt, header)
        self.assertIn("DATABASE MOCK", _kinds(src, "test_thing.py"), src)
        if target:
            self.assertIn(target, [t for _, t in tqe._reassign_targets(src)])

    def test_shape1_from_import_submodule_alias(self):
        self._assert_db_mock(
            "fdb.get_value = lambda *a, **k: None",
            "from frappe import db as fdb\n", "frappe.db.get_value")

    def test_shape1b_from_import_submodule_without_alias(self):
        self._assert_db_mock(
            "db.get_value = lambda *a, **k: None",
            "from frappe import db\n", "frappe.db.get_value")

    def test_shape2_whole_module_alias(self):
        self._assert_db_mock(
            "f.get_all = lambda *a, **k: []", "import frappe as f\n", "frappe.get_all")

    def test_shape3_setattr_on_module(self):
        self._assert_db_mock(
            'setattr(frappe, "get_all", lambda *a, **k: [])', "", "frappe.get_all")

    def test_shape4_setattr_on_submodule(self):
        self._assert_db_mock(
            'setattr(frappe.db, "get_value", lambda *a, **k: None)', "", "frappe.db.get_value")

    def test_shape5_annotated_assignment(self):
        self._assert_db_mock(
            "frappe.get_all: object = lambda *a, **k: []", "", "frappe.get_all")

    def test_shape6_tuple_targets(self):
        src = _reassign_snippet("frappe.get_all, frappe.db.sql = a, b")
        self.assertEqual(
            ["frappe.get_all", "frappe.db.sql"], [t for _, t in tqe._reassign_targets(src)])
        self.assertIn("DATABASE MOCK", _kinds(src, "test_thing.py"))

    def test_shape6b_list_and_starred_targets(self):
        src = _reassign_snippet("[frappe.get_all, *frappe.db.sql] = a, b")
        self.assertEqual(
            ["frappe.get_all", "frappe.db.sql"], [t for _, t in tqe._reassign_targets(src)])

    def test_shape7_pytest_monkeypatch_setattr(self):
        self._assert_db_mock(
            'monkeypatch.setattr(frappe, "get_all", lambda *a, **k: [])', "", "frappe.get_all")

    def test_shape7b_pytest_monkeypatch_dotted_string(self):
        self._assert_db_mock(
            'monkeypatch.setattr("frappe.db.get_value", lambda *a, **k: None)',
            "", "frappe.db.get_value")

    # ---- controls: a legitimate reassignment must not be flagged ----

    def _assert_clean(self, stmt, header="", resolves_nothing=True):
        src = _reassign_snippet(stmt, header)
        if resolves_nothing:
            self.assertEqual([], tqe._reassign_targets(src), src)
        self.assertEqual([], _kinds(src, "test_thing.py"), src)

    def test_control_alias_of_a_non_frappe_module(self):
        self._assert_clean("fdb.get_value = 1", "from other import db as fdb\n")
        self._assert_clean("f.get_all = 1", "import other as f\n")

    def test_control_unbound_alias_name_is_not_frappe(self):
        self._assert_clean("fdb.get_value = 1")

    def test_control_setattr_on_flags_local_and_self(self):
        # frappe-rooted, so resolved -- but not a policed target
        self._assert_clean('setattr(frappe.flags, "in_test", True)', resolves_nothing=False)
        self._assert_clean('setattr(frappe.local, "form_dict", {})', resolves_nothing=False)
        self._assert_clean('setattr(self, "get_all", [])')
        self._assert_clean('setattr(doc, "get_all", [])')

    def test_control_setattr_with_a_dynamic_attribute_name(self):
        self._assert_clean("setattr(frappe, name, value)")

    def test_control_monkeypatch_of_a_non_frappe_target(self):
        self._assert_clean('monkeypatch.setattr(some_module, "get_all", x)')
        self._assert_clean('monkeypatch.setattr("other.get_all", x)')
        self._assert_clean('monkeypatch.setattr(os, "environ", {})')

    def test_control_annotation_without_a_value_assigns_nothing(self):
        self._assert_clean("frappe.get_all: object")

    def test_control_annotated_and_tuple_non_frappe_and_unpoliced(self):
        self._assert_clean("self.get_all: object = []")
        self._assert_clean("self.a, local.get_all = 1, 2")
        self._assert_clean("frappe.flags.a, frappe.local.b = 1, 2", resolves_nothing=False)

    def test_control_a_receiver_merely_named_setattr_is_not_monkeypatch(self):
        # #2847: a `.setattr` on a receiver NOT named `monkeypatch` is only a
        # monkeypatch when it has the (frappe base, literal name, VALUE) shape.
        self._assert_clean('foo.setattr(some_module, "get_all", x)')
        self._assert_clean('foo.setattr(frappe, "get_all")')
        self._assert_clean('foo.setattr("frappe.get_all")')
        self._assert_clean('foo.setattr("other.get_all", x)')

    # ---- #2847: shapes #1576 still missed ----

    def test_shape8_monkeypatch_fixture_under_another_name(self):
        self._assert_db_mock('mp.setattr(frappe, "get_all", lambda *a, **k: [])',
                             "", "frappe.get_all")
        self._assert_db_mock('mp.setattr("frappe.db.sql", lambda *a, **k: [])',
                             "", "frappe.db.sql")
        self._assert_db_mock('mp.setattr(frappe.db, "sql", value=lambda *a, **k: [])',
                             "", "frappe.db.sql")

    def test_shape8b_pytest_monkeypatch_instance(self):
        self._assert_db_mock('pytest.MonkeyPatch().setattr(frappe, "get_all", x)',
                             "", "frappe.get_all")

    def test_shape9_augmented_assignment(self):
        self._assert_db_mock("frappe.get_all += x", "", "frappe.get_all")
        self._assert_db_mock("fdb.sql |= x", "from frappe import db as fdb\n", "frappe.db.sql")

    def test_shape10_with_as_attribute(self):
        self._assert_db_mock("with ctx() as frappe.db.sql:\n            pass",
                             "", "frappe.db.sql")
        self._assert_db_mock("with a() as x, b() as frappe.get_all:\n            pass",
                             "", "frappe.get_all")

    def test_shape10b_for_and_comprehension_target(self):
        self._assert_db_mock("for frappe.get_all in fakes:\n            pass",
                             "", "frappe.get_all")
        self._assert_db_mock("[0 for frappe.db.sql in fakes]", "", "frappe.db.sql")

    def test_shape11_namespace_subscript_write(self):
        self._assert_db_mock('frappe.__dict__["get_all"] = x', "", "frappe.get_all")
        self._assert_db_mock('vars(frappe.db)["sql"] = x', "", "frappe.db.sql")
        self._assert_db_mock('frappe.db.__dict__["sql"] += x', "", "frappe.db.sql")
        self._assert_db_mock('vars(fdb)["sql"] = x', "from frappe import db as fdb\n",
                             "frappe.db.sql")

    def test_shape11b_namespace_update_and_setdefault(self):
        self._assert_db_mock('vars(frappe).update({"get_all": x})', "", "frappe.get_all")
        self._assert_db_mock("vars(frappe.db).update(sql=x)", "", "frappe.db.sql")
        self._assert_db_mock('frappe.db.__dict__.update({"sql": x})', "", "frappe.db.sql")
        self._assert_db_mock('vars(frappe).setdefault("get_all", x)', "", "frappe.get_all")

    def test_control_2847_shapes_on_other_objects_and_unpoliced_targets(self):
        self._assert_clean("self.get_all += 1")
        self._assert_clean("with ctx() as self.sql:\n            pass")
        self._assert_clean("with ctx() as sql:\n            pass")
        self._assert_clean("for item in frappe.get_all('X'):\n            pass",
                           resolves_nothing=False)
        self._assert_clean('vars(self)["get_all"] = x')
        self._assert_clean('self.__dict__["get_all"] = x')
        self._assert_clean('vars(other).update({"get_all": x})')
        self._assert_clean('frappe.__dict__[key] = x')
        self._assert_clean('frappe.db.__dict__.pop("sql", None)', resolves_nothing=False)
        self._assert_clean('frappe.__dict__["flags"] = x', resolves_nothing=False)
        self._assert_clean("frappe.flags.count += 1", resolves_nothing=False)

    def test_control_setattr_with_no_positional_args_does_not_crash(self):
        # #2847 r2: `_is_dotted_string_target` read call.args[0] before the
        # `not call.args` guard, so these valid calls raised IndexError.
        self._assert_clean("foo.setattr()")
        self._assert_clean("foo.setattr(**kw)")
        self._assert_clean("mp.setattr(**kw)")
        self._assert_clean("setattr()")

    def test_known_false_negative_keyword_only_dotted_target(self):
        # KNOWN false negative (labelled, not endorsed): `target=` as a keyword is
        # not read, so this monkeypatch is NOT found. If it ever is, flip this.
        self._assert_clean('mp.setattr(target="frappe.x", value=1)')

    def test_shape10c_async_with_and_async_for_targets(self):
        for body in ("async with ctx() as frappe.db.sql:\n            pass",
                     "async for frappe.get_all in fakes:\n            pass"):
            src = ("class TestThing:\n    async def test_it(self):\n        "
                   + body + "\n")
            self.assertIn("DATABASE MOCK", _kinds(src, "test_thing.py"), src)
        src = ("class TestThing:\n    async def test_it(self):\n"
               "        async with ctx() as sql:\n            pass\n")
        self.assertEqual([], _kinds(src, "test_thing.py"), src)

    def test_shape11c_starred_namespace_target(self):
        self._assert_db_mock('*vars(frappe)["get_all"], = fakes', "", "frappe.get_all")

    def test_control_setdefault_with_a_non_literal_key(self):
        self._assert_clean("vars(frappe).setdefault(k, v)")

    def test_control_a_relative_import_is_not_the_frappe_module(self):
        self._assert_clean("db.get_value = 1", "from .frappe import db\n")

    def test_control_a_lookalike_package_name_is_not_frappe(self):
        self._assert_clean("fdb.get_value = 1", "from frappe_x import db as fdb\n")
        self._assert_clean("fx.get_all = 1", "import frappe_x as fx\n")
        self._assert_clean("fx.get_all = 1", "import frappe_x.sub as fx\n")

    def test_an_aliased_submodule_import_resolves_to_that_submodule(self):
        src = _reassign_snippet("u.get_all = x", "import frappe.utils as u\n")
        self.assertEqual(["frappe.utils.get_all"], [t for _, t in tqe._reassign_targets(src)])

    def test_an_alias_rebound_locally_is_still_flagged_by_design(self):
        """Deliberate over-approximation: aliasing is file-wide. Exempting a name
        rebound anywhere (`db = None`, a `db` argument) would let ONE such line opt
        every real `db.get_value = ...` in the file out of the guard, so a fake
        connection named like the alias costs a (justifiable) false positive instead."""
        for body in ("db = FakeConn()\n        db.get_value = 1", "db.get_value = 1"):
            src = _reassign_snippet(body, "from frappe import db\n")
            self.assertIn("frappe.db.get_value", [t for _, t in tqe._reassign_targets(src)])
        evaded = ("from frappe import db\n"
                  "class TestThing:\n"
                  "    def helper(self, db):\n"
                  "        pass\n"
                  "    def test_it(self):\n"
                  "        db.get_value = 1\n")
        self.assertIn("DATABASE MOCK", _kinds(evaded, "test_thing.py"))

    def test_control_a_tuple_of_plain_names_is_a_local_binding(self):
        self._assert_clean("get_all, sql = frappe.get_all, frappe.db.sql")

    def test_control_unit_tier_still_allows_database_reassignment(self):
        for stmt, header in (
            ("fdb.get_value = 1", "from frappe import db as fdb\n"),
            ('setattr(frappe, "get_all", x)', ""),
        ):
            src = _reassign_snippet(stmt, header)
            self.assertNotIn("DATABASE MOCK", _kinds(src, "test_thing_unit.py"))

    def test_a_business_logic_target_via_setattr_is_prohibited_in_any_tier(self):
        src = _reassign_snippet('setattr(frappe, "get_doc_process_hook", x)')
        self.assertIn("BUSINESS LOGIC MOCK PROHIBITED", _kinds(src, "test_thing_unit.py"))


# --------------------------------------------------------------------------
# #1542: manual monkeypatch reassignment (`module.attr = x`), not a patch() call
# --------------------------------------------------------------------------


class ManualMonkeypatchDetectionTest(unittest.TestCase):
    """`frappe.get_all = spy` is an ast.Assign, not a call to unittest.mock.patch,
    so it was structurally invisible to every rule built on `_patch_targets` --
    the database-mock and business-logic-mock bans included. `_reassign_targets`
    closes this for the same base `_patch_targets` already keys its own targets
    on (`frappe`), so the two mechanisms enforce one policy rather than two.
    """

    def test_a_manual_monkeypatch_of_a_database_target_is_detected(self):
        """The concrete shape from #1542: install a spy, restore it in `finally`."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        original_get_all = frappe.get_all\n"
            "        def spying_get_all(doctype, *a, **k):\n"
            "            return original_get_all(doctype, *a, **k)\n"
            "        frappe.get_all = spying_get_all\n"
            "        try:\n"
            "            pass\n"
            "        finally:\n"
            "            frappe.get_all = original_get_all\n"
        )
        self.assertIn("DATABASE MOCK", _kinds(src, "test_thing.py"))

    def test_a_manual_monkeypatch_of_frappe_db_is_detected(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        frappe.db.get_value = lambda *a, **k: None\n"
        )
        self.assertIn("DATABASE MOCK", _kinds(src, "test_thing.py"))

    def test_not_flagged_in_a_unit_test(self):
        """Tier 1 (unit) may mock the database, same as a `patch()` call would be."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        frappe.get_all = lambda *a, **k: []\n"
        )
        self.assertNotIn("DATABASE MOCK", _kinds(src, "test_thing_unit.py"))

    def test_a_business_logic_reassignment_is_prohibited_in_any_tier(self):
        """`never_mock_targets` (validate_/business_rule/process_) applies to
        reassignment exactly as it applies to a `patch()` call -- even in a unit
        test, where database mocks are otherwise allowed."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        frappe.get_doc_process_hook = lambda *a, **k: None\n"
        )
        self.assertIn(
            "BUSINESS LOGIC MOCK PROHIBITED", _kinds(src, "test_thing_unit.py")
        )

    def test_self_attribute_assignment_is_not_a_finding(self):
        """`self.x = y` is ordinary Python, not a monkeypatch of a module."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        self.get_all = []\n"
        )
        self.assertEqual([], _kinds(src, "test_thing.py"))

    def test_a_document_field_assignment_is_not_a_finding(self):
        """`doc.field = v` -- a local object, not the `frappe` module."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        doc.get_all = 'Active'\n"
        )
        self.assertEqual([], _kinds(src, "test_thing.py"))

    def test_a_local_objects_attribute_is_not_a_finding(self):
        """Any other local object's attribute -- restricting to the `frappe` root
        is what keeps this rule from degenerating into 'every attribute
        assignment', which would flood every test file with false positives."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        local_obj.get_all = 3\n"
            "        some_module.db.exists = 4\n"
        )
        self.assertEqual([], _kinds(src, "test_thing.py"))

    def test_an_attribute_chain_merely_ending_in_frappe_is_not_a_finding(self):
        """The one case that actually needs the ROOT check, not just the suffix
        anchor: `self.frappe.get_all = spy` ends in a substring that matches the
        (?:^|\\.)frappe\\.get_all$ pattern used elsewhere in this file, but its
        root is `self`, not the real `frappe` module -- a fixture that happens
        to store something under an attribute literally named `frappe` must not
        be flagged. Proven by a wrong-fix mutant in the PR's self-review: dropping
        the root check (matching the suffix pattern against ANY attribute chain)
        flags this line, which is exactly what this test exists to catch."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        self.frappe.get_all = lambda *a, **k: []\n"
        )
        self.assertEqual([], _kinds(src, "test_thing.py"))

    def test_a_plain_local_variable_rebind_is_not_a_finding(self):
        """Rebinding a locally-imported NAME (`get_all = fake`) is a Name target,
        not an Attribute -- out of scope here, same as `_patch_targets` never
        resolves a variable-built patch target (see test_the_known_gaps_are_still_gaps)."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        get_all = lambda *a, **k: []\n"
        )
        self.assertEqual([], _kinds(src, "test_thing.py"))

    def test_an_unrelated_frappe_attribute_is_not_a_finding(self):
        """`frappe.flags.foo = True` is a real, common, non-mock test idiom --
        rooting the check at `frappe` must not flood every such site."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        frappe.flags.in_test = True\n"
            "        frappe.local.form_dict = {}\n"
        )
        self.assertEqual([], _kinds(src, "test_thing.py"))


class DbAttrHelperDetectionTest(unittest.TestCase):
    """#4588: `swap_db_attr` / `patch_db_attr` / `patch_db_rollback`
    (verenigingen/tests/support/attr_patching.py) stub `frappe.db.<name>` without a
    `patch` call or an assignment, so they were a route around the DATABASE MOCK rule.
    """

    _IMPORT = "from verenigingen.tests.support.attr_patching import patch_db_attr, swap_db_attr, patch_db_rollback\n"

    def _db(self, body: str, head: str = None):
        return _findings((head or self._IMPORT) + "def test_x(self):\n" + body)

    def test_patch_db_attr_with_a_literal_name_is_a_database_mock(self):
        f = self._db('    with patch_db_attr("get_value", lambda *a, **k: 1):\n        pass\n')
        self.assertEqual([("DATABASE MOCK", 3)], [(x.kind, x.lineno) for x in f])
        self.assertIn("frappe.db.get_value", f[0].message)

    def test_swap_db_attr_is_a_database_mock(self):
        f = self._db('    self.addCleanup(swap_db_attr("set_value", lambda *a, **k: None))\n')
        self.assertEqual(["DATABASE MOCK"], [x.kind for x in f])

    def test_patch_db_rollback_is_judged_exactly_like_patch_object_on_rollback(self):
        """`frappe.db.rollback`/`commit`/`savepoint` are not in database_mock_targets, so
        `patch.object(frappe.db, "rollback")` is not a DATABASE MOCK today. The helpers
        must match that (parity, not a new policy), and must resolve patch_db_rollback's
        implicit name to "rollback" rather than skipping it."""
        helper = self._db("    with patch_db_rollback(lambda: None):\n        pass\n")
        via_patch = _findings(
            "from unittest.mock import patch\nimport frappe\ndef test_x(self):\n"
            '    with patch.object(frappe.db, "rollback", lambda: None):\n        pass\n'
        )
        self.assertEqual([], via_patch)
        self.assertEqual([], helper)
        self.assertEqual(
            [(3, "frappe.db.rollback")],
            tqe._db_attr_helper_targets(self._IMPORT + "def test_x(self):\n    patch_db_rollback(f)\n"),
        )

    def test_the_module_attribute_and_alias_forms_are_detected(self):
        for head, call in (
            ("from verenigingen.tests.support import attr_patching\n", "attr_patching.swap_db_attr"),
            ("from verenigingen.tests.support import attr_patching as ap\n", "ap.swap_db_attr"),
            (
                "from verenigingen.tests.support.attr_patching import swap_db_attr as stub\n",
                "stub",
            ),
        ):
            f = self._db(f'    {call}("get_value", None)\n' if "stub" not in call
                         else '    stub("get_value", None)\n', head)
            self.assertEqual(["DATABASE MOCK"], [x.kind for x in f], head)

    def test_a_justification_marker_suppresses_it(self):
        trailing = self._db(
            '    with patch_db_attr("get_value", boom):  # Mock justified: fault injection, calls through\n'
            "        pass\n"
        )
        above = self._db(
            "    # Mock justified: fault injection, calls through\n"
            '    with patch_db_attr("get_value", boom):\n'
            "        pass\n"
        )
        self.assertEqual([], trailing)
        self.assertEqual([], above)

    def test_one_marker_covers_one_site(self):
        f = self._db(
            '    with patch_db_attr("get_value", a), patch_db_attr("exists", b):  # Mock justified: x\n'
            "        pass\n"
        )
        self.assertEqual(["DATABASE MOCK"], [x.kind for x in f])

    def test_an_empty_marker_does_not_count(self):
        f = self._db('    with patch_db_attr("get_value", a):  # Mock justified:\n        pass\n')
        self.assertEqual(["DATABASE MOCK"], [x.kind for x in f])

    def test_a_non_literal_name_is_not_statically_knowable(self):
        """Known gap, pinned. The variable is literally NAMED `get_value` but holds a
        different string, so a mutant that resolved variables by name would flag it."""
        f = self._db('    get_value = "unrelated"\n    with patch_db_attr(get_value, a):\n        pass\n')
        self.assertEqual([], f)

    def test_the_keyword_forms_are_resolved(self):
        for call in (
            'swap_db_attr(name="get_value", replacement=a)',
            'swap_db_attr(replacement=a, name="get_value")',
            'swap_db_attr("get_value", replacement=a)',
        ):
            self.assertEqual(["DATABASE MOCK"], [x.kind for x in self._db(f"    {call}\n")], call)
        self.assertEqual([], self._db('    swap_db_attr(name=NAME, replacement=a)\n'))

    def test_the_unaliased_dotted_import_is_resolved(self):
        head = "import verenigingen.tests.support.attr_patching\n"
        f = self._db('    verenigingen.tests.support.attr_patching.swap_db_attr("get_value", a)\n', head)
        self.assertEqual(["DATABASE MOCK"], [x.kind for x in f])
        other = "import some.other.attr_patching_x\n"
        self.assertEqual([], self._db('    some.other.attr_patching_x.swap_db_attr("get_value", a)\n', other))

    def test_the_security_tier_sees_the_helpers_too(self):
        """Tier 3 has its own check (`_check_all_mocks_blocked`); `frappe.db.get_value = f`
        was flagged there but the helper form was not."""
        body = '    with patch_db_attr("get_value", a):\n        pass\n'
        src = self._IMPORT + "def test_x(self):\n" + body
        name = "test_thing_security.py"
        self.assertEqual(["MOCK"], [k for k in _kinds(src, name) if k == "MOCK"])
        marked = self._IMPORT + "def test_x(self):\n    # Mock justified: fault injection\n" + body
        self.assertEqual([], [k for k in _kinds(marked, name) if k == "MOCK"])

    def test_a_same_named_helper_from_another_module_is_not_reported(self):
        head = "from some.other.module import patch_db_attr\n"
        self.assertEqual([], self._db('    with patch_db_attr("get_value", a):\n        pass\n', head))
        local = "def swap_db_attr(name, v):\n    pass\n"
        self.assertEqual([], self._db('    swap_db_attr("get_value", a)\n', local))

    def test_a_non_db_helper_of_the_same_module_is_not_reported(self):
        head = "from verenigingen.tests.support.attr_patching import patch_module_attr\n"
        self.assertEqual([], self._db('    with patch_module_attr(m, "get_value", a):\n        pass\n', head))


class BusinessWorkflowMockTierTest(unittest.TestCase):
    """The rules absorbed from the deleted hook are Tier 2+ only.

    Putting them in never_mock_targets (all tiers) was measured to flag 9
    legitimate mocks across TWO unit tests -- 7 in
    test_suspension_member_mixin_unit.py and 2 in
    test_termination_reporting_boundaries.py -- a policy change disguised as a
    detection fix. The hook they came from skipped Tier 1 outright.
    """

    SRC = (
        "from unittest.mock import patch\n"
        "@patch(\n"
        '    "verenigingen.utils.termination_integration.suspend_member_safe"\n'
        ")\n"
        "def test_x(m):\n"
        "    pass\n"
    )

    def test_flagged_in_an_integration_test(self):
        self.assertIn("BUSINESS WORKFLOW MOCK", _kinds(self.SRC, "test_thing.py"))

    def test_not_flagged_in_a_unit_test(self):
        self.assertNotIn(
            "BUSINESS WORKFLOW MOCK", _kinds(self.SRC, "test_thing_unit.py")
        )


# --------------------------------------------------------------------------
# #1558: Tier 3's `_check_all_mocks_blocked` is a separate, text/`patch(`-
# window-based mechanism that never went through `_matching_ast_targets`, so
# #1542's `_reassign_targets()` fix -- which closed the manual-monkeypatch
# blind spot for the database/business-workflow/never-mock checks -- left this
# ONE Tier-3 mechanism still blind to a manual `frappe.db.get_value = mock`.
# --------------------------------------------------------------------------


class SecurityTierManualMonkeypatchTest(unittest.TestCase):
    """A Tier-3 (security) file must not be able to evade `_check_all_mocks_blocked`
    merely by writing a manual monkeypatch instead of a `patch(...)` call -- that
    was exactly #1542's gap, and this was the one check its fix did not reach.
    """

    def test_a_manual_reassignment_of_the_auth_boundary_is_blocked(self):
        """`frappe.db.get_value` is the exact boundary Tier 3 exists to protect
        (a permission_query closure calling it to check ownership). Measured live
        on `verenigingen/tests/donor/test_donor_permissions_security.py`, which
        does exactly this with no `patch(...)` in sight."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        original = frappe.db.get_value\n"
            "        frappe.db.get_value = lambda *a, **k: 'payload'\n"
            "        try:\n"
            "            pass\n"
            "        finally:\n"
            "            frappe.db.get_value = original\n"
        )
        # Both the install (line 4) and the restore (line 8) are independent
        # reassignments of the same target -- exactly how a `patch()` call's
        # install/restore would each be counted if written as two separate
        # statements. Not a double-count bug: see _reassign_targets's own tests.
        self.assertEqual(["MOCK", "MOCK"], _kinds(src, "test_thing_security.py"))

    def test_a_reassignment_no_patch_call_involved_is_still_blocked(self):
        """The exact shape #1558 reports: no `patch(` anywhere on the page, so
        the OLD text-scan (`mock_pattern` search for `patch\\s*\\(`) finds
        nothing at all -- confirming this is not merely a stricter version of
        the same scan, but a genuinely separate detection path."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        frappe.has_permission = lambda *a, **k: True\n"
        )
        self.assertEqual(["MOCK"], _kinds(src, "test_permission_thing.py"))

    def test_infrastructure_target_without_justification_is_still_blocked(self):
        """`frappe.local.request = ...` matches the SAME infrastructure
        allowlist a `patch("frappe.local.request")` call would -- but without a
        `# Mock justified:` comment it is blocked exactly as that call would be.
        Measured live: this is the majority shape across
        `verenigingen/tests/security/*.py` (e.g. `frappe.local.request =
        MagicMock()` in `test_api_security_framework.py`), with no
        justification comment anywhere near it."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        frappe.local.request = MagicMock()\n"
        )
        self.assertEqual(["MOCK"], _kinds(src, "test_thing_security.py"))

    def test_infrastructure_target_with_justification_is_allowed(self):
        """The same target, this time annotated -- mirrors how a justified
        `patch("frappe.local.request")` call is allowed."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        # Mock justified: simulate an inbound HTTP request\n"
            "        frappe.local.request = MagicMock()\n"
        )
        self.assertEqual([], _kinds(src, "test_thing_security.py"))

    def test_a_non_infrastructure_target_is_blocked_even_with_a_comment(self):
        """A comment cannot rescue a mock of the boundary itself -- only
        infrastructure/plumbing targets are eligible for the justification
        exemption at all, exactly as for a `patch(...)` call."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        # Mock justified: needed for the test\n"
            "        frappe.has_permission = lambda *a, **k: True\n"
        )
        self.assertEqual(["MOCK"], _kinds(src, "test_thing_security.py"))

    def test_self_attribute_assignment_is_not_a_finding(self):
        """`self.frappe.get_value = spy` chains end in a policed-looking suffix
        but root at `self`, not the real `frappe` module -- the same control
        `_reassign_targets` itself is already tested against, checked here for
        the Tier-3 composition specifically (a wrong-fix mutant that dropped
        the root check inside `_reassign_targets` would flag this)."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        self.frappe.db.get_value = lambda *a, **k: None\n"
        )
        self.assertEqual([], _kinds(src, "test_thing_security.py"))

    def test_not_flagged_by_this_mechanism_outside_tier_3(self):
        """`_check_all_mocks_blocked` only runs for Tier 3; an Integration-tier
        file gets the weaker Tier-2 policy (already covered by
        ManualMonkeypatchDetectionTest), not this one's blanket ban."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        frappe.has_permission = lambda *a, **k: True\n"
        )
        self.assertNotIn("MOCK", _kinds(src, "test_thing.py"))


class SecurityTierJustificationBindingTest(unittest.TestCase):
    """#1601: a Tier-3 justification comment counts only for the site it is
    attached to (trailing on it, or in the comment block directly above it),
    not for any unrelated mock that merely sits within 3 lines of it."""

    def test_a_comment_for_the_next_patch_cannot_exempt_an_earlier_reassignment(self):
        """The measured shape (test_admin_tools_security.py:393-396): an
        uncommented `frappe.session.user = ...` two lines above a patch that
        carries its own comment."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            '        frappe.session.user = "unauthorized@example.com"\n'
            "\n"
            "        # Mock justified: Infrastructure - not the boundary under test\n"
            "        with patch('frappe.get_roles', return_value=['Guest']):\n"
            "            pass\n"
        )
        findings = _findings(src, "test_thing_security.py")
        self.assertEqual([("MOCK", 3)], [(f.kind, f.lineno) for f in findings])

    def test_a_comment_for_a_patch_cannot_exempt_a_later_reassignment(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        with patch('frappe.get_roles', return_value=['Guest']):  # Mock justified: plumbing\n"
            "            pass\n"
            "        frappe.session.user = 'x@example.com'\n"
        )
        findings = _findings(src, "test_thing_security.py")
        self.assertEqual([("MOCK", 5)], [(f.kind, f.lineno) for f in findings])

    def test_a_comment_inside_a_string_is_not_a_justification(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            '        note = "# Mock justified: not a comment"\n'
            "        frappe.session.user = 'x@example.com'\n"
        )
        self.assertEqual(["MOCK"], _kinds(src, "test_thing_security.py"))

    def test_a_blank_line_between_comment_and_code_detaches_the_comment(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        # Mock justified: act as guest\n"
            "\n"
            "        frappe.session.user = 'x@example.com'\n"
        )
        self.assertEqual(["MOCK"], _kinds(src, "test_thing_security.py"))

    def test_a_marker_inside_a_docstring_does_not_count(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            '        """\n'
            "        # Mock justified: inside a docstring\n"
            '        """\n'
            "        frappe.session.user = 'x@example.com'\n"
        )
        self.assertEqual(["MOCK"], _kinds(src, "test_thing_security.py"))

    def test_a_marker_not_starting_the_comment_does_not_count(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        frappe.session.user = 'x@example.com'  # prose # Infrastructure\n"
        )
        self.assertEqual(["MOCK"], _kinds(src, "test_thing_security.py"))

    def test_a_tokenize_error_fails_closed(self):
        """Unterminated source: the marker above the patch was already tokenized
        before the error, and must still NOT exempt anything."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        # Mock justified: plumbing\n"
            "        with patch('frappe.get_roles', return_value=[]):\n"
            "            pass\n"
            '        x = """never closed\n'
        )
        self.assertEqual(["MOCK"], _kinds(src, "test_thing_security.py"))

    def test_a_marker_trailing_the_last_line_of_a_multiline_statement_is_flagged(self):
        """Pins the deliberately strict behaviour: only the site's own line counts."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        frappe.session.user = (\n"
            "            'x@example.com'\n"
            "        )  # Mock justified: act as guest\n"
        )
        self.assertEqual(["MOCK"], _kinds(src, "test_thing_security.py"))

    def test_control_trailing_comment_on_the_site_is_honoured(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        frappe.session.user = 'x@example.com'  # Mock justified: act as guest\n"
        )
        self.assertEqual([], _kinds(src, "test_thing_security.py"))

    def test_control_multi_line_comment_block_above_the_site_is_honoured(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        # Mock justified: act as guest so the\n"
            "        # permission path runs\n"
            "        with patch('frappe.get_roles', return_value=['Guest']):\n"
            "            pass\n"
        )
        self.assertEqual([], _kinds(src, "test_thing_security.py"))

    def test_control_external_service_and_infrastructure_markers_still_count(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        # External service: HTTP client\n"
            "        with patch('frappe.get_roles', return_value=[]):\n"
            "            pass\n"
            "        # Infrastructure: session plumbing\n"
            "        frappe.session.user = 'x@example.com'\n"
        )
        self.assertEqual([], _kinds(src, "test_thing_security.py"))


class SecurityTierFlagsAndConfAllowlistTest(unittest.TestCase):
    """#1558 (maintainer ruling): `frappe.flags.*`/`frappe.conf.*` join the
    infrastructure allowlist -- toggling `in_test`/`ignore_csrf`/etc. is Frappe
    runtime plumbing, not a fake of the boundary under test, but it is only
    ELIGIBLE for the justification exemption; an unjustified reassignment of
    either is still blocked, same as every other allowlisted entry.
    """

    def test_a_justified_flags_reassignment_is_allowed(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        # Mock justified: disable test-mode short-circuit so the\n"
            "        # notification path actually runs\n"
            "        frappe.flags.in_test = False\n"
        )
        self.assertEqual([], _kinds(src, "test_thing_security.py"))

    def test_an_unjustified_flags_reassignment_is_still_blocked(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        frappe.flags.in_test = False\n"
        )
        self.assertEqual(["MOCK"], _kinds(src, "test_thing_security.py"))

    def test_a_justified_conf_reassignment_is_allowed(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        # Mock justified: disable CSRF enforcement to isolate the\n"
            "        # code path under test from an unrelated boundary\n"
            "        frappe.conf.ignore_csrf = 1\n"
        )
        self.assertEqual([], _kinds(src, "test_thing_security.py"))

    def test_an_unjustified_conf_reassignment_is_still_blocked(self):
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        frappe.conf.ignore_csrf = 1\n"
        )
        self.assertEqual(["MOCK"], _kinds(src, "test_thing_security.py"))

    def test_a_bare_frappe_local_reassignment_is_eligible_too(self):
        """The widened `frappe\\.local(['"\\.])` group (previously dot-only,
        so it missed `frappe.local = saved` restoring the WHOLE thread-local
        object rather than one attribute) -- found live in
        test_security_setup.py::TestCSRFValidation.tearDown."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        # Mock justified: restore the whole thread-local context\n"
            "        # saved in setUp\n"
            "        frappe.local = saved_local\n"
        )
        self.assertEqual([], _kinds(src, "test_thing_security.py"))

    def test_flags_does_not_accidentally_allow_the_boundary_itself(self):
        """Control: widening the allowlist for `frappe.flags.*`/`frappe.conf.*`
        must not accidentally widen it for the actual boundary. A comment
        cannot rescue `frappe.has_permission` -- it is not on the allowlist at
        all, flags/conf or otherwise."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        # Mock justified: needed for the test\n"
            "        frappe.has_permission = lambda *a, **k: True\n"
        )
        self.assertEqual(["MOCK"], _kinds(src, "test_thing_security.py"))

    def test_flags_prefix_does_not_match_an_unrelated_attribute(self):
        """Control: the pattern requires the literal `frappe.flags.` chain, not
        a substring match -- an attribute merely CONTAINING 'flags' elsewhere
        must not be exempted by accident."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        frappe.my_flags_helper = lambda *a, **k: None\n"
        )
        self.assertEqual(["MOCK"], _kinds(src, "test_thing_security.py"))

    def test_a_justified_but_unenumerated_flag_is_still_blocked(self):
        """Round-2 review of #1558: a BARE `frappe\\.flags\\.` prefix would
        also exempt `frappe.flags.ignore_permissions = True` -- a real
        framework permission bypass (see
        frappe/email/doctype/email_group/email_group.py:132) -- with nothing
        more than a comment. `ignore_permissions` is not one of the flags
        this PR's own reassignments actually used, so it must stay blocked
        even with a justification comment attached."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        # Mock justified: needed for the test\n"
            "        frappe.flags.ignore_permissions = True\n"
        )
        # Also trips the separate ignore_permissions=True PERMISSION BYPASS
        # check -- irrelevant here; MOCK is what proves this specific
        # enumeration decision.
        self.assertIn("MOCK", _kinds(src, "test_thing_security.py"))

    def test_a_different_enumerated_flag_with_justification_passes(self):
        """The enumeration covers more than just `in_test` -- confirm a
        second, distinct name from the same list (`bulk_invoice_generation`,
        used in test_integrated_security_payment_system.py) is ALSO eligible
        for the exemption, not just the one name every other test here
        happens to use."""
        src = (
            "class TestThing:\n"
            "    def test_it(self):\n"
            "        # Mock justified: drive the bulk-processing code path\n"
            "        frappe.flags.bulk_invoice_generation = True\n"
        )
        self.assertEqual([], _kinds(src, "test_thing_security.py"))


def _justification_warnings_1587(src: str, name: str = "test_thing.py"):
    """Warnings the Tier-2 `_check_mock_justifications` appends for a snippet."""
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / name
        p.write_text(src)
        enforcer = tqe.TestQualityEnforcer()
        enforcer.validate_file(str(p))
        return [w for w in enforcer.warnings if "lacks justification" in w], list(enforcer.findings)


class MockJustificationReassignmentTest(unittest.TestCase):
    """#1587: `_check_mock_justifications` was text/`patch(`-anchored, so a manual
    `frappe.sendmail = mock_send` never produced a justification warning."""

    @staticmethod
    def _src(stmt, comment=""):
        return (
            "class TestThing:\n"
            "    def test_it(self):\n"
            f"{comment}"
            f"        {stmt}\n"
        )

    def test_an_unjustified_external_service_reassignment_warns(self):
        warns, findings = _justification_warnings_1587(self._src("frappe.sendmail = mock_send"))
        self.assertEqual(1, len(warns))
        self.assertIn("External Service mock lacks justification", warns[0])
        self.assertIn(":3:", warns[0])
        # warnings channel only: nothing reaches the baseline-keyed findings
        self.assertEqual([], findings)

    def test_an_unjustified_infrastructure_reassignment_warns(self):
        warns, _ = _justification_warnings_1587(self._src("frappe.cache = FakeCache()"))
        self.assertEqual(1, len(warns))
        self.assertIn("Infrastructure mock lacks justification", warns[0])

    def test_a_justified_reassignment_is_silent(self):
        warns, _ = _justification_warnings_1587(
            self._src("frappe.sendmail = mock_send", "        # Mock justified: email boundary\n")
        )
        self.assertEqual([], warns)

    def test_an_unrelated_reassignment_is_silent(self):
        warns, _ = _justification_warnings_1587(self._src("frappe.some_helper = fake"))
        self.assertEqual([], warns)

    def test_patch_style_detection_still_warns(self):
        warns, _ = _justification_warnings_1587(
            "from unittest.mock import patch\n"
            "def test_it():\n"
            '    with patch("frappe.sendmail"):\n'
            "        pass\n"
        )
        self.assertEqual(1, len(warns))

    def test_a_justified_patch_is_silent(self):
        warns, _ = _justification_warnings_1587(
            "from unittest.mock import patch\n"
            "def test_it():\n"
            "    # Mock justified: email boundary\n"
            '    with patch("frappe.sendmail"):\n'
            "        pass\n"
        )
        self.assertEqual([], warns)


class SecurityTierClassificationTest(unittest.TestCase):
    """#1577: `_security_core.py` fell through to Tier 2 because only the
    `_security.py` SUFFIX matched, so a SQL-injection/access-control test file was
    checked against the weaker integration mock policy."""

    @classmethod
    def setUpClass(cls):
        cls.enforcer = tqe.TestQualityEnforcer()

    def _tier(self, path):
        return self.enforcer._determine_test_tier(path)

    def test_security_core_suffix_is_tier_3(self):
        self.assertEqual(
            tqe.TestTier.SECURITY,
            self._tier("verenigingen/tests/donor/test_donor_security_core.py"),
        )

    def test_security_comprehensive_and_enhanced_are_tier_3(self):
        for name in ("test_sepa_security_comprehensive.py", "test_donor_security_enhanced_fixed.py"):
            self.assertEqual(
                tqe.TestTier.SECURITY, self._tier("verenigingen/tests/x/" + name), name
            )

    def test_existing_tier_3_paths_stay_tier_3(self):
        for path in (
            "verenigingen/tests/donor/test_donor_permissions_security.py",
            "verenigingen/tests/security/test_toctou.py",
            "verenigingen/tests/backend/security/test_security_core.py",
        ):
            self.assertEqual(tqe.TestTier.SECURITY, self._tier(path), path)

    def test_a_genuine_integration_path_stays_tier_2(self):
        for path in (
            "verenigingen/tests/donor/test_donor_core.py",
            "verenigingen/tests/member/test_member_integration.py",
            "verenigingen/tests/payment/test_securitycore_thing.py",
        ):
            self.assertEqual(tqe.TestTier.INTEGRATION, self._tier(path), path)

    def test_a_unit_file_stays_tier_1(self):
        self.assertEqual(
            tqe.TestTier.UNIT, self._tier("verenigingen/tests/unit/test_donor_core_unit.py")
        )


class ParseOncePerFileTest(unittest.TestCase):
    """A file is parsed once however many rules and helpers read it, and a result
    cached for one file's content is never served for another's."""

    _PATTERNS = (
        'patch("frappe.db.get_value")',
        'patch.object(frappe, "get_all")',
        "frappe.get_doc = spy",
        'patch_db_attr("sql", fake)',
    )

    def _source(self, marker: str) -> str:
        body = "\n".join(f"        {pat}" for pat in self._PATTERNS)
        return (
            "import frappe\nfrom unittest.mock import patch\n"
            f"# {marker}\n\nclass T:\n    def test_a(self):\n{body}\n"
        )

    def _count_parses(self, src: str, name: str = "test_parse_once.py"):
        from unittest import mock

        real_parse = tqe.ast.parse
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / name
            p.write_text(src)
            enforcer = tqe.TestQualityEnforcer()
            with mock.patch.object(tqe.ast, "parse", side_effect=real_parse) as spy:
                enforcer.validate_file(str(p))
        return spy.call_count, enforcer.findings

    def test_a_file_with_several_patterns_is_parsed_once(self):
        count, findings = self._count_parses(self._source("parse-once-unique-A"))
        self.assertGreaterEqual(len(findings), 3, "the sample must exercise several rules")
        self.assertEqual(1, count)

    def test_the_result_for_one_content_is_not_served_for_another(self):
        with_patterns = self._source("distinct-content-B")
        _, first = self._count_parses(with_patterns)
        clean = "import frappe\n# distinct-content-C\n\nclass T:\n    def test_a(self):\n        pass\n"
        # Same length, so a cache keyed on anything cheaper than the content shows here.
        clean += "#" * (len(with_patterns) - len(clean) - 1) + "\n"
        self.assertEqual(len(with_patterns), len(clean))
        _, second = self._count_parses(clean)
        _, third = self._count_parses(with_patterns)
        self.assertTrue(first)
        self.assertEqual([], second, "findings of the previous content leaked into this one")
        self.assertEqual([(f.lineno, f.kind) for f in first], [(f.lineno, f.kind) for f in third])

    def test_the_same_content_is_still_judged_by_the_tier_of_its_path(self):
        src = 'from unittest.mock import patch\n\nclass T:\n    def test_a(self):\n        with patch("app.mod.helper"):\n            pass\n'
        found = {}
        for tier in ("unit", "security"):
            with tempfile.TemporaryDirectory() as d:
                p = Path(d) / "tests" / tier / "test_same_content.py"
                p.parent.mkdir(parents=True)
                p.write_text(src)
                enforcer = tqe.TestQualityEnforcer()
                enforcer.validate_file(str(p))
            found[tier] = [f.kind for f in enforcer.findings]
        self.assertEqual({"unit": [], "security": ["MOCK"]}, found)

    def test_a_caller_mutating_a_result_cannot_change_the_next_answer(self):
        src = self._source("mutation-isolation-D")
        first = tqe._patch_targets(src)
        self.assertTrue(first)
        first.clear()
        self.assertTrue(tqe._patch_targets(src))
        spans = tqe._protected_spans(src)
        spans.clear()
        self.assertEqual(tqe._protected_spans(src), tqe._protected_spans(src))
        self.assertTrue(tqe._protected_spans(src))


if __name__ == "__main__":
    unittest.main()
