"""State-changing whitelisted endpoints must not answer a GET.

Frappe's ``@frappe.whitelist()`` accepts GET unless ``methods=`` says otherwise, CSRF is only checked for
unsafe methods, and the session cookie is SameSite=Lax, so a cross-site top-level navigation ran a
GET-open writer as the victim. The shared layer now registers every endpoint that carries one of this
app's security decorators POST-only (``PostOnlyByDefaultRegistry``); ``@frappe.whitelist(methods=[...])``
is the explicit opt-in (reads and PSP/OAuth redirect callbacks, ``GET_OPT_IN``).

* ratchet: static scan of the tree is empty (``get_open_writer_scan``), with synthetic-tree controls so an
  always-empty scan cannot pass;
* registry: every app endpoint is POST-only unless it is in ``GET_OPT_IN``; PUT/DELETE never registered;
* dispatch (frappe.handler.execute_cmd, werkzeug request): a former GET-open writer refuses GET and
  accepts POST, an opt-in read accepts GET, a former bare endpoint refuses PUT/DELETE.

Probe shortcut: none (the refund user comes through the Treasurer role profile; the Mollie SDK object is
the only stub). Control assertions: POST reaches the stub; opt-in GET is not refused.
"""

import ast
import importlib
import os
import tempfile
import textwrap
from unittest.mock import MagicMock, patch

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.security import get_open_writer_scan as scan

APP_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REFUND_CMD = "verenigingen.verenigingen_payments.mollie.api.unified_payment_api.initiate_refund"
IBAN_CMD = "verenigingen.utils.validation.iban_validator.validate_iban"
HEALTH_CMD = "verenigingen.api.sepa_health.get_sepa_health"


def _whitelisted_app_functions_w2():
    """Import every module that declares a whitelisted function; yield (dotted name, function)."""
    for dirpath, _dirs, files in os.walk(APP_ROOT):
        if any(p in scan.SKIP_PARTS for p in os.path.relpath(dirpath, APP_ROOT).split(os.sep)):
            continue
        for fname in files:
            path = os.path.join(dirpath, fname)
            if not fname.endswith(".py"):
                continue
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            if "whitelist" not in text:
                continue
            rel = os.path.relpath(path, os.path.dirname(APP_ROOT))[:-3].replace(os.sep, ".")
            module = rel[: -len(".__init__")] if rel.endswith(".__init__") else rel
            body = importlib.import_module(module)
            for node in ast.parse(text).body:
                targets = [(None, node)] if isinstance(node, ast.FunctionDef) else []
                if isinstance(node, ast.ClassDef):
                    targets = [(node.name, n) for n in node.body if isinstance(n, ast.FunctionDef)]
                for cls, fn in targets:
                    if any(scan._dotted(d).endswith("whitelist") for d in fn.decorator_list):
                        owner = getattr(body, cls) if cls else body
                        yield f"{module}.{(cls + '.') if cls else ''}{fn.name}", getattr(owner, fn.name)


