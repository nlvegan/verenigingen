"""State-changing whitelisted endpoints must not answer a GET (investigation, red on develop).

Frappe's ``@frappe.whitelist()`` accepts GET unless ``methods=`` says otherwise, CSRF is only checked
for unsafe methods, and this app's HIGH/MEDIUM/LOW/PUBLIC security profiles all list GET. A
state-changing endpoint under those profiles is therefore reachable by a cross-site top-level
navigation (SameSite=Lax cookie rides along, no CSRF check). Only ``critical_api`` (profile
``allowed_methods=["POST"]``, enforced by the wrapper) or an explicit ``methods=["POST"]`` refuses GET.

Three tests, all expected RED on develop:
* ``test_no_get_open_endpoint_reaches_a_commit_enqueue_or_psp_mutation`` - the ratchet, static AST,
  no baseline (the proposed CI form carries a shrink-only baseline; see .investigation-W2.md).
* ``test_initiate_refund_refuses_a_get`` - real dispatch (frappe.handler.execute_cmd, werkzeug GET) of the
  Mollie refund endpoint; Mollie SDK boundary stubbed. POST control proves the endpoint works.
* ``test_critical_wrapper_registers_post_only`` - the dead adapter default (Q12-11): the wrapper of a
  critical endpoint is registered in ``allowed_http_methods_for_whitelisted_func`` with ALL methods.

Probe shortcut: none. Control assertions: POST reaches the stub; a known POST-only endpoint is not flagged;
a known GET-open writer IS flagged (so the scan cannot be vacuous).
"""

import ast
import os
import re
from unittest.mock import MagicMock, patch

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.utils.base import VereningingenTestCase

APP_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PKG = "verenigingen"
SKIP_PARTS = ("tests", "patches", "node_modules", "archived_unused")
# get_payments_settings commits only to create the missing singleton; record_application_security_event
# enqueues an audit row on the refusal path only. Neither is a state change a forged request chooses.
LATENT_CALLEES = {"get_payments_settings", "record_application_security_event"}
PSP_MUTATOR_RX_W2 = re.compile(
    r"^(create|update|cancel|delete|revoke|refund)_?"
    r"(refund|subscription|mandate|payment|payment_link|customer|order|charge|payout)s?$"
)
REFUND_CMD = "verenigingen.verenigingen_payments.mollie.api.unified_payment_api.initiate_refund"


def _dotted_w2(node):
    if isinstance(node, ast.Call):
        node = node.func
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


class _TreeIndexW2:
    """Lazy per-module AST + function index (only modules the walk reaches are parsed)."""

    def __init__(self):
        self.trees = {}

    def path_for(self, module):
        rel = module.replace(".", os.sep)[len(PKG) + 1 :]
        for cand in (os.path.join(APP_ROOT, rel + ".py"), os.path.join(APP_ROOT, rel, "__init__.py")):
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
                    base = ".".join(pkg[: len(pkg) - (node.level - 1)] + ([node.module] if node.module else []))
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


def _leaf_effect_w2(call):
    name = _dotted_w2(call)
    last = name.split(".")[-1]
    if name.endswith("db.commit"):
        return "commit"
    if last == "enqueue" or last == "enqueue_doc":
        return "enqueue"
    if (
        PSP_MUTATOR_RX_W2.match(last)
        and name.count(".") >= 1
        and not name.startswith(("frappe.", "self."))
    ):
        return "psp"
    return None


def _callees_w2(index, module, qual, node):
    cls = qual.split(".")[0] if "." in qual else None
    info = index.load(module)
    for call in (n for n in ast.walk(node) if isinstance(n, ast.Call)):
        if isinstance(call.func, ast.Name):
            nm = call.func.id
            if nm in info["funcs"]:
                yield module, nm
            elif nm in info["imports"]:
                yield info["imports"][nm]
        elif (
            isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id in ("self", "cls")
            and cls
        ):
            yield module, f"{cls}.{call.func.attr}"


def _effects_w2(index, module, qual, depth=3, seen=None):
    seen = seen if seen is not None else set()
    if (module, qual) in seen or qual.split(".")[-1] in LATENT_CALLEES:
        return set()
    seen.add((module, qual))
    info = index.load(module)
    node = info and info["funcs"].get(qual)
    if node is None:
        return set()
    found = {e for e in (_leaf_effect_w2(c) for c in ast.walk(node) if isinstance(c, ast.Call)) if e}
    if depth:
        for mod2, qual2 in _callees_w2(index, module, qual, node):
            found |= _effects_w2(index, mod2, qual2, depth - 1, seen)
    return found


def _post_only_w2(decorators):
    for dec in decorators:
        name = _dotted_w2(dec)
        if name.endswith("critical_api"):
            return True
        if name.endswith("api_security_framework") and "CRITICAL" in ast.dump(dec):
            return True
        if name.endswith("whitelist") and isinstance(dec, ast.Call):
            for kw in dec.keywords:
                if kw.arg == "methods":
                    methods = ast.unparse(kw.value)
                    return "GET" not in methods
    return False


def _is_dev_only_w2(decorators):
    return any(_dotted_w2(d).endswith("development_only_api") for d in decorators)


