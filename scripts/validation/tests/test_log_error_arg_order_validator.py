#!/usr/bin/env python3
"""Unit tests for scripts/validation/log_error_arg_order_validator.py.

Pure-Python (no bench/site needed): each case is a source snippet written to a temp
file and run through scan_file(). Run with:  python -m pytest this_file.py
or plain:  python scripts/validation/tests/test_log_error_arg_order_validator.py
"""
import ast
import contextlib
import importlib.util
import io
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

_MOD_PATH = Path(__file__).resolve().parents[1] / "log_error_arg_order_validator.py"
_spec = importlib.util.spec_from_file_location("log_error_arg_order_validator", _MOD_PATH)
lev = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = lev
_spec.loader.exec_module(lev)


def _assert_parses(src: str) -> None:
    """Raise loudly if `src` is not valid Python.

    Every scanning entry point in this module (`scan_file`, and
    `explain_shrink` via its own file walk) deliberately swallows
    SyntaxError and reports "nothing found" for a repo file that does not
    parse -- correct for a tree scan, but it means a snippet with a typo fed
    to ANY of them here would satisfy a negative assertion
    (`assertEqual(x, [])`) for entirely the wrong reason (silently "found
    nothing" instead of "correctly found nothing"). Every helper in this
    suite that writes a snippet to disk before handing it to one of those
    entry points must call this first. See #1140.
    """
    try:
        ast.parse(src)
    except SyntaxError as exc:
        raise AssertionError(f"test snippet does not parse, so it proves nothing: {exc}") from exc


def _scan(src: str):
    """Return (findings, bad_pragmas) for a snippet."""
    _assert_parses(src)
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "snippet.py"
        p.write_text(src)
        return lev.scan_file(p)


def _flagged(src: str) -> list:
    return _scan(src)[0]


class PlantedViolationTest(unittest.TestCase):
    """The validator must reject the exact shape #602 describes."""

    def test_fstring_message_then_literal_title_is_flagged(self):
        """The flagship shape from the issue body itself."""
        findings = _flagged(
            "def process(tracker_name, e):\n"
            "    try:\n"
            "        pass\n"
            "    except Exception:\n"
            "        frappe.log_error(f'Error processing retry queue for "
            "{tracker_name}: {e}', 'Retry Queue Processing Error')\n"
        )
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0][0], "process")

    def test_concatenation_message_then_literal_title_is_flagged(self):
        findings = _flagged(
            "def f(e):\n"
            "    try:\n"
            "        pass\n"
            "    except Exception:\n"
            "        frappe.log_error('Failed: ' + str(e), 'Batch Error')\n"
        )
        self.assertEqual(len(findings), 1)

    def test_str_call_message_then_literal_title_is_flagged(self):
        findings = _flagged(
            "def f(e):\n"
            "    try:\n"
            "        pass\n"
            "    except Exception as e:\n"
            "        frappe.log_error(str(e), 'Payment Error')\n"
        )
        self.assertEqual(len(findings), 1)

    def test_bare_name_call_is_flagged(self):
        """`log_error(...)` without the `frappe.` prefix is still matched by name."""
        findings = _flagged(
            "def f(e):\n"
            "    try:\n"
            "        pass\n"
            "    except Exception as e:\n"
            "        log_error(f'boom {e}', 'Title')\n"
        )
        self.assertEqual(len(findings), 1)

    def test_three_positional_args_on_frappe_log_error_is_flagged(self):
        """The real #602 site this shape exists for: sepa_memory_optimizer.py's
        `frappe.log_error(f"...", "SEPA Memory Alert", alert_data)` -- a third
        positional argument (reference_doctype in frappe's real signature) does
        not change that this is still title-and-message swapped."""
        findings = _flagged(
            "def f(alert_data):\n"
            "    frappe.log_error(f'High memory: {alert_data}', 'SEPA Memory Alert', alert_data)\n"
        )
        self.assertEqual(len(findings), 1)

    def test_bare_name_pair_with_title_named_second_arg_is_flagged(self):
        """#1121: the shared-helper gap. BOTH positional args are bare Names, so
        neither side is message-shaped or a literal -- but the variable NAMES
        make the swap unambiguous: the second identifier unmistakably says
        'title' (`title`, `safe_title`, `log_title`, `summary_title`, ...) and
        the first does not. This is the real `safe_log_error(title, message)`
        shape repeated across 6 near-identical helpers, which internally call
        `frappe.log_error(safe_message, title)` -- the two locals swapped."""
        findings = _flagged(
            "def safe_log_error(title, message):\n"
            "    safe_message = message[:100] if len(message) > 100 else message\n"
            "    frappe.log_error(safe_message, title)\n"
        )
        self.assertEqual(len(findings), 1)


    def test_variable_message_then_literal_title_is_flagged(self):
        """#970: the message pre-assigned to a local, the literal title second."""
        for ident in ("error_msg", "message", "error_message", "error", "detailed_error"):
            with self.subTest(ident=ident):
                findings = _flagged(
                    "def f(tracker_name, e):\n"
                    f"    {ident} = f'Error for {{tracker_name}}: {{e}}'\n"
                    f"    frappe.log_error({ident}, 'Retry Queue Processing Error')\n"
                )
                self.assertEqual(len(findings), 1)

    def test_variable_message_literal_title_three_args_only_on_frappe(self):
        """#970 sibling of the 3-arg rule: the local `log_error(message,
        record_type, record_data)` convention (a real site,
        e_boekhouden_migration.py: `self.log_error(error_msg, 'account_deletion',
        data)`) must stay quiet; frappe's own 3-arg call is flagged."""
        local = _flagged(
            "class Svc:\n"
            "    def f(self, error_msg, data):\n"
            "        self.log_error(error_msg, 'account_deletion', data)\n"
        )
        self.assertEqual(local, [])
        own = _flagged(
            "def f(error_msg, doc):\n"
            "    frappe.log_error(error_msg, 'Some Title', doc)\n"
        )
        self.assertEqual(len(own), 1)


