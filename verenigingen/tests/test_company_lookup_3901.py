"""#3901 (slice: company lookup): one answer to "which company does this app act for".

``resolve_company`` is the one lookup; every caller migrated onto it is run through the
same scenario table (Settings / Global default / user default: set, blank, deleted).
The rows that matter are the ones the copies disagreed on: a blank Settings.company
(three copies returned None or raised ImportError), a deleted company (eight copies
handed the dangling name on), and a user default that must never beat Settings.
"""

import inspect
import re
from pathlib import Path
from types import SimpleNamespace

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.services.test_donation_journal_entry_creator_coverage import (
    COMPANY as JE_COMPANY,
)
from verenigingen.tests.services.test_donation_journal_entry_creator_coverage import (
    _DonationJEFixtureMixin,
)
from verenigingen.tests.services.test_donation_refund_journal_entry_creator_coverage import (
    _RefundFixtureMixin,
)
from verenigingen.tests.support.company_sources import MISSING_COMPANY, pinned_company_sources
from verenigingen.utils import settings_utils
from verenigingen.utils.settings_utils import resolve_company
from verenigingen.verenigingen_payments.services.journal_entry_booking_support import (
    resolve_donation_company,
)

REFUSED = "refused"


def _call_resolve():
    return resolve_company()


def _call_resolve_optional():
    return resolve_company(required=False)


def _call_mollie():
    from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config

    return get_mollie_config().get_default_company()


def _call_ponto():
    from verenigingen.verenigingen_payments.ponto.services.configuration_service import (
        PontoConfigurationService,
    )

    return PontoConfigurationService.get_default_company()


def _call_donation_helper():
    from verenigingen.verenigingen.doctype.donation.donation import get_company_for_donations

    return get_company_for_donations()


def _call_donation_je_helper():
    return resolve_donation_company(SimpleNamespace(company=None))


# Every one of these must refuse an unusable company with frappe.ValidationError.
RAISING_CALLERS = {
    "resolve_company": _call_resolve,
    "mollie.get_default_company": _call_mollie,
    "ponto.get_default_company": _call_ponto,
    "donation.get_company_for_donations": _call_donation_helper,
    "donation journal entry helper": _call_donation_je_helper,
}