class TestGetOpenWritersW2(VereningingenTestCase):
    def test_no_get_open_endpoint_reaches_a_commit_enqueue_or_psp_mutation(self):
        self.assertEqual(scan.find_get_open_writers(APP_ROOT), [])

    def test_scan_flags_a_get_open_writer_and_spares_post_only_ones(self):
        source = textwrap.dedent(
            """
            import frappe
            from synthpkg.sec import critical_api, high_security_api

            @frappe.whitelist()
            def bare_writer():
                frappe.db.commit()

            @frappe.whitelist(methods=["GET", "POST"])
            def explicit_get_writer():
                frappe.enqueue("x.y")

            @frappe.whitelist()
            @high_security_api()
            def decorated_writer():
                frappe.db.commit()

            @frappe.whitelist(methods=["POST"])
            def bare_post_writer():
                frappe.db.commit()

            @frappe.whitelist()
            def bare_reader():
                return 1

            @frappe.whitelist()
            def via_helper():
                return _helper()

            def _helper():
                client.cancel_subscription("x")
            """
        )
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "api"))
            with open(os.path.join(root, "api", "mod.py"), "w", encoding="utf-8") as handle:
                handle.write(source)
            hits = scan.find_get_open_writers(root, pkg="synthpkg")
        flagged = {h.split(" [")[0].rsplit(".", 1)[1] for h in hits}
        # control rows: each wrong behaviour has a real row to find
        self.assertEqual(flagged, {"bare_writer", "explicit_get_writer", "via_helper"}, hits)

    def test_registry_is_post_only_except_the_declared_get_opt_ins(self):
        registry = frappe.allowed_http_methods_for_whitelisted_func
        seen_get = set()
        for dotted, fn in _whitelisted_app_functions_w2():
            methods = set(registry[fn])
            self.assertFalse(methods & {"PUT", "DELETE"}, f"{dotted} registered for {sorted(methods)}")
            if "GET" in methods:
                seen_get.add(dotted)
        # equality both ways: no undeclared GET, and no stale opt-in naming an endpoint that lost GET
        self.assertEqual(seen_get, set(scan.GET_OPT_IN))

    def test_critical_wrapper_registers_post_only(self):
        from verenigingen.verenigingen_payments.utils.payment_services import refund_utility

        registered = frappe.allowed_http_methods_for_whitelisted_func[refund_utility.initiate_refund]
        self.assertEqual(sorted(registered), ["POST"], f"critical_api wrapper registered {registered}")

    def test_initiate_refund_refuses_a_get(self):
        user = self._treasurer_w2()
        get_outcome, get_calls = self._dispatch_w2(REFUND_CMD, "GET", user, self._refund_form_w2())
        post_outcome, post_calls = self._dispatch_w2(REFUND_CMD, "POST", user, self._refund_form_w2())
        # control first: with the same user and params, POST does reach the (stubbed) PSP
        self.assertEqual(post_calls, 1, f"POST control did not reach the stub: {post_outcome}")
        self.assertEqual(get_calls, 0, f"a GET created a Mollie refund ({get_outcome}); expected a refusal")
        self.assertTrue(get_outcome.startswith("PermissionError"), get_outcome)

    def test_an_opt_in_read_accepts_get_and_a_secured_read_refuses_it(self):
        user = self._treasurer_w2()
        opt_in, _ = self._dispatch_w2(HEALTH_CMD, "GET", user, {})
        self.assertFalse(opt_in.startswith("PermissionError"), f"opt-in read refused a GET: {opt_in}")
        form = {"iban": "NL91ABNA0417164300"}
        self.assertFalse(self._dispatch_w2(IBAN_CMD, "POST", user, form)[0].startswith("PermissionError"))
        for verb in ("GET", "PUT", "DELETE"):
            outcome, _ = self._dispatch_w2(IBAN_CMD, verb, user, form)
            self.assertTrue(outcome.startswith("PermissionError"), f"{verb} reached validate_iban: {outcome}")

    def test_donate_page_retries_through_a_post_form_not_a_url(self):
        with open(os.path.join(APP_ROOT, "templates", "pages", "donate.html"), encoding="utf-8") as handle:
            page = handle.read()
        self.assertNotIn("donate.retry_payment?", page, "the retry link still navigates with GET")
        self.assertIn('form.method = "POST"', page)
        self.assertIn("csrf_token", page)

    def _refund_form_w2(self):
        return {"payment_id": "tr_w2probe", "amount": "1.00"}

    def _treasurer_w2(self):
        """Verenigingen Treasurer role profile (clears CRITICAL/HIGH) + Accounts Manager (the refund role)."""
        email = f"trs-w2-{frappe.generate_hash(length=6)}@example.org"
        user = self.create_test_user(email, roles=["Accounts Manager"])
        user.append("role_profiles", {"role_profile": "Verenigingen Treasurer"})
        user.save()
        return email

    def _dispatch_w2(self, cmd, http_method, user, form):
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

        env = EnvironBuilder(
            path=f"/api/method/{cmd}",
            query_string=form if http_method == "GET" else None,
            data=None if http_method == "GET" else form,
            method=http_method,
        ).get_environ()
        original_user = frappe.session.user
        saved_dev = frappe.conf.get("developer_mode")
        frappe.set_user(user)
        frappe.conf["developer_mode"] = 0
        # Mock justified: Infrastructure - the request context the web server sets before execute_cmd
        frappe.local.request = Request(env)
        # Mock justified: Infrastructure - request-local form data, as the server parses the request
        frappe.local.form_dict = frappe._dict(form)
        # Mock justified: Infrastructure - request-local response reset, as the server does
        frappe.local.response = frappe._dict()
        # Mock justified: Infrastructure - request-local log reset, as the server does
        frappe.local.message_log = []
        outcome = "ok"
        try:
            # Mock justified: External API client - only the Mollie SDK object is replaced (no credentials
            # in CI); dispatch, the registry, the security wrapper, the role check and the body are real.
            with patch("frappe.get_single", side_effect=settings_with_sdk):
                try:
                    frappe.handler.execute_cmd(cmd)
                except Exception as exc:
                    outcome = f"{type(exc).__name__}: {exc}"
        finally:
            if saved_dev is None:
                frappe.conf.pop("developer_mode", None)
            else:
                frappe.conf["developer_mode"] = saved_dev
            frappe.set_user(original_user)
        return outcome, sdk.payments.get.return_value.refunds.create.call_count
