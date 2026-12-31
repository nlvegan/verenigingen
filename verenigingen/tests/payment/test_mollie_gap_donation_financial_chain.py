"""
Integration test closing the donation-payment financial-entry coverage gap in
the unified Mollie webhook wrapper.

Target: ``verenigingen_payments/mollie/services/webhook_wrapper_service_unified.py``
        ``UnifiedWebhookWrapperService.process_payment_webhook`` ->
        ``_handle_new_payment_processing`` ->
        ``_create_donation_financial_entries`` (and the donation status /
        payment-history updates it drives).

Prior sweeps covered the routing/branch logic and STUBBED
``_create_donation_financial_entries``. This test stands up the minimal REAL
fixtures (Mollie clearing GL account + linked Bank Account on a EUR company,
Mollie Settings pointing at them, a real Donor + Donation keyed by the Mollie
payment id) and drives ONE end-to-end SUCCESS path so the financial-entry-
creation lines actually execute. It then asserts the REAL documents:

    - a submitted Journal Entry with ``cheque_no == payment_id``
      (Debit clearing / Credit donation income), linked back onto the Donation
    - a Bank Transaction (deposit) reconciled against that Journal Entry
    - the Donation's ``paid`` flag / payment-history child row updated

plus idempotency (a second identical webhook creates NO duplicate Journal
Entry / Bank Transaction).

Only the Mollie SDK/HTTP boundary is faked -- NO business logic is mocked.
There are FOUR independent fetch points along this chain; all are routed to a
single in-memory fake payment object so no live HTTP occurs:

    1. PaymentTypeRouter.fetch_payment           -> MollieClient.sdk_client
    2. UnifiedIdempotencyManager refund/chargeback checks (include_mollie_api)
    3. _fetch_payment_from_mollie                -> MollieSettings.get_mollie_client()
    4. _create_donation_financial_entries        -> mollie.api.client.Client()

Run with:
    bench --site test_site_4 run-tests --app verenigingen \\
        --module verenigingen.tests.payment.test_mollie_gap_donation_financial_chain
"""

from types import SimpleNamespace
from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.singleton_backup import committing_singleton_backup
from verenigingen.tests.support.company_sources import pinned_company_sources, write_global_default
from verenigingen.tests.support.mollie_settings import (
    pin_mollie_clearing_account,
    pin_mollie_settings_bank_account,
    pin_mollie_test_mode,
)
from verenigingen.verenigingen_payments.mollie.services.webhook_wrapper_service_unified import (
    UnifiedWebhookWrapperService,
)

# Use a EUR company. Mollie payments are EUR; the donation Journal Entry posts a
# single-currency entry (Debit clearing / Credit income) and ERPNext's Bank
# Transaction + Journal Entry validations require the account/transaction
# currency to match the company currency unless multi-currency is enabled.
# ``_Test Company`` defaults to INR on the test site, which would force a
# multi-currency JE; ``_Test Company 2`` is EUR, matching the real organization.
COMPANY = "_Test Company 2"


# ---------------------------------------------------------------------------
# Mollie SDK fake (HTTP boundary only)
# ---------------------------------------------------------------------------
class _FakeRefundsResource:
    def list(self):
        # No refunds in Mollie SSOT -> idempotency check finds nothing pending.
        return {"_embedded": {"refunds": []}}


class _FakeChargebacksResource:
    def __init__(self, chargebacks=()):
        self._chargebacks = list(chargebacks)

    def list(self):
        # Default: no chargebacks -> iterable, nothing pending.
        return list(self._chargebacks)


class _FakePayment:
    """Mirrors the attributes the production code reads off a Mollie payment
    object (object-format branch of _fetch_payment_from_mollie and the
    PaymentDataExtractor used by the Bank Transaction creator)."""

    def __init__(self, payment_id, amount_value, donation_name):
        self.id = payment_id
        self.status = "paid"
        # PaymentDataExtractor / _fetch_payment_from_mollie read amount as a
        # dict with value/currency.
        self.amount = {"value": amount_value, "currency": "EUR"}
        self.description = f"Donation payment {donation_name}"
        # metadata carries the donation reference (UNKNOWN classification ->
        # falls through to the donation processor, which resolves the donation
        # from the Donation.payment_id index, not metadata).
        self.metadata = {"donation": donation_name}
        self.created_at = "2025-04-10T09:00:00+00:00"
        self.paid_at = "2025-04-10T09:00:00+00:00"
        self.method = "ideal"
        self.subscription_id = None
        self.customer_id = None
        self.refunds = _FakeRefundsResource()
        self.chargebacks = _FakeChargebacksResource()


class _FakeSDKClient:
    """Stand-in for the Mollie SDK Client. ``.payments.get`` returns our fake
    payment regardless of id; ``set_api_key`` is a no-op."""

    def __init__(self, payment):
        self._payment = payment
        self.payments = SimpleNamespace(get=lambda pid: self._payment)

    def set_api_key(self, _key):
        return None


