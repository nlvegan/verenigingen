"""#3901 (slice: company lookup): one answer to "which company does this app act for".

``resolve_company`` is the one lookup; every caller migrated onto it is run through the
same scenario table (Settings / Global default / user default: set, blank, deleted).
The rows that matter are the ones the copies disagreed on: a blank Settings.company
(three copies returned None or raised ImportError), a deleted company (eight copies
handed the dangling name on), and a user default that must never beat Settings.
"""

import ast
import datetime
import inspect
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.cache_manager import clear_defaults_cache

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.services.test_donation_journal_entry_creator_coverage import (
    COMPANY as JE_COMPANY,
    _DonationJEFixtureMixin,
)
from verenigingen.tests.services.test_donation_refund_journal_entry_creator_coverage import (
    _RefundFixtureMixin,
)
from verenigingen.tests.support.company_sources import (
    GLOBAL_DEFAULTS_CACHE_KEY,
    MISSING_COMPANY,
    REAL_USER_DEFAULT,
    pinned_company_sources,
)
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
        cls.company_a, cls.company_b = "_Test Company", "_Test Company 1"  # the bootstrap's own rows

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
        refuses a site whose Settings.company is blank but whose Global default is set.

        The outcome is asserted, not a message: which Company the pre-flight went on to
        load its accounts from, or that it refused before loading any."""
        from verenigingen.services.billing.bulk_invoice_generation_service import BulkInvoiceGenerationService

        real_get_cached_doc = frappe.get_cached_doc
        for sources, loaded_company in (
            ((None, self.company_b, None), self.company_b),
            ((self.company_a, self.company_b, None), self.company_a),
            ((None, None, None), None),
            ((MISSING_COMPANY, self.company_b, None), None),
        ):
            with self.subTest(sources=sources):
                loaded = []

                def spy(doctype, name=None, *args, **kwargs):
                    if doctype == "Company":
                        loaded.append(name)
                    return real_get_cached_doc(doctype, name, *args, **kwargs)

                with pinned_company_sources(*sources), patch.object(frappe, "get_cached_doc", side_effect=spy):
                    refused_before_loading = False
                    try:
                        BulkInvoiceGenerationService()._validate_accounting_configuration()
                    except frappe.ValidationError:
                        # May also refuse for a missing account on the loaded company; what
                        # matters is whether a company was found and loaded.
                        refused_before_loading = not loaded
                self.assertEqual(loaded[0] if loaded else None, loaded_company)
                self.assertEqual(refused_before_loading, loaded_company is None)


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

    def test_the_two_donation_journal_entry_creators_have_no_company_resolver_of_their_own(self):
        from verenigingen.verenigingen_payments.services.donation_journal_entry_creator import (
            DonationJournalEntryCreator,
        )
        from verenigingen.verenigingen_payments.services.donation_refund_journal_entry_creator import (
            DonationRefundJournalEntryCreator,
        )

        self.assertFalse(hasattr(DonationJournalEntryCreator, "_resolve_company"))
        self.assertFalse(hasattr(DonationRefundJournalEntryCreator, "_resolve_company"))


class _Stop(BaseException):
    """Ends a call once the company it used has been seen (not an Exception: callers that
    swallow ``Exception`` must not swallow this)."""


# --- structural scan: nobody outside settings_utils chains company sources again -----------

KIND_GLOBAL_DEFAULT = "global_default"
KIND_USER_DEFAULT = "user_default"
KIND_GLOBAL_DEFAULTS_DOCTYPE = "global_defaults_doctype"
KIND_SETTINGS_ONLY = "settings_only"


def company_reads(source: str) -> Counter:
    """Count the ways a source file reads a company, by kind (an AST walk, so the spelling
    of the surrounding ``if``/``or`` chain does not matter)."""
    found = Counter()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Tuple):
            names = [e.value for e in node.elts if isinstance(e, ast.Constant)]
            if names == ["Global Defaults", "default_company"]:
                found[KIND_GLOBAL_DEFAULTS_DOCTYPE] += 1
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        consts = [a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
        if name == "get_global_default" and "company" in consts:
            found[KIND_GLOBAL_DEFAULT] += 1
        elif name == "get_user_default" and "Company" in consts:
            found[KIND_USER_DEFAULT] += 1
        elif "Global Defaults" in consts and "default_company" in consts:
            found[KIND_GLOBAL_DEFAULTS_DOCTYPE] += 1
        elif name in ("get_single_value", "get_value") and "Verenigingen Settings" in consts and "company" in consts:
            found[KIND_SETTINGS_ONLY] += 1
    return found


# (file under the app package, kind) -> (how many reads, why it is still there). The counts are
# exact: a new read fails the test, and so does removing one without lowering the entry, so
# this list can only shrink. A migrated module must never appear here, except for the one
# debug-only read named below.
REMAINING_READERS = {
    ("api/anbi_operations.py", KIND_GLOBAL_DEFAULT): (1, "organization_name text in an ANBI letter, not a booking company"),
    ("api/membership_application_review.py", KIND_GLOBAL_DEFAULT): (3, "review-screen company context; not in plan, left for a follow-up"),
    ("api/payment_processing.py", KIND_GLOBAL_DEFAULT): (1, "company echoed in a payment-processing response; not in plan"),
    ("api/periodic_donation_operations.py", KIND_SETTINGS_ONLY): (2, "Settings-only read; not in plan"),
    ("e_boekhouden/utils/consolidated/invoice_line_utils.py", KIND_SETTINGS_ONLY): (1, "e-Boekhouden file, other slice (#4674)"),
    ("e_boekhouden/utils/eboekhouden_ledger_mapping.py", KIND_SETTINGS_ONLY): (1, "e-Boekhouden file, other slice (#4674)"),
    ("services/approval/termination_approval_service.py", KIND_GLOBAL_DEFAULT): (1, "best-effort email context; a refusal would stop a notice"),
    ("services/chapter/chapter_finance_service.py", KIND_GLOBAL_DEFAULTS_DOCTYPE): (1, "get_validated_company: own chain that falls past a missing company; cost-centre slice"),
    ("services/donation/public_donation_service.py", KIND_SETTINGS_ONLY): (1, "Settings-only configured-check on the public donation page"),
    ("services/member/account/user_role_profile_calculator.py", KIND_SETTINGS_ONLY): (1, "Settings-only read; not in plan"),
    ("setup/__init__.py", KIND_GLOBAL_DEFAULT): (1, "install-time helper that checks the company exists and else takes the first one"),
    ("templates/pages/chapter_dashboard.py", KIND_SETTINGS_ONLY): (2, "Settings-only reads on the portal page; not in plan"),
    ("utils/email_utils.py", KIND_GLOBAL_DEFAULT): (3, "email template context (best effort)"),
    ("utils/member_performance_optimizer.py", KIND_GLOBAL_DEFAULT): (1, "display fallback 'Our Organization'"),
    ("verenigingen/doctype/donation/donation.py", KIND_GLOBAL_DEFAULT): (2, "organization_name text on receipts"),
    ("verenigingen/doctype/membership/scheduler.py", KIND_GLOBAL_DEFAULT): (1, "scheduler context read; not in plan"),
    ("verenigingen/doctype/periodic_donation_agreement/periodic_donation_agreement.py", KIND_GLOBAL_DEFAULT): (3, "organization_name text on agreement documents"),
    ("verenigingen_payments/api/sepa_batch_ui.py", KIND_SETTINGS_ONLY): (1, "Settings-only configured-check for the batch UI"),
    ("verenigingen_payments/clients/bulk_transaction_importer.py", KIND_USER_DEFAULT): (1, "debug line that logs the user default; reads nothing back"),
    ("verenigingen_payments/mollie/api/payment_webhook.py", KIND_GLOBAL_DEFAULT): (1, "dead read in _create_customer_for_donor (Customer has no company field); open PR #4761 edits it"),
    ("verenigingen_payments/utils/sepa_config_manager.py", KIND_GLOBAL_DEFAULT): (1, "display company name fallback"),
}


class TestNoPrivateCompanyChain(EnhancedTestCase):
    """Blind spot: this sees calls only. Attribute reads such as ``settings.company`` on a
    loaded Verenigingen Settings document are NOT seen, so those readers are neither pinned
    nor listed in REMAINING_READERS."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.found = Counter()
        package = Path(settings_utils.__file__).resolve().parent.parent
        for path in sorted(package.rglob("*.py")):
            rel = path.relative_to(package).as_posix()
            if rel.startswith("tests/") or "/tests/" in rel or path.name.startswith("test_"):
                continue
            if rel == "utils/settings_utils.py":
                continue
            for kind, count in company_reads(path.read_text()).items():
                cls.found[(rel, kind)] += count

    def test_the_scanner_sees_every_spelling_of_a_private_chain(self):
        """Control: each spelling a chain has been written in is found, and the lookup is not."""
        spellings = {
            KIND_USER_DEFAULT: 'if not company:\n    company = frappe.defaults.get_user_default("Company")\n',
            KIND_GLOBAL_DEFAULT: 'company = settings.company or frappe.defaults.get_global_default("company")\n',
            KIND_SETTINGS_ONLY: 'company = frappe.db.get_single_value("Verenigingen Settings", "company")\n',
            KIND_GLOBAL_DEFAULTS_DOCTYPE: 'c = frappe.db.get_single_value("Global Defaults", "default_company")\n',
        }
        for kind, source in spellings.items():
            with self.subTest(kind=kind):
                self.assertEqual(company_reads(source), Counter({kind: 1}))
        tuple_form = 'for doctype, field in (("Global Defaults", "default_company"),):\n    pass\n'
        self.assertEqual(company_reads(tuple_form), Counter({KIND_GLOBAL_DEFAULTS_DOCTYPE: 1}))
        self.assertEqual(
            company_reads('company = resolve_company()\nx = frappe.defaults.get_global_default("country")\n'),
            Counter(),
        )

    def test_only_the_listed_readers_remain_and_the_list_can_only_shrink(self):
        allowed = {key: count for key, (count, _reason) in REMAINING_READERS.items()}
        grown = {k: (v, allowed.get(k, 0)) for k, v in self.found.items() if v > allowed.get(k, 0)}
        stale = {k: (allowed[k], self.found.get(k, 0)) for k in allowed if self.found.get(k, 0) < allowed[k]}
        self.assertEqual(grown, {}, "a company chain is back: use settings_utils.resolve_company")
        self.assertEqual(stale, {}, "a listed reader is gone or reduced: lower its REMAINING_READERS entry")

    def test_every_remaining_reader_states_its_reason(self):
        for key, (_count, reason) in REMAINING_READERS.items():
            with self.subTest(site=key):
                self.assertGreater(len(reason.strip()), 10)


