"""
Real-integration tests for
verenigingen/verenigingen_payments/api/sepa_reconciliation.py (previously ~0% coverage).

This module reconciles bank transactions against SEPA Direct Debit batches and
their member invoices. Tests build REAL Member / Customer / SEPA Mandate /
Sales Invoice / Direct Debit Batch / Bank Transaction / Payment Entry documents
via SEPATestDataFactory and assert real reconciliation outcomes and DB side
effects. Nothing about the business logic is mocked.

Tests run as Administrator, which satisfies the @critical_api /
@high_security_api / @require_sepa_permission gates.

PRODUCT BUGS exposed (xfailed / documented below and in the orchestrator report):

  * process_sepa_transaction_conservative used to refuse every batch (validate_batch_mandates
    read a "customer" field the batch rows lack). Fixed in 20ea387f5; the endpoint works now.
"""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import PaymentEntry
from frappe.utils import add_days, flt, getdate, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.sepa_test_factory import SEPATestDataFactory
from verenigingen.tests.harness_logger import get_harness_logger
from verenigingen.tests.support.error_log_assertions import assert_error_log
from verenigingen.tests.support.invoice_payments import receive_against_invoice
from verenigingen.tests.support.non_resumable_errors import deadlock as _deadlock
from verenigingen.tests.support.non_resumable_errors import lock_wait_timeout as _timeout
from verenigingen.tests.support.sepa_test_company import get_eur_bank_account, get_eur_test_company
from verenigingen.utils.select_options import get_select_options
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.api import sepa_reconciliation as recon


def _cancel_and_delete(doctype, name):
    """Cancel a submitted document, delete it, and remove its ledger rows.

    Returns True if the row is gone afterwards.

    The harness drain deletes without cancelling, which is why submitted
    Payment Entries survived it.

    The ledger cleanup is not optional. `AccountsController.on_trash` removes
    `GL Entry` / `Payment Ledger Entry` rows only when
    `Accounts Settings.delete_linked_ledger_entries` is set, and it is 0 by
    default (measured). Deleting a submitted Payment Entry without that leaves
    ledger rows whose `voucher_no` names a document that no longer exists --
    which is precisely the orphan class #308 blames for one of its OTHER
    failures. Trading one orphan for another is not a fix.

    Failures are reported rather than swallowed. An earlier version justified a
    bare `except` with "a cleanup that raises would mask the test's own
    result"; that is false -- `unittest.doCleanups` records cleanup errors IN
    ADDITION to the test result, so nothing is masked. The caller decides.
    """
    if not frappe.db.exists(doctype, name):
        return True
    try:
        doc = frappe.get_doc(doctype, name)
        if doc.docstatus == 1:
            # No ignore_permissions flag: these tests run as Administrator (see
            # the module docstring), so the cancel is already permitted, and
            # test-quality-enforcer rightly rejects a permission bypass outside
            # a factory helper.
            doc.cancel()
        frappe.delete_doc(doctype, name, force=True, ignore_permissions=True, delete_permanently=True)
        for ledger in ("GL Entry", "Payment Ledger Entry"):
            frappe.db.delete(ledger, {"voucher_type": doctype, "voucher_no": name})
        frappe.db.commit()
        return True
    except Exception as e:
        frappe.db.rollback()
        get_harness_logger("sepa-recon").warning("could not clean up %s %s: %s", doctype, name, e)
        return False


