"""#2237: the unrouted guest Mollie checkout page and the guest API only it used are deleted.

The page lived under ``verenigingen_payments/templates/pages/``, which Frappe does not route, so
``/mollie_checkout`` was a 404 and nothing could reach ``make_payment`` or
``get_payment_status_only`` through it; ``initiate_payment`` (guest-whitelisted) had no caller
anywhere. Maintainer ruling 2026-12-01: delete them.

The WSGI half runs a real Guest request in a subprocess (own DB connection). It carries CONTROLS
that must keep answering (``/payment_success``, ``/login``, a surviving guest endpoint), so a
broken harness cannot read as "everything is gone".

Probe shortcut (stated): the 404 for ``/mollie_checkout`` was true BEFORE this change too (the
page was never routed); what the deletion changes is that the whitelisted methods stop
dispatching, and that ``MollieSettings.get_payment_url`` (the only generator of that URL, reachable
as ``payments.utils.utils.get_checkout_url?payment_gateway=Mollie``) stops handing out a link to
a page that does not exist.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import frappe
from frappe.utils import get_bench_path

from verenigingen.patches.v2_2.remove_dead_guest_checkout_critical_operation_rules_2237 import (
    DEAD_RULES,
    execute,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.patches.test_remove_dead_chapter_board_permission_critical_operation_rules import (
    _insert_rule,
)

APP = Path(frappe.get_app_path("verenigingen"))
PAYMENTS = "verenigingen.verenigingen_payments."
DELETED_METHODS = {
    "make_payment": PAYMENTS + "templates.pages.mollie_checkout.make_payment",
    "get_payment_status_only": PAYMENTS + "templates.pages.mollie_checkout.get_payment_status_only",
    "initiate_payment": PAYMENTS + "hooks.api.initiate_payment",
}
# A guest endpoint in the same module that survives: the control for "dispatch still works".
LIVE_METHOD = PAYMENTS + "hooks.api.get_payment_methods"
CONTROL_RULE = "retry_payment"

_PROBE = r"""
import json, sys
import frappe
from werkzeug.test import Client
from werkzeug.wrappers import Response

site, deleted, live = sys.argv[1], json.loads(sys.argv[2]), sys.argv[3]
frappe.init(site=site)
from frappe.app import application
client = Client(application, Response)
headers = {"X-Frappe-Site-Name": site}
out = {"get": {}, "post": {}}
for path in ("/mollie_checkout", "/mollie_checkout?reference_doctype=Donation", "/payment_success", "/login"):
    out["get"][path] = client.get(path, headers=headers).status_code
for key, method in {**deleted, "live": live}.items():
    response = client.post("/api/method/" + method, data={"reference_doctype": "Donation",
        "reference_docname": "x", "data": "{}", "method": "mollie", "amount": 1, "reference_name": "x",
        "payer_email": "a@example.org", "payer_name": "n"}, headers=headers)
    out["post"][key] = [response.status_code, response.get_data(as_text=True)[:300]]
print("RESULT" + json.dumps(out))
"""


class TestGuestCheckoutDeleted2237(EnhancedTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        result = subprocess.run(
            [sys.executable, "-c", _PROBE, frappe.local.site, json.dumps(DELETED_METHODS), LIVE_METHOD],
            cwd=os.path.join(get_bench_path(), "sites"),
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode != 0:
            raise AssertionError(result.stdout + "\n" + result.stderr)
        line = next(x for x in result.stdout.splitlines() if x.startswith("RESULT"))
        cls.wsgi = json.loads(line[len("RESULT") :])

    # --- the route ------------------------------------------------------------------------

    def test_the_checkout_route_is_a_404_and_the_controls_are_not(self):
        for path in ("/mollie_checkout", "/mollie_checkout?reference_doctype=Donation"):
            self.assertEqual(self.wsgi["get"][path], 404, path)
        # controls: the harness really reaches a Guest site and renders pages
        self.assertEqual(self.wsgi["get"]["/payment_success"], 200)
        self.assertEqual(self.wsgi["get"]["/login"], 200)

    # --- the endpoints --------------------------------------------------------------------

    def test_no_deleted_method_dispatches_for_a_guest(self):
        for key in DELETED_METHODS:
            status, body = self.wsgi["post"][key]
            with self.subTest(method=key):
                # Frappe's answer for a dotted path it cannot resolve (417, not 404).
                self.assertEqual(status, 417, body)
                self.assertIn("Failed to get method for command " + DELETED_METHODS[key], body)
                self.assertNotIn("Payment reference not found", body)
                self.assertNotIn("Payment processing failed", body)

    def test_a_surviving_guest_endpoint_still_dispatches(self):
        """Control: a 404 above means "this method is gone", not "every method 404s"."""
        status, body = self.wsgi["post"]["live"]
        self.assertEqual(status, 200, body)
        self.assertIn("methods", body)

    def test_the_dotted_paths_do_not_resolve_and_are_not_whitelisted(self):
        for key, dotted in DELETED_METHODS.items():
            with self.subTest(method=key):
                with self.assertRaises((AttributeError, ImportError)):
                    frappe.get_attr(dotted)
        from verenigingen.verenigingen_payments.hooks import api

        self.assertNotIn("initiate_payment", {fn.__name__ for fn in frappe.whitelisted})
        self.assertIn(api.get_payment_methods, frappe.whitelisted)  # control
        self.assertIn(api.get_payment_status, frappe.whitelisted)  # control

    def test_the_source_files_are_gone(self):
        base = APP / "verenigingen_payments" / "templates"
        for rel in (
            "pages/mollie_checkout.py",
            "pages/mollie_checkout.html",
            "pages/mollie_checkout.css",
            "includes/mollie_checkout.js",
        ):
            self.assertFalse((base / rel).exists(), rel)
        self.assertTrue((base / "emails" / "sepa_mandate_created.html").is_file())  # control

    def test_mollie_settings_no_longer_generates_the_dead_url(self):
        from verenigingen.verenigingen_payments.doctype.mollie_settings.mollie_settings import MollieSettings

        self.assertFalse(hasattr(MollieSettings, "get_payment_url"))
        self.assertTrue(hasattr(MollieSettings, "get_redirect_url"))  # control: the live URL builder

    # --- the Critical Operation Rules -------------------------------------------------------

    def test_the_fixture_no_longer_ships_the_rules(self):
        fixture = APP / "fixtures" / "critical_operation_rule.json"
        names = {row["name"] for row in json.loads(fixture.read_text())}
        for name in DEAD_RULES:
            self.assertNotIn(name, names)
        self.assertIn(CONTROL_RULE, names)  # control: the scan reads real rows

    def test_execute_deletes_the_rules_and_keeps_the_control(self):
        self.assertEqual(sorted(DEAD_RULES), ["get_payment_status_only", "initiate_payment"])
        for name in (*DEAD_RULES, CONTROL_RULE):
            frappe.db.delete("Critical Operation Rule", {"name": name})
            _insert_rule(name)
        execute()
        execute()  # idempotent
        for name in DEAD_RULES:
            self.assertFalse(frappe.db.exists("Critical Operation Rule", name), name)
        self.assertTrue(frappe.db.exists("Critical Operation Rule", CONTROL_RULE))
