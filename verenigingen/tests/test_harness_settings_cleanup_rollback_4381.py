"""#4381: `own_settings_company`'s class cleanup must not make untracked test-body rows durable.

The restore is registered with `addClassCleanup`, which runs LIFO, so it runs BEFORE the
framework's class rollback (`_rollback_db`, registered earlier by `setUpClass`). The restore
has to commit (#308/#312), so every row a test body inserted without tracking it was
committed along with it. The fix rolls back first, at the moment the restore runs.

The subject is a real `VereningingenTestCase` driven through `unittest`; the row is written
by a test body through a plain `insert()`, and read back after the class is finished.
"""

import unittest

import frappe

from verenigingen.tests.support.verenigingen_settings import _write
from verenigingen.tests.utils.base import VereningingenTestCase

NOTE_TITLE_4381 = "ZZ 4381 untracked row"


def _run_probe_class_4381(case_class):
    suite = unittest.TestLoader().loadTestsFromTestCase(case_class)
    result = unittest.TestResult()
    suite.run(result)
    return result


class TestClassCleanupDoesNotCommitUntrackedRows(unittest.TestCase):
    def setUp(self):
        self.addCleanup(self._cleanup_probe_rows_4381)
        self.addCleanup(_write, *self._settings_4381())

    @staticmethod
    def _settings_4381():
        return (
            frappe.db.get_value("Verenigingen Settings", None, "company"),
            frappe.db.get_value("Verenigingen Payments Settings", None, "dues_income_account"),
        )

    @staticmethod
    def _cleanup_probe_rows_4381():
        frappe.db.rollback()
        frappe.db.delete("Note", {"title": NOTE_TITLE_4381})
        frappe.db.commit()

    def _durable_rows_4381(self):
        # Discard anything this connection still holds uncommitted: what is left is durable.
        frappe.db.rollback()
        return frappe.db.count("Note", {"title": NOTE_TITLE_4381})

    def _probe_4381(self, restore_in_body=False):
        settings_before = self._settings_4381()

        class _Probe4381(VereningingenTestCase):
            def test_untracked_insert(inner):
                frappe.get_doc({"doctype": "Note", "title": NOTE_TITLE_4381, "public": 0}).insert()

        result = _run_probe_class_4381(_Probe4381)
        self.assertEqual((result.errors, result.failures), ([], []))
        return settings_before

    def test_an_untracked_insert_in_a_test_body_does_not_outlive_the_class(self):
        self._probe_4381()
        self.assertEqual(self._durable_rows_4381(), 0)

    def test_the_settings_are_still_restored_and_durable(self):
        """The guarantee the commit exists for (#308/#312): the restore survives the rollback.

        The ambient company is made to DIFFER from what the class pins, otherwise restoring
        and not restoring look the same.
        """
        pinned_by_class = self._probe_4381()[0]
        others = frappe.get_all(
            "Company", filters={"name": ["!=", pinned_by_class]}, pluck="name", order_by="name asc"
        )
        if not others:
            self.skipTest("needs a second company to act as the ambient value")
        ambient = (others[0], self._settings_4381()[1])
        _write(*ambient)
        self._probe_4381()
        frappe.db.rollback()
        self.assertEqual(self._settings_4381(), ambient)

    def test_the_mollie_clearing_account_class_cleanup_does_not_commit_untracked_rows_either(self):
        """Same shape, same harm: `own_mollie_clearing_account` registers a committing class cleanup
        too, and it runs BEFORE `own_settings_company`'s, so fixing only the latter is not enough."""
        from verenigingen.tests.support.mollie_settings import own_mollie_clearing_account

        previous = frappe.db.get_single_value("Mollie Settings", "mollie_clearing_account")
        self.addCleanup(self._cleanup_clearing_account_4381, previous)

        class _MollieProbe4381(VereningingenTestCase):
            @classmethod
            def setUpClass(cls):
                super().setUpClass()
                own_mollie_clearing_account(cls, previous)

            def test_untracked_insert(inner):
                frappe.get_doc({"doctype": "Note", "title": NOTE_TITLE_4381, "public": 0}).insert()

        result = _run_probe_class_4381(_MollieProbe4381)
        self.assertEqual((result.errors, result.failures), ([], []))
        self.assertEqual(self._durable_rows_4381(), 0)

    @staticmethod
    def _cleanup_clearing_account_4381(previous):
        frappe.db.set_single_value("Mollie Settings", "mollie_clearing_account", previous)
        frappe.db.commit()

    def test_control_a_row_committed_before_the_class_survives(self):
        """Control: the detector sees a durable row, and the rollback discards only what the class
        left uncommitted: the earlier committed row stays, the probe's own row does not (so
        a rollback-everything-ever or a no-op both fail here or above)."""
        self._create_committed_probe_row_4381()
        self._probe_4381()
        self.assertEqual(self._durable_rows_4381(), 1)

    @staticmethod
    def _create_committed_probe_row_4381():
        frappe.get_doc({"doctype": "Note", "title": NOTE_TITLE_4381, "public": 0}).insert()
        frappe.db.commit()