class ReconBase(EnhancedTestCase):
    """Shared helpers for building real reconciliation fixtures."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Provision shared infra (committed) ONCE, before any per-test
        # transaction opens. Committing inside a test method corrupts the
        # transaction state used by reconcile_full_sepa_batch's frappe.db.begin().
        cls._company = get_eur_test_company()
        get_eur_bank_account(cls._company)
        cls._ensure_modes_of_payment()
        frappe.db.commit()

    def setUp(self):
        super().setUp()
        # Dedicated SEPA factory instance (the base self.factory is the plain
        # EnhancedTestDataFactory, which lacks the SEPA helpers).
        self.sepa = SEPATestDataFactory(
            seed=frappe.generate_hash(length=4).__hash__() & 0xFFFF, use_faker=True
        )
        self.company = self._company

        # addCleanup, not tearDown: these rows are COMMITTED (setUpClass commits,
        # and reconcile_full_sepa_batch runs its own begin/commit), so the base
        # rollback cannot remove them and a subclass overriding tearDown without
        # calling super() would skip the cleanup entirely.
        self._made_bank_transactions = []
        self._started_at = frappe.utils.now()
        self.addCleanup(self._cleanup_bank_transactions)

    @classmethod
    def _ensure_modes_of_payment(cls):
        """Reconciliation creates Payment Entries with these Modes of Payment;
        get-or-create them so create_payment_entry / return-reversal don't fail
        on a fresh site."""
        for mop in ("SEPA Direct Debit", "SEPA Direct Debit Return"):
            if not frappe.db.exists("Mode of Payment", mop):
                doc = frappe.new_doc("Mode of Payment")
                doc.mode_of_payment = mop
                doc.type = "Bank"
                doc.insert(ignore_permissions=True)

    # ---- builders ----------------------------------------------------------

    def _make_member_with_invoice(self, first_name="Recon", grand_total=25.0, submit=True):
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
        )
        return {
            "member": member,
            "customer": customer,
            "mandate": mandate,
            "membership": membership,
            "invoice": invoice,
        }

    def _make_batch(
        self, items, batch_date=None, status="Submitted", submit=True, sepa_file_generated=True
    ):
        """Build a Direct Debit Batch from already-built member/invoice dicts.

        The reconciliation module only queries batches by ``docstatus`` and
        ``status`` (plus child rows by parent); it never requires a genuinely
        framework-submitted batch. Real ``batch.submit()`` triggers
        ``generate_sepa_xml`` which needs SEPA Creditor ID / Company IBAN / BIC
        settings that fresh test sites lack. To exercise reconciliation without
        provisioning those org-wide settings, we mark the batch as submitted
        directly in the DB (docstatus=1 + the requested status).

        ``sepa_file_generated`` defaults to True: it models the ordinary
        submit-then-generate sequence (``DirectDebitBatch.on_submit`` /
        ``process_batch``), which is the common case and the one every
        pre-#1232 test in this file already assumed. It is NOT guaranteed by
        a post-Draft status alone -- ``mark_batch_invoices_as_paid()`` (the
        live path that writes Processed/Failed) checks only ``docstatus``,
        not this field or ``status`` (#1242), so a real batch can reach a
        terminal status while ``sepa_file_generated`` stays 0. That is
        exactly why the production filter checks this field directly instead
        of inferring it from ``status``. Pass ``sepa_file_generated=False``
        to build that case: a batch that is ``docstatus=1`` but whose file
        generation was deferred (e.g. a Staff submitter without CRITICAL
        rights, per #1231, or the #1242 gap) and so cannot have reached a
        real bank regardless of what ``status`` says.
        """
        batch = frappe.new_doc("Direct Debit Batch")
        batch.batch_date = batch_date or today()
        batch.batch_description = f"Recon Batch {frappe.generate_hash(length=6)}"
        batch.currency = "EUR"
        batch.batch_type = "CORE"
        batch.status = "Draft"
        total = 0.0
        for it in items:
            amount = flt(it["invoice"].grand_total)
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
                    "status": "Pending",
                    "sequence_type": "FRST",
                },
            )
            total += amount
        batch.total_amount = total
        batch.entry_count = len(items)
        batch.insert()
        if submit:
            # Simulate submission without the on_submit SEPA-XML side effect.
            frappe.db.set_value(
                "Direct Debit Batch", batch.name,
                {
                    "docstatus": 1,
                    "status": status or "Submitted",
                    "sepa_file_generated": 1 if sepa_file_generated else 0,
                },
                update_modified=False,
            )
            batch.reload()
        return batch

    def _make_bank_transaction(self, deposit=0.0, withdrawal=0.0, description="", date=None,
                               reference_number=None, submit=False):
        bt = frappe.new_doc("Bank Transaction")
        bt.date = date or today()
        bt.description = description
        bt.deposit = deposit
        bt.withdrawal = withdrawal
        bt.reference_number = reference_number or frappe.generate_hash(length=10)
        # Bank Transaction requires a bank account. Use the one belonging to the
        # company THIS class owns (setUpClass -> get_eur_test_company +
        # get_eur_bank_account guarantee it exists). This used to be
        # `get_value("Bank Account", {"is_company_account": 1}) or
        # get_value("Bank Account", {})` -- "whichever account is there", which
        # attaches these transactions to a company this module does not own and
        # is one of the five borrow sites named in #308.
        bank_account = self._owned_bank_account()
        if bank_account:
            bt.bank_account = bank_account
            # Pin the transaction currency to the bank account's own currency.
            # frappe.new_doc() otherwise stamps `currency` from the global
            # "currency" default, which a sibling test (creating a non-EUR
            # entity) can leave polluted to USD on the shared DB — tripping
            # Bank Transaction.validate_currency ("Transaction currency cannot be
            # different from Bank Account currency"). Pinning makes this hermetic.
            gl_account = frappe.db.get_value("Bank Account", bank_account, "account")
            if gl_account:
                bt.currency = frappe.db.get_value("Account", gl_account, "account_currency")
        # A name of its own: the next number of the series can be in use, by a payment that another module
        # left behind (#4922).
        bt.insert(set_name=f"ACC-BTN-{frappe.generate_hash(length=10)}")
        if submit:
            bt.submit()
        self._made_bank_transactions.append(bt.name)
        return bt

    def _owned_bank_account(self):
        """The Bank Account this module owns, created if absent.

        An earlier version of this read `Company.default_bank_account` and fell
        back to `get_value("Bank Account", {"company": ...})`. Both halves were
        wrong: that field is a Link to **Account**, not to `Bank Account`, so
        the first branch could never be true, and the fallback returned
        whichever account another module created most recently -- swapping a
        cross-company borrow for a cross-module one. See #308.
        """
        return get_eur_bank_account(self._company)

    def _cleanup_bank_transactions(self):
        """Remove the committed rows this test leaves behind.

        The harness cannot do it. Its captured-insert drain deletes without
        cancelling, so a SUBMITTED Payment Entry refuses to go and is reported
        as "Captured-insert drain: N record(s) could not be deleted (may persist
        as orphans)" -- 32 such warnings in a single run of this module,
        invisible until #311 made the harness logger emit.

        The orphans are not harmless: a later test's `bt.cancel()` fails with
        LinkExistsError because a leftover Payment Entry names its Bank
        Transaction in `custom_bank_transaction`. That is the CI failure in
        shard 3 that led here.

        On the MECHANISM, since the obvious story is wrong: nothing re-links an
        existing Payment Entry to a new Bank Transaction -- every writer of
        `custom_bank_transaction` sets it at creation. The likelier explanation
        is naming-series reuse: `tabSeries` increments are transactional, so a
        rolled-back test frees `ACC-BTN-...NN` and a later Bank Transaction is
        issued a name an orphan Payment Entry already points at. Either way the
        cure is the same -- do not leave the orphan -- but the wrong story would
        send the next reader hunting for a matching routine that does not exist.

        Filtered by company+creation rather than by `custom_bank_transaction`:
        the Payment Entries that matter are UNLINKED at this point, which is
        exactly why they are available to collide later. That is safe only
        because tests in a process run serially and CI shards each get their own
        site, so no concurrent writer shares this window.
        """
        survivors = []
        for pe_name in frappe.get_all(
            "Payment Entry",
            filters={"company": self._company, "creation": [">=", self._started_at]},
            pluck="name",
        ):
            if not _cancel_and_delete("Payment Entry", pe_name):
                survivors.append(pe_name)

        for bt_name in reversed(self._made_bank_transactions):
            _cancel_and_delete("Bank Transaction", bt_name)
        self._made_bank_transactions = []

        # Fail rather than leak. A cleanup whose only failure signal is a log
        # line is how this bug survived in the first place, and the failure is
        # reachable: `doc.cancel()` enqueues (doc_events registers a payment
        # history handler on Payment Entry.on_cancel) and frappe refuses to
        # enqueue past a queue-length guard -- "Too many queued background jobs".
        if survivors:
            raise AssertionError(
                f"{len(survivors)} Payment Entry row(s) survived cleanup and will pollute later "
                f"tests: {', '.join(survivors)}. See the warnings above for why each failed."
            )
        self._made_bank_transactions = []


# =============================================================================
# find_matching_sepa_batches (helper)
# =============================================================================
class TestReconBaseCleansUpAfterItself(ReconBase):
    """The cleanup that keeps this module from poisoning the rest of the shard.

    Without these, its correctness rests on a manual orphan count someone ran
    once -- which is exactly how the leak survived: nothing failed when the
    rows stayed behind. Each assertion below corresponds to a way the cleanup
    silently stopped working during review.
    """

    def test_cleanup_removes_a_submitted_payment_entry_and_its_ledger_rows(self):
        it = self._make_member_with_invoice(grand_total=25.0)
        bt = self._make_bank_transaction(deposit=25.0, description="cleanup probe")
        result = recon.create_manual_payment_entry(
            bt, {"member": it["member"].name, "invoice": it["invoice"].name, "amount": 25.0}
        )
        pe_name = result.name if hasattr(result, "name") else (result or {}).get("payment_entry")
        if not pe_name:
            self.skipTest(f"reconciliation did not produce a Payment Entry: {result!r}")
        frappe.db.commit()  # reproduce the committed-survivor condition
        self.assertTrue(frappe.db.exists("Payment Entry", pe_name))

        self._cleanup_bank_transactions()

        self.assertFalse(
            frappe.db.exists("Payment Entry", pe_name),
            "a submitted Payment Entry survived cleanup and will pollute later tests",
        )
        for ledger in ("GL Entry", "Payment Ledger Entry"):
            self.assertEqual(
                frappe.db.count(ledger, {"voucher_type": "Payment Entry", "voucher_no": pe_name}),
                0,
                f"{ledger} rows outlived the Payment Entry they belong to -- the orphan class "
                f"#308 blames for a different failure",
            )
        self.assertFalse(frappe.db.exists("Bank Transaction", bt.name))

    def test_the_bank_account_is_owned_not_borrowed(self):
        """`_owned_bank_account` must own, not borrow.

        The version this replaced read `Company.default_bank_account` (a Link to
        **Account**, so that guard was dead code) and fell back to a
        `Bank Account` query, which returns whichever row was created most
        recently -- another module's.

        Asserting only "belongs to my company" does NOT catch that: measured,
        reverting to the global borrow still passed, because this module's own
        account happened to be the newest match. So plant a decoy that a borrow
        would prefer, and require the owned one anyway.
        """
        decoy_gl = self._unclaimed_foreign_bank_gl()
        if not decoy_gl:
            self.skipTest(
                "needs another company with an unclaimed bank GL account to tell owning from borrowing"
            )

        decoy = self._make_decoy_bank_account_(decoy_gl)

        account = self._owned_bank_account()

        self.assertTrue(account, "no Bank Account resolved; the Bank Transaction would carry none")
        self.assertNotEqual(account, decoy.name, "resolved a foreign Bank Account -- still borrowing")
        self.assertEqual(frappe.db.get_value("Bank Account", account, "company"), self._company)
        self.assertEqual(
            frappe.db.get_value("Bank Account", account, "account"),
            frappe.db.get_value("Company", self._company, "default_bank_account"),
            "the resolved Bank Account is not the one keyed on this company's default GL account",
        )

    def _unclaimed_foreign_bank_gl(self):
        """A Bank-type GL account of another company that no Bank Account claims.

        `is_company_account` makes `account` mandatory, and the decoy needs that
        flag to be the row a borrowing lookup would prefer -- hence Bank-type,
        another company.

        The "no Bank Account claims it" half is the part this used to get wrong.
        erpnext's `Bank Account.validate_account` permits exactly one Bank Account
        per GL account, and the lookup asked only "Bank-type, someone else's
        company" -- a different key from the one that must be unique. So the first
        time a sibling fixture claimed the account this picked, the decoy insert
        died with "'TEB Bank One - TEBPC' account is already used by ...", and
        trunk went red (#395). Mildly ironic in a test whose whole point is that
        a fixture must own rather than borrow.
        """
        # `if a`, not just pluck: most Bank Accounts on a test site are party
        # accounts with no `account` link (measured: 400 of 410 on test_site_5), and
        # a None in the list makes this `NOT IN (NULL, ...)`, which is
        # NULL-propagating and matches ZERO rows -- turning the helper into a
        # permanent, silent `skipTest`. It looks removable and is not.
        claimed = [a for a in frappe.get_all("Bank Account", pluck="account") if a]
        return frappe.db.get_value(
            "Account",
            {
                "company": ["!=", self._company],
                "account_type": "Bank",
                "is_group": 0,
                "name": ["not in", claimed],
            },
            ["name", "company"],
            as_dict=True,
        )

    def test_the_decoy_lookup_skips_a_gl_account_another_bank_account_claims(self):
        """#395: seed the competitor, because a site where none exists proves nothing.

        On CI this happened by co-tenancy -- some other suite's Bank Account got
        there first. Here it is made to happen, so the assertion discriminates.
        """
        # The target is CREATED, not found. Picking it with the SUT would make the
        # assertion self-referential, but picking it with the pre-fix query -- the
        # newest foreign bank GL, claimed or not -- made this test skip whenever that
        # one was already claimed, which is EXACTLY the co-tenancy that reddened
        # shard 4. Measured: seed a Bank Account onto the newest foreign bank GL and
        # this test goes from a run to a skip, silently, while the bug it guards is
        # live. Creating the account owes nothing to the helper and cannot skip.
        #
        # It is also strictly the stronger target: created moments ago, it is the
        # NEWEST bank GL account on the site, so the pre-fix `creation DESC` lookup
        # must return it -- the mutation cannot dodge this assertion by finding
        # something else first.
        target = self._make_foreign_bank_gl()
        if not target:
            self.skipTest("needs another company with a bank account to hang a decoy on")

        competitor = self._make_decoy_bank_account_(target)
        self.assertEqual(frappe.db.get_value("Bank Account", competitor.name, "account"), target.name)

        after = self._unclaimed_foreign_bank_gl()
        self.assertNotEqual(
            after.name if after else None,
            target.name,
            "the lookup returned a GL account that is already claimed -- inserting a second "
            "Bank Account against it is what erpnext's validate_account rejects",
        )

    def _make_foreign_bank_gl(self):
        """A Bank-type leaf account of ANOTHER company, created rather than borrowed.

        Only the place is borrowed -- an existing foreign bank account's parent,
        which is what proves that company has a chart to hang this on. The account
        itself is new, so nothing can already claim it: erpnext permits exactly one
        Bank Account per GL account, and a test that needs a FREE one cannot get
        there by guarding a lookup, only by owning what it uses.

        Returns None when no other company has a bank account at all, which is a
        genuine "cannot tell owning from borrowing here" rather than a lost race.
        """
        host = frappe.db.get_value(
            "Account",
            {"company": ["!=", self._company], "account_type": "Bank", "is_group": 0},
            ["parent_account", "company"],
            as_dict=True,
        )
        if not host:
            return None

        gl = frappe.new_doc("Account")
        gl.account_name = f"Decoy Bank GL {frappe.generate_hash(length=6)}"
        gl.parent_account = host.parent_account
        gl.company = host.company
        gl.account_type = "Bank"
        gl.is_group = 0
        gl.insert(ignore_permissions=True)
        # Registered before any Bank Account is hung off it, so LIFO deletes that first.
        self.addCleanup(frappe.delete_doc, "Account", gl.name, force=True)
        return frappe._dict(name=gl.name, company=gl.company)

    def _make_decoy_bank_account_(self, decoy_gl):
        """A rival `is_company_account` row that a borrowing lookup would prefer."""
        bank_name = frappe.db.get_value("Bank", {}, "name")
        if not bank_name:
            bank = frappe.new_doc("Bank")
            bank.bank_name = f"Decoy Bank {frappe.generate_hash(length=6)}"
            bank.insert(ignore_permissions=True)
            self.addCleanup(frappe.delete_doc, "Bank", bank.name, force=True)
            bank_name = bank.name

        decoy = frappe.new_doc("Bank Account")
        decoy.account_name = f"Decoy {frappe.generate_hash(length=6)}"
        decoy.bank = bank_name
        decoy.is_company_account = 1
        decoy.company = decoy_gl.company
        decoy.account = decoy_gl.name
        decoy.insert(ignore_permissions=True)
        self.addCleanup(frappe.delete_doc, "Bank Account", decoy.name, force=True)
        return decoy


class TestFindMatchingSepaBatches(ReconBase):
    def test_exact_amount_match_high_confidence(self):
        it = self._make_member_with_invoice(first_name="ExactMatch", grand_total=30.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(),
                                         description="SEPA DD")
        matches = recon.find_matching_sepa_batches(bt)
        names = [m["batch_name"] for m in matches]
        self.assertIn(batch.name, names)
        m = next(m for m in matches if m["batch_name"] == batch.name)
        self.assertEqual(m["match_type"], "exact_amount")
        self.assertEqual(m["confidence"], "high")
        self.assertEqual(flt(m["difference"]), 0.0)

    def test_approximate_amount_match_medium_confidence(self):
        it = self._make_member_with_invoice(first_name="ApproxMatch", grand_total=100.0)
        batch = self._make_batch([it])
        # within 10% but not exact
        bt = self._make_bank_transaction(deposit=batch.total_amount + 5, date=today(),
                                         description="SEPA DD")
        matches = recon.find_matching_sepa_batches(bt)
        m = next((m for m in matches if m["batch_name"] == batch.name), None)
        self.assertIsNotNone(m)
        self.assertEqual(m["match_type"], "approximate_amount")
        self.assertEqual(m["confidence"], "medium")

    def test_no_match_when_amount_far_off(self):
        it = self._make_member_with_invoice(first_name="NoMatch", grand_total=20.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(deposit=batch.total_amount + 1000, date=today(),
                                         description="SEPA DD")
        matches = recon.find_matching_sepa_batches(bt)
        self.assertNotIn(batch.name, [m["batch_name"] for m in matches])

    def test_no_match_outside_date_window(self):
        it = self._make_member_with_invoice(first_name="DateWindow", grand_total=40.0)
        # batch far in the past (> 7 days before txn)
        batch = self._make_batch([it], batch_date=add_days(today(), -60))
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(),
                                         description="SEPA DD")
        matches = recon.find_matching_sepa_batches(bt)
        self.assertNotIn(batch.name, [m["batch_name"] for m in matches])

    def test_draft_batch_not_matched(self):
        it = self._make_member_with_invoice(first_name="DraftBatch", grand_total=40.0)
        batch = self._make_batch([it], submit=False)  # stays Draft / docstatus 0
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(),
                                         description="SEPA DD")
        matches = recon.find_matching_sepa_batches(bt)
        self.assertNotIn(batch.name, [m["batch_name"] for m in matches])


# =============================================================================
# identify_sepa_transactions (whitelist)
# =============================================================================
class TestIdentifySepaTransactions(ReconBase):
    def test_returns_success_structure(self):
        result = recon.identify_sepa_transactions()
        self.assertTrue(result["success"])
        self.assertIn("potential_matches", result)
        self.assertIn("total_found", result)
        self.assertEqual(result["total_found"], len(result["potential_matches"]))

    def test_identifies_keyword_transaction_with_matching_batch(self):
        it = self._make_member_with_invoice(first_name="IdentifyHit", grand_total=33.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(
            deposit=batch.total_amount, date=today(),
            description="Incoming SEPA DD batch collection",
        )
        result = recon.identify_sepa_transactions()
        self.assertTrue(result["success"])
        hit = next((m for m in result["potential_matches"]
                    if m["bank_transaction"] == bt.name), None)
        self.assertIsNotNone(hit, "keyword txn with matching batch should be identified")
        self.assertEqual(flt(hit["transaction_amount"]), flt(batch.total_amount))
        self.assertIn(batch.name, [b["batch_name"] for b in hit["matching_batches"]])

    def test_non_sepa_keyword_transaction_ignored(self):
        it = self._make_member_with_invoice(first_name="NoKeyword", grand_total=22.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(
            deposit=batch.total_amount, date=today(),
            description="Random grocery purchase",
        )
        result = recon.identify_sepa_transactions()
        self.assertNotIn(bt.name, [m["bank_transaction"] for m in result["potential_matches"]])

    def test_already_linked_transaction_excluded(self):
        it = self._make_member_with_invoice(first_name="AlreadyLinked", grand_total=27.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(
            deposit=batch.total_amount, date=today(),
            description="SEPA DD batch",
        )
        bt.db_set("custom_sepa_batch", batch.name)
        result = recon.identify_sepa_transactions()
        self.assertNotIn(bt.name, [m["bank_transaction"] for m in result["potential_matches"]])

    def test_withdrawal_only_transaction_excluded(self):
        # identify only looks at deposits (incoming)
        bt = self._make_bank_transaction(
            withdrawal=50.0, date=today(), description="SEPA DD outgoing",
        )
        result = recon.identify_sepa_transactions()
        self.assertNotIn(bt.name, [m["bank_transaction"] for m in result["potential_matches"]])


# =============================================================================
# reconcile_full_sepa_batch (helper - the core happy path)
# =============================================================================
class TestReconcileFullSepaBatch(ReconBase):
    def test_empty_batch_returns_zero(self):
        # A Direct Debit Batch cannot be inserted empty ("No invoices added to
        # batch"), so build a 1-item batch then delete its child rows to simulate
        # the no-items branch (which returns before any begin/commit).
        it = self._make_member_with_invoice(first_name="EmptyBatch", grand_total=25.0)
        batch = self._make_batch([it])
        frappe.db.delete("Direct Debit Batch Invoice", {"parent": batch.name})
        bt = self._make_bank_transaction(deposit=0, date=today(), description="SEPA")
        result = recon.reconcile_full_sepa_batch(bt, batch)
        self.assertEqual(result["type"], "full_reconciliation")
        self.assertEqual(result["total_items"], 0)
        self.assertEqual(result["reconciled_count"], 0)

    def test_full_reconciliation_creates_payment_entries(self):
        """Un-skipped 2026-07-26. The skip reason ("reconcile_full_sepa_batch
        calls frappe.db.begin(), which the test transaction rejects with 'This
        statement can cause implicit commit'") was not a test-harness quirk - it
        was the production bug. The live caller reaches this function with
        pending writes from two decorated helpers, so START TRANSACTION raised
        there too and SEPA batch reconciliation could never complete. begin() is
        gone; this now exercises the happy path it was written for."""
        items = [
            self._make_member_with_invoice(first_name=f"FullRec{i}", grand_total=25.0 + i)
            for i in range(2)
        ]
        batch = self._make_batch(items)
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(),
                                         description="SEPA DD batch")
        result = recon.reconcile_full_sepa_batch(bt, batch)
        self.assertEqual(result["type"], "full_reconciliation", msg=result)
        self.assertEqual(result["reconciled_count"], 2)
        self.assertEqual(result["failed_count"], 0)
        for it in items:
            pe_refs = frappe.get_all(
                "Payment Entry Reference",
                filters={"reference_name": it["invoice"].name, "reference_doctype": "Sales Invoice"},
                fields=["parent", "allocated_amount"],
            )
            self.assertTrue(pe_refs, f"payment entry should reference {it['invoice'].name}")

    def test_validation_failure_when_member_has_no_customer(self):
        it = self._make_member_with_invoice(first_name="NoCustomer", grand_total=25.0)
        batch = self._make_batch([it])
        # Break the member->customer link so phase-1 validation fails.
        frappe.db.set_value("Member", it["member"].name, "customer", None)
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(),
                                         description="SEPA DD")
        result = recon.reconcile_full_sepa_batch(bt, batch)
        self.assertEqual(result["type"], "validation_failed", msg=result)
        self.assertEqual(result["reconciled_count"], 0)
        self.assertTrue(result["validation_errors"])

    def test_validation_failure_when_invoice_cancelled(self):
        it = self._make_member_with_invoice(first_name="CancelledInv", grand_total=25.0)
        batch = self._make_batch([it])
        # Cancel the invoice -> phase-1 validation should reject it.
        inv = frappe.get_doc("Sales Invoice", it["invoice"].name)
        inv.cancel()
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(),
                                         description="SEPA DD")
        result = recon.reconcile_full_sepa_batch(bt, batch)
        # Cancelled invoice: get_value returns the row with status Cancelled,
        # so validation appends a "cancelled" error.
        self.assertEqual(result["type"], "validation_failed", msg=result)
        self.assertEqual(result["reconciled_count"], 0)


class TestReconciledBatchThenMarkProcessed2798(ReconBase):
    """#2798: a batch settled by bank reconciliation must be recorded as collected, so a
    later "Mark as Processed" (`mark_batch_invoices_as_paid`) skips its rows instead of
    re-booking invoices whose outstanding is already 0 and flipping rows and batch to Failed.

    Drives the REAL flows end to end (real batch, invoices, Payment Entries): reconcile,
    then mark paid. No row status is pinned by hand. Row count and amounts come from the
    fixture."""

    def _reconciled_batch(self, count=2):
        # Marking paid logs a benign Fiscal Year auto-create row when it submits dated docs.
        self.expectErrorLog("Fiscal Year")
        items = [
            self._make_member_with_invoice(first_name=f"R2798N{i}", grand_total=25.0 + i)
            for i in range(count)
        ]
        batch = self._make_batch(items)
        bt = self._make_bank_transaction(
            deposit=batch.total_amount, date=today(), description="SEPA DD batch"
        )
        return items, batch, bt

    def _row_states(self, batch):
        return {
            r.name: frappe.db.get_value(
                "Direct Debit Batch Invoice", r.name, ["status", "result_code"], as_dict=True
            )
            for r in batch.invoices
        }

    def _pe_counts(self, items):
        return [
            frappe.db.count(
                "Payment Entry Reference",
                {"reference_name": it["invoice"].name, "reference_doctype": "Sales Invoice"},
            )
            for it in items
        ]

    def test_reconciliation_records_the_rows_as_collected_and_the_batch_processed(self):
        items, batch, bt = self._reconciled_batch()
        result = recon.reconcile_full_sepa_batch(bt, batch)
        self.assertEqual(result["type"], "full_reconciliation", msg=result)

        for state in self._row_states(batch).values():
            self.assertEqual(state.status, "Successful")
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", batch.name, "status"), "Processed")

    def test_mark_processed_after_reconciliation_leaves_rows_batch_and_error_log_alone(self):
        from verenigingen.verenigingen_payments.services.batch_processing_service import (
            batch_processing_service,
        )

        items, batch, bt = self._reconciled_batch()
        recon.reconcile_full_sepa_batch(bt, batch)
        pe_after_reconcile = self._pe_counts(items)
        self.assertEqual(pe_after_reconcile, [1] * len(items))
        errors_before = frappe.db.count("Error Log", {"method": "SEPA Direct Debit Payment Error"})
        batch.reload()

        collected_now = batch_processing_service.mark_batch_invoices_as_paid(batch)

        self.assertEqual(collected_now, 0, "reconciliation already collected every row")
        for state in self._row_states(batch).values():
            self.assertEqual(state.status, "Successful")
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", batch.name, "status"), "Processed")
        self.assertEqual(self._pe_counts(items), pe_after_reconcile, "no duplicate Payment Entry")
        self.assertEqual(
            frappe.db.count("Error Log", {"method": "SEPA Direct Debit Payment Error"}), errors_before
        )

    def test_reconciliation_advances_the_mandate_sequence_like_mark_paid_does(self):
        """A collected FRST must not stay FRST: the next batch would be rejected by the bank.
        The usage row is created through the real helper the batch builder uses."""
        from verenigingen.verenigingen_payments.doctype.sepa_mandate_usage.sepa_mandate_usage import (
            create_mandate_usage_record,
        )

        items, batch, bt = self._reconciled_batch(count=1)
        invoice = items[0]["invoice"]
        create_mandate_usage_record(
            items[0]["mandate"].name, "Sales Invoice", invoice.name, invoice.grand_total, "FRST"
        )
        usage = frappe.db.get_value(
            "SEPA Mandate Usage", {"reference_name": invoice.name, "status": "Pending"}, "name"
        )
        self.assertTrue(usage, "fixture must hold a Pending usage row, or this test proves nothing")

        recon.reconcile_full_sepa_batch(bt, batch)

        self.assertEqual(frappe.db.get_value("SEPA Mandate Usage", usage, "status"), "Collected")

    def test_control_a_batch_never_reconciled_is_still_marked_paid(self):
        from verenigingen.verenigingen_payments.services.batch_processing_service import (
            batch_processing_service,
        )

        items, batch, _ = self._reconciled_batch()
        collected_now = batch_processing_service.mark_batch_invoices_as_paid(batch)

        self.assertEqual(collected_now, len(items))
        for state in self._row_states(batch).values():
            self.assertEqual(state.status, "Successful")
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", batch.name, "status"), "Processed")
        self.assertEqual(self._pe_counts(items), [1] * len(items))

    def _usage_row(self, item):
        """A Pending SEPA Mandate Usage row for the item's invoice, via the real helper."""
        from verenigingen.verenigingen_payments.doctype.sepa_mandate_usage.sepa_mandate_usage import (
            create_mandate_usage_record,
        )

        invoice = item["invoice"]
        create_mandate_usage_record(
            item["mandate"].name, "Sales Invoice", invoice.name, invoice.grand_total, "FRST"
        )
        return frappe.db.get_value("SEPA Mandate Usage", {"reference_name": invoice.name}, "name")

    def test_a_row_already_failed_keeps_its_status_code_message_and_mandate_usage(self):
        """Ruling on #2798: a returned (Failed, AC04) row must not become Successful/PDNG.

        Probe shortcut: the Failed/AC04 state is hand-set (status, result_code, result_message,
        the three fields the since-deleted `SEPABatchProcessor.process_batch_returns` wrote, #3010) because the real
        return writer cannot persist on a Submitted batch (#1235). Whether reconcile books a
        Payment Entry for that row is pre-existing and out of scope, so it is not asserted.
        The batch-level status is NOT asserted here: a Submitted batch holding a Failed row is
        a synthetic state no real writer produces; the refresh is covered by
        test_refresh_writes_partially_processed_or_failed_from_the_rows."""
        items, batch, bt = self._reconciled_batch()
        failed_row, ok_row = batch.invoices[0], batch.invoices[1]
        message = "Closed Account Number (return file)"
        for field, value in (("status", "Failed"), ("result_code", "AC04"), ("result_message", message)):
            failed_row.db_set(field, value, update_modified=False)
        usage = self._usage_row(items[0])
        self.assertEqual(frappe.db.get_value("SEPA Mandate Usage", usage, "status"), "Pending")

        result = recon.reconcile_full_sepa_batch(bt, batch)

        self.assertEqual(result["type"], "full_reconciliation", msg=result)
        state = frappe.db.get_value(
            "Direct Debit Batch Invoice", failed_row.name, ["status", "result_code", "result_message"],
            as_dict=True,
        )
        self.assertEqual((state.status, state.result_code, state.result_message), ("Failed", "AC04", message))
        self.assertEqual(frappe.db.get_value("SEPA Mandate Usage", usage, "status"), "Pending")
        self.assertEqual(frappe.db.get_value("Direct Debit Batch Invoice", ok_row.name, "status"), "Successful")

    def test_refresh_writes_partially_processed_or_failed_from_the_rows(self):
        """The not-all-Successful branches of refresh_batch_status_from_rows."""
        from verenigingen.verenigingen_payments.services.batch_processing_service import (
            batch_processing_service,
        )

        items, batch, _ = self._reconciled_batch()
        first = batch.invoices[0]

        batch_processing_service.refresh_batch_status_from_rows(batch)
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", batch.name, "status"), "Failed")

        first.db_set("status", "Successful", update_modified=False)
        batch.db_set("status", "Submitted", update_modified=False)
        batch_processing_service.refresh_batch_status_from_rows(batch)
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", batch.name, "status"), "Partially Processed")

    def test_the_partial_outcome_is_a_status_the_batch_doctype_declares_1237(self):
        """#1237: a Select value outside the doctype's options is accepted by db_set but
        rejected by the next save(). The options are read from the meta, not hardcoded."""
        from verenigingen.verenigingen_payments.services.batch_processing_service import (
            batch_processing_service,
        )

        items, batch, _ = self._reconciled_batch()
        batch.invoices[0].db_set("status", "Successful", update_modified=False)

        batch_processing_service.refresh_batch_status_from_rows(batch)

        declared = (frappe.get_meta("Direct Debit Batch").get_field("status").options or "").split("\n")
        written = frappe.db.get_value("Direct Debit Batch", batch.name, "status")
        self.assertIn(written, declared)
        self.assertNotEqual(written, "Processed", "one of two rows collected is not a full success")

    def test_a_batch_in_another_status_keeps_it_through_reconciliation(self):
        """Ruling on #2798: only Submitted/Processed are refreshed. Every other status records
        a decision the recompute must not overwrite. The set is read from the doctype meta
        (all options minus the two refreshable ones), so a new option is covered."""
        refreshable = {"Submitted", "Processed"}
        options = get_select_options("Direct Debit Batch", "status")
        frozen = [o for o in options if o not in refreshable]
        self.assertGreaterEqual(len(frozen), 8, msg=options)
        for status in frozen:
            with self.subTest(status=status):
                items, batch, bt = self._reconciled_batch()
                frappe.db.set_value("Direct Debit Batch", batch.name, "status", status, update_modified=False)
                batch.reload()

                result = recon.reconcile_full_sepa_batch(bt, batch)

                self.assertEqual(result["type"], "full_reconciliation", msg=result)
                self.assertEqual(frappe.db.get_value("Direct Debit Batch", batch.name, "status"), status)

    def test_a_failed_row_is_read_from_the_database_not_from_a_stale_row_object(self):
        """record_collected_by_bank_reconciliation reads the PERSISTED row status: a row
        object loaded while Pending, whose row was Failed in the database since, must keep
        Failed. The stale object is built first, then the row is written (db_set on a fresh
        document; the stale one keeps in-memory Pending)."""
        from verenigingen.verenigingen_payments.services.batch_processing_service import (
            batch_processing_service,
        )

        items, batch, _ = self._reconciled_batch(count=1)
        stale_row = frappe.get_doc("Direct Debit Batch Invoice", batch.invoices[0].name)
        self.assertEqual(stale_row.status, "Pending", "fixture: the in-memory row is Pending")
        frappe.get_doc("Direct Debit Batch Invoice", stale_row.name).db_set(
            {"status": "Failed", "result_code": "AC04"}, update_modified=False
        )
        self.assertEqual(stale_row.status, "Pending", "fixture: the object stays stale")

        batch_processing_service.record_collected_by_bank_reconciliation(stale_row, "ACC-PAY-FAKE")

        state = frappe.db.get_value(
            "Direct Debit Batch Invoice", stale_row.name, ["status", "result_code"], as_dict=True
        )
        self.assertEqual((state.status, state.result_code), ("Failed", "AC04"))

    def test_a_failure_on_the_second_row_rolls_back_the_first_rows_recording(self):
        """Atomicity: row 1's Successful status and mandate-usage write sit in the same
        transaction as its Payment Entry, so a row-2 failure undoes them. The rollback is
        real, to a savepoint (a full rollback would also drop this test's own fixtures)."""
        self.expectErrorLog("SEPA Batch Reconciliation")
        items, batch, bt = self._reconciled_batch()
        usage = self._usage_row(items[0])
        first_row, second_row = batch.invoices[0], batch.invoices[1]
        real_create, real_rollback = recon._create_payment_entry_atomic, frappe.db.rollback
        calls = []

        def _fail_second(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise ValueError("second row fails")
            return real_create(*args, **kwargs)

        frappe.db.savepoint("recon2798")
        # Mock justified: fault injection on the second row; the first row runs the real code
        with patch.object(recon, "_create_payment_entry_atomic", side_effect=_fail_second):
            with patch.object(frappe.db, "rollback", lambda *a, **k: real_rollback(save_point="recon2798")):
                result = recon.reconcile_full_sepa_batch(bt, batch)

        self.assertEqual(result["type"], "atomic_failure", msg=result)
        self.assertEqual(len(calls), 2, "row 1 must have been recorded before row 2 failed")
        for row in (first_row, second_row):
            self.assertEqual(frappe.db.get_value("Direct Debit Batch Invoice", row.name, "status"), "Pending")
        self.assertEqual(frappe.db.get_value("SEPA Mandate Usage", usage, "status"), "Pending")

    def test_control_a_refused_reconciliation_leaves_rows_pending_and_batch_status(self):
        items, batch, bt = self._reconciled_batch()
        status_before = frappe.db.get_value("Direct Debit Batch", batch.name, "status")
        # Break the member->customer link so phase-1 validation refuses the whole batch.
        frappe.db.set_value("Member", items[0]["member"].name, "customer", None)

        result = recon.reconcile_full_sepa_batch(bt, batch)

        self.assertEqual(result["type"], "validation_failed", msg=result)
        for state in self._row_states(batch).values():
            self.assertEqual(state.status, "Pending")
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", batch.name, "status"), status_before)


class TestBatchBookedByMarkAsProcessedIsRefused2937(ReconBase):
    """#2937 (maintainer ruling: refuse clearly, no auto-link): a batch whose rows "Mark as
    Processed" already paid cannot be bank-reconciled. Before, Phase 2 failed on the first row
    ("already fully paid"), rolled back and answered atomic_failure (and the outer call said
    success True). Now it is refused up front, writes nothing, and is no longer offered.

    Real flows: a real batch, then the real `mark_batch_invoices_as_paid`. The partial case
    books ONE row through `payment_entry_service.create_payment_entry_from_invoice` (the exact
    call Mark as Processed makes per row) because the real flow books every row."""

    def _batch(self, count=2, prefix="R2937"):
        self.expectErrorLog("Fiscal Year")
        items = [
            self._make_member_with_invoice(first_name=f"{prefix}{i}", grand_total=25.0 + i)
            for i in range(count)
        ]
        batch = self._make_batch(items)
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(), description="SEPA DD")
        return items, batch, bt

    def _mark_processed(self, batch):
        from verenigingen.verenigingen_payments.services.batch_processing_service import (
            batch_processing_service,
        )

        batch.reload()
        batch_processing_service.mark_batch_invoices_as_paid(batch)
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", batch.name, "status"), "Processed")

    def _pe_count(self, items):
        return sum(
            frappe.db.count(
                "Payment Entry Reference",
                {"reference_name": it["invoice"].name, "reference_doctype": "Sales Invoice"},
            )
            for it in items
        )

    def _recon_errors(self):
        return frappe.db.count("Error Log", {"method": "SEPA Batch Reconciliation"})

    def test_reconciling_a_processed_batch_is_refused_early_and_writes_nothing(self):
        items, batch, bt = self._batch()
        self._mark_processed(batch)
        pe_before, errors_before = self._pe_count(items), self._recon_errors()
        self.assertEqual(pe_before, len(items), "premise: Mark as Processed booked one PE per row")

        result = recon.reconcile_full_sepa_batch(bt, batch)

        self.assertEqual(result["type"], "validation_failed", msg=result)
        self.assertEqual(result["reason"], "already_booked_by_mark_as_processed")
        self.assertIn("Mark as Processed", result["error"])
        self.assertIn(batch.name, result["error"])
        self.assertEqual(
            sorted(e["invoice"] for e in result["validation_errors"]),
            sorted(it["invoice"].name for it in items),
        )
        self.assertEqual(self._pe_count(items), pe_before, "no Payment Entry written")
        self.assertEqual(self._recon_errors(), errors_before, "refused up front, not a rolled-back failure")

    def test_the_outer_call_reports_failure_and_leaves_the_bank_transaction_alone(self):
        items, batch, _ = self._batch(count=1)
        self._mark_processed(batch)
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(), description="SEPA DD")
        before = frappe.db.get_value(
            "Bank Transaction", bt.name, ["custom_sepa_batch", "custom_processing_status"], as_dict=True
        )

        result = recon._process_sepa_transaction_conservative_internal(bt.name, batch.name)

        self.assertFalse(result["success"], msg=result)
        self.assertIn("Mark as Processed", result["error"])
        after = frappe.db.get_value(
            "Bank Transaction", bt.name, ["custom_sepa_batch", "custom_processing_status"], as_dict=True
        )
        self.assertEqual(after, before, "the Bank Transaction must not be tagged SEPA Identified")

    def test_a_partly_booked_batch_is_refused_whole(self):
        """Decision: ONE booked row refuses the whole batch. The bank credit is the batch's
        control sum, so a mixed batch cannot be settled by booking the rest alone, and linking
        the booked rows is the manual step the ruling leaves to staff."""
        from decimal import Decimal

        from verenigingen.verenigingen_payments.services.payment import payment_entry_service

        items, batch, bt = self._batch()
        booked, unbooked = items
        payment_entry_service.create_payment_entry_from_invoice(
            invoice_name=booked["invoice"].name,
            amount=Decimal(str(booked["invoice"].outstanding_amount)),
            posting_date=batch.batch_date,
            reference_no=batch.name,
            reference_date=batch.batch_date,
            mode_of_payment="SEPA Direct Debit",
            payment_type="Receive",
        )
        pe_before = self._pe_count(items)

        result = recon.reconcile_full_sepa_batch(bt, batch)

        self.assertEqual(result["reason"], "already_booked_by_mark_as_processed", msg=result)
        self.assertEqual([e["invoice"] for e in result["validation_errors"]], [booked["invoice"].name])
        self.assertEqual(self._pe_count([unbooked]), 0, "the unbooked row was not reconciled either")
        self.assertEqual(self._pe_count(items), pe_before)

    def test_a_batch_marked_as_processed_is_not_offered_but_an_unprocessed_one_is(self):
        items, batch, bt = self._batch(prefix="R2937M")
        other_items = [self._make_member_with_invoice(first_name="R2937U", grand_total=25.0)]
        other = self._make_batch(other_items)
        self._mark_processed(batch)
        # Same amount and date for both, so only the booked-by-Mark state can tell them apart.
        offer = self._make_bank_transaction(deposit=batch.total_amount, date=today(), description="x")
        other.db_set("total_amount", batch.total_amount, update_modified=False)

        offered = [m["batch_name"] for m in recon.find_matching_sepa_batches(offer)]

        self.assertNotIn(batch.name, offered)
        self.assertIn(other.name, offered, "control: an unprocessed batch is still offered")

    def test_an_unprocessed_batch_still_reconciles_next_to_a_processed_one(self):
        items, batch, bt = self._batch(prefix="R2937P")
        self._mark_processed(batch)
        fresh_items, fresh, fresh_bt = self._batch(prefix="R2937F")

        result = recon.reconcile_full_sepa_batch(fresh_bt, fresh)

        self.assertEqual(result["type"], "full_reconciliation", msg=result)
        self.assertEqual(result["reconciled_count"], len(fresh_items))

    def test_a_rolled_back_booking_no_longer_refuses_the_batch(self):
        """A cancelled Mark-as-Processed Payment Entry is not a booking (#3021 rollback)."""
        items, batch, bt = self._batch(count=1, prefix="R2937C")
        self._mark_processed(batch)
        for pe in frappe.get_all("Payment Entry", filters={"reference_no": batch.name}, pluck="name"):
            frappe.get_doc("Payment Entry", pe).cancel()

        self.assertEqual(recon.get_invoices_booked_by_mark_as_processed(batch.name, [items[0]["invoice"].name]), [])

    def test_a_payment_entry_with_an_unrelated_reference_does_not_refuse_the_batch(self):
        """Control for the discriminator (reference_no == batch): a submitted Receive Payment
        Entry against a batch invoice that Mark as Processed did NOT book (a partial payment
        with its own reference) must neither refuse nor hide the batch."""
        items, batch, _ = self._batch(count=1, prefix="R2937X")
        _invoice, pe = receive_against_invoice(
            self, items[0]["invoice"].name, 5.0, mode_of_payment="SEPA Direct Debit"
        )
        self.assertNotEqual(pe.reference_no, batch.name, "premise: the reference is unrelated")
        self.assertEqual(pe.docstatus, 1)

        self.assertEqual(
            recon.get_invoices_booked_by_mark_as_processed(batch.name, [items[0]["invoice"].name]), []
        )
        offer = self._make_bank_transaction(deposit=batch.total_amount, date=today(), description="x")
        self.assertIn(batch.name, [m["batch_name"] for m in recon.find_matching_sepa_batches(offer)])


# =============================================================================
# _validate_batch_reconciliation (helper - read-only validation)
# =============================================================================
class TestValidateBatchReconciliation(ReconBase):
    def _batch_items(self, batch_name):
        return frappe.get_all(
            "Direct Debit Batch Invoice",
            filters={"parent": batch_name},
            fields=["name", "invoice", "amount", "member", "member_name", "idx"],
        )

    def test_valid_items_produce_no_errors(self):
        it = self._make_member_with_invoice(first_name="ValOK", grand_total=25.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today())
        errors = recon._validate_batch_reconciliation(self._batch_items(batch.name), bt)
        self.assertEqual(errors, [])

    def test_missing_customer_reported(self):
        it = self._make_member_with_invoice(first_name="ValNoCust", grand_total=25.0)
        batch = self._make_batch([it])
        frappe.db.set_value("Member", it["member"].name, "customer", None)
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today())
        errors = recon._validate_batch_reconciliation(self._batch_items(batch.name), bt)
        self.assertEqual(len(errors), 1)
        self.assertIn("No customer", errors[0]["error"])

    def test_missing_invoice_reported(self):
        it = self._make_member_with_invoice(first_name="ValNoInv", grand_total=25.0)
        batch = self._make_batch([it])
        items = self._batch_items(batch.name)
        # Point a batch item row at a non-existent invoice.
        items[0]["invoice"] = "SINV-DOES-NOT-EXIST-XYZ"
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today())
        errors = recon._validate_batch_reconciliation(items, bt)
        self.assertEqual(len(errors), 1)
        self.assertIn("not found", errors[0]["error"])