class AcceptsCorrectCallTest(unittest.TestCase):
    """The validator must NOT flag calls already in the right order."""

    def test_literal_title_then_fstring_message_is_not_flagged(self):
        """The correct (title, message) order -- this must go quiet."""
        findings = _flagged(
            "def f(e):\n"
            "    try:\n"
            "        pass\n"
            "    except Exception as e:\n"
            "        frappe.log_error('Payment Error', f'Failed: {e}')\n"
        )
        self.assertEqual(findings, [])

    def test_keyword_call_is_not_flagged(self):
        """Already self-documenting -- explicit keywords can't be re-inverted."""
        findings = _flagged(
            "def f(e):\n"
            "    try:\n"
            "        pass\n"
            "    except Exception as e:\n"
            "        frappe.log_error(title='Payment Error', message=f'Failed: {e}')\n"
        )
        self.assertEqual(findings, [])

    def test_single_argument_call_is_not_flagged(self):
        findings = _flagged(
            "def f(e):\n"
            "    try:\n"
            "        pass\n"
            "    except Exception as e:\n"
            "        frappe.log_error(f'Failed: {e}')\n"
        )
        self.assertEqual(findings, [])

    def test_both_literal_strings_is_not_flagged(self):
        """Two plain literals give no static evidence of a swap either way."""
        findings = _flagged(
            "def f():\n"
            "    frappe.log_error('Some message', 'Some Title')\n"
        )
        self.assertEqual(findings, [])

    def test_title_named_variable_first_with_literal_second_is_not_flagged(self):
        """#970 narrowed the old blanket "a bare variable first is never flagged"
        rule: a bare variable first + literal second IS a swap, unless the
        variable's own name says it is the title (`log_error(title_var,
        'message text')` is correctly ordered). The old test here encoded the
        false premise that a Name gives no evidence; the #970 census found 62
        live sites of the shape, every first-argument name a message name
        (error_msg x51, message, error_message, error, ...) and none title-named.
        Control: test_variable_message_then_literal_title_is_flagged."""
        for ident in ("title", "safe_title", "LOG_TITLE"):
            with self.subTest(ident=ident):
                findings = _flagged(
                    f"def f({ident}):\n"
                    f"    frappe.log_error({ident}, 'Something failed while syncing')\n"
                )
                self.assertEqual(findings, [])

    def test_three_positional_args_on_local_method_is_not_flagged(self):
        """This repo has several same-named LOCAL methods with a genuinely
        different 3-argument convention -- log_error(message, record_type,
        record_data) -- that happen to produce the identical (message-shaped,
        literal) AST shape on 3 real sites (account_migration_service.py,
        e_boekhouden_migration.py). A 3rd positional argument is only trusted
        as a swap when the receiver unambiguously names frappe's own function;
        `self.log_error` (or any other non-`frappe.` receiver) is not."""
        findings = _flagged(
            "class Svc:\n"
            "    def f(self, e, data):\n"
            "        self.log_error(f'Failed: {e}', 'account', data)\n"
        )
        self.assertEqual(findings, [])

    def test_both_dynamic_arguments_is_not_flagged(self):
        """No literal-title shape on either side -- nothing to say which is which."""
        findings = _flagged(
            "def f(e):\n"
            "    frappe.log_error(f'context {e}', get_title())\n"
        )
        self.assertEqual(findings, [])

    def test_bare_name_pair_neither_side_named_title_is_not_flagged(self):
        """Genuinely ambiguous, and a REAL site in this repo: the other local
        `log_error(message, record_type, record_data)` convention
        (`RelationMigrationService._log_error`, `EBoekhoudenMigration.log_error`)
        happens to produce a bare-Name/bare-Name 2-arg call too, but neither
        name says 'title' -- must stay quiet, or this would misfire on a
        completely different, legitimate signature."""
        findings = _flagged(
            "class Svc:\n"
            "    def _log_error(self, message, record_type=None):\n"
            "        frappe.log_error(message, record_type)\n"
        )
        self.assertEqual(findings, [])

    def test_bare_name_pair_title_named_first_is_not_flagged(self):
        """The correct order -- a title-named identifier already in the FIRST
        position -- must not be flagged just because both args are bare Names."""
        findings = _flagged(
            "def f(title, message):\n"
            "    frappe.log_error(title, message)\n"
        )
        self.assertEqual(findings, [])

    def test_bare_name_pair_message_var_merely_containing_title_is_not_flagged(self):
        """#1131, the OVER-inclusive direction: `frappe.log_error(header,
        entity_title_report)` is CORRECTLY ordered -- the title-shaped argument
        is already second only because the *message* identifier happens to
        contain the substring 'title' somewhere in the middle. Flagging it asks
        an author to pragma a line that was never wrong, which is how a
        validator loses credibility.

        'title' is recognised as the identifier's trailing underscore segment
        (`title`, `safe_title`, `log_title`, `summary_title`), not as a
        substring anywhere in it."""
        findings = _flagged(
            "def f(header, entity_title_report):\n"
            "    frappe.log_error(header, entity_title_report)\n"
        )
        self.assertEqual(findings, [])

    def test_documented_title_named_identifiers_are_still_flagged(self):
        """Control for the narrowing above: every identifier `_is_title_named`'s
        docstring promises to match must STILL be matched, or the #1131 fix has
        silently closed the #1121 gap it must keep open."""
        for ident in ("title", "safe_title", "log_title", "summary_title", "detailed_title"):
            with self.subTest(ident=ident):
                findings = _flagged(
                    f"def f(msg, {ident}):\n"
                    f"    frappe.log_error(msg, {ident})\n"
                )
                self.assertEqual(len(findings), 1, f"{ident} must still be flagged as a swap")

    def test_unrelated_dotted_call_named_log_error_is_matched_by_name(self):
        """Matched by NAME only (documented limit): a non-frappe receiver with the
        same method name and the swapped 2-arg shape is STILL flagged -- this is
        exactly the false-positive risk an author marks with the pragma (see
        SuppressionMarkerTest), not something the detector filters out on its own."""
        findings = _flagged(
            "def f(e):\n"
            "    tracker.log_error(f'boom {e}', 'Title')\n"
        )
        self.assertEqual(len(findings), 1)


