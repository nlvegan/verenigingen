"""#4352: sepa_mandate_identity_service must not mint ids from settings older than the last save.

The module-level singleton kept the whole Verenigingen Payments Settings document in
``_settings_cache`` and reloaded only when it was None, so an edited
``sepa_mandate_naming_pattern`` / ``sepa_mandate_starting_counter`` was ignored by every process
that had already minted an id.

Real path: ``doc.save()`` on the real Single, ids minted by the real ``generate_mandate_id``.
A SECOND ``SEPAMandateIdentityService`` stands in for another worker: it primes its state before
the save and is never told about it (a doc_events hook in the saving process cannot reach it).
Counter safety: the starting counter is consulted only while a family has no ids
(``_generate_mandate_id_with_counter``); once rows exist the allocator continues from the numeric
max under a tabSeries row lock, so a stale counter yields a wrong-family/wrong-start id, never a
duplicate. That second property is not re-tested here (see test_mandate_id_one_allocator_4031).
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.services.sepa_mandate_identity_service import (
    SEPAMandateIdentityService,
    sepa_mandate_identity_service,
)

PAYMENTS = "Verenigingen Payments Settings"


class TestMandateIdentitySettingsCache4352(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        tag = frappe.generate_hash(length=6).upper()
        self.old_prefix, self.new_prefix = f"OLD{tag}-", f"NEW{tag}-"
        self.addCleanup(frappe.clear_document_cache, PAYMENTS, PAYMENTS)
        self._save_4352(f"{self.old_prefix}####", 1)

    def _save_4352(self, pattern, counter):
        doc = frappe.get_doc(PAYMENTS)
        doc.sepa_mandate_naming_pattern = pattern
        doc.sepa_mandate_starting_counter = counter
        doc.flags.ignore_validate = True
        doc.save()

    def test_saved_pattern_is_used_by_the_singleton(self):
        self.assertTrue(sepa_mandate_identity_service.generate_mandate_id().startswith(self.old_prefix))
        self._save_4352(f"{self.new_prefix}####", 1)
        self.assertTrue(sepa_mandate_identity_service.generate_mandate_id().startswith(self.new_prefix))

    def test_another_workers_instance_uses_the_save_without_being_told(self):
        other_worker = SEPAMandateIdentityService()
        self.assertTrue(other_worker.generate_mandate_id().startswith(self.old_prefix))
        self._save_4352(f"{self.new_prefix}####", 1)
        self.assertTrue(other_worker.generate_mandate_id().startswith(self.new_prefix))

    def test_saved_starting_counter_is_used_by_another_workers_instance(self):
        other_worker = SEPAMandateIdentityService()
        self.assertEqual(other_worker.generate_mandate_id(), f"{self.old_prefix}0001")
        self._save_4352(f"{self.old_prefix}####", 500)
        self.assertEqual(other_worker.generate_mandate_id(), f"{self.old_prefix}0500")

    def test_unchanged_pattern_and_counter_are_still_used_after_an_unrelated_save(self):
        """Control: a save of another field must not reset or lose the configured pattern."""
        other_worker = SEPAMandateIdentityService()
        other_worker.generate_mandate_id()
        doc = frappe.get_doc(PAYMENTS)
        doc.sepa_batch_size_limit = (doc.sepa_batch_size_limit or 0) + 1
        doc.flags.ignore_validate = True
        doc.save()
        self.assertEqual(other_worker.generate_mandate_id(), f"{self.old_prefix}0001")
