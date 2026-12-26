"""
#4687: the invoice and organization calls must reach the versioned API (``/v2/``).

``PaymentsClient.list_payments`` has the same defect and is still unfixed: with a working URL the
payments import would book failed and expired payments as deposits (#4009).

``ResilientHTTPClient`` builds its URL with ``urljoin(base_url, endpoint)``. An endpoint
with a leading slash replaces the whole path, so ``/invoices`` was requested as
``https://api.mollie.com/invoices`` instead of ``https://api.mollie.com/v2/invoices``.

A test that stubs ``client.get`` cannot see that, so these record the final URL at the
``requests`` transport adapter. The recording adapter replaces the network adapters of the
client's session: nothing can leave the process.
"""

import json
from urllib.parse import urlsplit

import requests
from requests.adapters import BaseAdapter

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.clients.balances_client import BalancesClient
from verenigingen.verenigingen_payments.clients.invoices_client import InvoicesClient
from verenigingen.verenigingen_payments.clients.organizations_client import OrganizationsClient
from verenigingen.verenigingen_payments.clients.settlements_client import SettlementsClient


class _RecordingMollieAdapter(BaseAdapter):
    """Answers every request from memory and keeps the URL that would have been sent."""

    def __init__(self, payload):
        super().__init__()
        self.payload = payload
        self.urls = []

    def send(self, request, **kwargs):
        self.urls.append(request.url)
        response = requests.Response()
        response.status_code = 200
        response.url = request.url
        response.request = request
        response.headers["Content-Type"] = "application/hal+json"
        response._content = json.dumps(self.payload).encode()
        return response

    def close(self):
        pass


def _hal_page(key, *items):
    """One page of a Mollie list response, with no next page."""
    return {"_embedded": {key: list(items)}, "count": len(items), "_links": {"next": None}}


class TestMollieClientVersionedUrls4687(EnhancedTestCase):
    def _record(self, client_class, payload):
        # Under frappe.flags.in_test a client built without a key gets a dummy one.
        client = client_class()
        adapter = _RecordingMollieAdapter(payload)
        client.http_client.session.mount("https://", adapter)
        client.http_client.session.mount("http://", adapter)
        return client, adapter

    def _assert_requested(self, adapter, path):
        requested = [urlsplit(url) for url in adapter.urls]
        self.assertEqual(
            [f"{url.scheme}://{url.netloc}{url.path}" for url in requested],
            [f"https://api.mollie.com/v2/{path}"],
        )

    def test_get_invoice(self):
        client, adapter = self._record(InvoicesClient, {"resource": "invoice", "id": "inv_4687"})
        self.assertEqual(client.get_invoice("inv_4687").id, "inv_4687")
        self._assert_requested(adapter, "invoices/inv_4687")

    def test_list_invoices(self):
        client, adapter = self._record(InvoicesClient, _hal_page("invoices", {"id": "inv_4687"}))
        self.assertEqual([invoice.id for invoice in client.list_invoices()], ["inv_4687"])
        self._assert_requested(adapter, "invoices")

    def test_get_current_organization(self):
        client, adapter = self._record(OrganizationsClient, {"resource": "organization", "id": "org_4687"})
        self.assertEqual(client.get_current_organization().id, "org_4687")
        self._assert_requested(adapter, "organizations/me")

    def test_get_organization(self):
        client, adapter = self._record(OrganizationsClient, {"resource": "organization", "id": "org_4687"})
        self.assertEqual(client.get_organization("org_4687").id, "org_4687")
        self._assert_requested(adapter, "organizations/org_4687")

    def test_control_calls_that_always_reached_v2(self):
        """Same recorder, clients that never had the slash: green before and after the fix."""
        client, adapter = self._record(BalancesClient, {"resource": "balance", "id": "bal_4687"})
        client.get_primary_balance()
        self._assert_requested(adapter, "balances/primary")

        client, adapter = self._record(SettlementsClient, _hal_page("settlements"))
        client.get_settlements_by_date_range("2024-03-01", "2024-03-31")
        self._assert_requested(adapter, "settlements")
