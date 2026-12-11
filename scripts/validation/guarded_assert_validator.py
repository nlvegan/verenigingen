#!/usr/bin/env python3
"""Block NEW tests whose assertions can silently never run (#4202).

THE BUG CLASS
-------------
A test that guards its assertions behind a value it has no reason to believe is
set passes whether or not the behaviour exists::

    rows = get_collectible_invoices()
    if rows:                      # empty on develop -> the whole test body is skipped
        self.assertEqual(len(rows), 2)

#4206 found two tests (sepa option_ac test_04 / test_08) that were vacuous on
develop for exactly this reason: the lookup returned 0 rows and nothing noticed.

WHAT IS FLAGGED (inside ``test*`` functions under verenigingen/tests)
---------------------------------------------------------------------
1. ``if X:`` with NO else, whose body contains an assertion, where X is a name (or an
   attribute / ``is not None`` / ``len(..)`` test / ``and`` of such) bound EARLIER in the
   same function from a call.
2. The same, with an ``else`` that only passes, continues, prints or logs. That is the
   same hole with a log line in it (#4202, comment of 2026-12-11).
3. ``try:`` whose body contains an assertion, followed by a bare ``except`` or
   ``except Exception`` (``BaseException``) whose body only passes, prints or logs: the
   AssertionError is swallowed.

NOT FLAGGED: shape 1/2 when an assertion on the guarded value (``assertTrue(x)``,
``assertIsNotNone(x)``, ``assertGreater(len(x), 0)``, ``assertNotEqual``, a bare
``assert x``) runs unconditionally EARLIER in the function: the guard is then a
tautology. An assertion inside a branch or loop does not count.

ESCAPE HATCH: ``# 4202-ok: <reason>`` on the ``if`` / ``try`` line. The reason is
REQUIRED; an empty one is itself a violation and is never baselined.

BASELINE: ``guarded_assert_baseline.txt``, ``path::Class.test::count``. A commit fails
only for a site not covered there. Regenerate with ``--update-baseline``. The baseline
may only SHRINK; CI's "Baseline is in sync" step (baseline_shrink_gate.py) fails a push
or merge-group run whose baseline is stale, and fails a PR that grows it.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from collections import Counter
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from validator_file_walk import iter_py_files as _iter_py  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASELINE = Path(__file__).with_name("guarded_assert_baseline.txt")
SCAN_ROOTS = ("verenigingen/tests",)

_MARKER = re.compile(r"#\s*4202-ok\b\s*(?::\s*(.*?))?\s*$")
_LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log", "log_error"}
_TRUTHY_ASSERTS = {"assertTrue", "assertIsNotNone", "assertGreater", "assertGreaterEqual", "assertNotEqual"}
_SWALLOWING = {"Exception", "BaseException"}


class Finding(NamedTuple):
    qualname: str
    lineno: int
    shape: int


class BadMarker(NamedTuple):
    qualname: str
    lineno: int


def _is_assert_stmt_or_call(node: ast.AST) -> bool:
    if isinstance(node, ast.Assert):
        return True
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr.startswith("assert")
    )


def _has_assert(body: list[ast.stmt]) -> bool:
    return any(_is_assert_stmt_or_call(x) for n in body for x in ast.walk(n))


def _call_rooted(node: ast.AST | None) -> bool:
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Await)):
        node = node.value
    return isinstance(node, ast.Call)


def _bound_from_call(fn: ast.AST) -> dict[str, int]:
    """name -> first line at which the function binds it from a call."""
    bound: dict[str, int] = {}
    for n in ast.walk(fn):
        if isinstance(n, ast.Assign):
            targets, value = n.targets, n.value
        elif isinstance(n, ast.AnnAssign) and n.value is not None:
            targets, value = [n.target], n.value
        else:
            continue
        if not _call_rooted(value):
            continue
        for t in targets:
            for leaf in t.elts if isinstance(t, ast.Tuple) else [t]:
                if isinstance(leaf, ast.Name):
                    bound[leaf.id] = min(bound.get(leaf.id, n.lineno), n.lineno)
    return bound


def _is_presence_compare(test: ast.Compare) -> bool:
    """`x is not None`, `x != None`, `x > 0`, `x >= 1`: presence, not a value branch.

    `x.status == "Failed"` is deliberately NOT one: that selects which assertion applies.
    """
    if len(test.ops) != 1 or not isinstance(test.comparators[0], ast.Constant):
        return False
    op, const = test.ops[0], test.comparators[0].value
    if const is None:
        return isinstance(op, (ast.IsNot, ast.NotEq))
    return isinstance(const, int) and (
        (isinstance(op, ast.Gt) and const == 0) or (isinstance(op, ast.GtE) and const == 1)
    )


def _guard_roots(test: ast.AST) -> list[str] | None:
    """Names the condition depends on, or None if it is not a plain presence test."""
    if isinstance(test, ast.Name):
        return [test.id]
    if isinstance(test, ast.Attribute):
        return _guard_roots(test.value)
    if isinstance(test, ast.Compare) and _is_presence_compare(test):
        return _guard_roots(test.left)
    if isinstance(test, ast.Call) and isinstance(test.func, ast.Name) and test.func.id == "len" and len(test.args) == 1:
        return _guard_roots(test.args[0])
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        roots: list[str] = []
        for v in test.values:
            sub = _guard_roots(v)
            if sub is None:
                return None
            roots += sub
        return roots
    return None


def _names_read_by(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _unconditional_stmts(body: list[ast.stmt]):
    """Statements that always run when control reaches the end of `body`'s prefix."""
    for stmt in body:
        yield stmt
        if isinstance(stmt, ast.With):
            yield from _unconditional_stmts(stmt.body)


