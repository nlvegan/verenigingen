#!/usr/bin/env python3
"""Ratchet: a validation or permission decision must not read a non-field attribute of a Document.

``frappe.get_doc(dict)`` and ``doc.update(dict)`` put EVERY key of a request-supplied dict on the
document object, underscore keys included (``doc.flags`` is dropped, underscore attributes are not).
A check that reads ``getattr(doc, "_x", False)`` therefore reads something a request can set. A
shortcut belongs to server-side context: ``with server_context(NAME):`` around the legitimate save,
``in_server_context(NAME)`` in the validation (``verenigingen/utils/status_transition_guard.py``).

This scan finds, in non-test code under ``verenigingen/``:

  * ``getattr(<doc>, "_x"[, default])`` and ``hasattr(<doc>, "_x")``
  * ``<doc>.get("_x"[, default])``

where ``_x`` starts with ONE underscore and ``<doc>`` looks like a Document: ``self`` inside a class
derived from a ``*Document`` base (or defined in a ``doctype/<name>/<name>.py`` controller), or a
name that is, or ends in, one of DOC_LIKE_NAMES (``member_doc``, ``schedule``, ``batch`` ...).
Frappe's own underscore keys (``_doc_before_save``, ``_action``, ``_parent_doc``) and the standard
``_comments``/``_assign``/``_liked_by``/``_user_tags`` columns are not findings.

A finding that is not a gate (a private cache, a message suppressor, a value overwritten before it
is read) is baselined WITH a one-line reason, kept per attribute in ``REASONS`` below: a site whose
attribute has no reason there is refused at ``--update-baseline``, so a new gate cannot be recorded
silently. Baseline lines are ``path::qualname::kind(_attr)  # reason`` (no line numbers, so unrelated
edits do not churn it). A site NOT in the baseline fails; a baseline entry that no longer matches
only warns (shrinking is welcome).

Known limitations (a site hidden this way is NOT found):
  * plain attribute reads (``doc._x``) are not scanned, only getattr/hasattr/.get;
  * the doc-like test is by name, so ``thing = frappe.get_doc(...)`` then ``getattr(thing, "_x")``
    is missed; it is a heuristic, not a type check;
  * a dynamic attribute name (``getattr(doc, name)``) is not scanned: only a string literal is;
  * a chained read on a call result (``frappe.get_doc(...)._x``) is not scanned;
  * defs nested under ``if`` / ``try`` / function bodies are walked for calls but qualify by their
    enclosing top-level def or class method.

Stdlib only. Usage:  python scripts/validation/validation_context_gate_validator.py [--update-baseline]
"""
import argparse
import ast
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from admin_label_tier_validator import _tail  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "verenigingen"
BASELINE = Path(__file__).with_name("validation_context_gate_baseline.txt")

DOC_LIKE_NAMES = (
    "doc",
    "document",
    "member",
    "membership",
    "schedule",
    "batch",
    "amendment",
    "request",
    "donor",
    "volunteer",
    "chapter",
    "team",
    "invoice",
    "application",
    "termination",
)
_DOC_LIKE = re.compile(r"(^|_)(" + "|".join(DOC_LIKE_NAMES) + r")$")
# Frappe's own bookkeeping keys and the standard underscore columns: not request-defined policy.
IGNORED_ATTRS = frozenset(
    {"_doc_before_save", "_action", "_parent_doc", "_comments", "_assign", "_liked_by", "_user_tags"}
)

# One line per baselined attribute: why reading it from the document is not a gate.
REASONS = {
    "_chapter_assignment_in_progress": "forces a recompute of a display field only; set and deleted by the same method",
    "_contact_triggered_customer_save": "re-entrancy marker on frappe.local, set and read by server code only",
    "_force_duration_update": "forces a recalculation of a display string; not a skip",
    "_last_sync_hash": "skips a redundant mirror sync; no validation or permission outcome",
    "_lifetime_message_shown": "suppresses a repeated msgprint only",
    "_old_status": "assigned unconditionally in before_save before it is read, so a supplied value is overwritten",
    "_suppress_customer_messages": "suppresses a msgprint only",
    "_sync_already_done": "skips a redundant mirror sync; no validation or permission outcome",
    "_membership_type_doc": "per-document cache of a looked-up row (set by the controller itself)",
    "_pending_board_profile_syncs": "per-controller work list written by the board manager itself",
    "_pending_financial_departures": "per-controller work list written by the board manager itself",
    "_pending_volunteer_members": "work list of the import controller, written by the import itself",
    "_dues_rate_warnings": "warning list of the import controller, written by the import itself",
    "_staff_report": "problems per row for the import result, written by the import itself on the document that its job loads",
    "_joined_again": "work list for the import result, written by the import itself on the document that its job loads",
    "_left_members": "work list for the import result, written by the import itself on the document that its job loads",
    "_awaiting_termination": "work list of the import, written by the import itself on the document that its job loads by name",
    "_BACKGROUND_METHOD": "class constant naming the background method, not per-document data",
    "_parser_instance": "private cache of the import helper",
    "_meta_queries_optimized": "marks that a read optimisation already ran on this object; no validation outcome",
    "_child_tables_optimized": "marks that a read optimisation already ran on this object; no validation outcome",
    "_fetch_fields_optimized": "marks that a read optimisation already ran on this object; no validation outcome",
    "_link_fields_optimized": "marks that a read optimisation already ran on this object; no validation outcome",
    "_account_group_mappings": "private cache of the migration controller",
    "_account_migration_service": "private cache of the migration controller",
    "_batch_log": "append-only log of the retry-batch controller",
    "_cache_verified": "private flag of the setup controller",
    "_created_indexes": "private list of the setup controller",
    "_data_quality_service": "private cache of the migration controller",
    "_error_logger": "private cache of the migration controller",
    "_file_content": "private cache of the log controller",
    "_group_accounts": "private cache of the migration controller",
    "_indexes_created": "private flag of the setup controller",
    "_ledger_id_mapping": "private cache of the migration controller",
    "_team_member_changes_processed": "re-entrancy marker set by the team controller's own on_update",
    "_validator_instance": "private cache of the import controller",
    "_MijnroodCSVImport__parser": "private name-mangled cache of the import controller",
    "_MijnroodCSVImport__validator": "private name-mangled cache of the import controller",
}


