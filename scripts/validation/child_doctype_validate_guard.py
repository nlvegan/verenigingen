#!/usr/bin/env python3
"""Hard gate: a controller for an `"istable": 1` DocType must not define `validate()`
UNLESS it is genuinely invoked as a standalone document (see the exemption below).

Frappe does not run a child row's `validate()` when that row is saved AS PART OF ITS
PARENT's save -- the normal way child rows are created/updated
(`parent.append(...); parent.save()`). `Document._save()`'s `update_children()` ->
`update_child_table()` calls `d.db_update()` on each child directly;
`insert()` calls `d.db_insert()` the same way. Neither goes through
`d.run_method(...)`, so `d.validate()` never runs on that path. Measured on
`test_site_1`: spying `MemberSEPAMandateLink.validate` across two `Member.save()`
calls that each appended a new child row counted 0 invocations, with the parent's
own `validate()` (the control, in the same run) firing once per save -- see #596.

**This does NOT mean a child controller's `validate()` never runs at all.** A child
row is still an ordinary `Document` instance: `frappe.get_doc("<child doctype>",
name).save()` runs the FULL normal lifecycle on `self` -- `_save()` calls
`self.run_before_save_methods()` -> `self.run_method("validate")` unconditionally,
with no special case for `istable: 1`. Measured directly: spying `Document.run_method`
while loading and saving a "Has Role" row (istable: 1) standalone recorded a
`validate` call for that exact row. Two production sites do this today --
`chapter_assignment_service.py`'s board-term-ending code and
`member_subscribers.py`'s status sync both `frappe.get_doc("Chapter ...", name)` then
`.save()` the row directly, bypassing the parent Chapter entirely.

A `def validate` on a child controller is therefore dead code **only on the
parent.append()+parent.save() path**. It is either harmless there (the rule is
enforced elsewhere on that path), a SILENT GAP on that path, or -- if the class is
also saved standalone anywhere in this codebase -- genuinely live and must stay.
#596 found 15 sites of the first two kinds; one, on `Member SEPA Mandate Link`, was
the documented mechanism behind another DocType's behaviour and the fix for #584 had
to work around its absence. Grep for `frappe.get_doc("<ThisDocType>"` before deleting
one of these -- a hit followed by `.save()` on the same variable means the class is
NOT dead code and needs a `# child-validate-ok:` exemption instead (see below), not a
deletion.

This is a HARD GATE, not a ratchet: #596 emptied the census to zero by moving each
parent.append()+save()-path rule into its parent's `validate()` (iterating the child
table there), restoring a thin standalone-invocation `validate()` where a direct-save
site was found, and deleting the rest, so any new hit is a fresh instance of the same
class of bug, not inherited debt. There is nothing to grandfather in.

A deliberate exception -- a child controller intentionally invoked directly, via
`frappe.get_doc("<ThisDocType>", name).save()` somewhere in the codebase -- is
exempted by putting a `# child-validate-ok: <reason>` comment on the `def validate`
line itself. Prefer naming the actual call site in the reason, e.g.
`# child-validate-ok: chapter_assignment_service.py loads and saves this row
directly`.

It also fails on a form script (`<name>.js`, or `_list` / `_kanban` / `_calendar` /
`_tree`) with code in it beside an `"istable": 1` DocType (#4755). Frappe never sends
one to the browser: `FormMeta.load_assets()` (frappe/desk/form/meta.py) calls
`add_code()` only `if not self.istable`. #4755 removed eight (two of them empty); one
held a rule about SEPA mandates that no user ever had. Events of a child row belong in
the PARENT's form script, as `frappe.ui.form.on("<Child DocType>", {...})`. There is no
exemption: no path serves such a file. Comments and an empty
`frappe.ui.form.on("X", {})` are ignored.

Usage:
    python scripts/validation/child_doctype_validate_guard.py             # whole tree
    python scripts/validation/child_doctype_validate_guard.py <files...>  # pre-commit
"""

import argparse
import ast
import json
import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
# Absolute, not "verenigingen": a relative root resolves against the CALLER's cwd,
# not this file's location. From repo root that happens to still work; from any
# other cwd (a pre-commit hook can run from either, and so can a bare `python
# scripts/validation/child_doctype_validate_guard.py` invoked from elsewhere) it
# silently scans zero files and reports a vacuous "clean" census. Measured: from
# /tmp this walked 0 files and returned exit 0 with the relative form.
SCAN_ROOTS = [str(REPO_ROOT / "verenigingen")]
EXCLUDE_DIR_NAMES = {
    "node_modules",
    ".git",
    "__pycache__",
    "worktrees",
    ".claude",
    "archived",
    "archived_unused",
    "archived_deleted",
    "archived_removal",
}
EXEMPT_MARKER = "child-validate-ok:"
# The per-DocType scripts FormMeta.add_code() reads: <name>.js and these variants.
VIEW_SCRIPT_SUFFIXES = ("_list", "_kanban", "_calendar", "_tree")
JS_COMMENT = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)
EMPTY_FORM_REGISTRATION = re.compile(r"""frappe\.ui\.form\.on\(\s*(['"])[^'"]*\1\s*,\s*\{\s*\}\s*\)\s*;?""")


