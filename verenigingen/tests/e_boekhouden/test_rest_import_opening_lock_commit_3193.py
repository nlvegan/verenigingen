"""#3193: a lock error at the opening-balance ``submit()`` must not leave a committed draft.

``_import_opening_balances`` does ``je.save()`` then ``je.submit()``. With a 1205 at submit() the
draft Opening Entry is already written and the transaction is still live, and
``start_full_rest_import``'s abort handler then ``frappe.db.commit()``s it. The rerun's existence
check has no docstatus filter, so it answers "Opening balances already imported" for the draft
and never books the opening balance.

Drives the REAL flow ``start_full_rest_import(.., mutation_types=[0])``. The only seams are the
REST iterator and the EBoekhoudenAPI HTTP boundary. The lock error is injected at the DRIVER
(``Cursor.execute``) on the ``UPDATE `tabJournal Entry``` that ``submit()`` issues: below
``je.submit()``, ``_import_opening_balances`` and the abort handler, i.e. below every layer that
re-raises or swallows. Probe shortcut, stated: the error is injected, not provoked, and no
server lock is provoked. For 1213 the injector first issues a real ``ROLLBACK`` on the cursor,
as the server does (the whole transaction and its savepoints are gone, so a raw
``ROLLBACK TO SAVEPOINT`` would raise 1305); for 1205 only the failed statement is undone and
the transaction stays live.
"""

from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import today

from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import (
    _import_opening_balances,
    start_full_rest_import,
)
from verenigingen.tests.e_boekhouden.test_opening_balance_import import _OpeningBalanceBase

def _lock_error_with_server_rollback_3193(fragment, startswith, code):
    """Driver-level injector: the first matching statement raises OperationalError(code).
    For 1213 a real ROLLBACK is issued first, which is what the server does."""
    hits = []
    cursor_cls = frappe.db._cursor.__class__
    real_execute = cursor_cls.execute

    def execute(cursor, query, *args, **kwargs):
        if isinstance(query, str) and query.lstrip().upper().startswith(startswith) and fragment in query:
            hits.append(query)
            if len(hits) == 1:
                if code == 1213:
                    real_execute(cursor, "ROLLBACK")
                raise frappe.db.OperationalError(code, "injected at the driver")
        return real_execute(cursor, query, *args, **kwargs)

    # Mock justified: fault injection at the driver; calls through for every other statement
    return patch.object(cursor_cls, "execute", execute), hits


_API = "verenigingen.e_boekhouden.utils.eboekhouden_api.EBoekhoudenAPI"
_ITERATOR = "verenigingen.e_boekhouden.utils.eboekhouden_rest_iterator.EBoekhoudenRESTIterator"


class _OpeningIterator3193:
    """Stand-in for the REST iterator: type 0 returns two rows, anything else nothing."""

    def __init__(self, rows):
        self._rows = rows

    def __call__(self):
        return self

    def fetch_mutations_by_type(self, mutation_type, limit=500):
        return list(self._rows) if mutation_type == 0 else []


