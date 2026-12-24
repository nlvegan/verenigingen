"""#4753: a class that pins the e-Boekhouden settings leaves exactly what it found."""

import unittest

import frappe
from frappe.utils.password import get_decrypted_password

from verenigingen.tests.support.eboekhouden_settings import (
    SETTINGS,
    _cleanup_eboekhouden_settings,
    own_eboekhouden_settings,
)
from verenigingen.tests.support.sepa_test_company import get_eur_test_company

TOKEN = "dummy-4753"
UNCOMMITTED = "Uncommitted 4753"


def _stored_4753():
    singles = frappe.db.sql(
        "select field, value from tabSingles where doctype=%s"
        " and field in ('api_token', 'api_url', 'default_company', 'source_application') order by field",
        SETTINGS,
    )
    auth = frappe.db.sql(
        "select password, encrypted from `__Auth` where doctype=%s and name=%s and fieldname='api_token'",
        (SETTINGS, SETTINGS),
    )
    return singles, auth


def _create_importer_commit_4753():
    frappe.db.commit()


def _uncommitted_4753():
    return frappe.db.sql("select value from tabSingles where doctype=%s", UNCOMMITTED)


def _cleanup_uncommitted_4753():
    frappe.db.sql("delete from tabSingles where doctype=%s", UNCOMMITTED)
    frappe.db.commit()


class TestOwnEboekhoudenSettings(unittest.TestCase):
    def setUp(self):
        self.addCleanup(_cleanup_eboekhouden_settings, *_stored_4753())
        self.company = get_eur_test_company()

    def _run_a_class_4753(self):
        """Run a class that pins, commits as the importer does, and reads the pin back."""
        seen = {}

        class Pinning(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                own_eboekhouden_settings(cls, self.company, TOKEN, api_url="https://pin.invalid")

            def test_reads_the_pin(self):
                settings = frappe.get_single(SETTINGS)
                seen.update(token=settings.get_password("api_token"), mask=settings.api_token)
                seen.update(url=settings.api_url, company=settings.default_company)
                _create_importer_commit_4753()
                frappe.db.sql(
                    "insert into tabSingles (doctype, field, value) values (%s, 'x', '1')", UNCOMMITTED
                )
                seen.update(cached=frappe.get_cached_doc(SETTINGS, SETTINGS).default_company)

        self.addCleanup(_cleanup_uncommitted_4753)
        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromTestCase(Pinning).run(result)
        self.assertEqual((result.testsRun, result.errors, result.failures), (1, [], []))
        self.assertEqual((seen["token"], seen["url"]), (TOKEN, "https://pin.invalid"))
        self.assertEqual((seen["company"], seen["cached"]), (self.company, self.company))
        self.assertTrue(seen["mask"], "production code tests `if not settings.api_token`")

    def _store_4753(self, singles, auth):
        _cleanup_eboekhouden_settings(singles, auth)
        return _stored_4753()

    def test_an_empty_token_is_empty_again(self):
        before = self._store_4753([("api_token", None), ("default_company", None)], [])
        self._run_a_class_4753()
        frappe.db.rollback()  # what the framework's class cleanup does next
        self.assertEqual(_stored_4753(), before)
        self.assertFalse(frappe.get_single(SETTINGS).api_token)

    def test_what_the_class_left_uncommitted_is_discarded(self):
        self._run_a_class_4753()
        frappe.db.rollback()
        self.assertFalse(_uncommitted_4753(), "the cleanup committed a write the class never committed")

    def test_a_cached_document_does_not_outlive_the_class(self):
        self._store_4753([("api_token", None), ("default_company", None)], [])
        self._run_a_class_4753()
        self.assertFalse(frappe.get_cached_doc(SETTINGS, SETTINGS).default_company)

    def test_a_token_this_site_cannot_decrypt_survives(self):
        before = self._store_4753(
            [("api_token", "***"), ("default_company", self.company)], [("not-decryptable-4753", 1)]
        )
        self._run_a_class_4753()
        frappe.db.rollback()
        self.assertTrue(_stored_4753() == before, "the stored token changed")  # does not print the token

    def test_a_company_that_was_deleted_meanwhile_is_not_put_back(self):
        self._store_4753([("default_company", self.company)], [])
        frappe.db.set_single_value(SETTINGS, "default_company", "Deleted Company 4753")
        self._run_a_class_4753()
        self.assertFalse(frappe.db.get_single_value(SETTINGS, "default_company"))
        self.assertIsNone(get_decrypted_password(SETTINGS, SETTINGS, "api_token", raise_exception=False))