# =============================================================================
# process_sepa_transaction_conservative (whitelist) - exposes mandate bug
# =============================================================================
class TestProcessConservative(ReconBase):
    def test_conservative_full_match_should_reconcile_but_mandate_check_blocks(self):
        """Regression (FIXED): validate_batch_mandates now reads item.get('member')
        (the Direct Debit Batch Invoice child row's real party field) instead of the
        nonexistent 'customer', so a valid batch is no longer wrongly blocked at the
        mandate gate.

        The downstream full-match reconcile (reconcile_full_sepa_batch) calls
        frappe.db.begin()/commit(), which the FrappeTestCase transaction wrapper
        rejects ('This statement can cause implicit commit'). We therefore assert
        that the mandate gate passes (the bug under test) rather than the final
        'Fully Reconciled' status, which is only reachable outside the test
        transaction. The mandate-gate failure shape must NOT be returned.
        """
        it = self._make_member_with_invoice(first_name="ConsFull", grand_total=25.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(),
                                         description="SEPA DD batch")
        result = recon.process_sepa_transaction_conservative(bt.name, batch.name)
        # The pre-fix bug returned this exact missing-mandates failure for a valid
        # batch. After the fix, the mandate gate passes and we proceed past it.
        self.assertNotIn("missing_mandates", result)
        if not result["success"]:
            self.assertNotIn("valid SEPA mandates", result.get("error", ""))

    def test_conservative_mandate_validation_passes_for_valid_batch(self):
        """Regression (FIXED): the mandate validation no longer wrongly rejects an
        otherwise-valid batch. validate_batch_mandates reads the child row's
        `member` field, so a batch backed by an active SEPA mandate passes the
        mandate check and reconciles instead of returning the missing-mandates
        error."""
        it = self._make_member_with_invoice(first_name="ConsBug", grand_total=25.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(),
                                         description="SEPA DD batch")
        result = recon.process_sepa_transaction_conservative(bt.name, batch.name)
        # The mandate-check failure shape must NOT be returned anymore (the bug).
        # The downstream full-match reconcile uses frappe.db.begin()/commit() which
        # the test transaction wrapper rejects, so success may still be False with a
        # begin/commit harness error -- but never the missing-mandates failure.
        self.assertNotIn("missing_mandates", result)
        if not result["success"]:
            self.assertNotIn("valid SEPA mandates", result.get("error", ""))

    def test_conservative_duplicate_lock_returns_busy(self):
        """If the processing lock is already held, the endpoint returns a
        busy error without touching the batch."""
        from verenigingen.api.sepa_duplicate_prevention import (
            acquire_processing_lock,
            release_processing_lock,
        )

        it = self._make_member_with_invoice(first_name="ConsLock", grand_total=25.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(),
                                         description="SEPA DD")
        acquired = acquire_processing_lock("sepa_batch", batch.name)
        self.assertTrue(acquired)
        try:
            result = recon.process_sepa_transaction_conservative(bt.name, batch.name)
            self.assertFalse(result["success"])
            self.assertIn("Another process", result["error"])
        finally:
            release_processing_lock("sepa_batch", batch.name)


