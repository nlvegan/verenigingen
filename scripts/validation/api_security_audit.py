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
A name is looked up in the scopes visible from where it is used. When it has several bindings there
the audit fails closed: any binding that is ``frappe.whitelist`` makes an endpoint, and every
binding must be a security decorator to count as protection.

Two shapes are findings because the audit cannot follow them: a decorator that does not resolve
to a name (``@REGISTRY["x"]``, a loop variable, a parameter), and ``frappe.whitelist`` mentioned
anywhere but directly as a decorator (assigned, called on a function, put in a partial or a dict,
wrapped in a helper, or read with ``getattr``), reported as ``<indirect whitelist>``.

Only the first shape has an opt-out, a comment on the decorator's own line(s), for a decorator that
you have checked can never be ``frappe.whitelist``:

    @REGISTRY["x"]  # whitelist-audit-ok: not-whitelist

It has no effect on an endpoint, or on a decorator that is an attribute called ``whitelist``. The
audit does not check the claim: the marker is there for the reviewer to see and judge.

Under a ``tests`` directory nothing inside a function is reported: tests build such probes, and a
local function has no dotted path to be called by. Module and class level count there too.

Findings that existed when the audit was widened are in ``api_security_audit_baseline.txt``, a
per-key ratchet: a new key, or a higher count for a key, fails; the total may only shrink.

Known to be missed (static analysis of one module at a time):
  * whitelist imported under another name from a module other than ``frappe``, or imported from
    another app that re-exports it;
  * an attribute that is not called ``whitelist``, of an object that is not an imported module:
    ``@self.register("x")``, ``@T.w()`` where class ``T`` imports whitelist as ``w``, a member of a
    ``SimpleNamespace``;
  * ``importlib.import_module("frappe").whitelist()``: a call stands for the function called;
  * for the same reason, ``noop = critical_api()(lambda f: f)`` counts as protection;
  * a star import that replaces a security decorator imported by name before it;
  * a decorator on a class, unless it is ``frappe.whitelist`` itself;
  * under ``tests``, a function that assigns to a ``global`` name (``global planted``);
  * a module-level test function decorated with a wrapper whose own body uses whitelist;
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
import functools
import io
import json
import os
import re
import sys
import tokenize
from collections import Counter, namedtuple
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
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
# Values that are not whitelist themselves; a whitelist inside one is an indirect mention.
_LITERALS = (ast.Constant, ast.JoinedStr, ast.List, ast.Tuple, ast.Set, ast.Dict, ast.Lambda, *_COMPREHENSIONS)

_UNKNOWN = "<unknown>"  # a value the audit cannot follow
_LITERAL = "<literal>"
_MAX_NAMES = 50  # a name that can stand for more than this is unknown

_MARKER = re.compile(r"#\s*whitelist-audit-ok\s*:\s*not-whitelist\b")

# kind: "endpoint", "indirect" (a mention of whitelist) or "unresolved" (a decorator)
Endpoint = namedtuple("Endpoint", "name line has_security kind text")


class _Scope:
    def __init__(self, kind, parent=None, name=""):
        self.kind = kind  # "module", "class", "function" or "expression" (comprehension, lambda)
        self.parent = parent
        self.path = f"{parent.path}{name}." if parent else ""
        self.in_function = kind == "function" or bool(parent and parent.in_function)
        self.bindings = {}  # name -> [dotted name | expression to resolve]
        self.global_names = set()
        self.nonlocal_names = set()