class SuppressionMarkerTest(unittest.TestCase):
    def test_valid_reason_suppresses(self):
        findings, bad = _scan(
            "def f(e):\n"
            "    frappe.log_error(f'boom {e}', 'Title')  # log-error-args-ok: false-positive\n"
        )
        self.assertEqual(findings, [])
        self.assertEqual(bad, [])

    def test_invalid_reason_is_reported_but_still_suppressed(self):
        findings, bad = _scan(
            "def f(e):\n"
            "    frappe.log_error(f'boom {e}', 'Title')  # log-error-args-ok: because-reasons\n"
        )
        self.assertEqual(findings, [])
        self.assertEqual(len(bad), 1)
        self.assertEqual(bad[0][1], "because-reasons")


class ModuleLevelAndNestingTest(unittest.TestCase):
    def test_module_level_call_is_flagged_once(self):
        findings = _flagged("frappe.log_error(f'boom {1}', 'Title')\n")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0][0], "<module>")

    def test_call_inside_method_is_attributed_to_the_method(self):
        findings = _flagged(
            "class Foo:\n"
            "    def bar(self, e):\n"
            "        frappe.log_error(f'boom {e}', 'Title')\n"
        )
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0][0], "Foo.bar")

    def test_call_is_not_double_counted_between_function_and_module_scope(self):
        findings = _flagged(
            "def outer(e):\n"
            "    frappe.log_error(f'boom {e}', 'Title')\n"
            "\n"
            "frappe.log_error(f'boom {2}', 'Other Title')\n"
        )
        self.assertEqual(len(findings), 2)
        quals = sorted(q for q, _ in findings)
        self.assertEqual(quals, ["<module>", "outer"])


