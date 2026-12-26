"""
Real integration tests for the top-level REST migration ORCHESTRATOR
``start_full_rest_import(migration_name, mutation_types=None)`` of
verenigingen/e_boekhouden/utils/eboekhouden_rest_full_migration.py.

This function is the entrypoint that the E-Boekhouden Migration form calls. It:
  - loads the E-Boekhouden Migration doc + E-Boekhouden Settings single,
  - errors out when no api_token / company is configured,
  - normalizes the ``mutation_types`` argument (None -> [1..7]; non-list ->
    default; custom list -> filtered to 0..10, de-duped, sorted),
  - constructs an EBoekhoudenRESTIterator and, per type, fetches mutations,
    optionally date-filters them (type 0 is exempt), routes type 0 to
    ``_import_opening_balances`` and everything else to
    ``_import_rest_mutations_batch_enhanced``,
  - aggregates totals, writes progress fields on the migration doc, and returns
    ``{"success": True, "stats": {...}}`` (or ``{"success": False, "error": ...}``).

The ONLY seam is the REST iterator: its real ``__init__`` performs a live API
auth/fetch which is unreachable in tests. We patch the iterator CLASS with a
fake whose ``fetch_mutations_by_type`` returns per-type canned lists WE control
and which RECORDS the types it was asked for (so we can assert which types ran).
Everything downstream (mutation processing, JE creation, the migration doc
writes) is REAL DB. No ``process_``/``validate_``/``business_rule`` target is
patched, nor any frappe.get_doc/get_all/new_doc/db.* call.

Run with:
    cd /home/frappeuser/frappe-bench && bench --site test_site_3 run-tests \
        --app verenigingen \
        --module verenigingen.tests.e_boekhouden.test_rest_orchestration_start
"""

from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import nowdate

