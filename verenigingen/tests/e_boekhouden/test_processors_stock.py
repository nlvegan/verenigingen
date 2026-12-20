"""
Tests for the eBoekhouden StockProcessor.

Covers ``e_boekhouden/utils/processors/stock_processor.py``: routing
(``can_process`` for stock mutation types 7/10 and stock-account detection),
ledger->account lookup, stock-account classification, warehouse/item
get-or-create, and the early-return branches of ``process()`` (no rows, no
stock account, zero amount).

Real integration tests against a EUR company. The full Stock Reconciliation
submit path is exercised end-to-end by ``TestStockReconciliationCreateIntegration``
(warehouse/item valuation chain plus the ``eboekhouden_mutation_nr`` custom field,
now synced from fixtures so the mutation-id stash persists and duplicate detection
works).

Run with:
    bench --site test_site_2 run-tests --app verenigingen \\
        --module verenigingen.tests.e_boekhouden.test_processors_stock
"""

from unittest.mock import patch

import frappe

from verenigingen.e_boekhouden.utils.processors.stock_processor import StockProcessor
from verenigingen.tests.e_boekhouden.test_party_creation_lock_errors_3029 import _lock_error_at_driver_3029
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase, shared_fixture
from verenigingen.tests.support.eboekhouden_test_accounts import (
    get_second_eur_test_company,
    get_test_leaf_account,
)


@shared_fixture
def _persist_eur_company():
    """Return a DEDICATED EUR company name, creating it if needed.

    Must be deterministic: grabbing an arbitrary ``default_currency == EUR``
    company makes the suite depend on which EUR companies happen to exist on the
    site (sibling suites create several, ERPNext ships restricted test companies),
    so the resolved company -- and its stock/FY/account setup -- varied run to run
    and broke the Stock Reconciliation submit on a fresh sharded CI site. Always
    use our own named company so the fixture chain is self-contained.

    ``@shared_fixture`` because ``"EBKH EUR Test Co"`` is shared master data built
    identically by ``test_processors_base.py`` and ``test_payment_entry_handler.py``
    (#989): without the decorator, the first test BODY anywhere to call this after
    an earlier class's ``setUpClass`` has already built the company would have its
    insert attributed to that one test, and the drain would take the company away
    from every later class in the shard (#328/#330).
    """
    name = "EBKH EUR Test Co"
    if frappe.db.exists("Company", name):
        return name

    company = frappe.new_doc("Company")
    company.company_name = name
    company.abbr = "EETC"
    company.default_currency = "EUR"
    company.country = "Netherlands"
    company.insert(ignore_permissions=True)
    return company.name


def _setup_stock_account(company):
    """Return a non-group Stock account for the company, creating one if absent.

    A Stock account must hang under an Asset group; we reuse the company's first
    Asset group as parent. This makes the stock-path tests deterministic instead
    of silently skipping on sites without a pre-seeded Stock account.
    """
    existing = frappe.db.get_value(
        "Account", {"company": company, "account_type": "Stock", "is_group": 0}, "name"
    )
    if existing:
        return existing

    abbr = frappe.db.get_value("Company", company, "abbr")
    full = f"EBkh Test Stock - {abbr}"
    if frappe.db.exists("Account", full):
        return full

    parent = frappe.db.get_value("Account", {"company": company, "root_type": "Asset", "is_group": 1}, "name")
    if not parent:
        return None

    doc = frappe.new_doc("Account")
    doc.account_name = "EBkh Test Stock"
    doc.company = company
    doc.parent_account = parent
    doc.root_type = "Asset"
    doc.account_type = "Stock"
    doc.is_group = 0
    doc.insert(ignore_permissions=True)
    return doc.name