# --- the order, observed in each money caller --------------------------------------------


def _used_by_importer(expected):
    from verenigingen.verenigingen_payments.clients.bulk_transaction_importer import BulkTransactionImporter

    return BulkTransactionImporter._resolve_import_target(None, None)[0]


def _used_by_unified_creator(expected):
    from verenigingen.verenigingen_payments.mollie.utils import unified_payment_entry_creator

    return unified_payment_entry_creator._accounts_from_current_settings()[0]


def _used_by_settlement_processor(expected):
    """Real configuration, provisioned in ``expected``: the processor only reports "valid" when
    the company it resolved is the one the Mollie accounts belong to (the coherence check)."""
    from verenigingen.tests.fixtures.mollie_account_fixtures import provisioned_mollie_settings
    from verenigingen.verenigingen_payments.services.settlement_bank_transaction_processor import (
        SettlementBankTransactionProcessor,
    )

    processor = SettlementBankTransactionProcessor.__new__(SettlementBankTransactionProcessor)
    with provisioned_mollie_settings(company=expected, commits=False):
        result = processor._validate_configuration()
    return result.get("company") if result.get("status") == "valid" else None


def _used_by_dues_processor(expected):
    from verenigingen.verenigingen_payments.mollie.services.dues_payment_processor import DuesPaymentProcessor

    processor = DuesPaymentProcessor.__new__(DuesPaymentProcessor)
    seen = []

    def fiscal_year(payment_date, company, context):
        seen.append(company)
        raise _Stop()

    payment = SimpleNamespace(
        id="tr_3901dues",
        amount=SimpleNamespace(value="10.00", currency="EUR"),
        paid_at="2026-01-02T10:00:00+00:00",
        status="paid",
        method="ideal",
        description="dues",
        metadata={},
    )
    with patch.object(
        DuesPaymentProcessor, "_get_member_with_customer", return_value=(SimpleNamespace(name="m"), "c")
    ), patch.object(DuesPaymentProcessor, "_ensure_fiscal_year", side_effect=fiscal_year):
        try:
            processor._create_payment_entry_for_dues("m", payment)
        except _Stop:
            pass
    return seen[0] if seen else None