def _is_doc_class(node, rel):
    for base in node.bases:
        tail = _tail(base) or ""
        if tail.endswith("Document") or tail in ("WebsiteGenerator", "NestedSet"):
            return True
    parts = rel.split("/")
    return len(parts) >= 3 and parts[-3] == "doctype" and parts[-2] == Path(parts[-1]).stem


def _doc_like(expr, in_doc_class):
    if isinstance(expr, ast.Name):
        if expr.id == "self":
            return in_doc_class
        return bool(_DOC_LIKE.search(expr.id))
    if isinstance(expr, ast.Attribute):
        if expr.attr == "flags" or _tail(expr.value) in ("frappe", "local", "flags"):
            return False
        return bool(_DOC_LIKE.search(expr.attr))
    return False


def _single_underscore(value):
    return isinstance(value, str) and value.startswith("_") and not value.startswith("__")


def _attr_of(call):
    """(kind, attribute name, doc expression) for a gate-shaped call, else None."""
    fn = call.func
    if isinstance(fn, ast.Name) and fn.id in ("getattr", "hasattr") and len(call.args) >= 2:
        name = call.args[1]
        if isinstance(name, ast.Constant) and isinstance(name.value, str):
            return fn.id, name.value, call.args[0]
    if isinstance(fn, ast.Attribute) and fn.attr == "get" and call.args:
        name = call.args[0]
        if isinstance(name, ast.Constant) and isinstance(name.value, str):
            return "get", name.value, fn.value
    return None


class _Scan(ast.NodeVisitor):
    def __init__(self, rel):
        self.rel = rel
        self.stack = []
        self.doc_class = []
        self.found = {}

    def visit_ClassDef(self, node):
        self.stack.append(node.name)
        self.doc_class.append(_is_doc_class(node, self.rel))
        self.generic_visit(node)
        self.doc_class.pop()
        self.stack.pop()

    def visit_FunctionDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node):
        hit = _attr_of(node)
        if hit:
            kind, attr, expr = hit
            if _single_underscore(attr) or attr.startswith("_MijnroodCSVImport__"):
                if attr not in IGNORED_ATTRS and _doc_like(expr, bool(self.doc_class and self.doc_class[-1])):
                    qual = ".".join(self.stack) or "<module>"
                    self.found[f"{self.rel}::{qual}::{kind}({attr})"] = attr
        self.generic_visit(node)


def scan_source(source, rel):
    """{key: attribute} for every gate-shaped read in one module's source."""
    scanner = _Scan(rel)
    scanner.visit(ast.parse(source))
    return scanner.found


def scan_tree(root=ROOT):
    found = {}
    package = root / PACKAGE
    for path in sorted(package.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if "/tests/" in rel or "/node_modules/" in rel or path.name.startswith("test_"):
            continue
        try:
            found.update(scan_source(path.read_text(encoding="utf-8"), rel))
        except (SyntaxError, UnicodeDecodeError):
            continue
    return found


def read_baseline(path=BASELINE):
    if not path.exists():
        return set()
    out = set()
    for line in path.read_text().splitlines():
        line = re.sub(r"\s+#.*$", "", line.strip())
        if line and not line.startswith("#"):
            out.add(line)
    return out


HEADER = (
    "# Reads of a non-field attribute of a Document in a validation/permission decision (request data can set\n"
    "# such an attribute). Each line carries the reason it is not a gate. A NEW entry fails the ratchet.\n"
    "# Regenerate: python scripts/validation/validation_context_gate_validator.py --update-baseline\n"
)


def baseline_text(found):
    missing = sorted({attr for attr in found.values() if attr not in REASONS})
    if missing:
        raise SystemExit(
            "refusing to record without a reason (add it to REASONS, or move the check to a server "
            f"context): {', '.join(missing)}"
        )
    return HEADER + "".join(f"{key}  # {REASONS[found[key]]}\n" for key in sorted(found))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--update-baseline",
        nargs="?",
        const=str(BASELINE),
        metavar="PATH",
        help="regenerate the baseline (default path, or PATH)",
    )
    ap.add_argument("--root", type=Path, default=ROOT, help="repo root to scan (default: this repo)")
    ap.add_argument("--baseline", type=Path, default=BASELINE, help="baseline file to compare against")
    args = ap.parse_args(argv)
    found = scan_tree(args.root)
    if args.update_baseline:
        target = Path(args.update_baseline)
        target.write_text(baseline_text(found))
        print(f"wrote {len(found)} entries to {target}")
        return 0
    baseline = read_baseline(args.baseline)
    new = sorted(set(found) - baseline)
    for key in sorted(baseline - set(found)):
        print(f"note: baseline entry no longer present (shrunk, regenerate): {key}")
    if new:
        print("FAIL: a validation/permission decision reads a non-field attribute of a Document.")
        print("A request can set such an attribute. Enter a server context around the legitimate save")
        print("(status_transition_guard.server_context) and read in_server_context(...) instead:")
        for key in new:
            print(f"  {key}")
        return 1
    print(f"ok: {len(found)} baselined site(s), none new")
    return 0


if __name__ == "__main__":
    sys.exit(main())