class RatchetTest(unittest.TestCase):
    """Exercises the ACTUAL comparison main() runs (`new_findings`), not a second
    copy of it -- a copy here would stay green even if `new_findings`'s `>`
    silently became `>=` and started reporting sites that never grew."""

    def test_counts_below_or_equal_baseline_are_not_new(self):
        counts = Counter({"a.py::f": 1})
        baseline = {"a.py::f": 1}
        self.assertEqual(lev.new_findings(counts, baseline), {})

    def test_counts_above_baseline_are_new(self):
        counts = Counter({"a.py::f": 2})
        baseline = {"a.py::f": 1}
        self.assertEqual(lev.new_findings(counts, baseline), {"a.py::f": 2})

    def test_key_absent_from_baseline_is_new(self):
        counts = Counter({"a.py::f": 1})
        self.assertEqual(lev.new_findings(counts, {}), {"a.py::f": 1})

    def test_load_and_write_baseline_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "baseline.txt"
            counts = Counter({"a.py::f": 2, "b.py::<module>": 1})
            lev.write_baseline(path, counts)
            loaded = lev.load_baseline(path)
            self.assertEqual(loaded, dict(counts))


class SweptDirectoriesAreCleanTest(unittest.TestCase):
    """The three directories #602 swept manually must have introduced zero new
    swapped sites -- this is the sweep's own correctness check, run as a test so
    a future edit to those directories cannot silently reintroduce the shape."""

    def test_no_swapped_calls_remain_in_swept_directories(self):
        repo_root = lev.REPO_ROOT
        swept = [
            repo_root / "verenigingen" / "verenigingen_payments" / "services",
            repo_root / "verenigingen" / "verenigingen_payments" / "mollie" / "services",
            repo_root / "verenigingen" / "e_boekhouden" / "utils",
        ]
        offenders = []
        for root in swept:
            self.assertTrue(root.exists(), f"swept directory moved or was deleted: {root}")
            for path in root.rglob("*.py"):
                findings, _ = lev.scan_file(path)
                for qualname, lineno in findings:
                    offenders.append(f"{path}:{lineno} {qualname}")
        self.assertEqual(offenders, [], f"new swapped log_error sites: {offenders}")


