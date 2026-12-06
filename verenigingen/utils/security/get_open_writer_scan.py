"""Static scan: whitelisted endpoints that answer GET and change state.

``@frappe.whitelist()`` accepts GET unless ``methods=`` says otherwise, CSRF is only checked for unsafe
methods, and the session cookie is SameSite=Lax, so a cross-site top-level navigation to
``/api/method/<endpoint>?...`` runs a GET-open endpoint as the victim. A GET that reaches a commit, an
enqueue or a PSP mutation therefore changes state on a forged request.

This app's security decorators register POST-only by default (``PostOnlyByDefaultRegistry`` in
``frappe_whitelist_adapter.py``); ``@frappe.whitelist(methods=[...GET...])`` is the explicit opt-in. This
scan reports an endpoint when it can be reached with GET (explicit ``methods=`` naming GET, or a bare
``@frappe.whitelist()`` with no security decorator and no ``methods=``) AND reaches a commit / enqueue /
PSP mutation within ``DEPTH`` calls. Endpoints in ``GET_STATE_CHANGING_ALLOWLIST`` (PSP and OAuth redirect
callbacks, GET by protocol) are exempt. The baseline is EMPTY by design: nothing to go stale.

Stdlib only: ``scripts/validation/get_open_writer_validator.py`` loads this file by path, with no bench.
"""

import ast
import os
import re

DEPTH = 5
SKIP_PARTS = ("tests", "patches", "node_modules", "archived_unused")
SECURITY_DECORATORS = (
    "critical_api",
    "high_security_api",
    "standard_api",
    "self_service_api",
    "utility_api",
    "public_api",
    "webhook_api",
    "development_only_api",
    "api_security_framework",
)
# get_payments_settings commits only to create the missing singleton on first use; the audit enqueue in
# record_application_security_event runs on the refusal path only. Neither is chosen by a forged request.
LATENT_CALLEES = {"get_payments_settings", "record_application_security_event"}
PSP_MUTATOR_RX = re.compile(
    r"^(create|update|cancel|delete|revoke|refund)_?"
    r"(refund|subscription|mandate|payment|payment_link|customer|order|charge|payout)s?$"
)
# GET by protocol (browser redirect back from the PSP/bank) and they persist the outcome.
GET_STATE_CHANGING_ALLOWLIST = {
    "verenigingen.verenigingen_payments.ponto.api.oauth2_callback.handle_callback",
    "verenigingen.verenigingen_payments.ponto.api.payment_callback.payment_callback",
    "verenigingen.verenigingen_payments.ponto.api.betaalverzoek_callback.payment_link_callback",
}
# Every endpoint that may answer GET: reads only, plus the callbacks above. The registry test asserts the
# live registry equals this set, so an opt-in cannot be added (or lost) silently.
GET_OPT_IN = GET_STATE_CHANGING_ALLOWLIST | {
    "verenigingen.verenigingen_payments.mollie.api.webhooks.webhook_health_check",
    "verenigingen.api.dues_invoice_workflow.validate_sepa_eligibility",
    "verenigingen.api.mollie_payment.get_subscription_details",
    "verenigingen.api.sepa_health.get_sepa_health",
    "verenigingen.monitoring.zabbix_integration.get_metrics_for_zabbix",
    "verenigingen.monitoring.zabbix_integration.health_check",
    "verenigingen.verenigingen_payments.utils.sepa_zabbix_enhanced.get_sepa_zabbix_metrics",
    "verenigingen.verenigingen_payments.utils.sepa_zabbix_enhanced.get_sepa_zabbix_discovery",
    "verenigingen.verenigingen_payments.utils.sepa_zabbix_enhanced.get_enhanced_metrics_for_zabbix",
    "verenigingen.templates.pages.my_dues_schedule.export_schedule",
    "verenigingen.utils.security.permission_aware_open_count.get_open_count",
    "verenigingen.utils.security.core_client_permission_oracle.has_permission",
    "verenigingen.utils.security.core_client_permission_oracle.get_doc_permissions",
}


def _dotted(node):
    if isinstance(node, ast.Call):
        node = node.func
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


