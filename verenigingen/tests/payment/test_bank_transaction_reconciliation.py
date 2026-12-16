"""
Real-integration tests for
verenigingen/verenigingen_payments/utils/bank_transaction_reconciliation.py
(previously ~0% coverage).

This module reconciles imported Bank Transactions against SEPA Direct Debit
batches / member invoices and against Mollie bulk settlement payouts. Tests
build REAL Member / Customer / SEPA Mandate / Membership / Sales Invoice /
Direct Debit Batch / Bank Transaction / Payment Entry documents via
SEPATestDataFactory and assert real matching/reconciliation outcomes and DB
side effects. Nothing about the business logic is mocked.

Tests run as Administrator (System Manager), satisfying the @standard_api /
@require_sepa_permission gates AND the MollieConfigurationService role check.

Scope notes / not-covered:

  * match_mollie_settlement / process_mollie_settlement / _create_mollie_payment_entry
    / _create_mollie_fee_entry require a configured Mollie bank-account GL plus a
    live Mollie SettlementsClient (real outbound HTTP to api.mollie.com). The
    early-return branches (no Mollie bank account configured -> ValidationError
    -> None; non-Mollie account; non-Mollie keyword) ARE covered. The
    settlement-fetch / payment-entry-creation branches are NOT exercised because
    they hit an external API boundary that may not be mocked under the
    test-quality-enforcer rules; covering them meaningfully would require a live
    Mollie organization token.

PRODUCT BUGS exposed (xfailed / documented below and in the orchestrator report):

  * parse_pain002_file (line ~1097) is an unimplemented stub returning None.
    process_sepa_return_file(file_type="pain.002") therefore iterates over None
    -> TypeError. See TestProcessSepaReturnFile.test_pain002_stub_crashes.

  * create_reconciliation (line ~488) treats match["type"] == "batch" identically
    to "invoice" and calls create_payment_entry_from_transaction(bank_trans,
    match["reference"], ...) with the *batch name* as the invoice name. The
    payment-entry service then does frappe.db.exists("Sales Invoice", <batch>) ->
    False -> ValidationError -> caught -> transaction marked Unreconciled. A
    highest-confidence (1.0) batch-reference match can therefore NEVER reconcile.
    See TestMatchTransactionAndReconcile.test_batch_type_reconciliation_bug.

  * match_by_description (line ~302) MEMBERSHIP branch queries
    frappe.db.get_value("Sales Invoice", {"membership": <ref>, ...}) but Sales
    Invoice has NO "membership" field -> OperationalError (1054 Unknown column)
    whenever a MEMBERSHIP-pattern description references an existing Membership.
    See TestMatchByDescription.test_membership_pattern_crashes.

  * _is_mollie_payment_processed / _create_mollie_payment_entry read/write
    Payment Entry.custom_mollie_payment_id, but no Frappe field (DocField or
    Custom Field) is wired to that name (only a stale orphan DB column exists).
    Doc writes to it are silently dropped, so the DB-based duplicate guard can
    never find a previously-processed payment. See
    TestMolliePaymentTracking.test_db_dedup_field_not_wired.
"""

import unittest
from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.utils import add_days, flt, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.mollie_account_fixtures import provisioned_mollie_settings
from verenigingen.tests.fixtures.sepa_test_factory import SEPATestDataFactory
from verenigingen.tests.support.sepa_test_company import (
    get_eur_bank_account,
    get_eur_test_company,
)
from verenigingen.verenigingen_payments.utils import bank_transaction_reconciliation as btr
from verenigingen.verenigingen_payments.utils.bank_transaction_reconciliation import (
    PaymentReconciliationManager,
)
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id


class BTRBase(EnhancedTestCase):
    """Shared helpers for building real reconciliation fixtures."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Provision shared infra ONCE before any per-test transaction opens.
        cls._company = get_eur_test_company()
        # One Bank Account, owned by name, shared by every payment/SEPA suite.
        # The per-suite copy this replaced resolved its GL account by recency
        # and committed the winner into `Company.default_bank_account`, which
        # five production readers consult (#581).
        cls._eur_bank_account = get_eur_bank_account(cls._company)
        cls._ensure_modes_of_payment()
        frappe.db.commit()

    def setUp(self):
        super().setUp()
        self.sepa = SEPATestDataFactory(
            seed=frappe.generate_hash(length=4).__hash__() & 0xFFFF, use_faker=True
        )
        self.company = self._company
        # One shared manager per test; instantiating it validates Bank Transaction
        # fields and Mollie config (logs, never throws on missing Mollie accounts).
        self.mgr = PaymentReconciliationManager()

    def _run_pool(self):
        """Run the reconcile pool over today's rows on the shared EUR bank account."""
        return self.mgr.reconcile_bank_transactions(
            bank_account=self._eur_bank_account, from_date=today(), to_date=today()
        )

    # ---- infra -------------------------------------------------------------

    @classmethod
    def _ensure_modes_of_payment(cls):
        for mop in ("SEPA Direct Debit", "Mollie"):
            if not frappe.db.exists("Mode of Payment", mop):
                doc = frappe.new_doc("Mode of Payment")
                doc.mode_of_payment = mop
                doc.type = "Bank"
                doc.insert(ignore_permissions=True)

    # ---- builders ----------------------------------------------------------

    def _make_member_with_invoice(self, first_name="BTR", grand_total=25.0, submit=True, **si_kwargs):
        f = self.sepa
        member = f.create_test_member(first_name=first_name)
        customer = member.customer
        if not customer:
            customer = f.create_test_customer(customer_name=f"Cust {member.full_name}").name
            member.db_set("customer", customer)
        frappe.db.set_value("Customer", customer, "member", member.name)
        mandate = f.create_test_sepa_mandate(member=member.name)
        membership = f.create_test_membership(member=member.name)
        invoice = f.create_test_sales_invoice(
            customer=customer,
            member=member.name,
            membership=membership.name,
            grand_total=grand_total,
            submit=submit,
            **si_kwargs,
        )
        return {
            "member": member,
            "customer": customer,
            "mandate": mandate,
            "membership": membership,
            "invoice": invoice,
        }

    def _make_batch(
        self,
        items,
        batch_date=None,
        status="Submitted",
        submit=True,
        row_status="Successful",
        sepa_file_generated=True,
    ):
        """Build a Direct Debit Batch from already-built member/invoice dicts.

        Real batch.submit() triggers generate_sepa_xml (needs org SEPA settings),
        so we mark the batch submitted directly in the DB (docstatus=1 + status).

        ``row_status`` sets the per-invoice child-row status. Reconciliation only
        books rows that were actually collected ("Successful"/"Processed"), so the
        default is "Successful"; pass a list to set per-row statuses.

        ``sepa_file_generated`` defaults True (only applied when ``submit=True``):
        a submitted batch normally already generated its SEPA file, matching the
        default #1246 chose for the sibling ``_make_batch``/``ReconBase`` test
        helper. Pass ``False`` to model #1253's excluded case -- a batch whose
        file generation was deferred (PR #1231's Staff-submit path) reaching
        ``docstatus=1`` without ever setting this field.
        """
        batch = frappe.new_doc("Direct Debit Batch")
        batch.batch_date = batch_date or today()
        batch.batch_description = f"BTR Batch {frappe.generate_hash(length=6)}"
        batch.currency = "EUR"
        batch.batch_type = "CORE"
        batch.status = "Draft"
        total = 0.0
        for idx, it in enumerate(items):
            amount = flt(it["invoice"].grand_total)
            this_status = row_status[idx] if isinstance(row_status, (list, tuple)) else row_status
            batch.append(
                "invoices",
                {
                    "invoice": it["invoice"].name,
                    "membership": it["membership"].name,
                    "member": it["member"].name,
                    "member_name": it["member"].full_name,
                    "amount": amount,
                    "currency": "EUR",
                    "iban": it["mandate"].iban,
                    "mandate_reference": it["mandate"].mandate_id,
                    "status": this_status,
                    "sequence_type": "FRST",
                },
            )
            total += amount
        batch.total_amount = total
        batch.entry_count = len(items)
        batch.insert()
        if submit:
            frappe.db.set_value(
                "Direct Debit Batch",
                batch.name,
                {
                    "docstatus": 1,
                    "status": status or "Submitted",
                    "sepa_file_generated": int(bool(sepa_file_generated)),
                },
                update_modified=False,
            )
            batch.reload()
        return batch

    def _make_bank_transaction(
        self,
        deposit=0.0,
        withdrawal=0.0,
        description="",
        date=None,
        reference_number=None,
        status=None,
        bank_account=None,
        submit=False,
    ):
        bt = frappe.new_doc("Bank Transaction")
        bt.date = date or today()
        bt.description = description
        bt.deposit = deposit
        bt.withdrawal = withdrawal
        bt.reference_number = reference_number or frappe.generate_hash(length=10)
        # Default to the class's owned EUR Bank Account (setUpClass:88) rather than
        # borrowing "any Bank Account, is_company_account preferred" by recency --
        # that borrow is cross-company and returns whichever module created a Bank
        # Account most recently (#583).
        ba = bank_account or self._eur_bank_account
        if ba:
            bt.bank_account = ba
            # Pin currency to the bank account's currency. frappe.new_doc applies
            # the ambient system default currency (INR on a polluted/cross-module
            # run), which trips Bank Transaction.validate_currency against the EUR
            # bank account. Deriving it from the account makes this self-sufficient.
            account = frappe.get_cached_value("Bank Account", ba, "account")
            if account:
                bt.currency = frappe.get_cached_value("Account", account, "account_currency")
        bt.insert()
        if status:
            frappe.db.set_value("Bank Transaction", bt.name, "status", status, update_modified=False)
            bt.reload()
        if submit:
            bt.submit()
        return bt

    def _near_miss_fixture(self, first_name, grand_total):
        """A real Member + unpaid invoice, and a bank description that is the member's name
        with two letters changed: fuzzy name matching then scores it above its 0.6 floor
        but, at 0.9x, below the 0.85 auto-match threshold.

        Probe shortcut (same as TestFuzzyAndMemberInvoices): the invoice status and
        outstanding are set with db.set_value to put it in the fuzzy query's pool.
        """
        it = self._make_member_with_invoice(first_name=first_name, grand_total=grand_total)
        frappe.db.set_value(
            "Sales Invoice",
            it["invoice"].name,
            {"status": "Unpaid", "outstanding_amount": grand_total},
            update_modified=False,
        )
        name = it["member"].full_name.upper()
        description = name[:-5] + "QXQXQ"
        bt = self._make_bank_transaction(
            deposit=grand_total,
            description=description,
            reference_number="NO-BATCH-TOKEN",
            date=today(),
        )
        return it, bt

    def _txn_dict(self, bt):
        """Build the lightweight dict the matching strategies operate on
        (mirrors the fields reconcile_bank_transactions selects)."""
        return {
            "name": bt.name,
            "date": bt.date,
            "deposit": flt(bt.deposit),
            "withdrawal": flt(bt.withdrawal),
            "description": bt.description or "",
            "bank_account": bt.bank_account,
            "reference_number": bt.reference_number or "",
        }


# =============================================================================
# Pure conversion / validation helpers
# =============================================================================
class TestSafeDecimal(BTRBase):
    def test_none_returns_zero(self):
        self.assertEqual(self.mgr._safe_decimal(None), Decimal("0"))

    def test_int_and_float(self):
        self.assertEqual(self.mgr._safe_decimal(25), Decimal("25"))
        self.assertEqual(self.mgr._safe_decimal(25.5), Decimal("25.5"))

    def test_decimal_passthrough(self):
        d = Decimal("12.34")
        self.assertIs(self.mgr._safe_decimal(d), d)

    def test_string_with_currency_symbol(self):
        self.assertEqual(self.mgr._safe_decimal("€25.50"), Decimal("25.50"))

    def test_string_with_thousands_text(self):
        # Non-numeric chars are stripped; "1.234,56" loses the comma -> 1.23456
        self.assertEqual(self.mgr._safe_decimal("EUR 100.00"), Decimal("100.00"))

    def test_unparseable_string_returns_zero(self):
        self.assertEqual(self.mgr._safe_decimal("abc"), Decimal("0"))

    def test_empty_string_returns_zero(self):
        self.assertEqual(self.mgr._safe_decimal(""), Decimal("0"))

    def test_unexpected_type_returns_zero(self):
        self.assertEqual(self.mgr._safe_decimal({"a": 1}), Decimal("0"))


class TestValidateTransactionAmount(BTRBase):
    def test_exact_match(self):
        ok, kind, diff = self.mgr._validate_transaction_amount(10, 10)
        self.assertTrue(ok)
        self.assertEqual(kind, "exact_match")
        self.assertEqual(diff, Decimal("0"))

    def test_within_tolerance(self):
        ok, kind, diff = self.mgr._validate_transaction_amount(100.5, 100, tolerance_percent=1.0)
        self.assertTrue(ok)
        self.assertEqual(kind, "within_tolerance")
        self.assertEqual(diff, Decimal("0.5"))

    def test_outside_tolerance(self):
        ok, kind, diff = self.mgr._validate_transaction_amount(200, 100, tolerance_percent=1.0)
        self.assertFalse(ok)
        self.assertEqual(kind, "outside_tolerance")
        self.assertEqual(diff, Decimal("100"))

    def test_zero_tolerance_near_miss(self):
        ok, kind, _ = self.mgr._validate_transaction_amount(100.01, 100, tolerance_percent=0.0)
        self.assertFalse(ok)
        self.assertEqual(kind, "outside_tolerance")


