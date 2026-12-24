# Copyright (c) 2025, Verenigingen and contributors
# For license information, please see license.txt

"""
Tests for dropping the MolliePaymentOrchestrator of a run (#867, #4841).

get_payment_orchestrator() returns one object per run (request or job). It holds the
Mollie key and, after first use, the bank-account configuration, so a save of a doctype
these come from must make the next call build a new one: reset_payment_orchestrator and
its hooks/doc_events.py wiring.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.doc_events_test_helpers import get_doc_event_handlers
from verenigingen.tests.support.mollie_client_test_isolation import isolate_mollie_client
from verenigingen.verenigingen_payments.services.mollie_payment_orchestrator import (
    MolliePaymentOrchestrator,
    get_payment_orchestrator,
    reset_payment_orchestrator,
)


class _OrchestratorTestBase(EnhancedTestCase):
    """Constructs a real MolliePaymentOrchestrator without live Mollie creds."""

    def setUp(self):
        super().setUp()
        isolate_mollie_client(self)


class TestBankConfigCacheClearing(_OrchestratorTestBase):
    def test_get_bank_account_config_caches_after_first_call(self):
        """A cached (non-None) value short-circuits the real lookup."""
        orchestrator = MolliePaymentOrchestrator()
        orchestrator._bank_config_cache = {"bank_account": "SENTINEL", "company": "SENTINEL Co"}
        self.assertEqual(orchestrator._get_bank_account_config()["bank_account"], "SENTINEL")

    def test_calls_in_one_run_share_the_orchestrator(self):
        self.assertIs(get_payment_orchestrator(), get_payment_orchestrator())

    def test_reset_accepts_doc_events_signature_and_drops_the_orchestrator(self):
        """doc_events calls handlers as fn(doc, method=None)."""
        orchestrator = get_payment_orchestrator()

        reset_payment_orchestrator(frappe._dict({"doctype": "Bank Account"}), method="on_update")

        self.assertIsNot(get_payment_orchestrator(), orchestrator)


class TestBankConfigCacheHookWiring(EnhancedTestCase):
    """#867: verify the doc_events wiring exists for the doctypes
    get_mollie_bank_account_config() reads (Bank Account, Verenigingen
    Settings) -- Mollie Settings itself is wired via its own controller
    on_update()/clear_configuration_cache(), not via doc_events.py.
    """

    TARGET = (
        "verenigingen.verenigingen_payments.services.mollie_payment_orchestrator."
        "reset_payment_orchestrator"
    )

    def test_bank_account_on_update_resets_orchestrator(self):
        self.assertIn(self.TARGET, get_doc_event_handlers("Bank Account", "on_update"))

    def test_verenigingen_settings_on_update_resets_orchestrator(self):
        self.assertIn(self.TARGET, get_doc_event_handlers("Verenigingen Settings", "on_update"))


if __name__ == "__main__":
    import unittest

    unittest.main()