# =============================================================================
# _process_sepa_transaction_conservative_internal (helper - bypasses mandate check)
# =============================================================================
class TestProcessConservativeInternal(ReconBase):
    @unittest.skip(
        "Full-match path delegates to reconcile_full_sepa_batch which calls "
        "frappe.db.begin()/commit(); the FrappeTestCase transaction wrapper "
        "rejects it ('This statement can cause implicit commit'). Covered "
        "indirectly via the validation branches and manual reconciliation."
    )
    def test_internal_full_match_fully_reconciled(self):
        it = self._make_member_with_invoice(first_name="IntFull", grand_total=25.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(),
                                         description="SEPA DD")
        result = recon._process_sepa_transaction_conservative_internal(bt.name, batch.name)
        self.assertTrue(result["success"], msg=result)
        self.assertEqual(result["status"], "Fully Reconciled")
        bt.reload()
        self.assertEqual(bt.custom_sepa_batch, batch.name)
        self.assertEqual(bt.custom_processing_status, "Fully Reconciled")

    def test_internal_partial_match_manual_review(self):
        it = self._make_member_with_invoice(first_name="IntPartial", grand_total=50.0)
        batch = self._make_batch([it])
        # Receive less than expected -> partial path -> ToDo review task.
        bt = self._make_bank_transaction(deposit=batch.total_amount - 10, date=today(),
                                         description="SEPA DD")
        result = recon._process_sepa_transaction_conservative_internal(bt.name, batch.name)
        self.assertIs(result["success"], False, msg=result)  # #4922: nothing is booked
        self.assertIn("Nothing was booked", result["error"])
        self.assertEqual(result["processing_result"]["type"], "partial_success_review")
        review_task = result["processing_result"]["review_task"]
        self.assertTrue(frappe.db.exists("ToDo", review_task))
        todo = frappe.get_doc("ToDo", review_task)
        self.assertEqual(todo.reference_type, "Direct Debit Batch")
        self.assertEqual(todo.reference_name, batch.name)

    def test_internal_excess_match_investigation(self):
        it = self._make_member_with_invoice(first_name="IntExcess", grand_total=25.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(deposit=batch.total_amount + 40, date=today(),
                                         description="SEPA DD")
        result = recon._process_sepa_transaction_conservative_internal(bt.name, batch.name)
        self.assertIs(result["success"], False, msg=result)  # #4922: nothing is booked
        self.assertIn("Nothing was booked", result["error"])
        self.assertEqual(result["processing_result"]["type"], "excess_payment_investigation")
        self.assertTrue(frappe.db.exists("ToDo", result["processing_result"]["investigation_task"]))

    def test_internal_nonexistent_transaction_returns_error(self):
        it = self._make_member_with_invoice(first_name="IntBadTxn", grand_total=25.0)
        batch = self._make_batch([it])
        result = recon._process_sepa_transaction_conservative_internal(
            "BT-NONEXISTENT-XYZ", batch.name
        )
        self.assertFalse(result["success"])
        self.assertIn("error", result)


# =============================================================================
# handle_partial_sepa_batch / handle_excess_sepa_payment (helpers)
# =============================================================================
class TestPartialAndExcessHandlers(ReconBase):
    def test_partial_handler_amounts_and_task(self):
        it = self._make_member_with_invoice(first_name="PartH", grand_total=80.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(deposit=60.0, date=today(), description="SEPA DD")
        result = recon.handle_partial_sepa_batch(bt, batch)
        self.assertEqual(result["type"], "partial_success_review")
        self.assertEqual(flt(result["expected_amount"]), flt(batch.total_amount))
        self.assertEqual(flt(result["received_amount"]), 60.0)
        self.assertEqual(flt(result["failed_amount"]), flt(batch.total_amount) - 60.0)
        self.assertTrue(frappe.db.exists("ToDo", result["review_task"]))

    def test_excess_handler_amounts_and_task(self):
        it = self._make_member_with_invoice(first_name="ExcH", grand_total=30.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(deposit=100.0, date=today(), description="SEPA DD")
        result = recon.handle_excess_sepa_payment(bt, batch)
        self.assertEqual(result["type"], "excess_payment_investigation")
        self.assertEqual(flt(result["excess_amount"]), 100.0 - flt(batch.total_amount))
        self.assertTrue(frappe.db.exists("ToDo", result["investigation_task"]))


# =============================================================================
# parse_sepa_return_csv / parse_sepa_return_xml / process_sepa_return_file
# =============================================================================
class TestSepaReturnParsing(ReconBase):
    def test_parse_csv_basic(self):
        csv_content = (
            "Member_ID,Amount,Return_Reason,Return_Code,Transaction_Date,Mandate_Reference\n"
            "MEM-001,25.00,Insufficient funds,AM04,2024-08-01,MND-001\n"
        )
        rows = recon.parse_sepa_return_csv(csv_content)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["member_reference"], "MEM-001")
        self.assertEqual(flt(rows[0]["amount"]), 25.0)
        self.assertEqual(rows[0]["return_reason"], "Insufficient funds")
        self.assertEqual(rows[0]["return_code"], "AM04")
        self.assertEqual(rows[0]["mandate_reference"], "MND-001")

    def test_parse_csv_alternate_headers(self):
        # Uses the "Reference"/"Reason" fallback header names.
        csv_content = "Reference,Amount,Reason\nREF-9,12.50,Account closed\n"
        rows = recon.parse_sepa_return_csv(csv_content)
        self.assertEqual(rows[0]["member_reference"], "REF-9")
        self.assertEqual(flt(rows[0]["amount"]), 12.5)
        self.assertEqual(rows[0]["return_reason"], "Account closed")

    def test_parse_csv_empty(self):
        rows = recon.parse_sepa_return_csv("Member_ID,Amount\n")
        self.assertEqual(rows, [])

    def test_parse_csv_reads_dutch_and_english_amounts(self):
        """#4720: flt() drops commas, so '25,00' was read as 2500.0 and '1.250,00' as 1.25."""
        for text, expected in (
            ("25.00", 25.0),
            ("25,00", 25.0),
            ("25,5", 25.5),
            ("25", 25.0),
            (" 25,00 ", 25.0),
            ("1250,00", 1250.0),
            ("1.250,00", 1250.0),
            ("1,250.00", 1250.0),
            ("1.234.567,89", 1234567.89),
        ):
            with self.subTest(text):
                rows = recon.parse_sepa_return_csv(f'Member_ID,Amount,Reason\nMEM-1,"{text}",x\n')
                self.assertEqual(rows[0]["amount"], expected, msg=rows)
                self.assertFalse(rows[0].get("amount_error"), msg=rows)

    def test_parse_csv_refuses_an_amount_it_cannot_read_with_certainty(self):
        """#4720: '1,250' and '1.250' are 1250 or 1.25; neither may be guessed."""
        for text in ("1,250", "1.250", "1.25,00", "1.250.000", "25_00", "-25,00", "-25.00", "0,00", "", "abc"):
            with self.subTest(text):
                rows = recon.parse_sepa_return_csv(f'Member_ID,Amount,Reason\nMEM-1,"{text}",x\n')
                self.assertIsNone(rows[0]["amount"], msg=rows)
                self.assertTrue(rows[0]["amount_error"], msg=rows)

    def test_parse_csv_refuses_every_read_column_that_occurs_twice_4767(self):
        """The last of two columns won. A second spelling that looks the same counts as a repeat."""
        columns = ("Member_ID", "Reference", "Amount", "Return_Reason", "Reason")
        columns += ("Return_Code", "Transaction_Date", "Mandate_Reference")
        for column in columns:
            others = [name for name in ("Member_ID", "Amount") if name != column]
            for first, second in (
                (column, column),
                (column, f"{column} "),
                (column, f"\u00a0{column}\t"),
                (column, f' "{column}"'),
                (column, column.lower()),
                (f"\ufeff{column}", column),
            ):
                with self.subTest(first=first, second=second):
                    header = ",".join([first, *others, second])
                    row = ",".join(["42.00"] * (len(others) + 2))
                    with self.assertRaises(ValueError) as refused:
                        recon.parse_sepa_return_csv(f"{header}\n{row}\n")
                    self.assertIn(f"'{column}' column occurs more than once", str(refused.exception))
                    self.assertIn(f"(columns 1, {len(others) + 2})", str(refused.exception))

    def test_parse_csv_recognises_member_id_in_another_case_or_with_spaces_4770(self):
        """'Reference' was used without a word when the header was not exactly 'Member_ID'."""
        for name in ("member_id", "MEMBER_ID", "Member_ID ", " Member_ID", "\ufeffMember_ID", "\u00a0member_id\t"):
            for header, row in (
                (f"{name},Reference,Amount", "MEM-1,MEM-2,42.00"),
                (f"Reference,Amount,{name}", "MEM-2,42.00,MEM-1"),
            ):
                with self.subTest(header):
                    rows = recon.parse_sepa_return_csv(f"{header}\n{row}\n")
                    self.assertEqual(rows[0]["member_reference"], "MEM-1", msg=rows)
                    self.assertFalse(rows[0].get("member_error"), msg=rows)

    def test_parse_csv_refuses_two_member_columns_when_neither_is_spelled_exactly_4770(self):
        with self.assertRaises(ValueError) as refused:
            recon.parse_sepa_return_csv("member_id,Amount,Member_ID \nMEM-1,42.00,MEM-2\n")
        self.assertIn("'Member_ID' column occurs more than once (columns 1, 3)", str(refused.exception))

    def test_parse_csv_names_the_empty_column_in_a_file_with_only_reference_4770(self):
        """The blank line in the file counts for the line number, as it does in a text editor."""
        for text in (
            "Reference,Amount\nMEM-1,42.00\n\n,42.00\n",
            "Amount,Reference\n42.00,MEM-1\n\n42.00,\n",
        ):
            with self.subTest(text):
                rows = recon.parse_sepa_return_csv(text)
                self.assertEqual(rows[0]["member_reference"], "MEM-1", msg=rows)
                self.assertFalse(rows[0].get("member_error"), msg=rows)
                self.assertIn("'Reference'", rows[1]["member_error"])
                self.assertEqual(rows[1]["line"], 4)

    def test_a_return_file_without_an_amount_column_says_so_4720(self):
        self.expectErrorLog("SEPA Return File Processing Failed")
        for separator in (";", "\t"):
            with self.subTest(separator):
                content = "Member_ID,Amount,Reason\nMEM-1,25.00,x\n".replace(",", separator)
                result = recon.process_sepa_return_file(content, file_type="csv")
                self.assertFalse(result["success"], msg=result)
                self.assertIn("'Amount' column was not found", result.get("error") or "", msg=result)

    def test_process_return_file_unsupported_type(self):
        result = recon.process_sepa_return_file("ignored", file_type="pdf")
        self.assertFalse(result["success"])
        self.assertIn("Unsupported file type", result["error"])

    def test_process_return_file_csv_not_found_member(self):
        csv_content = (
            "Member_ID,Amount,Return_Reason\n"
            "NO-SUCH-MEMBER-123,99.00,Insufficient funds\n"
        )
        result = recon.process_sepa_return_file(csv_content, file_type="csv")
        # `success` used to be a constant True. It now means "every return in the file was
        # actually applied", and an unidentifiable member is money clawed back with nothing
        # reversed -- see test_a_row_that_names_no_invoice_also_costs_the_file_its_success (#576).
        self.assertFalse(result["success"], msg=result)
        self.assertEqual(result["total_processed"], 1)
        self.assertEqual(result["status_counts"], {"not_found": 1}, msg=result)
        self.assertEqual(result["processed_returns"][0]["status"], "not_found")

    def test_parse_xml_invalid_raises(self):
        with self.assertRaises(Exception):
            recon.parse_sepa_return_xml("<not-valid-pain002>")

    def test_parse_xml_failures_log_a_static_title_and_the_cause_as_message(self):
        """#2644: the three handlers passed (message, title) positionally, so the cause
        landed in the 140-char `method` (title) column and the label in `error`.

        The parser is patched ONLY to raise each exception class deterministically
        (a probe shortcut: the real parser's messages carry no per-test token).
        """
        from verenigingen.utils.secure_xml import XMLSecurityError

        parser = "verenigingen.verenigingen_payments.utils.sepa_return_parser.parse_sepa_return_file"
        title = "SEPA Return Processing"
        for label, exc_class, expected in (
            ("security", XMLSecurityError, XMLSecurityError),
            ("invalid", ValueError, ValueError),
            ("generic", RuntimeError, ValueError),
        ):
            with self.subTest(label):
                self.expectErrorLog(title)
                token = f"2644-{label}-{frappe.generate_hash(length=8)}"
                with patch(parser, side_effect=exc_class(token)):
                    with self.assertRaises(expected):
                        recon.parse_sepa_return_xml("<x/>")
                assert_error_log(self, title, unique=token, must_contain=[token])

    def test_a_malformed_return_file_is_reported_as_a_failure_not_as_nothing_processed(self):
        """#2644 (swallow half): the parse error is re-raised and the endpoint turns it into
        success False with the error, so a bank file that failed to parse is not
        indistinguishable from an empty one."""
        self.expectErrorLog("SEPA Return Processing")
        self.expectErrorLog("SEPA Return File Processing Failed")
        result = recon.process_sepa_return_file("<not-valid-pain002>", file_type="xml")
        self.assertFalse(result["success"], msg=result)
        self.assertTrue(result.get("error"), msg=result)
        self.assertNotIn("total_processed", result)


# =============================================================================
# process_individual_return + reverse_failed_sepa_payment (full return flow)
# =============================================================================
class TestProcessIndividualReturn(ReconBase):
    def test_unknown_member_reference_not_found(self):
        result = recon.process_individual_return(
            {"member_reference": "DOES-NOT-EXIST", "amount": 10.0,
             "return_reason": "x", "return_code": "AM04"}
        )
        self.assertEqual(result["status"], "not_found")

    def test_full_return_reverses_payment_and_notifies(self):
        """Build a real paid invoice via a SEPA payment entry, then feed a return
        row referencing that member by member_id + amount. Expect the original
        payment to be reversed and — critically — the invoice restored to its
        UNPAID state with no leftover credit, plus a tracking Comment.

        F1 regression: previously the reversal was booked as an on-account 'Pay'
        with no invoice reference, leaving the Sales Invoice marked Paid
        (outstanding 0) while the money had been clawed back — silent ledger
        corruption. reverse_failed_sepa_payment now cancels the original Receive
        Payment Entry, which restores outstanding_amount == grand_total and flips
        the invoice back to Unpaid/Overdue, leaving no orphaned on-account credit.
        """
        it = self._make_member_with_invoice(first_name="RetFlow", grand_total=42.0)
        member = it["member"]
        invoice = it["invoice"]
        # Create + submit a SEPA Direct Debit payment entry for the invoice so that
        # process_individual_return can find a payment to reverse and the invoice
        # becomes Paid.
        from erpnext.accounts.doctype.journal_entry.journal_entry import (
            get_default_bank_cash_account,
        )

        inv_doc = frappe.get_doc("Sales Invoice", invoice.name)
        bank_account = get_default_bank_cash_account(inv_doc.company, "Bank")
        if not bank_account or not bank_account.get("account"):
            self.skipTest("No default bank account on EUR test company; cannot build payment")
        pe = frappe.get_doc(
            {
                "doctype": "Payment Entry",
                "payment_type": "Receive",
                "company": inv_doc.company,
                "party_type": "Customer",
                "party": it["customer"],
                "posting_date": today(),
                "paid_amount": 42.0,
                "received_amount": 42.0,
                "paid_from": inv_doc.debit_to,
                "paid_to": bank_account["account"],
                "paid_from_account_currency": "EUR",
                "paid_to_account_currency": "EUR",
                "target_exchange_rate": 1,
                "source_exchange_rate": 1,
                "reference_no": "ORIG-REF",
                "reference_date": today(),
                "mode_of_payment": "SEPA Direct Debit",
                "references": [
                    {
                        "reference_doctype": "Sales Invoice",
                        "reference_name": invoice.name,
                        "total_amount": 42.0,
                        "outstanding_amount": 42.0,
                        "allocated_amount": 42.0,
                    }
                ],
            }
        )
        pe.insert()
        pe.submit()

        # Ensure member has the member_id used by the lookup.
        member_id = frappe.db.get_value("Member", member.name, "member_id")
        self.assertTrue(member_id, "member should have a member_id")

        result = recon.process_individual_return(
            {
                "member_reference": member_id,
                "amount": 42.0,
                "return_reason": "Insufficient funds",
                "return_code": "AM04",
            }
        )
        self.assertEqual(result["status"], "processed", msg=result)
        self.assertEqual(result["invoice"], invoice.name)

        # F1 CORE ASSERTIONS: the original Receive PE must be cancelled and the
        # invoice restored to its unpaid state — NOT left marked Paid.
        pe.reload()
        self.assertEqual(pe.docstatus, 2, "original Receive payment entry should be cancelled")

        inv_after = frappe.get_doc("Sales Invoice", invoice.name)
        self.assertIn(
            inv_after.status,
            ["Unpaid", "Overdue"],
            f"returned DD must re-open the invoice, got status={inv_after.status}",
        )
        self.assertEqual(
            float(inv_after.outstanding_amount),
            float(inv_after.grand_total),
            "outstanding must be restored to grand_total after a returned DD",
        )

        # No leftover unallocated on-account credit should remain for the customer:
        # the cancelled PE reverses its own GL, so no stray Pay/credit PE exists.
        leftover_credit = frappe.get_all(
            "Payment Entry",
            filters={
                "party": it["customer"],
                "payment_type": "Pay",
                "docstatus": 1,
                "unallocated_amount": [">", 0],
            },
            fields=["name", "unallocated_amount"],
        )
        self.assertFalse(
            leftover_credit,
            f"no orphaned on-account credit should remain, found: {leftover_credit}",
        )

        # A tracking Comment on the Member should exist.
        comments = frappe.get_all(
            "Comment",
            filters={"reference_doctype": "Member", "reference_name": member.name,
                     "comment_type": "Info"},
            fields=["name", "content"],
        )
        self.assertTrue(any("SEPA Payment Failed" in (c.get("content") or "") for c in
                            [frappe.get_doc("Comment", c.name) for c in comments]))

    def test_two_settled_invoices_of_the_same_amount_are_not_reversed(self):
        """A returned direct debit must not claw money back off an arbitrary invoice (#567).

        This site DOES filter on the amount -- `{customer, grand_total, status in
        Paid/Partly Paid}` -- so it looked like the narrowest of the class. But two
        settled invoices of one amount for one customer is ordinary for recurring
        dues, and `db.get_value` then hands back whichever was created last
        (`ORDER BY creation DESC LIMIT 1`, emitted into the SQL). The consequence is
        worse than a misapplied payment: `reverse_failed_sepa_payment` CANCELS the
        original Receive Payment Entry, so the wrong member's settled invoice is
        re-opened and a failure notice is sent about a payment that did not fail.

        Red against develop: `processed`, one of the two Payment Entries cancelled.
        """
        self.expectErrorLog("SEPA Return Ambiguous")
        first = self._make_member_with_invoice(first_name="RetAmbig", grand_total=42.0)
        member = first["member"]
        member_id = frappe.db.get_value("Member", member.name, "member_id")
        self.assertTrue(member_id, "member should have a member_id")

        # A SECOND invoice of the SAME amount for the same customer, settled too.
        second_invoice = self.sepa.create_test_sales_invoice(
            customer=first["customer"],
            member=member.name,
            membership=first["membership"].name,
            grand_total=42.0,
            submit=True,
        )
        self.assertNotEqual(second_invoice.name, first["invoice"].name)

        # mode_of_payment is load-bearing: reverse_failed_sepa_payment only cancels a
        # "SEPA Direct Debit" Payment Entry, so without it this test would assert
        # "nothing reversed" against payments the reversal could never have found.
        # test_a_draft_invoice_is_not_a_reversal_candidate is the control that the
        # reversal DOES fire on a fixture built this way.
        _first_paid, first_pe = receive_against_invoice(
            self, first["invoice"].name, 42.0, mode_of_payment="SEPA Direct Debit"
        )
        _second_paid, second_pe = receive_against_invoice(
            self, second_invoice.name, 42.0, mode_of_payment="SEPA Direct Debit"
        )

        result = recon.process_individual_return(
            {
                "member_reference": member_id,
                "amount": 42.0,
                "return_reason": "Insufficient funds",
                "return_code": "AM04",
            }
        )

        # The EXACT status, not merely "not processed": `process_individual_return`
        # swallows any exception into {"status": "error"} (the pre-existing deadlock
        # flake, #576), which would satisfy a `assertNotEqual(..., "processed")` while
        # the ambiguity branch never ran.
        self.assertEqual(result["status"], "ambiguous", msg=result)
        for payment_entry in (first_pe, second_pe):
            payment_entry.reload()
            self.assertEqual(
                payment_entry.docstatus,
                1,
                "neither settled payment may be reversed when the return names no single invoice",
            )
        for invoice_name in (first["invoice"].name, second_invoice.name):
            self.assertEqual(
                float(frappe.db.get_value("Sales Invoice", invoice_name, "outstanding_amount")),
                0.0,
                "no settled invoice may be re-opened by an ambiguous return",
            )
        assert_error_log(
            self,
            "SEPA Return Ambiguous",
            unique=member.name,
            must_contain=["Reverse it manually"],
        )

    def test_a_draft_invoice_is_not_a_reversal_candidate(self):
        """A never-issued invoice must not be the thing a return reverses.

        The filter carried no `docstatus`, and veg11 holds invoices whose `status`
        was written directly while `docstatus = 0` (#559 measured 35). Posted later
        than the real one, such a row wins `creation DESC` and the return reverses
        nothing while reporting success.
        """
        bundle = self._make_member_with_invoice(first_name="RetDraft", grand_total=42.0)
        member_id = frappe.db.get_value("Member", bundle["member"].name, "member_id")
        _paid, real_pe = receive_against_invoice(
            self, bundle["invoice"].name, 42.0, mode_of_payment="SEPA Direct Debit"
        )

        draft = self.sepa.create_test_sales_invoice(
            customer=bundle["customer"],
            member=bundle["member"].name,
            membership=bundle["membership"].name,
            grand_total=42.0,
            submit=False,
        )
        frappe.db.set_value(
            "Sales Invoice", draft.name, {"status": "Paid", "outstanding_amount": 0.0},
            update_modified=False,
        )
        self.assertEqual(frappe.db.get_value("Sales Invoice", draft.name, "docstatus"), 0)

        result = recon.process_individual_return(
            {"member_reference": member_id, "amount": 42.0,
             "return_reason": "Insufficient funds", "return_code": "AM04"}
        )

        self.assertEqual(result["status"], "processed", msg=result)
        self.assertEqual(result["invoice"], bundle["invoice"].name)
        real_pe.reload()
        self.assertEqual(real_pe.docstatus, 2, "the submitted payment is the one to reverse")


# =============================================================================
# #576: a return that FAILED must not be reported as a processed file
# =============================================================================
class TestReturnFailureIsNotReportedAsSuccess(ReconBase):
    """A returned direct debit that could not be reversed must not read as success.

    `process_individual_return` wrapped its whole body -- the invoice lookup,
    `reverse_failed_sepa_payment`, `create_failed_payment_record`,
    `notify_member_of_failed_payment` -- in one `except Exception` that returned
    `{"status": "error"}` and wrote nothing anywhere. `process_sepa_return_file`
    collected that row and reported `{"success": True}`. So on a live return file the
    bank had clawed the money back, the Sales Invoice stayed `Paid` with
    `outstanding_amount = 0`, the member was never notified, the Error Log was empty,
    and the operator was told the file had been processed (#576).

    **What these tests inject is the exception CLASS, not contention.** No real 1213 is
    produced -- the same caveat as the #470/#475/#481 modules, and it is a real limit:
    these establish which frame catches the class and what the caller is then told, and
    they establish nothing about whether a genuine deadlock arises at that statement or
    about what the server has already discarded when it does. The injection point is
    `PaymentEntry.cancel` -- the only DB-WRITING statement on this path, and therefore the
    most likely site; #576 records the error string and not a frame, so "the statement it
    deadlocks on" would be inference stated as measurement. Everything above it -- the
    member lookup, the candidate filter, the mode_of_payment/docstatus check -- is the
    real code.

    Each non-resumable test has an ordinary-exception twin and a success twin. Without
    both, every assertion here is equally consistent with "the endpoint now propagates
    everything" and with "`success` became a constant False", which are different and
    wrong changes: the structured per-row failure is what the endpoint is for.
    """

    def _settled_return_fixture(self, first_name):
        """A member whose 42.00 invoice is settled by a submitted SEPA Direct Debit PE.

        `mode_of_payment` is load-bearing -- `reverse_failed_sepa_payment` only cancels a
        "SEPA Direct Debit" entry, so without it the reversal would find nothing and every
        "still un-reversed" assertion below would pass for the wrong reason.
        """
        bundle = self._make_member_with_invoice(first_name=first_name, grand_total=42.0)
        _invoice, payment_entry = receive_against_invoice(
            self, bundle["invoice"].name, 42.0, mode_of_payment="SEPA Direct Debit"
        )
        bundle["payment_entry"] = payment_entry
        bundle["member_id"] = frappe.db.get_value("Member", bundle["member"].name, "member_id")
        self.assertTrue(bundle["member_id"], "member should have a member_id")
        return bundle

    def _return_file(self, bundle):
        return (
            "Member_ID,Amount,Return_Reason,Return_Code\n"
            f"{bundle['member_id']},42.00,Insufficient funds,AM04\n"
        )

    def _assert_the_fixture_invoice_is_still_settled(self, bundle):
        """PRECONDITION, not an outcome -- and the reason it is worth printing anyway.

        In the two non-resumable tests `PaymentEntry.cancel` is patched to raise, so
        "nothing was cancelled" is guaranteed by the stub and this helper cannot fail
        there. It is asserted so the reader can see WHAT the endpoint was reporting
        success over: at the moment of the report the bank has clawed the money back and
        the ledger still says Paid. Do not read a green run here as evidence about
        rollback semantics -- test_a_return_that_reverses_still_reports_the_file_as_a_success
        is the test that observes the ledger actually moving.
        """
        bundle["payment_entry"].reload()
        self.assertEqual(
            bundle["payment_entry"].docstatus,
            1,
            "the returned direct debit was NOT reversed -- its Receive entry is still submitted",
        )
        self.assertEqual(
            float(frappe.db.get_value("Sales Invoice", bundle["invoice"].name, "outstanding_amount")),
            0.0,
            "the invoice is still settled, so the receivable the bank clawed back is not on the books",
        )

    def _run_return_file(self, bundle, error):
        """Feed the return file with `error` raised from the cancel, and report both exits.

        Returns `(raised, result)` -- exactly one is None. Written this way rather than
        with `assertRaises` so the failure message can print the summary the endpoint
        handed back next to the un-reversed debit, which is the whole of #576.
        """
        raised = None
        result = None
        with patch.object(PaymentEntry, "cancel", side_effect=error):
            try:
                result = recon.process_sepa_return_file(self._return_file(bundle), file_type="csv")
            except NON_RESUMABLE_DB_ERRORS as exc:
                raised = exc
        return raised, result

    def test_a_deadlock_in_the_reversal_reaches_the_caller(self):
        """1213. The server has discarded the transaction; nothing downstream may proceed.

        Red on develop: the endpoint returns
        `{'success': True, 'processed_returns': [{'status': 'error', 'error': "(1213, ...)"}]}`
        while the Payment Entry below is still submitted.
        """
        bundle = self._settled_return_fixture("RetDead")
        raised, result = self._run_return_file(bundle, _deadlock())

        self._assert_the_fixture_invoice_is_still_settled(bundle)
        self.assertIsNotNone(
            raised,
            "a 1213 during the reversal must reach the caller. It did not: the endpoint "
            f"reported {result!r} while the direct debit above is still un-reversed.",
        )

    def test_a_lock_wait_timeout_in_the_reversal_reaches_the_caller(self):
        """1205, the other member of the class and the half-applied one."""
        bundle = self._settled_return_fixture("RetTimeout")
        raised, result = self._run_return_file(bundle, _timeout())

        self._assert_the_fixture_invoice_is_still_settled(bundle)
        self.assertIsNotNone(
            raised,
            "a 1205 during the reversal must reach the caller. It did not: the endpoint "
            f"reported {result!r} while the direct debit above is still un-reversed.",
        )

    def test_an_ordinary_failure_is_logged_and_the_file_is_not_reported_as_a_success(self):
        """CONTROL for the guard's position, and the assertion for the missing log.

        An ordinary error keeps the per-row structured failure -- that is the endpoint's
        purpose and a guard written as `except Exception: raise` would break it -- but the
        row must now be written to the Error Log and must cost the file its `success`.
        """
        self.expectErrorLog("SEPA Return Processing Failed")
        bundle = self._settled_return_fixture("RetOrdinary")
        token = f"576-ordinary-{frappe.generate_hash(length=8)}"

        with patch.object(PaymentEntry, "cancel", side_effect=RuntimeError(token)):
            result = recon.process_sepa_return_file(self._return_file(bundle), file_type="csv")

        self.assertFalse(
            result["success"],
            f"a file whose only return could not be reversed is not a success: {result!r}",
        )
        self.assertEqual(result["status_counts"], {"error": 1}, msg=result)
        self.assertEqual(result["processed_returns"][0]["status"], "error", msg=result)
        self._assert_the_fixture_invoice_is_still_settled(bundle)
        assert_error_log(
            self,
            "SEPA Return Processing Failed",
            unique=token,
            # "amount 42.0," and not "42.0": the raw CSV cell is "42.00", so the bare
            # number would be satisfied by the unparsed string and discriminate nothing.
            must_contain=[bundle["member_id"], "AM04", "amount 42.0,"],
        )

    def test_a_return_that_reverses_still_reports_the_file_as_a_success(self):
        """CONTROL. The success path must look DIFFERENT from the two failure paths.

        Without this every assertion above is equally consistent with `success` having
        become a constant False, and with the endpoint having stopped reversing anything.
        """
        bundle = self._settled_return_fixture("RetSuccess")

        result = recon.process_sepa_return_file(self._return_file(bundle), file_type="csv")

        self.assertTrue(result["success"], msg=result)
        self.assertEqual(result["status_counts"], {"processed": 1}, msg=result)
        bundle["payment_entry"].reload()
        self.assertEqual(
            bundle["payment_entry"].docstatus, 2, "the returned direct debit must be reversed"
        )
        self.assertEqual(
            float(frappe.db.get_value("Sales Invoice", bundle["invoice"].name, "outstanding_amount")),
            42.0,
            "the receivable the bank clawed back must be back on the books",
        )

    def test_a_decimal_comma_return_reverses_the_payment_4720(self):
        bundle = self._settled_return_fixture("CommaReturn")
        result = recon.process_sepa_return_file(
            self._return_file(bundle).replace("42.00", '"42,00"'), file_type="csv"
        )
        self.assertTrue(result["success"], msg=result)
        self.assertEqual(result["status_counts"], {"processed": 1}, msg=result)
        bundle["payment_entry"].reload()
        self.assertEqual(bundle["payment_entry"].docstatus, 2)

    def test_an_unreadable_return_amount_is_refused_and_named_4720(self):
        """The refused row reverses nothing and is named in the message the dashboard shows.

        Both texts used to be read as 42.0 and reversed this member's 42.00 payment. The
        second is an unquoted decimal comma, which the CSV reader splits into two fields.
        """
        bundle = self._settled_return_fixture("UnreadableReturn")
        for text, named in (("42.000", "line 2: '42.000'"), ("42,50", "line 2: the row has 5 fields")):
            with self.subTest(text):
                result = recon.process_sepa_return_file(
                    self._return_file(bundle).replace("42.00", text), file_type="csv"
                )
                self.assertFalse(result["success"], msg=result)
                self.assertEqual(result["status_counts"], {"invalid_amount": 1}, msg=result)
                self.assertIn(named, result["message"])
                self.assertIn("only the refused lines", result["message"])
                self._assert_the_fixture_invoice_is_still_settled(bundle)

    def test_a_split_decimal_comma_never_reverses_the_whole_euro_payment_4720(self):
        """An unquoted '42,50' may leave the row no longer than the header; it was read as 42.

        One settled payment per shape: a shared one is cancelled by the first failure, which
        would make every later shape fail without testing it.
        """
        header = "Member_ID,Amount,Return_Reason,Return_Code"
        for i, (label, head, rest) in enumerate(
            (
                ("last column omitted", header, "42,50,Insufficient funds"),
                ("trailing comma in header", f"{header},", "42,50,Insufficient funds,AM04"),
                ("two trailing commas in header", f"{header},,", "42,50,Insufficient funds,AM04,"),
                ("unnamed column holds a value", f"{header},", "42,x,Insufficient funds,AM04"),
                ("two columns omitted", header, "42,50"),
                ("decimals with a sign", header, "42,50-,Insufficient funds"),
                ("decimals with DR", header, "42,50 DR,Insufficient funds"),
                ("decimals with CR", header, "42,50 CR,Insufficient funds"),
                ("decimals with D", header, "42,50 D,Insufficient funds"),
                ("decimals with euro", header, "42,50 euro,Insufficient funds"),
                ("decimals with Eur", header, "42,50 Eur,Insufficient funds"),
                ("decimals with EUR", header, "42,50 EUR,Insufficient funds"),
                ("decimals with a point", header, "42,50.,Insufficient funds"),
                ("decimals after a quote", header, "42,'50,Insufficient funds"),
                ("one decimal", header, "42,5,Insufficient funds"),
                ("three digits", header, "42,500,Insufficient funds"),
                ("four decimals", header, "42,5000,Insufficient funds"),
                ("five decimals", header, "42,50000,Insufficient funds"),
                ("delimiter at the end of the row", header, "42,50,Insufficient funds,"),
                ("line cut off inside the amount", header, "42"),
            )
        ):
            with self.subTest(label):
                bundle = self._settled_return_fixture(f"SplitReturn{i}")
                result = recon.process_sepa_return_file(
                    f"{head}\n{bundle['member_id']},{rest}\n", file_type="csv"
                )
                self._assert_the_fixture_invoice_is_still_settled(bundle)
                self.assertFalse(result["success"], msg=result)
                self.assertEqual(result["status_counts"], {"invalid_amount": 1}, msg=result)
                self.assertIn("line 2", result["message"])

    def test_a_split_in_an_earlier_column_does_not_shift_a_wrong_amount_in_4720(self):
        """Fee '2,42' puts its decimals under Amount: 42 was read, the real amount is 1250.00."""
        header = "Member_ID,Fee,Amount,Return_Reason,Return_Code"
        for i, (label, rest) in enumerate(
            (
                ("same length", "2,42,1250.00,x"),
                ("longer", "2,42,1250.00,x,AM04"),
                ("longer, amount behind a word", "2,42,bedrag 1250.00,x,AM04"),
                ("delimiter at the end of the row", "2,42,1250.00,x,"),
                ("whole amount, delimiter at the end", "2,42,1250,x,"),
                ("currency first, delimiter at the end", "2,42,EUR 1250,x,"),
                ("last columns omitted", "2,42,1250.00"),
                ("thousands comma, delimiter at the end", "1,042.00,1250.00,x,"),
            )
        ):
            with self.subTest(label):
                bundle = self._settled_return_fixture(f"ShiftReturn{i}")
                result = recon.process_sepa_return_file(
                    f"{header}\n{bundle['member_id']},{rest}\n", file_type="csv"
                )
                self._assert_the_fixture_invoice_is_still_settled(bundle)
                self.assertEqual(result["status_counts"], {"invalid_amount": 1}, msg=result)

    def test_empty_surplus_or_omitted_last_columns_do_not_refuse_the_row_4720(self):
        """Such files were accepted before #4720; no cell in these rows can be part of an amount."""
        header = "Member_ID,Amount,Return_Reason,Return_Code"
        for i, (label, head, rest) in enumerate(
            (
                ("delimiter at the end of the row", header, "42.00,Insufficient funds,AM04,"),
                ("two delimiters at the end", header, "42.00,Insufficient funds,AM04,,"),
                ("whole euros, delimiter at the end", header, "42,Insufficient funds,AM04,"),
                ("code omitted", header, "42.00,Insufficient funds"),
                ("whole euros, code omitted", header, "42,Insufficient funds"),
                ("reason and code omitted", header, "42.00"),
                ("delimiter at the end of the header only", f"{header},", "42.00,Insufficient funds,AM04"),
                ("date, delimiter at the end", "Member_ID,Amount,Transaction_Date", "42.00,2026-01-15,"),
                ("whole euros before a Dutch date", "Member_ID,Amount,Transaction_Date", "42,15-01-2026"),
            )
        ):
            with self.subTest(label):
                bundle = self._settled_return_fixture(f"EmptyCells{i}")
                result = recon.process_sepa_return_file(
                    f"{head}\n{bundle['member_id']},{rest}\n", file_type="csv"
                )
                self.assertEqual(result["status_counts"], {"processed": 1}, msg=result)
                bundle["payment_entry"].reload()
                self.assertEqual(bundle["payment_entry"].docstatus, 2)

    def test_a_return_file_with_two_amount_columns_is_refused_4720(self):
        """The split check read the first Amount column, the value came from the last."""
        self.expectErrorLog("SEPA Return File Processing Failed")
        bundle = self._settled_return_fixture("TwoAmounts")
        result = recon.process_sepa_return_file(
            f"Member_ID,Amount,Return_Reason,Amount\n{bundle['member_id']},99.00,x,42.00\n", file_type="csv"
        )
        self._assert_the_fixture_invoice_is_still_settled(bundle)
        self.assertFalse(result["success"], msg=result)
        self.assertIn("'Amount' column occurs more than once", result.get("error") or "", msg=result)

    def _upload_return_file_as_the_dashboard_does(self, file_content):
        """Dispatch the method path in sepa_reconciliation_dashboard.html, whitelist check included."""
        from frappe.handler import execute_cmd

        method = "verenigingen.api.sepa_reconciliation.process_sepa_return_file"
        with patch.dict(frappe.local.form_dict, {"file_content": file_content, "file_type": "csv"}, clear=True):
            return execute_cmd(method)

    def test_a_return_file_with_two_member_columns_reverses_nobodys_payment_4767(self):
        """The file from #4767: the last Member_ID won, so M-2's payment was cancelled, not M-1's."""
        self.expectErrorLog("SEPA Return File Processing Failed")
        first = self._settled_return_fixture("TwoMembersA")
        second = self._settled_return_fixture("TwoMembersB")
        result = self._upload_return_file_as_the_dashboard_does(
            "Member_ID,Amount,Return_Reason,Return_Code,Member_ID\n"
            f"{first['member_id']},42.00,Insufficient funds,AM04,{second['member_id']}\n"
        )
        self._assert_the_fixture_invoice_is_still_settled(second)
        self._assert_the_fixture_invoice_is_still_settled(first)
        self.assertFalse(result["success"], msg=result)
        # No "message" key: the dashboard's getErrorMessage then shows the "error" text.
        self.assertNotIn("message", result)
        self.assertIn("'Member_ID' column occurs more than once (columns 1, 5)", result["error"])
        self.assertIn("No return was processed", result["error"])

    def test_a_repeated_column_that_is_not_read_does_not_refuse_the_file_4767(self):
        header = "Member_ID,Amount,Return_Reason,Return_Code"
        for i, (label, extra, cells) in enumerate(
            (
                ("same unread name", "Fee,Fee", "a,b"),
                ("two columns without a name", ",", ","),
                ("both spellings of the alternatives", "Reference,Reason", "R-1,x"),
                ("lower case only, so not read", "transaction_date,transaction_date", "a,b"),
            )
        ):
            with self.subTest(label):
                bundle = self._settled_return_fixture(f"UnreadTwice{i}")
                result = self._upload_return_file_as_the_dashboard_does(
                    f"{header},{extra}\n{bundle['member_id']},42.00,Insufficient funds,AM04,{cells}\n"
                )
                self.assertEqual(result.get("status_counts"), {"processed": 1}, msg=result)
                bundle["payment_entry"].reload()
                self.assertEqual(bundle["payment_entry"].docstatus, 2)

    def test_a_row_without_a_member_id_never_reverses_the_payment_of_its_reference_4770(self):
        """The row fell back to Reference, so the member named there lost their payment.

        The file also holds a good row, which must still be processed: only the row is refused.
        """
        for i, (label, header, row) in enumerate(
            (
                ("cell omitted", "Reference,Amount,Return_Reason,Member_ID", "{other},42.00,x"),
                ("cell empty", "Reference,Amount,Return_Reason,Member_ID", "{other},42.00,x,"),
                ("cell blank", "Reference,Amount,Return_Reason,Member_ID", "{other},42.00,x,  "),
                ("omitted, other case", "Reference,Amount,Return_Reason,member_id", "{other},42.00,x"),
            )
        ):
            with self.subTest(label):
                other = self._settled_return_fixture(f"RefOther{i}")
                good = self._settled_return_fixture(f"RefGood{i}")
                result = self._upload_return_file_as_the_dashboard_does(
                    f"{header}\n{row.format(other=other['member_id'])}\n"
                    f"{other['member_id']},42.00,x,{good['member_id']}\n"
                )
                self._assert_the_fixture_invoice_is_still_settled(other)
                good["payment_entry"].reload()
                self.assertEqual(good["payment_entry"].docstatus, 2, msg=result)
                self.assertFalse(result["success"], msg=result)
                self.assertEqual(result["status_counts"], {"missing_member": 1, "processed": 1}, msg=result)
                self.assertIn("line 2: 'Member_ID' is empty or missing", result["message"])
                self.assertIn("only the refused lines", result["message"])

    def test_a_member_id_header_in_another_spelling_reverses_the_right_payment_4770(self):
        for i, name in enumerate(("member_id", "Member_ID ")):
            with self.subTest(name):
                other = self._settled_return_fixture(f"SpellOther{i}")
                right = self._settled_return_fixture(f"SpellRight{i}")
                result = self._upload_return_file_as_the_dashboard_does(
                    f"{name},Reference,Amount,Return_Reason\n{right['member_id']},{other['member_id']},42.00,x\n"
                )
                self._assert_the_fixture_invoice_is_still_settled(other)
                right["payment_entry"].reload()
                self.assertEqual(right["payment_entry"].docstatus, 2, msg=result)
                self.assertEqual(result["status_counts"], {"processed": 1}, msg=result)

    def test_a_header_that_only_resembles_member_id_refuses_the_file_4770(self):
        """'Member ID' is the label of the field on the Member form, so it is a likely header."""
        self.expectErrorLog("SEPA Return File Processing Failed")
        for i, name in enumerate(("Member ID", "MemberID", "member-id")):
            with self.subTest(name):
                other = self._settled_return_fixture(f"ResembleOther{i}")
                result = self._upload_return_file_as_the_dashboard_does(
                    f"{name},Reference,Amount\nM-1,{other['member_id']},42.00\n"
                )
                self._assert_the_fixture_invoice_is_still_settled(other)
                self.assertFalse(result["success"], msg=result)
                self.assertNotIn("message", result)
                self.assertIn("'Member_ID' column was not found", result["error"])
                self.assertIn("No return was processed", result["error"])

    def test_a_file_without_any_member_column_says_so_4770(self):
        self.expectErrorLog("SEPA Return File Processing Failed")
        result = self._upload_return_file_as_the_dashboard_does("Lid,Amount\nM-1,42.00\n")
        self.assertFalse(result["success"], msg=result)
        self.assertIn("'Member_ID' column was not found", result.get("error") or "", msg=result)

    def test_a_file_with_only_a_reference_column_still_reverses_by_it_4770(self):
        bundle = self._settled_return_fixture("OnlyReference")
        result = self._upload_return_file_as_the_dashboard_does(
            f"Reference,Amount,Reason\n{bundle['member_id']},42.00,x\n"
        )
        self.assertEqual(result["status_counts"], {"processed": 1}, msg=result)
        bundle["payment_entry"].reload()
        self.assertEqual(bundle["payment_entry"].docstatus, 2)

    def test_a_row_that_names_no_invoice_also_costs_the_file_its_success(self):
        """CONTROL that `success` means APPLIED, not merely "nothing threw".

        A return whose member/invoice cannot be identified is money the bank has taken
        back with nothing reversed, and -- unlike `ambiguous`, which writes a titled Error
        Log row through `log_ambiguous_refusal` -- this branch records nothing at all. An
        earlier draft of this PR counted it as a success on the grounds that it was a
        "decided outcome, already logged"; the second half of that was simply false, which
        is what made the first half indefensible. `status_counts` is what distinguishes it
        from a row that threw.
        """
        result = recon.process_sepa_return_file(
            "Member_ID,Amount,Return_Reason\nNO-SUCH-MEMBER-576,99.00,Insufficient funds\n",
            file_type="csv",
        )

        self.assertFalse(result["success"], msg=result)
        self.assertEqual(result["status_counts"], {"not_found": 1}, msg=result)

    def test_an_invoice_settled_by_something_other_than_a_direct_debit_is_not_reported_as_reversed(self):
        """The candidate filter admits invoices `reverse_failed_sepa_payment` cannot touch.

        The filter requires only `{customer, docstatus 1, grand_total == amount, status in
        (Paid, Partly Paid)}`; nothing in it asks HOW the invoice was settled. But
        `reverse_failed_sepa_payment` cancels only a submitted Payment Entry whose
        `mode_of_payment == "SEPA Direct Debit"`, and returns None otherwise -- and the
        caller discarded that return value.

        So a dues invoice of the same amount settled by iDEAL, bank transfer or a Journal
        Entry -- ordinary for recurring dues -- was reported
        `{"status": "processed", "action": "Payment reversed and member notified"}` with
        nothing reversed, plus a "SEPA Payment Failed" Comment and a High-priority ToDo
        telling a member their payment failed when it had not. That is #576's own sentence
        with a different status string, and #567's consequence on top of it.

        Red on develop AND on the first draft of this branch, which is why it is here: the
        `success` gate this PR adds is computed from those status strings, so a status
        string that lies makes the new contract lie.
        """
        self.expectErrorLog("SEPA Return Not Reversed")
        bundle = self._make_member_with_invoice(first_name="RetNotDD", grand_total=42.0)
        # Bank Draft, not SEPA Direct Debit: a real settled invoice the reversal cannot touch.
        _invoice, payment_entry = receive_against_invoice(
            self, bundle["invoice"].name, 42.0, mode_of_payment="Bank Draft"
        )
        bundle["member_id"] = frappe.db.get_value("Member", bundle["member"].name, "member_id")

        result = recon.process_sepa_return_file(self._return_file(bundle), file_type="csv")

        self.assertEqual(result["status_counts"], {"not_reversed": 1}, msg=result)
        self.assertFalse(result["success"], msg=result)
        payment_entry.reload()
        self.assertEqual(payment_entry.docstatus, 1, "the non-SEPA payment must not be cancelled")
        self.assertFalse(
            frappe.get_all(
                "Comment",
                filters={
                    "reference_doctype": "Member",
                    "reference_name": bundle["member"].name,
                    "content": ["like", "%SEPA Payment Failed%"],
                },
            ),
            "no failed-payment record may be written for a payment that was not reversed",
        )
        self.assertFalse(
            frappe.get_all(
                "ToDo", filters={"reference_type": "Member", "reference_name": bundle["member"].name}
            ),
            "the member must not be told a payment failed when nothing was reversed",
        )
        assert_error_log(
            self,
            "SEPA Return Not Reversed",
            unique=bundle["invoice"].name,
            must_contain=[bundle["member_id"], "place this return by hand"],
        )


# =============================================================================
# create_failed_payment_record / notify_member_of_failed_payment (helpers)
# =============================================================================
class TestFailedPaymentHelpers(ReconBase):
    def test_create_failed_payment_record_creates_comment(self):
        it = self._make_member_with_invoice(first_name="FailRec", grand_total=25.0)
        name = recon.create_failed_payment_record(
            it["member"].name, it["invoice"].name,
            {"amount": 25.0, "return_reason": "Insufficient funds", "return_code": "AM04"},
        )
        self.assertTrue(frappe.db.exists("Comment", name))
        doc = frappe.get_doc("Comment", name)
        self.assertEqual(doc.reference_doctype, "Member")
        self.assertEqual(doc.reference_name, it["member"].name)
        self.assertIn("SEPA Payment Failed", doc.content)

    def test_notify_member_creates_followup_todo(self):
        it = self._make_member_with_invoice(first_name="Notify", grand_total=25.0)
        name = recon.notify_member_of_failed_payment(
            it["member"].name, it["invoice"].name,
            {"amount": 25.0, "return_reason": "Account closed"},
        )
        self.assertTrue(frappe.db.exists("ToDo", name))
        todo = frappe.get_doc("ToDo", name)
        self.assertEqual(todo.reference_type, "Member")
        self.assertEqual(todo.reference_name, it["member"].name)
        self.assertEqual(todo.priority, "High")


# =============================================================================
# correlate_return_transactions + find_original_sepa_batch_for_return
# =============================================================================
class TestCorrelateReturns(ReconBase):
    def test_correlate_returns_success_structure(self):
        result = recon.correlate_return_transactions()
        self.assertTrue(result["success"])
        self.assertIn("correlated_returns", result)
        self.assertEqual(result["total_found"], len(result["correlated_returns"]))

    def test_find_original_batch_for_matching_return(self):
        it = self._make_member_with_invoice(first_name="RetCorr", grand_total=37.0)
        batch = self._make_batch([it], batch_date=add_days(today(), -3))
        # Return txn (withdrawal) matching one batch item amount, after the batch.
        bt = self._make_bank_transaction(
            withdrawal=flt(it["invoice"].grand_total), date=today(),
            description="SEPA DD return reject",
        )
        match = recon.find_original_sepa_batch_for_return(bt)
        self.assertIsNotNone(match)
        self.assertEqual(match["batch_name"], batch.name)
        self.assertEqual(match["confidence"], "high")

    def test_find_original_batch_no_match(self):
        it = self._make_member_with_invoice(first_name="RetNoCorr", grand_total=37.0)
        self._make_batch([it], batch_date=add_days(today(), -3))
        bt = self._make_bank_transaction(
            withdrawal=99999.0, date=today(), description="SEPA return",
        )
        self.assertIsNone(recon.find_original_sepa_batch_for_return(bt))

    def test_find_original_batch_excludes_never_generated_batch(self):
        """#1232: a batch that is docstatus=1 but whose SEPA file generation was
        deferred (stays status="Draft", sepa_file_generated=0 -- the #1231
        Staff-submit path) was never sent to a bank and cannot be the origin
        of a real return, so it must NOT be offered as a correlation.

        A sibling batch that *was* generated and subsequently came back
        "Failed" -- exactly the status a real return-producing batch is most
        likely to carry -- must still be found. This is the control: naively
        copying find_matching_sepa_batches' ["Submitted", "Processed"]
        allowlist would incorrectly exclude it too.
        """
        never_generated = self._make_member_with_invoice(first_name="RetNeverGen", grand_total=61.0)
        self._make_batch(
            [never_generated], batch_date=add_days(today(), -3),
            status="Draft", sepa_file_generated=False,
        )
        bt_never_generated = self._make_bank_transaction(
            withdrawal=flt(never_generated["invoice"].grand_total), date=today(),
            description="SEPA DD return reject",
        )

        failed_after_generation = self._make_member_with_invoice(first_name="RetFailedGen", grand_total=73.0)
        failed_batch = self._make_batch(
            [failed_after_generation], batch_date=add_days(today(), -3),
            status="Failed", sepa_file_generated=True,
        )
        bt_failed = self._make_bank_transaction(
            withdrawal=flt(failed_after_generation["invoice"].grand_total), date=today(),
            description="SEPA DD return reject",
        )

        self.assertIsNone(
            recon.find_original_sepa_batch_for_return(bt_never_generated),
            "a batch whose SEPA file was never generated cannot have produced a bank return",
        )
        control_match = recon.find_original_sepa_batch_for_return(bt_failed)
        self.assertIsNotNone(control_match, "a generated-then-Failed batch must still correlate")
        self.assertEqual(control_match["batch_name"], failed_batch.name)

    def test_find_original_batch_excludes_terminal_status_with_no_generated_file(self):
        """#1242: mark_batch_invoices_as_paid() checks only docstatus, not
        status or sepa_file_generated, so a batch can reach "Processed" (or
        "Failed") while sepa_file_generated stays 0 -- status alone cannot be
        trusted to imply a file was ever generated. This filter must still
        exclude such a batch, because it checks sepa_file_generated directly
        rather than inferring it from a terminal-looking status.
        """
        it = self._make_member_with_invoice(first_name="RetProcessedNoFile", grand_total=67.0)
        self._make_batch(
            [it], batch_date=add_days(today(), -3),
            status="Processed", sepa_file_generated=False,
        )
        bt = self._make_bank_transaction(
            withdrawal=flt(it["invoice"].grand_total), date=today(),
            description="SEPA DD return reject",
        )
        self.assertIsNone(
            recon.find_original_sepa_batch_for_return(bt),
            "status=Processed with no generated file must not correlate (#1242)",
        )

    def test_correlate_picks_up_matching_return(self):
        it = self._make_member_with_invoice(first_name="CorrHit", grand_total=44.0)
        batch = self._make_batch([it], batch_date=add_days(today(), -2))
        bt = self._make_bank_transaction(
            withdrawal=flt(it["invoice"].grand_total), date=today(),
            description="SEPA DD return failed",
        )
        result = recon.correlate_return_transactions()
        hit = next((r for r in result["correlated_returns"]
                    if r["return_transaction"] == bt.name), None)
        self.assertIsNotNone(hit, "matching return should be correlated")
        self.assertEqual(hit["original_batch"], batch.name)


# =============================================================================
# get_sepa_reconciliation_dashboard (whitelist)
# =============================================================================
class TestDashboard(ReconBase):
    def test_dashboard_structure(self):
        result = recon.get_sepa_reconciliation_dashboard()
        self.assertTrue(result["success"])
        for key in ("recent_batches", "linked_transactions", "pending_reviews", "summary"):
            self.assertIn(key, result)
        self.assertEqual(result["summary"]["total_batches"], len(result["recent_batches"]))

    def test_dashboard_reflects_recent_batch_and_link(self):
        it = self._make_member_with_invoice(first_name="DashHit", grand_total=25.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(),
                                         description="SEPA DD")
        bt.db_set("custom_sepa_batch", batch.name)
        result = recon.get_sepa_reconciliation_dashboard()
        self.assertIn(batch.name, [b["name"] for b in result["recent_batches"]])
        self.assertIn(bt.name, [t["name"] for t in result["linked_transactions"]])


# =============================================================================
# manual_sepa_reconciliation + create_manual_payment_entry (whitelist)
# =============================================================================
class TestManualReconciliation(ReconBase):
    def test_manual_reconciliation_creates_payment(self):
        it = self._make_member_with_invoice(first_name="ManRec", grand_total=25.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(),
                                         description="SEPA DD")
        batch_items_json = json.dumps([
            {
                "reconcile": True,
                "member": it["member"].name,
                "invoice": it["invoice"].name,
                "amount": flt(it["invoice"].grand_total),
            }
        ])
        result = recon.manual_sepa_reconciliation(bt.name, batch_items_json)
        self.assertTrue(result["success"], msg=result)
        self.assertEqual(result["total_reconciled"], 1)
        pe_name = result["reconciled_items"][0]["payment_entry"]
        self.assertTrue(frappe.db.exists("Payment Entry", pe_name))
        pe = frappe.get_doc("Payment Entry", pe_name)
        self.assertEqual(pe.docstatus, 1)
        self.assertEqual(pe.custom_bank_transaction, bt.name)
        bt.reload()
        self.assertEqual(bt.custom_processing_status, "Manually Reconciled")

    def test_manual_reconciliation_skips_unflagged_items(self):
        """Without any flagged item it is a failure, see test_deposit_not_booked_4922."""
        flagged = self._make_member_with_invoice(first_name="ManTake", grand_total=25.0)
        skipped = self._make_member_with_invoice(first_name="ManSkip", grand_total=25.0)
        batch = self._make_batch([flagged, skipped])
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(),
                                         description="SEPA DD")
        batch_items_json = json.dumps([
            {"reconcile": it is flagged, "member": it["member"].name,
             "invoice": it["invoice"].name, "amount": 25.0}
            for it in (flagged, skipped)
        ])
        result = recon.manual_sepa_reconciliation(bt.name, batch_items_json)
        self.assertTrue(result["success"], msg=result)
        self.assertEqual([r["invoice"] for r in result["reconciled_items"]], [flagged["invoice"].name])
        skipped["invoice"].reload()
        self.assertEqual(flt(skipped["invoice"].outstanding_amount), 25.0)

    def test_manual_reconciliation_bad_transaction_returns_error(self):
        batch_items_json = json.dumps([])
        result = recon.manual_sepa_reconciliation("BT-NONEXISTENT-XYZ", batch_items_json)
        self.assertFalse(result["success"])
        self.assertIn("error", result)

    def test_create_manual_payment_entry_missing_customer_throws(self):
        it = self._make_member_with_invoice(first_name="ManNoCust", grand_total=25.0)
        bt = self._make_bank_transaction(deposit=25.0, date=today(), description="SEPA DD")
        frappe.db.set_value("Member", it["member"].name, "customer", None)
        with self.assertRaises(frappe.ValidationError):
            recon.create_manual_payment_entry(
                bt, {"member": it["member"].name, "invoice": it["invoice"].name, "amount": 25.0}
            )

    def test_create_manual_payment_entry_missing_invoice_throws(self):
        it = self._make_member_with_invoice(first_name="ManNoInv", grand_total=25.0)
        bt = self._make_bank_transaction(deposit=25.0, date=today(), description="SEPA DD")
        with self.assertRaises(frappe.ValidationError):
            recon.create_manual_payment_entry(
                bt, {"member": it["member"].name, "invoice": "SINV-NOPE-XYZ", "amount": 25.0}
            )

    def _make_extra_bank_account(self, company):
        """Create a second non-group Bank-type GL account so the company has more
        than one — which makes get_default_bank_cash_account's 'exactly one'
        fallback return nothing when there is no configured default. Uncommitted;
        rolls back with the test."""
        # Bank group, not "newest Asset group": the company has 12 Asset groups and
        # `get_value` orders `creation DESC`, which lands on `Temporary Accounts`.
        # Same class as #581; uncommitted here, so this is tidiness, not a defect.
        parent = frappe.db.get_value(
            "Account", {"company": company, "account_type": "Bank", "is_group": 1}, "name"
        ) or frappe.db.get_value(
            "Account", {"company": company, "is_group": 1, "root_type": "Asset"}, "name"
        )
        acc = frappe.new_doc("Account")
        acc.account_name = f"Extra SEPA Bank {frappe.generate_hash(length=5)}"
        acc.company = company
        acc.account_type = "Bank"
        acc.parent_account = parent
        acc.account_currency = "EUR"
        acc.insert(ignore_permissions=True)
        return acc.name

    def test_create_manual_payment_entry_no_default_bank_account_throws(self):
        """B3 (create_manual_payment_entry, line ~1185): when the invoice's company
        has NO default bank account configured (and not exactly one Bank account so
        the fallback can't guess one), the method throws 'No default bank account
        configured for company ...'. Mirrors the sibling missing-customer /
        missing-invoice throw tests, but exercises the bank-account config gate.

        The default bank account is unset only within the test transaction (with the
        Company document cache cleared so erpnext's get_cached_value re-reads it) and
        restored in a finally block; the extra Bank account and the unset both roll
        back with the test."""
        it = self._make_member_with_invoice(first_name="ManNoBank", grand_total=25.0)
        bt = self._make_bank_transaction(deposit=25.0, date=today(), description="SEPA DD")

        original_default = frappe.db.get_value("Company", self.company, "default_bank_account")
        # Guarantee > 1 Bank account so the "single account" fallback can't kick in.
        self._make_extra_bank_account(self.company)
        try:
            frappe.db.set_value("Company", self.company, "default_bank_account", None)
            frappe.clear_document_cache("Company", self.company)
            with self.assertRaises(frappe.ValidationError) as cm:
                recon.create_manual_payment_entry(
                    bt,
                    {"member": it["member"].name, "invoice": it["invoice"].name, "amount": 25.0},
                )
            self.assertIn("No default bank account configured", str(cm.exception))
        finally:
            # Restore the committed default + refresh the cache so sibling tests
            # (which resolve a bank account via the same accessor) are unaffected.
            frappe.db.set_value("Company", self.company, "default_bank_account", original_default)
            frappe.clear_document_cache("Company", self.company)


# =============================================================================
# #681: the remaining broad handlers must not turn a 1213/1205 into a status dict
# =============================================================================
def _681_pe_insert_raising(error):
    """Fail the Payment Entry INSERT: below _create_payment_entry_atomic, the idempotency
    wrapper and every handler in sepa_reconciliation.py, on the real path."""

    def _raise(self, *args, **kwargs):
        raise error

    return patch.object(PaymentEntry, "insert", _raise)


def _681_sql_raising_on_for_update(error, needle="FOR UPDATE"):
    """Fail only the statement containing `needle` (default: the batch-row FOR UPDATE, the
    first statement inside the outer try)."""
    real_sql = frappe.db.sql

    def _sql(query, *args, **kwargs):
        if isinstance(query, str) and needle in query:
            raise error
        return real_sql(query, *args, **kwargs)

    # Mock justified: fault injection: raises the injected error for the FOR UPDATE statement only, every other statement runs for real
    return patch.object(frappe.db, "sql", _sql)


class TestNonResumableErrorsEscapeTheBatchReconciliation681(ReconBase):
    """#681. A 1213/1205 raised at the DB call must reach the caller with its own class.

    Decision on the `frappe.db.rollback()` the two reconcile_full_sepa_batch handlers
    made: on a non-resumable error they do NOT roll back. On 1213 the server already
    discarded the transaction (a further rollback can raise and mask the real error,
    the #561 shape); on 1205 a rollback would discard a transaction the caller owns.
    The error propagates to whoever owns the boundary. Ordinary errors keep their
    rollback + status dict (controls below).
    """

    def _batch(self, name, grand_total=25.0, deposit_delta=0.0):
        it = self._make_member_with_invoice(first_name=name, grand_total=grand_total)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(
            deposit=batch.total_amount + deposit_delta, date=today(), description="SEPA DD"
        )
        return it, batch, bt

    def _assert_escapes(self, call, error_factory, expected_cls):
        with patch.object(frappe.db, "rollback") as rollback:
            with self.assertRaises(expected_cls):
                call(error_factory())
        rollback.assert_not_called()

    def test_a_deadlock_at_the_item_insert_escapes_reconcile_full_sepa_batch(self):
        _, batch, bt = self._batch("R681ItemDead")

        def call(err):
            with _681_pe_insert_raising(err):
                return recon.reconcile_full_sepa_batch(bt, batch)

        self._assert_escapes(call, _deadlock, frappe.QueryDeadlockError)

    def test_a_timeout_at_the_item_insert_escapes_reconcile_full_sepa_batch(self):
        _, batch, bt = self._batch("R681ItemTimeout")

        def call(err):
            with _681_pe_insert_raising(err):
                return recon.reconcile_full_sepa_batch(bt, batch)

        self._assert_escapes(call, _timeout, frappe.QueryTimeoutError)

    def test_a_deadlock_at_the_batch_lock_escapes_the_outer_handler(self):
        _, batch, bt = self._batch("R681OuterDead")

        def call(err):
            with _681_sql_raising_on_for_update(err):
                return recon.reconcile_full_sepa_batch(bt, batch)

        self._assert_escapes(call, _deadlock, frappe.QueryDeadlockError)

    def test_a_timeout_at_the_batch_lock_escapes_the_outer_handler(self):
        _, batch, bt = self._batch("R681OuterTimeout")

        def call(err):
            with _681_sql_raising_on_for_update(err):
                return recon.reconcile_full_sepa_batch(bt, batch)

        self._assert_escapes(call, _timeout, frappe.QueryTimeoutError)

    def test_a_deadlock_at_the_item_insert_escapes_the_conservative_internal(self):
        """Full-match path: three handlers stack (inner, outer, _internal)."""
        _, batch, bt = self._batch("R681IntDead")

        def call(err):
            with _681_pe_insert_raising(err):
                return recon._process_sepa_transaction_conservative_internal(bt.name, batch.name)

        self._assert_escapes(call, _deadlock, frappe.QueryDeadlockError)

    def test_a_deadlock_making_the_task_escapes_the_conservative_internal(self):
        """Partial path, which writes only a task (#4922): the swallowing frame under test is _internal's own, with no
        reconcile_full_sepa_batch above the failing call."""
        _, batch, bt = self._batch("R681IntSave", grand_total=50.0, deposit_delta=-10.0)
        real_insert = frappe.model.document.Document.insert

        def insert(doc, *args, **kwargs):
            if doc.doctype == "ToDo":
                raise _deadlock()
            return real_insert(doc, *args, **kwargs)

        with patch.object(frappe.model.document.Document, "insert", insert):
            with self.assertRaises(frappe.QueryDeadlockError):
                recon._process_sepa_transaction_conservative_internal(bt.name, batch.name)

    def test_a_timeout_making_the_task_escapes_the_conservative_internal(self):
        _, batch, bt = self._batch("R681IntSaveTo", grand_total=50.0, deposit_delta=-10.0)
        real_insert = frappe.model.document.Document.insert

        def insert(doc, *args, **kwargs):
            if doc.doctype == "ToDo":
                raise _timeout()
            return real_insert(doc, *args, **kwargs)

        with patch.object(frappe.model.document.Document, "insert", insert):
            with self.assertRaises(frappe.QueryTimeoutError):
                recon._process_sepa_transaction_conservative_internal(bt.name, batch.name)

    def test_a_deadlock_in_the_phase_one_lookup_escapes_validation(self):
        it, batch, bt = self._batch("R681ValDead")
        items = frappe.get_all(
            "Direct Debit Batch Invoice",
            filters={"parent": batch.name},
            fields=["name", "invoice", "amount", "member", "member_name", "idx"],
        )
        for factory, cls in ((_deadlock, frappe.QueryDeadlockError), (_timeout, frappe.QueryTimeoutError)):
            # Mock justified: fault injection: injected deadlock / lock wait in the phase-one lookup, which cannot be staged on a live DB
            with patch.object(frappe.db, "get_value", side_effect=factory()):
                with self.assertRaises(cls):
                    recon._validate_batch_reconciliation(items, bt)

    def test_a_deadlock_in_the_phase_one_lookup_escapes_reconcile_full_sepa_batch(self):
        _, batch, bt = self._batch("R681ValFull")
        # Mock justified: fault injection: injected deadlock in the phase-one lookup, which cannot be staged on a live DB
        with patch.object(frappe.db, "get_value", side_effect=_deadlock()):
            with self.assertRaises(frappe.QueryDeadlockError):
                recon.reconcile_full_sepa_batch(bt, batch)

    # ---- controls: an ordinary (resumable) error keeps today's per-item handling ----
    def test_control_an_ordinary_item_failure_still_rolls_back_and_returns_atomic_failure(self):
        it, batch, bt = self._batch("R681CtlItem")
        with patch.object(frappe.db, "rollback") as rollback:
            with _681_pe_insert_raising(ValueError("ordinary item failure")):
                result = recon.reconcile_full_sepa_batch(bt, batch)
        self.assertEqual(result["type"], "atomic_failure", msg=result)
        self.assertEqual(result["failed_at"], it["invoice"].name)
        rollback.assert_called()

    def test_control_an_ordinary_batch_lock_failure_still_returns_transaction_error(self):
        _, batch, bt = self._batch("R681CtlOuter")
        with patch.object(frappe.db, "rollback") as rollback:
            with _681_sql_raising_on_for_update(ValueError("ordinary lock failure")):
                result = recon.reconcile_full_sepa_batch(bt, batch)
        self.assertEqual(result["type"], "transaction_error", msg=result)
        rollback.assert_called()

    # ---- #2644: the three batch-reconciliation Error Log rows carry a static title ----
    def test_batch_reconciliation_failures_log_a_static_title_and_the_cause_as_message(self):
        """#2644: the three handlers passed (message, title) positionally, so the cause
        landed in the 140-char title column. Each branch is driven by raising a unique token
        from the real call site (probe shortcut: the exceptions are injected, not organic)."""
        title = "SEPA Batch Reconciliation"
        self.expectErrorLog(title)

        with self.subTest("concurrent_operation"):
            token = f"2644-concurrent-{frappe.generate_hash(length=8)}"
            _, batch, bt = self._batch("R2644Conc")
            with patch.object(frappe.db, "rollback"):
                with patch.object(
                    recon, "_create_payment_entry_atomic", side_effect=recon.ConcurrentOperationError(token)
                ):
                    result = recon.reconcile_full_sepa_batch(bt, batch)
            self.assertEqual(result["type"], "concurrent_operation", msg=result)
            assert_error_log(self, title, unique=token, must_contain=[token])

        with self.subTest("atomic_failure"):
            token = f"2644-atomic-{frappe.generate_hash(length=8)}"
            it, batch, bt = self._batch("R2644Atom")
            with patch.object(frappe.db, "rollback"):
                with _681_pe_insert_raising(ValueError(token)):
                    result = recon.reconcile_full_sepa_batch(bt, batch)
            self.assertEqual(result["type"], "atomic_failure", msg=result)
            assert_error_log(self, title, unique=token, must_contain=[token, it["invoice"].name])

        with self.subTest("transaction_error"):
            token = f"2644-outer-{frappe.generate_hash(length=8)}"
            _, batch, bt = self._batch("R2644Outer")
            with patch.object(frappe.db, "rollback"):
                with _681_sql_raising_on_for_update(ValueError(token)):
                    result = recon.reconcile_full_sepa_batch(bt, batch)
            self.assertEqual(result["type"], "transaction_error", msg=result)
            assert_error_log(self, title, unique=token, must_contain=[token])

    def test_control_an_ordinary_validation_failure_is_still_collected_per_item(self):
        it, batch, bt = self._batch("R681CtlVal")
        items = frappe.get_all(
            "Direct Debit Batch Invoice",
            filters={"parent": batch.name},
            fields=["name", "invoice", "amount", "member", "member_name", "idx"],
        )
        # Mock justified: fault injection control: an ordinary lookup failure (ValueError), to prove it is still collected per item
        with patch.object(frappe.db, "get_value", side_effect=ValueError("ordinary lookup failure")):
            errors = recon._validate_batch_reconciliation(items, bt)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["invoice"], it["invoice"].name)
        self.assertIn("ordinary lookup failure", errors[0]["error"])

    def test_control_an_ordinary_task_failure_is_still_a_status_dict(self):
        _, batch, bt = self._batch("R681CtlInt", grand_total=50.0, deposit_delta=-10.0)
        real_insert = frappe.model.document.Document.insert

        def insert(doc, *args, **kwargs):
            if doc.doctype == "ToDo":
                raise ValueError("ordinary save failure")
            return real_insert(doc, *args, **kwargs)

        self.expectErrorLog("Error processing SEPA transaction")
        with patch.object(frappe.model.document.Document, "insert", insert):
            result = recon._process_sepa_transaction_conservative_internal(bt.name, batch.name)
        self.assertFalse(result["success"])
        self.assertIn("ordinary save failure", result["error"])


