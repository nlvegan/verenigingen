"""Shared test helper: isolate MollieClient construction from ambient Mollie
Settings, so a MolliePaymentOrchestrator can be built in tests without live
credentials.
"""

from unittest.mock import patch

import requests

from verenigingen.verenigingen_payments.mollie.core import client as client_mod
from verenigingen.verenigingen_payments.services.mollie_payment_orchestrator import reset_payment_orchestrator


def isolate_mollie_client(test_case) -> None:
    """Patch MollieClient._get_api_key and drop the orchestrator of this run, until ``test_case`` ends.

    Makes MolliePaymentOrchestrator() (and the DuesPaymentProcessor it builds
    internally) constructible without live Mollie credentials, and ensures one
    built under polluted settings isn't reused by the next test.
    """
    real_get_key = client_mod.MollieClient._get_api_key
    client_mod.MollieClient._get_api_key = lambda self: "test_dummy_key_for_tests"
    test_case.addCleanup(setattr, client_mod.MollieClient, "_get_api_key", real_get_key)

    reset_payment_orchestrator()
    test_case.addCleanup(reset_payment_orchestrator)


def mollie_refuses_the_key(test_case):
    """Let every request through ``requests`` get Mollie's 401 for the rest of the test (#4753).

    In a test ``MollieBaseClient`` uses a dummy key, so an unstubbed call logs in at the real api.mollie.com
    on every site, configured or not. Returns the mock; its ``called`` says the request was made.
    """
    response = requests.Response()
    response.status_code = 401
    response.reason = "Unauthorized Request"
    response.url = "https://api.mollie.com/v2/stubbed"
    response._content = b'{"status": 401, "title": "Unauthorized Request"}'
    patcher = patch.object(requests.Session, "request", return_value=response)
    test_case.addCleanup(patcher.stop)
    return patcher.start()
