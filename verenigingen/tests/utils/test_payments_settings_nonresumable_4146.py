"""#4146: ``get_payments_settings`` must not swallow a 1213/1205, nor write after a failed read.

The getter wrapped ``frappe.get_single`` in ``except Exception`` + ``frappe.logger()`` and then
fell through to ``settings_doc.insert(...)`` + a bare ``frappe.db.commit()``. Two harms:

* a deadlock/lock timeout never reached the caller (it sits on the Sales Invoice ``validate``
  path), and the fallthrough wrote and committed on the transaction the server had just killed;
* ANY failed read (a dropped connection, say) was followed by an insert of an EMPTY settings
  doc, which for a Single replaces the stored values, and a commit that made it permanent.

``frappe.get_single`` never needs the lazy create: on a site whose Single has no rows at all it
still returns a default document (asserted below), so the fallthrough was only ever reached
after a failure.

FAULT INJECTION: ``frappe.get_single`` is wrapped to raise ONLY for this doctype; every other
caller gets the real function. The transaction is not actually killed, only the exception type
is injected. ``Document.insert`` and ``frappe.db.commit`` are spied with call-through wrappers,
so a real insert/commit still happens when the code under test makes one.
"""

import contextlib
from unittest import mock

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.settings_utils import get_payments_settings

DT = "Verenigingen Payments Settings"


class TestPaymentsSettingsNonResumable4146(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self._stack = contextlib.ExitStack()  # replaced per subTest in the loops below
        self.addCleanup(lambda: self._stack.close())

    def _payments_singles_rows_4146(self):
        return sorted(
            frappe.db.sql("select field, value from tabSingles where doctype=%s", DT)
        )

    def _payments_settings_inserted_4146(self, insert):
        """True if Document.insert ran on the settings doc (log_error legitimately inserts an Error Log)."""
        return any(call.args[0].doctype == DT for call in insert.call_args_list)

    def _fault_payments_read_4146(self, exc_factory):
        real = frappe.get_single
        hits = []

        def _fake(doctype, *args, **kwargs):
            if doctype == DT:
                hits.append(1)
                raise exc_factory()
            return real(doctype, *args, **kwargs)

        # Mock justified: fault injection at the one read under test (call-through for others)
        self._stack.enter_context(mock.patch.object(frappe, "get_single", side_effect=_fake))
        return hits

    def _write_spies_4146(self):
        # Mock justified: call-through spies, so a real write/commit still happens and is counted
        from frappe.model.document import Document

        commit = self._stack.enter_context(mock.patch.object(frappe.db, "commit", wraps=frappe.db.commit))
        insert = self._stack.enter_context(
            mock.patch.object(Document, "insert", autospec=True, side_effect=Document.insert)
        )
        return commit, insert

    def test_deadlock_and_lock_timeout_propagate_without_insert_or_commit(self):
        for exc in (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
            with self.subTest(exc=exc.__name__), contextlib.ExitStack() as self._stack:
                hits = self._fault_payments_read_4146(lambda exc=exc: exc("(db error)"))
                commit, insert = self._write_spies_4146()
                with self.assertRaises(exc):
                    get_payments_settings()
                self.assertEqual(len(hits), 1, "must fail on the first read, not retry or fall through")
                self.assertFalse(self._payments_settings_inserted_4146(insert), "no insert after a non-resumable DB error")
                self.assertFalse(commit.called, "no commit after a non-resumable DB error")

    def test_ordinary_read_failure_returns_none_without_overwriting_stored_values(self):
        """The fallthrough inserted an empty doc over the stored Single and committed it."""
        before = self._payments_singles_rows_4146()
        self.assertTrue(before, "fixture: the site must hold stored settings for this to discriminate")
        self._fault_payments_read_4146(lambda: RuntimeError("not a db error"))
        commit, insert = self._write_spies_4146()
        self.expectErrorLog("Verenigingen Payments Settings")
        self.assertIsNone(get_payments_settings())
        self.assertFalse(self._payments_settings_inserted_4146(insert))
        self.assertFalse(commit.called)
        self.assertEqual(self._payments_singles_rows_4146(), before)

    def test_normal_read_returns_the_settings_document_without_writing(self):
        commit, insert = self._write_spies_4146()
        settings = get_payments_settings()
        self.assertEqual(settings.doctype, DT)
        self.assertFalse(self._payments_settings_inserted_4146(insert))
        self.assertFalse(commit.called)

    def test_get_single_returns_a_document_even_with_no_stored_rows(self):
        """Premise: the lazy-create fallthrough is not needed for a missing Single."""
        before = self._payments_singles_rows_4146()
        frappe.db.sql("delete from tabSingles where doctype=%s", DT)
        frappe.clear_document_cache(DT, DT)
        self.addCleanup(self._put_back_payments_singles_4146, before)
        settings = get_payments_settings()
        self.assertEqual(settings.doctype, DT)

    def _put_back_payments_singles_4146(self, rows):
        frappe.db.sql("delete from tabSingles where doctype=%s", DT)
        for field, value in rows:
            frappe.db.sql(
                "insert into tabSingles (doctype, field, value) values (%s, %s, %s)", (DT, field, value)
            )
        frappe.clear_document_cache(DT, DT)

    def test_sales_invoice_save_propagates_deadlock_and_lock_timeout(self):
        """Real flow: Sales Invoice.save() -> validate hook -> get_payments_settings."""
        member = self.create_test_member(first_name="NonRes", last_name="Pay", birth_date="1990-01-01")
        submitted = self.create_test_sales_invoice(member.name)
        # A draft copy: validate hooks only run on a doc that is being saved as a draft.
        invoice = frappe.copy_doc(submitted)
        invoice.docstatus = 0
        invoice.insert()
        for exc in (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
            with self.subTest(exc=exc.__name__), contextlib.ExitStack() as self._stack:
                hits = self._fault_payments_read_4146(lambda exc=exc: exc("(db error)"))
                commit, insert = self._write_spies_4146()
                with self.assertRaises(exc):
                    frappe.get_doc("Sales Invoice", invoice.name).save()
                self.assertTrue(hits, "the fault must have been hit on the validate path")
                self.assertFalse(self._payments_settings_inserted_4146(insert))
                self.assertFalse(commit.called)
