#!/usr/bin/env python3
"""Ratchet for hand-written delete loops in harness test teardowns that are undone by a rollback (#1276).

Two shapes, both in a class transitively rooted at ``EnhancedTestCase`` or ``VereningingenTestCase``:

(A) ``tearDown`` deletes (``frappe.delete_doc``, ``frappe.db.delete`` or ``<doc>.delete()``) BEFORE its
    ``super().tearDown()`` and issues no ``frappe.db.commit()`` between the delete and that call.
    ``EnhancedTestCase.tearDown`` begins with ``frappe.db.rollback()``, so the delete is undone: a no-op
    that reads as cleanup. The drains do the real work. HARMLESS, kept as a census so it does not grow.

(B) ``tearDownClass`` deletes and never commits. The deletes are uncommitted; the class fixtures built in
    ``setUpClass`` were made durable by the harness (``EnhancedTestCase.setUp`` commits), and the class-level
    ``_rollback_db`` cleanup then RESTORES the deleted rows. The next run dies on a duplicate (#1717:
    ``test_termination_workflow_edge_cases``, measured on test_site_3). HARMFUL when the rows are durable.
    Whether a given module really leaks must be measured (run it twice); this scan only finds the shape.

Findings are keyed per call (``file::Class::method::shape::callee#ordinal``) so that growth inside an already
listed class is a NEW key, and a fix only removes lines (the CI "in sync" step compares line sets).

Usage:
    python scripts/validation/teardown_delete_loop_validator.py             # check vs baseline
    python scripts/validation/teardown_delete_loop_validator.py --report    # per-shape counts
    python scripts/validation/teardown_delete_loop_validator.py --update-baseline <path>

Exit codes: 0 nothing outside the baseline; 1 a NEW finding (or an unparseable file); 2 usage error.
"""

import argparse
import sys
from ast import Attribute, Call, ClassDef, FunctionDef, Name, parse, walk
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_super_skip_validator import _base_name, _iter_py_files, _load_baseline  # noqa: E402  same scan scope and base-name rule

REPO_ROOT = Path(__file__).resolve().parents[2]
SCAN_ROOT = REPO_ROOT / "verenigingen"
DEFAULT_BASELINE = REPO_ROOT / "scripts" / "validation" / "teardown_delete_loop_baseline.txt"

HARNESS_ROOTS = {"VereningingenTestCase", "EnhancedTestCase"}


@dataclass
class Finding:
    file: str
    class_name: str
    method: str
    shape: str
    callee: str
    ordinal: int
    lineno: int

    def key(self) -> str:
        return f"{self.file}::{self.class_name}::{self.method}::{self.shape}::{self.callee}#{self.ordinal}"