def _used_by_orchestrator_orphan_invoice(expected):
    from verenigingen.verenigingen_payments.services.mollie_payment_orchestrator import (
        MolliePaymentOrchestrator,
    )

    orchestrator = MolliePaymentOrchestrator.__new__(MolliePaymentOrchestrator)
    seen = []

    def fiscal_year(payment_date, company):
        seen.append(company)
        raise _Stop()

    with patch(
        "verenigingen.e_boekhouden.utils.invoice_helpers.ensure_fiscal_year_exists", side_effect=fiscal_year
    ):
        try:
            orchestrator._create_orphan_invoice("tr_3901orphan", "customer", 10.0, datetime.date(2026, 1, 2))
        except _Stop:
            pass
    return seen[0] if seen else None


def _used_by_mt940_bulk_import(expected):
    """Runs the whole call and reads the company off the MT940 Import it really inserted. A real
    Bank Account (of ``expected``) is passed so the call needs no further lookup."""
    from verenigingen.tests.fixtures.mollie_account_fixtures import ensure_mollie_gl_accounts
    from verenigingen.verenigingen.doctype.mt940_import.mt940_import import create_mollie_bulk_import

    bank_account = ensure_mollie_gl_accounts(expected)["bank_account_doc"]
    result = create_mollie_bulk_import("2026-01-01", "2026-01-02", bank_account=bank_account)
    return frappe.db.get_value("MT940 Import", result["import_doc_name"], "company")