class TestMollieDonationFinancialChain(EnhancedTestCase):
    # Settings singles ("Verenigingen Settings", "Mollie Settings") are global
    # state, and the webhook commits mid-flow (Bank Transaction reconciliation),
    # so per-test settings writes leak across the transaction rollback. Capture
    # the true pre-suite values ONCE at the class level so the restore in
    # tearDown is immune to per-test pollution.
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._orig_company = frappe.db.get_single_value("Verenigingen Settings", "company")
        cls._orig_donation_account = frappe.db.get_single_value(
            "Verenigingen Settings", "unrestricted_donation_account"
        )

    @classmethod
    def tearDownClass(cls):
        # Restore the global Settings singles to their pre-suite values + commit.
        frappe.db.set_single_value(
            "Verenigingen Settings", "unrestricted_donation_account", cls._orig_donation_account
        )
        frappe.db.set_single_value("Verenigingen Settings", "company", cls._orig_company)
        frappe.db.commit()
        from verenigingen.verenigingen_payments.services.mollie_configuration_service import (
            MollieConfigurationService,
        )

        MollieConfigurationService.clear_cache()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self.service = UnifiedWebhookWrapperService()

        # Point Verenigingen Settings at the EUR company so the Bank Transaction
        # creator's get_default_company() and the donation JE creator both
        # resolve the same EUR company. Restored in tearDownClass.
        # Use db writes (the config/JE services read these single values
        # directly); a full save would re-validate every link on the Settings
        # single, including the donation account, against the toggled company.
        frappe.db.set_single_value("Verenigingen Settings", "company", COMPANY)

        # --- Accounting fixtures on the EUR company ---
        self.clearing_account = self._setup_mollie_clearing_account()
        self.bank_account = self._setup_mollie_bank_account(self.clearing_account)
        self.income_account = self._setup_donation_income_account()
        self._setup_mollie_settings(self.clearing_account)

        # --- Donor + Donation keyed by Mollie payment id ---
        self.payment_id = f"tr_{frappe.generate_hash(length=12)}"
        self.amount = 25.00
        self.donor = self._setup_donor()
        self.donation_name = self._setup_donation(self.donor, self.payment_id, self.amount)

        # Fake payment + SDK seam
        self.fake_payment = _FakePayment(self.payment_id, f"{self.amount:.2f}", self.donation_name)
        self.fake_sdk = _FakeSDKClient(self.fake_payment)

    # ------------------------------------------------------------------ setup
    def _setup_mollie_clearing_account(self):
        """Create/find a Bank-type GL account to act as the Mollie clearing
        account on the EUR test company (config validation requires Bank type;
        the linked Bank Account currency must match the EUR Mollie payment)."""
        name = frappe.get_value(
            "Account", {"company": COMPANY, "account_name": "Mollie Clearing Gap Test"}, "name"
        )
        if name:
            return name
        parent = frappe.get_value(
            "Account", {"company": COMPANY, "account_type": "Bank", "is_group": 1}, "name"
        ) or frappe.get_value("Account", {"company": COMPANY, "is_group": 1}, "name")
        acct = frappe.new_doc("Account")
        acct.account_name = "Mollie Clearing Gap Test"
        acct.company = COMPANY
        acct.parent_account = parent
        acct.account_type = "Bank"
        acct.account_currency = frappe.get_value("Company", COMPANY, "default_currency")
        acct.insert(ignore_permissions=True)
        return acct.name

    def _setup_mollie_bank_account(self, gl_account):
        """Create the ERPNext Bank Account linked to the clearing GL account so
        BankTransactionCreator.get_mollie_bank_account_config() resolves it."""
        existing = frappe.get_value("Bank Account", {"account": gl_account}, "name")
        if existing:
            return existing
        bank_name = frappe.get_value("Bank", {}, "name")
        if not bank_name:
            bank = frappe.new_doc("Bank")
            bank.bank_name = "Gap Test Bank"
            bank.insert(ignore_permissions=True)
            bank_name = bank.name
        ba = frappe.new_doc("Bank Account")
        ba.account_name = "Mollie Gap Test"
        ba.bank = bank_name
        ba.account = gl_account
        ba.company = COMPANY
        ba.is_company_account = 1
        ba.insert(ignore_permissions=True)
        return ba.name

    def _setup_donation_income_account(self):
        """Create/find a donation income account (company currency) and point
        Verenigingen Settings.unrestricted_donation_account at it so the JE
        creator's credit leg resolves deterministically."""
        name = frappe.get_value(
            "Account", {"company": COMPANY, "account_name": "Donation Income Gap Test"}, "name"
        )
        if not name:
            parent = frappe.get_value(
                "Account", {"company": COMPANY, "root_type": "Income", "is_group": 1}, "name"
            )
            acct = frappe.new_doc("Account")
            acct.account_name = "Donation Income Gap Test"
            acct.company = COMPANY
            acct.parent_account = parent
            acct.account_type = "Income Account"
            acct.account_currency = frappe.get_value("Company", COMPANY, "default_currency")
            acct.insert(ignore_permissions=True)
            name = acct.name
        # Set via db (the JE creator reads this single value); avoids the link
        # field's company-filtered validation on the freshly created account.
        frappe.db.set_single_value("Verenigingen Settings", "unrestricted_donation_account", name)
        return name

    def _setup_mollie_settings(self, clearing_account):
        """Configure Mollie Settings clearing/bank GL accounts and clear the
        cached MollieConfigurationService snapshot so the new values are read.

        Uses db writes (the config service reads these single values directly),
        avoiding full-document link revalidation on the Settings single."""
        # Pinned per test through addCleanup, which runs even when a teardown dies:
        # the class teardown used to be the only restore of the two account fields,
        # and a failure before it left them pointing at this module's accounts (#3899).
        pin_mollie_clearing_account(self, clearing_account)
        # settlement bank validation is skipped for payment processing
        pin_mollie_settings_bank_account(self, clearing_account)
        pin_mollie_test_mode(self, 1)
        from verenigingen.verenigingen_payments.services.mollie_configuration_service import (
            MollieConfigurationService,
        )

        MollieConfigurationService.clear_cache()

    def _setup_donor(self):
        donor = frappe.new_doc("Donor")
        donor.donor_name = f"Gap Donor {frappe.generate_hash(length=6)}"
        donor.donor_email = f"gap.{frappe.generate_hash(length=6)}@example.org"
        donor.donor_type = "Individual"
        donor.preferred_communication_method = "Email"
        donor.flags.ignore_validate = True
        donor.insert(ignore_permissions=True)
        self.track_test_record("Donor", donor.name)
        return donor.name

    def _setup_donation(self, donor_name, payment_id, amount):
        # Donation is NOT submittable; the webhook's _update_donation_status sets
        # paid=1 via a plain save(), so the fixture stays in the normal saved
        # state (no submit) matching the real pre-webhook donation record.
        donation = frappe.new_doc("Donation")
        donation.donor = donor_name
        donation.donation_date = "2025-04-10"
        donation.amount = amount
        donation.mode_of_payment = "Mollie"
        donation.status = "One-time"
        donation.company = COMPANY
        donation.payment_id = payment_id
        donation.paid = 0
        donation.flags.ignore_validate = True
        donation.insert(ignore_permissions=True)
        self.track_test_record("Donation", donation.name)
        return donation.name

    # --------------------------------------------------------------- patching
    def _run_webhook(self):
        """Invoke the real webhook chain with every Mollie HTTP fetch point
        routed to the in-memory fake. Returns the wrapper's result dict."""
        with (
            patch(
                "verenigingen.verenigingen_payments.doctype.mollie_settings.mollie_settings.MollieSettings.get_mollie_client",
                return_value=self.fake_sdk,
            ),
            patch(
                "verenigingen.verenigingen_payments.doctype.mollie_settings.mollie_settings.MollieSettings.get_api_key",
                return_value="test_dummy_key_for_tests",
            ),
            patch(
                "mollie.api.client.Client",
                return_value=self.fake_sdk,
            ),
        ):
            with self.set_user("Administrator"):
                return self.service.process_payment_webhook(self.payment_id, {"id": self.payment_id})

    # ------------------------------------------------------------------ tests
    def test_success_chain_creates_je_bank_transaction_and_updates_donation(self):
        result = self._run_webhook()

        # 1. Wrapper reports success and surfaces the created documents.
        self.assertEqual(result["status"], "success", f"Unexpected result: {result}")
        self.assertEqual(result["donation_id"], self.donation_name)
        je_name = result.get("journal_entry")
        bt_name = result.get("bank_transaction")
        self.assertTrue(je_name, f"No journal_entry in result: {result}")
        self.assertTrue(bt_name, f"No bank_transaction in result: {result}")

        # 2. REAL Journal Entry exists, submitted, keyed by payment id in cheque_no.
        je = frappe.get_doc("Journal Entry", je_name)
        self.assertEqual(je.docstatus, 1, "Journal Entry should be submitted")
        self.assertEqual(je.cheque_no, self.payment_id, "JE must carry the Mollie payment id in cheque_no")
        self.assertEqual(je.company, COMPANY)
        # Debit the clearing account, credit the income account, balanced at amount.
        debit_total = sum(float(a.debit_in_account_currency) for a in je.accounts)
        credit_total = sum(float(a.credit_in_account_currency) for a in je.accounts)
        self.assertEqual(debit_total, self.amount)
        self.assertEqual(credit_total, self.amount)
        clearing_rows = [a for a in je.accounts if a.account == self.clearing_account]
        income_rows = [a for a in je.accounts if a.account == self.income_account]
        self.assertTrue(clearing_rows, "Expected a JE line on the Mollie clearing account")
        self.assertTrue(income_rows, "Expected a JE line on the donation income account")
        self.assertEqual(float(clearing_rows[0].debit_in_account_currency), self.amount)
        self.assertEqual(float(income_rows[0].credit_in_account_currency), self.amount)

        # 3. REAL Bank Transaction exists for this payment (deposit) and is
        #    reconciled against the Journal Entry.
        bt = frappe.get_doc("Bank Transaction", bt_name)
        self.assertEqual(bt.reference_number, self.payment_id)
        self.assertEqual(float(bt.deposit), self.amount)
        self.assertEqual(bt.bank_account, self.bank_account)
        je_links = [pe for pe in bt.payment_entries if pe.payment_entry == je_name]
        self.assertTrue(je_links, "Bank Transaction should be reconciled with the donation Journal Entry")

        # 4. Donation updated: paid flag set, journal_entry linked back, and a
        #    payment-history child row recorded for this Mollie payment.
        donation = frappe.get_doc("Donation", self.donation_name)
        self.assertEqual(donation.paid, 1, "Donation should be marked paid")
        self.assertEqual(donation.journal_entry, je_name, "Donation should link back to the JE")
        history = [p for p in (donation.payments or []) if p.mollie_payment_id == self.payment_id]
        self.assertTrue(history, "Donation should have a payment-history row for the Mollie payment")
        self.assertEqual(history[0].journal_entry, je_name)
        self.assertEqual(float(history[0].amount), self.amount)
        self.assertEqual(history[0].payment_status, "Paid")

    def test_second_identical_webhook_is_idempotent(self):
        first = self._run_webhook()
        self.assertEqual(first["status"], "success", f"First call failed: {first}")
        je_name = first["journal_entry"]

        # Counts after first processing.
        je_count_1 = frappe.db.count("Journal Entry", {"cheque_no": self.payment_id, "docstatus": ["!=", 2]})
        bt_count_1 = frappe.db.count("Bank Transaction", {"reference_number": self.payment_id})
        self.assertEqual(je_count_1, 1)
        self.assertEqual(bt_count_1, 1)

        # Second identical webhook MUST NOT create duplicates.
        second = self._run_webhook()
        self.assertIn(second["status"], ("success", "skipped"), f"Second call: {second}")

        je_count_2 = frappe.db.count("Journal Entry", {"cheque_no": self.payment_id, "docstatus": ["!=", 2]})
        bt_count_2 = frappe.db.count("Bank Transaction", {"reference_number": self.payment_id})
        self.assertEqual(je_count_2, 1, "Second webhook must not create a duplicate Journal Entry")
        self.assertEqual(bt_count_2, 1, "Second webhook must not create a duplicate Bank Transaction")

        # Donation still links to the same single JE and history has no duplicate row.
        donation = frappe.get_doc("Donation", self.donation_name)
        self.assertEqual(donation.journal_entry, je_name)
        history = [p for p in (donation.payments or []) if p.mollie_payment_id == self.payment_id]
        self.assertEqual(len(history), 1, "Payment-history row must not be duplicated")

    def test_donation_journal_entry_link_is_persisted(self):
        """Regression: the Donation.journal_entry link must survive the webhook.

        The donation Journal Entry creator writes Donation.journal_entry via
        frappe.db.set_value (DB only). The very next step,
        _update_donation_status, then calls donation.save() on the in-memory
        donation object -- which, without an intervening reload(), still has
        journal_entry == None and silently writes that None back, dropping the
        JE link from the donation record. This test pins that the link is
        actually present on the reloaded Donation after processing.
        """
        result = self._run_webhook()
        self.assertEqual(result["status"], "success", f"Unexpected result: {result}")
        je_name = result["journal_entry"]
        self.assertTrue(je_name)

        # Read straight from the database (not the result dict) so we catch the
        # clobber: the JE is created but the link is wiped from the Donation.
        persisted = frappe.db.get_value("Donation", self.donation_name, "journal_entry")
        self.assertEqual(
            persisted,
            je_name,
            "Donation.journal_entry must be persisted (not clobbered by the status save)",
        )

    # ------------------------------------------------- company lookup (#3901)
    def _commit_settings_restore_3901(self):
        # The webhook commits mid-flow, so a rollback would not undo the pinned values and
        # the drain's rollback at teardown WOULD undo an uncommitted restore of the Global
        # default (measured: its row stayed deleted). Cleanups run last-in first-out: the
        # Global default is written back first, then the committing Settings restore
        # commits both.
        saved_global = frappe.defaults.get_global_default("company")
        self.enterContext(committing_singleton_backup("Verenigingen Settings"))
        self.addCleanup(write_global_default, saved_global)

    def _bank_transactions_3901(self):
        return frappe.get_all("Bank Transaction", filters={"reference_number": self.payment_id}, pluck="name")

    def test_blank_settings_company_books_the_donation_to_the_global_default_3901(self):
        """Red on develop: the Bank Transaction landed on the Global default company, the
        Journal Entry creator read Settings only, returned None, and the delivery answered
        'error' for ever with a bank line and no Journal Entry."""
        self._commit_settings_restore_3901()
        with pinned_company_sources(None, COMPANY, None):
            result = self._run_webhook()
        self.assertEqual(result["status"], "success", f"Unexpected result: {result}")
        self.assertEqual(frappe.db.get_value("Journal Entry", result["journal_entry"], "company"), COMPANY)

    def test_no_company_anywhere_books_nothing_and_answers_error_3901(self):
        self._commit_settings_restore_3901()
        self.expectErrorLog("financial_entry_error", "Mollie")
        with pinned_company_sources(None, None, None):
            result = self._run_webhook()
        self.assertEqual(result["status"], "error", f"a donation with no company answered success: {result}")
        self.assertEqual(self._bank_transactions_3901(), [])
        self.assertFalse(frappe.db.exists("Journal Entry", {"cheque_no": self.payment_id}))
        self.assertEqual(frappe.db.get_value("Donation", self.donation_name, "paid"), 0)

    def test_a_refused_journal_entry_company_answers_error_keeps_the_bank_line_and_a_retry_completes_3901(self):
        """Fault injected at ``resolve_donation_company`` (the creator's company lookup), AFTER
        the Bank Transaction was created: the shape a raise from it takes in the webhook.
        The wrapper answers 'error' (Mollie re-delivers); the redelivery finds the same Bank
        Transaction and books the one missing Journal Entry."""
        self._commit_settings_restore_3901()
        self.expectErrorLog("financial_entry_error", "Mollie")
        with patch(
            "verenigingen.verenigingen_payments.services.donation_journal_entry_creator.resolve_donation_company",
            side_effect=frappe.ValidationError("No company configured"),
        ):
            first = self._run_webhook()
        self.assertEqual(first["status"], "error", f"a refused booking answered success: {first}")
        bank_lines = self._bank_transactions_3901()
        self.assertEqual(len(bank_lines), 1)
        self.assertFalse(frappe.db.exists("Journal Entry", {"cheque_no": self.payment_id}))

        second = self._run_webhook()
        self.assertEqual(second["status"], "success", f"Unexpected result: {second}")
        self.assertEqual(self._bank_transactions_3901(), bank_lines)
        self.assertEqual(frappe.db.count("Journal Entry", {"cheque_no": self.payment_id}), 1)


