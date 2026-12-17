#!/usr/bin/env python3
"""Ratchet: a test must not assert ``docstatus == 1`` on a Journal Entry or
Payment Entry without also looking at the GL Entry rows (#382).

``docstatus == 1`` does not mean a document posted. Frappe's ``save()`` runs
``db_update()`` BEFORE ``run_post_save_methods()`` (which runs ``on_submit``,
where the ledger is written), so a submit that raised has already written
``docstatus=1``. Measured in #382: a JE debiting a group account leaves
``docstatus=1`` with one orphan GL row; the docstatus is identical to a
successful post. The sound assertion counts AND balances GL rows.

DETECTION RULE (deliberately the narrowest the issue's examples support).
The unit of analysis is one OUTERMOST function (a test method or module-level
function, nested defs included). A unit is a finding when ALL hold:

1. it asserts ``docstatus == 1``: ``assertEqual/assertEquals/assertIs/
   assertTrue`` or ``assert`` over a comparison of 1 with ``<x>.docstatus``,
   ``<x>["docstatus"]``, or a ``get_value/get_cached_value/get`` call naming
   the string "docstatus" (either operand order). For ``get_value``/
   ``get_cached_value`` a CONSTANT first argument is the doctype and must be
   Journal Entry or Payment Entry (a Bank Transaction has no ledger); a
   non-constant or missing doctype stays in scope; ``.get("docstatus")`` keys on
   the field name (its first argument is the key, not a doctype). Attribute
   forms such as ``bt.docstatus`` cannot know their doctype, so they stay
   unit-scoped (rule 2) -- an asymmetry, not an oversight;
2. the same unit contains the string constant "Journal Entry" or
   "Payment Entry" (that is how "on a JE/PE" is established; a JE reached only
   through a helper that never names the doctype in this unit is NOT seen);
3. the same unit has NO GL check: neither a string constant containing
   "GL Entry" nor any name/attribute/call whose identifier contains
   "gl_entr" (case-insensitive).

A GL check in another method, in setUp, or in a helper whose name lacks
"gl_entr" does not count. This is mechanical: it does not verify that the GL
assertion counts and balances, only that GL rows are consulted at all.

Baseline keys are ``file::Class.method`` (no line numbers, so unrelated edits
do not churn them; several assertions in one unit are one key). The baseline
may only shrink: a new finding fails, and a baseline entry that no longer
matches also fails so the file is shrunk when a unit is fixed.

Usage:
    python scripts/validation/docstatus_without_gl_validator.py            # check
    python scripts/validation/docstatus_without_gl_validator.py --report
    python scripts/validation/docstatus_without_gl_validator.py --update-baseline

Exit: 0 clean; 1 new finding / stale baseline entry / unparsable file; 2 usage.
"""

import argparse
import os
import sys
from ast import (
    Assert,
    Assign,
    AsyncFunctionDef,
    Attribute,
    Call,
    ClassDef,
    Compare,
    Constant,
    Dict,
    Eq,
    FunctionDef,
    Gt,
    GtE,
    List,
    ListComp,
    Lt,
    LtE,
    Name,
    NotEq,
    Set,
    SetComp,
    Store,
    Subscript,
    Tuple,
    parse,
    walk,
)
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCAN_ROOT = REPO_ROOT / "verenigingen"
DEFAULT_BASELINE = REPO_ROOT / "scripts" / "validation" / "docstatus_without_gl_baseline.txt"

LEDGER_DOCTYPES = {"Journal Entry", "Payment Entry"}
ASSERT_CALLS = {"assertEqual", "assertEquals", "assertIs", "assertTrue"}
# Two-operand inequality asserts, as the comparison they stand for (``assertGreater(a, b)`` is ``a > b``).
ORDER_ASSERTS = {
    "assertGreater": Gt,
    "assertGreaterEqual": GtE,
    "assertLess": Lt,
    "assertLessEqual": LtE,
    "assertNotEqual": NotEq,
}
# A name bound to one of these calls (with a docstatus 1 filter) stands for "the submitted rows".
QUERY_CALLS = {"count", "get_all", "get_list"}
_FLIP = {Gt: Lt, GtE: LtE, Lt: Gt, LtE: GtE, Eq: Eq, NotEq: NotEq}
_MAX_RESOLVE_DEPTH = 2
VALUE_GETTERS = {"get_value", "get_cached_value", "get"}
SKIP_DIRS = {"node_modules", "__pycache__", ".git"}


def _is_test_file_dsgl(rel: Path) -> bool:
    return rel.name.startswith("test_") or "tests" in rel.parts