MONEY_CALLERS = {
    "bulk transaction importer": _used_by_importer,
    "unified payment entry creator": _used_by_unified_creator,
    "settlement bank transaction processor": _used_by_settlement_processor,
    "dues payment processor": _used_by_dues_processor,
    "orchestrator orphan invoice": _used_by_orchestrator_orphan_invoice,
    "MT940 / Mollie bulk import": _used_by_mt940_bulk_import,
}


class TestMoneyCallersTakeSettingsFirst3901(EnhancedTestCase):
    """Each caller is run for real up to the point where it uses its company, and the
    company it used is read from the call (a spy at the next boundary, or its return)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company_a, cls.company_b = "_Test Company", "_Test Company 1"  # the bootstrap's own rows

    def test_settings_company_is_used_over_a_different_global_default(self):
        for name, used in MONEY_CALLERS.items():
            with self.subTest(caller=name):
                with pinned_company_sources(self.company_a, self.company_b, None):
                    self.assertEqual(used(self.company_a), self.company_a)

    def test_blank_settings_falls_back_to_the_global_default(self):
        for name, used in MONEY_CALLERS.items():
            with self.subTest(caller=name):
                with pinned_company_sources(None, self.company_b, None):
                    self.assertEqual(used(self.company_b), self.company_b)

    def test_the_user_default_is_not_taken_before_settings(self):
        """The importer and the MT940 import used to read the user default first."""
        for name in ("bulk transaction importer", "MT940 / Mollie bulk import"):
            with self.subTest(caller=name):
                with pinned_company_sources(self.company_a, None, self.company_b):
                    self.assertEqual(MONEY_CALLERS[name](self.company_a), self.company_a)


class TestPinnedGlobalDefaultIgnoresTheSharedCache5044(EnhancedTestCase):
    """A pin is an uncommitted row; the defaults cache is one Redis key per site, shared with every
    other process of the bench. A background worker running a job of this site (a donation webhook
    enqueues one) reads the COMMITTED default and stores it under that key, and the test then read
    the worker's value instead of its own pin (#5044, measured on a bench with live workers).
    The other process is played here by writing the cache key directly, as the worker does."""

    company_a, company_b = "_Test Company", "_Test Company 1"  # the bootstrap's own rows

    def setUp(self):
        super().setUp()
        self.addCleanup(clear_defaults_cache, "__default")

    def _another_process_caches_5044(self, company):
        frappe.client_cache.set_value(GLOBAL_DEFAULTS_CACHE_KEY, frappe._dict(company=company))
        # Control: the stale value really is what the shared cache now serves; without it the
        # assertions below would pass with nothing to ignore.
        self.assertEqual(
            frappe.cache.get_value(GLOBAL_DEFAULTS_CACHE_KEY, use_local_cache=False).get("company"), company
        )

    def test_a_pinned_global_default_wins_over_a_value_another_process_cached(self):
        with pinned_company_sources(None, self.company_b, None):
            self._another_process_caches_5044(self.company_a)
            self.assertEqual(resolve_company(), self.company_b)

    def test_a_blanked_global_default_stays_blank_when_another_process_caches_one(self):
        with pinned_company_sources(None, None, None):
            self._another_process_caches_5044(self.company_a)
            self.assertIsNone(resolve_company(required=False))

    def test_control_outside_a_pin_the_cache_is_read_as_usual(self):
        """The pin's cache bypass must end with the pin: afterwards the framework's own read
        serves the cached value again (this is also what proves the played process is heard)."""
        with pinned_company_sources(None, self.company_b, None):
            pass
        self._another_process_caches_5044(self.company_b)
        self.assertEqual(frappe.defaults.get_global_default("company"), self.company_b)


class TestUserDefaultThroughUserPermission3901(EnhancedTestCase):
    """The user-default leg through a real User Permission row (``is_default=1``), not the
    ``get_user_default`` seam the table uses for its other rows."""

    def setUp(self):
        super().setUp()
        self.company_a, self.company_b = "_Test Company", "_Test Company 1"  # the bootstrap's own rows
        self.email = "company3901@example.com"
        if not frappe.db.exists("User", self.email):
            frappe.get_doc(
                {"doctype": "User", "email": self.email, "first_name": "Company3901", "send_welcome_email": 0}
            ).insert(ignore_permissions=True)
        frappe.get_doc(
            {
                "doctype": "User Permission",
                "user": self.email,
                "allow": "Company",
                "for_value": self.company_b,
                "is_default": 1,
            }
        ).insert(ignore_permissions=True)
        frappe.clear_cache(user=self.email)

    def _resolve_as_test_user(self):
        frappe.set_user(self.email)
        try:
            return resolve_company()
        finally:
            frappe.set_user("Administrator")

    def test_the_real_default_is_the_last_resort(self):
        with pinned_company_sources(None, None, REAL_USER_DEFAULT):
            self.assertEqual(self._resolve_as_test_user(), self.company_b)

    def test_settings_still_comes_first(self):
        # Not asserted for the Global default leg: measured here, frappe's
        # get_global_default("company") merges the SESSION user's own defaults over the
        # global ones, so for a desk user holding a default Company permission that leg
        # already returns their company. Webhooks and jobs run without one.
        with pinned_company_sources(self.company_a, None, REAL_USER_DEFAULT):
            self.assertEqual(self._resolve_as_test_user(), self.company_a)


class TestDanglingSettingsCompanyIsReportedNotRaised3901(EnhancedTestCase):
    """``required=False`` still refuses a company that does not exist, so the caller that owns
    a "report, never raise" contract has to carry it: ``validate_all_mollie_accounts(
    raise_on_error=False)`` is built by PaymentReconciliationManager(), which the scheduled
    reconcile_bank_transactions and process_sepa_return_file both construct."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company_a = "_Test Company"

    def test_validate_all_mollie_accounts_reports_the_missing_company(self):
        from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config

        with pinned_company_sources(MISSING_COMPANY, self.company_a, None):
            result = get_mollie_config().validate_all_mollie_accounts(raise_on_error=False)
        self.assertFalse(result["valid"])
        self.assertTrue(any(MISSING_COMPANY in error for error in result["errors"]), result["errors"])

    def test_the_strict_form_still_raises_for_it(self):
        from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config

        with pinned_company_sources(MISSING_COMPANY, self.company_a, None):
            with self.assertRaises(frappe.ValidationError):
                get_mollie_config().validate_all_mollie_accounts(raise_on_error=True)

    def test_the_reconciliation_manager_still_builds_and_logs_the_problem(self):
        from verenigingen.verenigingen_payments.utils.bank_transaction_reconciliation import (
            PaymentReconciliationManager,
        )

        self.expectErrorLog("Mollie Account Configuration")
        started = frappe.utils.now_datetime()
        with pinned_company_sources(MISSING_COMPANY, self.company_a, None):
            manager = PaymentReconciliationManager()
        self.assertIsNotNone(manager)
        rows = frappe.get_all(
            "Error Log", filters={"creation": [">=", started]}, fields=["method", "error"]
        )
        self.assertTrue(
            any(MISSING_COMPANY in f"{row.method or ''}{row.error or ''}" for row in rows),
            "the dangling company was not logged",
        )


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
