#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Safeguard tests for the destructive financial-data utilities in
verenigingen/utils/nuke_financial_data.py

``nuke_all_financial_data`` is a whitelisted @critical_api(ADMIN) endpoint that
permanently deletes every financial transaction for the company. Actually
running the deletion is out of scope for a unit suite (it is destructive by
design), but the ONE invariant we must never regress is its confirmation guard:

    a wrong / missing ``confirm`` value must return the safety-check error and
    perform NO destructive action whatsoever.

Design notes (why these tests look the way they do):

* We exercise the RAW function (``nuke_all_financial_data.__wrapped__``), i.e.
  the guard as written, NOT the decorated HTTP entrypoint. The @critical_api
  input sanitizer strips surrounding whitespace, so a padded token like
  " YES_DELETE_ALL_FINANCIAL_DATA " reaches the body as the exact token and
  legitimately passes the guard. Testing the raw body isolates the guard's
  exact-match contract from that orthogonal (and harmless) sanitization.

* Every call runs with ``frappe.db`` fully replaced by a MagicMock, plus
  ``get_doc``/``delete_doc``/``clear_cache`` patched out. This makes the tests
  destruction-proof: even if a regression broke the guard, the deletion body
  would hit the mock, never a real database. A broken guard is then caught by
  ``mock_db.sql.assert_not_called()`` on the reject path rather than by wiping
  data.

Run with:
    bench --site test_site_1 run-tests --app verenigingen \
        --module verenigingen.tests.financial.test_nuke_financial_data_safeguards