from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import (
    start_full_rest_import,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.eboekhouden_fiscal_year import ensure_company_scoped_fiscal_year
from verenigingen.tests.utils.ledger_rows import purge_ledger_rows

ABBR = "EBST"
COMPANY = "TEST-EB-Start-Company"

# Prefixed with a suite-specific "98" so these ledger IDs cannot collide with
# any other e_boekhouden test suite's own company. "E-Boekhouden Ledger
# Mapping" is a global doctype (autoname: field:ledger_id, no company field --
# it mirrors production's single-company-per-site assumption), so two suites
# sharing a bare ledger id like "8100" fight over which company's account it
# resolves to; whichever suite's setUpClass ran first in the shard wins, and
# the other posts a real Journal Entry to an account belonging to someone
# else's company, which ERPNext rejects outright (see #894). Every sibling
# e_boekhouden suite already follows this convention (test_rest_orchestration_
# batch.py uses "97...", test_rest_party_dispatch.py uses "95...", etc.) --
# this file and test_rest_orchestration_dispatch.py were the only two still
# using the bare, colliding literals.
INCOME_LEDGER = "9808100"
EXPENSE_LEDGER = "9804100"
RECEIVABLE_LEDGER = "9801310"
PAYABLE_LEDGER = "9801610"

ITERATOR_TARGET = "verenigingen.e_boekhouden.utils.eboekhouden_rest_iterator.EBoekhoudenRESTIterator"


class _FakeIterator:
    """Stand-in for EBoekhoudenRESTIterator.

    ``start_full_rest_import`` does ``EBoekhoudenRESTIterator()`` then calls
    ``fetch_mutations_by_type(mutation_type=..., limit=...)`` for each type, and
    legacy detail processing may call ``fetch_mutation_detail(id)``. We patch the
    class with ``new=_FakeIterator(...)`` so the instance replaces the class:
    calling it (the construction) returns self.

    ``per_type`` maps a mutation-type int -> the list it should return.
    ``raise_for`` is an optional set of types for which fetch should RAISE (to
    exercise the per-type exception capture path). ``requested_types`` records
    every type the orchestrator asked for, in order.
    """

    def __init__(self, per_type=None, raise_for=None):
        self._per_type = per_type or {}
        self._raise_for = set(raise_for or ())
        self.requested_types = []

    def __call__(self):
        return self

    def fetch_mutations_by_type(self, mutation_type, limit=500):
        self.requested_types.append(mutation_type)
        if mutation_type in self._raise_for:
            raise RuntimeError(f"boom fetching type {mutation_type}")
        return list(self._per_type.get(mutation_type, []))

    def fetch_mutation_detail(self, mutation_id):
        # Legacy processing path may load full detail; return the matching inline
        # mutation from whatever per-type list contains this id.
        for muts in self._per_type.values():
            for m in muts:
                if str(m.get("id")) == str(mutation_id):
                    return m
        return None


class _StartImportBase(EnhancedTestCase):
    """Shared bootstrap: company, accounts, ledger mappings, cost center, FY, and a
    real E-Boekhouden Migration doc. Also sets a real api_token + default_company on
    the E-Boekhouden Settings single (restored in tearDownClass)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        frappe.set_user("Administrator")
        cls._ensure_company()
        cls._ensure_accounts()
        cls._ensure_cost_center()
        cls._ensure_ledger_mappings()
        ensure_company_scoped_fiscal_year(COMPANY)
        cls._setup_settings()
        frappe.db.commit()

    @classmethod
    def tearDownClass(cls):
        cls._restore_settings()
        frappe.db.commit()
        super().tearDownClass()

    # ---- settings seam ----

    @classmethod
    def _setup_settings(cls):
        from frappe.utils.password import set_encrypted_password

        settings = frappe.get_single("E-Boekhouden Settings")
        cls._orig_company = settings.default_company
        # Preserve the original token so we can restore the live single afterwards.
        try:
            cls._orig_token = settings.get_password("api_token", raise_exception=False)
        except Exception:
            cls._orig_token = None
        settings.default_company = COMPANY
        # api_token is a MANDATORY Password field. On a fresh site (CI) it is empty,
        # so saving the single would raise MandatoryError. Set it on the docfield
        # before saving so the single is valid regardless of the site's state.
        settings.api_token = "test-token-dummy"
        settings.save(ignore_permissions=True)
        # Write the token directly to the Auth store (Password field; see _set_token).
        set_encrypted_password(
            "E-Boekhouden Settings", "E-Boekhouden Settings", "test-token-dummy", "api_token"
        )
        frappe.db.commit()

    @classmethod
    def _restore_settings(cls):
        from frappe.utils.password import set_encrypted_password

        settings = frappe.get_single("E-Boekhouden Settings")
        # default_company is also mandatory; on a fresh site it was empty, so
        # restoring None would raise MandatoryError. Fall back to COMPANY (which
        # exists) when there was no original value.
        #
        # The value must also still EXIST. It was captured in _setup_settings, and
        # a co-located test can delete that company before this runs -- e.g.
        # cost_center_test_factory.py builds "TEST Company <n> - <run id>" and
        # cleans them up, which is exactly what produced
        # "LinkValidationError: Could not find Default Company: TEST Company 3 -
        # TEST-123" in CI. Restoring a dangling link is worse than not restoring.
        original = cls._orig_company
        if original and not frappe.db.exists("Company", original):
            original = None
        settings.default_company = original or COMPANY
        # Keep a non-empty docfield value to avoid MandatoryError on save when the
        # site never had a real token (fresh CI site). The real token (if any) is
        # restored into the Auth store directly below.
        settings.api_token = cls._orig_token or "test-token-dummy"
        settings.save(ignore_permissions=True)
        set_encrypted_password(
            "E-Boekhouden Settings",
            "E-Boekhouden Settings",
            cls._orig_token or "",
            "api_token",
        )
        frappe.db.commit()

    def _set_token(self, value):
        """Flip the stored api_token password on the live single.

        ``api_token`` is a mandatory Password field, so we cannot ``save`` the
        single with an empty docfield (MandatoryError). Instead we write the
        encrypted password directly into the Auth store; ``get_single`` always
        loads the docfield as the dummy ``****`` placeholder, so ``get_password``
        falls through to the decrypted Auth value. An empty stored value makes
        the gate's ``get_password(...)`` return a falsy string WITHOUT raising
        (which a removed row would do), so the "REST API token not configured"
        branch is exercised exactly.
        """
        from frappe.utils.password import set_encrypted_password

        set_encrypted_password("E-Boekhouden Settings", "E-Boekhouden Settings", value, "api_token")
        frappe.db.commit()

    # ---- migration doc ----

    def _make_migration(self, date_from=None, date_to=None, migrate_transactions=1):
        doc = frappe.new_doc("E-Boekhouden Migration")
        doc.migration_name = f"Start Import Test {frappe.generate_hash(length=6)}"
        doc.migration_status = "Draft"
        doc.company = COMPANY
        doc.migrate_transactions = migrate_transactions
        if date_from:
            doc.date_from = date_from
        if date_to:
            doc.date_to = date_to
        doc.insert(ignore_permissions=True)
        return doc

    # ---- company / accounts / mappings / FY bootstrap ----

    @classmethod
    def _ensure_company(cls):
        if frappe.db.exists("Company", COMPANY):
            cls.company = COMPANY
            return
        c = frappe.new_doc("Company")
        c.company_name = COMPANY
        c.abbr = ABBR
        c.default_currency = "EUR"
        c.country = "Netherlands"
        c.insert(ignore_permissions=True)
        cls.company = COMPANY

    @classmethod
    def _make_root(cls, root_type):
        existing = frappe.db.get_value(
            "Account",
            {"company": COMPANY, "root_type": root_type, "is_group": 1},
            "name",
        )
        if existing:
            return existing
        r = frappe.new_doc("Account")
        r.account_name = f"EBST {root_type} Root"
        r.company = COMPANY
        r.root_type = root_type
        r.report_type = (
            "Balance Sheet" if root_type in ("Asset", "Liability", "Equity") else "Profit and Loss"
        )
        r.is_group = 1
        r.insert(ignore_permissions=True)
        return r.name

    @classmethod
    def _make_account(cls, account_name, account_type, root_type, is_group=0):
        expected = f"{account_name} - {ABBR}"
        if frappe.db.exists("Account", expected):
            return expected
        a = frappe.new_doc("Account")
        a.account_name = account_name
        a.company = COMPANY
        a.account_type = account_type
        a.root_type = root_type
        a.report_type = (
            "Balance Sheet" if root_type in ("Asset", "Liability", "Equity") else "Profit and Loss"
        )
        a.is_group = is_group
        a.parent_account = cls._make_root(root_type)
        a.insert(ignore_permissions=True)
        return a.name

    @classmethod
    def _ensure_accounts(cls):
        cls.receivable = cls._make_account("EBST Debtors", "Receivable", "Asset")
        cls.payable = cls._make_account("EBST Creditors", "Payable", "Liability")
        cls.income = cls._make_account("EBST Sales Income", "Income Account", "Income")
        cls.expense = cls._make_account("EBST Expenses", "Expense Account", "Expense")
        cls.bank = cls._make_account("EBST Bank", "Bank", "Asset")

        company = frappe.get_doc("Company", COMPANY)
        changed = False
        if not company.default_receivable_account:
            company.default_receivable_account = cls.receivable
            changed = True
        if not company.default_payable_account:
            company.default_payable_account = cls.payable
            changed = True
        if changed:
            company.save(ignore_permissions=True)

    @classmethod
    def _ensure_cost_center(cls):
        cls.cost_center = frappe.db.get_value("Cost Center", {"company": COMPANY, "is_group": 0}, "name")
        if cls.cost_center:
            return
        root_cc = frappe.db.get_value("Cost Center", {"company": COMPANY, "is_group": 1}, "name")
        if not root_cc:
            rc = frappe.new_doc("Cost Center")
            rc.cost_center_name = COMPANY
            rc.company = COMPANY
            rc.is_group = 1
            rc.insert(ignore_permissions=True)
            root_cc = rc.name
        leaf = frappe.new_doc("Cost Center")
        leaf.cost_center_name = "Main"
        leaf.company = COMPANY
        leaf.is_group = 0
        leaf.parent_cost_center = root_cc
        leaf.insert(ignore_permissions=True)
        cls.cost_center = leaf.name

    @classmethod
    def _make_ledger_map(cls, ledger_id, account, name):
        if frappe.db.exists("E-Boekhouden Ledger Mapping", {"ledger_id": str(ledger_id)}):
            return
        m = frappe.new_doc("E-Boekhouden Ledger Mapping")
        m.ledger_id = ledger_id
        m.ledger_code = str(ledger_id)
        m.ledger_name = name
        m.erpnext_account = account
        m.insert(ignore_permissions=True)

    @classmethod
    def _ensure_ledger_mappings(cls):
        cls._make_ledger_map(INCOME_LEDGER, cls.income, "EBST Sales Income")
        cls._make_ledger_map(EXPENSE_LEDGER, cls.expense, "EBST Expenses")
        cls._make_ledger_map(RECEIVABLE_LEDGER, cls.receivable, "EBST Debtors")
        cls._make_ledger_map(PAYABLE_LEDGER, cls.payable, "EBST Creditors")

    # ---- shared mutation builder ----

    def _unique_mutation_id(self):
        """A mutation nr not yet present as a Journal Entry on this (persistent) site."""
        import random

        for _ in range(50):
            candidate = random.randint(970000, 9_999_999)
            if not frappe.db.exists("Journal Entry", {"eboekhouden_mutation_nr": str(candidate)}):
                return candidate
        raise RuntimeError("could not find a free mutation id")

    def _type7_memorial(self, mutation_id, date=None):
        """A self-contained, balanced Type-7 memorial mutation that produces a JE."""
        return {
            "id": mutation_id,
            "type": 7,
            "date": date or nowdate(),
            "description": f"Memorial reclassification {mutation_id}",
            "ledgerId": INCOME_LEDGER,
            "Regels": [
                {"ledgerId": INCOME_LEDGER, "amount": 25.00, "description": "to income"},
                {"ledgerId": EXPENSE_LEDGER, "amount": -25.00, "description": "from expense"},
            ],
        }


# ---------------------------------------------------------------------------
# 1. no api_token -> structured error
# ---------------------------------------------------------------------------


class TestStartImportTokenGate(_StartImportBase):
    def test_missing_api_token_returns_error(self):
        """No REST token configured => structured error, no processing."""
        doc = self._make_migration()
        # Use a fake iterator so that, even if the gate failed to trigger, we would
        # NOT hit a live API. requested_types staying empty proves we short-circuited.
        fake = _FakeIterator(per_type={})
        try:
            self._set_token("")
            with patch(ITERATOR_TARGET, new=fake):
                result = start_full_rest_import(doc.name, mutation_types=[7])
        finally:
            # Restore so the other tests in the class still have a token.
            self._set_token("test-token-dummy")

        self.assertFalse(result["success"])
        self.assertIn("REST API token not configured", result["error"])
        # Gate is BEFORE the iterator loop -> nothing was fetched.
        self.assertEqual(fake.requested_types, [])


# ---------------------------------------------------------------------------
# 2. happy path: real type-7 processing creates a Journal Entry
# ---------------------------------------------------------------------------


class TestStartImportHappyPath(_StartImportBase):
    def test_type7_memorial_creates_journal_entry_and_updates_doc(self):
        """One balanced Type-7 memorial => a real submitted JE, stats reflect the
        import, and the migration doc's progress fields are persisted to 100%."""
        doc = self._make_migration()
        # The test site persists data across runs; a fixed mutation nr would be
        # skipped as "already imported". Use a unique nr that does not pre-exist.
        mutation_id = self._unique_mutation_id()
        fake = _FakeIterator(per_type={7: [self._type7_memorial(mutation_id)]})

        with patch(ITERATOR_TARGET, new=fake):
            result = start_full_rest_import(doc.name, mutation_types=[7])

        self.assertTrue(result["success"], msg=f"unexpected failure: {result}")
        # Exactly one mutation was fed -> exactly one import (==, not >=, so a
        # double-count regression cannot hide).
        self.assertEqual(result["stats"]["invoices_created"], 1)
        self.assertEqual(fake.requested_types, [7])

        # A REAL Journal Entry was created carrying the mutation nr.
        je_name = frappe.db.get_value("Journal Entry", {"eboekhouden_mutation_nr": str(mutation_id)}, "name")
        self.assertIsNotNone(je_name, "expected a Journal Entry for the type-7 mutation")
        self.assertEqual(frappe.db.get_value("Journal Entry", je_name, "docstatus"), 1)
        # Right economic content: the ±25.00 memorial posts 25.00 across the
        # mapped income/expense ledgers.
        self.assertEqual(frappe.db.get_value("Journal Entry", je_name, "total_debit"), 25.0)
        # E-Boekhouden Ledger Mapping is keyed by ledger_id GLOBALLY and persists
        # across suites on the shared site, so the resolved accounts belong to
        # whichever suite first mapped 8100/4100. Assert the JE used exactly the
        # accounts those ledgers resolve to -- a regression posting to a wrong or
        # default account would fail this.
        accounts = set(frappe.get_all("Journal Entry Account", filters={"parent": je_name}, pluck="account"))
        expected_accounts = {
            frappe.db.get_value("E-Boekhouden Ledger Mapping", {"ledger_id": INCOME_LEDGER}, "erpnext_account"),
            frappe.db.get_value("E-Boekhouden Ledger Mapping", {"ledger_id": EXPENSE_LEDGER}, "erpnext_account"),
        }
        self.assertEqual(accounts, expected_accounts)

        # Migration doc progress persisted (db_set + commit inside the function).
        doc.reload()
        self.assertEqual(doc.progress_percentage, 100)
        self.assertEqual(doc.imported_records, 1)


# ---------------------------------------------------------------------------
# 3 & 4. mutation_types normalization
# ---------------------------------------------------------------------------


class TestStartImportTypeNormalization(_StartImportBase):
    def test_non_list_falls_back_to_default_types(self):
        """A non-list mutation_types argument => default [1..7].

        We set migrate_transactions=0 so the type-0 opening-balance auto-add
        (gated on is_full_import) does NOT fire; that keeps this assertion focused
        on the non-list normalization branch rather than the type-0 inclusion.
        """
        doc = self._make_migration(migrate_transactions=0)
        fake = _FakeIterator(per_type={})  # every type returns [] -> cheap
        with patch(ITERATOR_TARGET, new=fake):
            result = start_full_rest_import(doc.name, mutation_types="not-a-list")

        self.assertTrue(result["success"], msg=f"unexpected failure: {result}")
        self.assertEqual(fake.requested_types, [1, 2, 3, 4, 5, 6, 7])

    def test_custom_list_filtered_to_valid_range(self):
        """[7, 99, -1] => only the in-range type 7 is fetched (99 and -1 dropped)."""
        doc = self._make_migration()
        fake = _FakeIterator(per_type={})
        with patch(ITERATOR_TARGET, new=fake):
            result = start_full_rest_import(doc.name, mutation_types=[7, 99, -1])

        self.assertTrue(result["success"], msg=f"unexpected failure: {result}")
        self.assertEqual(fake.requested_types, [7])


# ---------------------------------------------------------------------------
# 5. date filtering excludes out-of-window mutations
# ---------------------------------------------------------------------------


class TestStartImportDateFiltering(_StartImportBase):
    def test_date_window_filters_out_of_window_keeps_in_window(self):
        """Of two type-7 mutations, only the one INSIDE [date_from, date_to] is
        processed; the out-of-window one is dropped before processing. The
        positive control (an in-window mutation that DOES import) proves the
        filter keeps the right rows, not that it drops everything."""
        doc = self._make_migration(date_from="2024-01-01", date_to="2024-01-31")
        out_id = self._unique_mutation_id()
        in_id = self._unique_mutation_id()
        out_of_window = self._type7_memorial(out_id, date="2023-06-15")  # before window
        in_window = self._type7_memorial(in_id, date="2024-01-15")  # inside window
        fake = _FakeIterator(per_type={7: [out_of_window, in_window]})

        with patch(ITERATOR_TARGET, new=fake):
            result = start_full_rest_import(doc.name, mutation_types=[7])

        self.assertTrue(result["success"], msg=f"unexpected failure: {result}")
        # Exactly the single in-window mutation imported.
        self.assertEqual(result["stats"]["invoices_created"], 1)
        self.assertEqual(fake.requested_types, [7])
        # The out-of-window mutation was dropped: no JE for it.
        self.assertFalse(frappe.db.exists("Journal Entry", {"eboekhouden_mutation_nr": str(out_id)}))
        # The in-window mutation WAS imported: a submitted JE exists for it.
        in_je = frappe.db.get_value("Journal Entry", {"eboekhouden_mutation_nr": str(in_id)}, "name")
        self.assertIsNotNone(in_je, "the in-window mutation should have produced a JE")
        self.assertEqual(frappe.db.get_value("Journal Entry", in_je, "docstatus"), 1)
        doc.reload()
        self.assertEqual(doc.imported_records, 1)


# ---------------------------------------------------------------------------
# 6. per-type fetch exception is captured; the loop continues
# ---------------------------------------------------------------------------


class TestStartImportPerTypeExceptionCaptured(_StartImportBase):
    def test_fetch_exception_for_one_type_does_not_abort_run(self):
        """If fetch_mutations_by_type RAISES for one type, that error is captured
        in stats['errors'] and the loop continues to the next type. Overall run
        is reported as NOT successful (#3896)."""
        doc = self._make_migration()
        # Type 2 raises; type 7 returns [] cleanly.
        fake = _IncompleteFetchIterator(per_type={7: []}, raise_for={2})

        with patch(ITERATOR_TARGET, new=fake):
            result = start_full_rest_import(doc.name, mutation_types=[2, 7])

        # #3896: this pinned success True while the iterator swallowed page failures; a
        # failed fetch leaves a partly imported period.
        self.assertFalse(result["success"], msg=f"incomplete import reported as success: {result}")
        self.assertEqual(result["aborted_types"], ["Sales Invoices"])
        # Both types were attempted (loop continued past the raising one).
        self.assertEqual(sorted(fake.requested_types), [2, 7])
        joined = "\n".join(result["stats"]["errors"])
        self.assertIn("Error importing mutation type 2", joined)


class _IncompleteFetchIterator(_FakeIterator):
    def fetch_mutations_by_type(self, mutation_type, limit=500):
        from verenigingen.e_boekhouden.utils.eboekhouden_rest_iterator import IncompleteMutationFetchError

        self.requested_types.append(mutation_type)
        if mutation_type in self._raise_for:
            raise IncompleteMutationFetchError(f"page failed for type {mutation_type} at offset 500")
        return list(self._per_type.get(mutation_type, []))


class TestStartImportIncompleteFetchNotMarkedDone(_StartImportBase):
    def test_incomplete_fetch_is_not_reported_as_plain_completed(self):
        """#3896: a type whose fetch came back incomplete is a counted failure AND the
        migration doc must not end as a plain 'Import completed'."""
        doc = self._make_migration()
        fake = _IncompleteFetchIterator(per_type={7: []}, raise_for={2})

        with patch(ITERATOR_TARGET, new=fake):
            result = start_full_rest_import(doc.name, mutation_types=[2, 7])

        self.assertFalse(result["success"])
        self.assertIn("Sales Invoices", result["error"])
        joined = "\n".join(result["stats"]["errors"])
        self.assertIn("offset 500", joined)
        doc.reload()
        self.assertEqual(doc.failed_records, 1)
        self.assertIn("WITH ABORTS", doc.current_operation)
        self.assertNotEqual(doc.current_operation, "Import completed")

    def test_generic_whole_type_error_is_not_reported_as_success_3927(self):
        """#3927: the #3896 control pinned a generic whole-type exception (RuntimeError
        from the fetch) as "Import completed" with success True. That test encoded a
        false premise: a type that raised was not fully imported (a partial commit is possible),
        which is the outcome #3896 refuses to call success for IncompleteMutationFetchError. The
        control below keeps the clean run as the real "plain completed" case."""
        doc = self._make_migration()
        fake = _FakeIterator(per_type={7: []}, raise_for={2})
        with patch(ITERATOR_TARGET, new=fake):
            result = start_full_rest_import(doc.name, mutation_types=[2, 7])
        self.assertFalse(result["success"], msg=f"generic type failure reported as success: {result}")
        self.assertEqual(result["aborted_types"], ["Sales Invoices"])
        doc.reload()
        self.assertIn("WITH ABORTS", doc.current_operation)

    def test_clean_run_still_ends_as_plain_completed_control_3927(self):
        """Control: no type raised, so the run is a success with no aborted type (a real
        row for an always-failing mutant to find)."""
        doc = self._make_migration()
        fake = _FakeIterator(per_type={7: []})
        with patch(ITERATOR_TARGET, new=fake):
            result = start_full_rest_import(doc.name, mutation_types=[2, 7])
        self.assertTrue(result["success"])
        self.assertEqual(result["aborted_types"], [])
        doc.reload()
        self.assertEqual(doc.current_operation, "Import completed")


class TestEnqueuedImportJobRecordsTerminalStatus3927(_StartImportBase):
    """#3927: start_transaction_import enqueues a job whose return value nobody read, so
    the status never reached a terminal value (since #4495 the job writes
    transaction_import_status, not migration_status). The tests call the enqueued job
    function itself; only the e-Boekhouden iterator is stubbed."""

    def _enqueued_job(self):
        from verenigingen.e_boekhouden.doctype.e_boekhouden_migration import e_boekhouden_migration as m

        return m.run_full_rest_import_job

    def _run_job(self, doc, fake, types):
        with patch(ITERATOR_TARGET, new=fake):
            self._enqueued_job()(doc.name, mutation_types=types)
        doc.reload()
        return doc

    def test_start_transaction_import_enqueues_a_job_that_records_the_status(self):
        """Wiring through the real entry point: capture what start_transaction_import
        enqueues, run it as the worker would, and the doc must end terminal."""
        from verenigingen.e_boekhouden.doctype.e_boekhouden_migration import e_boekhouden_migration as m

        doc = self._make_migration()
        with patch.object(m.frappe, "enqueue") as enqueue, patch(
            "verenigingen.e_boekhouden.doctype.e_boekhouden_settings.e_boekhouden_settings."
            "EBoekhoudenSettings._get_session_token",
            return_value="session-token",
        ):
            res = m.start_transaction_import(doc.name, mutation_types="[7]")
        self.assertTrue(res["success"], msg=res)
        method = enqueue.call_args.args[0] if enqueue.call_args.args else enqueue.call_args.kwargs["method"]
        kwargs = {k: v for k, v in enqueue.call_args.kwargs.items() if k in ("migration_name", "mutation_types", "prior_status")}
        with patch(ITERATOR_TARGET, new=_FakeIterator(per_type={7: []})):
            frappe.get_attr(method)(**kwargs)
        doc.reload()
        self.assertEqual(doc.transaction_import_status, "Completed")

    def test_success_ends_completed(self):
        doc = self._run_job(self._make_migration(), _FakeIterator(per_type={7: []}), [7])
        self.assertEqual(doc.transaction_import_status, "Completed")
        self.assertTrue(doc.end_time)

    def test_aborted_type_ends_failed_and_names_the_type(self):
        doc = self._run_job(
            self._make_migration(), _IncompleteFetchIterator(per_type={7: []}, raise_for={2}), [2, 7]
        )
        self.assertEqual(doc.transaction_import_status, "Failed")
        self.assertIn("Sales Invoices", doc.current_operation)
        self.assertIn("Sales Invoices", doc.error_log)

    def test_generic_type_error_ends_failed(self):
        doc = self._run_job(self._make_migration(), _FakeIterator(per_type={7: []}, raise_for={2}), [2, 7])
        self.assertEqual(doc.transaction_import_status, "Failed")

    # ---- R1 (#3927 ruling 2026-12-17): a partly failed import ends Partial ----

    def test_one_type_aborts_and_another_succeeds_ends_partial_with_failure_count(self):
        """R1: type 2 raises, type 7 imports a real memorial JE -> Partial, not Failed or
        Completed. The failure count is stored in the existing failed_records field."""
        mutation_id = self._unique_mutation_id()
        fake = _FakeIterator(per_type={7: [self._type7_memorial(mutation_id)]}, raise_for={2})
        doc = self._run_job(self._make_migration(), fake, [2, 7])
        self.assertEqual(doc.transaction_import_status, "Partial")
        self.assertEqual(doc.failed_records, 1)
        self.assertEqual(doc.imported_records, 1)
        self.assertIn("Sales Invoices", doc.current_operation)
        self.assertIn("Sales Invoices", doc.error_log)
        self.assertTrue(doc.end_time)

    def test_every_type_aborting_ends_failed_not_partial_control(self):
        doc = self._run_job(
            self._make_migration(), _FakeIterator(per_type={}, raise_for={2, 7}), [2, 7]
        )
        self.assertEqual(doc.transaction_import_status, "Failed")
        self.assertEqual(doc.failed_records, 2)

    def test_all_types_succeeding_ends_completed_control(self):
        mutation_id = self._unique_mutation_id()
        fake = _FakeIterator(per_type={7: [self._type7_memorial(mutation_id)]})
        doc = self._run_job(self._make_migration(), fake, [2, 7])
        self.assertEqual(doc.transaction_import_status, "Completed")
        self.assertEqual(doc.failed_records, 0)

    # ---- R2: a finished import may re-run its failed items on the same document ----

    def test_already_imported_stock_reconciliation_is_skipped_not_counted(self):
        """A mutation whose Stock Reconciliation already exists is skipped by the batch importer
        (it was missing from the skip check, so a re-run reprocessed stock mutations)."""
        from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import (
            _import_rest_mutations_batch_enhanced,
        )

        mutation_id = self._unique_mutation_id()
        reco = frappe.new_doc("Stock Reconciliation")
        reco.company = COMPANY
        reco.purpose = "Stock Reconciliation"
        reco.posting_date = nowdate()
        reco.eboekhouden_mutation_nr = str(mutation_id)
        reco.name = self.unique_seed_name("SR")
        reco.db_insert()
        self.addCleanup(frappe.db.delete, "Stock Reconciliation", {"name": reco.name})
        mutation = {**self._type7_memorial(mutation_id), "type": 10}
        res = _import_rest_mutations_batch_enhanced(
            "n/a", [mutation], frappe.get_single("E-Boekhouden Settings"), 10
        )
        self.assertEqual((res["imported"], res["skipped"], res["failed"]), (0, 1, 0), msg=res)

    def test_dashboard_failed_migrations_counts_a_partial_document(self):
        dashboard = frappe.get_single("E-Boekhouden Dashboard")
        dashboard.update_migration_stats()
        before = dashboard.failed_migrations or 0
        # a row from before #4495, when Step 2 wrote Partial into migration_status
        self._make_migration().db_set("migration_status", "Partial")
        dashboard.update_migration_stats()
        self.assertEqual(dashboard.failed_migrations, before + 1)

    def test_single_mutation_path_returns_the_existing_stock_reconciliation(self):
        """The second skip-check copy (_process_single_mutation) must also know Stock
        Reconciliation: it returns the existing document instead of processing again."""
        from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import (
            _process_single_mutation,
        )

        mutation_id = self._unique_mutation_id()
        reco = frappe.new_doc("Stock Reconciliation")
        reco.company = COMPANY
        reco.purpose = "Stock Reconciliation"
        reco.posting_date = nowdate()
        reco.eboekhouden_mutation_nr = str(mutation_id)
        reco.name = self.unique_seed_name("SR")
        reco.db_insert()
        self.addCleanup(frappe.db.delete, "Stock Reconciliation", {"name": reco.name})
        mutation = {**self._type7_memorial(mutation_id), "type": 10}
        doc = _process_single_mutation(mutation, COMPANY, None, [])
        self.assertEqual((doc.doctype, doc.name), ("Stock Reconciliation", reco.name))

    def _start_again(self, doc, types="[2, 7]"):
        """Drive the real start_transaction_import and return (response, enqueue mock)."""
        from verenigingen.e_boekhouden.doctype.e_boekhouden_migration import e_boekhouden_migration as m

        with patch.object(m.frappe, "enqueue") as enqueue, patch(
            "verenigingen.e_boekhouden.doctype.e_boekhouden_settings.e_boekhouden_settings."
            "EBoekhoudenSettings._get_session_token",
            return_value="session-token",
        ):
            res = m.start_transaction_import(doc.name, mutation_types=types)
        return res, enqueue

    def _partial_doc_with_one_imported_mutation(self):
        mutation_id = self._unique_mutation_id()
        mutation = self._type7_memorial(mutation_id)
        doc = self._run_job(
            self._make_migration(), _FakeIterator(per_type={7: [mutation]}, raise_for={2}), [2, 7]
        )
        self.assertEqual(doc.transaction_import_status, "Partial")
        return doc, mutation

    def test_partial_doc_reruns_and_does_not_import_a_done_mutation_twice(self):
        """The first run imported one type-7 mutation and aborted type 2. The re-run, through
        the real start_transaction_import guard and the enqueued job, sees that mutation again
        plus a new one: only the new one may be imported, the first must not be imported twice."""
        doc, done = self._partial_doc_with_one_imported_mutation()
        pending_id = self._unique_mutation_id()
        while pending_id == done["id"]:
            pending_id = self._unique_mutation_id()
        pending = self._type7_memorial(pending_id)
        res, enqueue = self._start_again(doc)
        self.assertTrue(res["success"], msg=res)
        enqueue.assert_called_once()
        kwargs = {k: v for k, v in enqueue.call_args.kwargs.items() if k in ("migration_name", "mutation_types", "prior_status")}
        fake = _FakeIterator(per_type={7: [done, pending], 2: []})
        with patch(ITERATOR_TARGET, new=fake):
            result = frappe.get_attr(enqueue.call_args.args[0])(**kwargs)
        doc.reload()
        # The unique index on eboekhouden_mutation_nr would stop a second JE by itself, so the
        # JE count alone cannot tell a working skip from a missing one. These counters can:
        self.assertEqual(result["stats"]["skipped_existing"], 1, msg=result["stats"])
        self.assertEqual(result["stats"]["invoices_created"], 1, msg=result["stats"])
        self.assertEqual(
            frappe.db.count("Journal Entry", {"eboekhouden_mutation_nr": str(done["id"])}),
            1,
            msg="books-integrity guard: the already-imported mutation was booked again",
        )
        self.assertEqual(doc.transaction_import_status, "Completed")
        self.assertEqual(doc.failed_records, 0)
        # the total on the doc keeps the first run's import and adds the re-run's
        self.assertEqual(doc.imported_records, 2)
        self.assertEqual(doc.error_log or "", "")

    def test_failed_doc_may_rerun(self):
        doc = self._run_job(self._make_migration(), _FakeIterator(per_type={}, raise_for={2, 7}), [2, 7])
        self.assertEqual(doc.transaction_import_status, "Failed")
        res, enqueue = self._start_again(doc)
        self.assertTrue(res["success"], msg=res)
        enqueue.assert_called_once()

    def test_completed_doc_rerun_is_refused_and_nothing_is_enqueued(self):
        """Completed means nothing failed, so there is nothing to re-run: refused (not a silent
        no-op that would enqueue a job and rewrite end_time)."""
        doc = self._run_job(self._make_migration(), _FakeIterator(per_type={7: []}), [7])
        self.assertEqual(doc.transaction_import_status, "Completed")
        res, enqueue = self._start_again(doc, "[7]")
        self.assertFalse(res["success"])
        self.assertEqual(
            res["error"],
            "The transaction import is Completed; a new migration document is needed to import again.",
        )
        enqueue.assert_not_called()

    def test_in_progress_doc_is_still_refused_control(self):
        doc = self._make_migration()
        doc.db_set("migration_status", "In Progress")
        res, enqueue = self._start_again(doc, "[7]")
        self.assertFalse(res["success"])
        self.assertIn("In Progress", res["error"])
        enqueue.assert_not_called()

    def test_cancelled_doc_refusal_names_its_status(self):
        doc = self._make_migration()
        doc.db_set("migration_status", "Cancelled")
        res, enqueue = self._start_again(doc, "[7]")
        self.assertFalse(res["success"])
        self.assertIn("Cancelled", res["error"])
        self.assertNotIn("must be in Draft status", res["error"])
        enqueue.assert_not_called()

    # ---- Partial rule probes (reviewer A and B) ----

    def test_probe_a_abort_next_to_only_skipped_items_ends_failed(self):
        """Something was skipped because it is already booked (by another document), nothing was
        imported by this one and there is no earlier import: nothing of THIS import is in the
        books, so it must not read Partial."""
        mutation_id = self._unique_mutation_id()
        mutation = self._type7_memorial(mutation_id)
        first = self._run_job(self._make_migration(), _FakeIterator(per_type={7: [mutation]}), [7])
        self.assertEqual(first.transaction_import_status, "Completed")
        doc = self._run_job(
            self._make_migration(), _FakeIterator(per_type={7: [mutation]}, raise_for={2}), [2, 7]
        )
        self.assertEqual(doc.transaction_import_status, "Failed")

    def test_probe_b_partial_doc_whose_rerun_fails_entirely_stays_partial(self):
        doc, _done = self._partial_doc_with_one_imported_mutation()
        doc = self._run_job(doc, _FakeIterator(per_type={}, raise_for={2, 7}), [2, 7])
        self.assertEqual(doc.transaction_import_status, "Partial")
        self.assertEqual(doc.imported_records, 1)

    def test_error_result_ends_failed_with_the_error(self):
        # no api token: start_full_rest_import returns {"success": False, "error": ...}
        doc = self._make_migration()
        with patch(
            "frappe.model.document.Document.get_password", return_value=None
        ), patch(ITERATOR_TARGET, new=_FakeIterator()):
            self._enqueued_job()(doc.name, mutation_types=[7])
        doc.reload()
        self.assertEqual(doc.transaction_import_status, "Failed")
        self.assertIn("token", doc.current_operation)

    def test_job_that_raises_ends_failed(self):
        from verenigingen.e_boekhouden.doctype.e_boekhouden_migration import e_boekhouden_migration as m

        doc = self._make_migration()
        self.expectErrorLog("E-Boekhouden Migration")
        with patch(
            "verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration.start_full_rest_import",
            side_effect=RuntimeError("kaboom"),
        ), patch.object(frappe.db, "rollback") as rollback:
            # rollback is observed, not run: the fixture doc is uncommitted here and a real
            # rollback would delete it (in the job the migration doc is already committed)
            m.run_full_rest_import_job(doc.name, mutation_types=[7])
        rollback.assert_called_once()
        doc.reload()
        self.assertEqual(doc.transaction_import_status, "Failed")
        self.assertIn("kaboom", doc.error_log)

    def test_lock_error_is_reraised_and_status_not_failed(self):
        """A 1213/1205 raised by the wrapped import must reach execute_job (its lock
        retry, #3060), not be recorded as Failed. start_full_rest_import's own outer
        except swallows these today (#4359), so the wrapped function is made to raise."""
        from frappe.exceptions import QueryDeadlockError

        from verenigingen.e_boekhouden.doctype.e_boekhouden_migration import e_boekhouden_migration as m

        doc = self._make_migration()
        with patch(
            "verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration.start_full_rest_import",
            side_effect=QueryDeadlockError("deadlock"),
        ):
            with self.assertRaises(QueryDeadlockError):
                m.run_full_rest_import_job(doc.name, mutation_types=[7])
        doc.reload()
        self.assertEqual(doc.transaction_import_status, "Draft")


class TestEnhancedMigrationDoesNotAnnounceSuccessOnFailure3927(_StartImportBase):
    def test_incomplete_import_is_not_logged_as_completed_successfully(self):
        from verenigingen.e_boekhouden.utils.eboekhouden_enhanced_migration import (
            EnhancedEBoekhoudenMigration,
        )

        doc = self._make_migration()
        doc.db_set("dry_run", 1)
        doc.reload()
        settings = frappe.get_single("E-Boekhouden Settings")
        fake = _IncompleteFetchIterator(per_type={}, raise_for={2})
        with patch(ITERATOR_TARGET, new=fake):
            result = EnhancedEBoekhoudenMigration(doc, settings).execute_migration()
        self.assertFalse(result["success"])
        doc.reload()
        self.assertNotIn("completed successfully", doc.current_operation)
        self.assertIn("finished with errors", doc.current_operation)

    def test_clean_import_is_logged_as_completed_successfully_control(self):
        from verenigingen.e_boekhouden.utils.eboekhouden_enhanced_migration import (
            EnhancedEBoekhoudenMigration,
        )

        doc = self._make_migration()
        doc.db_set("dry_run", 1)
        doc.reload()
        settings = frappe.get_single("E-Boekhouden Settings")
        with patch(ITERATOR_TARGET, new=_FakeIterator(per_type={})):
            result = EnhancedEBoekhoudenMigration(doc, settings).execute_migration()
        self.assertTrue(result["success"], msg=result)
        doc.reload()
        self.assertEqual(doc.current_operation, "Migration completed successfully!")


# ---------------------------------------------------------------------------
# 6b. a non-resumable error mid-batch (#572) must be visible on migration_doc,
#     not silently folded into the generic per-type "Error importing..." string
#     the test above exercises for ordinary errors.
# ---------------------------------------------------------------------------


class _DeadlockOnDetailIterator(_FakeIterator):
    """Like _FakeIterator, but raises a REAL frappe.QueryDeadlockError from
    fetch_mutation_detail for one specific mutation id -- simulating a 1213
    surfacing mid-batch, from inside _import_rest_mutations_batch_enhanced's
    legacy detail-fetch path.

    NOTE on what this proves: this is a Python-level exception, not a genuine
    MariaDB deadlock, so no server-side transaction rollback happens -- the
    OK mutation's Journal Entry really does get inserted into this test's (still
    open) DB transaction. This test is about the ACCOUNTING and REPORTING that
    follows a batch abort (does start_full_rest_import lose the partial counts,
    does it tell the operator via the migration doc), not about proving a real
    1213's durability semantics -- see test_rest_orchestration_batch.py's
    equivalent caveat for that distinction.
    """

    def __init__(self, per_type, deadlock_id):
        super().__init__(per_type=per_type)
        self._deadlock_id = deadlock_id

    def fetch_mutation_detail(self, mutation_id):
        if str(mutation_id) == str(self._deadlock_id):
            return _raise_deadlock()
        return super().fetch_mutation_detail(mutation_id)


def _raise_deadlock():
    from verenigingen.tests.support.non_resumable_errors import deadlock

    raise deadlock()


class TestStartImportAbortsOnNonResumableError(_StartImportBase):
    def test_deadlock_mid_batch_is_reported_on_the_migration_doc(self):
        """Before #572's fix reached this caller, the abort from
        _import_rest_mutations_batch_enhanced would have been swallowed by the SAME
        generic `except Exception` the test above exercises -- losing the partial
        imported/failed counts (blind `total_failed += 1` for the whole type) and
        leaving migration_doc's own counters silent about what happened. This
        asserts the dedicated NON_RESUMABLE_DB_ERRORS branch instead: real counts,
        and an operator reading the migration document sees ABORTED.
        """
        migration = self._make_migration()
        ok_id = self._unique_mutation_id()
        deadlock_id = self._unique_mutation_id()
        ok_mutation = self._type7_memorial(ok_id)
        deadlock_mutation = {"id": deadlock_id, "type": 7, "date": nowdate()}

        fake = _DeadlockOnDetailIterator(
            per_type={7: [ok_mutation, deadlock_mutation]}, deadlock_id=deadlock_id
        )

        orig_flag = frappe.conf.get("eboekhouden_use_new_processors")
        frappe.conf["eboekhouden_use_new_processors"] = False
        try:
            with patch(ITERATOR_TARGET, new=fake):
                result = start_full_rest_import(migration.name, mutation_types=[7])
        finally:
            if orig_flag is None:
                frappe.conf.pop("eboekhouden_use_new_processors", None)
            else:
                frappe.conf["eboekhouden_use_new_processors"] = orig_flag

        # The overall run does not crash: the per-type loop catches the abort of
        # THIS type and finishes -- but an aborted type is a partly imported period, so
        # the run is reported as NOT successful (#3896; this used to pin success True).
        self.assertFalse(result.get("success"), msg=f"aborted type reported as success: {result}")
        self.assertEqual(len(result["aborted_types"]), 1)

        migration.reload()
        # Guard against the count assertions below going vacuously true: if `ok_id`
        # never actually imported (e.g. a ledger-id collision with a sibling suite
        # sharing this site -- see the module-level ledger constants), it would
        # already have been counted as failed BEFORE the deadlock, and imported==0/
        # failed==2 would hold for the wrong reason.
        self.assertTrue(
            frappe.db.exists("Journal Entry", {"eboekhouden_mutation_nr": str(ok_id)}),
            "test precondition: the mutation before the deadlock must have imported",
        )
        self.assertIn(
            "ABORT",
            migration.current_operation or "",
            "an operator viewing the migration document must see the abort, not just Error Log",
        )
        # A deadlock discards the whole uncommitted batch (see _report_batch_abort's
        # persistence note), so NEITHER mutation is credited as imported -- both
        # count as failed. Silently crediting `ok_id` here would repeat exactly the
        # overclaim #572 was opened to stop.
        self.assertEqual(migration.imported_records, 0)
        self.assertEqual(migration.failed_records, 2)


class _ConnectionLostOnDetailIterator(_FakeIterator):
    """Like _DeadlockOnDetailIterator, but raises a lost-connection
    OperationalError (2006) instead of a real frappe.QueryDeadlockError -- #731:
    this error shape is NOT a member of NON_RESUMABLE_DB_ERRORS (it is not
    wrapped into QueryDeadlockError/QueryTimeoutError by either driver backend),
    so it needs its own check at this per-type level too, alongside the
    isinstance-matched one _DeadlockOnDetailIterator exercises."""

    def __init__(self, per_type, lost_id):
        super().__init__(per_type=per_type)
        self._lost_id = lost_id

    def fetch_mutation_detail(self, mutation_id):
        if str(mutation_id) == str(self._lost_id):
            return _raise_connection_lost()
        return super().fetch_mutation_detail(mutation_id)


def _raise_connection_lost():
    from verenigingen.tests.support.non_resumable_errors import connection_lost

    raise connection_lost()


class TestStartImportAbortsOnConnectionLoss(_StartImportBase):
    def test_connection_lost_mid_batch_is_reported_on_the_migration_doc(self):
        """Mirrors test_deadlock_mid_batch_is_reported_on_the_migration_doc:
        before this fix, a connection-lost error at this level would fall
        through the widened-but-still-class-matched ABORTED handler into the
        generic `except Exception` -- losing the partial counts and leaving
        migration_doc silent about what happened, exactly like an ordinary
        error. This asserts the ABORTED branch is reached for connection-lost
        too."""
        migration = self._make_migration()
        ok_id = self._unique_mutation_id()
        lost_id = self._unique_mutation_id()
        ok_mutation = self._type7_memorial(ok_id)
        lost_mutation = {"id": lost_id, "type": 7, "date": nowdate()}

        fake = _ConnectionLostOnDetailIterator(per_type={7: [ok_mutation, lost_mutation]}, lost_id=lost_id)

        orig_flag = frappe.conf.get("eboekhouden_use_new_processors")
        frappe.conf["eboekhouden_use_new_processors"] = False
        try:
            with patch(ITERATOR_TARGET, new=fake):
                result = start_full_rest_import(migration.name, mutation_types=[7])
        finally:
            if orig_flag is None:
                frappe.conf.pop("eboekhouden_use_new_processors", None)
            else:
                frappe.conf["eboekhouden_use_new_processors"] = orig_flag

        self.assertFalse(result.get("success"), msg=f"aborted type reported as success: {result}")  # #3896

        migration.reload()
        self.assertTrue(
            frappe.db.exists("Journal Entry", {"eboekhouden_mutation_nr": str(ok_id)}),
            "test precondition: the mutation before the connection loss must have imported",
        )
        self.assertIn(
            "ABORT",
            migration.current_operation or "",
            "an operator viewing the migration document must see the abort, not just Error Log",
        )
        self.assertEqual(migration.imported_records, 0)
        self.assertEqual(migration.failed_records, 2)


class _ConnectionLostOnFetchIterator(_FakeIterator):
    """Like _FakeIterator, but raises a lost-connection error from
    ``fetch_mutations_by_type`` itself (BEFORE the per-type loop assigns
    ``mutations``), for one specific type -- reproducing the exact window a
    connection loss could hit that a real 1213/1205 never could (raised
    Python-side from inside `_import_rest_mutations_batch_enhanced`, always
    AFTER `mutations` was already assigned in the caller)."""

    def __init__(self, per_type, lost_type):
        super().__init__(per_type=per_type)
        self._lost_type = lost_type

    def fetch_mutations_by_type(self, mutation_type, limit=500):
        self.requested_types.append(mutation_type)
        if mutation_type == self._lost_type:
            from verenigingen.tests.support.non_resumable_errors import connection_lost

            raise connection_lost()
        return super().fetch_mutations_by_type(mutation_type, limit=limit)


class TestStartImportConnectionLossBeforeMutationsAssigned(_StartImportBase):
    def test_connection_lost_on_fetch_does_not_borrow_previous_type_count(self):
        """A connection-lost error raised from fetch_mutations_by_type itself hits
        the per-type ABORTED handler before `mutations` is (re)assigned for THIS
        type. Before the fix, the handler's `len(mutations) if mutations else 1`
        fallback either raised UnboundLocalError (first type) or silently reused
        the PREVIOUS type's list (a later type) -- this pins both are impossible:
        the failure count for the lost type must be exactly 1, not borrowed from
        the 1 real mutation the first type imported.
        """
        migration = self._make_migration()
        ok_id = self._unique_mutation_id()
        ok_mutation = self._type7_memorial(ok_id)

        fake = _ConnectionLostOnFetchIterator(per_type={7: [ok_mutation]}, lost_type=1)

        orig_flag = frappe.conf.get("eboekhouden_use_new_processors")
        frappe.conf["eboekhouden_use_new_processors"] = False
        try:
            with patch(ITERATOR_TARGET, new=fake):
                result = start_full_rest_import(migration.name, mutation_types=[7, 1])
        finally:
            if orig_flag is None:
                frappe.conf.pop("eboekhouden_use_new_processors", None)
            else:
                frappe.conf["eboekhouden_use_new_processors"] = orig_flag

        self.assertFalse(result.get("success"), msg=f"aborted type reported as success: {result}")  # #3896
        self.assertTrue(
            frappe.db.exists("Journal Entry", {"eboekhouden_mutation_nr": str(ok_id)}),
            "test precondition: type 7's mutation must have imported before type 1's fetch failed",
        )

        migration.reload()
        self.assertIn("ABORT", migration.current_operation or "")
        # Type 7 imported its one real mutation; type 1's lost-connection abort must
        # count as exactly ONE failure (the "we don't know how many" fallback), NOT
        # borrow type 7's count of 1 for a different, coincidental reason, and NOT
        # crash with UnboundLocalError.
        self.assertEqual(migration.imported_records, 1)
        self.assertEqual(migration.failed_records, 1)


# ---------------------------------------------------------------------------
# 7. type-0 opening-balance branch
# ---------------------------------------------------------------------------


class TestStartImportType0OpeningBalances(_StartImportBase):
    """The type-0 branch routes to _import_opening_balances (which fetches via
    EBoekhoudenAPI, NOT the iterator) and converts its result into the batch
    tally: success + journal_entry -> imported 1; success + no JE -> 0; failure
    -> failed len(iterator mutations). Type 0 is exempt from date filtering and
    is auto-prepended for a full import.

    The iterator's type-0 list only gates entry into the branch (and supplies
    len(mutations) for the failure count); the actual OB data comes from the
    EBoekhoudenAPI boundary, which we stub exactly like test_opening_balance_import.
    """

    OB_API_TARGET = "verenigingen.e_boekhouden.utils.eboekhouden_api.EBoekhoudenAPI"

    def setUp(self):
        super().setUp()
        # start_full_rest_import COMMITS, so an OPENING_BALANCE JE created in one
        # test leaks into the next on the shared site. Force a clean slate.
        self._delete_opening_balance_jes()

    def tearDown(self):
        self._delete_opening_balance_jes()
        super().tearDown()

    def _delete_opening_balance_jes(self):
        # eboekhouden_mutation_nr="OPENING_BALANCE" is GLOBALLY unique, so a leftover
        # OB JE for ANY company blocks creating ours. Purge by the marker alone.
        # Cancelling a submitted OB JE can trip an on_cancel hook in the test env;
        # force-delete works regardless of docstatus, so swallow a failed cancel and
        # delete anyway (this is test-only cleanup, not a business operation).
        for je in frappe.get_all(
            "Journal Entry",
            filters={"eboekhouden_mutation_nr": "OPENING_BALANCE"},
            pluck="name",
        ):
            try:
                doc = frappe.get_doc("Journal Entry", je)
                if doc.docstatus == 1:
                    doc.cancel()
            except Exception:
                frappe.db.rollback()
            frappe.delete_doc("Journal Entry", je, force=True, ignore_permissions=True)
            purge_ledger_rows("Journal Entry", je)
        frappe.db.commit()

    def _make_opening_balance_je(self):
        """Pre-create a balanced, SUBMITTED Opening Entry JE tagged OPENING_BALANCE so
        _import_opening_balances' already-imported early-return fires (success +
        journal_entry) with no API call. Two plain asset lines => balanced, no
        party required. Submitted, not draft: since #3548 a draft OPENING_BALANCE is a
        stale leftover that a rerun replaces, not an import."""
        offset = self._make_account("EBST OB Offset", "", "Asset")
        je = frappe.new_doc("Journal Entry")
        je.company = COMPANY
        je.posting_date = nowdate()
        je.voucher_type = "Opening Entry"
        je.eboekhouden_mutation_nr = "OPENING_BALANCE"
        je.append(
            "accounts",
            {"account": self.bank, "debit_in_account_currency": 100, "cost_center": self.cost_center},
        )
        je.append(
            "accounts",
            {"account": offset, "credit_in_account_currency": 100, "cost_center": self.cost_center},
        )
        je.insert(ignore_permissions=True)
        je.submit()
        return je

    @staticmethod
    def _ob_api(*, data=None, success=True, status_code=200, error=None):
        api = MagicMock()
        payload = {"success": success, "status_code": status_code}
        if data is not None:
            payload["data"] = data
        if error is not None:
            payload["error"] = error
        api.make_request.return_value = payload
        return api

    def test_type0_existing_ob_counts_one_imported(self):
        """An already-imported OPENING_BALANCE => _import_opening_balances returns
        success + journal_entry => the type-0 branch tallies imported == 1 with no
        API fetch."""
        self._make_opening_balance_je()
        doc = self._make_migration(migrate_transactions=0)
        fake = _FakeIterator(per_type={0: [{"id": 1, "type": 0}]})

        with patch(ITERATOR_TARGET, new=fake):
            result = start_full_rest_import(doc.name, mutation_types=[0])

        self.assertTrue(result["success"], msg=f"unexpected failure: {result}")
        self.assertEqual(result["stats"]["invoices_created"], 1)
        self.assertEqual(fake.requested_types, [0])

    def test_type0_empty_opening_balances_imports_zero(self):
        """OB API returns an empty list => success + journal_entry None => the
        branch tallies imported == 0, run still succeeds."""
        doc = self._make_migration(migrate_transactions=0)
        fake = _FakeIterator(per_type={0: [{"id": 1, "type": 0}]})
        api = self._ob_api(data="[]")

        with patch(ITERATOR_TARGET, new=fake), patch(self.OB_API_TARGET, return_value=api):
            result = start_full_rest_import(doc.name, mutation_types=[0])

        self.assertTrue(result["success"], msg=f"unexpected failure: {result}")
        self.assertEqual(result["stats"]["invoices_created"], 0)
        api.make_request.assert_called_once()
        # Nothing persisted under the OPENING_BALANCE marker.
        self.assertFalse(
            frappe.db.exists(
                "Journal Entry", {"company": COMPANY, "eboekhouden_mutation_nr": "OPENING_BALANCE"}
            )
        )

    def test_type0_api_failure_counts_all_as_failed(self):
        """An OB fetch failure => _import_opening_balances returns success False =>
        the branch tallies failed == len(iterator mutations) and surfaces the OB
        error in stats; the overall run is NOT aborted."""
        doc = self._make_migration(migrate_transactions=0)
        ob_muts = [{"id": 1, "type": 0}, {"id": 2, "type": 0}]
        fake = _FakeIterator(per_type={0: ob_muts})
        api = self._ob_api(success=False, status_code=500, error="boom")

        with patch(ITERATOR_TARGET, new=fake), patch(self.OB_API_TARGET, return_value=api):
            result = start_full_rest_import(doc.name, mutation_types=[0])

        self.assertTrue(result["success"], msg=f"unexpected failure: {result}")
        self.assertEqual(result["stats"]["invoices_created"], 0)
        self.assertEqual(result["stats"]["total_mutations"], len(ob_muts))
        joined = "\n".join(result["stats"]["errors"])
        self.assertIn("Failed to fetch opening balances", joined)

    def test_type0_error_that_repeats_the_text_of_a_mutation(self):
        """The detailed errors show only the length of that text (#4878)."""
        doc = self._make_migration(migrate_transactions=0)
        text = "J. Testpersoon beginsaldo"
        fake = _FakeIterator(per_type={0: [{"id": 1, "type": 0, "description": text}]})
        api = self._ob_api(success=False, status_code=500, error=f"refused {text}")
        filters = {"method": ["like", "%Opening Balances - Detailed Errors%"]}
        before = frappe.get_all("Error Log", filters=filters, pluck="name")

        with patch(ITERATOR_TARGET, new=fake), patch(self.OB_API_TARGET, return_value=api):
            start_full_rest_import(doc.name, mutation_types=[0])

        (row,) = [
            row
            for row in frappe.get_all("Error Log", filters=filters, fields=["name", "error"])
            if row.name not in before
        ]
        self.assertIn("refused", row.error)
        self.assertNotIn("Testpersoon", row.error)

    def test_type0_is_exempt_from_date_filtering(self):
        """Type 0 is NOT date-filtered: an OB mutation dated OUTSIDE the window
        still routes to the OB import (a non-zero type would be filtered out)."""
        doc = self._make_migration(date_from="2024-01-01", date_to="2024-01-31", migrate_transactions=0)
        fake = _FakeIterator(per_type={0: [{"id": 1, "type": 0, "date": "2023-06-15"}]})
        api = self._ob_api(data="[]")

        with patch(ITERATOR_TARGET, new=fake), patch(self.OB_API_TARGET, return_value=api):
            result = start_full_rest_import(doc.name, mutation_types=[0])

        self.assertTrue(result["success"], msg=f"unexpected failure: {result}")
        # The OB import was still attempted despite the out-of-window date.
        api.make_request.assert_called_once()

    def test_type0_auto_added_first_for_full_import(self):
        """A full import (migrate_transactions=1, no date_from) with the DEFAULT
        type set prepends type 0 so opening balances are fetched FIRST."""
        doc = self._make_migration(migrate_transactions=1)  # no date_from => is_full_import
        fake = _FakeIterator(per_type={})  # every type empty => cheap

        with patch(ITERATOR_TARGET, new=fake):
            result = start_full_rest_import(doc.name, mutation_types=None)

        self.assertTrue(result["success"], msg=f"unexpected failure: {result}")
        self.assertEqual(fake.requested_types, [0, 1, 2, 3, 4, 5, 6, 7])

    # A ledger id PRIVATE to this test. Ledger mappings are keyed by ledger_id
    # GLOBALLY and persist across suites, so reusing a shared id (1310/1610/...)
    # risks resolving to a SIBLING suite's company account -> an OB JE whose lines
    # "do not belong to" COMPANY. A private id mapped to OUR own bank account keeps
    # the JE valid no matter what other suites mapped first.
    OB_PRIVATE_LEDGER = 8_800_777

    def _ensure_private_ob_mapping(self):
        """Point OB_PRIVATE_LEDGER at THIS company's bank account (upsert), so the
        opening-balance build resolves to an account that belongs to COMPANY."""
        existing = frappe.db.get_value(
            "E-Boekhouden Ledger Mapping", {"ledger_id": str(self.OB_PRIVATE_LEDGER)}, "name"
        )
        if existing:
            frappe.db.set_value("E-Boekhouden Ledger Mapping", existing, "erpnext_account", self.bank)
        else:
            m = frappe.new_doc("E-Boekhouden Ledger Mapping")
            m.ledger_id = self.OB_PRIVATE_LEDGER
            m.ledger_code = str(self.OB_PRIVATE_LEDGER)
            m.ledger_name = "EBST OB Private Bank"
            m.erpnext_account = self.bank
            m.insert(ignore_permissions=True)
        frappe.db.commit()

    def test_type0_real_opening_balances_create_submitted_je(self):
        """Deep path: type-0 with REAL opening-balance data routes through
        _import_opening_balances, which BUILDS, SAVES and SUBMITS a real
        OPENING_BALANCE Journal Entry. The orchestrator converts that into
        imported == 1. The earlier type-0 tests only exercise the empty / failure /
        already-imported tallies; this one drives the full JE-creation path end to
        end through the orchestrator.

        A single bank (Asset) line of +1000 posts a 1000 debit; the builder adds a
        1000 temp-diff credit so the entry balances and submits — no party needed.
        """
        self._ensure_private_ob_mapping()
        doc = self._make_migration(migrate_transactions=0)
        fake = _FakeIterator(per_type={0: [{"id": 1, "type": 0}]})
        ob_payload = [
            {"id": 101, "ledgerId": self.OB_PRIVATE_LEDGER, "amount": 1000.0, "date": nowdate()},
        ]
        api = self._ob_api(data=frappe.as_json(ob_payload))

        with patch(ITERATOR_TARGET, new=fake), patch(self.OB_API_TARGET, return_value=api):
            result = start_full_rest_import(doc.name, mutation_types=[0])

        self.assertTrue(result["success"], msg=f"unexpected failure: {result}")
        self.assertEqual(result["stats"]["invoices_created"], 1)
        api.make_request.assert_called_once()

        # A REAL submitted OPENING_BALANCE JE was produced by the deep path.
        je_name = frappe.db.exists(
            "Journal Entry",
            {
                "company": COMPANY,
                "eboekhouden_mutation_nr": "OPENING_BALANCE",
                "voucher_type": "Opening Entry",
            },
        )
        self.assertTrue(je_name, "expected a real OPENING_BALANCE JE from the type-0 deep path")
        je = frappe.get_doc("Journal Entry", je_name)
        self.assertEqual(je.docstatus, 1)
        self.assertAlmostEqual(je.total_debit, je.total_credit, places=2)
        self.assertEqual(je.total_debit, 1000.0)
        # The bank line carries the +1000 as a debit; a balancing temp-diff credit
        # makes the Opening Entry balance.
        bank_line = next(r for r in je.accounts if r.account == self.bank)
        self.assertEqual(bank_line.debit_in_account_currency, 1000.0)
        self.assertGreater(len(je.accounts), 1, "expected a balancing line beyond the bank line")