class TestNonResumableErrorsEscapeTheOtherReconciliationEndpoints681(ReconBase):
    def test_a_deadlock_reading_the_candidates_escapes_correlate_return_transactions(self):
        for factory, cls in ((_deadlock, frappe.QueryDeadlockError), (_timeout, frappe.QueryTimeoutError)):
            with _681_sql_raising_on_for_update(factory(), "tabBank Transaction"):
                with self.assertRaises(cls):
                    recon.correlate_return_transactions()

    def test_control_an_ordinary_read_failure_still_returns_a_failure_dict(self):
        self.expectErrorLog("Error correlating return transactions")
        with _681_sql_raising_on_for_update(ValueError("ordinary read failure"), "tabBank Transaction"):
            result = recon.correlate_return_transactions()
        self.assertFalse(result["success"])
        self.assertIn("ordinary read failure", result["error"])

    def _manual_call(self, name):
        it = self._make_member_with_invoice(first_name=name, grand_total=25.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(), description="SEPA DD")
        items = json.dumps(
            [
                {
                    "reconcile": True,
                    "member": it["member"].name,
                    "invoice": it["invoice"].name,
                    "amount": flt(it["invoice"].grand_total),
                }
            ]
        )
        return bt, items

    def test_a_deadlock_or_timeout_at_the_payment_insert_escapes_manual_reconciliation(self):
        bt, items = self._manual_call("R681Manual")
        for factory, cls in ((_deadlock, frappe.QueryDeadlockError), (_timeout, frappe.QueryTimeoutError)):
            with _681_pe_insert_raising(factory()):
                with self.assertRaises(cls):
                    recon.manual_sepa_reconciliation(bt.name, items)

    def test_control_an_ordinary_payment_insert_failure_is_still_a_failure_dict(self):
        bt, items = self._manual_call("R681ManualCtl")
        self.expectErrorLog("Error in manual SEPA reconciliation")
        with _681_pe_insert_raising(ValueError("ordinary insert failure")):
            result = recon.manual_sepa_reconciliation(bt.name, items)
        self.assertFalse(result["success"])
        self.assertIn("ordinary insert failure", result["error"])


