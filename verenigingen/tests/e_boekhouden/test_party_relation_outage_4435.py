"""#4435: an e-Boekhouden outage must not read as "relation does not exist".

``EBoekhoudenPartyResolver.fetch_relation_details`` returned None for a 404 (correct) AND for
any other status or exception, so a caller could not tell a missing relation from an outage.
It now returns None only for 404 and raises ``IncompleteMutationFetchError`` (the exception
#3896/#3923 use for the sibling fetchers) otherwise.

Fault injection: ``requests.get`` (the HTTP layer the resolver calls directly) is patched, and
the iterator's settings/session-token seam is stubbed so no credentials are needed (test sites
carry none). Everything behind that - the resolver, the Party Enrichment Queue doctype and its
controller - is real.
"""

from unittest.mock import MagicMock, patch

import frappe
import requests

from verenigingen.e_boekhouden.utils.eboekhouden_rest_client import EBoekhoudenRESTClient
from verenigingen.e_boekhouden.utils.eboekhouden_rest_iterator import (
    EBoekhoudenRESTIterator,
    IncompleteMutationFetchError,
)
from verenigingen.e_boekhouden.utils.party_resolver import EBoekhoudenPartyResolver
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class _Resp4435:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload
        self.text = ""

    def json(self):
        return self._payload


def _settings_4435():
    settings = MagicMock()
    settings.api_url = "https://api.e-boekhouden.nl"
    settings.get_password.return_value = "test_api_token"
    settings.source_application = "Test"
    return settings


def _http_stub_4435(get):
    """Patch the e-Boekhouden settings/session seam and ``requests.get`` with ``get``."""
    real_init = EBoekhoudenRESTIterator.__init__

    def init_with_settings(self, settings=None):
        real_init(self, settings=_settings_4435())

    return (
        patch.object(EBoekhoudenRESTIterator, "__init__", init_with_settings),
        patch.object(EBoekhoudenRESTIterator, "_get_session_token", return_value="tok"),
        patch.object(requests, "get", side_effect=get),
    )


class _Stubbed4435:
    def stub_http_4435(self, get):
        for p in _http_stub_4435(get):
            p.start()
            self.addCleanup(p.stop)
        self.expectErrorLog("relation")


