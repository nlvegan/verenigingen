"""#4362: SEPAConfigManager must not serve SEPA settings older than the last save.

The module-level singleton kept the resolved config in ``_settings_cache`` (and the validation
verdict in ``_validation_cache``). #866 cleared them from a doc_events hook, which runs only in
the process that saves, so every other worker served the old creditor_id / IBAN until restart.

Real path: ``doc.save()`` on the real Single, read back through the real manager. A SECOND
``SEPAConfigManager`` instance stands in for another worker's singleton: it primes its state
before the save and is never told about it, which is what a hook in the saving process cannot
reach (and why a hook-only fix leaves this test red).
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.utils.sepa_config_manager import (
    SEPAConfigManager,
    get_sepa_config_manager,
)

PAYMENTS = "Verenigingen Payments Settings"
OLD_CREDITOR = "NL98ZZZ999999990000"
NEW_CREDITOR = "NL13ZZZ123456780000"
IBAN = "NL91ABNA0417164300"


class TestSepaConfigManagerCache4362(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(frappe.clear_document_cache, PAYMENTS, PAYMENTS)
        self._save_payments_4362(creditor_id=OLD_CREDITOR, company_iban=IBAN)

    def _save_payments_4362(self, **values):
        doc = frappe.get_doc(PAYMENTS)
        doc.update(values)
        doc.flags.ignore_validate = True
        doc.save()

    def test_another_workers_instance_sees_the_save_without_being_told(self):
        other_worker = SEPAConfigManager()
        self.assertEqual(other_worker.get_company_sepa_config()["creditor_id"], OLD_CREDITOR)
        self._save_payments_4362(creditor_id=NEW_CREDITOR)
        self.assertEqual(frappe.db.get_single_value(PAYMENTS, "creditor_id"), NEW_CREDITOR)
        self.assertEqual(other_worker.get_company_sepa_config()["creditor_id"], NEW_CREDITOR)

    def test_the_process_singleton_sees_the_save(self):
        manager = get_sepa_config_manager()
        self.assertEqual(manager.get_company_sepa_config()["creditor_id"], OLD_CREDITOR)
        self._save_payments_4362(creditor_id=NEW_CREDITOR)
        self.assertEqual(manager.get_company_sepa_config()["creditor_id"], NEW_CREDITOR)

    def test_validation_verdict_follows_the_save(self):
        other_worker = SEPAConfigManager()
        self.assertFalse(
            any("Creditor ID" in e for e in other_worker.validate_sepa_config()["errors"]),
            "precondition: a configured creditor_id must not be reported missing",
        )
        self._save_payments_4362(creditor_id="")
        self.assertTrue(any("Creditor ID" in e for e in other_worker.validate_sepa_config()["errors"]))

    def test_unchanged_settings_survive_and_results_are_not_shared_between_reads(self):
        """Control: the untouched IBAN survives a save of another field; mutating a result is local."""
        manager = SEPAConfigManager()
        first = manager.get_company_sepa_config()
        first["company_iban"] = "MUTATED"
        self._save_payments_4362(creditor_id=NEW_CREDITOR)
        config = manager.get_company_sepa_config()
        self.assertEqual(config["company_iban"], IBAN)
        self.assertEqual(config["creditor_id"], NEW_CREDITOR)
