"""
Real-DB coverage tests for BankTransactionCreator.

Exercises the source-agnostic Bank Transaction creation paths against the real
database, focusing on the branches the existing payment/SEPA suites do not
cover:

    - create_from_dict: deposit vs withdrawal sign handling, ISO-string date
      parsing, party / bank-party / custom_* field pass-through, the
      missing-date and missing-amount guard branches, idempotency
    - create() low-level idempotency
    - create_from_settlement idempotency + creation
    - check_already_processed: Bank Transaction Draft/Submitted/Cancelled and
      the Payment Entry branch
    - link_payment_entry: real reconciliation against a Payment Entry, plus the
      already-linked idempotent short-circuit

No business-logic / frappe.db mocks: every assertion is against real documents.

Run:
    bench --site test_site_2 run-tests --app verenigingen \\
        --module verenigingen.tests.services.test_bank_transaction_creator_coverage
"""

import frappe
from frappe.utils import flt, getdate, today

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.services.bank_transaction_creator import (
    BankTransactionCreator,
)

COMPANY = "_Test Company 2"


class _BankTxnFixtureMixin:
    def _ensure_gl_account(self, name_suffix=""):
        account_name = f"BTCreator Cov Bank{name_suffix}"
        name = frappe.get_value("Account", {"company": COMPANY, "account_name": account_name}, "name")
        if name:
            return name
        parent = frappe.get_value(
            "Account", {"company": COMPANY, "account_type": "Bank", "is_group": 1}, "name"
        )
        acct = frappe.new_doc("Account")
        acct.account_name = account_name
        acct.company = COMPANY
        acct.parent_account = parent
        acct.account_type = "Bank"
        acct.account_currency = frappe.get_value("Company", COMPANY, "default_currency")
        acct.insert(ignore_permissions=True)
        return acct.name

    def _ensure_bank_account(self, gl_account, name_suffix=""):
        existing = frappe.get_value("Bank Account", {"account": gl_account}, "name")
        if existing:
            return existing
        bank_name = frappe.get_value("Bank", {}, "name")
        if not bank_name:
            bank = frappe.new_doc("Bank")
            bank.bank_name = "BTCreator Cov Bank Inst"
            bank.insert(ignore_permissions=True)
            bank_name = bank.name
        ba = frappe.new_doc("Bank Account")
        ba.account_name = f"BTCreator Cov{name_suffix}"
        ba.bank = bank_name
        ba.account = gl_account
        ba.company = COMPANY
        ba.is_company_account = 1
        ba.insert(ignore_permissions=True)
        return ba.name

    def _ref(self, prefix="ref"):
        return f"{prefix}-{frappe.generate_hash(length=12)}"

    def _insert_draft_bank_transaction(
        self, reference_number, bank_account, company=COMPANY, amount=12.0, system_issued=False
    ):
        """Simulate a Bank Transaction left in draft by an earlier caller who
        lacked submit permission -- exactly what ``_create_bank_transaction``
        produces on that branch."""
        draft = frappe.get_doc(
            {
                "doctype": "Bank Transaction",
                "date": today(),
                "bank_account": bank_account,
                "company": company,
                "deposit": amount,
                "withdrawal": 0.0,
                "currency": "EUR",
                "reference_number": reference_number,
                "description": "pre-existing draft",
                "status": "Unreconciled",
                "unallocated_amount": amount,
                "allocated_amount": 0.0,
                # What a Mollie / e-Boekhouden writer sets, so the row carries a key (#1349).
                "custom_reference_is_system_issued": 1 if system_issued else 0,
            }
        )
        draft.insert(ignore_permissions=True)
        return draft


