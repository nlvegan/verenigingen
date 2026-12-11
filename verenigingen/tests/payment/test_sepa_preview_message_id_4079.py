"""#4079: the XML preview must show the MsgId the generator stored, not a made-up one.

The generator mints ``BATCH-<batch>-<rand8>`` once (``build_message_id``) and stores it on
``Direct Debit Batch.sepa_message_id``. Both preview endpoints used to print ``BATCH-<batch>``,
an id that never appears in any file.

Boundary stub (stated): ``get_payments_settings`` in the SEPA configuration service returns a
valid creditor, as in ``TestRealGeneratorMsgIdMatches4004``. The generation itself is the real
service. Run as Administrator, which satisfies the security-tier decorators.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.sepa_test_factory import SEPATestDataFactory
from verenigingen.verenigingen_payments.api import sepa_batch_ui as ui
from verenigingen.verenigingen_payments.api import sepa_batch_ui_secure as secure
from verenigingen.verenigingen_payments.services.sepa_xml_generation_service import (
    MESSAGE_ID_PREFIX,
    sepa_xml_service,
)

PLACEHOLDER = ui.MESSAGE_ID_PENDING_PLACEHOLDER


class TestPreviewShowsStoredMessageId4079(EnhancedTestCase):
    def _batch_4079(self, seed):
        factory = SEPATestDataFactory(seed=seed, use_faker=True)
        self.factory = factory
        return factory.create_test_direct_debit_batch(invoice_count=2)

    def _generate_4079(self, batch):
        config = sepa_xml_service.config_service
        original_cache = config._settings_cache
        config._settings_cache = None
        self.addCleanup(setattr, config, "_settings_cache", original_cache)
        valid = {
            "company_iban": "NL91ABNA0417164300",
            "company_bic": "ABNANL2A",
            "creditor_id": "NL98ZZZ999999990000",
        }
        with patch(
            "verenigingen.verenigingen_payments.services.sepa_configuration_service.get_payments_settings",
            return_value=frappe._dict(valid),
        ):
            sepa_xml_service.generate_sepa_xml_for_batch(batch)
        return frappe.db.get_value("Direct Debit Batch", batch.name, "sepa_message_id")

    def _previews_4079(self, batch_name):
        return {
            "preview_sepa_xml": ui.preview_sepa_xml(batch_name),
            "preview_sepa_xml_secure": secure.preview_sepa_xml_secure(batch_name),
        }

    def test_generated_batch_previews_the_stored_message_id(self):
        batch = self._batch_4079(seed=4079)
        stored = self._generate_4079(batch)
        # Control: the real generator did store a suffixed id, so BATCH-<name> cannot equal it.
        self.assertTrue(stored.startswith(f"{MESSAGE_ID_PREFIX}{batch.name}-"))
        self.assertNotEqual(stored, f"{MESSAGE_ID_PREFIX}{batch.name}")
        for endpoint, preview in self._previews_4079(batch.name).items():
            self.assertEqual(preview["header"]["message_id"], stored, endpoint)

    def test_ungenerated_batch_previews_a_placeholder_not_a_made_up_id(self):
        batch = self._batch_4079(seed=4080)
        self.assertFalse(frappe.db.get_value("Direct Debit Batch", batch.name, "sepa_message_id"))
        for endpoint, preview in self._previews_4079(batch.name).items():
            shown = preview["header"]["message_id"]
            self.assertEqual(shown, PLACEHOLDER, endpoint)
            self.assertFalse(shown.startswith(MESSAGE_ID_PREFIX), endpoint)