def _get_open_writers_w2():
    index, hits = _TreeIndexW2(), []
    for dirpath, _dirs, files in os.walk(APP_ROOT):
        if any(part in SKIP_PARTS for part in os.path.relpath(dirpath, APP_ROOT).split(os.sep)):
            continue
        for fname in files:
            if not fname.endswith(".py"):
                continue
            path = os.path.join(dirpath, fname)
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            if "whitelist" not in text:
                continue
            rel = os.path.relpath(path, os.path.dirname(APP_ROOT))[:-3].replace(os.sep, ".")
            module = rel[: -len(".__init__")] if rel.endswith(".__init__") else rel
            funcs = (index.load(module) or {"funcs": {}})["funcs"]
            for qual, node in funcs.items():
                decs = node.decorator_list
                if not any(_dotted_w2(d).endswith("whitelist") for d in decs):
                    continue
                if _post_only_w2(decs) or _is_dev_only_w2(decs):
                    continue
                effects = _effects_w2(index, module, qual)
                if effects:
                    hits.append(f"{module}.{qual} [{','.join(sorted(effects))}]")
    return sorted(hits)


class TestGetOpenWritersW2(VereningingenTestCase):
    def test_no_get_open_endpoint_reaches_a_commit_enqueue_or_psp_mutation(self):
        hits = _get_open_writers_w2()
        # Controls: the scan sees a known GET-open writer and does not flag a known POST-only one.
        flagged = "\n".join(hits)
        self.assertIn("api.mollie_bulk_run_api.start_bulk_run", flagged, "scan is blind: known GET-open writer")
        self.assertNotIn("refund_utility.initiate_refund", flagged)
        self.assertEqual(
            hits,
            [],
            f"{len(hits)} whitelisted endpoints reach a commit/enqueue/PSP mutation and answer GET:\n" + flagged,
        )

    def test_initiate_refund_refuses_a_get(self):
        user = self._treasurer_w2()
        get_calls = self._dispatch_refund_w2("GET", user)
        post_calls = self._dispatch_refund_w2("POST", user)
        # control first: with the same user and params, POST does reach the (stubbed) PSP
        self.assertEqual(post_calls[1], 1, f"POST control did not reach the stub: {post_calls}")
        self.assertEqual(
            get_calls[1], 0, f"a GET created a Mollie refund ({get_calls[0]}); expected a refusal"
        )

    def test_critical_wrapper_registers_post_only(self):
        from verenigingen.verenigingen_payments.utils.payment_services import refund_utility

        registered = frappe.allowed_http_methods_for_whitelisted_func[refund_utility.initiate_refund]
        self.assertEqual(sorted(registered), ["POST"], f"critical_api wrapper registered {registered}")

    def _treasurer_w2(self):
        """Verenigingen Treasurer role profile (clears CRITICAL/HIGH) + Accounts Manager (the refund role)."""
        email = f"trs-w2-{frappe.generate_hash(length=6)}@example.org"
        user = self.create_test_user(email, roles=["Accounts Manager"])
        user.append("role_profiles", {"role_profile": "Verenigingen Treasurer"})
        user.save()
        return email

    def _dispatch_refund_w2(self, http_method, user):
        query = "payment_id=tr_w2probe&amount=1.00"
        env = EnvironBuilder(
            path=f"/api/method/{REFUND_CMD}",
            query_string=query if http_method == "GET" else None,
            data=None if http_method == "GET" else {"payment_id": "tr_w2probe", "amount": "1.00"},
            method=http_method,
        ).get_environ()
        sdk = MagicMock()
        sdk.payments.get.return_value.refunds.create.return_value = MagicMock(
            id="re_w2", amount={"value": "1.00"}
        )
        real_get_single = frappe.get_single

        def settings_with_sdk(doctype, *args, **kwargs):
            if doctype == "Mollie Settings":
                stub = MagicMock(test_secret_key="test_w2", live_secret_key="")
                stub.get_mollie_client.return_value = sdk
                return stub
            return real_get_single(doctype, *args, **kwargs)

        original_user = frappe.session.user
        saved_dev = frappe.conf.get("developer_mode")
        frappe.set_user(user)
        frappe.conf["developer_mode"] = 0
        # Mock justified: Infrastructure - the request context the web server sets before execute_cmd
        frappe.local.request = Request(env)
        # Mock justified: Infrastructure - request-local form data, as the server parses the query string
        frappe.local.form_dict = frappe._dict(payment_id="tr_w2probe", amount="1.00")
        # Mock justified: Infrastructure - request-local response reset, as the server does
        frappe.local.response = frappe._dict()
        # Mock justified: Infrastructure - request-local log reset, as the server does
        frappe.local.message_log = []
        outcome = "ok"
        try:
            # Mock justified: External API client - only the Mollie SDK object is replaced (no credentials
            # in CI); dispatch, the security wrapper, the role check and the endpoint body are real.
            with patch("frappe.get_single", side_effect=settings_with_sdk):
                try:
                    frappe.handler.execute_cmd(REFUND_CMD)
                except Exception as exc:
                    outcome = f"{type(exc).__name__}: {exc}"
        finally:
            if saved_dev is None:
                frappe.conf.pop("developer_mode", None)
            else:
                frappe.conf["developer_mode"] = saved_dev
            frappe.set_user(original_user)
        return outcome, sdk.payments.get.return_value.refunds.create.call_count