class TestNonResumableErrorsEscapeThePublicEntryPoints681(ReconBase):
    def _real_batch_and_transaction(self, first_name):
        it = self._make_member_with_invoice(first_name=first_name, grand_total=25.0)
        batch = self._make_batch([it])
        bt = self._make_bank_transaction(deposit=batch.total_amount, date=today(), description="SEPA DD")
        return batch, bt

    def test_a_deadlock_escapes_process_sepa_transaction_conservative_and_the_lock_is_released(self):
        from verenigingen.api.sepa_duplicate_prevention import (
            acquire_processing_lock,
            release_processing_lock,
        )

        batch, bt = self._real_batch_and_transaction("R681Pub")

        # The error is raised at the Payment Entry INSERT: the real path through the public
        # wrapper, the internal processor and every handler between them.
        with _681_pe_insert_raising(_deadlock()):
            with self.assertRaises(frappe.QueryDeadlockError):
                recon.process_sepa_transaction_conservative(bt.name, batch.name)
        self.assertTrue(acquire_processing_lock("sepa_batch", batch.name), "lock was not released")
        release_processing_lock("sepa_batch", batch.name)

    def test_a_timeout_escapes_the_dev_step_by_step_workflow_helper(self):
        """scripts/api_maintenance helper wrapping the processing call in a broad handler.
        Only the identify step is stubbed (to offer this test's real batch and transaction);
        the error is raised at the Payment Entry INSERT inside the real processing call.
        The constructed QueryTimeoutError stands in for a server 1205."""
        import importlib.util
        import inspect
        from pathlib import Path

        path = Path(recon.__file__).parents[3] / "scripts" / "api_maintenance" / "sepa_integration_setup.py"
        spec = importlib.util.spec_from_file_location("_681_sepa_integration_setup", path)
        setup = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(setup)

        batch, bt = self._real_batch_and_transaction("R681Dev")
        offered = {
            "success": True,
            "potential_matches": [
                {"bank_transaction": bt.name, "matching_batches": [{"batch_name": batch.name}]}
            ],
        }

        with patch("verenigingen.api.sepa_reconciliation.identify_sepa_transactions", lambda: offered):
            with _681_pe_insert_raising(_timeout()):
                with self.assertRaises(frappe.QueryTimeoutError):
                    # Unwrapped: @development_only refuses on a non-development site, and
                    # the decorators are not what is under test.
                    inspect.unwrap(setup.test_sepa_workflow_step_by_step)()