# =============================================================================
# _extract_invoice_reference
# =============================================================================
class TestExtractInvoiceReference(BTRBase):
    def test_metadata_invoice_id_wins(self):
        ref = self.mgr._extract_invoice_reference(
            {"metadata": {"invoice_id": "SI-META-1"}, "description": "Invoice: SI-2024-001"}
        )
        self.assertEqual(ref, "SI-META-1")

    def test_si_pattern_in_description(self):
        self.assertEqual(
            self.mgr._extract_invoice_reference({"description": "paid SI-2024-001 thanks"}),
            "SI-2024-001",
        )

    def test_acc_inv_pattern(self):
        self.assertEqual(
            self.mgr._extract_invoice_reference({"description": "ref ACC-INV-2024-0001"}),
            "ACC-INV-2024-0001",
        )

    def test_invoice_label_pattern(self):
        self.assertEqual(
            self.mgr._extract_invoice_reference({"description": "Invoice: ABC-1234-567"}),
            "ABC-1234-567",
        )

    def test_no_reference_returns_none(self):
        self.assertIsNone(self.mgr._extract_invoice_reference({"description": "groceries"}))

    def test_empty_payment_returns_none(self):
        self.assertIsNone(self.mgr._extract_invoice_reference({}))


# =============================================================================
# match_by_batch_reference
# =============================================================================
class TestMatchByBatchReference(BTRBase):
    def test_exact_batch_reference_match(self):
        it = self._make_member_with_invoice(first_name="BatchRef", grand_total=30.0)
        batch = self._make_batch([it])
        # Description embeds BATCH-<token> where token is a substring of the batch name.
        token = batch.name.replace("BATCH-", "") if batch.name.startswith("BATCH-") else batch.name
        bt = self._make_bank_transaction(
            deposit=batch.total_amount, description=f"Incoming BATCH-{token} collection"
        )
        match = self.mgr.match_by_batch_reference(self._txn_dict(bt))
        self.assertIsNotNone(match)
        self.assertEqual(match["type"], "batch")
        self.assertEqual(match["reference"], batch.name)
        self.assertEqual(match["confidence"], 1.0)

    def test_batch_reference_amount_mismatch_returns_none(self):
        it = self._make_member_with_invoice(first_name="BatchRefAmt", grand_total=30.0)
        batch = self._make_batch([it])
        token = batch.name.replace("BATCH-", "") if batch.name.startswith("BATCH-") else batch.name
        bt = self._make_bank_transaction(deposit=batch.total_amount + 99, description=f"BATCH-{token}")
        self.assertIsNone(self.mgr.match_by_batch_reference(self._txn_dict(bt)))

    def test_never_generated_batch_not_matched(self):
        """#1253: a batch that reached docstatus=1 without ever generating its
        SEPA file (PR #1231's Staff-submit path) must NOT be returned as an
        exact (confidence 1.0) batch-reference match, even though its name is
        a substring of the description and the amount is exact -- unlike
        #1246's sibling fix, this match feeds a live Payment Entry writer via
        create_reconciliation() -> create_payment_entries_from_batch()."""
        it = self._make_member_with_invoice(first_name="BatchNeverGen", grand_total=30.0)
        batch = self._make_batch([it], sepa_file_generated=False)
        token = batch.name.replace("BATCH-", "") if batch.name.startswith("BATCH-") else batch.name
        bt = self._make_bank_transaction(
            deposit=batch.total_amount, description=f"Incoming BATCH-{token} collection"
        )
        self.assertIsNone(self.mgr.match_by_batch_reference(self._txn_dict(bt)))

    def test_no_batch_pattern_returns_none(self):
        bt = self._make_bank_transaction(deposit=10.0, description="no pattern here")
        self.assertIsNone(self.mgr.match_by_batch_reference(self._txn_dict(bt)))

    def test_batch_pattern_for_unknown_batch_returns_none(self):
        bt = self._make_bank_transaction(deposit=10.0, description="BATCH-ZZZNONEXISTENT999")
        self.assertIsNone(self.mgr.match_by_batch_reference(self._txn_dict(bt)))