def _persist_ledger_mapping(ledger_id, account):
    """Upsert an E-Boekhouden Ledger Mapping linking a ledger id to an account.

    The mapping doctype is keyed by ledger_id GLOBALLY and persists across runs.
    These suite-private ledger ids must point at THIS run's company account; a
    stale row from a prior run (when the helper resolved a different EUR company)
    would otherwise resolve to a FOREIGN company's account and the Stock
    Reconciliation submit would reject it ("Account ... does not belong to
    Company"). Re-point the existing row instead of leaving it stale.
    """
    existing = frappe.db.get_value("E-Boekhouden Ledger Mapping", {"ledger_id": str(ledger_id)}, "name")
    if existing:
        if frappe.db.get_value("E-Boekhouden Ledger Mapping", existing, "erpnext_account") != account:
            frappe.db.set_value("E-Boekhouden Ledger Mapping", existing, "erpnext_account", account)
            frappe.db.commit()
        return
    doc = frappe.new_doc("E-Boekhouden Ledger Mapping")
    doc.ledger_id = str(ledger_id)
    doc.ledger_code = f"TEST{ledger_id}"
    doc.ledger_name = f"Test Ledger {ledger_id}"
    doc.erpnext_account = account
    doc.insert(ignore_permissions=True)


class TestStockProcessor(EnhancedTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = _persist_eur_company()
        cls.stock_account = _setup_stock_account(cls.company)
        # Deterministic: the helper creates a Stock account if none exists, so the
        # stock-path tests below must not silently skip.
        assert cls.stock_account, f"Could not get/create a Stock account for {cls.company}"

    def _processor(self):
        return StockProcessor(self.company)

    # ---- _is_stock_account ----

    def test_is_stock_account_none(self):
        self.assertFalse(self._processor()._is_stock_account(None))

    def test_is_stock_account_nonexistent(self):
        self.assertFalse(self._processor()._is_stock_account("No Such Account - X"))

    def test_is_stock_account_true_for_stock(self):
        self.assertTrue(self._processor()._is_stock_account(self.stock_account))

    def test_is_stock_account_false_for_non_stock(self):
        non_stock = frappe.db.get_value(
            "Account", {"company": self.company, "is_group": 0, "root_type": "Expense"}, "name"
        )
        self.assertFalse(self._processor()._is_stock_account(non_stock))

    # ---- _get_account_for_ledger ----

    def test_get_account_for_unknown_ledger(self):
        self.assertIsNone(self._processor()._get_account_for_ledger(99999999))

    def test_get_account_for_mapped_ledger(self):
        _persist_ledger_mapping(880011, self.stock_account)
        self.assertEqual(self._processor()._get_account_for_ledger(880011), self.stock_account)

    # ---- can_process ----

    def test_cannot_process_non_stock_type(self):
        self.assertFalse(self._processor().can_process({"id": 1, "type": 3}))

    def test_type7_without_stock_account_false(self):
        self.assertFalse(
            self._processor().can_process({"id": 2, "type": 7, "ledgerId": 99999999, "rows": []})
        )

    def test_type7_with_stock_main_ledger_true(self):
        _persist_ledger_mapping(880012, self.stock_account)
        self.assertTrue(self._processor().can_process({"id": 3, "type": 7, "ledgerId": 880012, "rows": []}))

    def test_type10_with_stock_row_ledger_true(self):
        _persist_ledger_mapping(880013, self.stock_account)
        self.assertTrue(
            self._processor().can_process(
                {"id": 4, "type": 10, "ledgerId": 99999999, "rows": [{"ledgerId": 880013}]}
            )
        )

    # ---- process() early returns ----

    def test_process_no_rows_returns_none(self):
        # None is returned on many paths; pin the SPECIFIC "no rows" branch via debug_info.
        p = self._processor()
        result = p.process({"id": 5, "type": 7, "rows": []})
        self.assertIsNone(result)
        self.assertTrue(any("has no rows" in m for m in p.debug_info), p.debug_info)

    def test_process_no_stock_account_returns_none(self):
        # Rows present but none map to a stock account -> "No stock account" branch.
        p = self._processor()
        result = p.process(
            {"id": 6, "type": 7, "ledgerId": 99999999, "rows": [{"ledgerId": 99999998, "amount": 100}]}
        )
        self.assertIsNone(result)
        self.assertTrue(any("No stock account" in m for m in p.debug_info), p.debug_info)

    def test_process_zero_amount_returns_none(self):
        # Stock account is the main ledger, row amount ~0 -> zero adjustment -> None.
        # Pin the SPECIFIC "zero amount" branch (distinct from no-rows / no-account).
        _persist_ledger_mapping(880014, self.stock_account)
        p = self._processor()
        result = p.process(
            {"id": 7, "type": 7, "ledgerId": 880014, "rows": [{"ledgerId": 99999998, "amount": 0}]}
        )
        self.assertIsNone(result)
        self.assertTrue(any("zero amount" in m for m in p.debug_info), p.debug_info)

    # ---- warehouse / item helpers ----

    def test_get_or_create_warehouse(self):
        warehouse = self._processor()._get_or_create_warehouse()
        self.assertTrue(warehouse)
        self.assertTrue(frappe.db.exists("Warehouse", warehouse))

    def test_get_or_create_stock_item_idempotent(self):
        p = self._processor()
        item1 = p._get_or_create_stock_item("30000 - Voorraden Test - EETC")
        item2 = p._get_or_create_stock_item("30000 - Voorraden Test - EETC")
        self.assertEqual(item1, item2)
        self.assertTrue(frappe.db.exists("Item", item1))
        # The helper's contract is to create a *stock* item (stock_processor.py
        # ~L297-298: is_stock_item = 1).
        self.assertEqual(frappe.db.get_value("Item", item1, "is_stock_item"), 1)

    def test_get_or_create_stock_item_naming(self):
        item = self._processor()._get_or_create_stock_item("12345 - Inventory - EETC")
        self.assertEqual(item, "STOCK_INVENTORY")


def _setup_expense_account(company):
    """Return a non-group Expense account to act as the stock counterparty."""
    return frappe.db.get_value("Account", {"company": company, "is_group": 0, "root_type": "Expense"}, "name")


def _setup_contra_account(company):
    """Return a non-group, non-Stock Balance Sheet account to act as the contra.

    A Balance Sheet account is valid as a difference account whether or not the
    company already has Stock Ledger Entries (ERPNext requires one for the first
    entry), so the processor must pick it over any default.
    """
    abbr = frappe.db.get_value("Company", company, "abbr")
    full = f"EBkh Test Contra - {abbr}"
    if frappe.db.exists("Account", full):
        return full
    parent = frappe.db.get_value("Account", {"company": company, "root_type": "Asset", "is_group": 1}, "name")
    doc = frappe.new_doc("Account")
    doc.account_name = "EBkh Test Contra"
    doc.company = company
    doc.parent_account = parent
    doc.root_type = "Asset"
    doc.is_group = 0
    doc.insert(ignore_permissions=True)
    return doc.name


def _ensure_current_fiscal_year():
    """Ensure a Fiscal Year covers today's date AND applies to every company.

    erpnext's global test setup restricts the current calendar-year Fiscal Year
    to ``_Test Company`` via the FY ``companies`` child table, so submitting a
    dated Stock Reconciliation against the EUR test company otherwise fails
    "Date <today> is not in any active Fiscal Year". We provision the FY via the
    product creator and drop every company restriction on the FYs covering
    today(), commit (to survive per-test rollback), and bust the per-company FY
    cache.
    """
    from frappe.utils import getdate, today

    from verenigingen.tests.setup import ensure_test_fiscal_year_for_all_companies

    ensure_test_fiscal_year_for_all_companies()

    d = getdate(today())
    covering = frappe.db.sql(
        """
        SELECT name FROM `tabFiscal Year`
        WHERE %s BETWEEN year_start_date AND year_end_date AND disabled = 0
        """,
        (d,),
        pluck=True,
    )
    for fy_name in covering:
        if frappe.db.exists("Fiscal Year Company", {"parent": fy_name}):
            frappe.db.delete("Fiscal Year Company", {"parent": fy_name})
    frappe.db.commit()  # fixture must outlive per-test rollback
    frappe.cache().delete_value("fiscal_years")


class TestStockReconciliationCreateIntegration(EnhancedTestCase):
    """Integration tests that drive the REAL Stock Reconciliation create path
    (StockProcessor.process -> _create_stock_reconciliation) and assert the
    submitted document's stock content: item, warehouse, qty, valuation_rate,
    amount, purpose, expense_account, and docstatus.

    This exercises the full submit chain (Stock Reconciliation insert + submit,
    which posts stock ledger + GL entries) with real fixtures: a Stock account,
    an Expense counterparty account, and E-Boekhouden Ledger Mappings linking
    both. There is no external boundary here -- StockProcessor.process is fully
    DB-driven.

    Stock Reconciliation now carries the ``eboekhouden_mutation_nr`` custom field
    (added to fixtures alongside the four other import doctypes), so the
    processor's mutation-id stash persists and the duplicate-detection branch is
    exercised in ``test_mutation_nr_persists_and_enables_duplicate_detection``.
    """

    STOCK_LEDGER_ID = 882001
    EXPENSE_LEDGER_ID = 882002
    CONTRA_LEDGER_ID = 882003

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = _persist_eur_company()
        _ensure_current_fiscal_year()
        cls.stock_account = _setup_stock_account(cls.company)
        assert cls.stock_account, f"Could not get/create a Stock account for {cls.company}"
        cls.expense_account = _setup_expense_account(cls.company)
        assert cls.expense_account, f"No Expense account for {cls.company}"
        _persist_ledger_mapping(cls.STOCK_LEDGER_ID, cls.stock_account)
        _persist_ledger_mapping(cls.EXPENSE_LEDGER_ID, cls.expense_account)
        cls.contra_account = _setup_contra_account(cls.company)
        _persist_ledger_mapping(cls.CONTRA_LEDGER_ID, cls.contra_account)

    def _processor(self):
        return StockProcessor(self.company)

    _id_counter = 0

    def _unique_id(self):
        import random

        TestStockReconciliationCreateIntegration._id_counter += 1
        return (
            (int(frappe.utils.now_datetime().timestamp()) % 2000000) * 1000
            + random.randint(0, 999)
            + TestStockReconciliationCreateIntegration._id_counter
        )

    def _assert_difference_account_is_not_a_stock_account(self, saved):
        # ERPNext (version-16, 39f7af1ea3) rejects a Stock account as the
        # Stock Reconciliation difference account; the stock side is booked
        # from the Warehouse's inventory account instead.
        self.assertTrue(saved.expense_account)
        self.assertNotEqual(saved.expense_account, self.stock_account)
        self.assertNotEqual(frappe.db.get_value("Account", saved.expense_account, "account_type"), "Stock")
        self.assertEqual(frappe.db.get_value("Account", saved.expense_account, "company"), self.company)

    def test_difference_account_is_the_mutation_counterparty(self):
        # The mutation's counterparty ledger is the true contra, so it is used
        # as the difference account when it is a valid (non-Stock) account.
        p = self._processor()
        mut = {
            "id": self._unique_id(),
            "type": 7,
            "date": frappe.utils.today(),
            "description": "integration contra stock adjustment",
            "ledgerId": self.STOCK_LEDGER_ID,
            "rows": [{"ledgerId": self.CONTRA_LEDGER_ID, "amount": 10.0}],
        }
        doc = p.process(mut)
        self.assertIsNotNone(doc, p.debug_info)
        saved = frappe.get_doc("Stock Reconciliation", doc.name)
        self.assertEqual(saved.expense_account, self.contra_account)
        self._assert_difference_account_is_not_a_stock_account(saved)

    def test_difference_account_never_a_stock_account_even_as_counterparty(self):
        # Control: a Stock account on BOTH sides must not become the difference
        # account; the resolver falls through to ERPNext's own defaults.
        p = self._processor()
        account = p._get_difference_account(self.stock_account)
        self.assertNotEqual(account, self.stock_account)
        # The resolver falls through to ERPNext's defaults (see the sibling fallback test), so a
        # None here would skip the type check below (#4202).
        self.assertTrue(account, p.debug_info)
        self.assertNotEqual(frappe.db.get_value("Account", account, "account_type"), "Stock")

    def test_difference_account_falls_back_when_no_counterparty(self):
        p = self._processor()
        account = p._get_difference_account(None)
        self.assertTrue(account, p.debug_info)
        self.assertNotEqual(frappe.db.get_value("Account", account, "account_type"), "Stock")
        self.assertEqual(frappe.db.get_value("Account", account, "company"), self.company)
        # The fallback is recorded, with the reason.
        self.assertTrue(any("Difference account fallback" in m and account in m for m in p.debug_info))

    def test_receivable_counterparty_is_not_used_as_difference_account(self):
        # ERPNext demands a party on a Receivable account, which a Stock
        # Reconciliation cannot give (the mutation would be dropped). Control row:
        # a REAL Receivable account of the company is the counterparty.
        receivable = frappe.db.get_value(
            "Account", {"company": self.company, "account_type": "Receivable", "is_group": 0}, "name"
        )
        self.assertTrue(receivable, "fixture company has no Receivable account")
        p = self._processor()
        account = p._get_difference_account(receivable)
        self.assertTrue(account)
        self.assertNotEqual(account, receivable)
        self.assertTrue(any("account type Receivable" in m for m in p.debug_info), p.debug_info)

    def test_payable_counterparty_is_not_used_as_difference_account(self):
        payable = frappe.db.get_value(
            "Account", {"company": self.company, "account_type": "Payable", "is_group": 0}, "name"
        )
        self.assertTrue(payable, "fixture company has no Payable account")
        self.assertNotEqual(self._processor()._get_difference_account(payable), payable)

    def test_first_entry_pl_counterparty_fallback_is_recorded(self):
        # With no Stock Ledger Entry for the company, a P&L counterparty is passed
        # over; the debug_info must say why so the import-order dependence is visible.
        # `self.company` accumulates stock ledger entries from the sibling tests, so
        # use the second EUR test company, which no stock test ever posts to, and
        # FAIL (not skip) if that ever stops being true (#4515).
        company = get_second_eur_test_company()
        self.assertFalse(
            frappe.db.exists("Stock Ledger Entry", {"company": company}),
            f"{company} must have no stock ledger for the first-entry rule to apply",
        )
        # A plain P&L leaf (no account_type), so it is neither a Stock account nor one of
        # ERPNext's default difference accounts.
        pl_account = get_test_leaf_account(company, root_type="Expense", account_type="")
        p = StockProcessor(company)
        account = p._get_difference_account(pl_account)
        self.assertNotEqual(account, pl_account)
        self.assertTrue(any("no stock ledger yet" in m for m in p.debug_info), p.debug_info)

    def test_a_lock_error_ensuring_the_fiscal_year_is_not_swallowed_into_a_none_result_3061(self):
        """#3061: the processor's own handlers (fiscal-year step, then the outer
        ``except Exception``) used to turn a 1213/1205 into a debug line and ``None``. The error
        is injected at the DRIVER (not provoked); no server ROLLBACK is issued."""
        self.expectErrorLog("Fiscal Year Auto-Creation Error")
        for code, error in ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError)):
            with self.subTest(code=code):
                mut = {
                    "id": self._unique_id(),
                    "type": 7,
                    "date": frappe.utils.today(),
                    "description": "lock error 3061",
                    "ledgerId": self.STOCK_LEDGER_ID,
                    "rows": [{"ledgerId": self.EXPENSE_LEDGER_ID, "amount": 25.0}],
                }
                inject, hits = _lock_error_at_driver_3029(
                    "BETWEEN year_start_date AND year_end_date", ("SELECT",), code
                )
                with inject, self.assertRaises(error):
                    self._processor().process(mut)
                self.assertTrue(hits, "the injection must have fired")

    def test_a_lock_error_creating_the_stock_item_is_not_swallowed_into_none_3061(self):
        """#3061: ``_get_or_create_stock_item`` logged a 1213/1205 into debug_info and returned
        None. Injected at the driver on the Item INSERT; a fresh account name per code so the
        ``exists`` shortcut never hides the create branch."""
        for code, error in ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError)):
            with self.subTest(code=code):
                account = f"99{self._unique_id()} - Lock3061 - {code}"
                inject, hits = _lock_error_at_driver_3029("`tabItem`", ("INSERT",), code)
                with inject, self.assertRaises(error):
                    self._processor()._get_or_create_stock_item(account)
                self.assertTrue(hits, "the injection must have fired")

    def test_a_lock_error_creating_the_warehouse_is_not_swallowed_into_none_3061(self):
        """#3061: same shape for ``_get_or_create_warehouse``'s create branch."""
        for code, error in ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError)):
            with self.subTest(code=code):
                inject, hits = _lock_error_at_driver_3029("`tabWarehouse`", ("INSERT",), code)
                real_get_value = frappe.db.get_value

                def no_existing_warehouse(doctype, *args, **kwargs):
                    return None if doctype == "Warehouse" else real_get_value(doctype, *args, **kwargs)

                # Mock justified: hides only the existing-Warehouse lookup so the create branch runs
                with patch("frappe.db.get_value", no_existing_warehouse), inject:
                    with self.assertRaises(error):
                        self._processor()._get_or_create_warehouse()
                self.assertTrue(hits, "the injection must have fired")

    def test_stock_reconciliation_created_and_submitted_with_content(self):
        p = self._processor()
        mut = {
            "id": self._unique_id(),
            "type": 7,
            "date": frappe.utils.today(),
            "description": "integration stock adjustment",
            # Stock account is the MAIN ledger -> processor takes amount = -row_amount.
            "ledgerId": self.STOCK_LEDGER_ID,
            "rows": [{"ledgerId": self.EXPENSE_LEDGER_ID, "amount": 25.0}],
        }
        self.assertTrue(p.can_process(mut))

        doc = p.process(mut)
        self.assertIsNotNone(doc, p.debug_info)

        saved = frappe.get_doc("Stock Reconciliation", doc.name)
        # The Stock Reconciliation must be submitted (posts stock + GL entries).
        self.assertEqual(saved.docstatus, 1)
        self.assertEqual(saved.purpose, "Stock Reconciliation")
        self.assertEqual(saved.company, self.company)
        self._assert_difference_account_is_not_a_stock_account(saved)

        # Exactly one stock line, with the expected item/warehouse/qty/valuation.
        self.assertEqual(len(saved.items), 1)
        line = saved.items[0]
        # Item is the get-or-create stock item for the stock account, and it is
        # a real stock item that exists in the DB.
        self.assertTrue(line.item_code)
        self.assertTrue(frappe.db.exists("Item", line.item_code))
        self.assertEqual(frappe.db.get_value("Item", line.item_code, "is_stock_item"), 1)
        # Warehouse is a real non-group warehouse for the company.
        self.assertTrue(line.warehouse)
        self.assertEqual(frappe.db.get_value("Warehouse", line.warehouse, "company"), self.company)
        # qty == abs(amount); rate is the product's flat €1.00/unit assumption;
        # amount == abs(amount). amount here is -row_amount = -25.0 -> abs 25.0.
        self.assertEqual(line.qty, 25.0)
        self.assertEqual(line.valuation_rate, 1.0)
        self.assertEqual(line.amount, 25.0)

        # The submit must have produced a real stock effect: a Stock Ledger
        # Entry for this item/warehouse tied to the reconciliation.
        sle_count = frappe.db.count(
            "Stock Ledger Entry",
            {"voucher_type": "Stock Reconciliation", "voucher_no": saved.name},
        )
        self.assertGreaterEqual(sle_count, 1)

    def test_stock_reconciliation_amount_from_stock_row_ledger(self):
        # When the stock account is a ROW ledger (not the main ledger), the
        # processor takes amount = +row_amount. Assert qty/amount track that.
        p = self._processor()
        # main ledger maps to the expense (non-stock) account; stock is in the row.
        mut = {
            "id": self._unique_id(),
            "type": 10,
            "date": frappe.utils.today(),
            "description": "integration stock row adjustment",
            "ledgerId": self.EXPENSE_LEDGER_ID,
            "rows": [{"ledgerId": self.STOCK_LEDGER_ID, "amount": 12.0}],
        }
        self.assertTrue(p.can_process(mut))
        doc = p.process(mut)
        self.assertIsNotNone(doc, p.debug_info)

        saved = frappe.get_doc("Stock Reconciliation", doc.name)
        self.assertEqual(saved.docstatus, 1)
        self._assert_difference_account_is_not_a_stock_account(saved)
        self.assertEqual(len(saved.items), 1)
        self.assertEqual(saved.items[0].qty, 12.0)
        self.assertEqual(saved.items[0].amount, 12.0)
        self.assertEqual(saved.items[0].valuation_rate, 1.0)

    def test_mutation_nr_persists_and_enables_duplicate_detection(self):
        # Regression: Stock Reconciliation now carries the eboekhouden_mutation_nr
        # custom field (like the four other import doctypes). Previously the
        # processor stashed the mutation id on an attribute with no DB column, so
        # the value was silently dropped on save and base_processor.check_duplicate
        # could never find an already-imported stock mutation.
        p = self._processor()
        mut_id = self._unique_id()
        mut = {
            "id": mut_id,
            "type": 7,
            "date": frappe.utils.today(),
            "description": "integration dedup stock adjustment",
            "ledgerId": self.STOCK_LEDGER_ID,
            "rows": [{"ledgerId": self.EXPENSE_LEDGER_ID, "amount": 30.0}],
        }
        doc = p.process(mut)
        self.assertIsNotNone(doc, p.debug_info)

        saved = frappe.get_doc("Stock Reconciliation", doc.name)
        # The mutation id is now persisted to the DB (previously a no-op).
        self.assertEqual(saved.eboekhouden_mutation_nr, str(mut_id))

        # The duplicate-detection branch keyed on that field resolves the existing
        # document; a different mutation id must not match.
        self.assertEqual(p.check_duplicate(str(mut_id), "Stock Reconciliation"), saved.name)
        self.assertIsNone(p.check_duplicate(str(mut_id + 1), "Stock Reconciliation"))