class TestBankTransactionCreatorFromDict(_BankTxnFixtureMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.gl_account = self._ensure_gl_account()
        self.bank_account = self._ensure_bank_account(self.gl_account)
        self.creator = BankTransactionCreator()

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    # ---------------------------------------------------- deposit / withdrawal
    def test_positive_amount_creates_deposit(self):
        ref = self._ref("dep")
        bt_name = self.creator.create_from_dict(
            {"date": "2025-06-01", "amount": 75.50, "currency": "EUR", "reference_number": ref,
             "description": "Monthly donation"},
            bank_account=self.bank_account, company=COMPANY, source_type="Donation Import",
        )
        self.assertTrue(bt_name)
        bt = frappe.get_doc("Bank Transaction", bt_name)
        self.assertEqual(flt(bt.deposit), 75.50)
        self.assertEqual(flt(bt.withdrawal), 0.0)
        self.assertEqual(getdate(bt.date), getdate("2025-06-01"))
        self.assertEqual(bt.reference_number, ref)
        self.assertEqual(bt.description, "Monthly donation")
        self.assertEqual(flt(bt.unallocated_amount), 75.50)

    def test_negative_amount_creates_withdrawal(self):
        ref = self._ref("wd")
        bt_name = self.creator.create_from_dict(
            {"date": today(), "amount": -40.00, "reference_number": ref},
            bank_account=self.bank_account, company=COMPANY, source_type="Refund Import",
        )
        self.assertTrue(bt_name)
        bt = frappe.get_doc("Bank Transaction", bt_name)
        self.assertEqual(flt(bt.deposit), 0.0)
        self.assertEqual(flt(bt.withdrawal), 40.00)
        self.assertEqual(flt(bt.unallocated_amount), 40.00)
        # Default description derived from source_type.
        self.assertEqual(bt.description, "Refund Import transaction")

    def test_party_and_bank_party_and_custom_fields_pass_through(self):
        ref = self._ref("party")
        customer = frappe.get_value("Customer", {}, "name")
        bt_name = self.creator.create_from_dict(
            {
                "date": today(),
                "amount": 12.34,
                "reference_number": ref,
                "party_type": "Customer",
                "party": customer,
                "bank_party_name": "Jane Donor",
                "bank_party_iban": "NL91ABNA0417164300",
                "bank_party_account_number": "0417164300",
                "custom_member": None,  # None must be dropped, not written
            },
            bank_account=self.bank_account, company=COMPANY,
        )
        self.assertTrue(bt_name)
        bt = frappe.get_doc("Bank Transaction", bt_name)
        self.assertEqual(bt.party_type, "Customer")
        self.assertEqual(bt.party, customer)
        self.assertEqual(bt.bank_party_name, "Jane Donor")
        self.assertEqual(bt.bank_party_iban, "NL91ABNA0417164300")
        self.assertEqual(bt.bank_party_account_number, "0417164300")

    def test_string_date_is_parsed(self):
        ref = self._ref("strdate")
        bt_name = self.creator.create_from_dict(
            {"date": "2026-01-15", "amount": 5.0, "reference_number": ref},
            bank_account=self.bank_account, company=COMPANY,
        )
        bt = frappe.get_doc("Bank Transaction", bt_name)
        self.assertEqual(getdate(bt.date), getdate("2026-01-15"))

    # ----------------------------------------------------------- guard branches
    def test_missing_date_returns_none(self):
        result = self.creator.create_from_dict(
            {"amount": 10.0, "reference_number": self._ref("nodate")},
            bank_account=self.bank_account, company=COMPANY,
        )
        self.assertIsNone(result)

    def test_missing_amount_returns_none(self):
        result = self.creator.create_from_dict(
            {"date": today(), "reference_number": self._ref("noamt")},
            bank_account=self.bank_account, company=COMPANY,
        )
        self.assertIsNone(result)

    def test_zero_amount_is_allowed_as_zero_deposit(self):
        """amount==0 is not None, so it is created (deposit=0, withdrawal=0)."""
        ref = self._ref("zero")
        bt_name = self.creator.create_from_dict(
            {"date": today(), "amount": 0, "reference_number": ref},
            bank_account=self.bank_account, company=COMPANY,
        )
        self.assertTrue(bt_name)
        bt = frappe.get_doc("Bank Transaction", bt_name)
        self.assertEqual(flt(bt.deposit), 0.0)
        self.assertEqual(flt(bt.withdrawal), 0.0)

    # ------------------------------------------------------------- idempotency
    def test_create_from_dict_idempotent(self):
        ref = self._ref("idem")
        payload = {"date": today(), "amount": 9.0, "reference_number": ref}
        first = self.creator.create_from_dict(payload, self.bank_account, COMPANY)
        second = self.creator.create_from_dict(payload, self.bank_account, COMPANY)
        self.assertEqual(first, second)
        self.assertEqual(frappe.db.count("Bank Transaction", {"reference_number": ref}), 1)

    def test_create_low_level_idempotent(self):
        ref = self._ref("low")
        first = self.creator.create(
            date=today(), bank_account=self.bank_account, company=COMPANY,
            deposit=11.0, withdrawal=0.0, currency="EUR", reference_number=ref,
            description="low-level create",
        )
        second = self.creator.create(
            date=today(), bank_account=self.bank_account, company=COMPANY,
            deposit=11.0, withdrawal=0.0, currency="EUR", reference_number=ref,
            description="low-level create",
        )
        self.assertTrue(first)
        self.assertEqual(first, second)
        self.assertEqual(frappe.db.count("Bank Transaction", {"reference_number": ref}), 1)

    # ---------------------------------------------- draft never gets resubmitted (#383)
    def test_create_from_dict_submits_existing_draft(self):
        ref = self._ref("draft-dict")
        draft = self._insert_draft_bank_transaction(ref, self.bank_account)

        payload = {"date": today(), "amount": 12.0, "reference_number": ref}
        result = self.creator.create_from_dict(payload, self.bank_account, COMPANY)

        self.assertEqual(result, draft.name)
        self.assertEqual(frappe.db.get_value("Bank Transaction", draft.name, "docstatus"), 1)
        self.assertEqual(frappe.db.count("Bank Transaction", {"reference_number": ref}), 1)

    def test_create_low_level_submits_existing_draft(self):
        ref = self._ref("draft-low")
        draft = self._insert_draft_bank_transaction(ref, self.bank_account)

        result = self.creator.create(
            date=today(), bank_account=self.bank_account, company=COMPANY,
            deposit=12.0, withdrawal=0.0, currency="EUR", reference_number=ref,
            description="low-level create",
        )

        self.assertEqual(result, draft.name)
        self.assertEqual(frappe.db.get_value("Bank Transaction", draft.name, "docstatus"), 1)
        self.assertEqual(frappe.db.count("Bank Transaction", {"reference_number": ref}), 1)

    def test_create_from_dict_ignores_draft_belonging_to_a_different_bank_account(self):
        """reference_number alone is not unique -- a draft that shares this
        reference but belongs to a DIFFERENT bank account is not this caller's
        concern: it must not be submitted, and must not be adopted as "already
        exists" either (that would hand the caller a transaction for someone
        else's bank account). The caller creates its own Bank Transaction for
        its own account instead, and the stranger's draft is left untouched."""
        other_gl_account = self._ensure_gl_account(name_suffix=" Other")
        other_bank_account = self._ensure_bank_account(other_gl_account, name_suffix=" Other")

        ref = self._ref("draft-other-account")
        draft = self._insert_draft_bank_transaction(ref, other_bank_account)

        payload = {"date": today(), "amount": 12.0, "reference_number": ref}
        result = self.creator.create_from_dict(payload, self.bank_account, COMPANY)

        self.assertNotEqual(result, draft.name, "must not adopt a different account's draft as its own")
        self.assertEqual(frappe.db.get_value("Bank Transaction", result, "bank_account"), self.bank_account)
        self.assertEqual(
            frappe.db.get_value("Bank Transaction", draft.name, "docstatus"),
            0,
            "a draft belonging to a different bank account must not be submitted",
        )
        self.assertEqual(frappe.db.count("Bank Transaction", {"reference_number": ref}), 2)

    def test_create_from_dict_finds_own_older_draft_despite_a_newer_collision(self):
        """The discriminating case: TWO non-cancelled rows share one reference --
        this caller's own draft, created FIRST (so it is not the newest row), and
        a second row for a DIFFERENT bank account created afterwards. A query
        that is merely post-filtered (not scoped in the WHERE clause) fetches the
        newest row by creation, which is the other account's -- so this caller's
        own, older draft is never found or submitted at all. Scoping the query
        itself finds it regardless of what newer rows exist for other accounts."""
        import time

        other_gl_account = self._ensure_gl_account(name_suffix=" Newer")
        other_bank_account = self._ensure_bank_account(other_gl_account, name_suffix=" Newer")

        ref = self._ref("draft-own-older")
        own_draft = self._insert_draft_bank_transaction(ref, self.bank_account, amount=12.0)
        time.sleep(1.1)  # force a distinct, later `creation` timestamp
        self._insert_draft_bank_transaction(ref, other_bank_account, amount=99.0)

        payload = {"date": today(), "amount": 12.0, "reference_number": ref}
        result = self.creator.create_from_dict(payload, self.bank_account, COMPANY)

        self.assertEqual(result, own_draft.name)
        self.assertEqual(frappe.db.get_value("Bank Transaction", own_draft.name, "docstatus"), 1)


class TestBankTransactionCreatorSettlement(_BankTxnFixtureMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.gl_account = self._ensure_gl_account()
        self.bank_account = self._ensure_bank_account(self.gl_account)
        self.creator = BankTransactionCreator()

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    def test_create_from_settlement_creates_deposit(self):
        from types import SimpleNamespace

        settlement_id = self._ref("stl")
        settlement = SimpleNamespace(id=settlement_id)
        bt_name = self.creator.create_from_settlement(
            settlement=settlement, bank_account=self.bank_account, company=COMPANY,
            settlement_amount=250.00, settlement_date=today(), currency="EUR",
            description="Mollie settlement payout",
        )
        self.assertTrue(bt_name)
        bt = frappe.get_doc("Bank Transaction", bt_name)
        self.assertEqual(flt(bt.deposit), 250.00)
        self.assertEqual(bt.reference_number, settlement_id)
        # Second identical settlement is idempotent.
        again = self.creator.create_from_settlement(
            settlement=settlement, bank_account=self.bank_account, company=COMPANY,
            settlement_amount=250.00, settlement_date=today(), currency="EUR",
            description="Mollie settlement payout",
        )
        self.assertEqual(again, bt_name)

    def test_create_from_settlement_submits_existing_draft(self):
        """A settlement draft left behind by a caller lacking submit permission
        must be resubmitted, not adopted as "already processed" forever (#383)."""
        from types import SimpleNamespace

        settlement_id = self._ref("stl-draft")
        draft = self._insert_draft_bank_transaction(settlement_id, self.bank_account, amount=250.00)

        settlement = SimpleNamespace(id=settlement_id)
        bt_name = self.creator.create_from_settlement(
            settlement=settlement, bank_account=self.bank_account, company=COMPANY,
            settlement_amount=250.00, settlement_date=today(), currency="EUR",
            description="Mollie settlement payout",
        )

        self.assertEqual(bt_name, draft.name)
        self.assertEqual(frappe.db.get_value("Bank Transaction", draft.name, "docstatus"), 1)
        self.assertEqual(frappe.db.count("Bank Transaction", {"reference_number": settlement_id}), 1)


class TestBankTransactionCreatorMolliePayment(_BankTxnFixtureMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.gl_account = self._ensure_gl_account()
        self.bank_account = self._ensure_bank_account(self.gl_account)
        self.creator = BankTransactionCreator()

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    def test_create_from_mollie_payment_submits_existing_draft(self):
        """A Mollie-payment draft left behind by a caller lacking submit
        permission must be resubmitted, not adopted as "already processed"
        forever (#383). The idempotency check runs before any Mollie-specific
        field extraction, so a bare object exposing only ``id`` reaches it --
        the same pattern used for create_from_settlement's SDK stand-in."""
        from types import SimpleNamespace

        payment_id = self._ref("tr-draft")
        draft = self._insert_draft_bank_transaction(payment_id, self.bank_account, amount=75.00)

        payment = SimpleNamespace(id=payment_id)
        bt_name = self.creator.create_from_mollie_payment(
            payment=payment, bank_account=self.bank_account, company=COMPANY,
        )

        self.assertEqual(bt_name, draft.name)
        self.assertEqual(frappe.db.get_value("Bank Transaction", draft.name, "docstatus"), 1)
        self.assertEqual(frappe.db.count("Bank Transaction", {"reference_number": payment_id}), 1)


class TestBankTransactionCreatorAlreadyProcessed(_BankTxnFixtureMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.gl_account = self._ensure_gl_account()
        self.bank_account = self._ensure_bank_account(self.gl_account)
        self.creator = BankTransactionCreator()

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    def test_not_processed_when_no_document(self):
        result = self.creator.check_already_processed(self._ref("none"))
        self.assertFalse(result["already_processed"])
        self.assertIsNone(result["bank_transaction"])
        self.assertEqual(result["details"], "Not yet processed")

    def test_submitted_bank_transaction_is_already_processed(self):
        ref = self._ref("sub")
        bt_name = self.creator.create(
            date=today(), bank_account=self.bank_account, company=COMPANY,
            deposit=10.0, withdrawal=0.0, currency="EUR", reference_number=ref,
            description="submitted bt",
        )
        self.assertTrue(bt_name)
        self.assertEqual(frappe.db.get_value("Bank Transaction", bt_name, "docstatus"), 1)

        result = self.creator.check_already_processed(ref)
        self.assertTrue(result["already_processed"])
        self.assertEqual(result["bank_transaction"], bt_name)
        self.assertEqual(result["document_type"], "Bank Transaction")
        self.assertEqual(result["docstatus"], 1)

    def test_cancelled_bank_transaction_allows_reprocessing(self):
        ref = self._ref("cancel")
        bt_name = self.creator.create(
            date=today(), bank_account=self.bank_account, company=COMPANY,
            deposit=10.0, withdrawal=0.0, currency="EUR", reference_number=ref,
            description="to cancel",
        )
        bt = frappe.get_doc("Bank Transaction", bt_name)
        bt.cancel()
        self.assertEqual(frappe.db.get_value("Bank Transaction", bt_name, "docstatus"), 2)

        result = self.creator.check_already_processed(ref)
        self.assertFalse(result["already_processed"], "Cancelled BT must allow reprocessing")

    def test_payment_entry_branch_detects_submitted_pe(self):
        ref = self._ref("pe")
        pe_name = self._make_internal_transfer_pe(ref)
        result = self.creator.check_already_processed(ref, check_payment_entry=True)
        self.assertTrue(result["already_processed"])
        self.assertEqual(result["payment_entry"], pe_name)
        self.assertEqual(result["document_type"], "Payment Entry")

    def test_internal_transfer_fixture_uses_two_distinct_accounts(self):
        """_make_internal_transfer_pe must never resolve paid_from to paid_to.

        Its `or self.gl_account` fallback produced exactly the collapse it was
        meant to guard against: _ensure_gl_account creates self.gl_account AS a
        non-group Bank account for COMPANY, so the paid_from lookup
        ({company, account_type: Bank, is_group: 0}) can return that very
        account -- and frappe.db.get_value returns the NEWEST match, which is
        normally the one setUp just created.

        Asserted as the fixture's own invariant rather than by relying on
        ERPNext to reject the document, because whether it does is a moving
        target. ERPNext added validate_internal_transfer_accounts in
        6ec30350d2 ("reject same-account internal transfers", 2026-09-08), so
        the same fixture silently built an invalid Payment Entry on every
        earlier version -- including the v16.30.0 checked out in this bench --
        and is refused on every later one. CI installs the `version-16` branch
        rather than a pinned SHA, which is why this reddened there on
        2026-09-09 with no corresponding change in this repo (#1111).
        """
        pe = frappe.get_doc("Payment Entry", self._make_internal_transfer_pe(self._ref("distinct")))
        self.assertNotEqual(
            pe.paid_from,
            pe.paid_to,
            "the Internal Transfer fixture built both legs on the same account, which is not "
            "a valid Payment Entry and is refused by any ERPNext carrying "
            "validate_internal_transfer_accounts",
        )

    def _make_internal_transfer_pe(self, reference_no):
        """A minimal submitted Payment Entry carrying reference_no, used only to
        exercise check_already_processed's Payment Entry branch."""
        paid_to = self.gl_account
        # Exclude paid_to from the lookup, and fall back to a dedicated second
        # account rather than to paid_to itself. self.gl_account IS a non-group
        # Bank account for COMPANY, so the unfiltered lookup could return it --
        # and `or self.gl_account` then produced the very collapse the fallback
        # existed to prevent. ERPNext refuses a same-account Internal Transfer
        # as of 6ec30350d2 (#1111).
        paid_from = frappe.get_value(
            "Account",
            {"company": COMPANY, "account_type": "Bank", "is_group": 0, "name": ("!=", paid_to)},
            "name",
        ) or self._ensure_gl_account(name_suffix=" Counterpart")
        pe = frappe.new_doc("Payment Entry")
        pe.payment_type = "Internal Transfer"
        pe.company = COMPANY
        pe.posting_date = today()
        pe.paid_from = paid_from
        pe.paid_to = paid_to
        pe.paid_amount = 5.0
        pe.received_amount = 5.0
        pe.reference_no = reference_no
        pe.reference_date = today()
        pe.flags.ignore_permissions = True
        pe.insert(ignore_permissions=True)
        pe.submit()
        self.track_test_record("Payment Entry", pe.name)
        return pe.name


class TestBankTransactionLinkPaymentEntry(_BankTxnFixtureMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.gl_account = self._ensure_gl_account()
        self.bank_account = self._ensure_bank_account(self.gl_account)
        self.creator = BankTransactionCreator()

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    def test_link_payment_entry_reconciles_and_is_idempotent(self):
        amount = 30.0
        ref = self._ref("link")
        # A deposit Bank Transaction against the Mollie GL account.
        bt_name = self.creator.create(
            date=today(), bank_account=self.bank_account, company=COMPANY,
            deposit=amount, withdrawal=0.0, currency="EUR", reference_number=ref,
            description="bt to link",
        )
        self.assertTrue(bt_name)
        # A submitted Payment Entry depositing into the same GL account.
        pe_name = self._make_received_pe(amount)

        ok = self.creator.link_payment_entry(bt_name, pe_name)
        self.assertTrue(ok, "Linking BT to PE should succeed")

        bt = frappe.get_doc("Bank Transaction", bt_name)
        links = [pe for pe in bt.payment_entries if pe.payment_entry == pe_name]
        self.assertTrue(links, "BT must reference the linked PE")
        self.assertEqual(links[0].payment_document, "Payment Entry")

        # Idempotent: a second link call short-circuits and stays True.
        ok2 = self.creator.link_payment_entry(bt_name, pe_name)
        self.assertTrue(ok2)
        bt.reload()
        again = [pe for pe in bt.payment_entries if pe.payment_entry == pe_name]
        self.assertEqual(len(again), 1, "PE link must not be duplicated")

    def _link_fault_fixture_4535(self):
        bt_name = self.creator.create(
            date=today(), bank_account=self.bank_account, company=COMPANY,
            deposit=30.0, withdrawal=0.0, currency="EUR", reference_number=self._ref("lockfault"),
            description="bt for the lock-fault link tests",
        )
        return bt_name, self._make_received_pe(30.0)

    def test_link_payment_entry_lets_a_lock_error_escape_unretried_4535(self):
        """1213/1205 reach the caller (#4535, #3013): no in-place retry, no False return.

        The fault fires once; an in-place retry would then succeed and return True, a swallow would return False.
        """
        for code, exc in ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError)):
            with self.subTest(code=code):
                bt_name, pe_name = self._link_fault_fixture_4535()
                with driver_fault(
                    code, frames={"perform_link"}, write_only=True, match="`tabBank Transaction"
                ) as fired:
                    with self.assertRaises(exc):
                        self.creator.link_payment_entry(bt_name, pe_name)
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")
                self.assertEqual(len(fired), 1, "fired more than once: an in-place retry re-ran the link")

    def test_link_payment_entry_still_returns_false_on_an_ordinary_error_4535(self):
        self.expectErrorLog("BT-PE Link Error")
        bt_name, pe_name = self._link_fault_fixture_4535()
        with driver_fault(1264, frames={"perform_link"}, write_only=True, match="`tabBank Transaction") as fired:
            self.assertFalse(self.creator.link_payment_entry(bt_name, pe_name))
        self.assertTrue(fired, "the control fault never fired")

    def _make_received_pe(self, amount):
        """Submitted 'Receive' Payment Entry crediting a customer into the Mollie
        GL account, matched against the deposit Bank Transaction."""
        customer = frappe.get_value("Customer", {}, "name")
        receivable = frappe.get_value(
            "Account",
            {"company": COMPANY, "account_type": "Receivable", "is_group": 0},
            "name",
        )
        pe = frappe.new_doc("Payment Entry")
        pe.payment_type = "Receive"
        pe.company = COMPANY
        pe.posting_date = today()
        pe.party_type = "Customer"
        pe.party = customer
        pe.paid_to = self.gl_account
        pe.paid_from = receivable
        pe.paid_amount = amount
        pe.received_amount = amount
        pe.reference_no = self._ref("pe-ref")
        pe.reference_date = today()
        pe.flags.ignore_permissions = True
        pe.insert(ignore_permissions=True)
        pe.submit()
        self.track_test_record("Payment Entry", pe.name)
        return pe.name
