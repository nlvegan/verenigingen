"""State-changing whitelisted endpoints must not answer a GET.

Frappe's ``@frappe.whitelist()`` accepts GET unless ``methods=`` says otherwise, CSRF is only checked for
unsafe methods, and the session cookie is SameSite=Lax, so a cross-site top-level navigation ran a
GET-open writer as the victim. The shared layer now registers every endpoint that carries one of this
app's security decorators POST-only (``PostOnlyByDefaultRegistry``); ``@frappe.whitelist(methods=[...])``
is the explicit opt-in (reads and PSP/OAuth redirect callbacks, ``GET_OPT_IN``).

* guard: the purely syntactic scan (``get_open_writer_scan``) finds no GET-answering endpoint outside ``GET_OPT_IN``
  in ``verenigingen/`` or the dispatchable repo-root ``scripts/``, with synthetic-tree controls so an always-empty
  scan cannot pass;
* registry: every app endpoint is POST-only unless it is in ``GET_OPT_IN``; PUT/DELETE never registered;
* dispatch (frappe.handler.execute_cmd, werkzeug request): a former GET-open writer refuses GET and
  accepts POST, an opt-in read accepts GET, a former bare endpoint refuses PUT/DELETE.

Probe shortcut: none (the refund user comes through the Treasurer role profile; the Mollie SDK object is
the only stub). Control assertions: POST reaches the stub; opt-in GET is not refused.
"""

import importlib
import json
import os
import re
import tempfile
import textwrap
from unittest.mock import MagicMock, patch

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.utils.security import get_open_writer_scan as scan

APP_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# repo-root scripts/ is on sys.path through verenigingen.pth, so scripts.<module>.<fn> is dispatchable too
SCRIPTS_ROOT = os.path.join(os.path.dirname(APP_ROOT), "scripts")
SCAN_ROOTS = [(APP_ROOT, "verenigingen"), (SCRIPTS_ROOT, "scripts")]
REFUND_CMD = "verenigingen.verenigingen_payments.mollie.api.unified_payment_api.initiate_refund"
IBAN_CMD = "verenigingen.utils.validation.iban_validator.validate_iban"
HEALTH_CMD = "verenigingen.api.sepa_health.get_sepa_health"


def _whitelisted_app_functions_w2():
    """Import every module that declares a whitelisted function; yield (dotted name, function)."""
    for root, pkg in SCAN_ROOTS:
        for dotted, _decorators in scan.whitelisted_functions(root, pkg):
            parts = dotted.split(".")
            for cut in (1, 2):  # module-level function, then Class.method
                try:
                    owner = importlib.import_module(".".join(parts[:-cut]))
                    for name in parts[-cut:]:
                        owner = getattr(owner, name)
                    yield dotted, owner
                    break
                except (ImportError, AttributeError):
                    continue
            else:
                raise AssertionError(f"cannot import {dotted}")