class TestRestImportOpeningLockCommit3193(_OpeningBalanceBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._create_settings_3193()

    @classmethod
    def tearDownClass(cls):
        cls._cleanup_settings_3193()
        super().tearDownClass()

    @classmethod
    def _create_settings_3193(cls):
        from frappe.utils.password import set_encrypted_password

        settings = frappe.get_single("E-Boekhouden Settings")
        cls._orig_company_3193 = settings.default_company
        cls._orig_token_3193 = settings.get_password("api_token", raise_exception=False)
        settings.default_company = cls.company
        settings.api_token = "test-token-dummy"
        settings.save(ignore_permissions=True)
        set_encrypted_password("E-Boekhouden Settings", "E-Boekhouden Settings", "test-token-dummy", "api_token")
        frappe.db.commit()

    @classmethod
    def _cleanup_settings_3193(cls):
        from frappe.utils.password import set_encrypted_password

        settings = frappe.get_single("E-Boekhouden Settings")
        original = cls._orig_company_3193
        if original and not frappe.db.exists("Company", original):
            original = None
        settings.default_company = original or cls.company
        settings.api_token = cls._orig_token_3193 or "test-token-dummy"
        settings.save(ignore_permissions=True)
        set_encrypted_password(
            "E-Boekhouden Settings", "E-Boekhouden Settings", cls._orig_token_3193 or "", "api_token"
        )
        frappe.db.commit()

    def _cleanup_opening_je_3193(self):
        # start_full_rest_import commits, so what it left is not rolled back by the harness
        self._delete_existing_ob()
        frappe.db.commit()

    def setUp(self):
        super().setUp()
        self._cleanup_opening_je_3193()

    def tearDown(self):
        self._cleanup_opening_je_3193()
        super().tearDown()

    def _rows_3193(self):
        return [
            {"id": 1, "ledgerId": self.LEDGERS["asset"], "amount": 1000.0, "date": today()},
            {"id": 2, "ledgerId": self.LEDGERS["liability"], "amount": 1000.0, "date": today()},
        ]

    def _api_3193(self):
        api = MagicMock()
        api.make_request.return_value = {
            "success": True,
            "status_code": 200,
            "data": frappe.as_json(self._rows_3193()),
        }
        return api

    def _migration_3193(self):
        doc = frappe.new_doc("E-Boekhouden Migration")
        doc.migration_name = f"Probe 3193 {frappe.generate_hash(length=6)}"
        doc.migration_status = "Draft"
        doc.company = self.company
        doc.migrate_transactions = 1
        doc.insert()
        return doc

    def _run_import_3193(self, migration):
        self.expectErrorLog("eBoekhouden Import - Custom Types")
        self.expectErrorLog("Opening Balances Complete")
        self.expectErrorLog("Savepoint rollback skipped")  # the 1213 case: the tolerated 1305
        with patch(_ITERATOR, new=_OpeningIterator3193(self._rows_3193())), patch(
            _API, return_value=self._api_3193()
        ):
            return start_full_rest_import(migration.name, mutation_types=[0])

    def _opening_jes_3193(self):
        return frappe.get_all(
            "Journal Entry",
            filters={"eboekhouden_mutation_nr": "OPENING_BALANCE"},
            fields=["name", "docstatus"],
        )

    def test_lock_error_at_submit_leaves_no_committed_draft_and_rerun_books_it(self):
        for code in (1213, 1205):
            with self.subTest(code=code):
                self._cleanup_opening_je_3193()
                migration = self._migration_3193()
                inject, hits = _lock_error_with_server_rollback_3193("`tabJournal Entry`", ("UPDATE",), code)
                with inject:
                    first = self._run_import_3193(migration)
                self.assertTrue(hits, "the injection must have fired at the Journal Entry UPDATE")
                self.assertIn("ABORTED", " ".join(first.get("errors") or [str(first)]))
                self.assertEqual(
                    self._opening_jes_3193(),
                    [],
                    "the abort handler's commit must not persist the half-written draft",
                )

                second = self._run_import_3193(self._migration_3193())
                self.assertTrue(second["success"], second)
                booked = self._opening_jes_3193()
                self.assertEqual([je.docstatus for je in booked], [1], "the rerun must book a SUBMITTED JE")

    def test_abort_commit_keeps_work_written_before_the_savepoint(self):
        """A 1205 abort commits the transaction: a row written before the savepoint survives,
        and only the JE draft is undone."""
        import verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration as module

        title = f"Marker 3193 {frappe.generate_hash(length=6)}"
        real_build = module._build_opening_balance_je

        def build_then_mark(*args, **kwargs):
            # last step before the savepoint, after the flow's own commits
            frappe.get_doc({"doctype": "Note", "title": title, "content": "marker"}).insert()
            return real_build(*args, **kwargs)

        inject, hits = _lock_error_with_server_rollback_3193("`tabJournal Entry`", ("UPDATE",), 1205)
        try:
            # Mock justified: call-through wrapper that only adds the marker row
            with inject, patch.object(module, "_build_opening_balance_je", build_then_mark):
                self._run_import_3193(self._migration_3193())
            self.assertTrue(hits)
            self.assertEqual(self._opening_jes_3193(), [])
            self.assertTrue(frappe.db.exists("Note", {"title": title}), "pre-savepoint work must persist")
        finally:
            frappe.db.delete("Note", {"title": title})

    def test_data_path_lock_error_at_submit_leaves_no_draft(self):
        """The sibling ``_import_opening_balances_from_data`` has the same save-then-submit shape."""
        from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import (
            _import_opening_balances_from_data,
        )

        self.expectErrorLog("Savepoint rollback skipped")
        muts = [
            self._mut("asset", 1000.0, amount_field="balance", mid=1, date=today()),
            self._mut("liability", 1000.0, amount_field="balance", mid=2, date=today()),
        ]
        for code, error in ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError)):
            with self.subTest(code=code):
                self._delete_existing_ob()
                inject, hits = _lock_error_with_server_rollback_3193("`tabJournal Entry`", ("UPDATE",), code)
                with inject, self.assertRaises(error):
                    _import_opening_balances_from_data(muts, self.company, self.cost_center, [], False)
                self.assertTrue(hits)
                self.assertEqual(self._opening_jes_3193(), [])

    def test_control_ordinary_submit_failure_keeps_existing_failure_contract(self):
        """Control: a non-lock failure still returns success False (the re-raise stays narrow)."""
        with patch(_API, return_value=self._api_3193()), patch(
            "frappe.model.document.Document.submit", side_effect=ValueError("boom")
        ):
            result = _import_opening_balances(self.company, self.cost_center, [], dry_run=False, force=False)
        self.assertFalse(result["success"])
        self.assertIn("boom", result["error"])
        # ...and the failed unit of work leaves no draft for a later commit to persist.
        self.assertEqual(self._opening_jes_3193(), [])

    def test_control_successful_import_still_commits_a_submitted_je(self):
        migration = self._migration_3193()
        result = self._run_import_3193(migration)
        self.assertTrue(result["success"], result)
        self.assertEqual([je.docstatus for je in self._opening_jes_3193()], [1])