class TestCompanyLookupScenarioTable(EnhancedTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company_a, cls.company_b = frappe.get_all("Company", pluck="name", order_by="name", limit=2)

    def _scenarios(self):
        a, b, gone = self.company_a, self.company_b, MISSING_COMPANY
        # name: (settings, global default, user default) -> expected company, or REFUSED
        return {
            "all agree": ((a, a, a), a),
            "settings beats a different global default": ((a, b, None), a),
            "settings beats the user default": ((a, None, b), a),
            "blank settings falls through to the global default": ((None, b, None), b),
            "global default beats the user default": ((None, a, b), a),
            "only the user default is set": ((None, None, b), b),
            "nothing set": ((None, None, None), REFUSED),
            "settings company deleted (global default is fine)": ((gone, a, None), REFUSED),
            "global default company deleted": ((None, gone, None), REFUSED),
            "user default company deleted": ((None, None, gone), REFUSED),
        }

    def _company_or_refusal(self, caller):
        try:
            return caller()
        except frappe.ValidationError:
            return REFUSED

    def test_every_raising_caller_agrees_with_the_table(self):
        for scenario, (sources, expected) in self._scenarios().items():
            for caller_name, caller in RAISING_CALLERS.items():
                with self.subTest(scenario=scenario, caller=caller_name):
                    with pinned_company_sources(*sources):
                        self.assertEqual(self._company_or_refusal(caller), expected)

    def test_the_optional_form_returns_none_only_when_nothing_is_set(self):
        for scenario, (sources, expected) in self._scenarios().items():
            with self.subTest(scenario=scenario):
                with pinned_company_sources(*sources):
                    got = self._company_or_refusal(_call_resolve_optional)
                if scenario == "nothing set":
                    self.assertIsNone(got)
                else:
                    self.assertEqual(got, expected)

    def test_a_refusal_names_the_deleted_company(self):
        with pinned_company_sources(MISSING_COMPANY, self.company_a, None):
            with self.assertRaises(frappe.ValidationError) as ctx:
                resolve_company()
        self.assertIn(MISSING_COMPANY, str(ctx.exception))

    def test_bulk_invoice_preflight_falls_back_when_settings_company_is_blank(self):
        """Ruling: the bulk run resolves the company like the rest of billing; it no longer
        refuses a site whose Settings.company is blank but whose Global default is set."""
        from verenigingen.services.billing.bulk_invoice_generation_service import BulkInvoiceGenerationService

        for sources, refused in (
            ((None, self.company_b, None), False),
            ((None, None, None), True),
            ((MISSING_COMPANY, self.company_b, None), True),
        ):
            with self.subTest(sources=sources):
                with pinned_company_sources(*sources):
                    try:
                        BulkInvoiceGenerationService()._validate_accounting_configuration()
                        company_refusal = False
                    except frappe.ValidationError as exc:
                        company_refusal = "No company configured" in str(exc) or (
                            "Company '" in str(exc) and "does not exist" in str(exc)
                        )
                self.assertEqual(company_refusal, refused)


class TestEveryCallerUsesTheOneLookup(EnhancedTestCase):
    """The behaviour table cannot reach every caller (a report, an importer, a payment
    processor). This pins the wiring instead: each migrated module holds the one function."""

    MIGRATED = (
        "verenigingen.verenigingen_payments.services.mollie_configuration_service",
        "verenigingen.verenigingen_payments.ponto.services.configuration_service",
        "verenigingen.verenigingen_payments.services.journal_entry_booking_support",
        "verenigingen.verenigingen_payments.services.mollie_payment_orchestrator",
        "verenigingen.verenigingen_payments.services.settlement_bank_transaction_processor",
        "verenigingen.verenigingen_payments.mollie.utils.unified_payment_entry_creator",
        "verenigingen.verenigingen_payments.mollie.services.dues_payment_processor",
        "verenigingen.verenigingen_payments.clients.bulk_transaction_importer",
        "verenigingen.verenigingen.doctype.donation.donation",
        "verenigingen.verenigingen.doctype.member.member_utils",
        "verenigingen.verenigingen.doctype.mt940_import.mt940_import",
        "verenigingen.verenigingen.doctype.chapter.chapter",
        "verenigingen.verenigingen.doctype.membership_type.membership_type",
        "verenigingen.verenigingen.report.anbi_expense_report.anbi_expense_report",
        "verenigingen.services.volunteer.volunteer_expense_setup",
        "verenigingen.services.chapter.department_sync_service",
    )

    def test_each_migrated_module_binds_the_one_function(self):
        import importlib

        for module_name in self.MIGRATED:
            with self.subTest(module=module_name):
                module = importlib.import_module(module_name)
                self.assertIs(module.resolve_company, settings_utils.resolve_company)

    def test_no_migrated_module_still_carries_its_own_chain(self):
        own_chain = re.compile(
            r"\bor\s+frappe\.defaults\.get_global_default|[\"']Global Defaults[\"']\s*,\s*[\"']default_company[\"']"
        )
        import importlib

        for module_name in self.MIGRATED:
            with self.subTest(module=module_name):
                source = Path(inspect.getsourcefile(importlib.import_module(module_name))).read_text()
                if module_name.endswith("journal_entry_booking_support"):
                    continue
                self.assertIsNone(own_chain.search(source), "a private company chain is back")

    def test_the_two_donation_journal_entry_creators_have_no_company_resolver_of_their_own(self):
        from verenigingen.verenigingen_payments.services.donation_journal_entry_creator import (
            DonationJournalEntryCreator,
        )
        from verenigingen.verenigingen_payments.services.donation_refund_journal_entry_creator import (
            DonationRefundJournalEntryCreator,
        )

        self.assertFalse(hasattr(DonationJournalEntryCreator, "_resolve_company"))
        self.assertFalse(hasattr(DonationRefundJournalEntryCreator, "_resolve_company"))


class TestDonationJournalEntryCompany3901(_DonationJEFixtureMixin, EnhancedTestCase):
    """Real flow through the forward Journal Entry creator (accounts injected, company not)."""

    def setUp(self):
        super().setUp()
        self.ensure_mode_of_payment("Mollie", "Bank")
        self.clearing_account = self._ensure_clearing_account()
        self.income_account = self._ensure_income_account()
        self.bank_account = self._ensure_bank_account(self.clearing_account)
        self.creator = self._build_creator()

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    def _donation_without_company(self, amount):
        payment_id = f"tr_{frappe.generate_hash(length=12)}"
        donation = self._make_donation(self._make_donor(), amount, payment_id=payment_id)
        donation.company = None
        return payment_id, donation

    def _book(self, payment_id, donation, amount):
        return self.creator.create_from_mollie_payment(
            {
                "id": payment_id,
                "amount": {"value": f"{amount:.2f}", "currency": "EUR"},
                "paid_at": "2025-01-15T10:00:00+00:00",
            },
            donation,
        )

    def test_blank_settings_company_books_to_the_global_default(self):
        """Red on develop: the creator read Settings only, returned None, and the donation
        stayed unbooked although the Global default named the company."""
        payment_id, donation = self._donation_without_company(31.0)
        with pinned_company_sources(None, JE_COMPANY, None):
            je_name = self._book(payment_id, donation, 31.0)
        self.assertTrue(je_name)
        self.assertEqual(frappe.db.get_value("Journal Entry", je_name, "company"), JE_COMPANY)

    def test_no_company_anywhere_raises_and_books_nothing(self):
        payment_id, donation = self._donation_without_company(32.0)
        with pinned_company_sources(None, None, None):
            with self.assertRaises(frappe.ValidationError):
                self._book(payment_id, donation, 32.0)
        self.assertFalse(frappe.db.exists("Journal Entry", {"cheque_no": payment_id}))

    def test_a_deleted_settings_company_raises_and_books_nothing(self):
        payment_id, donation = self._donation_without_company(33.0)
        with pinned_company_sources(MISSING_COMPANY, JE_COMPANY, None):
            with self.assertRaises(frappe.ValidationError):
                self._book(payment_id, donation, 33.0)
        self.assertFalse(frappe.db.exists("Journal Entry", {"cheque_no": payment_id}))

    def test_the_donations_own_company_wins_over_every_default(self):
        payment_id = f"tr_{frappe.generate_hash(length=12)}"
        donation = self._make_donation(self._make_donor(), 34.0, payment_id=payment_id)
        with pinned_company_sources(None, None, None):
            je_name = self._book(payment_id, donation, 34.0)
        self.assertEqual(frappe.db.get_value("Journal Entry", je_name, "company"), JE_COMPANY)


class TestDonationRefundJournalEntryCompany3901(_RefundFixtureMixin, EnhancedTestCase):
    """The refund creator, when no forward Journal Entry exists to mirror."""

    def setUp(self):
        super().setUp()
        self.ensure_mode_of_payment("Mollie", "Bank")
        self.clearing_account = self._ensure_clearing_account()
        self.income_account = self._ensure_income_account()
        self.bank_account = self._ensure_bank_account(self.clearing_account)
        self.creator = self._build_creator()

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    def _refund(self, donation, refund_id):
        return self.creator.create_refund_journal_entry(
            refund_id=refund_id,
            refund_amount=35.0,
            refund_date="2025-05-12T08:00:00+00:00",
            donation_doc=donation,
            original_payment_id=f"tr_{frappe.generate_hash(length=10)}",
        )

    def _donation_without_company(self):
        donation = self._make_donation(self._make_donor(), 35.0)
        donation.company = None
        return donation

    def test_blank_settings_company_books_to_the_global_default(self):
        donation = self._donation_without_company()
        with pinned_company_sources(None, JE_COMPANY, None):
            je_name = self._refund(donation, f"re_{frappe.generate_hash(length=10)}")
        self.assertTrue(je_name)
        self.assertEqual(frappe.db.get_value("Journal Entry", je_name, "company"), JE_COMPANY)

    def test_no_company_anywhere_raises_and_books_nothing(self):
        donation = self._donation_without_company()
        refund_id = f"re_{frappe.generate_hash(length=10)}"
        with pinned_company_sources(None, None, None):
            with self.assertRaises(frappe.ValidationError):
                self._refund(donation, refund_id)
        self.assertFalse(frappe.db.exists("Journal Entry", {"cheque_no": ["like", f"%{refund_id}"]}))