def _asserted_names(stmt: ast.stmt) -> set[str]:
    if isinstance(stmt, ast.Assert):
        return _names_read_by(stmt.test)
    call = stmt.value if isinstance(stmt, ast.Expr) else None
    if (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr in _TRUTHY_ASSERTS
        and call.args
    ):
        return _names_read_by(call.args[0])
    return set()


def _proven_earlier(fn: ast.FunctionDef, if_node: ast.If, roots: list[str]) -> bool:
    proven: set[str] = set()
    for stmt in _unconditional_stmts(fn.body):
        if stmt.lineno < if_node.lineno:
            proven |= _asserted_names(stmt)
    return all(r in proven for r in roots)


def _is_benign_stmt(stmt: ast.stmt) -> bool:
    if isinstance(stmt, (ast.Pass, ast.Continue)):
        return True
    if not isinstance(stmt, ast.Expr):
        return False
    v = stmt.value
    if isinstance(v, ast.Constant) and isinstance(v.value, str):
        return True
    if not isinstance(v, ast.Call):
        return False
    if isinstance(v.func, ast.Name):
        return v.func.id == "print" or "log" in v.func.id.lower()
    return isinstance(v.func, ast.Attribute) and v.func.attr in _LOG_METHODS


def _only_benign(body: list[ast.stmt]) -> bool:
    return bool(body) and all(_is_benign_stmt(s) for s in body)


def _swallows_everything(handler: ast.ExceptHandler) -> bool:
    t = handler.type
    if t is None:
        return True
    names = t.elts if isinstance(t, ast.Tuple) else [t]
    return any(isinstance(n, ast.Name) and n.id in _SWALLOWING for n in names)


def _classify_guarded_site(fn: ast.FunctionDef, node: ast.AST, bound: dict[str, int]) -> int | None:
    if isinstance(node, ast.If):
        if not _has_assert(node.body):
            return None
        roots = _guard_roots(node.test)
        if not roots or not all(r in bound and bound[r] < node.lineno for r in roots):
            return None
        if node.orelse and not _only_benign(node.orelse):
            return None
        if _proven_earlier(fn, node, roots):
            return None
        return 2 if node.orelse else 1
    if isinstance(node, ast.Try) and _has_assert(node.body):
        if any(_swallows_everything(h) and _only_benign(h.body) for h in node.handlers):
            return 3
    return None


