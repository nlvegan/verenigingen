#!/usr/bin/env python3
"""API security audit used by ci.yml's required ``api-security-audit`` job (#1096, #4643).

Every function in ``verenigingen/`` and ``scripts/`` that carries ``frappe.whitelist`` is an
endpoint: module functions, document methods, nested functions, in any file. ``www``, ``tests``
and package ``__init__`` files count: they are part of the installed app, so ``frappe.get_attr``
resolves them. (It refuses ``scripts.*`` paths, since that is not an installed app, but app
modules import endpoints from there.) An endpoint without one of this app's security decorators is a finding.

Endpoints and decorators are found from the ``ast`` and matched by RESOLVED NAME, through the
module's own imports and assignments: ``from frappe import whitelist as wl`` is a whitelist
decorator, and a local ``standard_api_fake`` (or a local ``standard_api``) is not protection.
When a name has several bindings the audit fails closed: any binding that is ``frappe.whitelist``
makes an endpoint, and every binding must be a security decorator to count as protection.

Two shapes are findings because the audit cannot follow them: a decorator that does not resolve
to a name (``@REGISTRY["x"]``), and ``frappe.whitelist`` mentioned anywhere but directly as a
decorator (assigned, called on a function, put in a partial or a dict, wrapped in a helper, or
read with ``getattr``), reported as ``<indirect whitelist>``.

Under a ``tests`` directory those two shapes, and functions defined inside another function, are
not reported: tests build such probes, and a local function has no dotted path to be called by.

Findings that existed when the audit was widened are in ``api_security_audit_baseline.txt``, a
per-key ratchet: a new key, or a higher count for a key, fails; the total may only shrink.

Known to be missed (static analysis of one module at a time):
  * whitelist imported under another name from a module other than ``frappe``;
  * a direct write to ``frappe.whitelisted``, or whitelist reached through computed names;
  * files behind a symlinked directory;
  * protection replaced at run time (``globals()["critical_api"] = ...``, or an assignment to an
    attribute of the framework module).
A security decorator re-exported by another module is reported as unprotected.

Modes:
  audit              exit 1 if an endpoint without a security decorator is not in the baseline
  report             write api-security-report.json (counts over the same scan roots)
  --update-baseline  rewrite the baseline from the tree
"""
import ast
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime

SCAN_ROOTS = ("verenigingen", "scripts")
BASELINE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "api_security_audit_baseline.txt")
BASELINE_HEADER = """\
# Whitelisted endpoints that carry no security decorator, recorded when the audit began to scan
# every file (#4643). Ratchet baseline for scripts/validation/api_security_audit.py. Format:
#     <file>::<function or Class.method>::<count>
#
# UNREVIEWED, NOT APPROVED: a line here says only that the endpoint existed at that moment.
# Nobody has judged whether it is safe. Do not add lines for new endpoints; give those a security
# decorator. This file may only shrink: after a fix or a deletion, regenerate it with
#     python3 scripts/validation/api_security_audit.py --update-baseline
"""

_FRAMEWORK = "verenigingen.utils.security.api_security_framework"
SECURITY_DECORATORS = {
    f"{_FRAMEWORK}.critical_api",
    f"{_FRAMEWORK}.standard_api",
    f"{_FRAMEWORK}.high_security_api",
    f"{_FRAMEWORK}.self_service_api",
    f"{_FRAMEWORK}.api_security_framework",
    f"{_FRAMEWORK}.development_only_api",
    f"{_FRAMEWORK}.public_api",
    f"{_FRAMEWORK}.utility_api",
    f"{_FRAMEWORK}.webhook_api",
    "verenigingen.utils.security_decorators.development_only",
    "verenigingen.utils.security_decorators.require_roles",
    "verenigingen.utils.security.authorization.require_role",
    "verenigingen.utils.validation.api_validators.require_roles",
}
# A name the module binds nowhere is a NameError on import, so the endpoint cannot be dispatched.
_UNBOUND_SECURITY_NAMES = {name.rpartition(".")[2] for name in SECURITY_DECORATORS}

# Path keywords that only rank a finding in the output; they do not decide what is scanned.
HIGH_RISK_PATTERNS = [
    "payment", "sepa", "invoice", "financial", "settlement", "batch", "mandate", "sync", "audit",
]

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