class TestEmittedBatchMessageId4004(BTRBase):
    """#4004: the generator emits MsgId ``BATCH-<batch>-<rand8>``; the matcher must key on it.

    Probe shortcut (stated): the id is stored with ``db.set_value`` from the generator's own
    ``build_message_id`` instead of running a full pain.008 generation, which needs org SEPA
    settings. The id's FORMAT is the generator's, not hand-built here.
    """

    def _emitted_description(self, batch):
        from verenigingen.verenigingen_payments.services.sepa_xml_generation_service import (
            build_message_id,
        )

        message_id = build_message_id(batch.name)
        frappe.db.set_value("Direct Debit Batch", batch.name, "sepa_message_id", message_id)
        return f"Incasso {message_id} SEPA"

    def test_emitted_message_id_matches_batch(self):
        it = self._make_member_with_invoice(first_name="EmitMsgId", grand_total=30.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(
            deposit=batch.total_amount, description=self._emitted_description(batch)
        )
        match = self.mgr.match_by_batch_reference(self._txn_dict(bt))
        self.assertIsNotNone(match)
        self.assertEqual(match["reference"], batch.name)
        self.assertEqual(match["confidence"], 1.0)

    def test_emitted_message_id_of_other_batch_is_not_matched(self):
        """Control with a real row: another batch exists with the same total, but the id
        quoted is a never-stored one, so nothing may match."""
        it = self._make_member_with_invoice(first_name="EmitOther", grand_total=30.0)
        batch = self._make_batch([it])
        self._emitted_description(batch)
        from verenigingen.verenigingen_payments.services.sepa_xml_generation_service import (
            build_message_id,
        )

        bt = self._make_bank_transaction(
            deposit=batch.total_amount, description=f"Incasso {build_message_id('BATCH-99-99-9999')}"
        )
        self.assertIsNone(self.mgr.match_by_batch_reference(self._txn_dict(bt)))

    def test_emitted_message_id_of_never_generated_batch_not_matched(self):
        it = self._make_member_with_invoice(first_name="EmitNoGen", grand_total=30.0)
        batch = self._make_batch([it], sepa_file_generated=False)
        bt = self._make_bank_transaction(
            deposit=batch.total_amount, description=self._emitted_description(batch)
        )
        self.assertIsNone(self.mgr.match_by_batch_reference(self._txn_dict(bt)))


class TestDescriptionInvoiceWordings4004(BTRBase):
    """#4004: Dutch wordings name the invoice too; each case has a real submitted invoice."""

    def _match(self, text_template):
        it = self._make_member_with_invoice(first_name="Wording", grand_total=25.0)
        bt = self._make_bank_transaction(deposit=25.0, description=text_template.format(it["invoice"].name))
        return it["invoice"].name, self.mgr.match_by_description(self._txn_dict(bt))

    def test_each_listed_wording_resolves_the_invoice(self):
        for template in (
            "factuur {}",
            "Factuurnummer: {}",
            "Contributie 2026 {}",
            "Contributie {}",
            "Invoice:{}",
            "Invoice {}.",
        ):
            with self.subTest(template=template):
                name, match = self._match(template)
                self.assertIsNotNone(match)
                self.assertEqual((match["type"], match["reference"]), ("invoice", name))

    def test_wording_without_an_invoice_name_matches_nothing_by_invoice(self):
        it = self._make_member_with_invoice(first_name="WordingNone", grand_total=25.0)
        bt = self._make_bank_transaction(deposit=25.0, description="Factuur 2026 betaald")
        match = self.mgr.match_by_description(self._txn_dict(bt))
        self.assertTrue(match is None or match["type"] != "invoice")
        self.assertTrue(it["invoice"].name)


class TestEmittedMessageIdNotStored4004(BTRBase):
    """#4004 review: the name-fallback must read an emitted MsgId the batch did not store, in
    any case, with a dangling hyphen. The id's format is the generator's own builder."""

    def _unstored_batch_4004(self, first_name):
        it = self._make_member_with_invoice(first_name=first_name, grand_total=30.0)
        return self._make_batch([it])

    def _unstored_match_4004(self, batch, description, deposit=None):
        bt = self._make_bank_transaction(
            deposit=batch.total_amount if deposit is None else deposit, description=description
        )
        return self.mgr.match_by_batch_reference(self._txn_dict(bt))

    def test_unstored_emitted_message_id_matches_by_name(self):
        from verenigingen.verenigingen_payments.services.sepa_xml_generation_service import (
            build_message_id,
        )

        batch = self._unstored_batch_4004("NotStored")
        self.assertFalse(batch.get("sepa_message_id"))
        match = self._unstored_match_4004(batch, f"Incasso {build_message_id(batch.name)}")
        self.assertIsNotNone(match)
        self.assertEqual(match["reference"], batch.name)

    def test_lowercase_name_with_dangling_hyphen_matches(self):
        batch = self._unstored_batch_4004("LowerHyphen")
        match = self._unstored_match_4004(batch, f"incasso {batch.name.lower()}- sepa")
        self.assertIsNotNone(match)
        self.assertEqual(match["reference"], batch.name)

    def test_bare_hyphen_matches_no_batch(self):
        """Control with a real batch present: an empty fragment must not LIKE-match everything."""
        batch = self._unstored_batch_4004("BareHyphen")
        self.assertIsNone(self._unstored_match_4004(batch, "incasso BATCH- sepa"))


class TestRealGeneratorMsgIdMatches4004(BTRBase):
    """#4004 review: run the REAL generator and match the MsgId it wrote into the XML.

    Boundary stub (stated): ``get_payments_settings`` in the SEPA configuration service returns
    a valid Dutch creditor, and its settings cache is swapped for the test.
    """

    def test_msgid_in_generated_xml_matches_its_batch(self):
        import xml.etree.ElementTree as ET

        from verenigingen.verenigingen_payments.services.sepa_xml_generation_service import (
            sepa_xml_service,
        )

        it = self._make_member_with_invoice(first_name="RealGen", grand_total=30.0)
        batch = self._make_batch([it], row_status="Pending", sepa_file_generated=False)
        config = sepa_xml_service.config_service
        original_cache = config._settings_cache
        config._settings_cache = None
        self.addCleanup(setattr, config, "_settings_cache", original_cache)
        valid = {
            "company_iban": "NL91ABNA0417164300",
            "company_bic": "ABNANL2A",
            "creditor_id": "NL98ZZZ999999990000",
        }
        with patch(
            "verenigingen.verenigingen_payments.services.sepa_configuration_service.get_payments_settings",
            return_value=frappe._dict(valid),
        ):
            file_url = sepa_xml_service.generate_sepa_xml_for_batch(batch)
        content = frappe.get_doc("File", {"file_url": file_url}).get_content()
        root = ET.fromstring(content if isinstance(content, bytes) else content.encode())
        msg_ids = [e.text for e in root.iter() if e.tag.endswith("}MsgId") or e.tag == "MsgId"]
        self.assertEqual(len(msg_ids), 1)
        self.assertEqual(msg_ids[0], frappe.db.get_value("Direct Debit Batch", batch.name, "sepa_message_id"))
        frappe.db.set_value("Direct Debit Batch", batch.name, "sepa_file_generated", 1)
        bt = self._make_bank_transaction(deposit=batch.total_amount, description=f"Incasso {msg_ids[0]}")
        # Pin the EXACT path: the name fallback would also match this id (it embeds the name).
        self.assertEqual(self.mgr._batch_by_emitted_message_id(f"Incasso {msg_ids[0]}"), batch.name)
        match = self.mgr.match_by_batch_reference(self._txn_dict(bt))
        self.assertIsNotNone(match)
        self.assertEqual(match["reference"], batch.name)


class TestDescriptionKeywordNoise4004(BTRBase):
    """#4004 review: words between the keyword and the invoice name must not hide it from the
    description match, the #2520 draft/cancelled refusal or the #2086 partly-paid hold."""

    TEMPLATES = (
        "Contributie 2026 invoice {}",
        "Contributie 2026 factuur {}",
        "Factuur 2026 {}",
        "Contributie januari 2026 {}",
    )

    def _partly_paid_noise_4004(self, first_name):
        from verenigingen.verenigingen_payments.services.payment import payment_entry_service

        it = self._make_member_with_invoice(first_name=first_name, grand_total=30.0)
        payment_entry_service.create_payment_entry_from_invoice(
            invoice_name=it["invoice"].name,
            amount=Decimal("10"),
            posting_date=today(),
            reference_no=f"PART-{frappe.generate_hash(length=6)}",
            reference_date=today(),
            mode_of_payment="SEPA Direct Debit",
            payment_type="Receive",
        )
        return it

    def _noise_txn_4004(self, template, name, deposit=10.0):
        return self._txn_dict(self._make_bank_transaction(deposit=deposit, description=template.format(name)))

    def test_description_match_finds_the_name_behind_filler_words(self):
        for template in self.TEMPLATES:
            with self.subTest(template=template):
                it = self._make_member_with_invoice(first_name="Noise", grand_total=25.0)
                match = self.mgr.match_by_description(self._noise_txn_4004(template, it["invoice"].name, 25.0))
                self.assertIsNotNone(match)
                self.assertEqual(match["reference"], it["invoice"].name)

    def test_draft_invoice_behind_filler_words_is_refused(self):
        for template in self.TEMPLATES:
            with self.subTest(template=template):
                it = self._make_member_with_invoice(first_name="NoiseDraft", grand_total=25.0, submit=False)
                self.assertTrue(self.mgr._refuse_non_submitted_invoice(self._noise_txn_4004(template, it["invoice"].name)))

    def test_partly_paid_invoice_behind_filler_words_is_held(self):
        for template in self.TEMPLATES:
            with self.subTest(template=template):
                it = self._partly_paid_noise_4004("NoisePart")
                self.assertTrue(self.mgr._hold_partly_paid_invoice(self._noise_txn_4004(template, it["invoice"].name)))

    def test_invoices_is_not_a_keyword(self):
        """Negative separator control, with real rows each user would act on."""
        submitted = self._make_member_with_invoice(first_name="NoSepOK", grand_total=25.0)
        draft = self._make_member_with_invoice(first_name="NoSepDraft", grand_total=25.0, submit=False)
        part = self._partly_paid_noise_4004("NoSepPart")
        match = self.mgr.match_by_description(self._noise_txn_4004("Invoices {}", submitted["invoice"].name, 25.0))
        self.assertTrue(match is None or match["type"] != "invoice")
        self.assertFalse(self.mgr._refuse_non_submitted_invoice(self._noise_txn_4004("Invoices {}", draft["invoice"].name)))
        self.assertFalse(self.mgr._hold_partly_paid_invoice(self._noise_txn_4004("Invoices {}", part["invoice"].name)))


class TestSeveralNamedInvoices4004(BTRBase):
    """#4004 review: a description naming SEVERAL invoices must not pick one by position.
    Resolved by the shared `unambiguous_invoice` rule (deposit == outstanding), else refused."""

    def _two(self, a=25.0, b=26.0):
        first = self._make_member_with_invoice(first_name="SevA", grand_total=a)["invoice"].name
        second = self._make_member_with_invoice(first_name="SevB", grand_total=b)["invoice"].name
        return first, second

    def _txn_for(self, description, deposit):
        return self._txn_dict(self._make_bank_transaction(deposit=deposit, description=description))

    def test_two_submitted_invoices_and_no_amount_match_is_no_match(self):
        first, second = self._two()
        txn = self._txn_for(f"factuur {first} betaald voor {second}", 10.0)
        self.assertIsNone(self.mgr.match_by_description(txn))
        self.assertFalse(self.mgr.match_transaction(txn))
        comments = frappe.get_all(
            "Comment",
            filters={"reference_doctype": "Bank Transaction", "reference_name": txn["name"]},
            pluck="content",
        )
        self.assertTrue(any("names several Sales Invoices" in (c or "") for c in comments))

    def test_deposit_equal_to_one_outstanding_picks_that_one(self):
        """Control through the shared rule: the amount picks the SECOND-named invoice."""
        first, second = self._two()
        match = self.mgr.match_by_description(self._txn_for(f"factuur {first} betaald voor {second}", 26.0))
        self.assertEqual(match["reference"], second)

    def test_one_real_invoice_plus_noise_still_matches(self):
        first, _ = self._two()
        match = self.mgr.match_by_description(self._txn_for(f"factuur 2026 NOSUCH-1 {first} betaald", 25.0))
        self.assertEqual(match["reference"], first)

    def test_a_draft_named_after_a_submitted_invoice_is_refused(self):
        submitted, _ = self._two()
        draft = self._make_member_with_invoice(first_name="SevDraft1", grand_total=27.0, submit=False)
        txn = self._txn_for(f"factuur {submitted} en {draft['invoice'].name}", 25.0)
        self.assertTrue(self.mgr._refuse_non_submitted_invoice(txn))
        self.assertFalse(self.mgr.match_transaction(txn))

    def test_a_draft_named_before_a_submitted_invoice_is_refused(self):
        submitted, _ = self._two()
        draft = self._make_member_with_invoice(first_name="SevDraft2", grand_total=27.0, submit=False)
        txn = self._txn_for(f"factuur {draft['invoice'].name} en {submitted}", 25.0)
        self.assertTrue(self.mgr._refuse_non_submitted_invoice(txn))


class TestPendingBatchRowsAreHeld4004(BTRBase):
    """#4004 item 3, maintainer ruling 2026-12-09: a batch match on a Submitted batch whose rows
    are still Pending is a hold for staff: line stays Pending and retryable, a Comment says why,
    no Payment Entry, no terminal 'Reconciliation Failed'. Booked on a later run."""

    def _hold_match_4004(self, batch):
        return {"type": "batch", "reference": batch.name, "confidence": 1.0, "match_reason": "exact batch ref"}

    def _hold_comments(self, bt):
        return frappe.get_all(
            "Comment",
            filters={
                "reference_doctype": "Bank Transaction",
                "reference_name": bt.name,
                "comment_type": "Comment",
                "content": ["like", "%batch rows are not collected yet%"],
            },
            pluck="content",
        )

    def test_pending_rows_hold_the_line(self):
        it = self._make_member_with_invoice(first_name="HoldPend", grand_total=30.0)
        batch = self._make_batch([it], row_status="Pending")
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today())
        before = frappe.db.count("Payment Entry")

        for _ in range(2):
            self.assertFalse(self.mgr.create_reconciliation(self._txn_dict(bt), self._hold_match_4004(batch)))

        bt.reload()
        self.assertNotEqual(bt.custom_processing_status, "Reconciliation Failed")
        self.assertEqual(frappe.db.count("Payment Entry"), before)
        comments = self._hold_comments(bt)
        self.assertEqual(len(comments), 1, "written once, not once per daily run")
        self.assertIn(batch.name, comments[0])

    def test_held_line_books_once_rows_are_collected(self):
        it = self._make_member_with_invoice(first_name="HoldLater", grand_total=30.0)
        batch = self._make_batch([it], row_status="Pending")
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today())
        self.assertFalse(self.mgr.create_reconciliation(self._txn_dict(bt), self._hold_match_4004(batch)))
        frappe.db.set_value(
            "Direct Debit Batch Invoice", {"parent": batch.name}, "status", "Successful"
        )  # stands in for staff processing the batch (probe shortcut)
        self.assertTrue(self.mgr.create_reconciliation(self._txn_dict(bt), self._hold_match_4004(batch)))
        bt.reload()
        self.assertEqual(bt.custom_processing_status, "Fully Reconciled")

    def test_collected_rows_still_book(self):
        """Control: the hold keys on Pending rows, not on every batch match."""
        it = self._make_member_with_invoice(first_name="HoldCtl", grand_total=30.0)
        batch = self._make_batch([it], row_status="Successful")
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today())
        self.assertTrue(self.mgr.create_reconciliation(self._txn_dict(bt), self._hold_match_4004(batch)))
        self.assertEqual(self._hold_comments(bt), [])

    def test_rows_in_any_other_status_are_not_held(self):
        """Control (M11): the hold keys on Pending only. Processed and Failed rows, both real,
        are not 'not collected yet'."""
        done = self._make_member_with_invoice(first_name="HoldProc", grand_total=30.0)
        failed = self._make_member_with_invoice(first_name="HoldFail", grand_total=20.0)
        batch = self._make_batch([done, failed], row_status=["Processed", "Failed"])
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today())
        self.assertFalse(self.mgr._hold_batch_with_pending_rows(self._txn_dict(bt), batch.name))
        self.assertEqual(self._hold_comments(bt), [])

    def test_rolled_back_batch_with_pending_rows_is_still_refused(self):
        it = self._make_member_with_invoice(first_name="HoldRolled", grand_total=30.0)
        batch = self._make_batch([it], status="Rolled Back", row_status="Pending")
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today())
        self.expectErrorLog("SEPA Batch Reconciliation")
        self.assertFalse(self.mgr.create_reconciliation(self._txn_dict(bt), self._hold_match_4004(batch)))
        self.assertEqual(self._hold_comments(bt), [])


# =============================================================================
# match_by_amount_and_reference
# =============================================================================
class TestMatchByAmountAndReference(BTRBase):
    def test_single_invoice_match_high_confidence(self):
        it = self._make_member_with_invoice(first_name="AmtRef", grand_total=42.0)
        batch = self._make_batch([it])
        # reference_number == invoice name, amount == batch item amount, within ±7d.
        bt = self._make_bank_transaction(deposit=42.0, reference_number=it["invoice"].name, date=today())
        match = self.mgr.match_by_amount_and_reference(self._txn_dict(bt))
        self.assertIsNotNone(match)
        self.assertEqual(match["type"], "invoice")
        self.assertEqual(match["reference"], it["invoice"].name)
        self.assertEqual(match["batch"], batch.name)
        self.assertEqual(match["confidence"], 0.95)

    def test_no_reference_returns_none(self):
        it = self._make_member_with_invoice(first_name="AmtNoRef", grand_total=42.0)
        self._make_batch([it])
        bt = self._make_bank_transaction(deposit=42.0, reference_number="")
        # reference_number empty -> early None
        self.assertIsNone(self.mgr.match_by_amount_and_reference(self._txn_dict(bt)))

    def test_draft_batch_not_matched(self):
        it = self._make_member_with_invoice(first_name="AmtDraft", grand_total=42.0)
        self._make_batch([it], submit=False)  # status stays Draft
        bt = self._make_bank_transaction(deposit=42.0, reference_number=it["invoice"].name)
        # Batch not in Submitted/Processed -> no SQL match
        self.assertIsNone(self.mgr.match_by_amount_and_reference(self._txn_dict(bt)))

    def test_out_of_date_window_not_matched(self):
        it = self._make_member_with_invoice(first_name="AmtOld", grand_total=42.0)
        self._make_batch([it], batch_date=add_days(today(), -60))
        bt = self._make_bank_transaction(deposit=42.0, reference_number=it["invoice"].name, date=today())
        self.assertIsNone(self.mgr.match_by_amount_and_reference(self._txn_dict(bt)))

    def test_multiple_matches_lower_confidence(self):
        # Two batch items, same amount, both referencing same reference via batch-name LIKE.
        it1 = self._make_member_with_invoice(first_name="AmtMulti1", grand_total=55.0)
        it2 = self._make_member_with_invoice(first_name="AmtMulti2", grand_total=55.0)
        batch = self._make_batch([it1, it2])
        # Use the batch name as the reference so the LIKE branch matches BOTH rows.
        bt = self._make_bank_transaction(deposit=55.0, reference_number=batch.name, date=today())
        match = self.mgr.match_by_amount_and_reference(self._txn_dict(bt))
        self.assertIsNotNone(match)
        self.assertEqual(match["type"], "multiple")
        self.assertEqual(match["confidence"], 0.7)
        self.assertGreaterEqual(len(match["matches"]), 2)

    def test_never_generated_batch_not_matched(self):
        """#1258: same #1253 gap as match_by_batch_reference (see
        TestMatchByBatchReference.test_never_generated_batch_not_matched), but here in
        the amount+reference matcher, which ALSO feeds create_reconciliation() -- at
        confidence 0.95, the second-highest of any strategy. A batch that reached
        docstatus=1/Submitted without ever generating its SEPA file (PR #1231's
        Staff-submit path) cannot have reached a bank, so an exact amount+invoice-
        reference hit against it must not be returned as a match."""
        it = self._make_member_with_invoice(first_name="AmtNeverGen", grand_total=88.0)
        self._make_batch([it], sepa_file_generated=False)
        bt = self._make_bank_transaction(deposit=88.0, reference_number=it["invoice"].name, date=today())
        self.assertIsNone(self.mgr.match_by_amount_and_reference(self._txn_dict(bt)))

    def test_wildcard_reference_does_not_widen_batch_ref_match(self):
        """#1258: `batch_ref` is built as f"%{reference}%" from the bank-supplied
        `reference_number`, unlike the sibling `match_by_batch_reference`'s batch_ref
        (bounded by a [A-Z0-9-]+ regex and escaped before this fix -- see #1153, the
        Mollie-payment-id-contains-an-underscore class). An unescaped '_' in the
        reference is a LIKE single-character wildcard, so a reference that is NOT a
        literal substring of any batch name can still match one through the wildcard.

        The malicious reference is derived from the batch's own generated name
        (format BATCH-{YY}-{MM}-{####}): swap the '-' between the YY and MM segments
        for '_'. The result is not a literal substring of the name (hyphen !=
        underscore) but IS one once '_' is treated as "any single character"."""
        it = self._make_member_with_invoice(first_name="AmtWildcard", grand_total=77.0)
        batch = self._make_batch([it])
        parts = batch.name.split("-")  # ["BATCH", "YY", "MM", "####"]
        wildcard_reference = f"{parts[1]}_{parts[2]}"
        self.assertNotIn(wildcard_reference, batch.name)  # sanity: not a literal substring

        bt = self._make_bank_transaction(deposit=77.0, reference_number=wildcard_reference, date=today())
        self.assertIsNone(self.mgr.match_by_amount_and_reference(self._txn_dict(bt)))