class TestMollieDonationChargebackBooking638(TestMollieDonationFinancialChain):
    """#638: a chargeback announced on a donation's payment webhook must be BOOKED.

    Inherits the real fixtures (company, clearing/bank/income accounts, Donor, Donation).
    Only the Mollie HTTP/SDK boundary is faked (``_FakePayment``); the chargeback is a
    Mollie-shaped dict served by ``payment.chargebacks.list()``.

    The inherited tests are re-run under this class on purpose: they are the control
    that the forward path still books exactly as before.
    """

    CHARGEBACK_AMOUNT = 10.00

    def _announce_chargeback(
        self, chargeback_id=None, amount=None, created_at="2025-04-20T09:00:00+00:00", reversed_at=None
    ):
        chargeback_id = chargeback_id or f"chb_{frappe.generate_hash(length=10)}"
        amount = self.CHARGEBACK_AMOUNT if amount is None else amount
        self.fake_payment.chargebacks = _FakeChargebacksResource(
            [
                {
                    "id": chargeback_id,
                    "amount": {"value": f"{amount:.2f}", "currency": "EUR"},
                    "reason": {"code": "AC01", "description": "Account closed"},
                    "createdAt": created_at,
                    "reversedAt": reversed_at,
                }
            ]
        )
        self.fake_payment.amount_charged_back = {"value": f"{amount:.2f}", "currency": "EUR"}
        return chargeback_id

    def _forward_booked(self):
        first = self._run_webhook()
        self.assertEqual(first["status"], "success", f"forward booking failed: {first}")
        return first["journal_entry"]

    def _reversal_jes(self, chargeback_id):
        key = f"{self.payment_id}_chargeback_{chargeback_id}"
        return frappe.get_all("Journal Entry", filters={"cheque_no": key, "docstatus": ["!=", 2]}, pluck="name")

    def _gl(self, voucher_no):
        return frappe.get_all(
            "GL Entry",
            filters={"voucher_no": voucher_no, "is_cancelled": 0},
            fields=["account", "debit", "credit"],
        )

    def test_a_chargeback_is_booked_as_a_reversing_entry_and_recorded_on_the_donation(self):
        forward_je = self._forward_booked()
        chargeback_id = self._announce_chargeback()

        result = self._run_webhook()

        self.assertEqual(result["status"], "success", f"unexpected: {result}")
        reversals = self._reversal_jes(chargeback_id)
        self.assertEqual(len(reversals), 1, f"expected one reversing Journal Entry, got {reversals}")
        gl = self._gl(reversals[0])
        income = [g for g in gl if g.account == self.income_account]
        clearing = [g for g in gl if g.account == self.clearing_account]
        self.assertEqual(sum(g.debit for g in income), self.CHARGEBACK_AMOUNT, gl)
        self.assertEqual(sum(g.credit for g in clearing), self.CHARGEBACK_AMOUNT, gl)
        # The original is reversed, not cancelled.
        self.assertEqual(frappe.db.get_value("Journal Entry", forward_je, "docstatus"), 1)
        rows = [
            p
            for p in frappe.get_doc("Donation", self.donation_name).payments
            if p.payment_status == "Chargeback"
        ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].mollie_payment_id, chargeback_id)
        self.assertEqual(rows[0].journal_entry, reversals[0])
        self.assertEqual(float(rows[0].amount), -self.CHARGEBACK_AMOUNT)

    def test_a_redelivered_chargeback_books_nothing_new(self):
        self._forward_booked()
        chargeback_id = self._announce_chargeback()
        self.assertEqual(self._run_webhook()["status"], "success")
        before_bt = frappe.db.count("Bank Transaction", {"reference_number": ["like", f"%{chargeback_id}%"]})

        again = self._run_webhook()

        self.assertEqual(again["status"], "success", f"redelivery: {again}")
        self.assertEqual(len(self._reversal_jes(chargeback_id)), 1)
        self.assertEqual(
            frappe.db.count("Bank Transaction", {"reference_number": ["like", f"%{chargeback_id}%"]}),
            before_bt,
        )
        rows = [
            p for p in frappe.get_doc("Donation", self.donation_name).payments if p.payment_status == "Chargeback"
        ]
        self.assertEqual(len(rows), 1)

    def test_a_refused_refund_company_leaves_no_bank_line_and_a_redelivery_books_it_3901(self):
        """The refund Journal Entry's company lookup is refused. The refusal must come BEFORE the
        Bank Transaction is written: a raise after it strands a withdrawal with no entry (the
        reversal path has no compensating withdraw for a raise, only for a None return).
        Answer is 'error', so Mollie redelivers, and the redelivery books both halves."""
        self._commit_settings_restore_3901()
        self._forward_booked()
        chargeback_id = self._announce_chargeback()
        reference = f"{self.payment_id}_chargeback_{chargeback_id}"
        self.expectErrorLog("Mollie", "financial_entry_error")
        refusal = frappe.ValidationError("No company configured")
        with patch(
            "verenigingen.verenigingen_payments.services.journal_entry_booking_support.resolve_donation_company",
            side_effect=refusal,
        ), patch(
            "verenigingen.verenigingen_payments.services.donation_refund_journal_entry_creator.resolve_donation_company",
            side_effect=refusal,
        ):
            first = self._run_webhook()
        self.assertEqual(first["status"], "error", f"a refused reversal answered success: {first}")
        self.assertEqual(
            frappe.get_all("Bank Transaction", filters={"reference_number": reference}, pluck="name"),
            [],
            "the refusal came after the Bank Transaction was written",
        )
        self.assertEqual(self._reversal_jes(chargeback_id), [])

        second = self._run_webhook()
        self.assertEqual(second["status"], "success", f"redelivery failed: {second}")
        self.assertEqual(len(self._reversal_jes(chargeback_id)), 1)

    def test_a_chargeback_that_cannot_be_booked_answers_an_error_so_mollie_retries(self):
        """Fault: the company's books are frozen AFTER the forward booking, so the reversal
        Journal Entry is refused by ERPNext. The forward booking is already done and
        idempotent, so the reversal is the only thing that can fail."""
        self._forward_booked()
        chargeback_id = self._announce_chargeback()
        self.expectErrorLog("Mollie Reversal Booking Failed", "Secure Operation Failed", "Mollie Journal Entry", "financial_entry_error")
        frappe.db.set_value("Company", COMPANY, "accounts_frozen_till_date", frappe.utils.today())
        try:
            result = self._run_webhook()
        finally:
            frappe.db.set_value("Company", COMPANY, "accounts_frozen_till_date", None)

        self.assertEqual(result["status"], "error", f"a failed booking answered success: {result}")
        self.assertEqual(self._reversal_jes(chargeback_id), [])
        self.assertEqual(result["chargeback_failures"][0]["status"], "error")

    def test_a_refund_and_a_chargeback_on_one_payment_both_book(self):
        """Control: the chargeback path must not displace the refund path."""
        self._forward_booked()
        refund_id = f"re_{frappe.generate_hash(length=10)}"
        self.fake_payment.refunds = SimpleNamespace(
            list=lambda: {
                "_embedded": {
                    "refunds": [
                        {
                            "id": refund_id,
                            "status": "refunded",
                            "amount": {"value": "5.00", "currency": "EUR"},
                            "createdAt": "2025-04-18T09:00:00+00:00",
                        }
                    ]
                }
            }
        )
        chargeback_id = self._announce_chargeback()

        result = self._run_webhook()

        self.assertEqual(result["status"], "success", f"unexpected: {result}")
        self.assertEqual(len(self._reversal_jes(chargeback_id)), 1)
        refund_jes = frappe.get_all(
            "Journal Entry",
            filters={"cheque_no": f"{self.payment_id}_refund_{refund_id}", "docstatus": ["!=", 2]},
        )
        self.assertEqual(len(refund_jes), 1)

    def test_the_fully_processed_branch_books_a_pending_chargeback_too(self):
        """``_handle_fully_processed_payment`` carried the ``# TODO`` this issue replaces. It is
        unreachable for donations today (#344: ``is_fully_processed()`` is never true), so it is
        driven directly with the REAL state the idempotency manager computes."""
        self._forward_booked()
        chargeback_id = self._announce_chargeback()
        with (
            patch(
                "verenigingen.verenigingen_payments.doctype.mollie_settings.mollie_settings.MollieSettings.get_mollie_client",
                return_value=self.fake_sdk,
            ),
            patch(
                "verenigingen.verenigingen_payments.doctype.mollie_settings.mollie_settings.MollieSettings.get_api_key",
                return_value="test_dummy_key_for_tests",
            ),
            self.set_user("Administrator"),
        ):
            state = self.service.idempotency_manager.check_payment_processing_state(
                self.payment_id, include_mollie_api=True
            )
            self.assertEqual([c["chargeback_id"] for c in state.pending_chargebacks], [chargeback_id])
            result = self.service._handle_fully_processed_payment(self.payment_id, state, 0.0)

        self.assertEqual(result["status"], "success", f"unexpected: {result}")
        self.assertEqual(len(self._reversal_jes(chargeback_id)), 1)

    # ---- a chargeback Mollie reports as REVERSED (#638 ruling) ---------------------------

    REVERSED_AT = "2025-05-02T09:00:00+00:00"

    def _donation_chargeback_rows(self):
        return [
            p
            for p in frappe.get_doc("Donation", self.donation_name).payments
            if p.payment_status == "Chargeback"
        ]

    def _donation_rows_with_status(self, status):
        return [p for p in frappe.get_doc("Donation", self.donation_name).payments if p.payment_status == status]

    def _income_balance(self):
        return sum(
            g.credit - g.debit
            for g in frappe.get_all(
                "GL Entry",
                filters={"account": self.income_account, "is_cancelled": 0},
                fields=["credit", "debit"],
            )
        )

    def test_a_chargeback_reversed_at_first_sight_books_nothing(self):
        self._forward_booked()
        income_before = self._income_balance()
        chargeback_id = self._announce_chargeback(reversed_at=self.REVERSED_AT)

        result = self._run_webhook()

        self.assertEqual(result["status"], "success", f"unexpected: {result}")
        self.assertEqual(self._reversal_jes(chargeback_id), [])
        self.assertEqual(self._donation_chargeback_rows(), [], "something was recorded as booked")
        self.assertEqual(self._income_balance(), income_before)

    def test_a_booked_chargeback_that_is_later_reversed_is_countered_once(self):
        forward_je = self._forward_booked()
        chargeback_id = self._announce_chargeback()
        self.assertEqual(self._run_webhook()["status"], "success")
        booked = self._reversal_jes(chargeback_id)
        self.assertEqual(len(booked), 1)
        income_after_chargeback = self._income_balance()

        self._announce_chargeback(chargeback_id=chargeback_id, reversed_at=self.REVERSED_AT)
        result = self._run_webhook()

        self.assertEqual(result["status"], "success", f"unexpected: {result}")
        counters = frappe.get_all(
            "Journal Entry",
            filters={"cheque_no": f"{self.payment_id}_chargeback_{chargeback_id}_reversed", "docstatus": 1},
            pluck="name",
        )
        self.assertEqual(len(counters), 1, f"expected one counter-entry, got {counters}")
        gl = self._gl(counters[0])
        self.assertEqual(sum(g.credit for g in gl if g.account == self.income_account), self.CHARGEBACK_AMOUNT, gl)
        self.assertEqual(sum(g.debit for g in gl if g.account == self.clearing_account), self.CHARGEBACK_AMOUNT, gl)
        self.assertEqual(self._income_balance(), income_after_chargeback + self.CHARGEBACK_AMOUNT)
        # Both the forward entry and the chargeback entry stay submitted: countered, not cancelled.
        self.assertEqual(frappe.db.get_value("Journal Entry", forward_je, "docstatus"), 1)
        self.assertEqual(frappe.db.get_value("Journal Entry", booked[0], "docstatus"), 1)
        # #638 ruling: the counter row has its OWN status (not a second "Chargeback" row), positive.
        chargeback_rows = self._donation_chargeback_rows()
        reversed_rows = self._donation_rows_with_status("Chargeback Reversed")
        self.assertEqual([(r.journal_entry, float(r.amount)) for r in chargeback_rows], [(booked[0], -self.CHARGEBACK_AMOUNT)])
        self.assertEqual([(r.journal_entry, float(r.amount)) for r in reversed_rows], [(counters[0], self.CHARGEBACK_AMOUNT)])
        self.assertEqual(reversed_rows[0].mollie_payment_id, f"{chargeback_id}_reversed")

        again = self._run_webhook()

        self.assertEqual(again["status"], "success", f"redelivery: {again}")
        self.assertEqual(
            frappe.db.count(
                "Journal Entry", {"cheque_no": f"{self.payment_id}_chargeback_{chargeback_id}_reversed"}
            ),
            1,
            "the redelivery booked a second counter-entry",
        )
        self.assertEqual(len(self._donation_chargeback_rows()), 1)
        self.assertEqual(len(self._donation_rows_with_status("Chargeback Reversed")), 1)
        self.assertEqual(self._income_balance(), income_after_chargeback + self.CHARGEBACK_AMOUNT)

    def test_a_counter_entry_that_cannot_post_leaves_nothing_and_is_booked_by_a_redelivery_5022(self):
        """A disabled account refuses the ledger rows, after the submit has set docstatus 1.

        The entry that stayed behind claimed the key, so the redelivery answered success with nothing in the ledger.
        """
        self.expectErrorLog("Mollie Reversed Chargeback Counter-Entry Failed")
        self._forward_booked()
        chargeback_id = self._announce_chargeback()
        self.assertEqual(self._run_webhook()["status"], "success")
        income_after_chargeback = self._income_balance()
        self._announce_chargeback(chargeback_id=chargeback_id, reversed_at=self.REVERSED_AT)
        counter_key = {"cheque_no": f"{self.payment_id}_chargeback_{chargeback_id}_reversed"}

        def set_disabled(disabled):
            frappe.db.set_value("Account", self.income_account, "disabled", disabled)
            frappe.clear_document_cache("Account", self.income_account)

        self.addCleanup(set_disabled, 0)
        set_disabled(1)
        for delivery in ("first", "again"):
            with self.subTest(delivery=delivery):
                # "error" is answered with HTTP 500 by the endpoint, so Mollie delivers again
                self.assertEqual(self._run_webhook()["status"], "error")
                self.assertEqual(frappe.get_all("Journal Entry", counter_key), [])
                self.assertEqual(self._donation_rows_with_status("Chargeback Reversed"), [])

        set_disabled(0)
        self.assertEqual(self._run_webhook()["status"], "success")
        self.assertEqual(frappe.get_all("Journal Entry", counter_key, pluck="docstatus"), [1])
        self.assertEqual(self._income_balance(), income_after_chargeback + self.CHARGEBACK_AMOUNT)

    def test_a_won_dispute_nets_back_to_the_original_donation_amount(self):
        """Reader-level: summing the Donation's own payment rows (Paid + Chargeback + Chargeback Reversed).

        No production code sums Donation Payment amounts (swept, #638 round 3), so this is the reader
        contract for anything that ever does: the signed rows of a won dispute net to the original.
        The control is the lost dispute: with the counter row absent the same sum is short by the
        chargeback. The rows are also grouped BY STATUS, as a status-filtering reader would.
        """
        self._forward_booked()
        chargeback_id = self._announce_chargeback()
        self.assertEqual(self._run_webhook()["status"], "success")
        lost = frappe.get_doc("Donation", self.donation_name).payments
        original = [p for p in lost if p.payment_status == "Paid"]
        self.assertEqual(len(original), 1, "the fixture must carry the original Paid row")
        self.assertEqual(
            sum(float(p.amount) for p in lost),
            float(original[0].amount) - self.CHARGEBACK_AMOUNT,
            "a lost dispute leaves the donation short by the chargeback",
        )

        from verenigingen.verenigingen_payments.mollie.utils.reversal_idempotency import total_reversed

        self.assertEqual(total_reversed(self.payment_id), self.CHARGEBACK_AMOUNT)  # control: lost dispute

        self._announce_chargeback(chargeback_id=chargeback_id, reversed_at=self.REVERSED_AT)
        self.assertEqual(self._run_webhook()["status"], "success")
        # The booked-reversal total (what over-reversal guards read) gives the counter back.
        self.assertEqual(total_reversed(self.payment_id), 0.0)

        won = frappe.get_doc("Donation", self.donation_name).payments
        by_status = {}
        for p in won:
            by_status[p.payment_status] = by_status.get(p.payment_status, 0.0) + float(p.amount)
        self.assertEqual(
            by_status,
            {
                "Paid": float(original[0].amount),
                "Chargeback": -self.CHARGEBACK_AMOUNT,
                "Chargeback Reversed": self.CHARGEBACK_AMOUNT,
            },
        )
        self.assertEqual(sum(by_status.values()), float(original[0].amount))

    # ---- #3419: a reversal that takes the reversed total above the payment BOOKS and is FLAGGED ----
    # Maintainer ruling (2026-11-28): Mollie documents that ``amountRefunded`` may exceed the payment,
    # so the reversal is booked as reported and an Error Log "Mollie Reversal Over Payment" flags it.
    # Fault injection: an over-payment reversal is INJECTED through the fake SDK; downstream is real.

    OVER_TITLE_3419 = "Mollie Reversal Over Payment"

    def _announce_refunds_3419(self, *amounts):
        ids = [f"re_{frappe.generate_hash(length=10)}" for _ in amounts]
        self.fake_payment.refunds = SimpleNamespace(
            list=lambda: {
                "_embedded": {
                    "refunds": [
                        {
                            "id": refund_id,
                            "status": "refunded",
                            "amount": {"value": f"{amount:.2f}", "currency": "EUR"},
                            "createdAt": "2025-04-22T09:00:00+00:00",
                        }
                        for refund_id, amount in zip(ids, amounts)
                    ]
                }
            }
        )
        return ids

    def _refund_jes_3419(self, refund_id):
        return frappe.get_all(
            "Journal Entry",
            filters={"cheque_no": f"{self.payment_id}_refund_{refund_id}", "docstatus": ["!=", 2]},
            pluck="name",
        )

    def _over_logs_3419(self):
        """Error Log rows flagging THIS payment (Error Log is MyISAM, so count rows, not a delta)."""
        return frappe.get_all(
            "Error Log",
            filters={"method": self.OVER_TITLE_3419, "error": ["like", f"%{self.payment_id}%"]},
            pluck="error",
        )

    def test_a_chargeback_over_the_payment_books_and_is_flagged_via_process_reversal_webhook(self):
        """S1: the CHARGEBACK route (``process_reversal_webhook``) has its own check; a refund first
        (booked by the sweep route), then a chargeback that crosses the cap."""
        self._forward_booked()
        (refund_id,) = self._announce_refunds_3419(self.amount - 5)
        self.assertEqual(self._run_webhook()["status"], "success")
        self.assertEqual(self._over_logs_3419(), [], "control: 20 of 25 is not over")
        chargeback_id = self._announce_chargeback(amount=10.00)  # 20 + 10 > 25
        self.expectErrorLog(self.OVER_TITLE_3419)

        result = self._run_webhook()

        self.assertEqual(result["status"], "success", f"an over-reversal must book, not error: {result}")
        self.assertEqual(len(self._reversal_jes(chargeback_id)), 1, "the chargeback was not booked")
        self.assertEqual(len(self._refund_jes_3419(refund_id)), 1)
        logs = self._over_logs_3419()
        self.assertEqual(len(logs), 1, logs)
        # payment, forward amount, already reversed, this amount
        for expected in (self.payment_id, "25.0", "20.0", "10.0"):
            self.assertIn(expected, logs[0])
        self.assertEqual(
            frappe.get_all(
                "Error Log",
                filters={"method": self.OVER_TITLE_3419, "error": ["like", f"%{self.payment_id}%"]},
                fields=["reference_doctype", "reference_name"],
            ),
            [{"reference_doctype": "Donation", "reference_name": self.donation_name}],
        )

    def test_a_refund_over_the_payment_books_and_is_flagged_via_the_sweep_route(self):
        self._forward_booked()
        self._announce_chargeback(amount=self.amount - 5)
        self.assertEqual(self._run_webhook()["status"], "success")
        (refund_id,) = self._announce_refunds_3419(10.00)  # 20 + 10 > 25
        self.expectErrorLog(self.OVER_TITLE_3419)

        result = self._run_webhook()

        self.assertEqual(result["status"], "success", f"an over-reversal must book, not error: {result}")
        self.assertEqual(len(self._refund_jes_3419(refund_id)), 1, "the refund was not booked")
        self.assertEqual(len(self._over_logs_3419()), 1)
        self.assertEqual(len(self._donation_rows_with_status("Refunded")), 1)

    def test_a_redelivered_over_reversal_books_nothing_and_flags_nothing_more(self):
        """Redelivery is answered ('already processed') before the check, so no second Error Log."""
        self._forward_booked()
        self._announce_chargeback(amount=self.amount - 5)
        self.assertEqual(self._run_webhook()["status"], "success")
        (refund_id,) = self._announce_refunds_3419(10.00)
        self.expectErrorLog(self.OVER_TITLE_3419)
        self.assertEqual(self._run_webhook()["status"], "success")
        self.assertEqual(len(self._over_logs_3419()), 1, "control: the first delivery flagged once")

        again = self._run_webhook()

        self.assertEqual(again["status"], "success", again)
        self.assertEqual(len(self._refund_jes_3419(refund_id)), 1)
        self.assertEqual(len(self._over_logs_3419()), 1, "the redelivery flagged a second time")

    def test_reversals_summing_exactly_to_the_payment_book_without_a_flag(self):
        """Control, real rows: a chargeback plus two refunds summing EXACTLY to the 25 payment (the
        boundary is inclusive), across both routes. Nothing is flagged."""
        self._forward_booked()
        chargeback_id = self._announce_chargeback(amount=10.00)
        refund_a, refund_b = self._announce_refunds_3419(10.00, 5.00)

        result = self._run_webhook()

        self.assertEqual(result["status"], "success", f"unexpected: {result}")
        self.assertEqual(len(self._reversal_jes(chargeback_id)), 1)
        self.assertEqual(len(self._refund_jes_3419(refund_a)), 1)
        self.assertEqual(len(self._refund_jes_3419(refund_b)), 1)
        from verenigingen.verenigingen_payments.mollie.utils.reversal_idempotency import total_reversed

        self.assertEqual(total_reversed(self.payment_id), self.amount, "control: the fixture really sums to the cap")
        self.assertEqual(self._over_logs_3419(), [])

    def test_a_counter_entry_whose_chargeback_was_cancelled_does_not_lower_the_total(self):
        """Defends a state ERPNext itself refuses: cancelling the original chargeback entry while its
        counter is live raises LinkExistsError. It is only reachable through ``ignore_links`` (used
        here) or a raw write, so this is hardening of the total, not a reachable operator flow.

        Without it the orphaned counter subtracts and the total goes negative (-10), letting a later
        reversal exceed the payment unnoticed."""
        from verenigingen.verenigingen_payments.mollie.utils.reversal_idempotency import total_reversed

        self._forward_booked()
        chargeback_id = self._announce_chargeback(amount=10.00)
        self.assertEqual(self._run_webhook()["status"], "success")
        self._announce_chargeback(chargeback_id=chargeback_id, amount=10.00, reversed_at=self.REVERSED_AT)
        self.assertEqual(self._run_webhook()["status"], "success")
        self.assertEqual(total_reversed(self.payment_id), 0.0, "control: a live pair nets to zero")
        original = frappe.get_doc("Journal Entry", self._reversal_jes(chargeback_id)[0])
        original.flags.ignore_links = True
        with self.set_user("Administrator"):
            original.cancel()

        self.assertEqual(total_reversed(self.payment_id), 0.0, "the orphaned counter went negative")

        (refund_id,) = self._announce_refunds_3419(30.00)  # above the 25 payment; unflagged only if total is -10
        self.expectErrorLog(self.OVER_TITLE_3419)
        result = self._run_webhook()
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(len(self._refund_jes_3419(refund_id)), 1)
        self.assertEqual(len(self._over_logs_3419()), 1, "30 on a 25 payment was not flagged")

    def test_a_failed_booking_flags_nothing_over_the_payment(self):
        """The flag is written ONLY after a booking succeeded. Fault: the books are frozen AFTER the
        forward booking and a refund of 20 (booked), so the over-cap chargeback of 10 is refused by
        ERPNext. No retry step (a retry fails for a pre-existing reason, #2626)."""
        self._forward_booked()
        self._announce_refunds_3419(self.amount - 5)
        self.assertEqual(self._run_webhook()["status"], "success")
        chargeback_id = self._announce_chargeback(amount=10.00)  # 20 + 10 > 25
        self.expectErrorLog(
            "Mollie Reversal Booking Failed", "Secure Operation Failed", "Mollie Journal Entry", "financial_entry_error"
        )
        frappe.db.set_value("Company", COMPANY, "accounts_frozen_till_date", frappe.utils.today())
        try:
            result = self._run_webhook()
        finally:
            frappe.db.set_value("Company", COMPANY, "accounts_frozen_till_date", None)

        self.assertEqual(result["status"], "error", result)
        self.assertEqual(self._reversal_jes(chargeback_id), [])
        self.assertEqual(self._over_logs_3419(), [], "an over-payment flag was written for a booking that failed")

    def test_a_failing_over_reversal_flag_does_not_strand_the_donation_history_row(self):
        """Fault injected: ``frappe.log_error`` raises for the over-payment title ONLY. The booked
        chargeback's Donation history row must exist regardless: redelivery is answered 'already
        processed' and would never repair a missing row."""
        self._forward_booked()
        self._announce_refunds_3419(self.amount - 5)
        self.assertEqual(self._run_webhook()["status"], "success")
        chargeback_id = self._announce_chargeback(amount=10.00)  # 20 + 10 > 25
        real_log_error = frappe.log_error

        def log_error_raising_for_over_title(*args, **kwargs):
            if kwargs.get("title", args[0] if args else None) == self.OVER_TITLE_3419:
                raise RuntimeError("log_error is down")
            return real_log_error(*args, **kwargs)

        with patch.object(frappe, "log_error", side_effect=log_error_raising_for_over_title):
            try:
                self._run_webhook()
            except RuntimeError:
                pass

        self.assertEqual(len(self._reversal_jes(chargeback_id)), 1, "control: the chargeback was booked")
        rows = [
            p
            for p in frappe.get_doc("Donation", self.donation_name).payments
            if p.payment_status == "Chargeback" and p.mollie_payment_id == chargeback_id
        ]
        self.assertEqual(len(rows), 1, "the booked chargeback has no Donation history row")
