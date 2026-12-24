# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""A process must not keep a Mollie key, or data fetched with it, from one run to the next (#4841).

The payment orchestrator and the settlement cache were built once per process. A web process lives long and
can serve several sites, so a replaced key stayed in use, and one site's key could be used for another.

Each run here has its own frappe context, as a request or job has; it borrows the test's database
connection, so nothing has to be committed for it. Mollie is answered below every ``requests`` session, so
a test sees the key that would really be sent. Keys are stored without a document save: another process
replaced them, so no hook runs in this one.
"""

import threading
from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime
from frappe.utils.password import get_decrypted_password, remove_encrypted_password, set_encrypted_password

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.mollie_account_fixtures import provisioned_mollie_settings
from verenigingen.tests.support.mollie_transport_stub import stub_mollie_transport
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.tests.support.verenigingen_settings import own_settings_company
from verenigingen.verenigingen_payments.services.bank_transaction_creator import BankTransactionCreator
from verenigingen.verenigingen_payments.services.mollie_configuration_service import (
    MollieConfigurationService,
)
from verenigingen.verenigingen_payments.services.mollie_payment_orchestrator import get_payment_orchestrator
from verenigingen.verenigingen_payments.services.settlement_bank_transaction_processor import (
    SettlementBankTransactionProcessor,
)
from verenigingen.verenigingen_payments.utils.payment_processing_recovery import complete_partial_payments

SETTINGS = "Mollie Settings"
OLD_KEY = "test_" + "Old4841" * 5
NEW_KEY = "test_" + "New4841" * 5
LIVE_KEY = "live_" + "Live4841" * 5
OLD_TOKEN = "access_" + "Old4841" * 5
NEW_TOKEN = "access_" + "New4841" * 5
OTHER_SITE_DB = "_other_site_4841"
SECRETS = ("test_secret_key", "live_secret_key", "organization_access_token")
PAYMENT_ID = "tr_running4841"
BANK_REFERENCE = "4841.2612.01"


class _MollieKeyTestBase(EnhancedTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Settlements are in euros and are booked in the company of the settings.
        own_settings_company(cls, get_eur_test_company())

    def setUp(self):
        super().setUp()
        self.sent_keys = []  # the key of every request, in order
        self.settlements = {OLD_TOKEN: [], NEW_TOKEN: []}
        stub_mollie_transport(
            self,
            {
                PAYMENT_ID: self._answer_payment,
                "settlements": self._answer_settlements,
                "payments": [],
                "refunds": [],
                "chargebacks": [],
                "captures": [],
            },
        )
        # The restore below puts back a secret that was there, but leaves one that was not.
        absent = [f for f in SECRETS if not get_decrypted_password(SETTINGS, SETTINGS, f, raise_exception=False)]
        self.addCleanup(self._cleanup_secrets_4841, absent)
        # The code under test may commit, so the settings are restored with a commit.
        self.enterContext(provisioned_mollie_settings())
        self._store_4841(test_mode=1, enable_backend_api=1)
        self._store_secret_4841("test_secret_key", OLD_KEY)
        self._store_secret_4841("live_secret_key", LIVE_KEY)
        self._store_secret_4841("organization_access_token", OLD_TOKEN)

    # ------------------------------------------------------------------ Mollie

    def _record_key_4841(self, request):
        key = request.headers["Authorization"].removeprefix("Bearer ")
        self.sent_keys.append(key)
        return key

    def _answer_payment(self, request):
        self._record_key_4841(request)
        # not paid: every run stops here and writes nothing
        amount = {"value": "10.00", "currency": "EUR"}
        return 200, {"resource": "payment", "id": PAYMENT_ID, "status": "open", "amount": amount}

    def _answer_settlements(self, request):
        items = self.settlements[self._record_key_4841(request)]
        return 200, {"_embedded": {"settlements": items}, "count": len(items), "_links": {"next": None}}

    @staticmethod
    def _settlement_4841(settlement_id, reference=BANK_REFERENCE):
        yesterday = add_to_date(now_datetime(), days=-1).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        return {
            "id": settlement_id,
            "reference": reference,
            "status": "paidout",
            "settledAt": yesterday,
            "amount": {"value": "10.00", "currency": "EUR"},
        }

    # ------------------------------------------------------------------ settings

    @staticmethod
    def _store_4841(**values):
        for fieldname, value in values.items():
            frappe.db.set_single_value(SETTINGS, fieldname, value)
        MollieConfigurationService.clear_cache()

    def _store_secret_4841(self, fieldname, secret):
        set_encrypted_password(SETTINGS, SETTINGS, secret, fieldname)
        self._store_4841(**{fieldname: "*" * len(secret)})

    @staticmethod
    def _cleanup_secrets_4841(fieldnames):
        for fieldname in fieldnames:
            remove_encrypted_password(SETTINGS, SETTINGS, fieldname)
            frappe.db.delete("Singles", {"doctype": SETTINGS, "field": fieldname})
        frappe.db.commit()

    # ------------------------------------------------------------------ runs

    def _in_a_run_4841(self, work, db_name=None):
        """Do ``work`` as the next request of this process; ``db_name`` makes it a request for another site."""
        site, sites_path, db = frappe.local.site, frappe.local.sites_path, frappe.local.db
        user = frappe.session.user
        results, errors = [], []

        def run():
            try:
                frappe.init(site=site, sites_path=sites_path, force=True)
                frappe.local.db = db
                frappe.set_user(user)
                frappe.flags.in_test = True
                if db_name:
                    frappe.local.conf["db_name"] = db_name
                results.append(work())
            except BaseException as e:
                errors.append(e)
            finally:
                frappe.local.db = None  # the test still needs its connection
                frappe.destroy()

        thread = threading.Thread(target=run)
        thread.start()
        thread.join(120)
        if errors:
            raise errors[0]
        self.assertTrue(results, "the run did not finish within 120s")
        return results[0]

    @contextmanager
    def _settings_of_another_site(self, fieldname, own_secret, other_secret):
        """Store what the other site has stored. The framework's cache keys carry the made-up site name."""
        self._store_secret_4841(fieldname, other_secret)
        try:
            yield
        finally:
            stray = frappe.cache.get_keys(f"{OTHER_SITE_DB}|", shared=True)
            frappe.cache.delete_value(stray, make_keys=False)
            self._store_secret_4841(fieldname, own_secret)

    @staticmethod
    def _save_in_this_run(**secrets):
        settings = frappe.get_single(SETTINGS)
        settings.update(secrets)
        settings.save()