# =============================================================================
# match_by_description (regex + fuzzy fallback)
# =============================================================================
class TestMatchByDescription(BTRBase):
    def test_invoice_number_pattern(self):
        it = self._make_member_with_invoice(first_name="DescInv", grand_total=25.0)
        bt = self._make_bank_transaction(
            deposit=25.0, description=f"Payment for INVOICE {it['invoice'].name}"
        )
        match = self.mgr.match_by_description(self._txn_dict(bt))
        self.assertIsNotNone(match)
        self.assertEqual(match["type"], "invoice")
        self.assertEqual(match["reference"], it["invoice"].name)
        self.assertEqual(match["confidence"], 0.9)

    def test_membership_pattern_crashes(self):
        """Regression (FIXED): the MEMBERSHIP-pattern branch of match_by_description
        no longer queries the nonexistent Sales Invoice `membership` column. It
        resolves the membership's member and finds the related unpaid invoice via
        the Sales Invoice `member` field, so a MEMBERSHIP-pattern description maps
        to the related invoice without crashing."""
        it = self._make_member_with_invoice(first_name="DescMemb", grand_total=25.0)
        bt = self._make_bank_transaction(deposit=25.0, description=f"MEMBERSHIP {it['membership'].name}")
        match = self.mgr.match_by_description(self._txn_dict(bt))
        self.assertIsNotNone(match)
        self.assertEqual(match["reference"], it["invoice"].name)

    def test_a_second_unpaid_invoice_makes_the_membership_match_ambiguous(self):
        """Two unpaid invoices for one member is not a match, it is a choice (#559).

        The branch resolved the invoice with
        `frappe.db.get_value("Sales Invoice", {member, status in Unpaid/Overdue})`,
        which returns ONE row ordered `creation` DESC -- asked of the system, not
        assumed: `get_value` with a dict filter passes `order_by="creation"` into the
        query builder, and on this site it returns the most recently created row.

        So with two unpaid invoices the newest won, at 0.85 against a `>=` threshold
        of 0.85, with no amount comparison anywhere -- and `create_reconciliation`
        then allocated the deposit to it. Nothing about the deposit said which
        invoice it was for.
        """
        it = self._make_member_with_invoice(first_name="AmbigMemb", grand_total=25.0)
        # A second unpaid invoice for the SAME member, deliberately created later so
        # it is the one `creation DESC` would hand back.
        second = self.sepa.create_test_sales_invoice(
            customer=it["customer"], member=it["member"].name, grand_total=90.0, submit=True
        )
        self.assertNotEqual(second.name, it["invoice"].name)

        # A deposit matching NEITHER outstanding, so there is genuinely nothing to
        # choose on. An earlier version of this test used 25.00, which equals the
        # first invoice -- that is a discriminable case, not an ambiguous one, and
        # the branch rightly resolved it. The test was wrong, not the code.
        bt = self._make_bank_transaction(
            deposit=17.50, description=f"MEMBERSHIP {it['membership'].name}"
        )
        match = self.mgr.match_by_description(self._txn_dict(bt))

        if match is not None:
            self.assertNotEqual(
                match["reference"],
                second.name,
                "the newest invoice must not win by creation order alone",
            )
        self.assertIsNone(
            match,
            "with two candidate invoices and nothing to choose between them, this "
            "branch must not produce an auto-postable match",
        )

    def test_two_invoices_of_the_same_amount_are_still_ambiguous(self):
        """The amount discriminator has to actually discriminate.

        Two unpaid invoices whose outstanding both equal the deposit narrow nothing:
        picking either would be the same arbitrary choice, just reached through a
        filter instead of through `creation` order.
        """
        it = self._make_member_with_invoice(first_name="TwinMemb", grand_total=40.0)
        twin = self.sepa.create_test_sales_invoice(
            customer=it["customer"], member=it["member"].name, grand_total=40.0, submit=True
        )
        self.assertNotEqual(twin.name, it["invoice"].name)

        bt = self._make_bank_transaction(
            deposit=40.0, description=f"MEMBERSHIP {it['membership'].name}"
        )
        self.assertIsNone(
            self.mgr.match_by_description(self._txn_dict(bt)),
            "two invoices matching the deposit equally well is still a choice",
        )

    def test_the_invoice_whose_outstanding_matches_the_deposit_is_chosen(self):
        """When there IS something to choose on, choose on it.

        Two unpaid invoices, one whose outstanding equals the deposit. That is a
        discriminator the branch already had available and ignored.
        """
        it = self._make_member_with_invoice(first_name="PickMemb", grand_total=25.0)
        newer = self.sepa.create_test_sales_invoice(
            customer=it["customer"], member=it["member"].name, grand_total=90.0, submit=True
        )
        self.assertNotEqual(newer.name, it["invoice"].name)

        # 25.00 matches the FIRST invoice; the newer 90.00 one is what creation
        # order would otherwise hand back.
        bt = self._make_bank_transaction(
            deposit=25.0, description=f"MEMBERSHIP {it['membership'].name}"
        )
        match = self.mgr.match_by_description(self._txn_dict(bt))
        self.assertIsNotNone(match, "an unambiguous amount match must still reconcile")
        self.assertEqual(match["reference"], it["invoice"].name)

    def test_a_single_unpaid_invoice_still_matches_a_partial_payment(self):
        """The control, and the guarantee that must NOT be removed.

        One candidate invoice is unambiguous even when the deposit is smaller than
        the outstanding -- that is a legitimate partial payment, and
        `create_payment_entry_from_transaction`'s guard bounds only the opposite
        case. Passes against develop too; it is here so that "refuse when
        ambiguous" cannot quietly become "refuse whenever the amount differs".
        """
        it = self._make_member_with_invoice(first_name="PartialMemb", grand_total=80.0)
        bt = self._make_bank_transaction(
            deposit=30.0, description=f"MEMBERSHIP {it['membership'].name}"
        )
        match = self.mgr.match_by_description(self._txn_dict(bt))
        self.assertIsNotNone(match, "a single candidate is unambiguous, partial payment or not")
        self.assertEqual(match["reference"], it["invoice"].name)

    def test_a_draft_invoice_is_not_a_candidate(self):
        """`docstatus: 1` is load-bearing, not decorative (#559).

        veg11 carries 35 Sales Invoices with status Unpaid/Overdue and
        `docstatus = 0`, 28 of them with a member -- a state ERPNext itself cannot
        produce, since `set_status` assigns "Draft" whenever `docstatus != 1`. The
        old query had no docstatus filter, so those matched at 0.85 and then failed
        when the Payment Entry was built against a draft, leaving the transaction
        permanently Unreconciled. This asserts the filter, which no other test does.
        """
        it = self._make_member_with_invoice(first_name="DraftMemb", grand_total=25.0)
        # Exactly the shape measured on veg11: submitted-looking status, unsubmitted
        # docstatus. Written directly because no ERPNext path produces it.
        frappe.db.set_value(
            "Sales Invoice", it["invoice"].name, {"docstatus": 0, "status": "Overdue"},
            update_modified=False,
        )
        bt = self._make_bank_transaction(
            deposit=25.0, description=f"MEMBERSHIP {it['membership'].name}"
        )
        self.assertIsNone(
            self.mgr.match_by_description(self._txn_dict(bt)),
            "a draft invoice must not be a reconciliation candidate",
        )

    def test_the_unambiguous_invoice_rule_directly(self):
        """The helper itself, so the rule is pinned rather than only its outcome.

        The four branch-level tests above assert on `match_by_description`'s return,
        which `assertIsNone` would also satisfy if the branch broke outright -- the
        regex ceasing to match, or `frappe.db.exists("Membership", ...)` going false.
        This states each arm of the rule against the helper.
        """
        it = self._make_member_with_invoice(first_name="RuleMemb", grand_total=25.0)
        member = it["member"].name

        # 1: one candidate wins whatever the deposit, partial payment included
        self.assertEqual(self.mgr._unambiguous_member_invoice(member, 25.0), it["invoice"].name)
        self.assertEqual(self.mgr._unambiguous_member_invoice(member, 9.99), it["invoice"].name)

        second = self.sepa.create_test_sales_invoice(
            customer=it["customer"], member=member, grand_total=90.0, submit=True
        )
        # 2: several candidates, exactly one matching the amount
        self.assertEqual(self.mgr._unambiguous_member_invoice(member, 25.0), it["invoice"].name)
        self.assertEqual(self.mgr._unambiguous_member_invoice(member, 90.0), second.name)
        # 3: several candidates, nothing to choose on
        self.assertIsNone(self.mgr._unambiguous_member_invoice(member, 17.5))
        # and no member at all
        self.assertIsNone(self.mgr._unambiguous_member_invoice(None, 25.0))

    def test_unknown_invoice_falls_through_to_no_match(self):
        bt = self._make_bank_transaction(deposit=12345.67, description="INVOICE SINV-DOES-NOT-EXIST-XYZ")
        # Pattern matches but invoice doesn't exist, fuzzy fallback finds nothing.
        self.assertIsNone(self.mgr.match_by_description(self._txn_dict(bt)))

    def test_no_pattern_no_fuzzy_returns_none(self):
        bt = self._make_bank_transaction(deposit=999999.0, description="random text")
        self.assertIsNone(self.mgr.match_by_description(self._txn_dict(bt)))