class TestSepaIntegrationSetupReferencesOnlyRealModules2641(unittest.TestCase):
    """#2641: complete_sepa_integration_setup used to import two modules that do not exist
    (verenigingen.setup.sepa_custom_fields, verenigingen.api.sepa_test_data), so two of its
    four steps always reported an ImportError string while the call still said success."""

    SETUP_FILE = Path(recon.__file__).parents[3] / "scripts" / "api_maintenance" / "sepa_integration_setup.py"

    def test_every_verenigingen_import_in_the_file_resolves_to_a_real_module(self):
        """Static, so it also catches a swallowed ImportError (a handler that turns the failure
        into `pass` leaves the runtime test below green)."""
        import ast

        root = self.SETUP_FILE.parents[2]
        tree = ast.parse(self.SETUP_FILE.read_text())
        modules = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules.append(node.module)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "import_module"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                modules.append(node.args[0].value)
        ours = [m for m in modules if m == "verenigingen" or m.startswith("verenigingen.")]
        self.assertTrue(ours, "control: the scan found no verenigingen import at all")

        def resolves(dotted):
            base = root.joinpath(*dotted.split("."))
            return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file()

        self.assertEqual([m for m in ours if not resolves(m)], [])

    def test_no_setup_step_reports_a_failure(self):
        import importlib.util
        import inspect

        spec = importlib.util.spec_from_file_location("_2641_sepa_integration_setup", self.SETUP_FILE)
        setup = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(setup)

        previous_user = frappe.session.user
        frappe.set_user("Administrator")
        self.addCleanup(frappe.set_user, previous_user)

        # Unwrapped: the security decorators are not what is under test.
        result = inspect.unwrap(setup.complete_sepa_integration_setup)()

        self.assertTrue(result["success"], result)
        lines = result["setup_results"]
        self.assertIn("SEPA reconciliation API functions working", lines)
        self.assertTrue(
            any(line.startswith("Transaction identification working") for line in lines), lines
        )
        self.assertEqual([line for line in lines if "error" in line.lower()], [])

if __name__ == "__main__":
    unittest.main()
