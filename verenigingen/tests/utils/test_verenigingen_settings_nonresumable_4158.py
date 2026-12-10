"""#4158: ``get_verenigingen_settings`` must not swallow a 1213/1205, nor write after a failed read.

Same shape as #4146. The getter wrapped ``frappe.get_single`` in ``except Exception`` +
``frappe.logger()`` and then fell through to ``create_default_verenigingen_settings()``, which
ends in ``Document.insert`` (a Single's insert deletes the stored rows first, #1957). A deadlock
therefore carried on into a write on a dead transaction, and any other failed read could replace
the stored settings.

``frappe.get_single`` never needs the lazy create: with zero stored rows it still returns a
default document (asserted below), so the fallthrough was only ever reached after a failure.
Fresh installs create the settings through ``create_default_verenigingen_settings`` called
directly from ``execute_after_install`` and the after-migrate hook, not through this getter.

FAULT INJECTION: the read under test is wrapped to raise ONLY for the named doctype; everything
else calls through. The transaction is not actually killed, only the exception type is injected.
``Document.insert`` and ``frappe.db.commit`` are spied with call-through wrappers, so a real
write still happens (and is counted) if the code under test makes one.
"""

import contextlib
from unittest import mock

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils import settings_utils
from verenigingen.utils.settings_utils import get_verenigingen_settings

DT = "Verenigingen Settings"

# (getter, kwargs, object whose attribute the getter reads through, attribute, doctype it reads)
READ_ONLY_GETTERS_4158 = (
    (settings_utils.get_e_boekhouden_settings, frappe, "get_single", "E-Boekhouden Settings"),
    (settings_utils.get_system_settings, frappe, "get_single", "System Settings"),
    (settings_utils.get_domain_settings, frappe, "get_single", "Domain Settings"),
    (settings_utils.get_brand_settings, frappe, "get_single", "Brand Settings"),
    (settings_utils.get_mollie_settings, frappe.db, "exists", "Mollie Settings"),
    (settings_utils.get_mollie_api_key, frappe.db, "exists", "Mollie Settings"),
    (settings_utils.is_mollie_enabled, frappe.db, "exists", "Mollie Settings"),
    (settings_utils.get_e_boekhouden_api_credentials, frappe, "get_doc", "E-Boekhouden Settings"),
    (settings_utils.is_e_boekhouden_enabled, frappe.db, "get_single_value", "E-Boekhouden Settings"),
)