# =============================================================================
# fuzzy_match_member_name + get_member_unpaid_invoices
# =============================================================================
class TestDescriptionNamesNonSubmittedInvoice(BTRBase):
    """#2520 (class of #856/#209, #939): `INVOICE <name>` in a description must not
    suggest, or book against, a draft or cancelled Sales Invoice.

    Invoices are built through the real factory (`submit=False` for a draft) and the
    real `cancel()` for a cancelled one. No field is written directly.
    """

    REFUSAL_MARKER = "names a Sales Invoice that is not submitted"

    def _draft(self, first_name, grand_total):
        return self._make_member_with_invoice(first_name=first_name, grand_total=grand_total, submit=False)

    def _cancelled(self, first_name, grand_total):
        it = self._make_member_with_invoice(first_name=first_name, grand_total=grand_total)
        it["invoice"].cancel()
        self.assertEqual(frappe.db.get_value("Sales Invoice", it["invoice"].name, "docstatus"), 2)
        return it

    def _payment_entries_for(self, invoice_name):
        return frappe.get_all(
            "Payment Entry Reference",
            filters={"reference_doctype": "Sales Invoice", "reference_name": invoice_name},
            pluck="parent",
        )

    def _refusal_comments(self, bt):
        return frappe.get_all(
            "Comment",
            filters={
                "reference_doctype": "Bank Transaction",
                "reference_name": bt.name,
                "comment_type": "Comment",
                "content": ["like", f"%{self.REFUSAL_MARKER}%"],
            },
            pluck="content",
        )

    def test_a_draft_invoice_in_the_description_is_not_suggested(self):
        it = self._draft("DescDraft", 26.0)
        self.assertEqual(it["invoice"].docstatus, 0)
        bt = self._make_bank_transaction(deposit=26.0, description=f"INVOICE {it['invoice'].name}")
        self.assertIsNone(self.mgr.match_by_description(self._txn_dict(bt)))

    def test_a_cancelled_invoice_in_the_description_is_not_suggested(self):
        it = self._cancelled("DescCancel", 27.0)
        bt = self._make_bank_transaction(deposit=27.0, description=f"INVOICE {it['invoice'].name}")
        self.assertIsNone(self.mgr.match_by_description(self._txn_dict(bt)))

    def test_a_submitted_invoice_in_the_description_still_matches_at_0_9(self):
        """Control, with a real submitted row for the wrong behaviour to disturb."""
        it = self._make_member_with_invoice(first_name="DescCtl", grand_total=28.0)
        self.assertEqual(it["invoice"].docstatus, 1)
        bt = self._make_bank_transaction(deposit=28.0, description=f"INVOICE {it['invoice'].name}")
        match = self.mgr.match_by_description(self._txn_dict(bt))
        self.assertEqual(match["reference"], it["invoice"].name)
        self.assertEqual(match["confidence"], 0.9)

    def test_match_transaction_books_nothing_against_a_cancelled_invoice(self):
        """End to end, description-only. The refusal must leave the line retryable
        (not the terminal 'Reconciliation Failed' a failed Payment Entry build writes)
        and say why."""
        it = self._cancelled("TxnCancel", 29.0)
        bt = self._make_bank_transaction(deposit=29.0, description=f"INVOICE {it['invoice'].name}")
        self.assertFalse(self.mgr.match_transaction(self._txn_dict(bt)))
        bt.reload()
        self.assertEqual(self._payment_entries_for(it["invoice"].name), [])
        self.assertNotEqual(bt.custom_processing_status, "Reconciliation Failed")
        self.assertEqual(flt(bt.unallocated_amount), flt(bt.deposit))
        comments = self._refusal_comments(bt)
        self.assertEqual(len(comments), 1)
        self.assertIn(it["invoice"].name, comments[0])

    def test_match_transaction_books_nothing_against_a_draft_invoice(self):
        it = self._draft("TxnDraft", 31.0)
        bt = self._make_bank_transaction(deposit=31.0, description=f"INVOICE {it['invoice'].name}")
        self.assertFalse(self.mgr.match_transaction(self._txn_dict(bt)))
        bt.reload()
        self.assertEqual(self._payment_entries_for(it["invoice"].name), [])
        self.assertNotEqual(bt.custom_processing_status, "Reconciliation Failed")
        self.assertEqual(len(self._refusal_comments(bt)), 1)

    def test_a_refusal_is_not_repeated_by_the_daily_pool(self):
        it = self._cancelled("TxnRepeat", 32.0)
        bt = self._make_bank_transaction(deposit=32.0, description=f"INVOICE {it['invoice'].name}")
        for _ in range(3):
            self.assertFalse(self.mgr.match_transaction(self._txn_dict(bt)))
        self.assertEqual(len(self._refusal_comments(bt)), 1)

    def test_a_cancelled_invoice_does_not_let_another_invoice_win_silently(self):
        """The opposite harm the #939 review found. Dropping the 0.9 match alone lets
        the 0.95 amount+reference strategy reconcile the SAME-AMOUNT submitted INV-B
        (another member's, from a real SEPA batch) when the description names the
        cancelled INV-A. Contradictory evidence is a CHOICE for staff: the line must
        stay unreconciled, with nothing booked against either invoice."""
        cancelled = self._cancelled("TwinCancel", 33.0)
        other = self._make_member_with_invoice(first_name="TwinOther", grand_total=33.0)
        self._make_batch([other])
        bt = self._make_bank_transaction(
            deposit=33.0,
            description=f"INVOICE {cancelled['invoice'].name}",
            reference_number=other["invoice"].name,
        )
        # Premise: without the INVOICE text, INV-B IS what the matcher would book.
        premise = self.mgr.match_by_amount_and_reference(self._txn_dict(bt))
        self.assertEqual(premise["reference"], other["invoice"].name)
        self.assertGreaterEqual(premise["confidence"], self.mgr.match_threshold)

        self.assertFalse(self.mgr.match_transaction(self._txn_dict(bt)))
        self.assertEqual(self._payment_entries_for(other["invoice"].name), [])
        self.assertEqual(self._payment_entries_for(cancelled["invoice"].name), [])
        bt.reload()
        self.assertNotEqual(bt.custom_processing_status, "Fully Reconciled")
        self.assertEqual(len(self._refusal_comments(bt)), 1)

    def test_control_the_same_other_invoice_reconciles_without_the_cancelled_name(self):
        """Control for the test above: same fixture shape, description does not name
        the cancelled invoice, so INV-B DOES reconcile. Proves the refusal above is
        about the named cancelled invoice and not about this fixture."""
        _cancelled = self._cancelled("TwinCtlC", 34.0)
        other = self._make_member_with_invoice(first_name="TwinCtlO", grand_total=34.0)
        self._make_batch([other])
        bt = self._make_bank_transaction(
            deposit=34.0, description="SEPA collection", reference_number=other["invoice"].name
        )
        self.assertTrue(self.mgr.match_transaction(self._txn_dict(bt)))
        self.assertTrue(self._payment_entries_for(other["invoice"].name))


class TestFuzzyAndMemberInvoices(BTRBase):
    def test_fuzzy_matches_member_name_in_description(self):
        it = self._make_member_with_invoice(first_name="Fuzzylonglastname", grand_total=77.0)
        # Invoice must be Unpaid/Overdue with outstanding == amount and si.member set.
        frappe.db.set_value(
            "Sales Invoice",
            it["invoice"].name,
            {"status": "Unpaid", "outstanding_amount": 77.0},
            update_modified=False,
        )
        full_name = it["member"].full_name
        match = self.mgr.fuzzy_match_member_name(full_name.upper(), 77.0)
        self.assertIsNotNone(match)
        self.assertEqual(match["type"], "invoice")
        self.assertEqual(match["reference"], it["invoice"].name)
        # confidence is score * 0.9, score == 1.0 for exact name
        self.assertLessEqual(match["confidence"], 0.9)

    def test_fuzzy_no_match_for_unrelated_description(self):
        it = self._make_member_with_invoice(first_name="UniqueXyzzy", grand_total=88.0)
        frappe.db.set_value(
            "Sales Invoice",
            it["invoice"].name,
            {"status": "Unpaid", "outstanding_amount": 88.0},
            update_modified=False,
        )
        self.assertIsNone(self.mgr.fuzzy_match_member_name("ZZZZZ COMPLETELY DIFFERENT", 88.0))

    def test_get_member_unpaid_invoices_returns_match(self):
        it = self._make_member_with_invoice(first_name="UnpaidLook", grand_total=63.0)
        frappe.db.set_value(
            "Sales Invoice",
            it["invoice"].name,
            {"status": "Unpaid", "outstanding_amount": 63.0},
            update_modified=False,
        )
        result = self.mgr.get_member_unpaid_invoices(it["member"].name, 63.0)
        self.assertIn(it["invoice"].name, result)

    def test_get_member_unpaid_invoices_amount_mismatch_empty(self):
        it = self._make_member_with_invoice(first_name="UnpaidNo", grand_total=63.0)
        frappe.db.set_value(
            "Sales Invoice",
            it["invoice"].name,
            {"status": "Unpaid", "outstanding_amount": 63.0},
            update_modified=False,
        )
        self.assertEqual(self.mgr.get_member_unpaid_invoices(it["member"].name, 999.0), [])