def _test_functions(tree: ast.AST):
    """(qualname, FunctionDef) for every test* function; does not descend into one."""

    def walk(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                yield from walk(child, f"{prefix}{child.name}.")
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if child.name.startswith("test"):
                    yield f"{prefix}{child.name}", child
                else:
                    yield from walk(child, f"{prefix}{child.name}.")
            else:
                yield from walk(child, prefix)

    yield from walk(tree, "")


def scan_source(src: str) -> tuple[list[Finding], list[BadMarker]]:
    tree = ast.parse(src)
    lines = src.splitlines()
    findings: list[Finding] = []
    bad: list[BadMarker] = []
    for qualname, fn in _test_functions(tree):
        bound = _bound_from_call(fn)
        for node in ast.walk(fn):
            shape = _classify_guarded_site(fn, node, bound)
            if shape is None:
                continue
            m = _MARKER.search(lines[node.lineno - 1]) if node.lineno <= len(lines) else None
            if m is None:
                findings.append(Finding(qualname, node.lineno, shape))
            elif not (m.group(1) or "").strip():
                bad.append(BadMarker(qualname, node.lineno))
    findings.sort(key=lambda f: f.lineno)
    return findings, bad


def _repo_relative_guarded(path: Path) -> str:
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def scan_tree(paths: list[str]):
    counts: Counter = Counter()
    shapes: Counter = Counter()
    problems: list[str] = []
    for path in _iter_py(paths):
        try:
            findings, bad = scan_source(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError) as exc:
            problems.append(f"{_repo_relative_guarded(path)}: unscannable ({exc}); its sites cannot be counted")
            continue
        for f in findings:
            counts[f"{_repo_relative_guarded(path)}::{f.qualname}"] += 1
            shapes[f.shape] += 1
        problems += [
            f"{_repo_relative_guarded(path)}:{b.lineno}: `# 4202-ok:` needs a reason ({b.qualname})" for b in bad
        ]
    return counts, shapes, problems


def load_baseline(path: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                key, _, count = line.rpartition("::")
                if key and count.isdigit():
                    out[key] = int(count)
    return out


def new_findings(counts: Counter, baseline: dict[str, int]) -> dict[str, int]:
    return {k: v for k, v in counts.items() if v > baseline.get(k, 0)}


_HEADER = """\
# Known guarded-assert test sites -- ratchet baseline for
# scripts/validation/guarded_assert_validator.py (#4202). Format:
#     <path>::<qualified test>::<number of sites>
#
# A test whose assertions sit behind `if <value from a call>:` (or a try/except that
# swallows the AssertionError) passes when the behaviour is absent. A commit fails only
# for a site not covered here. This file should only ever SHRINK: fix the test (assert
# the guarded value first, or drop the guard), or mark a deliberate guard
# `# 4202-ok: <reason>`. Do not regenerate it to hide a new site.
"""


def write_baseline(path: Path, counts: Counter) -> None:
    body = [f"{k}::{v}" for k, v in sorted(counts.items())]
    path.write_text(_HEADER + "\n" + "\n".join(body) + "\n", encoding="utf-8")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("paths", nargs="*", default=list(SCAN_ROOTS))
    ap.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    ap.add_argument("--update-baseline", action="store_true")
    ap.add_argument("--root", action="append", help="roots to scan with --update-baseline")
    ap.add_argument("--stats", action="store_true", help="print totals by shape and exit 0")
    args = ap.parse_args(argv[1:])

    if args.update_baseline:
        roots = args.root or [str(REPO_ROOT / r) for r in SCAN_ROOTS]
        counts, _shapes, problems = scan_tree(roots)
        unscannable = [p for p in problems if "unscannable" in p]
        if unscannable:
            print("\n".join(unscannable), file=sys.stderr)
            return 1
        write_baseline(args.baseline, counts)
        print(f"baseline written: {len(counts)} tests, {sum(counts.values())} sites")
        return 0

    counts, shapes, problems = scan_tree(args.paths)
    if args.stats:
        by_shape = ", ".join(f"shape {s}: {shapes[s]}" for s in (1, 2, 3))
        print(f"{sum(counts.values())} sites across {len(counts)} tests ({by_shape})")
        return 0

    new = new_findings(counts, load_baseline(args.baseline))
    if not new and not problems:
        return 0
    print("\n\U0001f6a7 Test assertions that can silently never run (#4202)\n")
    for msg in problems:
        print(f"  {msg}")
    for key, count in sorted(new.items()):
        path, _, qualname = key.partition("::")
        print(f"  {path}  {qualname}()\n      {count - load_baseline(args.baseline).get(key, 0)} new guarded-assert site(s)")
    print(
        "\n  The assertions sit behind a guard (`if x:` on a value from a call, or a\n"
        "  try/except that swallows AssertionError), so the test passes when the behaviour\n"
        "  is absent. Assert the value first (`self.assertTrue(x)`), or drop the guard.\n"
        "  If the guard is deliberate, mark the `if`/`try` line with a reason:\n"
        "      if rows:  # 4202-ok: <why the rows may legitimately be absent>\n"
    )
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