def _iter_test_files_dsgl(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            if name.endswith(".py") and _is_test_file_dsgl(path.relative_to(root)):
                yield path


def _is_docstatus_expr(node) -> bool:
    if isinstance(node, Attribute):
        return node.attr == "docstatus"
    if isinstance(node, Subscript):
        return isinstance(node.slice, Constant) and node.slice.value == "docstatus"
    if isinstance(node, Call):
        func = node.func
        name = func.attr if isinstance(func, Attribute) else getattr(func, "id", None)
        return (
            name in VALUE_GETTERS
            and any(isinstance(a, Constant) and a.value == "docstatus" for a in node.args)
            and (name == "get" or _getter_doctype_is_ledger(node))
        )
    return False


def _getter_doctype_is_ledger(call) -> bool:
    """A ``get_value("<DocType>", ...)`` assertion is about that doctype: a Bank Transaction's
    docstatus has no ledger. A non-constant or absent doctype stays in scope (unit rule)."""
    first = call.args[0] if call.args else None
    if isinstance(first, Constant) and isinstance(first.value, str):
        return first.value in LEDGER_DOCTYPES
    return True


def _is_one(node) -> bool:
    return isinstance(node, Constant) and node.value == 1 and not isinstance(node.value, bool)


def _is_all_ones_list(node) -> bool:
    return isinstance(node, List) and bool(node.elts) and all(_is_one(e) for e in node.elts)


def _is_all_ones_set(node) -> bool:
    return isinstance(node, Set) and bool(node.elts) and all(_is_one(e) for e in node.elts)


def _is_docstatus_listcomp(node) -> bool:
    """``[p.docstatus for p in pes]`` -- the docstatus of every row."""
    return isinstance(node, ListComp) and _is_docstatus_expr(node.elt)


def _is_docstatus_setcomp(node) -> bool:
    """``{p.docstatus for p in pes}`` -- the distinct docstatuses."""
    return isinstance(node, SetComp) and _is_docstatus_expr(node.elt)


def _is_int_const(node) -> bool:
    return isinstance(node, Constant) and isinstance(node.value, int) and not isinstance(node.value, bool)


def _operand_has_one(node) -> bool:
    """``1``, or a literal list/tuple/set that contains 1 (the operand of an ``in`` filter)."""
    if isinstance(node, (List, Tuple, Set)):
        return any(_is_one(e) for e in node.elts)
    return _is_one(node)


def _filter_value_has_one(node) -> bool:
    """The value of a ``"docstatus"`` filter key: ``1``, ``["=", 1]`` or ``["in", [1, 2]]``."""
    if isinstance(node, (List, Tuple)) and len(node.elts) == 2:
        op, operand = node.elts
        return isinstance(op, Constant) and op.value in ("=", "in") and _operand_has_one(operand)
    return _is_one(node)


def _list_form_filter_has_one(node) -> bool:
    """``["docstatus", "=", 1]`` / ``["docstatus", 1]`` / ``["Payment Entry", "docstatus", "in", [1]]``."""
    if not isinstance(node, (List, Tuple)):
        return False
    for i, e in enumerate(node.elts):
        if isinstance(e, Constant) and e.value == "docstatus":
            rest = node.elts[i + 1 :]
            if len(rest) == 1:
                return _is_one(rest[0])
            return len(rest) == 2 and _filter_value_has_one(List(elts=rest))
    return False


def _docstatus_one_filter(node, env, depth=_MAX_RESOLVE_DEPTH) -> bool:
    """Does this expression, used as a filter, select docstatus 1 rows? A dict, ``dict(docstatus=1)``,
    a list of ``[field, op, value]`` triples, or a name bound once to one of those."""
    if isinstance(node, Name):
        bound = env.get(node.id)
        return depth > 0 and bound is not None and _docstatus_one_filter(bound, env, depth - 1)
    if isinstance(node, Dict):
        return any(
            isinstance(k, Constant) and k.value == "docstatus" and _filter_value_has_one(v)
            for k, v in zip(node.keys, node.values)
        )
    if isinstance(node, Call) and _call_name_dsgl(node) == "dict":
        return any(k.arg == "docstatus" and _filter_value_has_one(k.value) for k in node.keywords)
    if isinstance(node, List):
        return any(_list_form_filter_has_one(e) for e in node.elts)
    return False


def _is_docstatus_filter_call(node, env) -> bool:
    """``frappe.db.count("Payment Entry", {..., "docstatus": 1})`` (or ``filters=``). As for
    ``get_value``, a constant first argument is the doctype and must be a ledger one."""
    if not isinstance(node, Call):
        return False
    values = list(node.args) + [k.value for k in node.keywords]
    return any(_docstatus_one_filter(v, env) for v in values) and _getter_doctype_is_ledger(node)


def _counts_docstatus_one_rows(node, env) -> bool:
    if any(_is_docstatus_filter_call(n, env) for n in walk(node)):
        return True
    return _held_docstatus_one_rows(node, env)


def _held_docstatus_one_rows(node, env) -> bool:
    """The simple variable case: the operand is a name, or ``len(name)``, and that name was
    assigned ONCE in this unit from a count/get_all/get_list call with a docstatus 1 filter.
    Anything further (attributes of the rows, helpers, reassignment) is deliberately not followed."""
    if isinstance(node, Call) and _call_name_dsgl(node) == "len" and len(node.args) == 1:
        node = node.args[0]
    bound = env.get(node.id) if isinstance(node, Name) else None
    return bound is not None and any(
        isinstance(n, Call) and _call_name_dsgl(n) in QUERY_CALLS and _is_docstatus_filter_call(n, env)
        for n in walk(bound)
    )


def _implies_rows_exist(op, const) -> bool:
    """With the count on the left: ``count <op> const`` can only hold if some row exists."""
    if not _is_int_const(const):
        return False
    c = const.value
    return (
        (op is Eq and c > 0) or (op is Gt and c >= 0) or (op is GtE and c >= 1) or (op is NotEq and c == 0)
    )


def _pair_is_docstatus_one(left, right, op=Eq, env=None) -> bool:
    env = env or {}
    if op is Eq and (
        (_is_docstatus_expr(left) and _is_one(right))
        or (_is_docstatus_expr(right) and _is_one(left))
        or (_is_docstatus_listcomp(left) and _is_all_ones_list(right))
        or (_is_docstatus_listcomp(right) and _is_all_ones_list(left))
        or (_is_docstatus_setcomp(left) and _is_all_ones_set(right))
        or (_is_docstatus_setcomp(right) and _is_all_ones_set(left))
    ):
        return True
    # "N rows exist with docstatus 1": a count of 0 (or an upper bound) asserts NO submitted entry.
    return (_counts_docstatus_one_rows(left, env) and _implies_rows_exist(op, right)) or (
        _counts_docstatus_one_rows(right, env) and _implies_rows_exist(_FLIP[op], left)
    )


_COMPARE_OPS = {Eq, NotEq, Gt, GtE, Lt, LtE}


def _compare_is_docstatus_one(node, env) -> bool:
    return (
        isinstance(node, Compare)
        and len(node.ops) == 1
        and type(node.ops[0]) in _COMPARE_OPS
        and _pair_is_docstatus_one(node.left, node.comparators[0], type(node.ops[0]), env)
    )


def _call_name_dsgl(node: Call):
    func = node.func
    return func.attr if isinstance(func, Attribute) else getattr(func, "id", None)


def _single_assignments(unit) -> dict:
    """Names bound exactly once in the unit, by a plain ``name = <value>``: name -> value node."""
    stores: dict = {}
    for n in walk(unit):
        if isinstance(n, Name) and isinstance(n.ctx, Store):
            stores[n.id] = stores.get(n.id, 0) + 1
    return {
        n.targets[0].id: n.value
        for n in walk(unit)
        if isinstance(n, Assign)
        and len(n.targets) == 1
        and isinstance(n.targets[0], Name)
        and stores.get(n.targets[0].id) == 1
    }


def _asserts_docstatus_one(unit) -> list:
    """Line numbers of every docstatus == 1 assertion in the unit."""
    lines = []
    env = _single_assignments(unit)
    for node in walk(unit):
        if isinstance(node, Assert):
            if any(_compare_is_docstatus_one(n, env) for n in walk(node.test)):
                lines.append(node.lineno)
        elif isinstance(node, Call) and _call_name_dsgl(node) in ASSERT_CALLS | set(ORDER_ASSERTS):
            name = _call_name_dsgl(node)
            op = ORDER_ASSERTS.get(name, Eq)
            if len(node.args) >= 2 and _pair_is_docstatus_one(node.args[0], node.args[1], op, env):
                lines.append(node.lineno)
            elif name in ASSERT_CALLS and any(_compare_is_docstatus_one(a, env) for a in node.args[:1]):
                lines.append(node.lineno)
    return lines


def _names_ledger_doctype(unit) -> bool:
    return any(isinstance(n, Constant) and n.value in LEDGER_DOCTYPES for n in walk(unit))


def _checks_gl(unit) -> bool:
    for n in walk(unit):
        if isinstance(n, Constant) and isinstance(n.value, str) and "GL Entry" in n.value:
            return True
        ident = n.id if isinstance(n, Name) else n.attr if isinstance(n, Attribute) else None
        if ident is None and isinstance(n, (FunctionDef, AsyncFunctionDef)):
            ident = n.name
        if ident and "gl_entr" in ident.lower():
            return True
    return False


@dataclass
class Finding:
    file: str
    unit: str
    lineno: int  # first docstatus == 1 assertion; not part of the key

    def key(self) -> str:
        return f"{self.file}::{self.unit}"


def _outermost_units(tree):
    """Yield (qualified name, node) for each outermost function."""
    for node in tree.body:
        if isinstance(node, (FunctionDef, AsyncFunctionDef)):
            yield node.name, node
        elif isinstance(node, ClassDef):
            yield from _class_units(node, node.name)


def _class_units(cls, prefix):
    for item in cls.body:
        if isinstance(item, (FunctionDef, AsyncFunctionDef)):
            yield f"{prefix}.{item.name}", item
        elif isinstance(item, ClassDef):
            yield from _class_units(item, f"{prefix}.{item.name}")


def find_findings(root: Path = SCAN_ROOT, unscannable: list | None = None) -> list:
    findings = []
    for path in sorted(_iter_test_files_dsgl(root)):
        try:
            source = path.read_text(encoding="utf-8")
            if "docstatus" not in source:
                continue  # cheap pre-filter: no docstatus assertion is possible
            tree = parse(source, filename=str(path))
        except (SyntaxError, UnicodeDecodeError) as exc:
            if unscannable is not None:
                unscannable.append(f"{path}: {type(exc).__name__}: {exc}")
            continue
        rel = str(path.relative_to(root.parent)) if root.parent in path.parents else str(path)
        for unit_name, unit in _outermost_units(tree):
            lines = _asserts_docstatus_one(unit)
            if lines and _names_ledger_doctype(unit) and not _checks_gl(unit):
                findings.append(Finding(file=rel, unit=unit_name, lineno=min(lines)))
    findings.sort(key=lambda f: f.key())
    return findings


def _load_baseline_dsgl(path: Path) -> set:
    if not path.exists():
        return set()
    keys = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            keys.add(line.split("  #", 1)[0].strip())
    return keys


def _write_baseline_dsgl(path: Path, findings: list) -> None:
    header = [
        "# Tests asserting docstatus == 1 on a Journal Entry / Payment Entry with no",
        "# GL Entry check in the same function (#382). docstatus == 1 only proves",
        "# db_update() ran, not that the entry posted. Shrink-only: fix a unit, then",
        "# delete its line (a line that no longer matches fails the gate). Regenerate:",
        "#   python scripts/validation/docstatus_without_gl_validator.py --update-baseline",
    ]
    body = [f"{f.key()}  # docstatus-without-gl" for f in findings]
    path.write_text("\n".join(header + body) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    parser.add_argument("--update-baseline", action="store_true")
    args = parser.parse_args()

    unscannable: list = []
    findings = find_findings(root=SCAN_ROOT, unscannable=unscannable)
    if unscannable:
        print(
            "DOCSTATUS-WITHOUT-GL SCAN FAILED: could not parse "
            f"{len(set(unscannable))} file(s):\n  " + "\n  ".join(sorted(set(unscannable))),
            file=sys.stderr,
        )
        return 1

    if args.update_baseline:
        _write_baseline_dsgl(args.baseline, findings)
        print(f"Wrote {len(findings)} entries to {args.baseline}")
        return 0

    baseline = _load_baseline_dsgl(args.baseline)
    found = {f.key() for f in findings}
    new = [f for f in findings if f.key() not in baseline]
    stale = sorted(baseline - found)

    if args.report:
        print(f"Total findings: {len(findings)}")
        for f in findings:
            print(f"  [{'NEW' if f.key() not in baseline else 'baselined'}] {f.file}:{f.lineno} {f.unit}")

    if new:
        print(f"FAIL: {len(new)} NEW docstatus == 1 assertion(s) with no GL Entry check (#382):")
        for f in new:
            print(f"  {f.file}:{f.lineno} {f.unit}")
        print(
            "docstatus == 1 does not prove the entry posted. Also query GL Entry "
            "(voucher_no, is_cancelled=0): rows exist and sum(debit) == sum(credit)."
        )
        return 1
    if stale:
        print(f"FAIL: {len(stale)} baseline entr(ies) no longer match -- delete them (the baseline shrinks):")
        for k in stale:
            print(f"  {k}")
        return 1

    print(f"OK: {len(findings)} finding(s), all baselined.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
