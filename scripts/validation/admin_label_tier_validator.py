#!/usr/bin/env python3
"""Ratchet: an endpoint labelled operation_type=ADMIN must not sit below the CRITICAL tier (#2774).

`high_security_api` hardcodes SecurityLevel.HIGH, and the HIGH tier admits Verenigingen Staff, so
`operation_type=ADMIN` there is a label, not a gate (the sibling of #2753's `standard_api(ADMIN)`,
which tests/security/test_admin_label_is_a_gate_2753.py pins). This scan finds every def decorated:

  * high_security_api(operation_type=OperationType.ADMIN)         (also aliased: `high_security_api as hs`,
                                                                  `OperationType as OT`, `m.high_security_api`)
  * api_security_framework(security_level=...HIGH, operation_type=...ADMIN)   (the direct form)

and compares them with scripts/validation/admin_label_tier_baseline.txt. A site NOT in the baseline
fails; a baseline entry that no longer matches only warns (shrinking is welcome). The baseline is keyed
by file, qualified name and decorator form, with no line numbers, so unrelated edits do not churn it.

Known limitations (what the scan cannot see; a site hidden this way is NOT in the baseline):
  * defs nested under `if` / `try` / function bodies are not walked (only module level and class bodies);
  * two defs with the same qualified name in one file collapse into one key (e.g. an if/else pair);
  * class-level constants (`class C: OP = OperationType.ADMIN`) are not resolved, only module-level ones;
  * wrapper, `functools.partial` and assignment decorators (`deco = high_security_api(...)`, then `@deco`)
    are invisible: only a direct call decorator is recognised.

Stdlib only. Usage:  python scripts/validation/admin_label_tier_validator.py [--update-baseline]
"""
import argparse
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "verenigingen"
BASELINE = Path(__file__).with_name("admin_label_tier_baseline.txt")


def _tail(node):
    """Last name of a Name / Attribute (`a.b.C` -> `C`), else None."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _import_aliases(tree):
    """Map local name -> real imported name (`from x import high_security_api as hs` -> hs: ...)."""
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                aliases[a.asname or a.name.split(".")[-1]] = a.name.split(".")[-1]
    return aliases


def _module_constants(tree):
    """Module-level `OP = OperationType.ADMIN` / `LEVEL = SecurityLevel.HIGH` assignments."""
    consts = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            consts[node.targets[0].id] = node.value
    return consts


def _is_member(node, member, aliases, consts):
    """True when `node` evaluates to <Enum>.<member> (attribute, bare name, or module constant)."""
    seen = 0
    while isinstance(node, ast.Name) and node.id in consts and seen < 5:
        node, seen = consts[node.id], seen + 1
    name = _tail(node)
    return name is not None and aliases.get(name, name) == member


def _decorator_form(dec, aliases, consts):
    """'high_security_api(ADMIN)', 'api_security_framework(HIGH,ADMIN)' or None."""
    if not isinstance(dec, ast.Call):
        return None
    func = aliases.get(_tail(dec.func), _tail(dec.func))
    kw = {k.arg: k.value for k in dec.keywords if k.arg}
    if func == "high_security_api":
        ops = [kw["operation_type"]] if "operation_type" in kw else dec.args[:1]
        if any(_is_member(o, "ADMIN", aliases, consts) for o in ops):
            return "high_security_api(ADMIN)"
    elif func == "api_security_framework":
        level = kw.get("security_level", dec.args[0] if dec.args else None)
        op = kw.get("operation_type", dec.args[1] if len(dec.args) > 1 else None)
        if (
            level is not None
            and op is not None
            and _is_member(level, "HIGH", aliases, consts)
            and _is_member(op, "ADMIN", aliases, consts)
        ):
            return "api_security_framework(HIGH,ADMIN)"
    return None


def _walk_defs(body, prefix=""):
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield prefix + node.name, node
        elif isinstance(node, ast.ClassDef):
            yield from _walk_defs(node.body, prefix + node.name + ".")


def scan_source(source, rel):
    """Return the set of 'path::qualname::form' keys found in `source`."""
    tree = ast.parse(source)
    aliases = _import_aliases(tree)
    consts = _module_constants(tree)
    found = set()
    for qualname, node in _walk_defs(tree.body):
        for dec in node.decorator_list:
            form = _decorator_form(dec, aliases, consts)
            if form:
                found.add(f"{rel}::{qualname}::{form}")
    return found


def scan_tree(root=ROOT):
    found = set()
    for path in sorted((root / PACKAGE).rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if "/tests/" in rel:
            continue
        try:
            found |= scan_source(path.read_text(encoding="utf-8"), rel)
        except (SyntaxError, UnicodeDecodeError):
            continue
    return found


def read_baseline(path=BASELINE):
    if not path.exists():
        return set()
    return {ln.strip() for ln in path.read_text().splitlines() if ln.strip() and not ln.startswith("#")}


HEADER = (
    "# #2774: endpoints labelled operation_type=ADMIN but gated at HIGH (Staff-reachable).\n"
    "# A NEW entry fails the ratchet; removing one (moving the endpoint to critical_api) is welcome.\n"
    "# Regenerate: python scripts/validation/admin_label_tier_validator.py --update-baseline\n"
)


def compare(found, baseline):
    return sorted(found - baseline), sorted(baseline - found)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--update-baseline",
        nargs="?",
        const=str(BASELINE),
        metavar="PATH",
        help="regenerate the baseline (default path, or PATH like harness_super_skip_validator)",
    )
    ap.add_argument("--root", type=Path, default=ROOT, help="repo root to scan (default: this repo)")
    ap.add_argument("--baseline", type=Path, default=BASELINE, help="baseline file to compare against")
    args = ap.parse_args(argv)
    found = scan_tree(args.root)
    if args.update_baseline:
        target = Path(args.update_baseline)
        target.write_text(HEADER + "\n".join(sorted(found)) + "\n")
        print(f"wrote {len(found)} entries to {target}")
        return 0
    new, gone = compare(found, read_baseline(args.baseline))
    for key in gone:
        print(f"note: baseline entry no longer present (shrunk, regenerate): {key}")
    if new:
        print("FAIL: new operation_type=ADMIN site(s) gated below CRITICAL (HIGH admits Staff). Use")
        print("critical_api(operation_type=OperationType.ADMIN), or label it with the right OperationType:")
        for key in new:
            print(f"  {key}")
        return 1
    print(f"ok: {len(found)} site(s), none new")
    return 0


if __name__ == "__main__":
    sys.exit(main())