# =============================================================================
# match_transaction (best-match selection) + create_reconciliation
# =============================================================================
class TestMatchTransactionAndReconcile(BTRBase):
    def test_match_transaction_invoice_match_reconciles(self):
        """End-to-end happy path via the amount+reference (invoice) strategy:
        no BATCH- token in the description, so the highest-confidence match is the
        0.95 invoice match, which reconciles to a real Payment Entry."""
        it = self._make_member_with_invoice(first_name="MatchTxn", grand_total=30.0)
        self._make_batch([it])
        bt = self._make_bank_transaction(
            deposit=30.0,
            description="SEPA collection",
            reference_number=it["invoice"].name,
            date=today(),
        )
        result = self.mgr.match_transaction(self._txn_dict(bt))
        self.assertTrue(result)
        bt.reload()
        self.assertEqual(bt.custom_processing_status, "Fully Reconciled")
        # A submitted payment entry referencing the invoice should now exist.
        refs = frappe.get_all(
            "Payment Entry Reference",
            filters={"reference_name": it["invoice"].name, "reference_doctype": "Sales Invoice"},
            fields=["parent"],
        )
        self.assertTrue(refs, "payment entry should reference the invoice")

    def test_deposit_larger_than_the_invoice_stays_unreconciled(self):
        """A description-only match whose deposit exceeds the invoice must FAIL LOUDLY.

        match_by_description returns confidence 0.90 on nothing more than an invoice
        number appearing in the text - it never compares amounts. So this deposit has
        no established relationship to this invoice beyond a string. The correct
        outcome is a ValidationError, caught by create_reconciliation and surfaced as
        Unreconciled, where an operator sees it.

        The refusal is now create_payment_entry_from_transaction's OWN guard rather
        than ERPNext's incidental over-allocation check, so the message names the
        deposit, the invoice and both figures - which is what reaches the operator, via
        the Comment _mark_transaction_unreconciled writes on the Bank Transaction.

        This is the regression guard for a design decision: PaymentEntryCreationService
        can now record cash above the outstanding as an unallocated credit, but ONLY
        for callers that opt in via cash_received. This caller must never opt in. If it
        did, the entry would submit, the excess would become an untraceable credit on
        whichever customer the string matched, and the transaction would be stamped
        Reconciled - removing it from the sweep pool permanently, since
        reconcile_bank_transactions only selects Pending rows.

        Nothing pinned this before, so the silent-success version passed every test.
        """
        it = self._make_member_with_invoice(first_name="BTROver", grand_total=30.0)
        bt = self._make_bank_transaction(
            deposit=500.0,
            description=f"INVOICE {it['invoice'].name}",
            reference_number="NO-BATCH-TOKEN",
            date=today(),
        )

        # The refusal is SUPPOSED to log: the reconciler records the ValidationError
        # before marking the transaction Unreconciled. Declaring it here follows the
        # file's convention and pins the exception path more tightly than the status
        # alone - without it the harness warns, and under
        # VERENIGINGEN_FAIL_ON_ERROR_LOG=1 this test would fail for succeeding.
        self.expectErrorLog("Payment Entry Validation")

        self.mgr.match_transaction(self._txn_dict(bt))

        bt.reload()
        # "Unreconciled" specifically, not merely "not Reconciled": that status is set
        # by _mark_transaction_unreconciled in the exception handler, so it proves the
        # match fired and the over-allocation was REFUSED. A test asserting only
        # "not Reconciled" would also pass if the description never matched at all,
        # pinning nothing.
        self.assertEqual(
            bt.custom_processing_status,
            "Reconciliation Failed",
            "a 500.00 deposit was reconciled against a 30.00 invoice matched only by "
            "an invoice number in the description",
        )
        submitted = frappe.get_all(
            "Payment Entry Reference",
            filters={"reference_name": it["invoice"].name, "reference_doctype": "Sales Invoice"},
            fields=["parent"],
        )
        submitted = [r for r in submitted if frappe.db.get_value("Payment Entry", r.parent, "docstatus") == 1]
        self.assertFalse(submitted, "no Payment Entry should have been booked for this match")

        # The operator's only view of this is the Comment on the Bank Transaction, so
        # the reason has to be legible there. ERPNext's own message ("Row #1: Allocated
        # Amount cannot be greater than outstanding amount") names neither the deposit
        # nor the invoice, and this assertion is what distinguishes the explicit guard
        # from that incidental refusal.
        comments = frappe.get_all(
            "Comment",
            filters={"reference_doctype": "Bank Transaction", "reference_name": bt.name},
            fields=["content"],
        )
        blob = " ".join(c.content or "" for c in comments)
        self.assertIn(it["invoice"].name, blob)
        self.assertIn("500", blob, "the comment must name the deposit that was refused")
        self.assertIn("30", blob, "the comment must name the outstanding it exceeded")

    def test_deposit_below_the_invoice_still_reconciles_as_partial_payment(self):
        """The guard bounds only the ABOVE case.

        A deposit smaller than the outstanding is a legitimate partial payment: the
        cash arrived, all of it is allocated to the invoice, and nothing is invented.
        Without this test the over-deposit guard could be tightened into an
        equality check and silently stop reconciling every partial payment - a
        regression the suite would otherwise report as "still green".
        """
        it = self._make_member_with_invoice(first_name="BTRPartial", grand_total=80.0)
        bt = self._make_bank_transaction(
            deposit=30.0,
            description=f"INVOICE {it['invoice'].name}",
            reference_number="NO-BATCH-TOKEN",
            date=today(),
        )

        self.mgr.match_transaction(self._txn_dict(bt))

        bt.reload()
        self.assertEqual(bt.custom_processing_status, "Fully Reconciled")
        refs = frappe.get_all(
            "Payment Entry Reference",
            filters={"reference_name": it["invoice"].name, "reference_doctype": "Sales Invoice"},
            fields=["parent", "allocated_amount"],
        )
        refs = [r for r in refs if frappe.db.get_value("Payment Entry", r.parent, "docstatus") == 1]
        self.assertEqual(len(refs), 1)
        self.assertAlmostEqual(float(refs[0].allocated_amount), 30.0, places=2)
        # The invoice keeps the remainder outstanding - a partial payment, not a
        # settlement.
        it["invoice"].reload()
        self.assertAlmostEqual(float(it["invoice"].outstanding_amount), 50.0, places=2)

    def test_batch_type_reconciliation_bug(self):
        """Regression (FIXED): create_reconciliation now branches on type 'batch'
        and reconciles each invoice in the Direct Debit Batch (via
        create_payment_entries_from_batch) instead of passing the batch name to the
        invoice-only payment service. A perfect (confidence 1.0) batch-reference
        match therefore reconciles. (Former bug: it treated 'batch' like 'invoice'
        and passed the batch name as an invoice name, marking the txn Unreconciled.)
        """
        # Pin a per-test-unique invoice naming_series. create_payment_entries_from_batch
        # has an idempotency guard (_invoice_has_submitted_payment_entry) that skips a
        # batch row whose invoice already has a SUBMITTED Payment Entry. The default
        # Sales Invoice series (ACC-SINV-.YYYY.-) draws its counter from the shared
        # ``tabSeries`` row, so under 8 parallel CI shards two shards can mint the SAME
        # invoice name; if a sibling already booked a PE against that name, OUR row is
        # wrongly skipped -> no PE booked -> allocated_total != deposit_total -> the
        # reconciliation gate returns False (the observed ``ok is False``). A unique
        # series gives this invoice a globally-collision-free name, so the idempotency
        # guard can only ever see THIS test's (initially PE-free) invoice.
        unique_series = f"BTRSINV-{frappe.generate_hash(length=8).upper()}-.#####"
        it = self._make_member_with_invoice(
            first_name="BatchBug", grand_total=30.0, naming_series=unique_series
        )
        batch = self._make_batch([it])
        # Pin the bank-transaction deposit to the batch total the PRODUCTION code
        # actually compares against. create_reconciliation gates "Reconciled" on
        # ``sum(pe.paid_amount) == bank_trans.deposit`` (exact equality). The batch
        # controller's calculate_totals() recomputes total_amount from the persisted
        # child rows on save, so the authoritative figure is the RELOADED batch
        # total — not the value assigned before insert. Sourcing the deposit from
        # the reloaded batch (and each booked Payment Entry from that same row
        # amount) keeps the two sides of the equality gate provably identical
        # regardless of any cross-shard currency/rounding pollution of the shared
        # Direct Debit Batch pool.
        batch.reload()
        deposit = batch.total_amount
        bt = self._make_bank_transaction(deposit=deposit, date=today(), bank_account=self._eur_bank_account)
        match = {
            "type": "batch",
            "reference": batch.name,
            "confidence": 1.0,
            "match_reason": "exact batch ref",
        }
        ok = self.mgr.create_reconciliation(self._txn_dict(bt), match)
        self.assertTrue(ok)
        bt.reload()
        self.assertEqual(bt.custom_processing_status, "Fully Reconciled")
        # Meaningful side effect of the fixed batch branch: a submitted Payment
        # Entry now references the batch's invoice (the former bug booked nothing
        # and left the transaction Unreconciled).
        refs = frappe.get_all(
            "Payment Entry Reference",
            filters={
                "reference_doctype": "Sales Invoice",
                "reference_name": it["invoice"].name,
                "docstatus": 1,
            },
            fields=["parent"],
        )
        self.assertTrue(refs, "batch reconciliation should book a Payment Entry for the invoice")

    # --- #560: a sub-threshold best match must leave a trace -----------------------

    NEAR_MISS_MARKER = "Near-miss reconciliation candidate"

    def _near_miss_comments(self, bt):
        return [
            c.content
            for c in frappe.get_all(
                "Comment",
                filters={
                    "reference_doctype": "Bank Transaction",
                    "reference_name": bt.name,
                    "comment_type": "Comment",
                    "content": ["like", f"%{self.NEAR_MISS_MARKER}%"],
                },
                fields=["content"],
            )
        ]

    def test_sub_threshold_match_leaves_a_comment_naming_the_candidate(self):
        it, bt = self._near_miss_fixture("NearMissOne", 61.0)
        txn = self._txn_dict(bt)
        # Guard the premise: the best candidate really is the fuzzy one, below threshold.
        candidate = self.mgr.match_by_description(txn)
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate["reference"], it["invoice"].name)
        self.assertLess(candidate["confidence"], self.mgr.match_threshold)

        self.assertFalse(self.mgr.match_transaction(txn))

        comments = self._near_miss_comments(bt)
        self.assertEqual(len(comments), 1)
        content = comments[0]
        self.assertIn(it["invoice"].name, content)
        self.assertIn(candidate["match_reason"], content)
        self.assertIn(f"{candidate['confidence']:.2f}", content)
        self.assertIn(f"{self.mgr.match_threshold:.2f}", content)
        # Still unallocated and still in the pool: this is a trace, not a terminal outcome.
        bt.reload()
        self.assertEqual(flt(bt.unallocated_amount), flt(bt.deposit))
        self.assertNotEqual(bt.custom_processing_status, "Reconciliation Failed")

    def test_repeated_runs_do_not_repeat_an_identical_near_miss_comment(self):
        """reconcile_bank_transactions is a daily job over every still-Pending draft."""
        _it, bt = self._near_miss_fixture("NearMissTwo", 62.0)
        txn = self._txn_dict(bt)
        for _ in range(3):
            self.assertFalse(self.mgr.match_transaction(txn))
        self.assertEqual(len(self._near_miss_comments(bt)), 1)

    def test_a_changed_near_miss_is_recorded_again(self):
        """Dedupe is on content, not on 'ever commented': a different candidate or
        confidence is new information."""
        _it, bt = self._near_miss_fixture("NearMissThree", 63.0)
        txn = self._txn_dict(bt)
        self.assertFalse(self.mgr.match_transaction(txn))
        other = self._make_member_with_invoice(first_name="NearMissOther", grand_total=63.0)
        frappe.db.set_value(
            "Sales Invoice",
            other["invoice"].name,
            {"status": "Unpaid", "outstanding_amount": 63.0},
            update_modified=False,
        )
        # The other member's name, damaged the same way (still sub-threshold): the best
        # candidate is now a different invoice.
        txn["description"] = other["member"].full_name.upper()[:-5] + "QXQXQ"
        self.assertFalse(self.mgr.match_transaction(txn))
        comments = self._near_miss_comments(bt)
        self.assertEqual(len(comments), 2)
        self.assertIn(other["invoice"].name, " ".join(comments))

    def test_alternating_near_misses_are_recorded_once_each(self):
        """A, B, A, A: the A comment already exists, so only A and B are written. Dedupe
        compares against EVERY earlier near-miss comment, not just the newest."""
        _it, bt = self._near_miss_fixture("NearMissAlt", 64.0)
        txn_a = self._txn_dict(bt)
        other = self._make_member_with_invoice(first_name="NearMissAltB", grand_total=64.0)
        frappe.db.set_value(
            "Sales Invoice",
            other["invoice"].name,
            {"status": "Unpaid", "outstanding_amount": 64.0},
            update_modified=False,
        )
        txn_b = dict(txn_a, description=other["member"].full_name.upper()[:-5] + "QXQXQ")
        for txn in (txn_a, txn_b, txn_a, txn_a):
            self.assertFalse(self.mgr.match_transaction(txn))
        self.assertEqual(len(self._near_miss_comments(bt)), 2)

    def test_near_miss_with_html_special_characters_is_still_deduplicated(self):
        """Comment.validate sanitises content ('&' -> '&amp;'), so the stored text never
        equals the freshly built text; the comparison must allow for that."""
        _it, bt = self._near_miss_fixture("NearMissEsc", 65.0)
        txn = self._txn_dict(bt)
        match = {
            "type": "invoice",
            "reference": "SINV-X",
            "confidence": 0.7,
            "match_reason": "Name match: A & B <C> (score: 0.78)",
        }
        for _ in range(2):
            self.mgr._record_near_miss(txn, match)
        self.assertEqual(len(self._near_miss_comments(bt)), 1)

    def test_above_threshold_match_reconciles_and_writes_no_near_miss_comment(self):
        """Control: the trace is only for refusals."""
        it = self._make_member_with_invoice(first_name="NearMissCtl", grand_total=31.0)
        self._make_batch([it])
        bt = self._make_bank_transaction(
            deposit=31.0,
            description="SEPA collection",
            reference_number=it["invoice"].name,
            date=today(),
        )
        self.assertTrue(self.mgr.match_transaction(self._txn_dict(bt)))
        self.assertEqual(self._near_miss_comments(bt), [])

    def test_no_candidate_writes_no_near_miss_comment(self):
        bt = self._make_bank_transaction(
            deposit=123457.0, description="totally unmatched", reference_number="NOPE"
        )
        self.assertFalse(self.mgr.match_transaction(self._txn_dict(bt)))
        self.assertEqual(self._near_miss_comments(bt), [])

    def test_match_transaction_no_match_returns_false(self):
        bt = self._make_bank_transaction(
            deposit=123456.0, description="totally unmatched", reference_number="NOPE"
        )
        self.assertFalse(self.mgr.match_transaction(self._txn_dict(bt)))

    def test_create_reconciliation_invoice_creates_payment_entry(self):
        it = self._make_member_with_invoice(first_name="ReconInv", grand_total=40.0)
        bt = self._make_bank_transaction(deposit=40.0, reference_number="REF-RECON", date=today())
        match = {
            "type": "invoice",
            "reference": it["invoice"].name,
            "confidence": 0.95,
            "match_reason": "test invoice match",
        }
        ok = self.mgr.create_reconciliation(self._txn_dict(bt), match)
        self.assertTrue(ok)
        bt.reload()
        self.assertEqual(bt.custom_processing_status, "Fully Reconciled")
        # Assert via Payment Entry Reference on the invoice (the service links the
        # PE to the invoice; it does NOT populate a custom_bank_transaction field
        # from this code path).
        refs = frappe.get_all(
            "Payment Entry Reference",
            filters={"reference_name": it["invoice"].name, "reference_doctype": "Sales Invoice"},
            fields=["parent", "allocated_amount"],
        )
        self.assertTrue(refs, "a payment entry referencing the invoice should exist")
        self.assertEqual(flt(refs[0]["allocated_amount"]), 40.0)

    def test_create_reconciliation_multiple_flags_pending(self):
        it = self._make_member_with_invoice(first_name="ReconMulti", grand_total=25.0)
        bt = self._make_bank_transaction(deposit=25.0, date=today())
        match = {
            "type": "multiple",
            "matches": [{"invoice": it["invoice"].name}, {"invoice": "X"}],
            "confidence": 0.7,
            "match_reason": "ambiguous",
        }
        ok = self.mgr.create_reconciliation(self._txn_dict(bt), match)
        self.assertFalse(ok)
        bt.reload()
        self.assertEqual(bt.status, "Pending")

    def test_create_reconciliation_bad_invoice_marks_unreconciled(self):
        bt = self._make_bank_transaction(deposit=40.0, date=today())
        match = {
            "type": "invoice",
            "reference": "SINV-DOES-NOT-EXIST-XYZ",
            "confidence": 0.95,
            "match_reason": "bad ref",
        }
        ok = self.mgr.create_reconciliation(self._txn_dict(bt), match)
        self.assertFalse(ok)
        bt.reload()
        self.assertEqual(bt.custom_processing_status, "Reconciliation Failed")


# =============================================================================
# _mark_transaction_unreconciled
# =============================================================================
class TestMarkUnreconciled(BTRBase):
    def test_marks_status_unreconciled_with_comment(self):
        bt = self._make_bank_transaction(deposit=10.0, date=today())
        self.mgr._mark_transaction_unreconciled({"name": bt.name}, "because reasons")
        bt.reload()
        self.assertEqual(bt.custom_processing_status, "Reconciliation Failed")
        comments = frappe.get_all(
            "Comment",
            filters={"reference_doctype": "Bank Transaction", "reference_name": bt.name},
            fields=["content"],
        )
        self.assertTrue(any("because reasons" in (c.get("content") or "") for c in comments))


# =============================================================================
# _batch_fetch_invoice_data
# =============================================================================
class TestBatchFetchInvoiceData(BTRBase):
    def test_empty_input_returns_empty(self):
        self.assertEqual(self.mgr._batch_fetch_invoice_data([]), {})

    def test_all_none_returns_empty(self):
        self.assertEqual(self.mgr._batch_fetch_invoice_data([None, None]), {})

    def test_fetches_existing_invoices(self):
        it = self._make_member_with_invoice(first_name="BatchFetch", grand_total=51.0)
        out = self.mgr._batch_fetch_invoice_data([it["invoice"].name, None, "SINV-NOPE"])
        self.assertIn(it["invoice"].name, out)
        self.assertEqual(flt(out[it["invoice"].name].grand_total), 51.0)
        self.assertNotIn("SINV-NOPE", out)


# =============================================================================
# Mollie payment processed tracking
# =============================================================================
class TestMolliePaymentTracking(BTRBase):
    def test_unprocessed_payment_is_false(self):
        pid = f"tr_{frappe.generate_hash(length=10)}"
        self.assertFalse(self.mgr._is_mollie_payment_processed(pid))

    def test_mark_then_is_processed_in_memory(self):
        pid = f"tr_{frappe.generate_hash(length=10)}"
        self.mgr._mark_mollie_payment_processed(pid)
        self.assertTrue(self.mgr._is_mollie_payment_processed(pid))

    def test_db_dedup_field_not_wired(self):
        """Regression (FIXED): custom_mollie_payment_id is now registered as a
        Custom Field on Payment Entry (via the app's custom_field fixture), so doc
        writes to it persist and _is_mollie_payment_processed can detect a
        previously-processed payment from the DB. A submitted PE carrying the id
        makes a fresh manager report it processed."""
        it = self._make_member_with_invoice(first_name="MollieProc", grand_total=25.0)
        pid = f"tr_{frappe.generate_hash(length=10)}"
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

        inv = frappe.get_doc("Sales Invoice", it["invoice"].name)
        pe = get_payment_entry(dt="Sales Invoice", dn=inv.name, party_amount=25.0)
        pe.reference_no = pid
        pe.reference_date = today()
        pe.mode_of_payment = "Mollie"
        pe.custom_mollie_payment_id = pid
        pe.insert()
        pe.submit()
        fresh = PaymentReconciliationManager()
        self.assertTrue(fresh._is_mollie_payment_processed(pid))