class TestOpeningStockReconciliationDifferenceAccount(EnhancedTestCase):
    """The opening-balance path (stock_opening_balance_handler) used to store the
    Stock account itself as the difference account, which ERPNext refuses."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = _persist_eur_company()
        cls.stock_account = _setup_stock_account(cls.company)
        assert cls.stock_account, f"Could not get/create a Stock account for {cls.company}"

    def _run_handler(self):
        from verenigingen.e_boekhouden.utils.stock_opening_balance_handler import (
            create_stock_reconciliation_for_opening_balance,
        )

        debug_info = []
        result = create_stock_reconciliation_for_opening_balance(
            [{"account": self.stock_account, "balance": 40.0}], self.company, debug_info
        )
        return result, debug_info

    def test_opening_reconciliation_difference_account_is_not_a_stock_account(self):
        result, debug_info = self._run_handler()
        self.assertEqual(len(result.get("created_reconciliations", [])), 1, debug_info)
        saved = frappe.get_doc("Stock Reconciliation", result["created_reconciliations"][0])
        self.assertEqual(saved.purpose, "Opening Stock")
        self.assertNotEqual(saved.expense_account, self.stock_account)
        values = frappe.db.get_value(
            "Account", saved.expense_account, ["account_type", "report_type", "company"], as_dict=True
        )
        self.assertNotEqual(values.account_type, "Stock")
        # An opening entry needs a Balance Sheet difference account.
        self.assertEqual(values.report_type, "Balance Sheet")
        self.assertEqual(values.company, self.company)

    def test_opening_reconciliation_is_idempotent(self):
        first, debug_info = self._run_handler()
        self.assertEqual(len(first.get("created_reconciliations", [])), 1, debug_info)
        second, _ = self._run_handler()
        self.assertEqual(second["created_reconciliations"], first["created_reconciliations"])
        self.assertEqual(
            frappe.db.count(
                "Stock Reconciliation", {"company": self.company, "purpose": "Opening Stock", "docstatus": 1}
            ),
            1,
        )

    def test_opening_difference_account_is_the_opening_journal_entry_balancing_account(self):
        from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import (
            _get_or_create_temporary_diff_account,
        )

        # A "Temporary Differences" account takes priority 1 in the Journal Entry's
        # lookup and differs from ERPNext's Temporary Opening, so the two choices
        # cannot coincide by accident.
        abbr = frappe.db.get_value("Company", self.company, "abbr")
        if not frappe.db.exists("Account", f"Temporary Differences - {abbr}"):
            parent = frappe.db.get_value(
                "Account", {"company": self.company, "root_type": "Equity", "is_group": 1}, "name"
            )
            frappe.get_doc(
                {
                    "doctype": "Account",
                    "account_name": "Temporary Differences",
                    "company": self.company,
                    "parent_account": parent,
                    "root_type": "Equity",
                    "account_type": "Temporary",
                    "is_group": 0,
                }
            ).insert()
        decoy_name = f"Decoy Temporary - {abbr}"
        if not frappe.db.exists("Account", decoy_name):
            frappe.get_doc(
                {
                    "doctype": "Account",
                    "account_name": "Decoy Temporary",
                    "company": self.company,
                    "parent_account": frappe.db.get_value(
                        "Account", f"Temporary Differences - {abbr}", "parent_account"
                    ),
                    "root_type": "Equity",
                    "account_type": "Temporary",
                    "is_group": 0,
                }
            ).insert()
        expected = _get_or_create_temporary_diff_account(self.company, [])
        self.assertEqual(expected, f"Temporary Differences - {abbr}")
        # Precondition: ERPNext's own opening default is a DIFFERENT account here.
        from erpnext.stock.doctype.stock_reconciliation.stock_reconciliation import get_difference_account

        self.assertNotEqual(get_difference_account("Opening Stock", self.company), expected)
        result, debug_info = self._run_handler()
        saved = frappe.get_doc("Stock Reconciliation", result["created_reconciliations"][0])
        self.assertEqual(saved.expense_account, expected)

    def test_opening_idempotency_matches_a_legacy_row_keyed_on_the_stock_account(self):
        # Probe shortcut: the legacy shape (expense_account = the stock account) can no
        # longer be created through ERPNext, so a valid draft is re-pointed with
        # db.set_value; its item deliberately differs from the handler's item so only
        # the expense_account key can match.
        from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import (
            _get_or_create_temporary_diff_account,
        )

        other_item = StockProcessor(self.company)._get_or_create_stock_item("99999 - Legacy Voorraad - EETC")
        warehouse = StockProcessor(self.company)._get_or_create_warehouse()
        legacy = frappe.new_doc("Stock Reconciliation")
        legacy.company = self.company
        legacy.posting_date = "2018-01-01"
        legacy.posting_time = "00:00:00"
        legacy.purpose = "Opening Stock"
        legacy.expense_account = _get_or_create_temporary_diff_account(self.company, [])
        legacy.append(
            "items", {"item_code": other_item, "warehouse": warehouse, "qty": 1, "valuation_rate": 1.0}
        )
        legacy.insert()
        frappe.db.set_value("Stock Reconciliation", legacy.name, "expense_account", self.stock_account)

        result, debug_info = self._run_handler()
        self.assertEqual(result["created_reconciliations"], [legacy.name], debug_info)
