# -*- coding: utf-8 -*-
"""
Integration tests for
verenigingen/services/billing/sales_invoice_account_handler.py

This module is wired as a Sales Invoice ``validate`` doc_event
(verenigingen/hooks/doc_events.py:157), so the tests drive it through the REAL
hook pipeline by saving genuine Sales Invoice documents via the factory and
asserting the resulting ``debit_to`` field, rather than calling the handler
with hand-built mock docs (which only exercised the early-return guards and
left the actual account-override body — the bulk of the module — uncovered).

What set_membership_receivable_account does:
  When a Sales Invoice's debit_to equals the Company default receivable account
  AND the invoice IS a dues invoice, it overrides debit_to with
  Verenigingen Payments Settings.dues_payments_receivable_account.
  A dues invoice is one the app marked ``is_membership_invoice`` when it generated
  it, or (hand-made / imported invoices) one whose item name, item group or remarks
  contain a ``Verenigingen Payments Settings.dues_keywords`` keyword. Being a
  Member's customer is NOT a signal (maintainer ruling 2026-12-22, #4667)
  — but ONLY when that account belongs to the same company (company-mismatch
  guard added to avoid GL errors in multi-company setups / tests).

ISOLATION:
  Each test mutates the single Verenigingen Payments Settings doc; setUp
  snapshots dues_payments_receivable_account and tearDown restores it. Invoices
  are created as drafts (not submitted) so FrappeTestCase's transaction rollback
  reclaims them; any explicitly committed rows are force-deleted in tearDown.
"""

import frappe
from frappe.utils import nowdate