class ShrinkExplainerTest(unittest.TestCase):
    """explain_shrink() must catch a pragma hiding a baselined site -- the abuse
    that defeats the growth check, which only ever sees NEW sites appear."""

    def setUp(self):
        # A real file under REPO_ROOT, not tempfile.TemporaryDirectory(): explain_shrink
        # resolves baseline keys as REPO_ROOT / rel, so it has to be a real repo-relative
        # path to be found at all.
        self.probe_dir = lev.REPO_ROOT / "scripts" / "validation" / "tests" / "_shrink_probe"
        self.probe_dir.mkdir(exist_ok=True)
        self.probe_file = self.probe_dir / "probe_mod.py"
        self.rel = str(self.probe_file.relative_to(lev.REPO_ROOT))

    def tearDown(self):
        self.probe_file.unlink(missing_ok=True)
        self.probe_dir.rmdir()

    def _write(self, source: str):
        _assert_parses(source)
        self.probe_file.write_text(source)

    def test_pragma_added_on_baselined_site_is_reported_as_suppressed(self):
        self._write("def f(e):\n    frappe.log_error(f'boom {e}', 'Title')  # log-error-args-ok: false-positive\n")
        baseline = {f"{self.rel}::f": 1}
        unexplained = lev.explain_shrink(baseline, [str(lev.REPO_ROOT / "scripts")])
        self.assertEqual(len(unexplained), 1)
        self.assertEqual(unexplained[0].reason, "suppressed")

    def test_unchanged_site_outside_the_count_is_reported_as_unscanned(self):
        """The probe dir sits under /tests/, which `_counts` skips: an unchanged plain swapped
        site there no longer counts, and must be reported (the abuse this step exists for)."""
        self._write("def f(e):\n    frappe.log_error(f'boom {e}', 'Title')\n")
        unexplained = lev.explain_shrink({f"{self.rel}::f": 1}, [str(lev.REPO_ROOT / "scripts")])
        self.assertEqual([(u.lineno, u.reason) for u in unexplained], [(2, "unscanned")])

    def test_every_uncounted_site_is_reported_not_just_one(self):
        """Pins the excess exactly: two uncounted plain sites, both reported."""
        self._write("def f(e):\n    frappe.log_error(f'boom {e}', 'Title')\n    frappe.log_error(f'x {e}', 'T')\n")
        unexplained = lev.explain_shrink({f"{self.rel}::f": 2}, [str(lev.REPO_ROOT / "scripts")])
        self.assertEqual([(u.lineno, u.reason) for u in unexplained], [(2, "unscanned"), (3, "unscanned")])

    def test_genuine_fix_is_not_reported(self):
        self._write("def f(e):\n    frappe.log_error(title='Title', message=f'boom {e}')\n")
        baseline = {f"{self.rel}::f": 1}
        unexplained = lev.explain_shrink(baseline, [str(lev.REPO_ROOT / "scripts")])
        self.assertEqual(unexplained, [])

    def _explain_scanned(self, source: str, known: int):
        """explain_shrink on a probe the scan COUNTS: `_counts` skips anything under
        /tests/, so the partial-shrink cases need a file outside it."""
        _assert_parses(source)
        scanned_dir = lev.REPO_ROOT / "scripts" / "validation" / "_shrink_probe_scanned"
        scanned_dir.mkdir(exist_ok=True)
        probe = scanned_dir / "probe_mod.py"
        self.addCleanup(scanned_dir.rmdir)
        self.addCleanup(probe.unlink, missing_ok=True)
        probe.write_text(source)
        rel = str(probe.relative_to(lev.REPO_ROOT))
        return lev.explain_shrink({f"{rel}::f": known}, [str(lev.REPO_ROOT / "scripts")])

    def test_partial_genuine_fix_is_not_reported(self):
        """Two swapped sites, one converted to keywords: the count drops 2 -> 1 and the
        site that still matches is the one STILL COUNTED, so nothing is unexplained (#1631)."""
        unexplained = self._explain_scanned(
            "def f(e):\n"
            "    frappe.log_error(title='Title', message=f'boom {e}')\n"
            "    frappe.log_error(f'other {e}', 'Title')\n",
            known=2,
        )
        self.assertEqual(unexplained, [])

    def test_partial_shrink_by_pragma_is_still_reported(self):
        """Control for the test above: two swapped sites, one hidden behind a pragma, must
        still report exactly the suppressed one."""
        unexplained = self._explain_scanned(
            "def f(e):\n"
            "    frappe.log_error(f'boom {e}', 'Title')  # log-error-args-ok: false-positive\n"
            "    frappe.log_error(f'other {e}', 'Title')\n",
            known=2,
        )
        self.assertEqual([(u.lineno, u.reason) for u in unexplained], [(2, "suppressed")])

    def test_deleted_file_is_not_reported(self):
        baseline = {f"{self.rel}::f": 1}
        # File never written this test -- simulates deletion.
        unexplained = lev.explain_shrink(baseline, [str(lev.REPO_ROOT / "scripts")])
        self.assertEqual(unexplained, [])

    def test_write_of_unparseable_source_raises_instead_of_silently_passing(self):
        """`explain_shrink` has its own SyntaxError swallow
        (log_error_arg_order_validator.py's file walk), independent of
        `scan_file`'s -- `_write` must not let it through unchecked, or
        `test_genuine_fix_is_not_reported` above would pass on a merely
        broken probe file instead of a genuinely fixed one."""
        with self.assertRaises(AssertionError) as cm:
            self._write("def f(e):\n    x = 1\n        frappe.log_error(title='Title', message=f'boom {e}')\n")
        self.assertIn("does not parse", str(cm.exception))


