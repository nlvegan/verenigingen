"""
Unit tests for MollieConfigurationService

Tests the cached configuration service that replaced direct frappe.get_single() calls.
"""

import unittest

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.tests.fixtures.mollie_account_fixtures import (
    ensure_mollie_gl_accounts,
    provisioned_mollie_settings,
)
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.verenigingen_payments.services.mollie_configuration_service import (
    MollieConfigurationService,
    get_mollie_config,
)


class TestMollieConfigurationService(FrappeTestCase):
    """Test MollieConfigurationService functionality"""

    def setUp(self):
        """Set up test fixtures"""
        # Clear cache before each test
        MollieConfigurationService.clear_cache()

    def tearDown(self):
        """Clean up after tests"""
        MollieConfigurationService.clear_cache()

    def test_get_mollie_config_returns_service(self):
        """Test that get_mollie_config() returns the service class"""
        config = get_mollie_config()
        self.assertEqual(config, MollieConfigurationService)

    def test_get_settings_returns_dict(self):
        """Test that get_settings() returns a dictionary"""
        config = get_mollie_config()
        settings = config.get_settings()

        self.assertIsInstance(settings, dict)
        # Should have the expected fields
        self.assertIn("test_mode", settings)
        self.assertIn("enable_backend_api", settings)
        self.assertIn("enable_subscriptions", settings)

    def test_get_settings_returns_copy(self):
        """Test that get_settings() returns a copy, not the cached dict"""
        config = get_mollie_config()

        settings1 = config.get_settings()
        settings2 = config.get_settings()

        # Should be equal but not the same object
        self.assertEqual(settings1, settings2)
        self.assertIsNot(settings1, settings2)

    def test_settings_are_cached(self):
        """Test that settings are cached between calls"""
        config = get_mollie_config()

        # First call loads from DB
        settings1 = config.get_settings()

        # Second call should use cache (same values)
        settings2 = config.get_settings()

        self.assertEqual(settings1, settings2)

    def test_clear_cache_works(self):
        """Test that clear_cache() actually clears the cache"""
        config = get_mollie_config()

        # Load settings into cache
        config.get_settings()

        # Clear cache
        config.clear_cache()

        # Next call should reload from DB (we can't easily test this,
        # but at least verify it doesn't error)
        settings = config.get_settings()
        self.assertIsInstance(settings, dict)

    def test_is_test_mode_returns_bool(self):
        """Test is_test_mode() returns boolean"""
        config = get_mollie_config()
        result = config.is_test_mode()

        self.assertIsInstance(result, bool)

    def test_is_backend_api_enabled_returns_bool(self):
        """Test is_backend_api_enabled() returns boolean"""
        config = get_mollie_config()
        result = config.is_backend_api_enabled()

        self.assertIsInstance(result, bool)

    def test_is_subscriptions_enabled_returns_bool(self):
        """Test is_subscriptions_enabled() returns boolean"""
        config = get_mollie_config()
        result = config.is_subscriptions_enabled()

        self.assertIsInstance(result, bool)

    def test_get_dues_payment_creation_mode_returns_valid_value(self):
        """Test get_dues_payment_creation_mode() returns valid mode"""
        config = get_mollie_config()
        result = config.get_dues_payment_creation_mode()

        self.assertIsInstance(result, str)
        self.assertIn(result, ["Bank Transaction", "Payment Entry"])

    def test_get_fees_account_optional_returns_string_or_none(self):
        """Test get_fees_account_optional() returns string or None"""
        config = get_mollie_config()
        result = config.get_fees_account_optional()

        # Should be either a string or None
        self.assertTrue(result is None or isinstance(result, str))

    def test_validate_configuration_returns_dict(self):
        """Test validate_configuration() returns expected structure"""
        config = get_mollie_config()
        result = config.validate_configuration()

        self.assertIsInstance(result, dict)
        self.assertIn("valid", result)
        self.assertIn("missing_fields", result)
        self.assertIn("warnings", result)

        self.assertIsInstance(result["valid"], bool)
        self.assertIsInstance(result["missing_fields"], list)
        self.assertIsInstance(result["warnings"], list)

    def test_get_clearing_account_with_configuration(self):
        """get_clearing_account() returns the configured account, and refuses when there is none.

        Both halves are set up here. The test used to branch on what the site's Mollie Settings
        happened to hold, so on any one site only one half ever ran (#5015).
        """
        with provisioned_mollie_settings(commits=False) as accounts:
            self.assertEqual(get_mollie_config().get_clearing_account(), accounts["clearing_account"])

        with provisioned_mollie_settings(commits=False, mollie_clearing_account=""):
            with self.assertRaises(frappe.ValidationError) as context:
                get_mollie_config().get_clearing_account()
        self.assertIn("Clearing Account not configured", str(context.exception))

    def test_get_bank_account_gl_with_configuration(self):
        """get_bank_account_gl() returns the configured account, and refuses when there is none."""
        with provisioned_mollie_settings(commits=False) as accounts:
            self.assertEqual(get_mollie_config().get_bank_account_gl(), accounts["bank_account"])
            # Not the clearing account: the fixture provisions two different accounts, so a getter
            # that reads the wrong field is visible here.
            self.assertNotEqual(accounts["bank_account"], accounts["clearing_account"])

        with provisioned_mollie_settings(commits=False, mollie_bank_account=""):
            with self.assertRaises(frappe.ValidationError) as context:
                get_mollie_config().get_bank_account_gl()
        self.assertIn("Bank Account not configured", str(context.exception))

    def test_get_fees_account_raises_when_not_configured(self):
        """get_fees_account() refuses when no fees account is configured, and only then."""
        with provisioned_mollie_settings(commits=False, payment_processing_fees_account=""):
            with self.assertRaises(frappe.ValidationError) as context:
                get_mollie_config().get_fees_account()
        self.assertIn("Fees Account not configured", str(context.exception))

        # The control: without it, "raises when unset" and "always raises" look the same.
        with provisioned_mollie_settings(commits=False) as accounts:
            self.assertEqual(get_mollie_config().get_fees_account(), accounts["fees_account"])

    # ===== GL Account Validation Tests (Phase 3.2) =====

    def _own_bank_account_5015(self):
        """A leaf Bank account of this test's own, next to the fixture's clearing account.

        Removed again when the test ends. The tests below used to look for "a disabled account" or
        "a group account" on the site and assert nothing when there was none (#5015).
        """
        accounts = ensure_mollie_gl_accounts()
        doc = frappe.new_doc("Account")
        doc.account_name = f"Own bank account 5015 {frappe.generate_hash(length=8)}"
        doc.company = accounts["company"]
        doc.parent_account = frappe.db.get_value("Account", accounts["clearing_account"], "parent_account")
        doc.account_type = "Bank"
        doc.insert()
        self.addCleanup(frappe.delete_doc, "Account", doc.name, force=True)
        return doc

    def _own_bare_company_5015(self, is_group=0):
        """A Company row of this test's own, removed again when the test ends.

        A SHORTCUT, said out loud: the row is written with `db_insert`, so it has no chart of
        accounts and went through no Company hook. The rules under test only read the row (does
        it exist, its name, abbr and is_group), which is all it has to carry.
        """
        suffix = frappe.generate_hash(length=8)
        doc = frappe.new_doc("Company")
        doc.update(
            {
                "company_name": f"Own bare company 5015 {suffix}",
                "abbr": f"OBC{suffix}",
                "default_currency": "EUR",
                "is_group": is_group,
            }
        )
        doc.name = doc.company_name
        doc.db_insert()
        self.addCleanup(frappe.db.delete, "Company", {"name": doc.name})
        return doc.name

    def test_validate_gl_account_with_valid_account(self):
        """validate_gl_account() reports what the Account row holds."""
        accounts = ensure_mollie_gl_accounts()

        result = get_mollie_config().validate_gl_account(accounts["clearing_account"])

        self.assertEqual(
            result,
            {
                "valid": True,
                "account_name": accounts["clearing_account"],
                "account_type": "Bank",
                "company": accounts["company"],
                "is_group": False,
                "frozen": False,
            },
        )

    def test_validate_gl_account_with_nonexistent_account(self):
        """Test validate_gl_account() with non-existent account"""
        config = get_mollie_config()

        with self.assertRaises(frappe.ValidationError) as context:
            config.validate_gl_account("NonExistent GL Account 99999")

        # Verify error message mentions the account
        self.assertIn("does not exist", str(context.exception))

    def test_validate_gl_account_type_and_company_mismatch(self):
        """validate_gl_account() refuses an account of another type, and one of another company.

        `test_validate_gl_account_all_parameters` is the control: the same account with its real
        type and company is accepted.
        """
        accounts = ensure_mollie_gl_accounts()
        clearing = accounts["clearing_account"]
        config = get_mollie_config()

        with self.assertRaises(frappe.ValidationError) as context:
            config.validate_gl_account(clearing, account_type="Expense Account")
        self.assertIn("is type 'Bank' but 'Expense Account' was expected", str(context.exception))

        # A company that EXISTS: a rule that only asked whether the company is real would accept it.
        other_company = self._own_bare_company_5015()
        with self.assertRaises(frappe.ValidationError) as context:
            config.validate_gl_account(clearing, company=other_company)
        self.assertIn(
            f"belongs to company '{accounts['company']}' but '{other_company}' was expected",
            str(context.exception),
        )

    def test_validate_gl_account_requires_account_name(self):
        """Test validate_gl_account() requires account_name parameter"""
        config = get_mollie_config()

        # Should raise ValidationError for empty account name
        with self.assertRaises(frappe.ValidationError) as context:
            config.validate_gl_account("")

        error_msg = str(context.exception)
        self.assertIn("required", error_msg.lower())

    def test_get_all_mollie_accounts_returns_dict(self):
        """Test get_all_mollie_accounts() returns dict with all accounts"""
        config = get_mollie_config()

        # Get accounts without validation (faster for testing)
        accounts = config.get_all_mollie_accounts(validate=False)

        # Verify structure
        self.assertIsInstance(accounts, dict)
        self.assertIn("clearing_account", accounts)
        self.assertIn("bank_account", accounts)
        self.assertIn("fees_account", accounts)

        # Verify values are strings or None
        for account_name in accounts.values():
            if account_name is not None:
                self.assertIsInstance(account_name, str)

    def test_get_all_mollie_accounts_validation_parameter(self):
        """Test get_all_mollie_accounts() validate parameter works"""
        config = get_mollie_config()

        # Without validation should always work (no DB queries)
        accounts_unvalidated = config.get_all_mollie_accounts(validate=False)
        self.assertIsInstance(accounts_unvalidated, dict)

        # With validation will fail if accounts misconfigured (which is correct behavior)
        # We test the validation logic separately in validate_all_mollie_accounts tests

    def test_validate_all_mollie_accounts_returns_validation_result(self):
        """Test validate_all_mollie_accounts() returns detailed validation result"""
        config = get_mollie_config()

        # Run validation without raising errors
        result = config.validate_all_mollie_accounts(raise_on_error=False)

        # Verify result structure
        self.assertIsInstance(result, dict)
        self.assertIn("valid", result)
        self.assertIn("accounts", result)
        self.assertIn("errors", result)
        self.assertIn("warnings", result)

        # Verify accounts dict contains expected keys
        self.assertIn("clearing_account", result["accounts"])
        self.assertIn("bank_account", result["accounts"])
        self.assertIn("fees_account", result["accounts"])

        # Verify errors and warnings are lists
        self.assertIsInstance(result["errors"], list)
        self.assertIsInstance(result["warnings"], list)

    def test_validate_all_mollie_accounts_with_configured_system(self):
        """A fully configured system validates clean.

        Used to be wrapped in `if settings.mollie_clearing_account and
        settings.mollie_bank_account:` and so asserted NOTHING on a site where the
        Single was unconfigured -- which was every test site, since nothing
        provisioned it. It now provisions the configuration it is about.
        """
        with provisioned_mollie_settings(commits=False):
            result = get_mollie_config().validate_all_mollie_accounts(raise_on_error=False)

        self.assertTrue(result["valid"], f"a provisioned system must validate: {result['errors']}")
        for purpose in ("clearing_account", "bank_account", "fees_account"):
            self.assertIn(purpose, result["accounts"])
            self.assertTrue(
                result["accounts"][purpose].get("valid"), f"{purpose}: {result['accounts'][purpose]}"
            )

    def test_validate_all_mollie_accounts_identifies_missing_accounts(self):
        """Each required account, blanked deliberately, is named in the errors.

        Previously ran only `if not settings.mollie_clearing_account or not
        settings.mollie_bank_account`, i.e. only on an unconfigured site, and then
        asserted whichever half happened to be missing. Now it blanks each one in
        turn and asserts that specific error.
        """
        for field, expected in (
            ("mollie_clearing_account", "clearing"),
            ("mollie_bank_account", "bank"),
        ):
            with self.subTest(missing=field):
                with provisioned_mollie_settings(commits=False, **{field: ""}):
                    result = get_mollie_config().validate_all_mollie_accounts(raise_on_error=False)
                self.assertFalse(result["valid"], f"blanking {field} must invalidate the configuration")
                self.assertIn(expected, " ".join(result["errors"]).lower())

    def test_validate_all_mollie_accounts_handles_optional_fees_account(self):
        """A missing fees account is a WARNING, not an error -- it is optional.

        The `if not fees_result.get("configured", True):` this replaces meant the
        body ran only when the fees account happened to be unset, and the "optional
        means still valid" half was never asserted at all.
        """
        with provisioned_mollie_settings(commits=False, payment_processing_fees_account=""):
            result = get_mollie_config().validate_all_mollie_accounts(raise_on_error=False)

        self.assertTrue(result["valid"], "a missing fees account must not invalidate the configuration")
        self.assertFalse(result["accounts"]["fees_account"].get("configured", True))
        self.assertIn("fees", " ".join(result["warnings"]).lower())

    def test_validate_all_mollie_accounts_with_raise_on_error(self):
        """`raise_on_error=True` raises on an incomplete configuration, and does
        NOT raise on a complete one.

        Both halves matter and neither was asserted: the body ran only `if not
        settings.mollie_clearing_account or not settings.mollie_bank_account`, so on
        a configured site the test was a no-op, and the "does not raise" case had no
        coverage anywhere.
        """
        with provisioned_mollie_settings(commits=False, mollie_clearing_account=""):
            with self.assertRaises(frappe.ValidationError) as context:
                get_mollie_config().validate_all_mollie_accounts(raise_on_error=True)
        self.assertIn("validation failed", str(context.exception).lower())

        with provisioned_mollie_settings(commits=False):
            # Must not raise. Without this half, the assertion above is equally
            # consistent with "raises when incomplete" and "always raises".
            result = get_mollie_config().validate_all_mollie_accounts(raise_on_error=True)
        self.assertTrue(result["valid"])

    # ===== Company Validation Tests (Phase 3.3) =====

    def test_validate_company_with_valid_company(self):
        """validate_company() reports the company's own name and abbreviation."""
        company_name = get_eur_test_company()
        abbr = frappe.db.get_value("Company", company_name, "abbr")
        self.assertTrue(abbr)
        self.assertNotEqual(abbr, company_name)

        result = get_mollie_config().validate_company(company_name)

        self.assertEqual(
            result, {"valid": True, "company_name": company_name, "abbr": abbr, "is_group": False}
        )

        # The control for is_group: a group company is reported as one.
        group_company = self._own_bare_company_5015(is_group=1)
        self.assertTrue(get_mollie_config().validate_company(group_company)["is_group"])

    def test_validate_company_with_nonexistent_company(self):
        """Test validate_company() with non-existent company"""
        config = get_mollie_config()

        with self.assertRaises(frappe.ValidationError) as context:
            config.validate_company("NonExistent Company XYZ 99999")

        # Verify error message mentions company doesn't exist
        self.assertIn("does not exist", str(context.exception))

    def test_validate_company_requires_company_name(self):
        """Test validate_company() requires company parameter"""
        config = get_mollie_config()

        # Should raise ValidationError for empty company
        with self.assertRaises(frappe.ValidationError) as context:
            config.validate_company("")

        error_msg = str(context.exception)
        self.assertIn("required", error_msg.lower())

    def test_validate_company_with_none(self):
        """Test validate_company() rejects None input"""
        config = get_mollie_config()

        with self.assertRaises(frappe.ValidationError) as context:
            config.validate_company(None)

        error_msg = str(context.exception)
        self.assertIn("required", error_msg.lower())

    def test_validate_company_with_whitespace(self):
        """Test validate_company() rejects whitespace-only input"""
        config = get_mollie_config()

        with self.assertRaises(frappe.ValidationError) as context:
            config.validate_company("   ")

        error_msg = str(context.exception)
        self.assertIn("required", error_msg.lower())

    def test_get_default_company_returns_string(self):
        """Test get_default_company() returns a company name"""
        config = get_mollie_config()
        result = config.get_default_company()

        # Should return a non-empty string
        self.assertIsInstance(result, str)
        self.assertTrue(len(result) > 0)

        # The returned company should be valid
        # (get_default_company validates internally)
        company_exists = frappe.db.exists("Company", result)
        self.assertTrue(company_exists)

    def test_get_default_company_validated_returns_dict(self):
        """Test get_default_company_validated() returns validation dict"""
        config = get_mollie_config()
        result = config.get_default_company_validated()

        # Verify structure
        self.assertIsInstance(result, dict)
        self.assertIn("valid", result)
        self.assertIn("company_name", result)
        self.assertIn("abbr", result)
        self.assertIn("is_group", result)

        # Should be valid
        self.assertTrue(result.get("valid"))

    # ===== Additional GL Validation Edge Case Tests (Phase 3.2 Completion) =====

    def test_validate_gl_account_with_disabled_account(self):
        """validate_gl_account() refuses a disabled account unless allow_frozen is passed."""
        config = get_mollie_config()
        account = self._own_bank_account_5015()

        # The control: the same account, before it is disabled, is accepted and not frozen.
        self.assertFalse(config.validate_gl_account(account.name)["frozen"])

        account.disabled = 1
        account.save()

        for kwargs in ({}, {"allow_frozen": False}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(frappe.ValidationError) as context:
                    config.validate_gl_account(account.name, **kwargs)
                self.assertIn("is disabled and cannot be used", str(context.exception))

        result = config.validate_gl_account(account.name, allow_frozen=True)
        self.assertTrue(result["valid"])
        self.assertTrue(result["frozen"])

    def test_validate_gl_account_with_group_account(self):
        """validate_gl_account() accepts a group account, flags it and warns the user."""
        accounts = ensure_mollie_gl_accounts()
        group_account = frappe.db.get_value("Account", accounts["clearing_account"], "parent_account")
        self.assertEqual(frappe.db.get_value("Account", group_account, "is_group"), 1)
        config = get_mollie_config()

        def warnings_from(account_name):
            before = len(frappe.local.message_log)
            result = config.validate_gl_account(account_name)
            shown = [str(m.get("message", "")) for m in frappe.local.message_log[before:]]
            return result, [m for m in shown if "is a group account" in m]

        result, warnings = warnings_from(group_account)
        self.assertTrue(result["valid"])
        self.assertTrue(result["is_group"])
        self.assertEqual(result["account_name"], group_account)
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn(group_account, warnings[0])

        # The control: a leaf account is not flagged and draws no warning.
        result, warnings = warnings_from(accounts["clearing_account"])
        self.assertFalse(result["is_group"])
        self.assertEqual(warnings, [])

    def test_validate_gl_account_with_none_account_name(self):
        """Test validate_gl_account() rejects None account_name"""
        config = get_mollie_config()

        with self.assertRaises(frappe.ValidationError) as context:
            config.validate_gl_account(None)

        error_msg = str(context.exception)
        self.assertIn("required", error_msg.lower())

    def test_validate_gl_account_all_parameters(self):
        """validate_gl_account() accepts an account whose type and company are the ones asked for."""
        accounts = ensure_mollie_gl_accounts()

        result = get_mollie_config().validate_gl_account(
            accounts["clearing_account"],
            account_type="Bank",
            company=accounts["company"],
            allow_frozen=False,
        )

        self.assertTrue(result["valid"])
        self.assertEqual(result["account_type"], "Bank")
        self.assertEqual(result["company"], accounts["company"])

    def test_get_all_mollie_accounts_with_validation_enabled(self):
        """get_all_mollie_accounts(validate=True) returns a usable set and refuses an unusable one."""
        with provisioned_mollie_settings(commits=False) as provisioned:
            accounts = get_mollie_config().get_all_mollie_accounts(validate=True)
        self.assertEqual(
            accounts,
            {
                "clearing_account": provisioned["clearing_account"],
                "bank_account": provisioned["bank_account"],
                "fees_account": provisioned["fees_account"],
            },
        )

        missing = "NonExistent GL Account 5015"
        with provisioned_mollie_settings(commits=False, mollie_bank_account=missing):
            with self.assertRaises(frappe.ValidationError) as context:
                get_mollie_config().get_all_mollie_accounts(validate=True)
            # The same configuration is handed out unchecked when validation is not asked for.
            unchecked = get_mollie_config().get_all_mollie_accounts(validate=False)
        self.assertIn("Mollie Bank Account validation failed", str(context.exception))
        self.assertIn(f"'{missing}' does not exist", str(context.exception))
        self.assertEqual(unchecked["bank_account"], missing)

        # The optional fees account is validated too once it is filled in.
        with provisioned_mollie_settings(commits=False, payment_processing_fees_account=missing):
            with self.assertRaises(frappe.ValidationError) as context:
                get_mollie_config().get_all_mollie_accounts(validate=True)
        self.assertIn("Mollie Fees Account validation failed", str(context.exception))

    def test_get_all_mollie_accounts_skips_none_values(self):
        """Test get_all_mollie_accounts() handles None values correctly"""
        config = get_mollie_config()

        # Get accounts without validation
        accounts = config.get_all_mollie_accounts(validate=False)

        # All keys should be present even if values are None
        self.assertIn("clearing_account", accounts)
        self.assertIn("bank_account", accounts)
        self.assertIn("fees_account", accounts)

        # None values should be allowed for optional fields
        # (fees_account is optional)

    def test_validate_all_mollie_accounts_error_aggregation(self):
        """Two missing required accounts give two errors, one for each."""
        with provisioned_mollie_settings(commits=False, mollie_clearing_account="", mollie_bank_account=""):
            result = get_mollie_config().validate_all_mollie_accounts(raise_on_error=False)

        self.assertFalse(result["valid"])
        self.assertEqual(
            sorted(result["errors"]), ["Bank Account not configured", "Clearing Account not configured"]
        )

    def test_validate_all_mollie_accounts_account_details_in_result(self):
        """validate_all_mollie_accounts() hands back each account's own details."""
        with provisioned_mollie_settings(commits=False) as accounts:
            result = get_mollie_config().validate_all_mollie_accounts(raise_on_error=False)

        for purpose, account_type in (
            ("clearing_account", "Bank"),
            ("bank_account", "Bank"),
            ("fees_account", "Expense Account"),
        ):
            with self.subTest(purpose=purpose):
                self.assertEqual(
                    result["accounts"][purpose],
                    {
                        "valid": True,
                        "account_name": accounts[purpose],
                        "account_type": account_type,
                        "company": accounts["company"],
                        "is_group": False,
                        "frozen": False,
                    },
                )


def run_tests():
    """Helper function to run tests from console"""
    suite = unittest.TestLoader().loadTestsFromTestCase(TestMollieConfigurationService)
    runner = unittest.TextTestRunner(verbosity=2)
    return runner.run(suite)


class TestMollieAccountCoherence(FrappeTestCase):
    """The accounts must belong to the company this app books into (#540).

    `validate_all_mollie_accounts` validated each account in isolation and so
    accepted veg11's live state:

        Verenigingen Settings.company    = 'Nederlandse Vereniging voor Veganisme'
        mollie_bank_account     -> company 'TEST-Payment-Integration-Company'
        mollie_clearing_account -> company 'TEST-Payment-Integration-Company'

    Settlements are booked into `Verenigingen Settings.company`, so those accounts
    post into a leaked test company's ledger. The deployment step recorded for #538
    was "split these two fields", which against those values would have switched on
    a live pipeline doing exactly that.

    Every test provisions its own configuration, so none depends on ambient Singles
    state.
    """

    def setUp(self):
        MollieConfigurationService.clear_cache()
        self.addCleanup(MollieConfigurationService.clear_cache)

    def _validate(self, **overrides):
        with provisioned_mollie_settings(commits=False, **overrides):
            return get_mollie_config().validate_all_mollie_accounts(raise_on_error=False)

    def _foreign_account(self, company, account_type="Bank"):
        """A leaf account in some OTHER company than `company`.

        ONE query. Picking a company and then looking inside it made an earlier
        version of this test skip: the company it happened to choose on test_site_1
        had no bank account, and a test that skips proves as much as one that never
        ran.
        """
        return frappe.db.get_value(
            "Account",
            {"company": ["!=", company], "account_type": account_type, "is_group": 0},
            "name",
        )

    def test_a_provisioned_configuration_is_valid(self):
        """The control. Without it, every assertion below is equally consistent with
        "the guard fires" and "validation now rejects everything"."""
        result = self._validate()
        self.assertTrue(
            result["valid"],
            f"a coherent provisioned configuration must validate; errors: {result['errors']}",
        )
        self.assertEqual(result["errors"], [])

    def test_one_account_configured_as_both_sides_is_still_valid(self):
        """clearing == bank must NOT be rejected.

        `_book_settlement_payout` treats one account as a supported configuration --
        with no intermediate there is nothing to drain -- and
        `test_one_account_configured_as_both_sides_needs_no_payout_leg` asserts the
        resulting accounting. An earlier version of this guard rejected it, which
        made the two settlement pipelines disagree about the same config and produced
        the per-run Error Log row that code deliberately avoids. veg11 is in this
        configuration today.
        """
        accounts = ensure_mollie_gl_accounts()
        result = self._validate(mollie_bank_account=accounts["clearing_account"])
        self.assertTrue(
            result["valid"],
            f"one account as both sides is supported, not an error; got {result['errors']}",
        )

    def test_a_bank_account_in_another_company_is_an_error(self):
        accounts = ensure_mollie_gl_accounts()
        foreign = self._foreign_account(accounts["company"])
        self.assertTrue(foreign, "precondition: the site needs a leaf Bank account elsewhere")

        result = self._validate(mollie_bank_account=foreign)
        self.assertFalse(result["valid"], "an account outside the booking company must be refused")
        errors = " ".join(result["errors"]).lower()
        self.assertIn("bank account", errors)
        self.assertIn("booked into", errors)

    def test_a_clearing_account_in_another_company_is_an_error(self):
        accounts = ensure_mollie_gl_accounts()
        foreign = self._foreign_account(accounts["company"])
        self.assertTrue(foreign)

        result = self._validate(mollie_clearing_account=foreign)
        self.assertFalse(result["valid"])
        self.assertIn("clearing account", " ".join(result["errors"]).lower())

    def test_a_fees_account_in_another_company_is_an_error(self):
        """The fees account is in scope, contrary to an earlier version of this guard.

        `_create_mollie_fee_entry` derives the Journal Entry's company from the
        CLEARING account and stamps the fees account into the same entry, so a
        cross-company fees account is rejected by ERPNext at posting time --
        measured: "Account Tax Expense - _TC2 does not belong to Company
        TEST-Payment-Integration-Company". Same coherence class, same rejection;
        catching it here costs one comparison.
        """
        accounts = ensure_mollie_gl_accounts()
        foreign = self._foreign_account(accounts["company"], account_type="")
        foreign = foreign or frappe.db.get_value(
            "Account", {"company": ["!=", accounts["company"]], "is_group": 0}, "name"
        )
        self.assertTrue(foreign, "precondition: the site needs a leaf account in another company")

        result = self._validate(payment_processing_fees_account=foreign)
        self.assertFalse(result["valid"], "a fees account outside the booking company must be refused")
        self.assertIn("fees account", " ".join(result["errors"]).lower())

    def test_the_coherence_errors_also_raise_when_asked_to(self):
        """`raise_on_error=True` is what a pre-flight check uses, so the new errors
        have to participate in it and not only in the result dict."""
        accounts = ensure_mollie_gl_accounts()
        foreign = self._foreign_account(accounts["company"])
        self.assertTrue(foreign)
        with provisioned_mollie_settings(commits=False, mollie_bank_account=foreign):
            with self.assertRaises(frappe.ValidationError):
                get_mollie_config().validate_all_mollie_accounts(raise_on_error=True)

    def test_skipping_the_settlement_account_skips_only_that_account(self):
        """`skip_settlement_account=True` (virtual-account payments) must ignore a
        foreign BANK account but still catch a foreign CLEARING one -- both callers
        that pass it resolve the clearing account."""
        accounts = ensure_mollie_gl_accounts()
        foreign = self._foreign_account(accounts["company"])
        self.assertTrue(foreign)

        with provisioned_mollie_settings(commits=False, mollie_bank_account=foreign):
            skipped = get_mollie_config().validate_all_mollie_accounts(
                raise_on_error=False, skip_settlement_account=True
            )
        self.assertNotIn("booked into", " ".join(skipped["errors"]).lower())

        with provisioned_mollie_settings(commits=False, mollie_clearing_account=foreign):
            still_caught = get_mollie_config().validate_all_mollie_accounts(
                raise_on_error=False, skip_settlement_account=True
            )
        self.assertFalse(still_caught["valid"], "a foreign clearing account must still be refused")

    def test_skipping_the_settlement_account_makes_a_missing_bank_account_acceptable(self):
        """Without a bank account the configuration is valid only when the flag is passed."""
        with provisioned_mollie_settings(commits=False, mollie_bank_account=""):
            skipped = get_mollie_config().validate_all_mollie_accounts(
                raise_on_error=False, skip_settlement_account=True
            )
            required = get_mollie_config().validate_all_mollie_accounts(raise_on_error=False)
        self.assertTrue(skipped["valid"], skipped["errors"])
        self.assertEqual(required["errors"], ["Bank Account not configured"])

    def test_a_clearing_account_that_is_not_a_bank_account_is_an_error(self):
        fees_account = ensure_mollie_gl_accounts()["fees_account"]
        result = self._validate(mollie_clearing_account=fees_account)
        self.assertFalse(result["valid"])
        self.assertIn("is type 'Expense Account' but 'Bank' was expected", " ".join(result["errors"]))


if __name__ == "__main__":
    unittest.main()