# =============================================================================
# _get_payment_processing_fees_account
# =============================================================================
class TestFeesAccount(BTRBase):
    def _make_fees_pattern_account(self):
        """Factory helper: create an Account whose name matches a fee pattern."""
        company = self.company
        parent = frappe.db.get_value(
            "Account", {"company": company, "is_group": 1, "root_type": "Expense"}, "name"
        ) or frappe.db.get_value("Account", {"company": company, "is_group": 1, "root_type": "Asset"}, "name")
        acc = frappe.new_doc("Account")
        acc.account_name = f"Payment Processing Fees {frappe.generate_hash(length=5)}"
        acc.company = company
        acc.parent_account = parent
        acc.account_currency = "EUR"
        acc.insert(ignore_permissions=True)
        return acc.name

    def test_resolves_pattern_named_account(self):
        # With no Mollie fees account configured, the method searches for an
        # account whose name matches known fee patterns. Create one and assert it
        # is selected (the pattern-search branch).
        #
        # Determinism: get_fees_account_optional() (an env/config accessor) short-
        # circuits the pattern branch when a site, e.g. veg11, already has a Mollie
        # fees account configured. Patch that config boundary to None so the
        # pattern-search branch is always reached, regardless of site state.
        self._make_fees_pattern_account()
        with patch.object(self.mgr.config, "get_fees_account_optional", return_value=None):
            resolved = self.mgr._get_payment_processing_fees_account()
        self.assertTrue(frappe.db.exists("Account", resolved))
        self.assertIn("Payment Processing Fees", frappe.db.get_value("Account", resolved, "account_name"))

    def test_throws_when_no_account_available(self):
        # No fees account configured and no pattern-named account -> the method
        # throws. (#461: the method used to also fall back to any leaf Account
        # with account_type=="Expense" -- not a valid Account.account_type value,
        # so that branch could never resolve on any site and has been removed;
        # the throw is now unconditional once the remaining check below and the
        # patched config accessor are satisfied.)
        #
        # Determinism: patch the config accessor (env/config boundary) so the
        # configured-fees-account short-circuit never fires, regardless of site.
        if frappe.db.get_value("Account", {"account_name": ["like", "%Payment Processing Fees%"]}, "name"):
            self.skipTest("A pattern-named fees account already exists on this site")
        with patch.object(self.mgr.config, "get_fees_account_optional", return_value=None):
            with self.assertRaises(frappe.ValidationError):
                self.mgr._get_payment_processing_fees_account()


# =============================================================================
# match_mollie_settlement (early-return branches only; no live Mollie API)
# =============================================================================
class TestMatchMollieSettlementEarlyReturns(BTRBase):
    """Each early return states its OWN Mollie Settings precondition (#548).

    These three depended on ambient `Mollie Settings` state: the first had no setup
    at all, and the other two wrote the field and restored it to `None` rather than
    to its previous value.

    What that actually cost is NOT what #548 and an earlier version of this
    docstring said. The claim was that the first test passed only because its
    neighbours left the field `None`, making a correct restore a breaking change.
    Measured on develop, with `mollie_bank_account` pre-set to `_Test Bank - _TC`
    and only that test run: it PASSES. The real defect is a wrong target -- it exits
    at the Bank-Account-membership gate, not at the `get_bank_account_gl()`
    ValidationError branch its comment names, so it was exercising a branch it did
    not claim to and would have kept passing if that branch broke.

    `provisioned_mollie_settings` sets what each test needs and restores the
    original, so each now reaches the branch it names.
    """

    def test_returns_none_when_no_mollie_bank_account_configured(self):
        # Says its own precondition instead of inheriting a neighbour's teardown:
        # with no bank account configured, get_bank_account_gl throws
        # ValidationError and match_mollie_settlement returns None.
        bt = self._make_bank_transaction(deposit=100.0, description="mollie settlement payout", date=today())
        with provisioned_mollie_settings(commits=False, mollie_bank_account=""):
            self.assertIsNone(self.mgr.match_mollie_settlement(self._txn_dict(bt)))

    def test_returns_none_for_non_mollie_keyword_when_account_set(self):
        # A configured account that DOES match the transaction, but a description
        # without any mollie keyword -> still None, via the keyword branch.
        with provisioned_mollie_settings(commits=False) as accounts:
            bt = self._make_bank_transaction(
                deposit=100.0,
                description="ordinary deposit no keyword",
                date=today(),
                bank_account=None,
            )
            txn = self._txn_dict(bt)
            # The gate compares Bank Account docnames, not GL account names (#523),
            # so this has to be the Bank Account. With the GL name here the call
            # would return None at the ACCOUNT gate and this test would pass
            # without ever reaching the keyword branch it exists to exercise.
            txn["bank_account"] = accounts["bank_account_doc"]
            self.assertIsNone(self.mgr.match_mollie_settlement(txn))

    def test_returns_none_for_account_mismatch(self):
        # Configured and coherent, but the transaction is on a different Bank
        # Account. Previously this relied on ambient settings, so it could return
        # None at the "nothing configured" branch instead of the mismatch branch.
        bt = self._make_bank_transaction(deposit=100.0, description="mollie settlement", date=today())
        txn = self._txn_dict(bt)
        txn["bank_account"] = "SOME-OTHER-BANK-ACCOUNT"
        with provisioned_mollie_settings(commits=False) as accounts:
            self.assertNotEqual(
                txn["bank_account"],
                accounts["bank_account_doc"],
                "staging: the transaction must be on a DIFFERENT Bank Account",
            )
            self.assertIsNone(self.mgr.match_mollie_settlement(txn))


# =============================================================================
# reconcile_bank_transactions (whitelist) summary structure
# =============================================================================
class TestReconcileBankTransactions(BTRBase):
    def test_returns_summary_structure(self):
        result = self.mgr.reconcile_bank_transactions()
        for key in ("total_transactions", "matched", "unmatched"):
            self.assertIn(key, result)
        self.assertEqual(result["unmatched"], result["total_transactions"] - result["matched"])

    def test_filters_by_bank_account_unknown_returns_zero(self):
        result = self.mgr.reconcile_bank_transactions(bank_account="NO-SUCH-ACCOUNT-XYZ")
        self.assertEqual(result["total_transactions"], 0)
        self.assertEqual(result["matched"], 0)

    def test_module_level_reconcile_acquires_lock(self):
        # The module-level function wraps the manager with an advisory lock.
        result = btr.reconcile_bank_transactions(bank_account="NO-SUCH-ACCOUNT-XYZ")
        self.assertIsNotNone(result)
        self.assertEqual(result["total_transactions"], 0)


# =============================================================================
# get_reconciliation_summary (whitelist)
# =============================================================================
class TestReconciliationSummary(BTRBase):
    def test_summary_structure_and_rate(self):
        result = btr.get_reconciliation_summary()
        for key in ("total_transactions", "reconciled", "pending", "unmatched", "reconciliation_rate"):
            self.assertIn(key, result)
        if result["total_transactions"] == 0:
            self.assertEqual(result["reconciliation_rate"], 0)
        else:
            self.assertGreaterEqual(result["reconciliation_rate"], 0)

    def test_summary_counts_reconciled_transaction(self):
        # Side effect: a Reconciled transaction must exist for this date range.
        bt = self._make_bank_transaction(deposit=10.0, date=today())
        # A draft's reconciled state is the pool's marker; ERPNext keeps its status "Pending" (#2082).
        bt.db_set("custom_processing_status", "Fully Reconciled", update_modified=False)
        result = btr.get_reconciliation_summary(from_date=today(), to_date=today())
        self.assertGreaterEqual(result["reconciled"], 1)
        self.assertGreaterEqual(result["total_transactions"], 1)
        self.assertGreater(result["reconciliation_rate"], 0)


# =============================================================================
# Module-level SEPA return handlers
# =============================================================================
class TestSepaReturnHandlers(BTRBase):
    def test_mark_payment_successful_adds_comment(self):
        it = self._make_member_with_invoice(first_name="MarkSuccess", grand_total=25.0)
        frappe.db.set_value("Sales Invoice", it["invoice"].name, "status", "Unpaid", update_modified=False)
        btr.mark_payment_successful(build_end_to_end_id(it["invoice"].name))
        comments = frappe.get_all(
            "Comment",
            filters={"reference_doctype": "Sales Invoice", "reference_name": it["invoice"].name},
            fields=["content"],
        )
        self.assertTrue(any("SEPA payment accepted" in (c.get("content") or "") for c in comments))

    def test_mark_payment_successful_bad_e2e_noop(self):
        # No "INV-" prefix -> not an id this app wrote -> returns without error.
        self.assertIsNone(btr.mark_payment_successful("GARBAGE-ID"))

    def test_handle_payment_rejection_bad_e2e_noop(self):
        # Malformed end-to-end id returns early (no retry scheduled, no crash).
        self.assertIsNone(btr.handle_payment_rejection("NO-PREFIX", "AM04", "reason"))


# =============================================================================
# create_payment_entries_from_batch — F2 (skip failed rows), F3 (idempotency),
# S2 (conditional Reconciled)
# =============================================================================
class TestBatchReconciliationGuards(BTRBase):
    def _submitted_pe_count_for(self, invoice_name):
        return frappe.db.count(
            "Payment Entry Reference",
            {"reference_doctype": "Sales Invoice", "reference_name": invoice_name, "docstatus": 1},
        )

    def test_failed_row_is_not_booked(self):
        """F2: a bank-rejected (status='Failed') batch row must NOT produce a
        Payment Entry — booking it would overstate cash and mark an unpaid invoice
        as paid."""
        ok_it = self._make_member_with_invoice(first_name="GuardOK", grand_total=30.0)
        failed_it = self._make_member_with_invoice(first_name="GuardFail", grand_total=20.0)
        batch = self._make_batch([ok_it, failed_it], row_status=["Successful", "Failed"])
        bt = self._make_bank_transaction(deposit=30.0, date=today())

        created = self.mgr.create_payment_entries_from_batch(bt, batch.name)

        # Only the collected row is booked.
        self.assertEqual(len(created), 1)
        self.assertEqual(self._submitted_pe_count_for(ok_it["invoice"].name), 1)
        self.assertEqual(
            self._submitted_pe_count_for(failed_it["invoice"].name),
            0,
            "a Failed batch row must not be booked",
        )
        # The Failed invoice stays unpaid.
        failed_inv = frappe.get_doc("Sales Invoice", failed_it["invoice"].name)
        self.assertIn(failed_inv.status, ["Unpaid", "Overdue"])

    def test_rolled_back_batch_is_not_booked(self):
        """#3074: money matched to a Rolled Back batch is reconciled by hand. Rows are
        Successful (collectable) and the Bank Transaction is real, so a missing guard
        books a Payment Entry."""
        it = self._make_member_with_invoice(first_name="GuardRolled", grand_total=25.0)
        batch = self._make_batch([it], status="Rolled Back", row_status="Successful")
        bt = self._make_bank_transaction(deposit=25.0, date=today())
        before = frappe.db.count("Payment Entry")

        with self.assertRaises(frappe.ValidationError) as ctx:
            self.mgr.create_payment_entries_from_batch(bt, batch.name)

        self.assertIn("rolled back", str(ctx.exception))
        self.assertEqual(frappe.db.count("Payment Entry"), before)
        self.assertEqual(self._submitted_pe_count_for(it["invoice"].name), 0)

    def test_pending_row_is_not_booked(self):
        """F2: a not-yet-collected (status='Pending') row is also skipped."""
        it = self._make_member_with_invoice(first_name="GuardPend", grand_total=15.0)
        batch = self._make_batch([it], row_status="Pending")
        bt = self._make_bank_transaction(deposit=15.0, date=today())

        created = self.mgr.create_payment_entries_from_batch(bt, batch.name)

        self.assertEqual(created, [])
        self.assertEqual(self._submitted_pe_count_for(it["invoice"].name), 0)

    def test_rerun_does_not_duplicate_payment_entries(self):
        """F3: re-running batch reconciliation must not create a second Payment
        Entry for an already-booked invoice (idempotency)."""
        it = self._make_member_with_invoice(first_name="GuardDup", grand_total=33.0)
        batch = self._make_batch([it], row_status="Successful")
        bt = self._make_bank_transaction(deposit=33.0, date=today())

        first = self.mgr.create_payment_entries_from_batch(bt, batch.name)
        self.assertEqual(len(first), 1)

        second = self.mgr.create_payment_entries_from_batch(bt, batch.name)
        self.assertEqual(second, [], "re-run must not create duplicate PEs")
        self.assertEqual(
            self._submitted_pe_count_for(it["invoice"].name),
            1,
            "exactly one submitted PE should reference the invoice after a re-run",
        )

    def test_partial_collection_leaves_transaction_unreconciled(self):
        """S2: when failed rows mean the booked total is short of the deposit, the
        bank transaction is left Unreconciled (not falsely Reconciled) so an
        operator sees the discrepancy."""
        ok_it = self._make_member_with_invoice(first_name="GuardPart1", grand_total=30.0)
        failed_it = self._make_member_with_invoice(first_name="GuardPart2", grand_total=20.0)
        batch = self._make_batch([ok_it, failed_it], row_status=["Successful", "Failed"])
        # Deposit reflects the FULL intended batch (50) but only 30 was collected.
        bt = self._make_bank_transaction(deposit=50.0, date=today())
        match = {
            "type": "batch",
            "reference": batch.name,
            "confidence": 1.0,
            "match_reason": "exact batch ref",
        }
        ok = self.mgr.create_reconciliation(self._txn_dict(bt), match)
        self.assertFalse(ok, "partial collection must not report success")
        bt.reload()
        self.assertEqual(bt.custom_processing_status, "Reconciliation Failed", "txn must leave the pool as failed on partial collection")

    def test_full_collection_reconciles(self):
        """S2 happy path: when the booked total matches the deposit, the
        transaction is marked Reconciled."""
        it = self._make_member_with_invoice(first_name="GuardFull", grand_total=44.0)
        batch = self._make_batch([it], row_status="Successful")
        bt = self._make_bank_transaction(deposit=44.0, date=today())
        match = {
            "type": "batch",
            "reference": batch.name,
            "confidence": 1.0,
            "match_reason": "exact batch ref",
        }
        ok = self.mgr.create_reconciliation(self._txn_dict(bt), match)
        self.assertTrue(ok)
        bt.reload()
        self.assertEqual(bt.custom_processing_status, "Fully Reconciled")