class _ModuleNames:
    """Resolve an expression to the dotted name(s) it can stand for in one module.

    Each name is looked up in the scopes visible from its use. The order of statements is not
    considered: every binding in the scope counts, so a decorator name that is rebound is ambiguous.
    """

    def __init__(self, tree, module, is_package):
        self.module = module
        self.package = module if is_package else module.rpartition(".")[0]
        self.star_modules = []
        self.scope_of = {}  # node -> the scope it is evaluated in
        self.scopes_at = {}  # path of a class or function -> its scopes (it can be defined twice)
        self._resolved = {}
        self.top = _Scope("module")
        self._visit(tree, self.top)

    def _bind(self, scope, name, value):
        if name in scope.global_names:
            self.top.bindings.setdefault(name, []).append(value)
        elif name in scope.nonlocal_names:
            while scope := scope.parent:  # any enclosing function may own it
                if scope.kind == "function":
                    scope.bindings.setdefault(name, []).append(value)
        else:
            scope.bindings.setdefault(name, []).append(value)

    def _visit(self, node, scope):
        self.scope_of[node] = scope
        if isinstance(node, (*_FUNCTIONS, ast.ClassDef, ast.Lambda)):
            self._visit_definition(node, scope)
            return
        if isinstance(node, _COMPREHENSIONS):
            scope = _Scope("expression", scope)
        elif isinstance(node, ast.Global):
            scope.global_names.update(node.names)
        elif isinstance(node, ast.Nonlocal):
            scope.nonlocal_names.update(node.names)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [target for target in targets if isinstance(target, ast.Name)]
            if node.value is not None:
                owner = scope
                while isinstance(node, ast.NamedExpr) and owner.kind == "expression":
                    owner = owner.parent
                for target in names:
                    self._bind(owner, target.id, node.value)
            for child in ast.iter_child_nodes(node):
                if child not in names:
                    self._visit(child, scope)
            return
        else:
            self._collect(node, scope)
        for child in ast.iter_child_nodes(node):
            self._visit(child, scope)

    def _visit_definition(self, node, scope):
        """Only the body (and the parameter names) belong to the new scope."""
        if isinstance(node, ast.Lambda):
            inner = _Scope("expression", scope)
        else:
            self._bind(scope, node.name, f"{self.module}.{scope.path}{node.name}")
            inner = _Scope("class" if isinstance(node, ast.ClassDef) else "function", scope, node.name)
            self.scopes_at.setdefault(inner.path, []).append(inner)
        body = set(node.body if isinstance(node.body, list) else [node.body])
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.arguments):
                for part in ast.iter_child_nodes(child):
                    if isinstance(part, ast.arg):
                        self._bind(inner, part.arg, _UNKNOWN)
                    self._visit(part, scope)
            else:
                self._visit(child, inner if child in body else scope)

    def _collect(self, node, scope):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.partition(".")[0]
                self._bind(scope, alias.asname or top, alias.name if alias.asname else top)
        elif isinstance(node, ast.ImportFrom):
            source = self._import_source(node)
            for alias in node.names:
                if alias.name == "*":
                    self.star_modules.append(source)
                else:
                    self._bind(scope, alias.asname or alias.name, f"{source}.{alias.name}")
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            self._bind(scope, node.name, _UNKNOWN)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            self._bind(scope, node.rest, _UNKNOWN)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            self._bind(scope, node.id, _UNKNOWN)

    def _import_source(self, node):
        if not node.level:
            return node.module
        parts = self.package.split(".")
        base = parts[: len(parts) - (node.level - 1)]
        return ".".join([*base, node.module] if node.module else base)

    def resolve(self, node):
        """Set of dotted names ``node`` can stand for; an unknown value is ``_UNKNOWN``."""
        if _is_getattr(node):
            attribute = node.args[1]
            if not isinstance(attribute, ast.Constant):
                return {_UNKNOWN}
            return {f"{base}.{attribute.value}" for base in self.resolve(node.args[0])}
        if isinstance(node, ast.Call):  # a decorator factory, or a name bound to its result
            return self.resolve(node.func)
        if isinstance(node, ast.Attribute):
            return {f"{base}.{node.attr}" for base in self.resolve(node.value)}
        if isinstance(node, _LITERALS):
            return {_LITERAL}
        if isinstance(node, ast.NamedExpr):
            return self.resolve(node.value)
        if isinstance(node, (ast.IfExp, ast.BoolOp)):
            options = node.values if isinstance(node, ast.BoolOp) else (node.body, node.orelse)
            return set().union(*map(self.resolve, options))
        if not isinstance(node, ast.Name):
            return {_UNKNOWN}
        return self.look_up(node.id, self.scope_of[node])

    def look_up(self, name, scope):
        if name in scope.global_names:
            scope = self.top
        key = (scope, name)
        if key not in self._resolved:
            self._resolved[key] = {_UNKNOWN}  # what a name defined through itself resolves to
            names = self._look_up(name, scope)
            self._resolved[key] = names if len(names) <= _MAX_NAMES else {_UNKNOWN}
        return self._resolved[key]

    def _look_up(self, name, scope):
        names = set()
        for value in scope.bindings.get(name, ()):
            names |= self.resolve(value) if isinstance(value, ast.AST) else {value}
        if scope is self.top:
            # A star import can also replace a name that is bound explicitly. Counted for whitelist only:
            # for any other name it would refuse every explicit security import beside a star import.
            if not names or name == "whitelist":
                names |= {f"{module}.{name}" for module in self.star_modules}
            return names or {name}
        if names and scope.kind != "class":
            return names
        outer = scope.parent
        while outer.kind == "class" and scope.kind != "expression":  # not visible from a function in it
            outer = outer.parent
        if names and not self._is_bound(name, outer):
            return names
        # A class body reads the outer name until its own is bound.
        return names | self.look_up(name, outer)

    def defines(self, dotted):
        """Whether a class or function member is only ever a ``def`` of that name in this module."""
        path, _dot, name = dotted.removeprefix(f"{self.module}.").rpartition(".")
        scopes = self.scopes_at.get(f"{path}.", ())
        return bool(scopes) and all(set(scope.bindings.get(name, ())) == {dotted} for scope in scopes)

    def _is_bound(self, name, scope):
        while scope:
            if name in scope.bindings:
                return True
            scope = scope.parent
        return bool(self.star_modules)


