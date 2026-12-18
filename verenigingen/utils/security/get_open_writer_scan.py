"""Static scan: whitelisted endpoints that answer GET without being declared GET opt-ins.

``@frappe.whitelist()`` accepts GET unless ``methods=`` says otherwise, CSRF is only checked for unsafe
methods, and the session cookie is SameSite=Lax, so a cross-site top-level navigation to
``/api/method/<endpoint>?...`` runs a GET-open endpoint as the victim. Policy: every endpoint is POST-only
unless it is listed in ``GET_OPT_IN`` (reads and PSP/OAuth redirect callbacks).

This app's security decorators register POST-only by default (``PostOnlyByDefaultRegistry`` in
``frappe_whitelist_adapter.py``); ``@frappe.whitelist(methods=[...GET...])`` is the explicit opt-in. The scan
is purely syntactic: it reports ANY whitelisted function that can answer GET (explicit ``methods=`` naming GET,
or a bare ``@frappe.whitelist()`` with no security decorator and no ``methods=``) and is not in
``GET_OPT_IN``. There is no effect analysis to be blind to ``obj.method()`` calls, and no baseline to go stale.
Both roots that Frappe can dispatch from are scanned: ``verenigingen/`` and the repo-root ``scripts/``.

An explicit ``methods=`` naming every method on a secured endpoint is indistinguishable from the default
at registration and becomes POST-only; the scan reads it as GET-answering, so it is flagged either way.

Stdlib only: ``scripts/validation/get_open_writer_validator.py`` loads this file by path, with no bench.
"""

import ast
import os

SKIP_PARTS = ("tests", "patches", "node_modules", "archived_unused", "archived")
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
    "member_dashboard_api",
)
# Every endpoint that may answer GET: reads only, plus the PSP/OAuth callbacks. The registry test asserts the
# live registry equals this set, so an opt-in cannot be added (or lost) silently.
GET_OPT_IN = {
    # PSP/OAuth redirect callbacks: GET by protocol, and they persist the outcome.
    "verenigingen.verenigingen_payments.ponto.api.oauth2_callback.handle_callback",
    "verenigingen.verenigingen_payments.ponto.api.payment_callback.payment_callback",
    "verenigingen.verenigingen_payments.ponto.api.betaalverzoek_callback.payment_link_callback",
    "verenigingen.verenigingen_payments.mollie.api.webhooks.webhook_health_check",
    "verenigingen.api.dues_invoice_workflow.validate_sepa_eligibility",
    "verenigingen.api.mollie_payment.get_subscription_details",
    "verenigingen.api.sepa_health.get_sepa_health",
    "verenigingen.monitoring.zabbix_integration.get_metrics_for_zabbix",
    "verenigingen.monitoring.zabbix_integration.health_check",
    "scripts.monitoring.zabbix_integration.get_metrics_for_zabbix",
    "scripts.monitoring.zabbix_integration.health_check",
    "verenigingen.verenigingen_payments.utils.sepa_zabbix_enhanced.get_sepa_zabbix_metrics",
    "verenigingen.verenigingen_payments.utils.sepa_zabbix_enhanced.get_sepa_zabbix_discovery",
    "verenigingen.verenigingen_payments.utils.sepa_zabbix_enhanced.get_enhanced_metrics_for_zabbix",
    "verenigingen.templates.pages.my_dues_schedule.export_schedule",
    # CSV file downloads the payment dashboard opens by URL (#3748): reads of the caller's own data.
    "verenigingen.api.payment_dashboard.export_payment_history_csv",
    "verenigingen.api.payment_dashboard.export_all_financial_data",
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


def whitelisted_functions(root, pkg):
    """Yield ``(dotted_name, decorator_list)`` for every whitelisted function/method under ``root``."""
    for dirpath, _dirs, files in os.walk(root):
        if any(part in SKIP_PARTS for part in os.path.relpath(dirpath, root).split(os.sep)):
            continue
        for fname in files:
            if not fname.endswith(".py"):
                continue
            path = os.path.join(dirpath, fname)
            with open(path, encoding="utf-8", errors="replace") as handle:
                text = handle.read()
            if "whitelist" not in text:
                continue
            rel = os.path.relpath(path, root)[:-3].replace(os.sep, ".")
            if rel.endswith(".__init__"):
                rel = rel[: -len(".__init__")]
            module = pkg if rel == "__init__" else f"{pkg}.{rel}"
            try:
                tree = ast.parse(text)
            except SyntaxError:
                continue
            for node in tree.body:
                funcs = [(None, node)] if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else []
                if isinstance(node, ast.ClassDef):
                    funcs = [
                        (node.name, n)
                        for n in node.body
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    ]
                for cls, fn in funcs:
                    if any(_dotted(d).endswith("whitelist") for d in fn.decorator_list):
                        yield f"{module}.{cls + '.' if cls else ''}{fn.name}", fn.decorator_list


def find_get_open_endpoints(roots):
    """Sorted dotted names of whitelisted functions that can answer GET and are not declared opt-ins.

    ``roots`` is a list of ``(directory, package_name)`` pairs.
    """
    hits = []
    for root, pkg in roots:
        for dotted, decorators in whitelisted_functions(root, pkg):
            if answers_get(decorators) and dotted not in GET_OPT_IN:
                hits.append(dotted)
    return sorted(hits)
