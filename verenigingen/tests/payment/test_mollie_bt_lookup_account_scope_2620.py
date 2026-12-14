"""#2620 (part of): Mollie-reference Bank Transaction lookups are scoped to the Mollie account.

reference_number is unique per bank account only (#1267), so a lookup by reference alone can
return ANOTHER account's row, or a cancelled one, and report this payment as "already
processed" -- skipping a real booking. #2583 fixed the donation processor; this covers the
balance-transaction, bulk, orchestrator, recovery and debug-service siblings.

Rows are seeded with raw SQL (no Link validation); only the Mollie account config seam is
patched, and the Mollie SDK is stubbed where a site would otherwise reach the network.
Seeding a cancelled row does NOT exercise #2626 (the cancelled row still holds the #1267
unique key): each reference here has at most one row per account, so no 1062 can arise.

Run:
    scripts/testing/run_without_credentials.sh test_site_2 \\
        verenigingen.tests.payment.test_mollie_bt_lookup_account_scope_2620
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe

from verenigingen.verenigingen_payments.core.models.base import Amount
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.services.bank_transaction_creator import (
    BankTransactionCreator,
    get_bank_transaction_creator,
)

MOLLIE_ACCOUNT = "TEST-2620-Mollie Account"
OTHER_ACCOUNT = "TEST-2620-Other Account"
COMPANY = "TEST-2620-Company"


class BankTransactionScopeCase(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.ref = f"tr_2620{frappe.generate_hash(length=8)}"
        config = {"bank_account": MOLLIE_ACCOUNT, "company": COMPANY}
        patcher = patch.object(BankTransactionCreator, "get_mollie_bank_account_config", return_value=config)
        patcher.start()
        self.addCleanup(patcher.stop)

    def seed_bt(self, suffix, bank_account, docstatus=1, reference=None, transaction_id=None, date="2026-01-15"):
        name = f"TEST-2620-{suffix}-{self.ref}"
        frappe.db.sql(
            """INSERT INTO `tabBank Transaction`
               (name, creation, modified, owner, modified_by, docstatus,
                bank_account, company, reference_number, transaction_id, date)
               VALUES (%s, NOW(), NOW(), 'Administrator', 'Administrator', %s, %s, %s, %s, %s, %s)""",
            (name, docstatus, bank_account, COMPANY, reference or self.ref, transaction_id, date),
        )
        self.addCleanup(frappe.db.sql, "DELETE FROM `tabBank Transaction` WHERE name = %s", name)
        return name

    def age(self, name):
        frappe.db.sql("UPDATE `tabBank Transaction` SET creation = creation - INTERVAL 1 DAY WHERE name = %s", name)


class TestCreatorMollieLookup2620(BankTransactionScopeCase):
    def test_single_lookup_scope(self):
        creator = get_bank_transaction_creator()
        self.seed_bt("OTHER", OTHER_ACCOUNT)
        self.seed_bt("CANCELLED", MOLLIE_ACCOUNT, docstatus=2)
        self.assertIsNone(creator.find_mollie_bank_transaction(self.ref))
        own = self.seed_bt("OWN", MOLLIE_ACCOUNT, docstatus=0)
        self.assertEqual(creator.find_mollie_bank_transaction(self.ref).name, own)

    def test_batch_lookup_scope(self):
        creator = get_bank_transaction_creator()
        other_ref = f"{self.ref}b"
        self.seed_bt("OTHER", OTHER_ACCOUNT)
        own = self.seed_bt("OWN", MOLLIE_ACCOUNT, reference=other_ref)
        self.assertEqual(creator.find_mollie_bank_transactions([self.ref, other_ref]), {other_ref: own})
        self.assertEqual(creator.find_mollie_bank_transactions([]), {})

    def test_unresolvable_mollie_account_reports_none(self):
        creator = get_bank_transaction_creator()
        self.seed_bt("NOACCOUNT", None)
        with patch.object(BankTransactionCreator, "get_mollie_bank_account_config", return_value={"error": "x"}):
            self.assertIsNone(creator.find_mollie_bank_transaction(self.ref))
            self.assertEqual(creator.find_mollie_bank_transactions([self.ref]), {})

    def test_mollie_check_newer_cancelled_row_does_not_hide_a_live_one(self):
        # check_already_processed orders by the doctype sort field (date DESC): the cancelled
        # row must be the NEWER one by DATE, or the two rows tie and the test proves nothing.
        own = self.seed_bt("OWN", MOLLIE_ACCOUNT, date="2026-01-10")
        self.seed_bt("NEWER-CANCELLED", MOLLIE_ACCOUNT, docstatus=2, date="2026-02-10")
        result = get_bank_transaction_creator().check_mollie_payment_processed(self.ref)
        self.assertTrue(result["already_processed"])
        self.assertEqual(result["bank_transaction"], own)

    def test_mollie_check_cancelled_only_is_not_processed(self):
        self.seed_bt("CANCELLED", MOLLIE_ACCOUNT, docstatus=2)
        self.assertFalse(get_bank_transaction_creator().check_mollie_payment_processed(self.ref)["already_processed"])

    def test_mollie_check_unresolvable_account_fails_closed_2698(self):
        # Was "falls back to the unscoped live lookup" (#2620); #2698 ruled it must fail closed.
        self.seed_bt("ANY", OTHER_ACCOUNT)
        with patch.object(BankTransactionCreator, "get_mollie_bank_account_config", return_value={"error": "x"}):
            result = get_bank_transaction_creator().check_mollie_payment_processed(self.ref)
        self.assertEqual(result["config_error"], "x")
        self.assertFalse(result["already_processed"])
        self.assertIsNone(result["bank_transaction"], "the foreign row must not be reported")
        self.assertIsNone(result["payment_entry"])

    def test_mollie_check_other_accounts_row_is_not_processed(self):
        self.seed_bt("OTHER", OTHER_ACCOUNT)
        result = get_bank_transaction_creator().check_mollie_payment_processed(self.ref)
        self.assertFalse(result["already_processed"])


class TestOrchestratorLookups2620(BankTransactionScopeCase):
    def setUp(self):
        super().setUp()
        from verenigingen.verenigingen_payments.services.mollie_payment_orchestrator import (
            MolliePaymentOrchestrator,
        )

        self.orchestrator = MolliePaymentOrchestrator()
        # Stop any path that gets past the idempotency check before it reaches the network.
        self.orchestrator.mollie_client = MagicMock()
        self.orchestrator.mollie_client.sdk_client.payments.get.side_effect = RuntimeError("stop-2620")

    def test_status_ignores_other_accounts_and_cancelled_rows(self):
        self.seed_bt("OTHER", OTHER_ACCOUNT)
        self.seed_bt("CANCELLED", MOLLIE_ACCOUNT, docstatus=2)
        self.assertFalse(self.orchestrator.get_processing_status(self.ref).has_bank_transaction)

    def test_status_finds_own_row_under_a_newer_foreign_row(self):
        own = self.seed_bt("OWN", MOLLIE_ACCOUNT)
        self.age(own)
        self.seed_bt("NEWER-OTHER", OTHER_ACCOUNT)
        status = self.orchestrator.get_processing_status(self.ref)
        self.assertEqual(status.bank_transaction, own)

    def test_orphan_and_bt_only_paths_do_not_skip_on_foreign_or_cancelled_rows(self):
        self.seed_bt("OTHER", OTHER_ACCOUNT)
        self.seed_bt("CANCELLED", MOLLIE_ACCOUNT, docstatus=2)
        for method in (self.orchestrator.process_orphaned_payment, self.orchestrator.process_bt_only_payment):
            with self.subTest(method=method.__name__):
                result = method(self.ref)
                self.assertNotEqual(result.status, "already_processed")
                self.assertIn("stop-2620", result.error or "", "the path must go on to fetch the payment")

    def test_orphan_and_bt_only_paths_skip_on_own_row(self):
        own = self.seed_bt("OWN", MOLLIE_ACCOUNT)
        for method in (self.orchestrator.process_orphaned_payment, self.orchestrator.process_bt_only_payment):
            with self.subTest(method=method.__name__):
                result = method(self.ref)
                self.assertEqual(result.status, "already_processed")
                self.assertEqual(result.bank_transaction, own)


class TestRecoveryAndBulkLookups2620(BankTransactionScopeCase):
    def test_recovery_status_ignores_other_accounts_and_cancelled_rows(self):
        from verenigingen.verenigingen_payments.utils.payment_processing_recovery import (
            get_payment_processing_status,
        )

        self.seed_bt("OTHER", OTHER_ACCOUNT)
        self.seed_bt("CANCELLED", MOLLIE_ACCOUNT, docstatus=2)
        self.assertFalse(get_payment_processing_status(self.ref)["has_bank_transaction"])
        own = self.seed_bt("OWN", MOLLIE_ACCOUNT)
        self.assertEqual(get_payment_processing_status(self.ref)["bank_transaction"], own)

    def test_batch_checker_keeps_payments_whose_only_row_is_foreign_or_cancelled(self):
        from verenigingen.verenigingen_payments.mollie.services.bulk_payment_checker import BulkPaymentChecker

        foreign_ref, cancelled_ref, own_ref = (f"{self.ref}{s}" for s in "fco")
        self.seed_bt("OTHER", OTHER_ACCOUNT, reference=foreign_ref)
        self.seed_bt("CANCELLED", MOLLIE_ACCOUNT, docstatus=2, reference=cancelled_ref)
        self.seed_bt("OWN", MOLLIE_ACCOUNT, reference=own_ref)
        unprocessed = BulkPaymentChecker._batch_check_already_processed([foreign_ref, cancelled_ref, own_ref])
        self.assertEqual(sorted(unprocessed), sorted([foreign_ref, cancelled_ref]))

    def test_bulk_run_row_is_skipped_only_for_a_live_row_on_the_mollie_account(self):
        from verenigingen.verenigingen_payments.services import mollie_bulk_run_service as svc

        foreign = SimpleNamespace(payment_id=self.ref, attempts=0, row_status="Pending")
        own_ref = f"{self.ref}o"
        own = SimpleNamespace(payment_id=own_ref, attempts=0, row_status="Pending")
        self.seed_bt("OTHER", OTHER_ACCOUNT)
        own_bt = self.seed_bt("OWN", MOLLIE_ACCOUNT, reference=own_ref)
        run = MagicMock(status="Processing", payments=[foreign, own], last_processed_index=0)
        run.total_succeeded = run.total_skipped = run.total_failed = 0
        orchestrator = MagicMock()
        orchestrator.process_payment.side_effect = RuntimeError("stop-2620")
        with patch(
            "verenigingen.verenigingen_payments.services.mollie_payment_orchestrator.get_payment_orchestrator",
            return_value=orchestrator,
        ), patch.object(svc, "_checkpoint"), patch.object(svc, "_cancel_requested", return_value=False):
            svc._process_rows(run)
        self.assertEqual(foreign.row_status, "Failed", "a foreign-account row must not skip the payment")
        self.assertIn("stop-2620", foreign.message)
        self.assertEqual(own.row_status, "Skipped")
        self.assertEqual(own.bank_transaction, own_bt)

    def test_admin_global_retrieval_marks_processed_only_for_the_mollie_account(self):
        from verenigingen.verenigingen_payments.mollie.services import bulk_payment_admin_service as svc

        def payment(pid):
            return SimpleNamespace(
                id=pid, status="paid", amount={"currency": "EUR", "value": "10.00"}, created_at=None,
                paid_at=None, description="x", customer_id=None, subscription_id=None,
            )

        foreign_ref, own_ref = f"{self.ref}f", f"{self.ref}o"
        self.seed_bt("OTHER", OTHER_ACCOUNT, reference=foreign_ref)
        own_bt = self.seed_bt("OWN", MOLLIE_ACCOUNT, reference=own_ref)
        payment_list = MagicMock()
        payment_list.__iter__.return_value = iter([payment(foreign_ref), payment(own_ref)])
        payment_list.has_next.return_value = False
        client = MagicMock()
        client.sdk_client.payments.list.return_value = payment_list
        client.list_resource_page.side_effect = lambda name, **kw: getattr(client.sdk_client, name).list(**kw)
        matcher = MagicMock()
        matcher.find_member_for_payment.return_value = None
        with patch(
            "verenigingen.verenigingen_payments.mollie.core.client.MollieClient", return_value=client
        ), patch(
            "verenigingen.verenigingen_payments.mollie.utils.member_payment_matcher.get_member_payment_matcher",
            return_value=matcher,
        ):
            result = svc._retrieve_global_payments_with_orphans(days_back=3650, max_payments=10, payment_status_filter="all")
        self.assertNotIn("error", result)
        rows = {r["payment_id"]: r for r in result["orphaned_transactions"]}
        self.assertFalse(rows[foreign_ref]["already_processed"])
        self.assertTrue(rows[foreign_ref]["processable"])
        self.assertTrue(rows[own_ref]["already_processed"])
        self.assertEqual(rows[own_ref]["bank_transaction"], own_bt)


class TestBalanceTransactionLookups2620(BankTransactionScopeCase):
    def _transaction(self, payment_id=None):
        context = {"paymentId": payment_id} if payment_id else {}
        return SimpleNamespace(
            id=f"baltr_{self.ref}", type="payment", context=context,
            result_amount=None, initial_amount=None, created_at=None,
            get_total_deductions=lambda: 0,
        )

    def _process(self, transaction):
        from verenigingen.verenigingen_payments.services.balance_transaction_processor import (
            BalanceTransactionProcessor,
        )

        processor = BalanceTransactionProcessor.__new__(BalanceTransactionProcessor)
        return processor._process_single_transaction(transaction)

    def test_foreign_or_cancelled_rows_do_not_make_a_balance_transaction_already_processed(self):
        baltr = f"baltr_{self.ref}"
        payment_ref = f"{self.ref}p"
        cases = {
            "balance id, foreign": dict(reference=baltr, account=OTHER_ACCOUNT, docstatus=1),
            "balance id, cancelled": dict(reference=baltr, account=MOLLIE_ACCOUNT, docstatus=2),
            "payment id, foreign": dict(reference=payment_ref, account=OTHER_ACCOUNT, docstatus=1),
            "payment id, cancelled": dict(reference=payment_ref, account=MOLLIE_ACCOUNT, docstatus=2),
            "transaction_id field, foreign": dict(reference=None, account=OTHER_ACCOUNT, docstatus=1, txid=payment_ref),
            "transaction_id field, cancelled": dict(reference=None, account=MOLLIE_ACCOUNT, docstatus=2, txid=payment_ref),
        }
        for label, case in cases.items():
            with self.subTest(label):
                name = self.seed_bt(
                    "C" + frappe.generate_hash(length=4), case["account"], case["docstatus"],
                    reference=case["reference"] or f"unrelated-{frappe.generate_hash(length=6)}",
                    transaction_id=case.get("txid"),
                )
                self.addCleanup(frappe.db.sql, "DELETE FROM `tabBank Transaction` WHERE name = %s", name)
                result = self._process(self._transaction(payment_id=payment_ref))
                self.assertNotEqual(result["status"], "already_processed", result)
                self.assertNotEqual(result.get("bank_transaction"), name)
                frappe.db.sql("DELETE FROM `tabBank Transaction` WHERE name = %s", name)

    def test_own_live_row_is_already_processed_by_each_strategy(self):
        baltr = f"baltr_{self.ref}"
        payment_ref = f"{self.ref}p"
        for label, kwargs in {
            "balance id": dict(reference=baltr),
            "payment id": dict(reference=payment_ref),
            "transaction_id field": dict(reference=f"unrelated-{self.ref}", transaction_id=payment_ref),
        }.items():
            with self.subTest(label):
                name = self.seed_bt("OWN" + frappe.generate_hash(length=4), MOLLIE_ACCOUNT, **kwargs)
                self.addCleanup(frappe.db.sql, "DELETE FROM `tabBank Transaction` WHERE name = %s", name)
                result = self._process(self._transaction(payment_id=payment_ref))
                self.assertEqual(result["status"], "already_processed", result)
                self.assertEqual(result["bank_transaction"], name)
                frappe.db.sql("DELETE FROM `tabBank Transaction` WHERE name = %s", name)

    def test_status_api_reports_processed_only_for_a_live_mollie_account_row(self):
        from verenigingen.verenigingen_payments.api.balance_transaction_processing import (
            check_transaction_status,
        )

        baltr = f"baltr_{self.ref}"
        self.seed_bt("OTHER", OTHER_ACCOUNT, reference=baltr)
        self.seed_bt("CANCELLED", MOLLIE_ACCOUNT, docstatus=2, reference=baltr)
        self.assertFalse(check_transaction_status(baltr)["processed"])
        own = self.seed_bt("OWN", MOLLIE_ACCOUNT, reference=baltr)
        result = check_transaction_status(baltr)
        self.assertTrue(result["processed"])
        self.assertEqual(result["bank_transaction"]["name"], own)


class TestCallersOfTheCheck2620(BankTransactionScopeCase):
    """The two callers of check_already_processed that stayed unscoped after the first round."""

    def test_bulk_checker_customer_path_ignores_other_accounts_and_cancelled_rows(self):
        from verenigingen.tests.payment.test_bulk_payment_checker import (
            _build_checker,
            _FakeSDKClient,
            _sdk_payment,
        )

        foreign_id, cancelled_id, own_id = (f"{self.ref}{s}" for s in "fco")
        self.seed_bt("OTHER", OTHER_ACCOUNT, reference=foreign_id)
        self.seed_bt("CANCELLED", MOLLIE_ACCOUNT, docstatus=2, reference=cancelled_id)
        own = self.seed_bt("OWN", MOLLIE_ACCOUNT, reference=own_id)
        sdk = _FakeSDKClient(
            payments_by_customer={"cst_1": [_sdk_payment(i) for i in (foreign_id, cancelled_id, own_id)]}
        )
        result = _build_checker(sdk).check_payments_for_customer("cst_1", "MEM-1")
        rows = {p["id"]: p for p in result["payments"]}
        self.assertFalse(rows[foreign_id]["already_processed"])
        self.assertFalse(rows[cancelled_id]["already_processed"])
        self.assertTrue(rows[own_id]["already_processed"])
        self.assertEqual(rows[own_id]["bank_transaction"], own)

    def test_dues_processor_asks_for_the_mollie_account_scope(self):
        """Wiring test: the processor's idempotency call reaches the creator's real query with the
        Mollie account (the webhook money path; a foreign row would otherwise select partial
        processing). Spies on the creator; the query itself is covered above."""
        from verenigingen.verenigingen_payments.mollie.services.dues_payment_processor import (
            DuesPaymentProcessor,
        )

        calls = []
        real = BankTransactionCreator.check_already_processed

        def spy(creator, *args, **kwargs):
            calls.append(kwargs)
            return real(creator, *args, **kwargs)

        processor = object.__new__(DuesPaymentProcessor)
        processor.bank_tx_creator = get_bank_transaction_creator()
        payment = SimpleNamespace(status="paid", amount={"value": "10.00", "currency": "EUR"})
        with patch.object(BankTransactionCreator, "check_already_processed", spy):
            processor.process_dues_payment(self.ref, payment=payment)
        self.assertTrue(calls, "the processor must run the idempotency check")
        self.assertEqual(calls[0].get("bank_account"), MOLLIE_ACCOUNT)
        self.assertEqual(calls[0].get("company"), COMPANY)


class TestBalanceRaceAndConfig2620(BankTransactionScopeCase):
    def _transaction(self):
        return SimpleNamespace(
            id=f"baltr_{self.ref}",
            type="payment",
            context={"paymentId": self.ref},
            result_amount=None,
            # Non-zero: a zero-amount balance transaction is skipped before Bank Transaction
            # creation (#4009), which would bypass the create/duplicate-entry path under test.
            initial_amount=Amount({"value": "10.00", "currency": "EUR"}),
            created_at=None,
            get_total_deductions=lambda: 0,
        )

    def _process(self):
        from verenigingen.verenigingen_payments.services.balance_transaction_processor import (
            BalanceTransactionProcessor,
        )

        return BalanceTransactionProcessor.__new__(BalanceTransactionProcessor)._process_single_transaction(
            self._transaction()
        )

    def test_duplicate_entry_requery_ignores_foreign_and_cancelled_rows(self):
        self.seed_bt("OTHER", OTHER_ACCOUNT)
        self.seed_bt("CANCELLED", MOLLIE_ACCOUNT, docstatus=2, transaction_id=f"x-{self.ref}")
        with patch.object(BankTransactionCreator, "create", side_effect=frappe.DuplicateEntryError("BT", "x", None)):
            result = self._process()
        self.assertEqual(result["status"], "error", result)
        self.assertIn("existing Bank Transaction not found", result["error"])

    def test_duplicate_entry_requery_finds_the_concurrent_row_on_the_mollie_account(self):
        self.seed_bt("OTHER", OTHER_ACCOUNT)
        result = self._race_with_winner_on_balance_id()
        self.assertEqual(result["status"], "already_processed", result)

    def _race_with_winner_on_balance_id(self):
        winner = self.seed_bt("WINNER2", MOLLIE_ACCOUNT, docstatus=0, reference=f"baltr_{self.ref}")

        def create(*args, **kwargs):
            raise frappe.DuplicateEntryError("BT", "x", None)

        # Strategy 1 would already see the winner; hide it from strategies 1-3 only.
        with patch.object(BankTransactionCreator, "_find_matching_bank_transaction", return_value=None), patch.object(
            BankTransactionCreator, "create", side_effect=create
        ):
            result = self._process()
        self.assertEqual(result.get("bank_transaction"), winner)
        return result

    def test_config_error_comes_before_the_idempotency_check(self):
        self.seed_bt("OWN", MOLLIE_ACCOUNT, reference=f"baltr_{self.ref}")
        with patch.object(BankTransactionCreator, "get_mollie_bank_account_config", return_value={"error": "x"}):
            result = self._process()
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error"], "x")

    def test_fetch_recent_resolves_the_mollie_account_once(self):
        from verenigingen.verenigingen_payments.api import balance_transaction_processing as api

        processor = MagicMock()
        processor.balances_client.list_balance_transactions.return_value = [
            SimpleNamespace(id=f"baltr_{self.ref}{i}") for i in range(3)
        ]
        processor._process_single_transaction.return_value = {"status": "error", "error": "stop"}
        config = MagicMock(return_value={"bank_account": MOLLIE_ACCOUNT, "company": COMPANY})
        with patch.object(api, "BalanceTransactionProcessor", return_value=processor), patch.object(
            BankTransactionCreator, "get_mollie_bank_account_config", config
        ):
            result = api.fetch_recent_transactions_for_search(limit=3)
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(config.call_count, 1)


class TestOrphanConfigBeforeCustomer2620(BankTransactionScopeCase):
    def test_unresolvable_account_creates_no_customer(self):
        from verenigingen.verenigingen_payments.services.mollie_payment_orchestrator import (
            MolliePaymentOrchestrator,
        )

        orchestrator = MolliePaymentOrchestrator()
        orchestrator._find_or_create_customer_from_mollie = MagicMock(return_value="CUST-X")
        payment = SimpleNamespace(status="paid", customer_id="cst_x")
        with patch.object(BankTransactionCreator, "get_mollie_bank_account_config", return_value={"error": "x"}):
            orchestrator._bank_config_cache = None
            result = orchestrator.process_orphaned_payment(self.ref, payment=payment)
        self.assertEqual(result.status, "error")
        self.assertIn("config error", result.error)
        orchestrator._find_or_create_customer_from_mollie.assert_not_called()


class TestUnresolvableAccountFailsClosed2698(BankTransactionScopeCase):
    """#2698: with the Mollie account config unresolvable, no caller may book on a foreign row
    nor treat the payment as processed. The fault is injected at the config seam only
    (get_mollie_bank_account_config -> {"error": ...}); the checks and callers are real."""

    def _unresolvable(self):
        return patch.object(
            BankTransactionCreator, "get_mollie_bank_account_config", return_value={"error": "x-2698"}
        )

    def _process(self, **kwargs):
        from verenigingen.verenigingen_payments.mollie.domain.payment_classification import PaymentClassifier
        from verenigingen.verenigingen_payments.mollie.services.dues_payment_processor import (
            DuesPaymentProcessor,
        )

        processor = object.__new__(DuesPaymentProcessor)
        processor.bank_tx_creator = get_bank_transaction_creator()
        processor.classifier = PaymentClassifier()
        payment = SimpleNamespace(
            id=self.ref, status="paid", amount={"value": "10.00", "currency": "EUR"}
        )
        booked = []
        with patch.object(
            DuesPaymentProcessor, "_create_payment_entry_for_dues", lambda *a, **k: booked.append(a) or None
        ):
            return processor.process_dues_payment(self.ref, payment=payment, **kwargs), booked

    def test_dues_processor_does_not_book_and_reports_error(self):
        self.seed_bt("OTHER", OTHER_ACCOUNT)
        with self._unresolvable():
            result, booked = self._process()
        self.assertEqual(result["status"], "error", result)
        self.assertIn("config error", result["error"])
        self.assertIn("x-2698", result["error"])
        self.assertEqual(booked, [])
        self.assertFalse(frappe.db.exists("Payment Entry", {"reference_no": self.ref}))

    def test_dues_processor_with_foreign_payment_entry_is_not_processed_either(self):
        pe_name = f"TEST-2698-PE-{self.ref}"
        frappe.db.sql(
            """INSERT INTO `tabPayment Entry` (name, creation, modified, owner, modified_by, docstatus, reference_no)
               VALUES (%s, NOW(), NOW(), 'Administrator', 'Administrator', 1, %s)""",
            (pe_name, self.ref),
        )
        self.addCleanup(frappe.db.sql, "DELETE FROM `tabPayment Entry` WHERE name = %s", pe_name)
        with self._unresolvable():
            result, _ = self._process()
        self.assertEqual(result["status"], "error", result)
        self.assertNotEqual(result.get("skipped_reason"), "Payment Entry already exists (legacy mode)")

    def test_control_resolvable_config_ignores_foreign_row_and_goes_on(self):
        self.seed_bt("OTHER", OTHER_ACCOUNT)
        result, _ = self._process()
        self.assertNotEqual(result["status"], "already_processed", result)
        self.assertNotIn("config error", result.get("error") or "")

    def test_control_resolvable_config_own_rows_are_already_processed(self):
        own = self.seed_bt("OWN", MOLLIE_ACCOUNT)
        pe_name = f"TEST-2698-OWNPE-{self.ref}"
        frappe.db.sql(
            """INSERT INTO `tabPayment Entry` (name, creation, modified, owner, modified_by, docstatus, reference_no)
               VALUES (%s, NOW(), NOW(), 'Administrator', 'Administrator', 1, %s)""",
            (pe_name, self.ref),
        )
        self.addCleanup(frappe.db.sql, "DELETE FROM `tabPayment Entry` WHERE name = %s", pe_name)
        result, booked = self._process()
        self.assertEqual(result["status"], "already_processed", result)
        self.assertEqual(result["bank_transaction"], own)
        self.assertEqual(booked, [])

    def test_bulk_checker_customer_path_marks_unknown_not_processable(self):
        from verenigingen.tests.payment.test_bulk_payment_checker import (
            _build_checker,
            _FakeSDKClient,
            _sdk_payment,
        )

        self.seed_bt("OTHER", OTHER_ACCOUNT)
        sdk = _FakeSDKClient(payments_by_customer={"cst_1": [_sdk_payment(self.ref)]})
        with self._unresolvable():
            result = _build_checker(sdk).check_payments_for_customer("cst_1", "MEM-1")
        row = result["payments"][0]
        self.assertEqual(row["config_error"], "x-2698")
        self.assertFalse(row["processable"])
        self.assertIsNone(row["bank_transaction"])
        self.assertEqual(result["new_payments"], 0)

    def _customer_path_row(self, config_patch=None):
        from verenigingen.tests.payment.test_mollie_debug_service_bulk import (
            FakeSDKClient,
            _make_service,
            _patch_sdk,
            _Payment,
        )

        cid = f"cst_{frappe.generate_hash(length=16)}"
        member = self.create_test_member(mollie_customer_id=cid)
        payment = _Payment(payment_id=self.ref, status="paid", customer_id=cid)
        with _patch_sdk(FakeSDKClient(customer_payments=[payment])):
            service = _make_service()
            if config_patch:
                with config_patch:
                    result = service.retrieve_customer_payments_for_processing(cid)
            else:
                result = service.retrieve_customer_payments_for_processing(cid)
        row = result["payments"][0]
        self.assertEqual(row["member"], member.name)
        return row

    def test_debug_customer_path_unresolvable_is_not_processable(self):
        row = self._customer_path_row(self._unresolvable())
        self.assertEqual(row["config_error"], "x-2698")
        self.assertFalse(row["processable"])

    def test_debug_customer_path_control_resolvable_is_processable(self):
        row = self._customer_path_row()
        self.assertIsNone(row["config_error"])
        self.assertTrue(row["processable"])

    def _bulk_retrieve_row(self, config_patch=None):
        from verenigingen.services.mollie_debug_service import MollieDebugService

        payment = SimpleNamespace(
            id=self.ref, status="paid", amount={"value": "1.00", "currency": "EUR"},
            created_at=f"{frappe.utils.today()}T12:00:00.000Z", paid_at=None, description="x",
        )
        matcher = MagicMock()
        matcher.find_member_for_payment.return_value = {"name": "M-2698", "full_name": "X"}
        invoice_checker = MagicMock()
        invoice_checker.check_invoice_match_for_payment.return_value = None
        member_results, result = {}, {
            "total_filtered_by_date": 0, "total_filtered_by_duplicate": 0, "total_filtered_by_member": 0,
            "total_payments": 0, "total_payments_after_filtering": 0, "unprocessed_payments": 0,
        }
        creator = get_bank_transaction_creator()

        def run():
            MollieDebugService()._process_retrieved_payment(
                payment, matcher, creator, invoice_checker, set(), "2000-01-01", "all", 0, member_results, result
            )

        if config_patch:
            with config_patch:
                run()
        else:
            run()
        return member_results["M-2698"]["payments"][0]

    def test_debug_bulk_retrieve_unresolvable_offers_no_processing_mode(self):
        row = self._bulk_retrieve_row(self._unresolvable())
        self.assertEqual(row["config_error"], "x-2698")
        self.assertIsNone(row["processing_mode"])

    def test_debug_bulk_retrieve_control_resolvable_offers_bt_only(self):
        row = self._bulk_retrieve_row()
        self.assertIsNone(row["config_error"])
        self.assertEqual(row["processing_mode"], "bt_only")
