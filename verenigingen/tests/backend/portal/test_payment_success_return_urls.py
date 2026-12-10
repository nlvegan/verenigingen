"""The URL Mollie and ING Checkout are GIVEN as the payer's return page (#1996).

Maintainer ruling 2026-11-03: until frappe/payments#192 (#1878) Mollie and ING Checkout
returns point at THIS app's ``/payment_success`` (underscore), not the payments app's
``/payment-success`` (hyphen). The hyphen page says "successfully accepted" for any outcome
and never consults our token or status checks; for ING it is a 500.

Gateway HTTP clients are stubbed at the client boundary (``client.payments.create``,
``get_client``), so these tests behave the same with and without gateway credentials.
"""

import json
import os
import subprocess
import sys
import textwrap
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import frappe
from frappe.utils import get_bench_path

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.ing_return import create_ing_order
from verenigingen.tests.support.mollie_settings import pin_mollie_test_mode
from verenigingen.utils.security.guest_return_tokens import verify_guest_return_token
from verenigingen.verenigingen_payments.doctype.mollie_settings.mollie_settings import get_mollie_settings
from verenigingen.verenigingen_payments.utils.payment_gateways import MollieGateway


class ReturnUrlCase(EnhancedTestCase):
    def _settings_with_redirect_override(self, redirect_url=None):
        """The real Mollie Settings doc, with the override set in memory only (never saved)."""
        settings = get_mollie_settings()
        settings.redirect_url = redirect_url
        return settings

    def _url_parts(self, url):
        parts = urlsplit(url)
        return parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}


class TestMollieReturnUrl(ReturnUrlCase):
    def test_default_return_url_is_the_underscore_page_with_a_valid_token(self):
        settings = self._settings_with_redirect_override()
        path, query = self._url_parts(settings.get_redirect_url("Sales Invoice", "SINV-X-1"))
        self.assertEqual(path, "/payment_success")
        self.assertEqual((query["doctype"], query["docname"]), ("Sales Invoice", "SINV-X-1"))
        self.assertTrue(
            verify_guest_return_token("payment_success", "Sales Invoice:SINV-X-1", query["token"])
        )

    def test_a_stored_redirect_url_override_still_wins(self):
        settings = self._settings_with_redirect_override("https://example.org/custom-return")
        self.assertEqual(
            settings.get_redirect_url("Sales Invoice", "SINV-X-1"), "https://example.org/custom-return"
        )

    def test_the_url_the_gateway_hands_mollie_is_the_underscore_page(self):
        """MollieGateway.process_payment is the producer for PaymentHook, payment plans and checkout."""
        # process_payment still builds a real MollieClient, which refuses at test_mode=0 (no live key); pin it
        # rather than rely on an earlier module leaving test_mode=1 (#4107).
        pin_mollie_test_mode(self, 1)
        gateway = MollieGateway.__new__(MollieGateway)
        gateway.settings = self._settings_with_redirect_override()
        gateway.client = MagicMock()
        gateway.client.payments.create.return_value = SimpleNamespace(
            id="tr_stub",
            checkout_url="https://pay.mollie.test/x",
            status="open",
            expires_at="2099-01-01T00:00:00+00:00",
        )
        # A Donation stand-in, not a Sales Invoice: MollieGateway.process_payment refuses a
        # Sales Invoice before any Mollie call until #2244 is fixed, and this test's subject is
        # the return URL, for which the doctype is incidental.
        doc = SimpleNamespace(
            doctype="Donation", name="DON-X-2", amount=12.5, currency="EUR", contact_email=""
        )
        with self.assertNoErrorLog():
            result = gateway.process_payment(doc, {})

        self.assertEqual(result["status"], "redirect_required")
        sent = gateway.client.payments.create.call_args[0][0]["redirectUrl"]
        path, query = self._url_parts(sent)
        self.assertEqual(path, "/payment_success")
        self.assertEqual((query["doctype"], query["docname"]), ("Donation", "DON-X-2"))


