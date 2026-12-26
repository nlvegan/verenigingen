"""#4706: the SEPA upload-integration classes commit company SEPA settings; each must put them back.

They used to leave a creditor ID, IBAN, BIC and `Verenigingen Settings.company` behind, so a later
module in the same shard could pass on settings that a fresh site does not have.
"""

import unittest

import frappe

from verenigingen.tests.fixtures.singleton_backup import CommittingSingletonBackup
from verenigingen.tests.services.payment import test_sepa_upload_integration as upload_integration

SETTINGS = "Verenigingen Settings"
PAYMENTS_SETTINGS = "Verenigingen Payments Settings"
SEEDED_FIELDS = (
    (PAYMENTS_SETTINGS, "company_iban"),
    (PAYMENTS_SETTINGS, "company_bic"),
    (PAYMENTS_SETTINGS, "creditor_id"),
    (SETTINGS, "company"),
)
PAYMENTS_VALUES_EMPTY = {"company_iban": None, "company_bic": None, "creditor_id": None}
PAYMENTS_VALUES_OTHER = {
    "company_iban": "NL39RABO0300065264",
    "company_bic": "RABONL2U",
    "creditor_id": "NL98ZZZ999999990000",
}


def _stored_sepa_settings_4706():
    """The rows themselves: `get_single_value` memoises on `frappe.local`."""
    stored = {}
    for doctype, field in SEEDED_FIELDS:
        rows = frappe.db.sql("select value from tabSingles where doctype=%s and field=%s", (doctype, field))
        stored[field] = rows[0][0] if rows else None
    return stored


class TestUploadIntegrationRestoresSepaSettings(unittest.TestCase):
    def setUp(self):
        backup = CommittingSingletonBackup(SETTINGS, PAYMENTS_SETTINGS)
        backup.backup()
        self.addCleanup(backup.restore)

    def _create_committed_sepa_settings(self, payments_values, company):
        frappe.db.set_single_value(PAYMENTS_SETTINGS, payments_values)
        frappe.db.set_single_value(SETTINGS, "company", company)
        frappe.db.commit()
        for doctype in (SETTINGS, PAYMENTS_SETTINGS):
            frappe.clear_document_cache(doctype, doctype)

    def _run_class_with_body(self, case, body):
        """Run `case`'s real class and test fixtures around `body` instead of its own tests."""
        probe = type(f"_Probe{case.__name__}", (case,), {"runTest": lambda _self: body()})
        result = unittest.TestResult()
        unittest.TestSuite([probe("runTest")]).run(result)
        self.assertEqual((result.testsRun, result.errors, result.failures), (1, [], []))
        # A restore that was not committed must not pass.
        frappe.db.rollback()

    def _assert_every_class_restores(self, payments_values, company):
        seeding_classes = []
        for case in list(vars(upload_integration).values()):
            if not (isinstance(case, type) and case.__module__ == upload_integration.__name__):
                continue
            if case is upload_integration.TestSEPAUploadGuardDirectIntegration:
                continue  # never touches the settings, and its setUp commits a batch per run
            with self.subTest(case=case.__name__):
                self._create_committed_sepa_settings(payments_values, company)
                before = _stored_sepa_settings_4706()
                during = {}
                self._run_class_with_body(case, lambda: during.update(_stored_sepa_settings_4706()))
                if all(during[field] != value for field, value in before.items()):
                    seeding_classes.append(case.__name__)
                self.assertEqual(_stored_sepa_settings_4706(), before)
        # Control: these classes really replaced all four values, so there was something to restore.
        self.assertGreaterEqual(len(seeding_classes), 4, seeding_classes)

    def test_empty_settings_are_empty_again(self):
        self._assert_every_class_restores(PAYMENTS_VALUES_EMPTY, None)

    def test_configured_settings_keep_their_own_values(self):
        self._assert_every_class_restores(PAYMENTS_VALUES_OTHER, "_Test Company")

    def test_the_restore_does_not_keep_uncommitted_rows(self):
        """The restore commits, so what the last test left uncommitted must be discarded first."""
        description = f"4706 uncommitted {frappe.generate_hash(length=10)}"
        self.addCleanup(frappe.db.commit)
        self.addCleanup(frappe.db.delete, "ToDo", {"description": description})
        seen = []

        def leave_a_row_uncommitted():
            frappe.get_doc({"doctype": "ToDo", "description": description}).insert()
            seen.append(frappe.db.count("ToDo", {"description": description}))

        # This class's own tearDown does not commit; the others' does.
        self._run_class_with_body(
            upload_integration.TestGenerateSepaXmlPreservesNonResumableErrors, leave_a_row_uncommitted
        )
        self.assertEqual(seen, [1])
        self.assertEqual(frappe.db.count("ToDo", {"description": description}), 0)