class TestFetchRelationDetailsOutage4435(_Stubbed4435, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.resolver = EBoekhoudenPartyResolver()

    def test_non_404_failure_status_raises_instead_of_none(self):
        statuses = {"current": 500}
        self.stub_http_4435(lambda *a, **k: _Resp4435(statuses["current"]))
        for status in (500, 503, 401, 403, 400):
            with self.subTest(status=status):
                statuses["current"] = status
                with self.assertRaises(IncompleteMutationFetchError) as ctx:
                    self.resolver.fetch_relation_details("77", [])
                self.assertIn(str(status), str(ctx.exception))
                self.assertIn("77", str(ctx.exception))

    def test_timeout_raises_and_chains_the_cause(self):
        def boom(*a, **k):
            raise requests.exceptions.Timeout("read timed out")

        self.stub_http_4435(boom)
        with self.assertErrorLog("Error fetching relation 77"):
            with self.assertRaises(IncompleteMutationFetchError) as ctx:
                self.resolver.fetch_relation_details("77", [])
        self.assertIsInstance(ctx.exception.__cause__, requests.exceptions.Timeout)

    def test_missing_credentials_raise_instead_of_none(self):
        self.expectErrorLog("relation")
        with patch.object(EBoekhoudenRESTIterator, "__init__", side_effect=ValueError("API token is required")):
            with self.assertRaises(IncompleteMutationFetchError):
                self.resolver.fetch_relation_details("77", [])

    def test_404_still_means_not_found(self):
        self.stub_http_4435(lambda *a, **k: _Resp4435(404))
        debug = []
        self.assertIsNone(self.resolver.fetch_relation_details("77", debug))
        self.assertTrue(any("missing from e-boekhouden" in m for m in debug))

    def test_200_returns_the_relation(self):
        self.stub_http_4435(lambda *a, **k: _Resp4435(200, {"id": 77, "name": "Acme"}))
        self.assertEqual(self.resolver.fetch_relation_details("77", []), {"id": 77, "name": "Acme"})


class TestRelationOutageThroughCallers4435(_Stubbed4435, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.resolver = EBoekhoudenPartyResolver()

    def _queue_entry_4435(self, relation_id):
        party = self.resolver._create_provisional_party("Customer", relation_id, [])
        queue = self.resolver.add_to_enrichment_queue("Customer", party, relation_id, [])
        return party, queue

    def test_resolve_with_outage_still_creates_the_provisional_party(self):
        """Caller :116 catches the raise, so the designed 'API unavailable' path still runs."""
        self.stub_http_4435(lambda *a, **k: _Resp4435(500))
        rel = "C" + frappe.generate_hash(length=8)
        debug = []
        # The raise is caught here, so the Error Log row is the only lasting signal.
        with self.assertErrorLog("Failed to fetch relation"):
            name = self.resolver.resolve_customer(rel, debug)
        self.assertEqual(name, f"E-Boekhouden Customer {rel}")
        self.assertTrue(any("API fetch failed for relation" in m and "500" in m for m in debug))

    def test_resolve_with_outage_leaves_an_existing_party_untouched(self):
        rel = "C" + frappe.generate_hash(length=8)
        party = self.resolver._create_provisional_party("Customer", rel, [])
        self.stub_http_4435(lambda *a, **k: _Resp4435(503))
        with patch.object(EBoekhoudenPartyResolver, "_update_party_with_fresh_data") as update:
            self.assertEqual(self.resolver.resolve_customer(rel, []), party)
        update.assert_not_called()

    def test_batch_enrichment_records_the_outage_and_keeps_going(self):
        """:838 - an outage entry is Failed with its cause, and does not stop the next entry."""
        rel_down = "C" + frappe.generate_hash(length=8)
        rel_gone = "C" + frappe.generate_hash(length=8)
        _p1, q_down = self._queue_entry_4435(rel_down)
        _p2, q_gone = self._queue_entry_4435(rel_gone)
        # order_by is "priority desc, creation_date" and priority is a Select (string sort), so
        # equalise priority and order by creation_date: the outage entry must run FIRST.
        # (add_to_enrichment_queue has no production caller: #4489.)
        for q, created in ((q_down, "2000-01-01 00:00:00"), (q_gone, "2000-01-02 00:00:00")):
            frappe.db.set_value(
                "Party Enrichment Queue", q, {"priority": "High", "creation_date": created}
            )
        urls = []

        def get(url, **k):
            urls.append(url)
            return _Resp4435(404 if rel_gone in url else 500)

        self.stub_http_4435(get)

        with patch("frappe.db.commit"):
            results = self.resolver.enrich_provisional_parties(limit=500)

        self.assertGreaterEqual(results["failed"], 2)
        mine = [u for u in urls if rel_down in u or rel_gone in u]
        self.assertTrue(rel_down in mine[0] and rel_gone in mine[1], "outage entry must run first")
        down = frappe.db.get_value("Party Enrichment Queue", q_down, ["status", "notes"], as_dict=True)
        gone = frappe.db.get_value("Party Enrichment Queue", q_gone, ["status", "notes"], as_dict=True)
        self.assertEqual(down.status, "Failed")
        self.assertIn("500", down.notes)
        self.assertEqual(gone.status, "Failed")
        self.assertEqual(gone.notes, "Could not fetch relation details from API")

    def test_queue_doc_outage_is_retryable_with_the_cause_recorded(self):
        """party_enrichment_queue.py:37 - outage -> Failed + error_log + retry_count, retryable."""
        rel = "C" + frappe.generate_hash(length=8)
        _party, queue = self._queue_entry_4435(rel)
        self.stub_http_4435(lambda *a, **k: _Resp4435(500))
        doc = frappe.get_doc("Party Enrichment Queue", queue)
        with patch("frappe.db.commit"):
            self.assertFalse(doc.process_enrichment())
        doc.reload()
        self.assertEqual(doc.status, "Failed")
        self.assertIn("500", doc.error_log)
        self.assertEqual(doc.retry_count, 1)

    def test_queue_doc_404_is_not_an_outage(self):
        rel = "C" + frappe.generate_hash(length=8)
        _party, queue = self._queue_entry_4435(rel)
        self.stub_http_4435(lambda *a, **k: _Resp4435(404))
        doc = frappe.get_doc("Party Enrichment Queue", queue)
        with patch("frappe.db.commit"):
            self.assertFalse(doc.process_enrichment())
        doc.reload()
        self.assertEqual(doc.status, "Failed")
        self.assertFalse(doc.error_log)
        self.assertEqual(doc.notes, "Could not fetch relation details from API")


class TestGetMutationDetailOutage4435(_Stubbed4435, EnhancedTestCase):
    def _client_4435(self, transport):
        client = EBoekhoudenRESTClient(settings=_settings_4435())
        client._request_with_retry = transport  # external HTTP boundary only
        return client

    def test_failure_statuses_raise_and_404_is_none(self):
        self.expectErrorLog("mutation")
        for status in (500, 403):
            with self.subTest(status=status):
                client = self._client_4435(lambda *a, _s=status, **k: _Resp4435(_s))
                with self.assertErrorLog("Failed to fetch detail of mutation 9"):
                    with self.assertRaises(IncompleteMutationFetchError) as ctx:
                        client.get_mutation_detail(9)
                self.assertIn(str(status), str(ctx.exception))
        self.assertIsNone(self._client_4435(lambda *a, **k: _Resp4435(404)).get_mutation_detail(9))
        self.assertEqual(
            self._client_4435(lambda *a, **k: _Resp4435(200, {"id": 9})).get_mutation_detail(9), {"id": 9}
        )

    def test_exception_raises(self):
        self.expectErrorLog("mutation")

        def boom(*a, **k):
            raise requests.exceptions.ConnectionError("down")

        with self.assertRaises(IncompleteMutationFetchError):
            self._client_4435(boom).get_mutation_detail(9)