class TestPaymentKeyInARunningProcess4841(_MollieKeyTestBase):
    def _process_payment_4841(self):
        result = complete_partial_payments(payment_ids=[PAYMENT_ID], dry_run=False)
        self.assertEqual(result["results"][0]["status"], "skipped", result)

    def test_the_next_run_uses_the_replaced_key(self):
        self._in_a_run_4841(self._process_payment_4841)
        self._store_secret_4841("test_secret_key", NEW_KEY)
        self._in_a_run_4841(self._process_payment_4841)
        self.assertEqual(self.sent_keys, [OLD_KEY, NEW_KEY])

    def test_the_next_run_follows_the_switch_to_live(self):
        self._in_a_run_4841(self._process_payment_4841)
        self._store_4841(test_mode=0)
        self._in_a_run_4841(self._process_payment_4841)
        self.assertEqual(self.sent_keys, [OLD_KEY, LIVE_KEY])

    def test_another_site_gets_its_own_key(self):
        self._in_a_run_4841(self._process_payment_4841)
        with self._settings_of_another_site("test_secret_key", OLD_KEY, NEW_KEY):
            self._in_a_run_4841(self._process_payment_4841, OTHER_SITE_DB)
        self._in_a_run_4841(self._process_payment_4841)
        self.assertEqual(self.sent_keys, [OLD_KEY, NEW_KEY, OLD_KEY])

    def test_another_site_gets_its_own_bank_account_and_company(self):
        def read_config():
            # Mock justified: Infrastructure - one database here, so the accounts differ by the site's name
            with patch.object(
                BankTransactionCreator,
                "get_mollie_bank_account_config",
                lambda creator: {"bank_account": f"Bank {frappe.conf.db_name}", "company": frappe.conf.db_name},
            ):
                return get_payment_orchestrator()._get_bank_account_config()

        self.assertEqual(self._in_a_run_4841(read_config)["company"], frappe.conf.db_name)
        self.assertEqual(
            self._in_a_run_4841(read_config, OTHER_SITE_DB),
            {"bank_account": f"Bank {OTHER_SITE_DB}", "company": OTHER_SITE_DB},
        )

    def test_a_run_that_has_started_keeps_one_key(self):
        """Also in its dues processor, which asks Mollie for the first time after the key was replaced."""

        def work():
            started = get_payment_orchestrator()
            started.process_payment(PAYMENT_ID)
            self._store_secret_4841("test_secret_key", NEW_KEY)
            self._store_4841(test_mode=0)
            started.process_payment(PAYMENT_ID)
            started.dues_processor.process_dues_payment(PAYMENT_ID)
            return True

        self._in_a_run_4841(work)
        self.assertEqual(self.sent_keys, [OLD_KEY] * 3)

    def test_after_a_save_in_the_same_run_the_next_call_uses_the_new_key(self):
        def work():
            started = get_payment_orchestrator()
            self._process_payment_4841()
            self._save_in_this_run(test_secret_key=NEW_KEY)
            self._process_payment_4841()
            started.process_payment(PAYMENT_ID)  # work that already began finishes with its own key
            return True

        self._in_a_run_4841(work)
        self.assertEqual(self.sent_keys, [OLD_KEY, NEW_KEY, OLD_KEY])