class _ModuleNames:
    """Resolve an expression to the dotted name(s) it can stand for in one module.

    Bindings are collected from every scope of the file, not only the visible one: a decorator
    name that is rebound anywhere is ambiguous, and an ambiguous name is not protection.
    """

    def __init__(self, tree, module, is_package):
        self.module = module
        self.package = module if is_package else module.rpartition(".")[0]
        self.bindings = {}  # name -> [dotted name | expression to resolve | None (unknown value)]
        self.star_modules = []
        for node in ast.walk(tree):
            self._collect(node)

    def _bind(self, name, value):
        self.bindings.setdefault(name, []).append(value)

    def _collect(self, node):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.partition(".")[0]
                self._bind(alias.asname or top, alias.name if alias.asname else top)
        elif isinstance(node, ast.ImportFrom):
            source = self._import_source(node)
            for alias in node.names:
                if alias.name == "*":
                    self.star_modules.append(source)
                else:
                    self._bind(alias.asname or alias.name, f"{source}.{alias.name}")
        elif isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
            self._bind(node.name, f"{self.module}.{node.name}")
        elif isinstance(node, ast.arg):
            self._bind(node.arg, None)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            self._bind(node.name, None)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name) and node.value is not None:
                    self._bind(target.id, node.value)
                    target.is_resolved_binding = True
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            # ast.walk is breadth-first, so an Assign is seen before its own target.
            if not getattr(node, "is_resolved_binding", False):
                self._bind(node.id, None)

    def _import_source(self, node):
        if not node.level:
            return node.module
        parts = self.package.split(".")
        base = parts[: len(parts) - (node.level - 1)]
        return ".".join([*base, node.module] if node.module else base)

    def resolve(self, node, _seen=()):
        """Set of dotted names ``node`` can stand for; None in it is a value not resolved."""
        if isinstance(node, ast.Call):  # a decorator factory, or a name bound to its result
            return self.resolve(node.func, _seen)
        if isinstance(node, ast.Attribute):
            return {base and f"{base}.{node.attr}" for base in self.resolve(node.value, _seen)}
        if not isinstance(node, ast.Name) or node.id in _seen:
            return {None}
        if node.id not in self.bindings:
            return {f"{module}.{node.id}" for module in self.star_modules} or {node.id}
        names = set()
        for value in self.bindings[node.id]:
            names |= self.resolve(value, (*_seen, node.id)) if isinstance(value, ast.AST) else {value}
        return names


def _may_be_whitelist(name):
    # None is a decorator the audit cannot resolve: it might be whitelist, so fail closed. The second form is frappe (or its
    # whitelist) re-exported by a module of this app.
    return name is None or bool(re.match(r"(frappe|(verenigingen|scripts)\..*)\.whitelist$", name))


def _is_security_decorator(names):
    return all(name in SECURITY_DECORATORS or name in _UNBOUND_SECURITY_NAMES for name in names)


def _indirect_whitelist_lines(tree, names):
    """Lines that mention whitelist other than as the decorator itself."""
    direct = set()
    for node in ast.walk(tree):
        for decorator in getattr(node, "decorator_list", ()):
            direct.add(id(decorator.func if isinstance(decorator, ast.Call) else decorator))
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
            found = names.resolve(node) - {None}
            if id(node) not in direct and any(_may_be_whitelist(name) for name in found):
                lines.append(node.lineno)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
            if any(isinstance(arg, ast.Constant) and arg.value == "whitelist" for arg in node.args):
                lines.append(node.lineno)
    return lines


def find_api_endpoints(source, filepath="<module>.py"):
    """Return [(qualified_name, lineno, has_security)] for every function carrying a
    ``frappe.whitelist`` decorator. Text inside strings/comments is never a decorator, so it is
    never returned. ``filepath`` gives the module's dotted name (local and relative names)."""
    tree = ast.parse(source)
    module = os.path.splitext(filepath)[0].replace(os.sep, ".")
    is_package = module.endswith(".__init__")
    names = _ModuleNames(tree, module.removesuffix(".__init__"), is_package)
    is_test_file = any(part in ("tests", "test") for part in module.lower().split(".")[:-1])
    endpoints = []

    def visit(node, prefix, in_function):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _FUNCTIONS) and not (is_test_file and in_function):
                resolved = [names.resolve(d) for d in child.decorator_list]
                candidates = set().union(*resolved)
                if is_test_file:
                    candidates.discard(None)
                if any(_may_be_whitelist(name) for name in candidates):
                    has_security = any(_is_security_decorator(found) for found in resolved)
                    endpoints.append((prefix + child.name, child.lineno, has_security))
            scoped = isinstance(child, (*_FUNCTIONS, ast.ClassDef))
            visit(
                child,
                f"{prefix}{child.name}." if scoped else prefix,
                in_function or isinstance(child, _FUNCTIONS),
            )

    visit(tree, "", False)
    if not is_test_file:
        endpoints += [("<indirect whitelist>", line, False) for line in _indirect_whitelist_lines(tree, names)]
    return endpoints


_SKIPPED_DIR_NAMES = ("node_modules", "__pycache__")  # neither is in the repository


