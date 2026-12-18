"""
A Mollie reversal must book exactly ONCE, whichever route delivers it.

Two independent code paths book a donation refund, and neither can see the
other's work:

  * the payment-webhook sweep -- ``_process_pending_refunds`` -> Bank Transaction
    + **Journal Entry**, keyed ``{payment_id}_refund_{refund_id}``
  * the refund webhook -- ``handle_refund_webhook`` -> ``create_refund_payment_entry``
    -> **Payment Entry**, keyed with the *same* string

``create_unified_payment_entry`` checks only ``Payment Entry`` for that key, so a
refund already booked as a Journal Entry is booked a second time as a Payment
Entry. The two routes agree on the key and disagree on the doctype (#370).

This is NOT gated by the ``payment_entry_exists`` precondition that blocks
``process_reversal_webhook``: ``handle_refund_webhook`` never calls it.

**``handle_refund_webhook`` no longer books anything itself** -- it parses and
delegates to ``process_reversal_webhook``, so the artefact now follows the forward
booking rather than the route. The direct calls to ``create_refund_payment_entry``
below therefore no longer stand in for that endpoint; they exercise the guard
*inside* ``create_unified_payment_entry``, which is still reachable from the older
donation flow and is what stops the second booking at the last line of defence.

**The defect is symmetric, and closing one direction does not close the other.**
``_process_pending_refunds`` has no reversal-idempotency check of its own at all.
It is protected only by accident: ``_check_refund_processing_state`` builds
``pending_refunds`` from a **Payment-Entry-only** query, so a refund the sweep
itself booked as a Journal Entry is reported pending on every sweep, and the
duplicate is absorbed one layer down by the Bank-Transaction and Journal-Entry
creators, which each dedupe on their own key. Two blind checks covering each
other's blind spots -- and neither can see a *Payment Entry*. So when the refund
webhook wins the race, the sweep books BT + JE on top of the Payment Entry.

Run:
    bench --site test_site_1 run-tests --app verenigingen \\
        --module verenigingen.tests.payment.test_mollie_reversal_single_booking
"""

from unittest.mock import patch

import frappe
from frappe.utils import flt, getdate, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.ledger_failure_accounts import make_balance_restricted_account
from verenigingen.tests.services.test_donation_refund_journal_entry_creator_coverage import (
    COMPANY,
    _RefundFixtureMixin,
)
from verenigingen.tests.support.mollie_settings import (
    pin_mollie_clearing_account,
    pin_mollie_settings_bank_account,
    pin_verenigingen_settings,
)
from verenigingen.tests.support.system_timezone import system_timezone
from verenigingen.verenigingen_payments.mollie.services.webhook_wrapper_service_unified import (
    UnifiedWebhookWrapperService,
)
from verenigingen.verenigingen_payments.mollie.utils.reversal_idempotency import (
    AMBIGUOUS,
    find_booked_payment,
)
from verenigingen.verenigingen_payments.mollie.utils.unified_payment_entry_creator import (
    create_refund_payment_entry,
    create_unified_payment_entry,
)
from verenigingen.verenigingen_payments.services import (
    donation_refund_journal_entry_creator as refund_creator_module,
    journal_entry_booking_support as booking_support,
)
from verenigingen.verenigingen_payments.services.bank_transaction_creator import (
    get_bank_transaction_creator,
)


def _ensure_mollie_named_bank_account():
    """Get-or-create an Account literally named "Mollie" on COMPANY.

    `create_unified_payment_entry` resolves its bank account in three steps:
    `Mollie Settings.mollie_bank_account`, then an Account named exactly
    "Mollie" on the company, then the company's `default_bank_account`. On a
    clean test site the first is `""` and the third is unset for
    `_Test Company 2`, so the middle one is the only route -- and if it is
    missing the creator returns None from its account-validation branch,
    which reads as "fixture problem" rather than as a missing account.

    Provided as an Account rather than by mutating Mollie Settings: that Single
    is shared with every co-tenant in the shard, and the sweep route reads a
    cached copy of it.

    Module-level and shared by both classes that need it, deliberately. It used
    to be inline in one class's setUp; the other class relied on it having
    already run, which is a dependency the captured-insert drain breaks -- the
    Account is created inside a test, so it is claimed and deleted at that
    test's teardown.
    """
    existing = frappe.get_value("Account", {"company": COMPANY, "account_name": "Mollie"}, "name")
    if existing:
        return existing
    parent = frappe.get_value(
        "Account", {"company": COMPANY, "account_type": "Bank", "is_group": 1}, "name"
    )
    acct = frappe.new_doc("Account")
    acct.account_name = "Mollie"
    acct.company = COMPANY
    acct.parent_account = parent
    acct.account_type = "Bank"
    acct.account_currency = frappe.get_value("Company", COMPANY, "default_currency")
    acct.insert(ignore_permissions=True)
    return acct.name