def _is_getattr(node):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
    )


@functools.lru_cache(maxsize=None)
def _load_module(path):
    """The names of the module (or package) at ``path``, or None if there is no readable one."""
    for filename, is_package in ((f"{path}.py", False), (os.path.join(path, "__init__.py"), True)):
        try:
            with open(filename, "rb") as f:
                module = os.path.relpath(path).replace(os.sep, ".")
                return _ModuleNames(ast.parse(f.read()), module, is_package)
        except (OSError, SyntaxError, ValueError):
            continue
    return None


def _may_be_whitelist(name, if_unknown=True, _seen=()):
    """Whether a dotted name can be ``frappe.whitelist``, also through a module of this app.
    ``if_unknown`` is the answer for an unknown value, or the ``whitelist`` attribute of one."""
    *owner, attribute = name.split(".")
    if attribute != "whitelist" or name in _seen:  # seen: a module-level definition, not an import
        return False
    if "frappe" in owner:
        return True
    if owner and owner[0] == _UNKNOWN:
        return if_unknown
    if not owner or owner[0] not in SCAN_ROOTS:
        return False
    for length in range(len(owner), 0, -1):
        names = _load_module(os.path.abspath(os.path.join(*owner[:length])))
        if names is None:
            continue
        first, *rest = [*owner[length:], attribute]
        if not names._is_bound(first, names.top):
            return bool(rest)  # rest: a submodule that cannot be read
        found = {".".join([base, *rest]) for base in names.look_up(first, names.top)}
        if rest and name in found and not names.defines(name):
            # A member of a class or function of that module, which can itself hold frappe's.
            found = found - {name} | {_UNKNOWN}
        return any(
            if_unknown if base == _UNKNOWN else _may_be_whitelist(base, if_unknown, (*_seen, name))
            for base in found
        )
    return True  # nothing to read, so fail closed


def _is_security_decorator(names):
    return all(name in SECURITY_DECORATORS or name in _UNBOUND_SECURITY_NAMES for name in names)


def _decorated_function(node, names, exempt_lines):
    """The finding or protected endpoint for a function, or None if it is neither."""
    resolved = [(decorator, names.resolve(decorator)) for decorator in node.decorator_list]
    has_security = any(_is_security_decorator(found) for _decorator, found in resolved)
    unresolved = None
    for decorator, found in resolved:
        endpoint = Endpoint(
            names.scope_of[node].path + node.name,
            decorator.lineno,
            has_security,
            "endpoint",
            f"@{ast.unparse(decorator)}",
        )
        if any(_may_be_whitelist(name) for name in found):
            return endpoint
        lines = range(decorator.lineno, decorator.end_lineno + 1)
        if _UNKNOWN in found and not unresolved and exempt_lines.isdisjoint(lines):
            unresolved = endpoint._replace(kind="unresolved")
    return unresolved


def _indirect_whitelists(names):
    """Mentions of whitelist other than as the decorator itself."""
    direct = set()
    for node in names.scope_of:
        # Only a function's: whitelist on a class is not reported anywhere else.
        for decorator in node.decorator_list if isinstance(node, _FUNCTIONS) else ():
            is_factory = isinstance(decorator, ast.Call) and not _is_getattr(decorator)
            direct.add(decorator.func if is_factory else decorator)
    for node in names.scope_of:
        is_read = isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load)
        if node not in direct and (is_read or _is_getattr(node)):
            # An unknown object's "whitelist" can be any document's or config's attribute.
            if any(_may_be_whitelist(name, if_unknown=False) for name in names.resolve(node)):
                yield node


def _marked_lines(source):
    """Lines with an opt-out comment. Tokenized, so the text inside a string does not count."""
    source = source.encode() if isinstance(source, str) else source
    if b"whitelist-audit-ok" not in source:
        return set()
    tokens = tokenize.tokenize(io.BytesIO(source).readline)
    return {t.start[0] for t in tokens if t.type == tokenize.COMMENT and _MARKER.match(t.string)}