from verenigingen.services.billing.sales_invoice_account_handler import (
    set_membership_receivable_account,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase, shared_fixture
from verenigingen.tests.fixtures.singleton_backup import CommittingSingletonBackupMixin


class TestSalesInvoiceAccountHandler(EnhancedTestCase):
    COMPANY = "_Test Company"
    COMPANY_DEFAULT_RECEIVABLE = "Debtors - _TC"
    DUES_RECEIVABLE = "_Test Receivable - _TC"
    INCOME_ACCOUNT = "Test Sales Income - _TC"

    def setUp(self):
        super().setUp()
        self._tracked = []  # (doctype, name) force-deleted in tearDown
        # Snapshot the one Settings field the handler reads.
        self._orig_dues_acct = frappe.db.get_single_value(
            "Verenigingen Payments Settings", "dues_payments_receivable_account"
        )
        self._orig_dues_keywords = frappe.db.get_single_value(
            "Verenigingen Payments Settings", "dues_keywords"
        )

    def tearDown(self):
        # Restore Settings.
        frappe.db.set_value(
            "Verenigingen Payments Settings",
            "Verenigingen Payments Settings",
            "dues_payments_receivable_account",
            self._orig_dues_acct,
        )
        frappe.db.set_value(
            "Verenigingen Payments Settings",
            "Verenigingen Payments Settings",
            "dues_keywords",
            self._orig_dues_keywords,
        )
        frappe.clear_document_cache("Verenigingen Payments Settings", "Verenigingen Payments Settings")
        for doctype, name in reversed(self._tracked):
            if frappe.db.exists(doctype, name):
                try:
                    frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
                except Exception:
                    pass
        frappe.db.commit()
        super().tearDown()

    # ------------------------------------------------------------------
    # Fixture helpers
    # ------------------------------------------------------------------
    def _insert_doc(self, doc):
        """Insert a fixture/test doc through the real save pipeline (runs hooks)."""
        doc.insert(ignore_permissions=True)
        return doc

    @shared_fixture
    def _ensure_item_group(self, name):
        """Get-or-create an Item Group the test depends on.

        CI seeds a fresh site that lacks the membership Item Groups the handler
        keys on (``set_membership_receivable_account`` matches item_group against
        ["Membership", "Contributie", "Lidmaatschap"]), so the test must create
        them rather than assume dev-site data exists. `test_verenigingen_settings.py`
        creates an Item with `item_group="Membership"` directly, with no
        Item-Group-creation step of its own -- it depends on THIS site-wide row
        already existing.

        @shared_fixture (#1026): Item Group is site-wide master data with no
        company/test scope; without it the captured-insert drain would claim the
        row for whichever test calls it first.

        NOT appended to `self._tracked` (review finding on #1073): this class's
        own `tearDown()` force-deletes everything in that list unconditionally,
        independent of both drains, so `@shared_fixture` was previously a
        no-op here -- the row was deleted at the end of whichever test created
        it regardless of the decorator. Confirmed by reading `tearDown()`
        below: it does not consult `_insert_capture_suspended` at all.
        """
        if not frappe.db.exists("Item Group", name):
            ig = frappe.new_doc("Item Group")
            ig.item_group_name = name
            ig.parent_item_group = "All Item Groups"
            ig.is_group = 0
            ig.insert(ignore_permissions=True)
        return name

    def _set_dues_account(self, account):
        frappe.db.set_value(
            "Verenigingen Payments Settings",
            "Verenigingen Payments Settings",
            "dues_payments_receivable_account",
            account,
        )
        frappe.clear_document_cache("Verenigingen Payments Settings", "Verenigingen Payments Settings")

    def _set_dues_keywords(self, keywords):
        frappe.db.set_value(
            "Verenigingen Payments Settings",
            "Verenigingen Payments Settings",
            "dues_keywords",
            keywords,
        )
        frappe.clear_document_cache("Verenigingen Payments Settings", "Verenigingen Payments Settings")

    def _make_customer(self, with_member=False):
        cust = frappe.new_doc("Customer")
        cust.customer_name = f"SIAH Cust {frappe.generate_hash(length=8)}"
        cust.customer_type = "Individual"
        cust.customer_group = "Individual"
        cust.territory = "Netherlands"
        cust.insert(ignore_permissions=True)
        self._tracked.append(("Customer", cust.name))

        if with_member:
            member = frappe.new_doc("Member")
            member.first_name = "SIAH"
            member.last_name = f"M{frappe.generate_hash(length=6)}"
            member.email = f"siah.{frappe.generate_hash(length=8)}@example.com"
            member.member_since = nowdate()
            member.customer = cust.name
            member.save()
            self._tracked.append(("Member", member.name))
        return cust

    def _build_invoice(
        self,
        customer,
        item_name="Generic Service",
        item_group="Services",
        remarks=None,
        debit_to=None,
        is_membership_invoice=0,
    ):
        """Build (not insert) a Sales Invoice draft for _Test Company.

        Currency is taken from the company default so it matches the receivable
        account currency (ERPNext rejects a party-account currency mismatch).
        """
        currency = frappe.db.get_value("Company", self.COMPANY, "default_currency")
        cost_center = frappe.db.get_value("Company", self.COMPANY, "cost_center")
        # Ensure the linked Item Group exists (CI seeds a bare site).
        self._ensure_item_group(item_group)
        doc = frappe.get_doc(
            {
                "doctype": "Sales Invoice",
                "company": self.COMPANY,
                "currency": currency,
                "conversion_rate": 1.0,
                "debit_to": debit_to if debit_to is not None else self.COMPANY_DEFAULT_RECEIVABLE,
                "customer": customer,
                "posting_date": nowdate(),
                "due_date": nowdate(),
                "remarks": remarks,
                "is_membership_invoice": is_membership_invoice,
                "items": [
                    {
                        "item_name": item_name,
                        "item_group": item_group,
                        "qty": 1,
                        "rate": 10,
                        "uom": "Nos",
                        "income_account": self.INCOME_ACCOUNT,
                        "cost_center": cost_center,
                    }
                ],
            }
        )
        return doc

    # ==================================================================
    # Positive override paths: the invoice IS a dues invoice
    # ==================================================================
    def test_override_applied_for_app_generated_dues_invoice_flag(self):
        """The app marks every dues invoice it generates with is_membership_invoice=1
        (invoice generator, application approval, Mollie dues processor). That flag
        alone moves the invoice, whatever its item, group or remarks say."""
        self._set_dues_account(self.DUES_RECEIVABLE)
        self._set_dues_keywords("contributie")
        cust = self._make_customer()
        doc = self._build_invoice(
            cust.name, item_name="Generic Service", item_group="Services", is_membership_invoice=1
        )
        self._insert_doc(doc)  # runs the validate hook
        self._tracked.append(("Sales Invoice", doc.name))
        self.assertEqual(doc.debit_to, self.DUES_RECEIVABLE)

    def test_override_applied_for_invoice_from_real_dues_generator(self):
        """An invoice produced by the app's own generator (real Membership Dues
        Schedule, InvoiceGenerationOrchestrator) lands on the dues receivable, read
        back from the GL after submit, not only from the in-memory doc."""
        from verenigingen.services.billing.invoice_generation_orchestrator import (
            InvoiceGenerationOrchestrator,
        )

        self._set_dues_account(self.DUES_RECEIVABLE)
        member = self.create_test_member(first_name="Recv4667", last_name="Gen", birth_date="1982-11-11")
        self.link_member_to_customer(member)
        self.create_test_membership(member_name=member.name, membership_type_name="Regular Member")
        schedule_name = frappe.get_all(
            "Membership Dues Schedule", filters={"member": member.name, "status": "Active"}, pluck="name"
        )[0]
        schedule = frappe.get_doc("Membership Dues Schedule", schedule_name)
        schedule.test_mode = 0
        result = InvoiceGenerationOrchestrator(schedule).generate(force=True)
        self.assertTrue(result.success, f"generate failed: {result.error_message}")
        invoice = result.data
        self._tracked.append(("Sales Invoice", invoice.name))
        self.assertEqual(invoice.is_membership_invoice, 1)
        self.assertEqual(invoice.debit_to, self.DUES_RECEIVABLE)
        if invoice.docstatus == 0:
            invoice.submit()
        gl_accounts = frappe.get_all(
            "GL Entry",
            filters={"voucher_type": "Sales Invoice", "voucher_no": invoice.name, "debit": [">", 0]},
            pluck="account",
        )
        self.assertEqual(gl_accounts, [self.DUES_RECEIVABLE])

    def test_override_applied_for_hand_made_invoice_with_dues_keyword_item_group(self):
        """A hand-made invoice (no app flag) is a dues invoice when its item group
        contains a configured dues keyword. The keyword comes from the setting."""
        self._set_dues_account(self.DUES_RECEIVABLE)
        self._set_dues_keywords("contributie")
        cust = self._make_customer()
        doc = self._build_invoice(cust.name, item_name="Annual Fee", item_group="Contributie")
        self._insert_doc(doc)
        self._tracked.append(("Sales Invoice", doc.name))
        self.assertEqual(doc.debit_to, self.DUES_RECEIVABLE)

    def test_override_applied_for_hand_made_invoice_with_configured_keyword_in_item_name(self):
        """The keyword is the CONFIGURED one: 'ledenbijdrage' is not in any literal list."""
        self._set_dues_account(self.DUES_RECEIVABLE)
        self._set_dues_keywords("ledenbijdrage")
        cust = self._make_customer()
        doc = self._build_invoice(cust.name, item_name="V7 Ledenbijdrage 2027", item_group="Services")
        self._insert_doc(doc)
        self._tracked.append(("Sales Invoice", doc.name))
        self.assertEqual(doc.debit_to, self.DUES_RECEIVABLE)

    def test_override_applied_via_configured_keyword_in_remarks(self):
        """Remarks containing a configured dues keyword mark a hand-made invoice."""
        self._set_dues_account(self.DUES_RECEIVABLE)
        self._set_dues_keywords("ledenbijdrage, contributie")
        cust = self._make_customer()
        doc = self._build_invoice(
            cust.name,
            item_name="Generic Service",
            item_group="Services",
            remarks="Betaling Ledenbijdrage 2026",
        )
        self._insert_doc(doc)
        self._tracked.append(("Sales Invoice", doc.name))
        self.assertEqual(doc.debit_to, self.DUES_RECEIVABLE)

    # ==================================================================
    # Negative paths: not a dues invoice, so no override (#4667)
    # ==================================================================
    def test_no_override_for_non_dues_invoice_of_member_customer(self):
        """Maintainer ruling 2026-12-22 (#4667): the dues receivable applies to dues
        invoices only. A plain invoice to a customer linked to a Member stays on the
        company default. This replaces the old test that pinned 'customer is a
        Member' (detection Method 2) as a reason to move the invoice.

        CONTROL: the customer really is linked to a Member (asserted), so the old
        rule would have moved this invoice and this test would fail if it came back.
        """
        self._set_dues_account(self.DUES_RECEIVABLE)
        self._set_dues_keywords("contributie")
        cust = self._make_customer(with_member=True)
        self.assertTrue(frappe.db.exists("Member", {"customer": cust.name}))
        for item_name, item_group in (
            ("Generic Service", "Services"),
            ("Donation", "Services"),
            ("Consulting Service", "Consulting"),
        ):
            doc = self._build_invoice(cust.name, item_name=item_name, item_group=item_group)
            self._insert_doc(doc)
            self._tracked.append(("Sales Invoice", doc.name))
            self.assertEqual(doc.debit_to, self.COMPANY_DEFAULT_RECEIVABLE, item_name)

    def test_member_customer_dues_invoice_still_moves(self):
        """Pair of the control above: same member customer, but a dues invoice moves,
        so the member link is irrelevant in BOTH directions."""
        self._set_dues_account(self.DUES_RECEIVABLE)
        cust = self._make_customer(with_member=True)
        doc = self._build_invoice(cust.name, item_name="Generic Service", is_membership_invoice=1)
        self._insert_doc(doc)
        self._tracked.append(("Sales Invoice", doc.name))
        self.assertEqual(doc.debit_to, self.DUES_RECEIVABLE)

    def test_hard_coded_literals_no_longer_decide(self):
        """The literals (membership / lidmaatschap / dues, item groups Membership /
        Lidmaatschap) are gone: with dues_keywords='contributie' they do not move an
        unflagged invoice. Only the configured keywords do."""
        self._set_dues_account(self.DUES_RECEIVABLE)
        self._set_dues_keywords("contributie")
        cust = self._make_customer()
        for item_name, item_group, remarks in (
            ("Membership Dues Q1", "Services", None),
            ("Annual Fee", "Membership", None),
            ("Annual Fee", "Lidmaatschap", None),
            ("Generic Service", "Services", "Payment for lidmaatschap 2026"),
        ):
            doc = self._build_invoice(cust.name, item_name=item_name, item_group=item_group, remarks=remarks)
            self._insert_doc(doc)
            self._tracked.append(("Sales Invoice", doc.name))
            self.assertEqual(doc.debit_to, self.COMPANY_DEFAULT_RECEIVABLE, (item_name, item_group, remarks))

    def test_no_override_for_non_membership_invoice(self):
        """A purely generic invoice (no membership signal anywhere) keeps the
        company default receivable account."""
        self._set_dues_account(self.DUES_RECEIVABLE)
        cust = self._make_customer()
        doc = self._build_invoice(
            cust.name, item_name="Consulting Service", item_group="Services", remarks="Project work"
        )
        self._insert_doc(doc)
        self._tracked.append(("Sales Invoice", doc.name))
        self.assertEqual(doc.debit_to, self.COMPANY_DEFAULT_RECEIVABLE)

    def test_no_override_when_debit_to_not_company_default(self):
        """If debit_to is already a non-default receivable account, the handler
        leaves it alone (the 'only override the company default' guard)."""
        self._set_dues_account(self.DUES_RECEIVABLE)
        cust = self._make_customer()
        # Use a different receivable that is NOT the company default.
        doc = self._build_invoice(
            cust.name,
            item_name="Annual Fee",
            is_membership_invoice=1,
            debit_to="Advance Received - _TC",
        )
        self._insert_doc(doc)
        self._tracked.append(("Sales Invoice", doc.name))
        self.assertEqual(doc.debit_to, "Advance Received - _TC")

    def test_no_override_when_settings_account_empty(self):
        """With no dues_payments_receivable_account configured, even a clear
        membership invoice keeps the company default (early-return guard)."""
        self._set_dues_account(None)
        cust = self._make_customer()
        doc = self._build_invoice(cust.name, item_name="Annual Fee", is_membership_invoice=1)
        self._insert_doc(doc)
        self._tracked.append(("Sales Invoice", doc.name))
        self.assertEqual(doc.debit_to, self.COMPANY_DEFAULT_RECEIVABLE)

    def test_no_override_when_dues_account_belongs_to_other_company(self):
        """Company-mismatch guard: a dues account in a DIFFERENT company must not
        be applied (would otherwise produce a GL company-mismatch error). The
        invoice keeps the company default and the handler returns cleanly."""
        # Pick a receivable account that belongs to a different company.
        other_acct = frappe.db.get_value(
            "Account",
            {"account_type": "Receivable", "is_group": 0, "company": ["!=", self.COMPANY]},
            "name",
        )
        self.assertTrue(other_acct, "need a receivable account in another company for this test")
        self._set_dues_account(other_acct)
        cust = self._make_customer()
        doc = self._build_invoice(cust.name, item_name="Annual Fee", is_membership_invoice=1)
        self._insert_doc(doc)
        self._tracked.append(("Sales Invoice", doc.name))
        # Override skipped -> still the company default.
        self.assertEqual(doc.debit_to, self.COMPANY_DEFAULT_RECEIVABLE)

    def test_no_override_when_customer_name_contains_keyword(self):
        """The keyword is matched against item name, item group and remarks ONLY, not
        the customer: a customer NAMED 'Contributie ...' with a plain item stays on the
        default. The customer name really contains the keyword (asserted)."""
        self._set_dues_account(self.DUES_RECEIVABLE)
        self._set_dues_keywords("contributie")
        cust = self._make_customer()
        frappe.db.set_value("Customer", cust.name, "customer_name", "Contributie Fonds BV")
        self.assertIn("contributie", frappe.db.get_value("Customer", cust.name, "customer_name").lower())
        doc = self._build_invoice(cust.name, item_name="Generic Service", item_group="Services")
        self._insert_doc(doc)
        self._tracked.append(("Sales Invoice", doc.name))
        self.assertEqual(doc.debit_to, self.COMPANY_DEFAULT_RECEIVABLE)

    def test_blank_dues_keywords_mean_the_default_word_not_everything(self):
        """A whitespace-only or ', ' dues_keywords must not turn into the empty keyword
        (a substring of every text, which would move every invoice). Blank means the default
        word (#4680, ruling r11) in every reader: the default word still matches, other
        text does not."""
        self._set_dues_account(self.DUES_RECEIVABLE)
        cust = self._make_customer()
        for keywords in ("   ", ", "):
            self._set_dues_keywords(keywords)
            other = self._build_invoice(cust.name, item_name="Generic Service", remarks="gift")
            self._insert_doc(other)
            self._tracked.append(("Sales Invoice", other.name))
            self.assertEqual(other.debit_to, self.COMPANY_DEFAULT_RECEIVABLE, repr(keywords))
            dues = self._build_invoice(
                cust.name, item_name="Contributie 2027", item_group="Contributie", remarks="contributie"
            )
            self._insert_doc(dues)
            self._tracked.append(("Sales Invoice", dues.name))
            self.assertEqual(dues.debit_to, self.DUES_RECEIVABLE, repr(keywords))

    def test_return_made_from_dues_invoice_mirrors_dues_receivable(self):
        """Pins today's behaviour for a credit note made with ERPNext's make_return_doc
        from a submitted, flagged dues invoice: the return mirrors the original's
        debit_to and its dues flag, so it stays on the dues receivable."""
        from erpnext.controllers.sales_and_purchase_return import make_return_doc

        self._set_dues_account(self.DUES_RECEIVABLE)
        cust = self._make_customer()
        original = self._build_invoice(cust.name, item_name="Generic Service", is_membership_invoice=1)
        self._insert_doc(original)
        self._tracked.append(("Sales Invoice", original.name))
        original.submit()
        self.assertEqual(original.debit_to, self.DUES_RECEIVABLE)
        credit_note = make_return_doc("Sales Invoice", original.name)
        self._insert_doc(credit_note)
        self._tracked.insert(0, ("Sales Invoice", credit_note.name))
        self.assertEqual(credit_note.is_return, 1)
        self.assertEqual(credit_note.debit_to, self.DUES_RECEIVABLE)
        self.assertEqual(credit_note.is_membership_invoice, 1)

    def test_return_of_dues_invoice_booked_before_account_was_configured_keeps_original_debit_to(self):
        """N1: a flagged dues invoice submitted while the dues account was EMPTY stays on the
        company default. Configuring the account afterwards must not move its credit note:
        ERPNext refuses a return whose debit_to differs from the original's."""
        from erpnext.controllers.sales_and_purchase_return import make_return_doc

        self._set_dues_account(None)
        cust = self._make_customer()
        original = self._build_invoice(cust.name, item_name="Generic Service", is_membership_invoice=1)
        self._insert_doc(original)
        self._tracked.append(("Sales Invoice", original.name))
        original.submit()
        self.assertEqual(original.debit_to, self.COMPANY_DEFAULT_RECEIVABLE)
        self._set_dues_account(self.DUES_RECEIVABLE)
        credit_note = make_return_doc("Sales Invoice", original.name)
        self._insert_doc(credit_note)
        self._tracked.insert(0, ("Sales Invoice", credit_note.name))
        credit_note.submit()
        self.assertEqual(credit_note.docstatus, 1)
        self.assertEqual(credit_note.debit_to, original.debit_to)

    def test_hand_made_return_without_return_against_is_not_moved(self):
        """A return with no return_against keeps the account it was given (the guard keys on
        is_return, not on return_against)."""
        self._set_dues_account(self.DUES_RECEIVABLE)
        cust = self._make_customer()
        doc = self._build_invoice(cust.name, item_name="Generic Service", is_membership_invoice=1)
        doc.is_return = 1
        doc.items[0].qty = -1
        self._insert_doc(doc)
        self._tracked.append(("Sales Invoice", doc.name))
        self.assertEqual(doc.debit_to, self.COMPANY_DEFAULT_RECEIVABLE)

    # ==================================================================
    # Direct early-return guard (debit_to unset) — no DB needed
    # ==================================================================
    def test_handler_returns_early_when_no_debit_to(self):
        """Direct call: when debit_to is falsy the handler returns immediately
        and does not touch the doc. Verified by leaving debit_to None."""
        doc = self._build_invoice("nonexistent", debit_to=None)
        doc.debit_to = None
        set_membership_receivable_account(doc)
        self.assertIsNone(doc.debit_to)

    def test_handler_skips_when_company_not_found(self):
        """Defensive guard: when the invoice's company does not exist the handler
        logs and returns without mutating debit_to. This branch is unreachable via
        a saved invoice (you cannot save one for a missing company), so it is
        exercised by a direct call on a real-attribute draft whose company was
        overwritten to a non-existent value. Settings have a valid dues account,
        so reaching the (failing) company lookup is the only way to bail out.
        """
        self._set_dues_account(self.DUES_RECEIVABLE)
        # frappe.new_doc gives a real Document we set the minimal attrs on; we do
        # NOT save it (the company doesn't exist), we only drive the handler.
        doc = frappe.new_doc("Sales Invoice")
        doc.debit_to = self.DUES_RECEIVABLE
        doc.company = "NONEXISTENT-COMPANY-ZZZ"
        doc.customer = None
        doc.remarks = "membership dues"  # would trigger detection if it got that far
        self.expectErrorLog()
        set_membership_receivable_account(doc)
        # Untouched — bailed out at the company lookup.
        self.assertEqual(doc.debit_to, self.DUES_RECEIVABLE)


class TestSepaDuesInvoiceReceivable4667(CommittingSingletonBackupMixin, EnhancedTestCase):
    """SEPABatchProcessor.create_dues_invoice builds a dues invoice; it must carry the
    app's dues marker so the dues receivable still applies to it (#4667 review R8-F1).

    Drives the real method and reads debit_to back from the saved row. Fixtures are the
    SEPA suite's, borrowed as functions (as test_invoice_price_list_2810 does).
    """

    from verenigingen.tests.backend.components import test_enhanced_sepa_processing as _base_sepa

    _setup_type_template = _base_sepa.TestEnhancedSEPAProcessing._setup_type_template
    _ensure_active_membership = _base_sepa.TestEnhancedSEPAProcessing._ensure_active_membership
    _cancel_auto_schedules = _base_sepa.TestEnhancedSEPAProcessing._cancel_auto_schedules
    _ensure_sepa_payment_terms_template = (
        _base_sepa.TestEnhancedSEPAProcessing._ensure_sepa_payment_terms_template
    )
    create_test_dues_schedule_for_collection = (
        _base_sepa.TestEnhancedSEPAProcessing.create_test_dues_schedule_for_collection
    )

    # create_dues_invoice commits (sepa_batch_processor.py), so the harness rollback cannot
    # undo the setting this test writes: restore it with a COMMITTING backup (the restore
    # runs before the EnhancedTestCase drain, which then deletes the rows the method committed).
    protected_singletons = ["Verenigingen Payments Settings"]

    def setUp(self):
        super().setUp()
        self.test_member = self.create_test_member()
        self.test_membership_type = self.create_test_membership_type(amount=20.0)
        self._setup_type_template(self.test_membership_type)

    def test_sepa_batch_dues_invoice_lands_on_dues_receivable(self):
        from verenigingen.verenigingen_payments.services.sepa_batch_processor import SEPABatchProcessor

        processor = SEPABatchProcessor()
        self.assertTrue(processor.company, "precondition: SEPA config names a company")
        company = processor.company.name
        default = frappe.db.get_value("Company", company, "default_receivable_account")
        dues_account = frappe.db.get_value(
            "Account",
            {
                "company": company,
                "account_type": "Receivable",
                "is_group": 0,
                "name": ["!=", default],
                "account_currency": frappe.db.get_value("Account", default, "account_currency"),
            },
            "name",
        )
        self.assertTrue(dues_account, "precondition: a second receivable account in the SEPA company")
        frappe.db.set_value(
            "Verenigingen Payments Settings",
            "Verenigingen Payments Settings",
            "dues_payments_receivable_account",
            dues_account,
        )
        frappe.clear_document_cache("Verenigingen Payments Settings", "Verenigingen Payments Settings")
        schedule = self.create_test_dues_schedule_for_collection()
        # The borrowed _ensure_active_membership tracks the Membership at priority 0, so the
        # tracked drain deletes the Membership Type (priority 1) first; cancelling the Membership
        # then saves its dues schedule, which cannot validate against a type that is gone, and
        # the Membership leaks ("Could not cancel dues schedule ..."). Re-track it above the type
        # (the drain keeps the highest priority per record), as the factory does for its own.
        self.factory.track_document("Membership", schedule.membership, priority=5)
        invoice = processor.create_dues_invoice(schedule, frappe.utils.today())
        self.assertTrue(invoice, "dues invoice must be created")
        self.track_doc("Sales Invoice", invoice.name)
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "is_membership_invoice"), 1)
        # No `member` assertion on purpose (#4667 review N2): Sales Invoice.member is
        # fetch_from customer.member, re-fetched on every save, so it equals the schedule's
        # member (or None for an unlinked customer) whatever create_dues_invoice assigns.
        # An assertion on it passes with that assignment removed and cannot be made to fail.
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "debit_to"), dues_account)