class TestOrganisationTokenInARunningProcess4841(_MollieKeyTestBase):
    def setUp(self):
        super().setUp()
        token = frappe.generate_hash(length=8)
        self.old_id, self.new_id = f"stl_old{token}", f"stl_new{token}"
        # Both organisations use the same bank reference.
        self.settlements = {
            OLD_TOKEN: [self._settlement_4841(self.old_id)],
            NEW_TOKEN: [self._settlement_4841(self.new_id)],
        }

    @staticmethod
    def _with_the_stored_token(build):
        # Under in_test a client takes a dummy key instead of the stored token
        frappe.flags.in_test = False  # Mock justified: Infrastructure - disable test-mode short-circuit
        try:
            return build()
        finally:
            frappe.flags.in_test = True

    def _processor_4841(self):
        return self._with_the_stored_token(SettlementBankTransactionProcessor)

    def _find_4841(self):
        return self._processor_4841()._get_settlement(None, BANK_REFERENCE).id

    def test_the_next_run_uses_the_replaced_token(self):
        self.assertEqual(self._in_a_run_4841(self._find_4841), self.old_id)
        self._store_secret_4841("organization_access_token", NEW_TOKEN)
        self.assertEqual(self._in_a_run_4841(self._find_4841), self.new_id)
        self.assertEqual(self.sent_keys, [OLD_TOKEN, NEW_TOKEN])

    def test_after_a_save_in_the_same_run_the_next_call_uses_the_new_token(self):
        def work():
            before = self._find_4841()
            self._save_in_this_run(organization_access_token=NEW_TOKEN)
            return before, self._find_4841()

        self.assertEqual(self._in_a_run_4841(work), (self.old_id, self.new_id))

    def test_another_site_does_not_book_this_sites_settlement(self):
        self.assertEqual(self._in_a_run_4841(self._find_4841), self.old_id)
        self.settlements[NEW_TOKEN] = []  # the other organisation has no such settlement

        def book():
            return self._processor_4841().process_settlement_deposit(bank_reference=BANK_REFERENCE)

        self.addCleanup(self._cleanup_booking_4841)
        with self._settings_of_another_site("organization_access_token", OLD_TOKEN, NEW_TOKEN):
            result = self._in_a_run_4841(book, OTHER_SITE_DB)
        self.assertFalse(frappe.db.exists("Bank Transaction", {"reference_number": self.old_id}), result)
        self.assertEqual(result["status"], "error")
        self.assertIn("Settlement not found", result["error"])

    def _cleanup_booking_4841(self):
        """Only a failing test leaves one."""
        for name in frappe.get_all("Bank Transaction", {"reference_number": self.old_id}, pluck="name"):
            booking = frappe.get_doc("Bank Transaction", name)
            booking.cancel()
            booking.delete()
        frappe.db.commit()

    def test_one_run_asks_mollie_for_the_settlements_once(self):
        self.settlements[OLD_TOKEN] = [
            self._settlement_4841(f"{self.old_id}{number}", f"4841.{number}") for number in range(4)
        ]

        def lookups():
            for number in range(4):  # four separate calls in one run
                self.assertEqual(self._processor_4841()._get_settlement(None, f"4841.{number}").id[-1], str(number))
            return True

        def batch():
            result = self._processor_4841().batch_process_recent_settlements(days=7)
            self.assertEqual((result["total_settlements"], result["errors"]), (4, 4), result)
            return True

        self._in_a_run_4841(lookups)
        self.assertEqual(self.sent_keys, [OLD_TOKEN])
        self.sent_keys.clear()
        self.expectErrorLog("Bank Account not configured")
        self._store_4841(mollie_bank_account="")  # so the batch looks up every settlement and books none
        self._in_a_run_4841(batch)
        self.assertEqual(self.sent_keys, [OLD_TOKEN])