def find_api_endpoints(source, filepath="<module>.py"):
    """Return an ``Endpoint`` for every function carrying a ``frappe.whitelist`` decorator, and for
    the two shapes the audit cannot follow. Text inside strings/comments is never a decorator, so it
    is never returned. ``filepath`` gives the module's dotted name (local and relative names)."""
    module = os.path.splitext(filepath)[0].replace(os.sep, ".")
    is_package = module.endswith(".__init__")
    names = _ModuleNames(ast.parse(source), module.removesuffix(".__init__"), is_package)
    is_test_file = any(part in ("tests", "test") for part in module.lower().split(".")[:-1])
    exempt_lines = _marked_lines(source)

    endpoints = []
    for node, scope in names.scope_of.items():
        if isinstance(node, _FUNCTIONS) and not (is_test_file and scope.in_function):
            endpoints.append(_decorated_function(node, names, exempt_lines))
    for node in _indirect_whitelists(names):
        if not (is_test_file and names.scope_of[node].in_function):
            endpoints.append(Endpoint("<indirect whitelist>", node.lineno, False, "indirect", ast.unparse(node)))
    return [endpoint for endpoint in endpoints if endpoint]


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
    """Return (Counter of ``path::function`` without a security decorator, [unreadable paths],
    {the same key: its Endpoints})."""
    found, unreadable, details = Counter(), [], {}
    for filepath in iter_audit_scan_files():
        endpoints = _read_endpoints(filepath)
        if endpoints is None:
            unreadable.append(filepath)
            continue
        for endpoint in endpoints:
            if not endpoint.has_security:
                key = f"{filepath}::{endpoint.name}"
                found[key] += 1
                details.setdefault(key, []).append(endpoint)
    return found, unreadable, details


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


_KINDS = {
    "endpoint": (
        "UNPROTECTED ENDPOINT: frappe.whitelist without a security decorator",
        "What to do: add a security decorator (@critical_api, @high_security_api, etc.), imported from\n"
        "the module that defines it.",
    ),
    "indirect": (
        "INDIRECT WHITELIST: frappe.whitelist used other than as a decorator",
        "What to do: apply frappe.whitelist directly as a decorator of a function (not of a class), so the\n"
        "audit can see the endpoint.",
    ),
    "unresolved": (
        "CANNOT RESOLVE THIS DECORATOR: it might be frappe.whitelist",
        "What to do: apply the decorator by a name that is imported or defined in the module. If that is\n"
        "not possible and it can never be frappe.whitelist, put this comment on its line, for the reviewer:\n"
        "    # whitelist-audit-ok: not-whitelist\n"
        "It is a claim the audit does not check; the reviewer must.",
    ),
}


def run_audit():
    # A checkout missing BOTH scan roots must hard-fail rather than report
    # "0 endpoints scanned, audit passed" (#1078).
    if not any(os.path.isdir(r) for r in SCAN_ROOTS):
        print("❌ Neither scan root (verenigingen/, scripts/) was found.")
        return 1
    found, unreadable, details = find_unprotected()
    baseline = load_audit_baseline()
    new = sorted((found - baseline).items(), key=lambda item: (not _is_high_risk(item[0]), item[0]))
    if unreadable or new:
        print("❌ SECURITY AUDIT FAILED")
        print("=" * 70)
        # Fail closed: a file the audit cannot parse must not read as "no endpoints".
        for path in unreadable:
            print(f"  UNREADABLE: {path}")
        for kind, (title, remedy) in _KINDS.items():
            section = [(key, extra) for key, extra in new if any(e.kind == kind for e in details[key])]
            if section:
                print(f"\n{title}")
            for key, extra in section:
                print(f"  {'HIGH-RISK' if _is_high_risk(key) else 'NEW'}: {key} (+{extra})")
                for endpoint in details[key]:
                    if endpoint.kind == kind:
                        print(f"    {key.partition('::')[0]}:{endpoint.line}: {endpoint.text}")
            if section:
                print(remedy)
        print("\nDo not add new findings to the baseline.")
        return 1
    print("✅ API Security Audit Passed")
    print(f"No new endpoint without a security decorator; {found.total()} unreviewed one(s) are baselined.")
    gone = (baseline - found).total()
    if gone:
        print(f"{gone} baseline entries no longer match: run this script with --update-baseline.")
    return 0


def run_update_baseline():
    found, unreadable, _details = find_unprotected()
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
        unprotected = sum(not endpoint.has_security for endpoint in endpoints)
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