class TestMollieReversalBooksOnce(_RefundFixtureMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        if not frappe.db.exists("Mode of Payment", "Mollie"):
            mop = frappe.new_doc("Mode of Payment")
            mop.mode_of_payment = "Mollie"
            mop.insert(ignore_permissions=True)
        if not frappe.db.exists("Mode of Payment", "Mollie Refund"):
            mop = frappe.new_doc("Mode of Payment")
            mop.mode_of_payment = "Mollie Refund"
            mop.insert(ignore_permissions=True)

        self.clearing_account = self._ensure_clearing_account()
        self.income_account = self._ensure_income_account()
        self.bank_account = self._ensure_bank_account(self.clearing_account)

        self.mollie_account = _ensure_mollie_named_bank_account()
        # The creator reads Mollie Settings.mollie_bank_account BEFORE the account
        # named "Mollie"; a value leaked onto the site (#4307) redirects the booking.
        # Blank is the fresh-install value this fixture was built for (#4308).
        pin_mollie_settings_bank_account(self, "")

        self.receivable = frappe.get_value(
            "Account", {"company": COMPANY, "account_type": "Receivable", "is_group": 0}, "name"
        )

        pin_verenigingen_settings(
            self, company=COMPANY, donation_receivable_account=self.receivable
        )
        # The sweep route books through get_mollie_bank_account_config(), which
        # reads Mollie Settings.
        pin_mollie_clearing_account(self, self.clearing_account)

        self.donor = self._make_donor()
        donor_doc = frappe.get_doc("Donor", self.donor)
        donor_doc.get_or_create_customer()

        self.payment_id = f"tr_dbl_{frappe.generate_hash(length=8)}"
        self.refund_id = f"re_dbl_{frappe.generate_hash(length=8)}"
        self.donation = self._make_donation(self.donor, 100.0)
        frappe.db.set_value("Donation", self.donation.name, "payment_id", self.payment_id)
        self.donation.payment_id = self.payment_id

    def _artefacts_for(self, key):
        """Every submitted-or-draft ledger artefact booked under this reversal key."""
        jes = frappe.get_all(
            "Journal Entry", filters={"cheque_no": key, "docstatus": ["!=", 2]}, pluck="name"
        )
        pes = frappe.get_all(
            "Payment Entry", filters={"reference_no": key, "docstatus": ["!=", 2]}, pluck="name"
        )
        return jes, pes

    def test_refund_delivered_to_both_routes_books_exactly_once(self):
        """The sweep books a JE; the refund webhook must not then book a PE."""
        key = f"{self.payment_id}_refund_{self.refund_id}"

        # --- route 1: the payment-webhook sweep books Bank Transaction + Journal Entry
        bt = self._make_withdrawal_bank_transaction(100.0, key, self.bank_account)
        je_name = self._build_creator().create_refund_journal_entry(
            refund_id=self.refund_id,
            refund_amount=100.0,
            refund_date=today(),
            donation_doc=self.donation,
            original_payment_id=self.payment_id,
            bank_transaction_name=bt,
        )
        self.assertTrue(
            je_name, "sweep route did not book its Journal Entry - fixture problem, not the defect"
        )

        jes, pes = self._artefacts_for(key)
        self.assertEqual(len(jes), 1, "expected exactly one JE from the sweep route")
        self.assertEqual(len(pes), 0, "sweep route should not create a Payment Entry")

        # --- route 2: the Payment-Entry booker, the last line of defence
        create_refund_payment_entry(
            donation_doc=self.donation,
            mollie_payment_id=self.payment_id,
            refund_id=self.refund_id,
            refund_amount=100.0,
            refund_date=today(),
        )

        jes, pes = self._artefacts_for(key)
        total = len(jes) + len(pes)
        self.assertEqual(
            total,
            1,
            "the same refund was booked twice under one key "
            f"{key!r}: Journal Entries={jes}, Payment Entries={pes}. "
            "The Payment-Entry route's idempotency check looks only at Payment Entry, "
            "so it cannot see the Journal Entry the sweep already wrote (#370).",
        )

    def test_a_refund_with_no_prior_booking_does_create_a_payment_entry(self):
        """Control for the test above, and it is load-bearing.

        ``create_unified_payment_entry`` is wrapped end-to-end in
        ``except Exception: return None``. Without this control, the
        book-exactly-once assertion above passes just as happily when the Payment
        Entry route is *dead* -- a fixture problem, a missing account, any
        unrelated failure -- as when the new guard is doing its job. A test that
        cannot tell "the guard stopped it" from "it was never going to work"
        measures nothing.
        """
        key = f"{self.payment_id}_refund_{self.refund_id}"
        jes, pes = self._artefacts_for(key)
        self.assertEqual((len(jes), len(pes)), (0, 0), "nothing should be booked yet")

        pe = create_refund_payment_entry(
            donation_doc=self.donation,
            mollie_payment_id=self.payment_id,
            refund_id=self.refund_id,
            refund_amount=100.0,
            refund_date=today(),
        )

        self.assertIsNotNone(
            pe,
            "the Payment Entry route did not book with nothing in its way, so the "
            "book-exactly-once test proves nothing about the guard",
        )
        jes, pes = self._artefacts_for(key)
        self.assertEqual(len(pes), 1, f"expected exactly one Payment Entry, got {pes}")
        self.assertEqual(len(jes), 0, f"the Payment Entry route should not book a JE, got {jes}")

    def test_refund_booked_as_payment_entry_is_not_booked_again_by_the_sweep(self):
        """The other direction: the refund webhook wins, then the sweep runs.

        ``_process_pending_refunds`` never asks whether this reversal is already
        booked. Its Bank-Transaction and Journal-Entry creators each dedupe on
        their own doctype, and ``_check_refund_processing_state`` looks only at
        Payment Entry -- so a Payment Entry booked by the older donation flow is
        invisible to every layer, and the sweep books BT + JE on top of it.
        """
        key = f"{self.payment_id}_refund_{self.refund_id}"

        # --- route 2 first: the refund webhook books a Payment Entry
        pe = create_refund_payment_entry(
            donation_doc=self.donation,
            mollie_payment_id=self.payment_id,
            refund_id=self.refund_id,
            refund_amount=100.0,
            refund_date=today(),
        )
        self.assertIsNotNone(pe, "refund webhook route did not book - fixture problem, not the defect")

        jes, pes = self._artefacts_for(key)
        self.assertEqual(len(pes), 1, "expected exactly one Payment Entry from the refund webhook")
        self.assertEqual(len(jes), 0, "the refund webhook route should not create a Journal Entry")

        # --- route 1: the payment-webhook sweep now processes the same refund as pending
        results = UnifiedWebhookWrapperService()._process_pending_refunds(
            self.donation,
            self.payment_id,
            [{"refund_id": self.refund_id, "amount": 100.0, "refund_date": today()}],
        )

        jes, pes = self._artefacts_for(key)
        total = len(jes) + len(pes)
        self.assertEqual(
            total,
            1,
            "the same refund was booked twice under one key "
            f"{key!r}: Journal Entries={jes}, Payment Entries={pes}. "
            "_process_pending_refunds has no reversal-idempotency check of its own; "
            "it must ask find_booked_reversal, which sees every artefact rather than "
            "one doctype (#370).",
        )
        self.assertTrue(results, "the sweep should report what it did, not return silently")


class TestReversalMirrorsTheForwardArtefact(_RefundFixtureMixin, EnhancedTestCase):
    """A reversal must reverse what the forward payment actually posted.

    ``_book_donation_reversal``'s own docstring says "the reversal must mirror the
    artefact the forward payment created" -- but it derives that artefact,
    discards it, and books Bank Transaction + Journal Entry unconditionally.

    The two forward artefacts post different things:

    ==================  =====================================  ======================
    forward booking     GL posting                             recognises income?
    ==================  =====================================  ======================
    Journal Entry       Dr Mollie Clearing / Cr Donation Inc.  yes
    Payment Entry (Rcv) Dr Mollie Bank / Cr Receivable         **no**
    ==================  =====================================  ======================

    So reversing a Payment-Entry-booked donation with a Journal Entry debits
    income that this payment never recognised, and leaves the receivable it *did*
    clear still cleared. Donations booked as Payment Entries are not
    hypothetical: that was the older donation flow.
    """

    def setUp(self):
        super().setUp()
        self.ensure_mode_of_payment("Mollie", "Bank")
        self.ensure_mode_of_payment("Mollie Refund", "Bank")
        self.clearing_account = self._ensure_clearing_account()
        self.income_account = self._ensure_income_account()
        self.bank_account = self._ensure_bank_account(self.clearing_account)
        # Without this the forward `create_unified_payment_entry` call in this
        # class returns None and the tests fail as "fixture problem" -- which is
        # exactly how they failed in CI on 2026-08-19.
        self.mollie_account = _ensure_mollie_named_bank_account()
        # The creator reads Mollie Settings.mollie_bank_account BEFORE the account
        # named "Mollie"; a value leaked onto the site (#4307) redirects the booking.
        # Blank is the fresh-install value this fixture was built for (#4308).
        pin_mollie_settings_bank_account(self, "")

        self.receivable = frappe.get_value(
            "Account", {"company": COMPANY, "account_type": "Receivable", "is_group": 0}, "name"
        )
        pin_verenigingen_settings(
            self, company=COMPANY, donation_receivable_account=self.receivable
        )
        pin_mollie_clearing_account(self, self.clearing_account)

        self.donor = self._make_donor()
        frappe.get_doc("Donor", self.donor).get_or_create_customer()
        self.payment_id = f"tr_mirror_{frappe.generate_hash(length=8)}"
        self.donation = self._make_donation(self.donor, 100.0)
        frappe.db.set_value("Donation", self.donation.name, "payment_id", self.payment_id)
        self.donation.payment_id = self.payment_id

    def _gl_by_account(self, payment_entry_name):
        """{account: (debit, credit)} for a submitted Payment Entry's GL rows."""
        rows = frappe.get_all(
            "GL Entry",
            filters={
                "voucher_type": "Payment Entry",
                "voucher_no": payment_entry_name,
                "is_cancelled": 0,
            },
            fields=["account", "debit", "credit"],
        )
        return {r["account"]: (flt(r["debit"]), flt(r["credit"])) for r in rows}

    def test_a_donation_booked_as_a_payment_entry_is_reversed_by_a_payment_entry(self):
        """The older donation flow booked a Receive PE. Reverse it in kind."""
        forward = create_unified_payment_entry(
            donation_doc=self.donation,
            mollie_payment_id=self.payment_id,
            amount=100.0,
            payment_type="Receive",
        )
        self.assertIsNotNone(forward, "forward Payment Entry not booked - fixture problem, not the defect")

        booked = find_booked_payment(self.payment_id)
        self.assertEqual(
            booked,
            ("donation", "Payment Entry", forward.name),
            "the forward artefact should be derived as a donation booked as a Payment Entry",
        )

        refund_id = f"re_mirror_{frappe.generate_hash(length=8)}"
        result = UnifiedWebhookWrapperService().process_reversal_webhook(
            payment_id=self.payment_id,
            reversal_id=refund_id,
            amount=100.0,
            reversal_type="refund",
            reversal_date=today(),
        )
        self.assertEqual(result.get("status"), "success", f"reversal did not book: {result}")

        key = f"{self.payment_id}_refund_{refund_id}"
        jes = frappe.get_all(
            "Journal Entry", filters={"cheque_no": key, "docstatus": ["!=", 2]}, pluck="name"
        )
        pes = frappe.get_all(
            "Payment Entry", filters={"reference_no": key, "docstatus": ["!=", 2]}, pluck="name"
        )
        self.assertEqual(
            (len(pes), len(jes)),
            (1, 0),
            "a donation booked as a Payment Entry must be reversed by a Payment Entry, not a "
            f"Journal Entry that debits income the forward payment never recognised. "
            f"Payment Entries={pes}, Journal Entries={jes}",
        )

        # ---- the reversal must post BACKWARDS, and nothing else asserted that ----
        #
        # Booking the right doctype is not booking the right direction. Every other
        # test in this suite passes if `paid_from`/`paid_to` are swapped in the
        # creator's "Pay" branch, which would make every donation refund post
        # identically to the payment it reverses -- money never leaving, the
        # receivable never restored, and the GL quietly wrong.
        forward_gl = self._gl_by_account(forward.name)
        reversal_gl = self._gl_by_account(pes[0])

        self.assertTrue(forward_gl, "the forward Payment Entry posted no GL entries")
        self.assertEqual(
            set(forward_gl),
            set(reversal_gl),
            "the reversal must touch the same accounts as the payment it reverses",
        )
        for account, (fwd_dr, fwd_cr) in forward_gl.items():
            rev_dr, rev_cr = reversal_gl[account]
            self.assertEqual(
                (rev_dr, rev_cr),
                (fwd_cr, fwd_dr),
                f"on {account} the reversal must mirror the forward posting "
                f"(forward Dr {fwd_dr} / Cr {fwd_cr}, reversal Dr {rev_dr} / Cr {rev_cr})",
            )

        # And name the direction absolutely. These read the accounts from the FIXTURE,
        # not from `forward.paid_to`/`paid_from`: ERPNext always debits `paid_to` and
        # credits `paid_from`, so an assertion derived from the voucher's own fields
        # cannot fail independently of the mirror check above -- it would look
        # absolute and be tautological.
        self.assertGreater(
            reversal_gl[self.mollie_account][1],
            0,
            f"the reversal must CREDIT the bank {self.mollie_account} -- the money leaves",
        )
        self.assertGreater(
            reversal_gl[self.receivable][0],
            0,
            f"the reversal must DEBIT the receivable {self.receivable} -- the claim is restored",
        )

    def _ensure_moved_receivable_4353(self):
        """A second, distinct, non-group Receivable account of COMPANY (a 'moved' setting target)."""
        name = frappe.get_value(
            "Account", {"company": COMPANY, "account_name": "Donation Receivable Moved 4353"}, "name"
        )
        if name:
            return name
        acct = frappe.new_doc("Account")
        acct.account_name = "Donation Receivable Moved 4353"
        acct.company = COMPANY
        acct.parent_account = frappe.get_value("Account", self.receivable, "parent_account")
        acct.account_type = "Receivable"
        acct.account_currency = frappe.get_value("Company", COMPANY, "default_currency")
        acct.insert(ignore_permissions=True)
        return acct.name

    def _book_forward_then_reverse_4353(self, between=None):
        """Book a real forward Receive PE, call ``between()``, run the real refund webhook.

        Returns (forward Payment Entry, {account: (debit, credit)} of the reversal Payment Entry).
        """
        forward = create_unified_payment_entry(
            donation_doc=self.donation,
            mollie_payment_id=self.payment_id,
            amount=100.0,
            payment_type="Receive",
        )
        self.assertIsNotNone(forward, "forward Payment Entry not booked - fixture problem, not the defect")
        self.assertEqual(forward.paid_to, self.mollie_account, "fixture: forward must land on 'Mollie'")
        if between:
            between()
        refund_id = f"re_mirror_{frappe.generate_hash(length=8)}"
        result = UnifiedWebhookWrapperService().process_reversal_webhook(
            payment_id=self.payment_id,
            reversal_id=refund_id,
            amount=100.0,
            reversal_type="refund",
            reversal_date=today(),
        )
        self.assertEqual(result.get("status"), "success", f"reversal did not book: {result}")
        key = f"{self.payment_id}_refund_{refund_id}"
        pes = frappe.get_all("Payment Entry", filters={"reference_no": key, "docstatus": 1}, pluck="name")
        self.assertEqual(len(pes), 1, f"expected one submitted reversal Payment Entry, got {pes}")
        return forward, self._gl_by_account(pes[0])

    def test_reversal_credits_the_bank_account_the_forward_payment_debited_4353(self):
        """#4353 (ruling 2026-12-17): the reversal posts against the ORIGINAL entry's ``paid_to``.

        Between the forward booking and the reversal ``Mollie Settings.mollie_bank_account`` is
        pinned to another Bank account of the same company (an admin moving the account). The
        forward entry debited "Mollie"; the reversal must credit "Mollie" too, and must not touch
        the newly configured account. Real flow end to end (forward PE, refund webhook); the
        setting change is the only injected state.
        """
        moved_to = self.clearing_account
        self.assertNotEqual(moved_to, self.mollie_account)

        forward, reversal_gl = self._book_forward_then_reverse_4353(
            between=lambda: pin_mollie_settings_bank_account(self, moved_to)
        )
        forward_gl = self._gl_by_account(forward.name)

        self.assertEqual(
            reversal_gl.get(self.mollie_account),
            (0.0, 100.0),
            f"the reversal must CREDIT the account the forward payment debited. reversal GL: {reversal_gl}",
        )
        self.assertNotIn(
            moved_to,
            reversal_gl,
            f"the reversal must not touch the account configured AFTER the forward booking. GL: {reversal_gl}",
        )
        self.assertEqual(
            reversal_gl.get(self.receivable), (100.0, 0.0), f"receivable not restored: {reversal_gl}"
        )
        for account, (fwd_dr, fwd_cr) in forward_gl.items():
            rev_dr, rev_cr = reversal_gl[account]
            self.assertEqual(flt(fwd_dr + rev_dr - fwd_cr - rev_cr, 2), 0.0, f"{account} does not net to zero")

    def test_the_refund_sweep_credits_the_bank_account_the_forward_payment_debited_4353(self):
        """Sweep route (``_process_pending_refunds``), bank setting moved after the forward booking.

        Drives the real sweep with a real pending-refund entry; no HTTP is involved at this layer.
        """
        moved_to = self.clearing_account
        forward = create_unified_payment_entry(
            donation_doc=self.donation,
            mollie_payment_id=self.payment_id,
            amount=100.0,
            payment_type="Receive",
        )
        self.assertIsNotNone(forward, "forward Payment Entry not booked - fixture problem, not the defect")
        pin_mollie_settings_bank_account(self, moved_to)
        refund_id = f"re_sweep_{frappe.generate_hash(length=8)}"

        results = UnifiedWebhookWrapperService()._process_pending_refunds(
            self.donation,
            self.payment_id,
            [{"refund_id": refund_id, "amount": 100.0, "refund_date": today()}],
        )

        self.assertEqual([r.get("status") for r in results], ["success"], f"sweep did not book: {results}")
        reversal_gl = self._gl_by_account(results[0]["payment_entry"])
        forward_gl = self._gl_by_account(forward.name)
        self.assertEqual(reversal_gl.get(self.mollie_account), (0.0, 100.0), f"GL: {reversal_gl}")
        self.assertNotIn(moved_to, reversal_gl, f"sweep touched the newly configured account: {reversal_gl}")
        self.assertEqual(reversal_gl.get(self.receivable), (100.0, 0.0), f"GL: {reversal_gl}")
        for account, (fwd_dr, fwd_cr) in forward_gl.items():
            rev_dr, rev_cr = reversal_gl[account]
            self.assertEqual(flt(fwd_dr + rev_dr - fwd_cr - rev_cr, 2), 0.0, f"{account} does not net to zero")

    def test_an_unreadable_forward_payment_entry_refuses_and_logs_4353(self):
        """A missing forward entry, or one without ``paid_to``, books nothing and says why.

        The blanked ``paid_to`` is written with ``db.set_value`` (a probe shortcut: the field is
        mandatory, so no real flow produces it). Settings would still resolve an account here, so
        a silent fall-back to settings would book; the refusal must win.
        """
        forward = create_unified_payment_entry(
            donation_doc=self.donation,
            mollie_payment_id=self.payment_id,
            amount=100.0,
            payment_type="Receive",
        )
        self.assertIsNotNone(forward, "forward Payment Entry not booked - fixture problem")
        title = "Mollie Reversal Forward Payment Entry Unreadable"
        self.expectErrorLog(title)
        token = frappe.generate_hash(length=10)
        for label, forward_name in (("missing", f"ACC-PAY-NOPE-{token}"), ("blank", forward.name)):
            if label == "blank":
                frappe.db.set_value("Payment Entry", forward.name, "paid_to", "", update_modified=False)
            suffix = f"_refund_re_{label}_{token}"
            before = frappe.db.count("Error Log", {"method": title})
            pe = create_unified_payment_entry(
                donation_doc=self.donation,
                mollie_payment_id=self.payment_id,
                amount=100.0,
                payment_type="Pay",
                reference_suffix=suffix,
                forward_payment_entry=forward_name,
            )
            self.assertIsNone(pe, f"{label}: must refuse, not fall back to settings")
            self.assertEqual(
                frappe.db.count("Error Log", {"method": title}), before + 1, f"{label}: one Error Log row"
            )
            row = frappe.get_all(
                "Error Log", filters={"method": title}, fields=["error"], order_by="creation desc", limit=1
            )[0]
            self.assertIn(forward_name, row["error"])
            self.assertIn(self.payment_id + suffix, row["error"])
            self.assertFalse(frappe.db.exists("Payment Entry", {"reference_no": self.payment_id + suffix}))

    def test_reversal_restores_the_receivable_the_forward_payment_credited_4353(self):
        """Same class, the receivable leg: ``donation_receivable_account`` moved after the forward booking."""
        moved_receivable = self._ensure_moved_receivable_4353()
        self.assertNotEqual(moved_receivable, self.receivable)

        _forward, reversal_gl = self._book_forward_then_reverse_4353(
            between=lambda: pin_verenigingen_settings(self, donation_receivable_account=moved_receivable)
        )

        self.assertEqual(
            reversal_gl.get(self.receivable),
            (100.0, 0.0),
            f"the original receivable must be restored. reversal GL: {reversal_gl}",
        )
        self.assertNotIn(
            moved_receivable, reversal_gl, f"receivable moved after booking touched: {reversal_gl}"
        )

    def test_reversal_with_unchanged_settings_still_mirrors_the_forward_entry_4353(self):
        """Control: nothing moved between the two bookings; the reversal mirrors the forward entry."""
        forward, reversal_gl = self._book_forward_then_reverse_4353()
        forward_gl = self._gl_by_account(forward.name)
        self.assertEqual(set(forward_gl), {self.mollie_account, self.receivable})
        self.assertEqual(reversal_gl, {a: (cr, dr) for a, (dr, cr) in forward_gl.items()})

    def _make_forward_journal_entry(self):
        """A forward donation booking: Dr Mollie Clearing / Cr Donation Income."""
        je = frappe.new_doc("Journal Entry")
        je.voucher_type = "Journal Entry"
        je.company = COMPANY
        je.posting_date = today()
        je.cheque_no = self.payment_id
        je.cheque_date = today()
        je.user_remark = "forward donation booking"
        cost_center = frappe.get_value("Company", COMPANY, "cost_center")
        for account, debit, credit in (
            (self.clearing_account, 100.0, 0),
            (self.income_account, 0, 100.0),
        ):
            je.append(
                "accounts",
                {
                    "account": account,
                    "debit_in_account_currency": debit,
                    "credit_in_account_currency": credit,
                    "cost_center": cost_center,
                },
            )
        je.insert(ignore_permissions=True)
        je.submit()
        self.track_test_record("Journal Entry", je.name)
        return je.name

    def test_a_chargeback_is_narrated_as_a_chargeback_and_carries_its_reason(self):
        """A chargeback filed under its own key but described as a REFUND is still unreadable.

        ``reversal_type`` reached the reference key and stopped there: every
        narration string was hardcoded to "REFUND". And ``description`` -- which is
        where the Mollie reason code and text arrive, the single most useful thing
        on a chargeback -- was accepted by the booker and never read.
        """
        self._make_forward_journal_entry()
        chargeback_id = f"chb_{frappe.generate_hash(length=8)}"

        result = UnifiedWebhookWrapperService().process_reversal_webhook(
            payment_id=self.payment_id,
            reversal_id=chargeback_id,
            amount=100.0,
            reversal_type="chargeback",
            reversal_date=today(),
            reason={"code": "AC04", "description": "Account closed"},
        )
        self.assertEqual(result.get("status"), "success", f"chargeback did not book: {result}")

        key = f"{self.payment_id}_chargeback_{chargeback_id}"
        je_name = frappe.db.get_value("Journal Entry", {"cheque_no": key, "docstatus": ["!=", 2]}, "name")
        self.assertTrue(je_name, f"no Journal Entry booked under {key!r}")
        remark = frappe.db.get_value("Journal Entry", je_name, "user_remark") or ""

        self.assertIn("CHARGEBACK", remark, f"chargeback narrated as something else: {remark!r}")
        self.assertNotIn("REFUND", remark, f"chargeback narrated as a refund: {remark!r}")
        self.assertIn("AC04", remark, f"Mollie reason code dropped from the entry: {remark!r}")
        self.assertIn("Account closed", remark, f"Mollie reason text dropped: {remark!r}")

    def test_a_reversal_whose_journal_entry_did_not_post_is_not_reported_as_success(self):
        """A submit that throws still leaves docstatus=1. Success needs a posted ledger.

        Frappe's ``Document.save()`` runs ``db_update()`` **before**
        ``run_post_save_methods()``, and ``on_submit`` is what triggers GL posting.
        So a Journal Entry whose submit raises is already at ``docstatus=1`` in the
        database -- and ``secure_document_operation`` catches the error without
        rolling back (``secure_operations.py:966-985``). The creator then logged
        "(draft)" (it is not a draft) and returned ``je.name`` regardless, so the
        caller's "did I get a name?" success test read a failed posting as success.

        That is not merely a wrong status. ``find_booked_reversal`` counts anything
        with ``docstatus != 2``, so the unposted entry claims the reversal key and
        every one of Mollie's ~10 redeliveries answers "already processed". The
        refund is reported done, permanently, having never reached the ledger.

        The failure is injected with a **group** income account, which ERPNext
        rejects in ``GLEntry.on_update`` -- after the GL row is inserted, which is
        exactly why this state arises at all.
        """
        group_income = frappe.get_value(
            "Account", {"company": COMPANY, "root_type": "Income", "is_group": 1}, "name"
        )
        self.assertTrue(group_income, "need a group income account to make the posting fail")

        previous = frappe.db.get_single_value("Verenigingen Settings", "unrestricted_donation_account")
        frappe.db.set_single_value("Verenigingen Settings", "unrestricted_donation_account", group_income)
        frappe.clear_document_cache("Verenigingen Settings", "Verenigingen Settings")
        self.addCleanup(frappe.clear_document_cache, "Verenigingen Settings", "Verenigingen Settings")
        self.addCleanup(
            frappe.db.set_single_value,
            "Verenigingen Settings",
            "unrestricted_donation_account",
            previous,
        )

        self._make_forward_journal_entry()
        refund_id = f"re_unposted_{frappe.generate_hash(length=8)}"
        key = f"{self.payment_id}_refund_{refund_id}"

        result = UnifiedWebhookWrapperService().process_reversal_webhook(
            payment_id=self.payment_id,
            reversal_id=refund_id,
            amount=100.0,
            reversal_type="refund",
            reversal_date=today(),
        )

        self.assertNotEqual(
            result.get("status"),
            "success",
            f"the ledger was never posted, so this is not a success: {result}",
        )
        self.assertFalse(
            frappe.get_all("Journal Entry", filters={"cheque_no": key, "docstatus": ["!=", 2]}, pluck="name"),
            "an unposted Journal Entry must not be left claiming the reversal key -- "
            "find_booked_reversal counts docstatus != 2, so it would answer "
            "'already processed' to every redelivery of a refund that never reached the ledger",
        )
        live = frappe.get_all(
            "Bank Transaction",
            filters={"reference_number": key, "docstatus": ["!=", 2]},
            pluck="name",
        )
        self.assertFalse(
            live,
            "the Journal Entry did not post, so its Bank Transaction must be withdrawn -- "
            f"a live row here is a phantom withdrawal on the clearing account: {live}",
        )

    def test_a_reversal_journal_entry_that_is_still_live_keeps_its_bank_transaction_2754(self):
        """#2754: a Journal Entry whose discard was BLOCKED is live, so its bank line must stay.

        The submit fails AFTER ``docstatus=1`` is written (a Credit-only income account
        refuses the refund's debit in ``GLEntry.on_update``), then a REAL file lock
        (``je.lock()``) makes the discard's ``cancel()`` refuse up front, so the entry is
        still docstatus 1. The creator returns None for that exactly as for a clean cancel,
        and the caller used to withdraw the Bank Transaction anyway: a posted reversal
        Journal Entry with no bank line.
        """
        self._make_forward_journal_entry()
        restricted = make_balance_restricted_account(COMPANY, "Income", "Credit")
        previous = frappe.db.get_single_value("Verenigingen Settings", "unrestricted_donation_account")
        frappe.db.set_single_value("Verenigingen Settings", "unrestricted_donation_account", restricted)
        frappe.clear_document_cache("Verenigingen Settings", "Verenigingen Settings")
        self.addCleanup(frappe.clear_document_cache, "Verenigingen Settings", "Verenigingen Settings")
        self.addCleanup(
            frappe.db.set_single_value, "Verenigingen Settings", "unrestricted_donation_account", previous
        )
        refund_id = f"re_live_{frappe.generate_hash(length=8)}"
        key = f"{self.payment_id}_refund_{refund_id}"

        locks = []
        real_discard = booking_support.discard_unposted_journal_entry

        def lock_then_discard(je_name, *args, **kwargs):
            je = frappe.get_doc("Journal Entry", je_name)
            je.lock()
            locks.append(je)
            return real_discard(je_name, *args, **kwargs)

        self.expectErrorLog(
            "Secure Operation Failed: submit on Journal Entry",
            "Mollie Journal Entry Not Posted",
            "Mollie Journal Entry Still Claims Its Key",
            "Mollie Reversal Needs Manual Reconciliation",
        )
        try:
            with patch.object(refund_creator_module, "discard_unposted_journal_entry", lock_then_discard):
                result = UnifiedWebhookWrapperService().process_reversal_webhook(
                    payment_id=self.payment_id,
                    reversal_id=refund_id,
                    amount=100.0,
                    reversal_type="refund",
                    reversal_date=today(),
                )
        finally:
            for je in locks:
                je.unlock()

        self.assertEqual(result["status"], "error", "the first delivery must stay non-2xx")
        live_jes = frappe.get_all("Journal Entry", filters={"cheque_no": key, "docstatus": 1}, pluck="name")
        self.assertTrue(live_jes, "premise: the blocked discard must leave the Journal Entry live")
        bank_transactions = frappe.get_all(
            "Bank Transaction", filters={"reference_number": key}, fields=["name", "docstatus"]
        )
        self.assertEqual(len(bank_transactions), 1, "premise: the booker wrote exactly one bank line")
        self.assertEqual(
            bank_transactions[0].docstatus,
            1,
            f"live Journal Entry {live_jes} books this reversal, so its Bank Transaction "
            f"{bank_transactions[0].name} must not be withdrawn",
        )
        self.assertTrue(
            frappe.get_all(
                "Error Log",
                filters={"method": "Mollie Reversal Needs Manual Reconciliation", "error": ["like", f"%{live_jes[0]}%"]},
                pluck="name",
            ),
            "staff must be told the live entry and the bank line need reconciling by hand",
        )

    def test_redelivery_does_not_reconcile_a_half_posted_live_entry_2608(self):
        """#2608 round 3: the #2754 kept line stays untouched when Mollie redelivers.

        Same real flow as the #2754 test (``je.lock()`` blocks the discard, the entry stays live
        with an incomplete ledger). The redelivery must not link or reconcile the kept line and
        must not write another one: the entry was not finished BY discovery, and its ledger is
        not known to be complete.
        """
        self._make_forward_journal_entry()
        restricted = make_balance_restricted_account(COMPANY, "Income", "Credit")
        previous = frappe.db.get_single_value("Verenigingen Settings", "unrestricted_donation_account")
        frappe.db.set_single_value("Verenigingen Settings", "unrestricted_donation_account", restricted)
        frappe.clear_document_cache("Verenigingen Settings", "Verenigingen Settings")
        self.addCleanup(frappe.clear_document_cache, "Verenigingen Settings", "Verenigingen Settings")
        self.addCleanup(
            frappe.db.set_single_value, "Verenigingen Settings", "unrestricted_donation_account", previous
        )
        refund_id = f"re_live_{frappe.generate_hash(length=8)}"
        key = f"{self.payment_id}_refund_{refund_id}"
        locks = []
        real_discard = booking_support.discard_unposted_journal_entry

        def lock_then_discard(je_name, *args, **kwargs):
            je = frappe.get_doc("Journal Entry", je_name)
            je.lock()
            locks.append(je)
            return real_discard(je_name, *args, **kwargs)

        self.expectErrorLog(
            "Secure Operation Failed: submit on Journal Entry",
            "Mollie Journal Entry Not Posted",
            "Mollie Journal Entry Still Claims Its Key",
            "Mollie Reversal Needs Manual Reconciliation",
        )

        def deliver():
            return UnifiedWebhookWrapperService().process_reversal_webhook(
                payment_id=self.payment_id,
                reversal_id=refund_id,
                amount=100.0,
                reversal_type="refund",
                reversal_date=today(),
            )

        try:
            with patch.object(refund_creator_module, "discard_unposted_journal_entry", lock_then_discard):
                deliver()
        finally:
            for je in locks:
                je.unlock()
        (live_je,) = frappe.get_all("Journal Entry", filters={"cheque_no": key, "docstatus": 1}, pluck="name")
        (kept,) = frappe.get_all("Bank Transaction", filters={"reference_number": key}, pluck="name")
        before = frappe.db.get_value("Bank Transaction", kept, ["docstatus", "status"])
        self.assertEqual(
            frappe.get_all(
                "Bank Transaction Payments", filters={"parent": kept, "payment_entry": live_je}, pluck="name"
            ),
            [],
            "premise: the kept line is not linked to the live entry",
        )

        deliver()

        self.assertEqual(frappe.get_all("Bank Transaction", filters={"reference_number": key}, pluck="name"), [kept])
        self.assertEqual(frappe.db.get_value("Bank Transaction", kept, ["docstatus", "status"]), before)
        self.assertEqual(
            frappe.get_all(
                "Bank Transaction Payments", filters={"parent": kept, "payment_entry": live_je}, pluck="name"
            ),
            [],
            "redelivery reconciled a half-posted entry",
        )

    def test_a_draft_journal_entry_on_the_key_does_not_keep_the_bank_transaction_2754(self):
        """Control for #2754: only a LIVE (docstatus 1) entry keeps the bank line; a draft does not.

        SHORTCUT: no creator flow leaves a draft behind deterministically, so the refund
        creator is replaced by a stand-in that inserts a draft Journal Entry on the key and
        returns None, like a failed booking. A lookup loosened to ``docstatus != 2`` fails this.
        """
        refund_id = f"re_draft_{frappe.generate_hash(length=8)}"
        key = f"{self.payment_id}_refund_{refund_id}"
        self._make_forward_journal_entry()

        def leave_a_draft(creator, *args, **kwargs):
            je = frappe.get_doc(
                {
                    "doctype": "Journal Entry",
                    "company": COMPANY,
                    "posting_date": today(),
                    "cheque_no": key,
                    "cheque_date": today(),
                    "accounts": [
                        {"account": self.income_account, "debit_in_account_currency": 5},
                        {"account": self.clearing_account, "credit_in_account_currency": 5},
                    ],
                }
            ).insert()
            self.track_test_record("Journal Entry", je.name)
            return None

        self.expectErrorLog("Mollie Reversal Booking Failed")
        with patch.object(refund_creator_module.DonationRefundJournalEntryCreator, "create_refund_journal_entry", leave_a_draft):
            UnifiedWebhookWrapperService().process_reversal_webhook(
                payment_id=self.payment_id,
                reversal_id=refund_id,
                amount=100.0,
                reversal_type="refund",
                reversal_date=today(),
            )

        self.assertEqual(
            frappe.db.get_value("Journal Entry", {"cheque_no": key}, "docstatus"), 0, "premise: a draft"
        )
        bank_transactions = frappe.get_all(
            "Bank Transaction", filters={"reference_number": key}, fields=["name", "docstatus"]
        )
        self.assertEqual(len(bank_transactions), 1, "premise: the booker wrote one bank line")
        self.assertEqual(bank_transactions[0].docstatus, 2, "a draft is not live: the bank line is withdrawn")

    def test_the_sweep_also_reverses_in_kind_not_always_with_a_journal_entry(self):
        """The payment-webhook sweep must dispatch on the forward artefact too.

        `process_reversal_webhook` was taught to mirror the forward booking, but
        `_process_pending_refunds` -- the route the **payment webhook** actually
        takes, via `_handle_fully_processed_payment` / `_handle_new_payment_processing`
        -- was only taught idempotency, and still books Bank Transaction + Journal
        Entry unconditionally.

        For a donation forward-booked as a Payment Entry that produces exactly the
        posting the dispatch fix exists to prevent: income debited that this payment
        never recognised, and the receivable it *did* clear left cleared. Which
        artefact you end up with is a race between this route and the refund
        webhook, and this one's is wrong.

        Booking once is not the same as booking correctly. `find_booked_reversal`
        gives the first; only dispatch gives the second.
        """
        forward = create_unified_payment_entry(
            donation_doc=self.donation,
            mollie_payment_id=self.payment_id,
            amount=100.0,
            payment_type="Receive",
        )
        self.assertIsNotNone(forward, "forward Payment Entry not booked - fixture problem")

        refund_id = f"re_sweep_{frappe.generate_hash(length=8)}"
        key = f"{self.payment_id}_refund_{refund_id}"

        results = UnifiedWebhookWrapperService()._process_pending_refunds(
            self.donation,
            self.payment_id,
            [{"refund_id": refund_id, "amount": 100.0, "refund_date": today()}],
        )
        self.assertTrue(results, "the sweep should report what it did")

        jes = frappe.get_all(
            "Journal Entry", filters={"cheque_no": key, "docstatus": ["!=", 2]}, pluck="name"
        )
        pes = frappe.get_all(
            "Payment Entry", filters={"reference_no": key, "docstatus": ["!=", 2]}, pluck="name"
        )
        self.assertEqual(
            (len(pes), len(jes)),
            (1, 0),
            "the sweep reversed a Payment-Entry-booked donation with a Journal Entry: "
            f"Payment Entries={pes}, Journal Entries={jes}. That debits income the "
            "forward payment never recognised and leaves the receivable it cleared "
            "still cleared (#370).",
        )

    # 23:30 UTC on 3 March is already 4 March in Amsterdam (UTC+1) (#2162).
    LATE_EVENING_UTC = "2026-03-03T23:30:00+00:00"

    def test_a_late_evening_utc_refund_books_on_the_site_local_day_2162(self):
        """Payment Entry route: the posting date follows the SITE timezone, not Mollie's UTC."""
        forward = create_unified_payment_entry(
            donation_doc=self.donation,
            mollie_payment_id=self.payment_id,
            amount=100.0,
            payment_type="Receive",
        )
        self.assertIsNotNone(forward, "forward Payment Entry not booked - fixture problem")
        refund_id = f"re_tz_{frappe.generate_hash(length=8)}"
        with system_timezone("Europe/Amsterdam"):
            result = UnifiedWebhookWrapperService().process_reversal_webhook(
                payment_id=self.payment_id,
                reversal_id=refund_id,
                amount=100.0,
                reversal_type="refund",
                reversal_date=self.LATE_EVENING_UTC,
            )
        self.assertEqual(result.get("status"), "success", f"reversal did not book: {result}")
        key = f"{self.payment_id}_refund_{refund_id}"
        posted = frappe.db.get_value("Payment Entry", {"reference_no": key, "docstatus": 1}, "posting_date")
        self.assertEqual(getdate(posted), getdate("2026-03-04"))

    def test_the_same_instant_books_a_day_earlier_west_of_utc_2162(self):
        """Control: 05:00 UTC on 4 March is still 3 March in Honolulu (UTC-10).

        A fix that hardcodes Europe/Amsterdam (or shifts by a fixed hour) books this on the 4th.
        """
        forward = create_unified_payment_entry(
            donation_doc=self.donation,
            mollie_payment_id=self.payment_id,
            amount=100.0,
            payment_type="Receive",
        )
        self.assertIsNotNone(forward, "forward Payment Entry not booked - fixture problem")
        refund_id = f"re_hnl_{frappe.generate_hash(length=8)}"
        with system_timezone("Pacific/Honolulu"):
            result = UnifiedWebhookWrapperService().process_reversal_webhook(
                payment_id=self.payment_id,
                reversal_id=refund_id,
                amount=100.0,
                reversal_type="refund",
                reversal_date="2026-03-04T05:00:00+00:00",
            )
        self.assertEqual(result.get("status"), "success", f"reversal did not book: {result}")
        key = f"{self.payment_id}_refund_{refund_id}"
        posted = frappe.db.get_value("Payment Entry", {"reference_no": key, "docstatus": 1}, "posting_date")
        self.assertEqual(getdate(posted), getdate("2026-03-03"))

    def test_a_late_evening_utc_chargeback_journal_entry_books_on_the_local_day_2162(self):
        """Journal Entry route (discovery path hands over Mollie's raw ISO string)."""
        self._make_forward_journal_entry()
        chargeback_id = f"chb_tz_{frappe.generate_hash(length=8)}"
        with system_timezone("Europe/Amsterdam"):
            result = UnifiedWebhookWrapperService().process_reversal_webhook(
                payment_id=self.payment_id,
                reversal_id=chargeback_id,
                amount=100.0,
                reversal_type="chargeback",
                reversal_date=self.LATE_EVENING_UTC,
            )
        self.assertEqual(result.get("status"), "success", f"chargeback did not book: {result}")
        key = f"{self.payment_id}_chargeback_{chargeback_id}"
        posted = frappe.db.get_value("Journal Entry", {"cheque_no": key, "docstatus": 1}, "posting_date")
        self.assertEqual(getdate(posted), getdate("2026-03-04"))

    def test_the_payment_entry_creator_converts_a_raw_utc_refund_date_2162(self):
        """``create_refund_payment_entry`` called directly with Mollie's raw timestamp."""
        refund_id = f"re_pe_{frappe.generate_hash(length=8)}"
        with system_timezone("Europe/Amsterdam"):
            pe = create_refund_payment_entry(
                donation_doc=self.donation,
                mollie_payment_id=self.payment_id,
                refund_id=refund_id,
                refund_amount=100.0,
                refund_date=self.LATE_EVENING_UTC,
            )
        self.assertIsNotNone(pe, "refund Payment Entry not booked - fixture problem")
        self.assertEqual(getdate(pe.posting_date), getdate("2026-03-04"))

    def _handle_refund(self, created_at, zone="Europe/Amsterdam"):
        """Run RefundHandler._create_refund_entry on a Mollie-shaped refund (``created_at`` is a
        STRING in the real SDK) and return (result, refund_id)."""
        from types import SimpleNamespace

        from verenigingen.verenigingen_payments.mollie.services.handlers.refund_handler import (
            RefundHandler,
        )

        refund = SimpleNamespace(
            id=f"re_h_{frappe.generate_hash(length=8)}",
            amount={"value": "100.00", "currency": "EUR"},
            created_at=created_at,
        )
        with system_timezone(zone):
            return RefundHandler(mollie_client=object())._create_refund_entry(self.payment_id, refund), refund.id

    def test_the_refund_handler_books_a_string_created_at_on_the_local_day_2162(self):
        """19:00 UTC on 3 March is the 3rd in Amsterdam and the 4th in Kolkata (pin-sensitive).

        The old ``refund.created_at.date()`` raised AttributeError on the SDK's string.
        """
        result, refund_id = self._handle_refund("2026-03-03T19:00:00+00:00")
        self.assertEqual(result.get("status"), "processed", result)
        key = f"{self.payment_id}_refund_{refund_id}"
        posted = frappe.db.get_value("Payment Entry", {"reference_no": key, "docstatus": 1}, "posting_date")
        self.assertEqual(getdate(posted), getdate("2026-03-03"))

    def test_the_refund_handler_survives_an_unreadable_created_at_2162(self):
        """Garbage must not crash the handler; the refund books on today IN THE SITE'S ZONE.

        "Today" is read under the same zone the handler ran in: a bare getdate() out here uses the test
        site's own zone, which is a different calendar day for part of every day (Kolkata vs Amsterdam:
        18:30-23:00 UTC; red in the merge queue at 22:27 UTC on 2026-11-07).
        """
        zone = "Europe/Amsterdam"
        result, refund_id = self._handle_refund("garbage", zone=zone)
        self.assertEqual(result.get("status"), "processed", result)
        key = f"{self.payment_id}_refund_{refund_id}"
        posted = frappe.db.get_value("Payment Entry", {"reference_no": key, "docstatus": 1}, "posting_date")
        with system_timezone(zone):
            today_in_zone = getdate()
        self.assertEqual(getdate(posted), today_in_zone)

    def test_a_pin_sensitive_utc_refund_books_on_the_local_day_2162(self):
        """19:00 UTC on 3 March: the 3rd in Amsterdam, the 4th in Kolkata, so a dropped pin goes red."""
        refund_id = f"re_pin_{frappe.generate_hash(length=8)}"
        with system_timezone("Europe/Amsterdam"):
            pe = create_refund_payment_entry(
                donation_doc=self.donation,
                mollie_payment_id=self.payment_id,
                refund_id=refund_id,
                refund_amount=100.0,
                refund_date="2026-03-03T19:00:00+00:00",
            )
        self.assertIsNotNone(pe, "refund Payment Entry not booked - fixture problem")
        self.assertEqual(getdate(pe.posting_date), getdate("2026-03-03"))

    def test_the_sweep_books_a_pending_refund_on_the_local_day_2162(self):
        """The payment-webhook sweep carries ``createdAt`` verbatim as ``refund_date``."""
        forward = create_unified_payment_entry(
            donation_doc=self.donation,
            mollie_payment_id=self.payment_id,
            amount=100.0,
            payment_type="Receive",
        )
        self.assertIsNotNone(forward, "forward Payment Entry not booked - fixture problem")
        refund_id = f"re_sw_{frappe.generate_hash(length=8)}"
        with system_timezone("Europe/Amsterdam"):
            results = UnifiedWebhookWrapperService()._process_pending_refunds(
                self.donation,
                self.payment_id,
                [{"refund_id": refund_id, "amount": 100.0, "refund_date": self.LATE_EVENING_UTC}],
            )
        self.assertTrue(results, "the sweep should report what it did")
        key = f"{self.payment_id}_refund_{refund_id}"
        posted = frappe.db.get_value("Payment Entry", {"reference_no": key, "docstatus": 1}, "posting_date")
        self.assertEqual(getdate(posted), getdate("2026-03-04"))

    def test_withdrawing_a_bank_transaction_cancels_it_and_frees_its_reference(self):
        """The compensating write when a reversal's Journal Entry never arrives.

        The booker writes the Bank Transaction first, so a Journal Entry failure
        would otherwise leave a phantom withdrawal on the clearing account.

        Cancelled, not deleted. ``frappe.model.delete_doc`` runs
        ``check_permission_and_not_submitted`` *before* its ``if not force:`` guard,
        so ``force=True`` cannot remove a submitted document anyway -- and a cancelled
        row is auditable where a deleted one is not. What matters is that the
        reference is free again, so the next delivery books rather than adopting a
        withdrawal that was explicitly undone.

        SCOPE: this covers the compensating write itself. The end-to-end path is
        covered by the group-account test above.
        """
        reference = f"tr_withdraw_{frappe.generate_hash(length=8)}_refund_re_x"
        bt = self._make_withdrawal_bank_transaction(100.0, reference, self.bank_account)
        self.assertEqual(
            frappe.db.get_value("Bank Transaction", bt, "docstatus"),
            1,
            "the fixture must be submitted, or this proves nothing",
        )

        UnifiedWebhookWrapperService()._withdraw_bank_transaction(bt)

        self.assertEqual(
            frappe.db.get_value("Bank Transaction", bt, "docstatus"),
            2,
            f"Bank Transaction {bt} was not cancelled, so it remains a phantom withdrawal",
        )
        self.assertIsNone(
            get_bank_transaction_creator()._check_existing_by_reference(reference),
            "a cancelled Bank Transaction must not be adopted by the next delivery -- "
            "the Journal Entry would then reconcile against a cancelled document, and "
            "that failure is swallowed",
        )


class TestFindBookedPaymentAmbiguity(_RefundFixtureMixin, EnhancedTestCase):
    """Ambiguity must be refused whether or not a Donation exists.

    ``find_booked_payment`` refuses to guess when a Donation is present and both a
    Journal Entry and a Payment Entry claim the payment -- but with no Donation it
    falls through to ``if payment_entry: return ("dues", ...)``, silently
    preferring one artefact. That is the exact behaviour the AMBIGUOUS branch
    exists to prevent, and it misfiles the reversal as dues.
    """

    def setUp(self):
        super().setUp()
        self.ensure_mode_of_payment("Mollie", "Bank")
        self.clearing_account = self._ensure_clearing_account()
        self.income_account = self._ensure_income_account()
        self.cost_center = frappe.get_value("Company", COMPANY, "cost_center")
        self.receivable = frappe.get_value(
            "Account", {"company": COMPANY, "account_type": "Receivable", "is_group": 0}, "name"
        )
        self.donor = self._make_donor()
        self.customer = frappe.get_doc("Donor", self.donor).get_or_create_customer()

    def _make_balanced_forward_je(self, payment_id):
        """A forward donation booking: Dr Mollie Clearing / Cr Donation Income.

        Named for what it is rather than `_make_submitted_journal_entry`, which
        already exists in `mollie/tests/test_webhook_wrapper_unified_sweep.py` and
        builds something quite different -- an unbalanced single-row stub whose
        docstatus is forced in the DB to skip JE validation. Two builders with one
        name is what the duplicate-helper ratchet flags, and the honest fix is the
        name, since neither can be replaced by the other: this one has to post a
        real balanced entry because the ambiguity lookup reads its GL rows.
        """
        je = frappe.new_doc("Journal Entry")
        je.voucher_type = "Journal Entry"
        je.company = COMPANY
        je.posting_date = today()
        je.cheque_no = payment_id
        je.cheque_date = today()
        je.user_remark = "forward donation booking (ambiguity fixture)"
        for account, debit, credit in (
            (self.clearing_account, 100.0, 0),
            (self.income_account, 0, 100.0),
        ):
            je.append(
                "accounts",
                {
                    "account": account,
                    "debit_in_account_currency": debit,
                    "credit_in_account_currency": credit,
                    "cost_center": self.cost_center,
                },
            )
        je.insert(ignore_permissions=True)
        je.submit()
        self.track_test_record("Journal Entry", je.name)
        return je.name

    def _make_submitted_receive_payment_entry(self, payment_id):
        """A forward donation booking by the older flow: Dr Bank / Cr Receivable."""
        pe = frappe.new_doc("Payment Entry")
        pe.payment_type = "Receive"
        pe.posting_date = today()
        pe.company = COMPANY
        pe.party_type = "Customer"
        pe.party = self.customer
        pe.paid_amount = 100.0
        pe.received_amount = 100.0
        pe.reference_no = payment_id
        pe.reference_date = today()
        pe.paid_from = self.receivable
        pe.paid_to = self.clearing_account
        pe.cost_center = self.cost_center
        pe.insert(ignore_permissions=True)
        pe.submit()
        self.track_test_record("Payment Entry", pe.name)
        return pe.name

    def test_both_artefacts_without_a_donation_are_ambiguous_not_dues(self):
        payment_id = f"tr_amb_{frappe.generate_hash(length=8)}"
        self.assertFalse(
            frappe.db.exists("Donation", {"payment_id": payment_id}),
            "this test is about the no-Donation path",
        )

        je = self._make_balanced_forward_je(payment_id)
        pe = self._make_submitted_receive_payment_entry(payment_id)

        booked = find_booked_payment(payment_id)
        self.assertIsNotNone(booked, "both artefacts exist, so something is booked")
        self.assertEqual(
            booked[0],
            AMBIGUOUS,
            f"payment {payment_id} is booked as both Journal Entry {je} and Payment Entry {pe}; "
            f"reporting {booked[0]!r} picks one artefact by falling through, which is what the "
            "AMBIGUOUS branch exists to prevent",
        )