class TestVerenigingenSettingsNonResumable4158(EnhancedTestCase):
    def _settings_singles_rows_4158(self):
        return sorted(frappe.db.sql("select field, value from tabSingles where doctype=%s", DT))

    def _settings_inserted_4158(self, insert):
        """True if Document.insert ran on the settings doc (log_error legitimately inserts an Error Log)."""
        return any(call.args[0].doctype == DT for call in insert.call_args_list)

    def _fault_read_4158(self, stack, owner, attr, doctype, exc_factory):
        real = getattr(owner, attr)
        hits = []

        def _fake(first, *args, **kwargs):
            target = first if isinstance(first, str) else getattr(first, "get", lambda *_: None)("doctype")
            if target == doctype:
                hits.append(1)
                raise exc_factory()
            return real(first, *args, **kwargs)

        # Mock justified: fault injection at the one read under test (call-through for others)
        stack.enter_context(mock.patch.object(owner, attr, side_effect=_fake))
        return hits

    def _write_spies_4158(self, stack):
        # Mock justified: call-through spies, so a real write/commit still happens and is counted
        from frappe.model.document import Document

        commit = stack.enter_context(mock.patch.object(frappe.db, "commit", wraps=frappe.db.commit))
        insert = stack.enter_context(
            mock.patch.object(Document, "insert", autospec=True, side_effect=Document.insert)
        )
        return commit, insert

    def test_deadlock_and_lock_timeout_propagate_without_insert_or_commit(self):
        for exc in (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
            with self.subTest(exc=exc.__name__), contextlib.ExitStack() as stack:
                hits = self._fault_read_4158(stack, frappe, "get_single", DT, lambda exc=exc: exc("(db error)"))
                commit, insert = self._write_spies_4158(stack)
                with self.assertRaises(exc):
                    get_verenigingen_settings()
                self.assertEqual(len(hits), 1, "must fail on the first read, not retry or fall through")
                self.assertFalse(self._settings_inserted_4158(insert), "no insert after a non-resumable error")
                self.assertFalse(commit.called, "no commit after a non-resumable error")

    def test_ordinary_read_failure_returns_none_without_overwriting_stored_values(self):
        """The fallthrough ran create_default_verenigingen_settings after any failed read."""
        before = self._settings_singles_rows_4158()
        self.assertTrue(before, "fixture: the site must hold stored settings for this to discriminate")
        with contextlib.ExitStack() as stack:
            self._fault_read_4158(stack, frappe, "get_single", DT, lambda: RuntimeError("not a db error"))
            commit, insert = self._write_spies_4158(stack)
            create = stack.enter_context(
                mock.patch(
                    "verenigingen.setup.create_default_verenigingen_settings",
                    wraps=__import__("verenigingen.setup", fromlist=["x"]).create_default_verenigingen_settings,
                )
            )  # Mock justified: call-through spy
            self.expectErrorLog("Verenigingen Settings")
            self.assertIsNone(get_verenigingen_settings())
            self.assertFalse(create.called, "the create path must not run after a failed read")
            self.assertFalse(self._settings_inserted_4158(insert))
            self.assertFalse(commit.called)
        self.assertEqual(self._settings_singles_rows_4158(), before)

    def test_normal_read_returns_the_settings_document_without_writing(self):
        with contextlib.ExitStack() as stack:
            commit, insert = self._write_spies_4158(stack)
            settings = get_verenigingen_settings()
            self.assertEqual(settings.doctype, DT)
            self.assertFalse(self._settings_inserted_4158(insert))
            self.assertFalse(commit.called)

    def test_get_single_returns_a_document_even_with_no_stored_rows(self):
        """Premise: the lazy-create fallthrough is not needed for a missing Single."""
        before = self._settings_singles_rows_4158()
        self.addCleanup(self._put_back_singles_4158, before)
        frappe.db.sql("delete from tabSingles where doctype=%s", DT)
        frappe.clear_document_cache(DT, DT)
        with contextlib.ExitStack() as stack:
            commit, insert = self._write_spies_4158(stack)
            settings = get_verenigingen_settings()
            self.assertEqual(settings.doctype, DT)
            self.assertFalse(self._settings_inserted_4158(insert))
            self.assertFalse(commit.called)
        self.assertEqual(self._settings_singles_rows_4158(), [])

    def _put_back_singles_4158(self, rows):
        frappe.db.sql("delete from tabSingles where doctype=%s", DT)
        for field, value in rows:
            frappe.db.sql(
                "insert into tabSingles (doctype, field, value) values (%s, %s, %s)", (DT, field, value)
            )
        frappe.clear_document_cache(DT, DT)

    def test_read_only_getters_propagate_deadlock_and_lock_timeout(self):
        """The nine read-only getters swallowed 1213/1205 into None/False (one clause each)."""
        for getter, owner, attr, doctype in READ_ONLY_GETTERS_4158:
            for exc in (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
                with self.subTest(getter=getter.__name__, exc=exc.__name__), contextlib.ExitStack() as stack:
                    hits = self._fault_read_4158(stack, owner, attr, doctype, lambda exc=exc: exc("(db error)"))
                    with self.assertRaises(exc):
                        getter()
                    self.assertTrue(hits, "the injected fault must have been reached")

    def test_read_only_getters_still_swallow_an_ordinary_failure(self):
        """Control: only the non-resumable classes escape; an ordinary error keeps its old answer."""
        for getter, owner, attr, doctype in READ_ONLY_GETTERS_4158:
            with self.subTest(getter=getter.__name__), contextlib.ExitStack() as stack:
                hits = self._fault_read_4158(stack, owner, attr, doctype, lambda: RuntimeError("ordinary"))
                self.assertIn(getter(), (None, False))
                self.assertTrue(hits)