# =============================================================================
# process_sepa_return_file (whitelist) + parse_pain002_file stub bug
# =============================================================================
class TestProcessSepaReturnFile(BTRBase):
    def test_unsupported_file_type_throws(self):
        with self.assertRaises(frappe.ValidationError):
            btr.process_sepa_return_file("ignored", file_type="mt940")

    def test_pain002_stub_crashes(self):
        """Regression (FIXED): parse_pain002_file now performs a real (minimal,
        namespace-agnostic) parse of the pain.002 transaction-status blocks and
        returns a list (empty for a document with no TxInfAndSts), so
        process_sepa_return_file iterates safely and returns a structured result
        dict with 'processed'."""
        result = btr.process_sepa_return_file("<Document></Document>", file_type="pain.002")
        self.assertIn("processed", result)

    def test_parse_pain002_namespaced_rjct_and_acsp(self):
        """F6: a realistic NAMESPACED pain.002 with one RJCT (carrying a
        StsRsnInf/Rsn/Cd reason code) and one ACSP block must parse into the
        correct status + reason mapping. The RJCT reason code must come from
        StsRsnInf/Rsn/Cd, NOT from an unrelated <Cd> elsewhere in the block."""
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<Document xmlns="urn:iso:std:iso:20022:tech:xsd:pain.002.001.03">
  <CstmrPmtStsRpt>
    <OrgnlPmtInfAndSts>
      <TxInfAndSts>
        <OrgnlEndToEndId>E2E-INV-001</OrgnlEndToEndId>
        <TxSts>RJCT</TxSts>
        <StsRsnInf>
          <Rsn><Cd>AM04</Cd></Rsn>
          <AddtlInf>Insufficient funds</AddtlInf>
        </StsRsnInf>
        <OrgnlTxRef>
          <PmtTpInf><SvcLvl><Cd>SEPA</Cd></SvcLvl></PmtTpInf>
        </OrgnlTxRef>
      </TxInfAndSts>
      <TxInfAndSts>
        <OrgnlEndToEndId>E2E-INV-002</OrgnlEndToEndId>
        <TxSts>ACSP</TxSts>
      </TxInfAndSts>
    </OrgnlPmtInfAndSts>
  </CstmrPmtStsRpt>
</Document>"""
        rows = btr.parse_pain002_file(xml)
        self.assertEqual(len(rows), 2)
        by_id = {r["end_to_end_id"]: r for r in rows}

        rjct = by_id["E2E-INV-001"]
        self.assertEqual(rjct["status"], "Rejected")
        self.assertEqual(rjct["raw_status"], "RJCT")
        # Reason code is scoped to StsRsnInf/Rsn/Cd — NOT the SvcLvl/Cd="SEPA".
        self.assertEqual(rjct["reason_code"], "AM04")
        self.assertEqual(rjct["reason_text"], "Insufficient funds")

        acsp = by_id["E2E-INV-002"]
        self.assertEqual(acsp["status"], "Accepted")
        self.assertEqual(acsp["raw_status"], "ACSP")

    def test_parse_pain002_malformed_returns_empty_list(self):
        """F6: malformed XML must return [] (so callers iterate safely) rather
        than raising."""
        self.assertEqual(btr.parse_pain002_file("<Document><TxInfAndSts>"), [])


# =============================================================================
# create_reconciliation permission gates (B1 / B2)
# =============================================================================
class TestCreateReconciliationPermissions(BTRBase):
    """Real restricted-user coverage for the two permission guards at the top of
    ``create_reconciliation`` (lines ~495-499):

        if not frappe.has_permission("Bank Transaction", "write"):
            frappe.throw(_("Insufficient permissions to update bank transactions"))
        if not frappe.has_permission("Payment Entry", "create"):
            frappe.throw(_("Insufficient permissions to create payment entries"))

    IMPORTANT (observable behaviour, NOT a raised exception): both ``frappe.throw``
    calls execute inside the method's outer ``try:`` (line ~493), whose
    ``except Exception`` (line ~628) catches the ValidationError, logs it, calls
    ``_mark_transaction_unreconciled`` and returns ``False``. The denial therefore
    surfaces to a caller as ``create_reconciliation(...) is False`` plus a tracking
    Comment on the Bank Transaction whose text names the failing permission — NOT
    as a propagated exception. These tests assert that mutation-sensitive
    observable (the permission-named comment), which is what a caller/operator
    actually sees, rather than a swallowed raise.

    All existing tests run as Administrator (System Manager), so neither guard was
    exercised before.
    """

    def tearDown(self):
        # Restore Administrator BEFORE the base-class rollback so teardown runs
        # with full privileges (the switch to a restricted user is the behaviour
        # under test, confined to the test body).
        frappe.set_user("Administrator")
        super().tearDown()

    # ---- restricted-user / role seeding (factory helpers) ------------------

    def _make_deskless_role_without_perms(self):
        """A desk-access Role carrying ZERO doctype permissions."""
        role_name = f"BTR NoPerm {frappe.generate_hash(length=8)}"
        role = frappe.new_doc("Role")
        role.role_name = role_name
        role.desk_access = 1
        role.insert(ignore_permissions=True)
        return role_name

    def _make_user_with_roles(self, roles):
        """A fresh, enabled User carrying exactly the supplied roles."""
        email = f"btr-restricted-{frappe.generate_hash(length=10)}@example.com"
        user = frappe.new_doc("User")
        user.email = email
        user.first_name = "BTR Restricted"
        user.send_welcome_email = 0
        user.enabled = 1
        for r in roles:
            user.append("roles", {"role": r})
        user.insert(ignore_permissions=True)
        return email

    def _grant_bank_transaction_write(self, role):
        """Grant read+write (but NOT create on Payment Entry) to ``role`` via a
        Custom DocPerm so the user clears the Bank-Transaction gate yet still trips
        the Payment-Entry gate. Custom DocPerm rows are transaction-scoped and roll
        back with the test."""
        from frappe.permissions import add_permission, update_permission_property

        add_permission("Bank Transaction", role, 0)  # sets read=1
        update_permission_property("Bank Transaction", role, 0, "write", 1)

    def _comment_texts(self, bank_transaction_name):
        return [
            (c.get("content") or "")
            for c in frappe.get_all(
                "Comment",
                filters={
                    "reference_doctype": "Bank Transaction",
                    "reference_name": bank_transaction_name,
                },
                fields=["content"],
            )
        ]

    # ---- B1: no Bank Transaction write -------------------------------------

    def test_denied_without_bank_transaction_write(self):
        """B1 (line ~496): a user lacking Bank Transaction WRITE cannot reconcile.
        The refusal surfaces as ``False`` + a 'Insufficient permissions to update
        bank transactions' tracking comment."""
        it = self._make_member_with_invoice(first_name="PermB1", grand_total=30.0)
        bt = self._make_bank_transaction(deposit=30.0, reference_number="PERM-B1", date=today())
        match = {
            "type": "invoice",
            "reference": it["invoice"].name,
            "confidence": 0.95,
            "match_reason": "perm-denied b1",
        }
        role = self._make_deskless_role_without_perms()
        restricted_user = self._make_user_with_roles([role])
        # No pre-check has_permission guard here on purpose. Reading has_permission in
        # the pre-set_user (Administrator) context resolves through the request-local
        # role_permissions/meta cache, which in a shared-process parallel shard can hold
        # a stale answer for the freshly-granted role -- an order-dependent flake (cf.
        # commit 5caed9e8). The guard is also redundant: the gate-496 message asserted
        # below ("Insufficient permissions to update bank transactions") is only reached
        # when the user genuinely lacks Bank Transaction write, which is exactly what a
        # guard would have checked.

        # The caught denial is logged at bank_transaction_reconciliation.py:629, and —
        # because this user ALSO lacks BT write — the unreconciled-marking save fails
        # and logs again at :644. Both are the behaviour under test, not incidental
        # noise, so mark them expected (keeps VERENIGINGEN_FAIL_ON_ERROR_LOG=1 green).
        self.expectErrorLog("Payment Reconciliation", "Transaction Status Update")

        frappe.set_user(restricted_user)
        result = self.mgr.create_reconciliation(self._txn_dict(bt), match)

        self.assertFalse(result, "reconciliation must be refused without Bank Transaction write")
        texts = self._comment_texts(bt.name)
        # Asserts the exact literal thrown at bank_transaction_reconciliation.py:496
        # (kept in sync with prod) — this is what distinguishes gate 496 from 499 and
        # from any downstream failure that would also return False.
        self.assertTrue(
            any("Insufficient permissions to update bank transactions" in t for t in texts),
            f"expected the BT-write denial reason in the tracking comments, got: {texts}",
        )

    # ---- B2: Bank Transaction write but no Payment Entry create ------------

    def test_denied_without_payment_entry_create(self):
        """B2 (line ~499): a user WITH Bank Transaction write but WITHOUT Payment
        Entry CREATE clears the first gate and is refused at the second. The refusal
        surfaces as ``False`` + a 'Insufficient permissions to create payment
        entries' tracking comment, and (since the user can write) the transaction is
        marked Unreconciled."""
        it = self._make_member_with_invoice(first_name="PermB2", grand_total=35.0)
        bt = self._make_bank_transaction(deposit=35.0, reference_number="PERM-B2", date=today())
        match = {
            "type": "invoice",
            "reference": it["invoice"].name,
            "confidence": 0.95,
            "match_reason": "perm-denied b2",
        }
        role = self._make_deskless_role_without_perms()
        self._grant_bank_transaction_write(role)
        restricted_user = self._make_user_with_roles([role])
        # No pre-check has_permission guards here on purpose (see the B1 sibling for the
        # full shard-fragility rationale): reading has_permission in the pre-set_user
        # (Administrator) context is cache-order-fragile across parallel shards. They are
        # also redundant -- reaching the gate-499 message asserted below ("Insufficient
        # permissions to create payment entries") requires PASSING the BT-write gate
        # (proving the user HAS Bank Transaction write) and FAILING Payment Entry create
        # (proving the user LACKS it), and the ``bt.status == "Unreconciled"`` check at
        # the end independently re-proves the write grant. The downstream assertions
        # therefore prove exactly what the guards checked.

        # The caught denial is logged at bank_transaction_reconciliation.py:629. Unlike
        # B1, the unreconciled-marking save SUCCEEDS here (user has BT write), so :644
        # does not fire — only "Payment Reconciliation" is expected.
        self.expectErrorLog("Payment Reconciliation")

        frappe.set_user(restricted_user)
        result = self.mgr.create_reconciliation(self._txn_dict(bt), match)

        self.assertFalse(result, "reconciliation must be refused without Payment Entry create")
        texts = self._comment_texts(bt.name)
        # Asserts the exact literal thrown at bank_transaction_reconciliation.py:499
        # (kept in sync with prod) — distinguishes gate 499 from gate 496 above.
        self.assertTrue(
            any("Insufficient permissions to create payment entries" in t for t in texts),
            f"expected the PE-create denial reason in the tracking comments, got: {texts}",
        )
        # The user can write the Bank Transaction, so the refusal leaves it Unreconciled.
        bt.reload()
        self.assertEqual(bt.custom_processing_status, "Reconciliation Failed")


if __name__ == "__main__":
    unittest.main()