"""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils import nuke_financial_data
from verenigingen.utils.nuke_financial_data import (
    check_financial_data_status,
    nuke_all_financial_data,
    nuke_gl_entries_older_than,
)

# The accepted confirmation tokens, one per destructive function. Duplicated
# here on purpose: if someone changes a token in the source, this test should
# force a conscious update.
VALID_CONFIRM = "YES_DELETE_ALL_FINANCIAL_DATA"
VALID_CONFIRM_GL = "YES_DELETE_GL_ENTRIES"
# The mocked tests never reach a real company; any name passes the (mocked) existence check.
MOCK_COMPANY = "Mocked Test Company"


def _fully_unwrap(fn):
    """Peel every decorator layer down to the pure guard body.

    A single ``__wrapped__`` only removes the outermost wrapper, which still
    includes the @critical_api input sanitizer (it strips surrounding
    whitespace). We want the raw exact-match guard, so unwind all the way.
    """
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


# The raw, undecorated guard bodies — exact-match, no input sanitization.
_raw_nuke = _fully_unwrap(nuke_all_financial_data)
_raw_nuke_gl = _fully_unwrap(nuke_gl_entries_older_than)
_raw_status = _fully_unwrap(check_financial_data_status)

# Values the exact-match guard must reject. Covers the default, empty, case and
# whitespace near-misses, and truncation.
REJECTED_CONFIRMS = [
    "NO",
    "",
    "no",
    "yes_delete_all_financial_data",  # wrong case
    " YES_DELETE_ALL_FINANCIAL_DATA ",  # padded (raw guard does NOT strip)
    "YES_DELETE_ALL_FINANCIAL_DAT",  # truncated
    "YES",
]


@contextmanager
def _destruction_proof_db():
    """
    Replace the whole destructive surface with mocks and yield the db mock.

    All COUNT(*) queries return 0 and all row-list queries (as_dict=True) return
    [], so if execution ever reaches the deletion body it is a harmless no-op
    against the mock — never the real database.
    """
    mock_db = MagicMock()

    def _sql(*_args, **kwargs):
        return [] if kwargs.get("as_dict") else [[0]]

    mock_db.sql.side_effect = _sql

    with patch.object(nuke_financial_data.frappe, "db", mock_db), patch.object(
        nuke_financial_data.frappe, "get_doc"
    ), patch.object(nuke_financial_data.frappe, "delete_doc"), patch.object(
        nuke_financial_data.frappe, "clear_cache"
    ):
        yield mock_db


class TestNukeFinancialDataSafeguards(EnhancedTestCase):
    """The confirmation guard must block every non-exact confirm value."""

    def test_rejected_confirms_return_safety_error_and_touch_nothing(self):
        """Every non-exact confirm returns the safety error and runs no DB op."""
        for confirm in REJECTED_CONFIRMS:
            with self.subTest(confirm=repr(confirm)):
                with _destruction_proof_db() as mock_db:
                    result = _raw_nuke(company=MOCK_COMPANY, confirm=confirm)

                self.assertIsInstance(result, dict)
                self.assertEqual(result.get("error"), "Safety check failed")
                # Must NOT look like a successful run.
                self.assertNotIn("success", result)
                self.assertNotIn("deleted", result)
                # The strong invariant: the guard returned before any DB access.
                mock_db.sql.assert_not_called()

    def test_default_confirm_is_safe(self):
        """Calling with no confirm argument (default) must not proceed."""
        with _destruction_proof_db() as mock_db:
            result = _raw_nuke(company=MOCK_COMPANY)

        self.assertEqual(result.get("error"), "Safety check failed")
        mock_db.sql.assert_not_called()

    def test_exact_token_passes_guard(self):
        """
        Positive control / guard-boundary check.

        The exact token must be ACCEPTED by the guard: execution proceeds into
        the (fully mocked) deletion body, so the return is NOT the safety-check
        error and the db mock IS exercised. This proves the ``assert_not_called``
        checks above are meaningful — the mock can be reached, and only the guard
        keeps the reject paths away from it.
        """
        with _destruction_proof_db() as mock_db:
            result = _raw_nuke(company=MOCK_COMPANY, confirm=VALID_CONFIRM)

        self.assertNotEqual(result.get("error"), "Safety check failed")
        self.assertTrue(mock_db.sql.called)


class TestNukeGLEntriesSafeguards(EnhancedTestCase):
    """`nuke_gl_entries_older_than` must also refuse to run without its token.

    This function is the more dangerous of the two: no per-entry token existed
    before, and a mistaken small ``minutes`` deletes essentially all GL entries.
    """

    # Every value here must be rejected — including VALID_CONFIRM, the OTHER
    # function's token, which must not unlock this one.
    REJECTED = REJECTED_CONFIRMS + [VALID_CONFIRM]

    def test_rejected_confirms_return_safety_error_and_touch_nothing(self):
        for confirm in self.REJECTED:
            with self.subTest(confirm=repr(confirm)):
                with _destruction_proof_db() as mock_db:
                    result = _raw_nuke_gl(minutes=0, confirm=confirm)

                self.assertEqual(result.get("error"), "Safety check failed")
                self.assertNotIn("success", result)
                self.assertNotIn("deleted", result)
                mock_db.sql.assert_not_called()

    def test_default_confirm_is_safe(self):
        """Default call (and the risky minutes=0) must not proceed."""
        with _destruction_proof_db() as mock_db:
            result = _raw_nuke_gl(minutes=0)

        self.assertEqual(result.get("error"), "Safety check failed")
        mock_db.sql.assert_not_called()

    def test_exact_token_passes_guard(self):
        """Positive control: the exact GL token proceeds into the mocked body."""
        with _destruction_proof_db() as mock_db:
            result = _raw_nuke_gl(minutes=30, confirm=VALID_CONFIRM_GL)

        self.assertNotEqual(result.get("error"), "Safety check failed")
        self.assertTrue(mock_db.sql.called)


TABLE_DOCTYPES = [
    "GL Entry",
    "Payment Ledger Entry",
    "Stock Ledger Entry",
    "Journal Entry",
    "Payment Entry",
    "Sales Invoice",
    "Purchase Invoice",
]


def _insert_company(prefix):
    """A bare Company row (no chart of accounts): enough for the existence check."""
    name = f"{prefix} {frappe.generate_hash(length=6)}"
    frappe.get_doc(
        {
            "doctype": "Company",
            "name": name,
            "company_name": name,
            "abbr": frappe.generate_hash(length=5).upper(),
            "default_currency": "EUR",
        }
    ).db_insert()
    return name


def _insert_rows(company, doctype, how_many):
    """Real rows written straight to the table, scoped to ``company``."""
    for _ in range(how_many):
        frappe.get_doc(
            {"doctype": doctype, "name": frappe.generate_hash(length=12), "company": company, "docstatus": 0}
        ).db_insert()


def _counts(company):
    return {dt: frappe.db.count(dt, {"company": company}) for dt in TABLE_DOCTYPES}


class TestNukeRequiresExplicitCompany(EnhancedTestCase):
    """#4543 (ruling 2026-12-19): the company is a required argument, never a default.

    The destructive tests run on REAL rows, inside the test transaction: ``frappe.db.commit``
    is stubbed to a no-op so the whole delete is rolled back at the end, whatever it deleted.
    Both companies are throwaway rows created here; no real company is named anywhere.
    """

    def setUp(self):
        super().setUp()
        self.target = _insert_company("Nuke Target")
        self.control = _insert_company("Nuke Control")
        # Different counts per table, so a preview that read the wrong company cannot match by luck.
        self.target_rows = {dt: i + 1 for i, dt in enumerate(TABLE_DOCTYPES)}
        self.control_rows = {dt: i + 3 for i, dt in enumerate(TABLE_DOCTYPES)}
        for dt in TABLE_DOCTYPES:
            _insert_rows(self.target, dt, self.target_rows[dt])
            _insert_rows(self.control, dt, self.control_rows[dt])
        self.assertEqual(_counts(self.target), self.target_rows)
        self.assertEqual(_counts(self.control), self.control_rows)
        # Make the settings company the CONTROL: a "fall back to the settings company" fix then
        # aims the delete at the control's books, whatever the site's own default_company is (CI: blank).
        previous = frappe.db.get_single_value("E-Boekhouden Settings", "default_company")
        frappe.db.set_single_value("E-Boekhouden Settings", "default_company", self.control)
        self.addCleanup(frappe.db.set_single_value, "E-Boekhouden Settings", "default_company", previous)

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    def _delete(self, company):
        with patch.object(frappe.db, "commit"), patch.object(frappe, "clear_cache"):
            return _raw_nuke(company=company, confirm=VALID_CONFIRM)

    def test_call_without_company_is_refused(self):
        with _destruction_proof_db() as mock_db:
            with self.assertRaises(TypeError):
                _raw_nuke(confirm=VALID_CONFIRM)
            with self.assertRaises(TypeError):
                _raw_status()
        mock_db.sql.assert_not_called()

    def test_empty_or_unknown_company_is_refused_before_any_delete(self):
        for company in ("", None, "   ", "No Such Company " + frappe.generate_hash(length=6)):
            with self.subTest(company=repr(company)):
                with self.assertRaises(frappe.ValidationError):
                    self._delete(company)
                with self.assertRaises(frappe.ValidationError):
                    _raw_status(company)
                self.assertEqual(_counts(self.target), self.target_rows)
                self.assertEqual(_counts(self.control), self.control_rows)

    def test_preview_reports_only_the_named_company(self):
        status = _raw_status(self.target)
        expected = {
            "GL Entries": self.target_rows["GL Entry"],
            "Payment Ledger Entries": self.target_rows["Payment Ledger Entry"],
            "Journal Entries": self.target_rows["Journal Entry"],
            "Payment Entries": self.target_rows["Payment Entry"],
            "Sales Invoices": self.target_rows["Sales Invoice"],
            "Purchase Invoices": self.target_rows["Purchase Invoice"],
            "Stock Ledger Entries": self.target_rows["Stock Ledger Entry"],
        }
        for label, count in expected.items():
            self.assertEqual(status[label], count, label)
        self.assertNotEqual(self.target_rows, self.control_rows)  # control: the two companies differ

    def test_delete_leaves_the_other_companys_rows_intact(self):
        result = self._delete(self.target)

        self.assertTrue(result.get("success"), result)
        self.assertEqual(_counts(self.control), self.control_rows)
        self.assertEqual(result["errors"], [])
        # Positive control: the target really was deleted, in every table.
        self.assertEqual(_counts(self.target), dict.fromkeys(TABLE_DOCTYPES, 0))


class TestNukeFastScriptRequiresCompany(EnhancedTestCase):
    """scripts/cleanup/nuke_financial_data_fast.py takes the same required company (#4543)."""

    def _load(self):
        import importlib.util
        import os

        import verenigingen

        path = os.path.join(
            os.path.dirname(os.path.dirname(verenigingen.__file__)),
            "scripts",
            "cleanup",
            "nuke_financial_data_fast.py",
        )
        spec = importlib.util.spec_from_file_location("nuke_financial_data_fast_under_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module, _fully_unwrap(module.nuke_financial_data_fast)

    def test_company_is_required_and_checked_before_any_delete(self):
        """Real db, no mock: every refusal happens before the first statement, so nothing is touched."""
        _module, raw_fast = self._load()
        control = _insert_company("Nuke Fast Control")
        _insert_rows(control, "GL Entry", 2)
        try:
            with self.assertRaises(TypeError):
                raw_fast(confirm="YES_DELETE_ALL")
            for company in ("", None, "No Such Company " + frappe.generate_hash(length=6)):
                with self.subTest(company=repr(company)):
                    with self.assertRaises(frappe.ValidationError):
                        raw_fast(company=company, confirm="YES_DELETE_ALL")
            self.assertEqual(frappe.db.count("GL Entry", {"company": control}), 2)
        finally:
            frappe.db.rollback()


class TestCleanImportNamesItsCompany(EnhancedTestCase):
    """The clean import is the in-app caller: it must hand the nuke ITS company (#4543)."""

    def test_clean_import_deletes_for_the_managers_company_only(self):
        from verenigingen.e_boekhouden.utils.import_manager import EBoekhoudenImportManager

        manager = EBoekhoudenImportManager.__new__(EBoekhoudenImportManager)
        manager.company = _insert_company("Nuke Import Mgr")
        self.addCleanup(frappe.db.rollback)
        stub = MagicMock(return_value={"success": True, "deleted": {"GL Entries": 2}})

        with patch("verenigingen.utils.nuke_financial_data.nuke_all_financial_data", stub):
            total = manager._delete_existing_imports()

        self.assertEqual(total, 2)
        stub.assert_called_once_with(company=manager.company, confirm=VALID_CONFIRM)


class TestPreviewCleanImportWiring(EnhancedTestCase):
    """preview_clean_import previews the settings company, and says so when none is set (#4543)."""

    def setUp(self):
        super().setUp()
        previous = frappe.db.get_single_value("E-Boekhouden Settings", "default_company")
        self.addCleanup(frappe.db.rollback)
        self.addCleanup(frappe.db.set_single_value, "E-Boekhouden Settings", "default_company", previous)
        self.settings_company = _insert_company("Nuke Preview Settings")
        self.other = _insert_company("Nuke Preview Other")
        _insert_rows(self.settings_company, "GL Entry", 7)
        _insert_rows(self.other, "GL Entry", 11)
        frappe.db.set_single_value("E-Boekhouden Settings", "default_company", self.settings_company)

    def _preview(self):
        from verenigingen.e_boekhouden.api.eboekhouden_clean_reimport import preview_clean_import

        return _fully_unwrap(preview_clean_import)()

    def test_preview_reports_the_settings_companys_counts(self):
        # 7 is distinctive: no stock test company holds exactly 7 GL entries by accident.
        self.assertEqual(self._preview()["data_to_delete"]["GL Entries"], 7)

    def test_preview_without_a_settings_company_names_the_setting(self):
        for value in ("", self.other + " missing"):
            with self.subTest(value=value):
                frappe.db.set_single_value("E-Boekhouden Settings", "default_company", value)
                with self.assertRaises(frappe.ValidationError) as ctx:
                    self._preview()
                self.assertIn("E-Boekhouden Settings > Default Company", str(ctx.exception))

    def test_blank_or_unknown_manager_company_names_the_setting(self):
        from verenigingen.e_boekhouden.utils.import_manager import EBoekhoudenImportManager

        for value in ("", None, "No Such Company"):
            with self.subTest(value=value):
                manager = EBoekhoudenImportManager.__new__(EBoekhoudenImportManager)
                manager.company = value
                with self.assertRaises(frappe.ValidationError) as ctx:
                    manager._delete_existing_imports()
                self.assertIn("E-Boekhouden Settings > Default Company", str(ctx.exception))