def _rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def _iter_doctype_files(paths: list[str], suffix: str):
    """Yield each PHYSICAL `suffix` file under a `doctype/<name>/` directory in `paths`,
    exactly once.

    Deduping by `path.resolve()` avoids the trap a sibling validator (error_swallow)
    was bitten by (#588): a symlinked module and its target are two `os.walk`
    entries for one file, which would double the finding under two different
    reported paths, or -- for a ratchet keyed by count -- silently mask a second
    real occurrence. This gate has no ratchet/count semantics (it fails on any
    finding), but reporting the same physical file twice under two names would
    still be a wrong, confusing report.
    """
    candidates: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            for dirpath, dirnames, filenames in os.walk(p):
                dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIR_NAMES]
                posix_dir = Path(dirpath).as_posix() + "/"
                if "/doctype/" not in posix_dir:
                    continue
                candidates.extend(Path(dirpath) / fn for fn in filenames if fn.endswith(suffix))
        elif p.suffix == suffix and p.exists():
            if "/doctype/" in p.resolve().as_posix():
                candidates.append(p)

    seen: set[Path] = set()
    for path in sorted(candidates, key=lambda q: (q.is_symlink(), str(q))):
        target = path.resolve()
        if target in seen:
            continue
        seen.add(target)
        yield path


def _sibling_json(py_path: Path) -> Path | None:
    json_path = py_path.with_suffix(".json")
    return json_path if json_path.exists() else None


def is_child_doctype_json(json_path: Path) -> bool:
    """True if `json_path` is a DocType definition with `"istable": 1`."""
    try:
        data = json.loads(json_path.read_text())
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    return data.get("doctype") == "DocType" and data.get("istable") == 1


def find_validate_defs(py_path: Path) -> list[tuple[int, bool]]:
    """Return `(lineno, exempt)` for each `def validate(self, ...)` directly in a
    class body of `py_path` (nested functions, e.g. a local helper named
    `validate` inside some other method, do not count -- only a real controller
    method does)."""
    try:
        source = py_path.read_text()
        tree = ast.parse(source, filename=str(py_path))
    except (SyntaxError, OSError, UnicodeDecodeError):
        return []
    lines = source.splitlines()
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for item in node.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if item.name != "validate":
                continue
            args = item.args.args
            if not args or args[0].arg != "self":
                continue
            line = lines[item.lineno - 1] if 0 <= item.lineno - 1 < len(lines) else ""
            hits.append((item.lineno, EXEMPT_MARKER in line))
    return hits


def census(paths: list[str]) -> list[tuple[str, int]]:
    """[(relpath, lineno), ...] for every non-exempt `def validate` on an
    `istable: 1` controller under `paths`."""
    findings = []
    for py_path in _iter_doctype_files(paths, ".py"):
        json_path = _sibling_json(py_path)
        if not json_path or not is_child_doctype_json(json_path):
            continue
        for lineno, exempt in find_validate_defs(py_path):
            if exempt:
                continue
            findings.append((_rel(py_path), lineno))
    return findings


def _form_script_json(js_path: Path) -> Path | None:
    """The DocType JSON whose form (or list/kanban/calendar/tree view) `js_path` scripts."""
    stems = [js_path.stem] + [
        js_path.stem.removesuffix(s) for s in VIEW_SCRIPT_SUFFIXES if js_path.stem.endswith(s)
    ]
    candidates = (js_path.with_name(f"{stem}.json") for stem in stems)
    return next((path for path in candidates if path.exists()), None)


def has_form_script_code(source: str) -> bool:
    """False for an empty file, comments only, or Frappe's untouched boilerplate."""
    return bool(EMPTY_FORM_REGISTRATION.sub("", JS_COMMENT.sub("", source)).strip())


def form_script_census(paths: list[str]) -> list[str]:
    """[relpath, ...] for every form script with code beside an `istable: 1` DocType."""
    findings = []
    for js_path in _iter_doctype_files(paths, ".js"):
        json_path = _form_script_json(js_path)
        if json_path and is_child_doctype_json(json_path) and has_form_script_code(js_path.read_text()):
            findings.append(_rel(js_path))
    return findings


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "files", nargs="*", help="Specific files to check (pre-commit passes the touched files)"
    )
    args = parser.parse_args(argv)

    if args.files:
        paths = [f for f in args.files if "/doctype/" in Path(f).as_posix()]
        if not paths:
            return 0
    else:
        paths = SCAN_ROOTS

    findings = census(paths)
    if findings:
        print(
            "Child DocType Validate Guard: def validate() on an \"istable\": 1 controller "
            "is DEAD CODE on the parent.append()+parent.save() path (see #596)."
        )
        print(
            "Move the rule into the PARENT's validate(), iterating the child table there, "
            "or delete it if the rule is already enforced elsewhere. If this class IS saved "
            "standalone somewhere (grep for frappe.get_doc(\"<ThisDocType>\", ...) followed "
            "by .save()), validate() DOES run there -- keep it and exempt the line instead."
        )
        print(
            f'Deliberate exception: `def validate(self):  # {EXEMPT_MARKER} <reason>`\n'
        )
        for rel, lineno in findings:
            print(f"  {rel}:{lineno}")

    scripts = form_script_census(paths)
    if scripts:
        print(
            'Child DocType Form Script Guard: Frappe never serves the form script of an "istable": 1 '
            "DocType, so this code cannot run (see #4755). Move the events that are wanted to the "
            'PARENT\'s form script, as frappe.ui.form.on("<Child DocType>", {...}), and delete the file:'
        )
        for rel in scripts:
            print(f"  {rel}")

    return 1 if findings or scripts else 0


if __name__ == "__main__":
    sys.exit(main())