class _Index:
    """Lazy per-module AST + function index (only modules the walk reaches are parsed)."""

    def __init__(self, root, pkg):
        self.root, self.pkg, self.trees = root, pkg, {}

    def path_for(self, module):
        rel = module.replace(".", os.sep)[len(self.pkg) + 1 :]
        for cand in (os.path.join(self.root, rel + ".py"), os.path.join(self.root, rel, "__init__.py")):
            if os.path.exists(cand):
                return cand
        return None

    def load(self, module):
        if module not in self.trees:
            path = self.path_for(module)
            self.trees[module] = self._index(module, path) if path else None
        return self.trees[module]

    def _index(self, module, path):
        with open(path, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        funcs, imports = {}, {}
        pkg = module.split(".") if path.endswith("__init__.py") else module.split(".")[:-1]
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    base = ".".join(
                        pkg[: len(pkg) - (node.level - 1)] + ([node.module] if node.module else [])
                    )
                for alias in node.names:
                    imports[alias.asname or alias.name] = (base, alias.name)
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                funcs[node.name] = node
            elif isinstance(node, ast.ClassDef):
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        funcs[f"{node.name}.{sub.name}"] = sub
        return {"funcs": funcs, "imports": imports}


def _leaf_effect(call):
    name = _dotted(call)
    last = name.split(".")[-1]
    if name.endswith("db.commit"):
        return "commit"
    if last in ("enqueue", "enqueue_doc"):
        return "enqueue"
    if PSP_MUTATOR_RX.match(last) and name.count(".") >= 1 and not name.startswith(("frappe.", "self.")):
        return "psp"
    return None


def _callees(index, module, qual, node):
    cls = qual.split(".")[0] if "." in qual else None
    info = index.load(module)
    for call in (n for n in ast.walk(node) if isinstance(n, ast.Call)):
        if isinstance(call.func, ast.Name):
            name = call.func.id
            if name in info["funcs"]:
                yield module, name
            elif name in info["imports"]:
                yield info["imports"][name]
        elif (
            isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id in ("self", "cls")
            and cls
        ):
            yield module, f"{cls}.{call.func.attr}"


def _effects(index, module, qual, depth=DEPTH, seen=None):
    seen = seen if seen is not None else set()
    if (module, qual) in seen or qual.split(".")[-1] in LATENT_CALLEES:
        return set()
    seen.add((module, qual))
    info = index.load(module)
    node = info and info["funcs"].get(qual)
    if node is None:
        return set()
    found = {e for e in (_leaf_effect(c) for c in ast.walk(node) if isinstance(c, ast.Call)) if e}
    if depth:
        for mod2, qual2 in _callees(index, module, qual, node):
            found |= _effects(index, mod2, qual2, depth - 1, seen)
    return found


def _explicit_methods(decorators):
    """The ``methods=`` text of the whitelist decorator, or None when it names none."""
    for dec in decorators:
        if _dotted(dec).endswith("whitelist") and isinstance(dec, ast.Call):
            for kw in dec.keywords:
                if kw.arg == "methods":
                    return ast.unparse(kw.value)
    return None


def answers_get(decorators):
    methods = _explicit_methods(decorators)
    if methods is not None:
        return "GET" in methods
    return not any(_dotted(d).split(".")[-1] in SECURITY_DECORATORS for d in decorators)


def _is_dev_only(decorators):
    return any(_dotted(d).endswith("development_only_api") for d in decorators)


def find_get_open_writers(root, pkg="verenigingen"):
    """Sorted ``module.qualname [effects]`` strings for every GET-answering endpoint that changes state."""
    index, hits = _Index(root, pkg), []
    for dirpath, _dirs, files in os.walk(root):
        if any(part in SKIP_PARTS for part in os.path.relpath(dirpath, root).split(os.sep)):
            continue
        for fname in files:
            if not fname.endswith(".py"):
                continue
            path = os.path.join(dirpath, fname)
            with open(path, encoding="utf-8") as handle:
                if "whitelist" not in handle.read():
                    continue
            rel = os.path.relpath(path, root)[:-3].replace(os.sep, ".")
            module = pkg + (
                ""
                if rel == "__init__"
                else "." + (rel[: -len(".__init__")] if rel.endswith(".__init__") else rel)
            )
            for qual, node in ((index.load(module) or {"funcs": {}})["funcs"]).items():
                decs = node.decorator_list
                if not any(_dotted(d).endswith("whitelist") for d in decs):
                    continue
                if _is_dev_only(decs) or not answers_get(decs):
                    continue
                if f"{module}.{qual}" in GET_STATE_CHANGING_ALLOWLIST:
                    continue
                effects = _effects(index, module, qual)
                if effects:
                    hits.append(f"{module}.{qual} [{','.join(sorted(effects))}]")
    return sorted(hits)