class TestIngReturnUrl(ReturnUrlCase):
    def test_default_return_url_is_the_underscore_page(self):
        path, _query = self._url_parts(create_ing_order(self)[1])
        self.assertEqual(path, "/payment_success")

    def test_a_stored_default_return_url_override_still_wins(self):
        _name, url = create_ing_order(self, "https://example.org/ing-back")
        self.assertEqual(url, "https://example.org/ing-back")


class TestReturnUrlOverWsgi(ReturnUrlCase):
    """The URL the gateway is given, followed by a Guest through the real WSGI app."""

    def test_guest_following_the_mollie_return_url_reaches_our_page(self):
        script = textwrap.dedent(
            f"""
            import json, uuid
            import frappe
            from urllib.parse import urlsplit

            SITE = {frappe.local.site!r}
            frappe.init(site=SITE)
            frappe.connect()
            donor = donation = None
            try:
                customers_before = frappe.db.count("Customer", {{"customer_name": ["like", "Return Probe%"]}})
                donor = frappe.get_doc({{"doctype": "Donor", "donor_name": "Return Probe", "donor_type": "Individual",
                    "donor_email": "ret." + uuid.uuid4().hex[:8] + "@example.com", "currency": "EUR"}})
                # Donor.insert would otherwise create a committed Customer and Contact this script never deletes.
                donor.flags.ignore_customer_sync = True
                donor.insert()
                donation = frappe.get_doc({{"doctype": "Donation", "donor": donor.name, "donation_date": frappe.utils.today(),
                    "amount": 10.0, "mode_of_payment": "Mollie", "status": "One-time", "donation_purpose_type": "General", "paid": 0}}).insert()
                from verenigingen.verenigingen_payments.doctype.mollie_settings.mollie_settings import get_mollie_settings
                settings = get_mollie_settings()
                settings.redirect_url = None
                given = settings.get_redirect_url("Donation", donation.name)
                parts = urlsplit(given)
                good = parts.path + "?" + parts.query
                bad = parts.path + "?doctype=Donation&docname=" + donation.name + "&token=" + "0" * 64
                frappe.db.commit()
                frappe.destroy()

                import frappe.app
                from werkzeug.test import Client
                client = Client(frappe.app.application, use_cookies=False)
                headers = {{"X-Frappe-Site-Name": SITE}}
                out = {{"given_path": parts.path}}
                for key, target in (("good", good), ("bad", bad)):
                    r = client.get(target, headers=headers)
                    out[key] = {{"status": r.status_code, "body": r.get_data(as_text=True)}}
                print("RESULT" + json.dumps(out))
            finally:
                frappe.init(site=SITE)
                frappe.connect()
                if donation:
                    frappe.delete_doc("Donation", donation.name, force=True)
                if donor:
                    frappe.delete_doc("Donor", donor.name, force=True)
                frappe.db.commit()
                print("LEFTOVER" + str(frappe.db.count("Customer", {{"customer_name": ["like", "Return Probe%"]}}) - customers_before))
                frappe.destroy()
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=os.path.join(get_bench_path(), "sites"),
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)
        out = json.loads(next(x for x in result.stdout.splitlines() if x.startswith("RESULT"))[len("RESULT"):])
        leftover = next(x for x in result.stdout.splitlines() if x.startswith("LEFTOVER"))
        # The subprocess commits its fixtures, so nothing the test drain can claim may remain.
        self.assertEqual(leftover, "LEFTOVER0")

        self.assertEqual(out["given_path"], "/payment_success")
        # Not the payments app's unconditional banner, and a real status for the proven return.
        self.assertEqual(out["good"]["status"], 200)
        self.assertNotIn("successfully accepted", out["good"]["body"])
        self.assertIn("Payment Processing", out["good"]["body"])
        # Control: a bad token must be REFUSED by our page (the hyphen page would accept it).
        self.assertEqual(out["bad"]["status"], 200)
        self.assertIn("Invalid payment reference", out["bad"]["body"])
        self.assertNotIn("successfully accepted", out["bad"]["body"])
