"""#4483: an e-Boekhouden outage must not read as "ledger does not exist".

Two single-ledger fetchers (``invoice_helpers.auto_create_ledger_mapping`` and
``consolidated.ledger_utils._fetch_and_create_single_mapping``) returned None / (None, None)
for a 404 (correct) AND for a timeout, 5xx, 401/403, other non-200 or missing credentials.
Their callers read that as "no such ledger" and carried on: the money-transfer row loop
fell through to the ``MISC`` fallback item (hiding the outage behind a generic mapping error,
or booking to MISC where that resolves), and the bank resolver fell back to a
description-pattern bank account. They now return None only for 404 and raise
``IncompleteMutationFetchError`` (the exception #3896/#3923/#4435 use) otherwise.

Fault injection, stated: ``requests.get`` (the HTTP layer both fetchers call directly) is
patched, and the REST client's settings/session-token seam is stubbed so no credentials are
needed (test sites carry none). Everything behind that -- the ledger mapping doctype, the
resolvers, PaymentProcessor, the Journal Entry -- is real.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
import requests

from verenigingen.e_boekhouden.utils import invoice_helpers
from verenigingen.e_boekhouden.utils.consolidated import ledger_utils
from verenigingen.e_boekhouden.utils.consolidated.bank_account_utils import resolve_bank_account_for_ledger
from verenigingen.e_boekhouden.utils.eboekhouden_rest_client import EBoekhoudenRESTClient
from verenigingen.e_boekhouden.utils.eboekhouden_rest_iterator import (
    EBoekhoudenRESTIterator,
    IncompleteMutationFetchError,
)
from verenigingen.e_boekhouden.utils.processors.payment_processor import PaymentProcessor
from verenigingen.tests.e_boekhouden.test_payment_processor_sweep import BANK_LEDGER, _PayProcBase

_LEDGER_4483 = "7497101"
_MUTATION_4483 = 7497201


class _Resp4483:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload
        self.text = ""

    def json(self):
        return self._payload


def _settings_4483(api_token="tok"):
    settings = MagicMock()
    settings.api_url = "https://api.e-boekhouden.nl"
    settings.api_token = api_token
    settings.get_password.return_value = "test_api_token"
    settings.source_application = "Test"
    return settings


class _Stubbed4483(_PayProcBase):
    """HTTP + credentials seam shared by every test here (the only thing stubbed)."""

    def stub_http_4483(self, get, token="tok", api_token="tok"):
        settings = _settings_4483(api_token)
        real_init = EBoekhoudenRESTIterator.__init__

        def init_with_settings(inner_self, settings_arg=None, **kwargs):
            real_init(inner_self, settings=settings)

        real_client_init = EBoekhoudenRESTClient.__init__

        def client_init(inner_self, settings_arg=None, **kwargs):
            real_client_init(inner_self, settings)

        real_get_single = frappe.get_single

        def get_single(doctype, *args, **kwargs):
            if doctype == "E-Boekhouden Settings":
                return settings
            return real_get_single(doctype, *args, **kwargs)

        patches = (
            patch.object(EBoekhoudenRESTIterator, "__init__", init_with_settings),
            patch.object(EBoekhoudenRESTIterator, "_get_session_token", return_value=token),
            patch.object(EBoekhoudenRESTClient, "__init__", client_init),
            patch.object(EBoekhoudenRESTClient, "_get_session_token", return_value=token),
            patch.object(frappe, "get_single", get_single),
            patch.object(ledger_utils.time, "sleep"),
            patch.object(requests, "get", side_effect=get),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.get_mock_4483 = requests.get

    def setUp(self):
        super().setUp()
        self.expectErrorLog("Failed to fetch ledger")

    def assert_unmapped_4483(self, ledger_id):
        self.assertFalse(
            frappe.db.exists("E-Boekhouden Ledger Mapping", {"ledger_id": str(ledger_id)}),
            "fixture: the ledger must not be mapped, or the fetcher is never reached",
        )


def _timeout_4483(*a, **k):
    raise requests.exceptions.Timeout("read timed out")


class TestInvoiceHelpersLedgerFetchOutage4483(_Stubbed4483):
    def _call(self):
        return invoice_helpers.auto_create_ledger_mapping(_LEDGER_4483, "sales", self.company, [])

    def test_non_404_failure_status_raises_instead_of_none(self):
        current = {"status": 500}
        self.stub_http_4483(lambda *a, **k: _Resp4483(current["status"]))
        for status in (500, 503, 429, 401, 403, 400):
            with self.subTest(status=status):
                current["status"] = status
                with self.assertErrorLog(f"Failed to fetch ledger {_LEDGER_4483}"):
                    with self.assertRaises(IncompleteMutationFetchError) as ctx:
                        self._call()
                self.assertIn(str(status), str(ctx.exception))
                self.assertIn(_LEDGER_4483, str(ctx.exception))

    def test_timeout_raises_and_chains_the_cause(self):
        self.stub_http_4483(_timeout_4483)
        with self.assertErrorLog("read timed out"):
            with self.assertRaises(IncompleteMutationFetchError) as ctx:
                self._call()
        self.assertIsInstance(ctx.exception.__cause__, requests.exceptions.Timeout)

    def test_missing_api_token_raises_instead_of_none(self):
        self.stub_http_4483(lambda *a, **k: _Resp4483(200, {}), api_token="")
        with self.assertErrorLog("not configured"):
            with self.assertRaises(IncompleteMutationFetchError):
                self._call()
        self.get_mock_4483.assert_not_called()

    def test_missing_session_token_raises_instead_of_none(self):
        self.stub_http_4483(lambda *a, **k: _Resp4483(200, {}), token=None)
        with self.assertErrorLog("no session token"):
            with self.assertRaises(IncompleteMutationFetchError):
                self._call()

    def test_404_still_means_not_found(self):
        self.stub_http_4483(lambda *a, **k: _Resp4483(404))
        self.assertIsNone(self._call())
        self.get_mock_4483.assert_called_once()

    def test_200_without_a_code_is_not_an_outage(self):
        self.stub_http_4483(lambda *a, **k: _Resp4483(200, {"description": "no code"}))
        self.assertIsNone(self._call())


class TestLedgerUtilsFetchOutage4483(_Stubbed4483):
    def _call(self):
        self.assert_unmapped_4483(_LEDGER_4483)
        return ledger_utils._fetch_and_create_single_mapping(_LEDGER_4483, self.company, [])

    def test_retryable_status_raises_after_the_retries_instead_of_none_none(self):
        for status in (429, 500, 502, 503, 504):
            with self.subTest(status=status):
                self.stub_http_4483(lambda *a, status=status, **k: _Resp4483(status))
                with self.assertErrorLog(f"Failed to fetch ledger {_LEDGER_4483}"):
                    with self.assertRaises(IncompleteMutationFetchError) as ctx:
                        self._call()
                self.assertIn("after 3 attempts", str(ctx.exception))
                self.assertEqual(self.get_mock_4483.call_count, ledger_utils.API_MAX_RETRIES)
                self.get_mock_4483.reset_mock()

    def test_non_retryable_status_raises_on_the_first_attempt(self):
        for status in (401, 403, 400):
            with self.subTest(status=status):
                self.stub_http_4483(lambda *a, status=status, **k: _Resp4483(status))
                with self.assertErrorLog(f"Failed to fetch ledger {_LEDGER_4483}"):
                    with self.assertRaises(IncompleteMutationFetchError) as ctx:
                        self._call()
                self.assertIn(str(status), str(ctx.exception))
                self.assertEqual(self.get_mock_4483.call_count, 1)

    def test_transport_error_raises_and_chains_the_cause(self):
        self.stub_http_4483(_timeout_4483)
        with self.assertErrorLog("read timed out"):
            with self.assertRaises(IncompleteMutationFetchError) as ctx:
                self._call()
        self.assertIsInstance(ctx.exception.__cause__, requests.exceptions.Timeout)
        self.assertEqual(self.get_mock_4483.call_count, ledger_utils.API_MAX_RETRIES)

    def test_missing_session_token_raises(self):
        self.stub_http_4483(lambda *a, **k: _Resp4483(200, {}), token=None)
        with self.assertErrorLog("no session token"):
            with self.assertRaises(IncompleteMutationFetchError):
                self._call()

    def test_malformed_json_200_raises_like_invoice_helpers(self):
        def bad_json():
            raise ValueError("Expecting value")

        resp = _Resp4483(200)
        resp.json = bad_json
        self.stub_http_4483(lambda *a, **k: resp)
        with self.assertErrorLog("Expecting value"):
            with self.assertRaises(IncompleteMutationFetchError) as ctx:
                self._call()
        self.assertIsInstance(ctx.exception.__cause__, ValueError)

    def test_missing_credentials_raise(self):
        self.stub_http_4483(lambda *a, **k: _Resp4483(200, {}))
        with patch.object(EBoekhoudenRESTIterator, "__init__", side_effect=ValueError("API token is required")):
            with self.assertErrorLog("API token is required"):
                with self.assertRaises(IncompleteMutationFetchError):
                    self._call()

    def test_404_still_means_not_found(self):
        self.stub_http_4483(lambda *a, **k: _Resp4483(404))
        self.assertEqual(self._call(), (None, None))
        self.assertEqual(self.get_mock_4483.call_count, 1)

    def test_200_still_creates_the_mapping(self):
        """Control with a real row: the fix must not break the success path."""
        self.stub_http_4483(lambda *a, **k: _Resp4483(200, {"code": "7497", "description": "Probe 4483"}))
        code, _account = self._call()
        self.assertEqual(code, "7497")
        self.assertEqual(
            frappe.db.get_value("E-Boekhouden Ledger Mapping", {"ledger_id": _LEDGER_4483}, "ledger_code"),
            "7497",
        )


class TestLedgerFetchOutageThroughCallers4483(_Stubbed4483):
    def test_get_ledger_mapping_raises_on_outage_and_none_on_404(self):
        self.assert_unmapped_4483(_LEDGER_4483)
        self.stub_http_4483(lambda *a, **k: _Resp4483(500))
        with self.assertErrorLog("Failed to fetch ledger"):
            with self.assertRaises(IncompleteMutationFetchError):
                ledger_utils.get_ledger_mapping(_LEDGER_4483, self.company, [], auto_create=True)
        self.stub_http_4483(lambda *a, **k: _Resp4483(404))
        self.assertEqual(
            ledger_utils.get_ledger_mapping(_LEDGER_4483, self.company, [], auto_create=True), (None, None)
        )

    def test_bank_resolver_does_not_fall_back_to_a_pattern_bank_account_on_outage(self):
        """Before: (None, None) -> the description pattern matched "ASN" and the payment was
        booked to an unrelated bank account. Control: on a 404 that fallback is unchanged."""
        asn_bank = self._make_account("EBPS ASN Pattern Bank", "Bank", "Asset")
        self.assert_unmapped_4483(_LEDGER_4483)
        self.stub_http_4483(lambda *a, **k: _Resp4483(404))
        self.assertEqual(
            resolve_bank_account_for_ledger(
                _LEDGER_4483, self.company, "Receive", "ASN transfer", [], auto_create_mapping=True
            ),
            asn_bank,
            "control: a ledger that genuinely does not exist keeps the pattern fallback",
        )
        self.stub_http_4483(lambda *a, **k: _Resp4483(503))
        with self.assertErrorLog("Failed to fetch ledger"):
            with self.assertRaises(IncompleteMutationFetchError):
                resolve_bank_account_for_ledger(
                    _LEDGER_4483, self.company, "Receive", "ASN transfer", [], auto_create_mapping=True
                )

    def test_money_transfer_row_outage_raises_the_outage_not_a_generic_mapping_failure(self):
        """PaymentProcessor row loop: the row ledger is unmapped and e-Boekhouden is down.
        Before: (None, None) sent the row to create_invoice_line_for_tegenrekening(None), the
        ``MISC`` fallback item. On this fixture that fails with a generic "Failed to map row"
        that hides the outage; on a site whose MISC item resolves to an expense account it
        would have booked the row there (not reproduced here: unverified)."""
        self.assert_unmapped_4483(_LEDGER_4483)
        self.stub_http_4483(lambda *a, **k: _Resp4483(500))
        mutation = self._money_mutation(6, 40.00, _LEDGER_4483, _MUTATION_4483)
        with self.assertErrorLog("Failed to fetch ledger"):
            with self.assertRaises(IncompleteMutationFetchError):
                PaymentProcessor(self.company, cost_center=self.cost_center).process(mutation)
        self.assertFalse(
            frappe.db.exists("Journal Entry", {"eboekhouden_mutation_nr": str(_MUTATION_4483)}),
            "no Journal Entry may be booked for a row whose ledger could not be fetched",
        )
        self.assertFalse(
            frappe.db.exists("Bank Transaction", {"reference_number": f"EB-{_MUTATION_4483}"}),
        )

    def test_money_transfer_main_ledger_outage_raises_the_outage_not_a_mapping_error(self):
        """The main (bank) ledger unmapped + outage used to raise a misleading "No ERPNext
        account mapped" ValidationError; it must now name the outage."""
        main_ledger = "7497102"
        self.assert_unmapped_4483(main_ledger)
        self.stub_http_4483(lambda *a, **k: _Resp4483(500))
        mutation = self._money_mutation(6, 40.00, _LEDGER_4483, _MUTATION_4483 + 1)
        mutation["ledgerId"] = main_ledger
        self.assertNotEqual(main_ledger, BANK_LEDGER)
        with self.assertErrorLog("Failed to fetch ledger"):
            with self.assertRaises(IncompleteMutationFetchError):
                PaymentProcessor(self.company, cost_center=self.cost_center).process(mutation)


class TestInvoicePathOutage4483(_Stubbed4483):
    """Types 1/2: process_line_items -> map_grootboek_to_erpnext_account -> auto_create_ledger_mapping."""

    def _map(self, ledger_id):
        self.assert_unmapped_4483(ledger_id)
        return invoice_helpers.map_grootboek_to_erpnext_account(
            ledger_id, "sales", self.company, [], allow_fallback=False
        )

    def test_outage_surfaces_instead_of_no_mapping_found(self):
        for status in (503, 401):
            with self.subTest(status=status):
                self.stub_http_4483(lambda *a, status=status, **k: _Resp4483(status))
                with self.assertErrorLog(f"Failed to fetch ledger {_LEDGER_4483}"):
                    with self.assertRaises(IncompleteMutationFetchError):
                        self._map(_LEDGER_4483)

    def test_404_still_reads_as_no_mapping(self):
        """Control: a ledger that does not exist returns None (the caller raises its own refusal)."""
        self.stub_http_4483(lambda *a, **k: _Resp4483(404))
        self.assertIsNone(self._map(_LEDGER_4483))