class ScanFileAllTest(unittest.TestCase):
    """scan_file_all sees a suppressed site that scan_file excludes -- the whole
    reason it exists as a separate function for explain_shrink to use."""

    def test_suppressed_site_is_still_returned(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "snippet.py"
            p.write_text(
                "def f(e):\n"
                "    frappe.log_error(f'boom {e}', 'Title')  # log-error-args-ok: false-positive\n"
            )
            self.assertEqual(lev.scan_file(p)[0], [])  # ordinary scan: suppressed, invisible
            self.assertEqual(lev.scan_file_all(p), [("f", 2)])  # scan_file_all: still sees it


class ScanHelperRejectsUnparseableSnippetsTest(unittest.TestCase):
    """#1140: `_scan`/`_flagged` must fail loudly on a snippet that does not
    parse, instead of silently returning ([], []) via `scan_file`'s
    (deliberate, tree-scan-only) SyntaxError swallow.

    The control is what makes this discriminating: the SAME violation,
    correctly spelled, must still be flagged. Without it, an empty result is
    equally consistent with "the validator correctly found nothing" as with
    "the snippet never parsed"."""

    _CORRECTLY_SPELLED = (
        "def f(msg, title):\n"
        "    x = 1\n"
        "    frappe.log_error(msg, title)\n"
    )
    _BROKEN_INDENTATION = (
        "def f(msg, title):\n"
        "    x = 1\n"
        "        frappe.log_error(msg, title)\n"  # extra-indented second line
    )

    def test_control_correctly_spelled_snippet_is_flagged(self):
        self.assertEqual(len(_flagged(self._CORRECTLY_SPELLED)), 1)

    def test_broken_indentation_snippet_raises_instead_of_silently_passing(self):
        with self.assertRaises(AssertionError) as cm:
            _flagged(self._BROKEN_INDENTATION)
        # Pin the message: `_scan` can raise AssertionError for other reasons
        # in the future, and an unrelated one would satisfy a bare
        # assertRaises(AssertionError) without ever exercising this guard.
        self.assertIn("does not parse", str(cm.exception))


class RelocatedCallTest(unittest.TestCase):
    """`explain_shrink(..., base_root=...)` must see a swapped call that MOVED, not only one pragma'd in place (#1858).

    Each case is a base checkout plus a head checkout in temp dirs, with `REPO_ROOT` pointed at
    the head -- the gate compares a base baseline and base tree against the head tree.
    """

    BAD = "frappe.log_error(f'boom {e}', 'Title')"
    OTHER = "frappe.log_error(f'other {e}', 'Other Title')"
    NEW = "frappe.log_error(f'new {e}', 'New Title')"
    GOOD = "frappe.log_error(title='Title', message=f'boom {e}')"
    PRAGMA = "  # log-error-args-ok: false-positive"

    def _src(self, *calls: str, fn: str = "f") -> str:
        src = f"def {fn}(e):\n" + "".join(f"    {c}\n" for c in calls)
        _assert_parses(src)
        return src

    def _explain(self, base: dict, head: dict, baseline: dict):
        with tempfile.TemporaryDirectory() as b, tempfile.TemporaryDirectory() as h:
            for root, files in ((Path(b), base), (Path(h), head)):
                for rel, src in files.items():
                    f = root / rel
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_text(src)
            with mock.patch.object(lev, "REPO_ROOT", Path(h)):
                found = lev.explain_shrink(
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
            {"verenigingen/mod.py": self._src(self.BAD + self.PRAGMA, fn="g")},
            {"verenigingen/mod.py::f": 1},
        )
        self.assertEqual(got, [("verenigingen/mod.py::f", "relocated")])

    def test_pragma_on_one_site_plus_a_new_plain_site_is_reported(self):
        """The function's count never dropped (2 -> 2), but a baselined call is now hidden."""
        got = self._explain(
            {"verenigingen/mod.py": self._src(self.BAD, self.OTHER)},
            {"verenigingen/mod.py": self._src(self.BAD + self.PRAGMA, self.OTHER, self.NEW)},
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

    def test_a_move_inside_scan_roots_is_not_reported_the_call_is_still_counted(self):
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

    def test_a_fix_beside_an_identical_call_that_was_already_uncounted_is_not_reported(self):
        """The same text sits in a test file in BOTH trees: it did not newly appear, so it hides nothing."""
        probe = self._src(self.BAD, fn="probe")
        got = self._explain(
            {"verenigingen/mod.py": self._src(self.BAD), "verenigingen/tests/test_probe.py": probe},
            # The probe file CHANGES (an unrelated function is added), so it is re-scanned in both trees.
            {"verenigingen/mod.py": self._src(self.GOOD), "verenigingen/tests/test_probe.py": probe + "\ndef extra():\n    return 1\n"},
            {"verenigingen/mod.py::f": 1},
        )
        self.assertEqual(got, [])

    def test_without_a_base_tree_a_moved_call_is_still_invisible(self):
        """Pins the documented limit: the head tree alone cannot tell a move from a deletion."""
        with tempfile.TemporaryDirectory() as h:
            f = Path(h) / "verenigingen" / "tests" / "test_mod.py"
            f.parent.mkdir(parents=True)
            f.write_text(self._src(self.BAD))
            with mock.patch.object(lev, "REPO_ROOT", Path(h)):
                found = lev.explain_shrink({"verenigingen/mod.py::f": 1}, [str(Path(h) / "verenigingen")])
        self.assertEqual(found, [])

    def test_counted_by_path_agrees_with_counts(self):
        """`_log_error_counted_by_path` is a copy of `_counts`' path rules; they must not drift."""
        src = self._src(self.BAD)
        rels = [
            "verenigingen/a.py",
            "verenigingen/tests/test_a.py",
            "verenigingen/sub/tests/helper.py",
            "verenigingen/test_b.py",
            "verenigingen/archived/c.py",
            "scripts/d.py",
            "docs/e.py",
        ]
        with tempfile.TemporaryDirectory() as h, mock.patch.object(lev, "REPO_ROOT", Path(h)):
            for rel in rels:
                f = Path(h) / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(src)
            counts, _ = lev._counts([str(Path(h) / "verenigingen"), str(Path(h) / "scripts")])
            for rel in rels:
                self.assertEqual(lev._log_error_counted_by_path(rel), f"{rel}::f" in counts, rel)

    def test_the_cli_exits_nonzero_for_a_moved_call(self):
        src = self._src(self.BAD)
        with tempfile.TemporaryDirectory() as b, tempfile.TemporaryDirectory() as h:
            (Path(b) / "verenigingen").mkdir()
            (Path(b) / "verenigingen" / "mod.py").write_text(src)
            (Path(h) / "verenigingen" / "tests").mkdir(parents=True)
            (Path(h) / "verenigingen" / "tests" / "test_mod.py").write_text(src)
            base_baseline = Path(b) / "baseline.txt"
            base_baseline.write_text("verenigingen/mod.py::f::1\n")
            with mock.patch.object(lev, "REPO_ROOT", Path(h)):
                with mock.patch("builtins.print"):
                    rc = lev.main(["x", "--check-shrink", str(base_baseline), "--base-tree", b])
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
            with mock.patch.object(lev, "REPO_ROOT", Path(h)), contextlib.redirect_stdout(out):
                rc = lev.main(["x", "--check-shrink", str(base_baseline), "--base-tree", b])
        self.assertEqual(rc, 1)
        self.assertIn("[relocated]", out.getvalue())
        self.assertIn("reword the", " ".join(out.getvalue().split()))

    def test_without_a_base_tree_the_success_line_does_not_claim_moves_were_checked(self):
        with tempfile.TemporaryDirectory() as b, tempfile.TemporaryDirectory() as h:
            (Path(h) / "verenigingen").mkdir()
            base_baseline = Path(b) / "baseline.txt"
            base_baseline.write_text("")
            out = io.StringIO()
            with mock.patch.object(lev, "REPO_ROOT", Path(h)), contextlib.redirect_stdout(out):
                rc = lev.main(["x", "--check-shrink", str(base_baseline)])
        self.assertEqual(rc, 0)
        self.assertNotIn("moved out of scan range", out.getvalue())
        self.assertIn("was NOT checked", " ".join(out.getvalue().split()))


if __name__ == "__main__":
    unittest.main()