def iter_audit_scan_files():
    for scan_root in SCAN_ROOTS:
        for root, dirs, files in os.walk(scan_root):
            dirs[:] = sorted(d for d in dirs if d not in _SKIPPED_DIR_NAMES)
            for file in sorted(files):
                if file.endswith(".py"):
                    yield os.path.join(root, file)


def _read_endpoints(filepath):
    try:
        with open(filepath, "rb") as f:
            return find_api_endpoints(f.read(), filepath)
    # ValueError: Python 3.11 (CI) raises it for source containing a NUL byte; 3.12+ raises SyntaxError.
    except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
        return None


def find_unprotected():
    """Return (Counter of ``path::function`` without a security decorator, [unreadable paths])."""
    found, unreadable = Counter(), []
    for filepath in iter_audit_scan_files():
        endpoints = _read_endpoints(filepath)
        if endpoints is None:
            unreadable.append(filepath)
            continue
        for name, _line, has_security in endpoints:
            if not has_security:
                found[f"{filepath}::{name}"] += 1
    return found, unreadable


def _is_high_risk(key):
    path = key.partition("::")[0]
    return any(p in path.lower() for p in HIGH_RISK_PATTERNS)


def load_audit_baseline():
    baseline = Counter()
    with open(BASELINE, encoding="utf-8") as f:
        for line in f:
            if line.strip() and not line.startswith("#"):
                key, _sep, count = line.strip().rpartition("::")
                baseline[key] += int(count)
    return baseline


def run_audit():
    # A checkout missing BOTH scan roots must hard-fail rather than report
    # "0 endpoints scanned, audit passed" (#1078).
    if not any(os.path.isdir(r) for r in SCAN_ROOTS):
        print("❌ Neither scan root (verenigingen/, scripts/) was found.")
        return 1
    found, unreadable = find_unprotected()
    baseline = load_audit_baseline()
    new = sorted((found - baseline).items(), key=lambda item: (not _is_high_risk(item[0]), item[0]))
    if unreadable or new:
        print("❌ SECURITY AUDIT FAILED")
        print("=" * 70)
        # Fail closed: a file the audit cannot parse must not read as "no endpoints".
        for path in unreadable:
            print(f"  UNREADABLE: {path}")
        for key, extra in new:
            print(f"  {'HIGH-RISK' if _is_high_risk(key) else 'UNPROTECTED'}: {key} (+{extra})")
        print()
        print("These endpoints must have security decorators (@critical_api, @high_security_api, etc.),")
        print("imported from the module that defines them. Do not add them to the baseline.")
        print("Apply frappe.whitelist directly as a decorator; a decorator the audit cannot resolve is a finding.")
        return 1
    print("✅ API Security Audit Passed")
    print(f"No new endpoint without a security decorator; {found.total()} unreviewed one(s) are baselined.")
    gone = (baseline - found).total()
    if gone:
        print(f"{gone} baseline entries no longer match: run this script with --update-baseline.")
    return 0


def run_update_baseline():
    found, unreadable = find_unprotected()
    if unreadable:
        print("Refusing to write a baseline; these files cannot be read:", *unreadable, sep="\n  ")
        return 1
    with open(BASELINE, "w", encoding="utf-8") as f:
        f.write(BASELINE_HEADER + "\n")
        f.writelines(f"{key}::{count}\n" for key, count in sorted(found.items()))
    print(f"Wrote {found.total()} endpoint(s) to {BASELINE}")
    return 0


def run_report():
    report = {
        "timestamp": datetime.now().isoformat(),
        "audit_type": "api_security",
        "endpoints_scanned": 0,
        "protected_endpoints": 0,
        "unprotected_endpoints": 0,
        "high_risk_unprotected": 0,
        "details": [],
    }
    for filepath in iter_audit_scan_files():
        endpoints = _read_endpoints(filepath)
        if not endpoints:
            continue
        unprotected = sum(not has_security for _name, _line, has_security in endpoints)
        report["endpoints_scanned"] += len(endpoints)
        report["protected_endpoints"] += len(endpoints) - unprotected
        report["unprotected_endpoints"] += unprotected
        if _is_high_risk(filepath):
            report["high_risk_unprotected"] += unprotected
    report["protection_rate"] = (
        round(report["protected_endpoints"] / report["endpoints_scanned"] * 100, 1)
        if report["endpoints_scanned"] > 0
        else 100
    )
    with open("api-security-report.json", "w") as f:
        json.dump(report, f, indent=2)
    print("📈 API Security Report")
    print(f"   Endpoints scanned: {report['endpoints_scanned']}")
    print(f"   Protected: {report['protected_endpoints']}")
    print(f"   Protection rate: {report['protection_rate']}%")
    return 0


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "audit"
    sys.exit({"audit": run_audit, "report": run_report, "--update-baseline": run_update_baseline}[mode]())
