"""#4305: sepa_config_service must not serve SEPA settings older than the last save.

The module-level singleton kept the resolved settings in ``_settings_cache`` and reloaded only
when it was None, so a creditor_id / IBAN edit in Verenigingen Payments Settings was invisible
to the SEPA export and batch validation of every process that had read the settings before.

Real path: ``doc.save()`` on the real Single, read back through the real service. A SECOND
``SEPAConfigurationService`` instance stands in for another worker's singleton: it primes its
state before the save and is never told about it, which is exactly what a doc_events hook that
calls ``sepa_config_service.refresh_settings_cache()`` in the saving process cannot reach.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.services.sepa_configuration_service import (
    SEPAConfigurationService,
    sepa_config_service,
)

PAYMENTS = "Verenigingen Payments Settings"
OLD_CREDITOR = "NL98ZZZ999999990000"
NEW_CREDITOR = "NL13ZZZ123456780000"
IBAN = "NL91ABNA0417164300"


class TestSepaConfigServiceCache4305(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(frappe.clear_document_cache, PAYMENTS, PAYMENTS)
        self._save_payments_4305(creditor_id=OLD_CREDITOR, company_iban=IBAN)

    def _save_payments_4305(self, **values):
        doc = frappe.get_doc(PAYMENTS)
        doc.update(values)
        doc.flags.ignore_validate = True
        doc.save()

    def test_saved_creditor_id_is_served_by_the_singleton(self):
        self.assertEqual(sepa_config_service.get_sepa_settings()["creditor_id"], OLD_CREDITOR)
        self._save_payments_4305(creditor_id=NEW_CREDITOR)
        self.assertEqual(frappe.db.get_single_value(PAYMENTS, "creditor_id"), NEW_CREDITOR)
        self.assertEqual(sepa_config_service.get_sepa_settings()["creditor_id"], NEW_CREDITOR)

    def test_another_workers_instance_sees_the_save_without_being_told(self):
        other_worker = SEPAConfigurationService()
        self.assertEqual(other_worker.get_sepa_settings()["creditor_id"], OLD_CREDITOR)
        self._save_payments_4305(creditor_id=NEW_CREDITOR)
        self.assertEqual(other_worker.get_sepa_settings()["creditor_id"], NEW_CREDITOR)

    def test_validation_and_limits_follow_the_save(self):
        self._save_payments_4305(sepa_batch_size_limit=7)
        self.assertEqual(sepa_config_service.get_batch_processing_limits()["max_batch_size"], 7)
        self._save_payments_4305(sepa_batch_size_limit=9)
        self.assertEqual(sepa_config_service.get_batch_processing_limits()["max_batch_size"], 9)

    def test_unchanged_settings_are_still_returned_and_callers_cannot_poison_later_reads(self):
        """Control: the untouched iban survives a save of another field; mutating a result is local."""
        first = sepa_config_service.get_sepa_settings()
        first["iban"] = "MUTATED"
        self._save_payments_4305(creditor_id=NEW_CREDITOR)
        settings = sepa_config_service.get_sepa_settings()
        self.assertEqual(settings["iban"], IBAN)
        self.assertEqual(settings["creditor_id"], NEW_CREDITOR)
