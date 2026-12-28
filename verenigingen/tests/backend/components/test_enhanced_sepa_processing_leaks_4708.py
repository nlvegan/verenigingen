"""#4708: test_enhanced_sepa_processing must not leave template schedules or dues Items behind.

Three of its tests reach a production commit, so the per-test rollback cannot reach what they
built: ``SEPABatchProcessor.create_dues_collection_batch`` (the batch and scheduled-task tests)
and ``SEPABatchProcessor.create_dues_invoice`` (the invoice test). What was never tracked stayed:
the template that ``Membership Type.after_insert`` makes per type, and the per-type dues Item
(with its Item Price) that ``create_dues_invoice`` makes.

Runs those three tests as throwaway probes and compares row NAMES before and after each.
``test_fee_override_migration`` had the same untracked template; its two committing tests are probed too.
"""

import io
import unittest

import frappe

import verenigingen.tests.backend.components.test_enhanced_sepa_processing as sepa_module
import verenigingen.tests.payment.test_fee_override_migration as fee_module

# Item rows are narrowed to the per-type dues Item: the invoice fixture also get-or-creates the
# shared MEMBERSHIP-DUES Item, which is meant to stay.
_DUES_ITEM_4708 = ["like", "DUES-TEST-ENHANCED-SEPA-TYPE-%"]
WATCHED_4708 = {
    "Membership Dues Schedule": {},
    "Membership Type": {},
    "Membership": {},
    "Member": {},
    "SEPA Mandate": {},
    "Sales Invoice": {},
    "Direct Debit Batch": {},
    "Contribution Amendment Request": {},
    "Item": {"item_code": _DUES_ITEM_4708},
    "Item Price": {"item_code": _DUES_ITEM_4708},
}


def _row_names_4708():
    return {dt: set(frappe.get_all(dt, filters=filters, pluck="name")) for dt, filters in WATCHED_4708.items()}


class TestEnhancedSEPAProcessingLeaves4708(unittest.TestCase):
    def _assert_probe_leaves_no_watched_row(self, test_class, methods):
        class LeakProbe(test_class):
            pass

        before = _row_names_4708()
        stream = io.StringIO()
        result = unittest.TextTestRunner(stream=stream, verbosity=0).run(unittest.TestSuite(map(LeakProbe, methods)))
        self.assertTrue(result.wasSuccessful(), stream.getvalue())
        self.assertLess(len(result.skipped), len(methods), "every probe was skipped")
        after = _row_names_4708()
        leaked = {dt: sorted(after[dt] - before[dt]) for dt in WATCHED_4708 if after[dt] - before[dt]}
        self.assertEqual(leaked, {}, f"{test_class.__name__} {methods} left committed rows behind")

    def test_batch_creation_leaves_no_watched_row(self):
        self._assert_probe_leaves_no_watched_row(sepa_module.TestEnhancedSEPAProcessing, ["test_dues_collection_batch_creation"])

    def test_invoice_creation_leaves_no_watched_row(self):
        self._assert_probe_leaves_no_watched_row(sepa_module.TestEnhancedSEPAProcessing, ["test_dues_invoice_creation"])

    def test_scheduled_task_leaves_no_watched_row(self):
        self._assert_probe_leaves_no_watched_row(sepa_module.TestEnhancedSEPAProcessing, ["test_scheduled_collection_task"])

    def test_fee_override_migration_leaves_no_watched_row(self):
        self._assert_probe_leaves_no_watched_row(
            fee_module.TestFeeOverrideMigration,
            ["test_membership_type_change_amendment_applies_cleanly", "test_enhanced_fee_calculation_api"],
        )