class TestGetOpenWritersW2(VereningingenTestCase):
    def test_every_endpoint_is_post_only_or_a_declared_get_opt_in(self):
        self.assertEqual(scan.find_get_open_endpoints(SCAN_ROOTS), [])

    def test_scan_flags_every_get_answering_endpoint_and_spares_post_only_ones(self):
        source = textwrap.dedent(
            """
            import frappe
            from synthpkg.sec import critical_api, high_security_api

            @frappe.whitelist()
            def bare_writer():
                frappe.db.commit()

            @frappe.whitelist(methods=["GET", "POST"])
            def explicit_get_reader():
                return 1

            @frappe.whitelist()
            def bare_reader():
                return 1

            @frappe.whitelist()
            def calls_a_method_on_an_object():
                client.cancel_subscription("x")

            @frappe.whitelist()
            @high_security_api()
            def decorated_writer():
                frappe.db.commit()

            @frappe.whitelist()
            @critical_api()
            def critical_writer():
                frappe.db.commit()

            @frappe.whitelist(methods=["POST"])
            def bare_post_writer():
                frappe.db.commit()

            class Doc:
                @frappe.whitelist()
                def bare_doc_method(self):
                    return 1
            """
        )
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "api"))
            with open(os.path.join(root, "api", "mod.py"), "w", encoding="utf-8") as handle:
                handle.write(source)
            hits = scan.find_get_open_endpoints([(root, "synthpkg")])
        flagged = {h.rsplit(".", 1)[1] for h in hits}
        # control rows: each wrong behaviour has a real row to find, including a call the scan cannot resolve
        self.assertEqual(
            flagged,
            {"bare_writer", "explicit_get_reader", "bare_reader", "calls_a_method_on_an_object", "bare_doc_method"},
            hits,
        )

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

    def test_post_only_link_queries_still_serve_the_link_field_search(self):
        """Link-field ``query`` functions are called in-process by ``search_widget`` after its whitelist check;
        the HTTP method is only checked for the command that was dispatched (search_widget), so POST-only
        registration of the query itself does not break the dropdowns that name it (#3980)."""
        from frappe.desk.search import search_widget

        registry = frappe.allowed_http_methods_for_whitelisted_func
        for dotted, doctype in (
            ("verenigingen.verenigingen.doctype.expulsion_report_entry.member_query"
             ".get_members_with_executed_termination", "Member"),
            ("verenigingen.verenigingen.report.chapter_members.chapter_members.get_filterable_chapters",
             "Chapter"),
        ):
            with self.subTest(query=dotted):
                self.assertEqual(list(registry[frappe.get_attr(dotted)]), ["POST"])
                frappe.set_user("Administrator")
                self.assertIsInstance(search_widget(doctype=doctype, txt="", query=dotted), (list, tuple, type(None)))

    def test_donate_retry_form_carries_the_session_csrf_token(self):
        """Render /donate as a logged-in user with a known session token, work out the value the retry form
        will actually send for ``csrf_token``, and require it to equal that token. The value is resolved the way
        the browser would: a JSON string literal is taken as is, ``frappe.csrf_token`` resolves to the value
        base.html injected. Either template spelling passes; an empty, null or missing field does not."""
        from frappe.website.serve import get_response_content

        user = self._treasurer_w2()
        original_user = frappe.session.user
        saved_request = getattr(frappe.local, "request", None)
        frappe.set_user(user)
        token = frappe.generate_hash(length=20)
        # Mock justified: Infrastructure - the session token Frappe keeps in session.data for a logged-in user
        frappe.local.session.data.csrf_token = token
        # Mock justified: Infrastructure - the request context the web server sets before rendering
        frappe.local.request = Request(EnvironBuilder(path="/donate", method="GET").get_environ())
        try:
            page = get_response_content("donate")
        finally:
            frappe.set_user(original_user)
            # Mock justified: Infrastructure - put back the request context replaced for rendering
            frappe.local.request = saved_request
        self.assertEqual(self._form_csrf_value_w2(page), token)
        self.assertIn('form.method = "POST"', page)
        self.assertNotIn("donate.retry_payment?", page, "the retry link still navigates with GET")

    @staticmethod
    def _form_csrf_value_w2(page):
        """The csrf_token the donate retry form sends, resolved from the rendered page (None if absent)."""
        field = re.search(r"^\s*csrf_token:\s*(.+?),\s*$", page, re.MULTILINE)
        if not field:
            return None
        expression = field.group(1)
        if expression.startswith("frappe.csrf_token"):
            injected = re.search(r'frappe\.csrf_token = "([^"]*)"', page)
            return injected.group(1) if injected else ""
        return json.loads(expression)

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
        saved_local = {
            name: getattr(frappe.local, name, None) for name in ("request", "form_dict", "response", "message_log")
        }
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
            for name, value in saved_local.items():
                # Mock justified: Infrastructure - put back the request-local state the dispatch replaced
                setattr(frappe.local, name, value)
        return outcome, sdk.payments.get.return_value.refunds.create.call_count