def _attr_chain_1276(node) -> str:
    parts = []
    while isinstance(node, Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _delete_callee(call: Call):
    """'delete_doc' / 'db.delete' / 'doc.delete' when the call is a delete, else None."""
    if not isinstance(call.func, Attribute):
        return None
    dotted = _attr_chain_1276(call.func)
    if dotted == "frappe.delete_doc":
        return "delete_doc"
    if dotted == "frappe.db.delete":
        return "db.delete"
    if call.func.attr == "delete" and not call.args and not call.keywords and isinstance(call.func.value, Name):
        return "doc.delete"
    return None


def _is_commit(call: Call) -> bool:
    return isinstance(call.func, Attribute) and _attr_chain_1276(call.func) in ("frappe.db.commit", "frappe.db.sql_commit")


def _is_super_call(call: Call, method: str) -> bool:
    f = call.func
    return (
        isinstance(f, Attribute)
        and f.attr == method
        and isinstance(f.value, Call)
        and isinstance(f.value.func, Name)
        and f.value.func.id == "super"
    )


def _pos(node):
    return (node.lineno, node.col_offset)


def _committing_helpers(cls_node: ClassDef) -> set:
    """Names of this class's own methods that issue a commit (one level; the #1886 test commits in a helper)."""
    return {
        item.name
        for item in cls_node.body
        if isinstance(item, FunctionDef) and any(isinstance(n, Call) and _is_commit(n) for n in walk(item))
    }


def _calls_helper(call: Call, helpers: set) -> bool:
    f = call.func
    return isinstance(f, Attribute) and f.attr in helpers and isinstance(f.value, Name)


def _method_findings(rel, cls_node: ClassDef, func: FunctionDef, shape, until_super: bool):
    cls_name = cls_node.name
    helpers = _committing_helpers(cls_node)
    calls = sorted((n for n in walk(func) if isinstance(n, Call)), key=_pos)
    super_pos = next((_pos(c) for c in calls if _is_super_call(c, func.name)), None)
    commits = [_pos(c) for c in calls if _is_commit(c) or _calls_helper(c, helpers)]
    seen, out = {}, []
    for c in calls:
        callee = _delete_callee(c)
        if callee is None:
            continue
        if until_super and super_pos is not None and _pos(c) > super_pos:
            continue
        # a commit after the delete (before super, for tearDown) makes it durable
        if any(_pos(c) < p and (not until_super or super_pos is None or p < super_pos) for p in commits):
            continue
        if not until_super and commits:
            continue  # any commit in tearDownClass: the deletes are made durable
        seen[callee] = seen.get(callee, 0) + 1
        out.append(Finding(rel, cls_name, func.name, shape, callee, seen[callee], c.lineno))
    return out


def find_findings(root: Path = SCAN_ROOT, unscannable: list | None = None) -> list:
    registry = {}
    for path in sorted(_iter_py_files(root)):  # sorted: duplicate class names resolve last-wins, so order must be stable
        try:
            tree = parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError) as exc:
            if unscannable is not None:
                unscannable.append(f"{path}: {type(exc).__name__}: {exc}")
            continue
        for node in tree.body:
            if isinstance(node, ClassDef):
                bases = [b for b in (_base_name(n) for n in node.bases) if b]
                registry[node.name] = (bases, node, str(path.relative_to(root)))

    def rooted(name, seen=()):
        if name in HARNESS_ROOTS:
            return True
        if name in seen or name not in registry:
            return False
        return any(rooted(b, seen + (name,)) for b in registry[name][0])

    findings = []
    for name, (_bases, class_node, rel_path) in registry.items():
        if name in HARNESS_ROOTS or not rooted(name):
            continue
        for method_node in class_node.body:
            if not isinstance(method_node, FunctionDef):
                continue
            if method_node.name == "tearDown":
                findings += _method_findings(rel_path, class_node, method_node, "A", until_super=True)
            elif method_node.name == "tearDownClass":
                findings += _method_findings(rel_path, class_node, method_node, "B", until_super=False)
    findings.sort(key=lambda f: f.key())
    return findings


def _write_teardown_baseline(path: Path, findings: list) -> None:
    lines = [
        "# Uncommitted delete loops in harness test teardowns (#1276). Shape A = tearDown deletes",
        "# before super().tearDown() (undone by its rollback; harmless no-op). Shape B = tearDownClass",
        "# deletes with no commit (class-level rollback can RESTORE durable fixtures; harmful, #1717).",
        "# Downward-only: a NEW entry must be fixed, not added. Regenerate with:",
        "#   python scripts/validation/teardown_delete_loop_validator.py --update-baseline <this file>",
    ]
    lines += [f"{f.key()}  # teardown-delete-loop" for f in findings]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    parser.add_argument("--update-baseline", type=Path, default=None)
    args = parser.parse_args()

    unscannable: list = []
    findings = find_findings(unscannable=unscannable)
    if unscannable:
        print("TEARDOWN-DELETE-LOOP SCAN FAILED: could not examine:\n  " + "\n  ".join(sorted(set(unscannable))), file=sys.stderr)
        return 1
    if args.update_baseline is not None:
        _write_teardown_baseline(args.update_baseline, findings)
        print(f"Wrote {len(findings)} entries to {args.update_baseline}")
        return 0

    baseline = _load_baseline(args.baseline)
    new = [f for f in findings if f.key() not in baseline]
    if args.report:
        for shape in ("A", "B"):
            sel = [f for f in findings if f.shape == shape]
            mods = {f.file for f in sel}
            print(f"Shape {shape}: {len(sel)} call(s) in {len({(f.file, f.class_name) for f in sel})} class(es), {len(mods)} module(s)")
        for f in findings:
            print(f"  [{'NEW' if f.key() not in baseline else 'baselined'}] {f.file}:{f.lineno} {f.class_name}.{f.method} ({f.shape}) {f.callee}")
        stale = baseline - {f.key() for f in findings}
        if stale:
            print(f"{len(stale)} baseline entries no longer found (shrink the baseline).")
    if new:
        print(f"FAIL: {len(new)} NEW teardown delete loop(s) (#1276):")
        for f in new:
            hint = (
                "undone by EnhancedTestCase.tearDown's rollback; drop it (the drains clean up)"
                if f.shape == "A"
                else "uncommitted in tearDownClass; the class rollback restores the rows. Use the harness's committed class teardown"
            )
            print(f"  {f.file}:{f.lineno} {f.class_name}.{f.method} {f.callee} -- {hint}")
        return 1
    print(f"OK: {len(findings)} teardown-delete-loop finding(s), all baselined ({len(baseline)} total).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
